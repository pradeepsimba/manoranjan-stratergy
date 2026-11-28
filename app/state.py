from __future__ import annotations

import asyncio
import threading
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

import app.config as cfg
from app.models import (
    BNDiagnostic, BNTrade, Candle, NFDiagnostic, NFTrade, PendingBNEntry, PendingNFEntry, TradingPhase,
)


class AppState:
    _instance: Optional["AppState"] = None
    _creation_lock = threading.Lock()

    def __new__(cls) -> "AppState":
        # Double-checked locking: get_state() runs on the event loop AND from
        # the WS tick handler, so the steady-state path must not serialize.
        inst = cls._instance
        if inst is None:
            with cls._creation_lock:
                inst = cls._instance
                if inst is None:
                    inst = super().__new__(cls)
                    inst._init()
                    cls._instance = inst
        return inst

    def _init(self) -> None:
        # ── Session ───────────────────────────────────────────────────────────
        self.phase:      TradingPhase = TradingPhase.PRE_MARKET
        self.ws_status:  str          = "—"
        # False while live ticks are not flowing (direct-only mode, market hours, silent > LIVE_FEED_MAX_SILENCE_S).
        # New entries and manual orders are refused while False - without the websocket fallback a dead feed would
        # otherwise mean trading on frozen prices. Updated by MarketDataService.refresh_status().
        self.live_feed_ok: bool       = True
        self.api_status: str          = "—"

        # ── Candle stores — BankNifty/Nifty 50 index + their constituent stocks (BN 14 / NF 51), all keyed by
        # TOKEN. Capped at 300 bars (deque maxlen set on assignment). ─────────
        self.candles_5m: Dict[str, List[Candle]] = {}
        # deque(maxlen=...), not a plain list — MarketDataService._upsert_list
        # relies on maxlen for O(1) eviction of the oldest bar once the buffer
        # is full, matching the deque-per-token stores in candles_5m.
        self.bn_index_candles_5m: Deque[Candle] = deque(maxlen=cfg.MAX_CANDLE_BUFFER)

        # ── Live prices (keyed by SYMBOL NAME; BankNifty index kept separately) ─
        self.ltp:          Dict[str, float] = {}
        self.bn_index_ltp: float            = 0.0

        # ── Synthetic BankNifty index (vendor stopped streaming the real index
        # under either the old or new protocol — see market_data.py's
        # _update_synthetic_index) — a one-way latch: flips to False forever
        # the moment a genuine index tick is ever seen again. bn_synthetic_anchor
        # is the running open-anchor for the CURRENT synthetic bar, seeded at
        # startup from the last real close in the self-recorded bn_index_bars
        # archive (see scheduler.py's startup sequence). ──────────────────────
        self.bn_index_synthetic: bool = True
        self.bn_synthetic_anchor: float = 0.0

        # ── Execution-simulation fill delay (2026-09-24, explicit user
        # decision) — see bn_entry_exit.fill_delayed_entry/resolve_delayed_
        # exit_premium and bn_trade.py's arm_pending_entry/try_fill_pending_
        # entry/check_tick_exit. bn_index_tick_seq/nf_index_tick_seq are
        # incremented every time bn_index_ltp/nf_index_ltp is actually
        # WRITTEN (market_data.py, real or synthetic tick alike) — the only
        # way a pending fill can tell "a genuinely new tick arrived" apart
        # from "the 100ms tick loop just re-polled the same still-stale
        # price". Deliberately unlocked, same reasoning as dirty_ticks_push
        # below (market_data._process_tick is fully synchronous, single
        # event loop, can't interleave with itself).
        self.bn_index_tick_seq: int = 0
        self.nf_index_tick_seq: int = 0
        self.pending_entry:    Optional[PendingBNEntry] = None
        self.pending_entry_nf: Optional[PendingNFEntry] = None

        # ── The single active Bank Nifty options trade ────────────────────────
        self.active_trade:   Optional[BNTrade] = None
        self.closed_trades:  List[BNTrade]     = []   # today's closed trades
        self.last_exit_time: Optional[str]     = None  # ISO timestamp, cooldown
        self.daily_pnl:      float             = 0.0
        # Running paper-account balance — persists ACROSS days (see database's
        # _BN_FUNDS key), unlike daily_pnl which resets every EOD.
        self.funds: float = 0.0

        # ── Latest entry-loop diagnostic ("why didn't it fire") for the dashboard ─
        # (last_evaluated_bar/last_trade_candle — the old "one eval per closed
        # bar" dedup — were removed 2026-09-22 alongside the switch to
        # tick-wise entry evaluation; st.active_trade plus evaluate_entry's own
        # cooldown check already fully gate re-entry, so no bar-boundary
        # bookkeeping is needed any more.)
        self.bn_diagnostic: Optional[BNDiagnostic] = None
        # Scalp strategy (2026-09-21) risk guardrail: trades OPENED today,
        # for cfg.SCALP_MAX_TRADES_PER_DAY — reset every EOD alongside
        # closed_trades. Shared trading-window guardrail needs no state
        # (pure function of wall-clock time — see bn_entry_exit._in_trading_window).
        # NOTE (2026-09-24 fix, found in review): SCALP_MAX_TRADES_PER_DAY is
        # documented (risk_guardrails.max_trades_ok's own docstring) as ONE
        # shared cap across both instruments, "not a pair per instrument" —
        # but every caller used to check bn_trades_today/nf_trades_today
        # against the cap SEPARATELY, silently doubling the real daily limit
        # (5+5=10 instead of a true 5 combined). This field still tracks
        # each instrument's own count (still needed for the per-instrument
        # tradesToday/maxTradesToday diagnostic display) — see
        # trades_today_combined below for the value the gate actually
        # checks now.
        self.bn_trades_today: int = 0

        # ── Live-price ticker push (dirty-symbol set flushed by the scheduler's tick-update push loop) ────────────────────
        self.dirty_ticks_push: set = set()

        # ── 15m support/resistance levels (Stock Candles panel only, unrelated
        # to the BN trading strategy) — refreshed every 5 min via a periodic
        # REST fetch (this app otherwise never streams 15m candles), keyed by
        # TOKEN. 5m S/R for the same panel is computed on the fly from
        # candles_5m/bn_index_candles_5m, no separate storage needed. ─────────
        self.sr_15m_levels: Dict[str, Dict[str, List[float]]] = {}

        # Per-token locks: each instrument's candle list gets its own lock so
        # WS tick writes and the tick loop don't contend across unrelated tokens.
        self._token_locks:      Dict[str, threading.Lock] = {}
        self._token_locks_meta: threading.Lock            = threading.Lock()
        self._bn_index_lock: threading.Lock = threading.Lock()

        # ── Nifty 50 — a second, independent instrument running in parallel
        # to BankNifty above. candles_5m/ltp (keyed by symbol string) are
        # SHARED across both instruments — no separate store needed there.
        # funds/daily_pnl are also SHARED (one paper account, two strategies)
        # — only per-instrument STRATEGY EXECUTION state is separate. ───────
        self.nf_index_candles_5m: Deque[Candle] = deque(maxlen=cfg.MAX_CANDLE_BUFFER)
        self.nf_index_ltp:        float        = 0.0
        self.nf_index_synthetic:  bool         = True
        self.nf_synthetic_anchor: float        = 0.0
        self._nf_index_lock: threading.Lock = threading.Lock()

        self.active_trade_nf:      Optional[NFTrade] = None
        self.closed_trades_nf:     List[NFTrade]      = []
        self.last_exit_time_nf:    Optional[str]      = None
        self.nf_diagnostic:        Optional[NFDiagnostic] = None
        self.nf_trades_today: int = 0   # NF mirror of bn_trades_today above

        # market_data_service/bn_option_ltp/nf_option_ltp — REMOVED 2026-09-22
        # (field and all, not just left dead): these existed only for the
        # "real-option-LTP paper trading" feature (2026-09-17), which let a
        # real tick snap a trade's settlement premium past the scalp
        # strategy's tight ~₹2-3 target/stop bracket (see bn_trade.
        # check_tick_exit's docstring for the full incident writeup).
        # market_data_service existed solely so bn_trade.py/nf_trade.py
        # could reach MarketDataService.set_bn_option_symbol/
        # set_nf_option_symbol without a circular import — once those
        # setters were confirmed to have zero remaining callers anywhere,
        # a repo-wide grep also confirmed market_data_service/bn_option_ltp/
        # nf_option_ltp themselves had zero readers outside state.py and
        # market_data.py's own (also-removed) writer — an earlier version
        # of this comment claimed "AppState fields are read in several
        # places by attribute name," which was the actual reason given for
        # NOT removing them; that claim didn't hold up once checked, so
        # they were removed outright instead, for consistency with
        # premium_synthetic's own removal the same day.

        # ── Live ATM CE/PE watchlist (2026-09-18, explicit user decision) —
        # separate from the removed real-option-LTP feature above: THAT
        # used to track one specific trade's FROZEN strike (set at entry,
        # never changes for that trade's lifetime); THIS tracks whatever
        # the CURRENT live ATM strike is (recomputed continuously off
        # bn_index_ltp/nf_index_ltp
        # by SchedulerService._tick_atm_watch), regardless of whether a
        # trade is open. Symbols are set by MarketDataService.set_bn_atm_
        # watch/set_nf_atm_watch; LTPs are filled in by _process_tick.
        self.bn_atm_ce_symbol: Optional[str] = None
        self.bn_atm_pe_symbol: Optional[str] = None
        self.bn_atm_ce_ltp: Optional[float] = None
        self.bn_atm_pe_ltp: Optional[float] = None
        self.nf_atm_ce_symbol: Optional[str] = None
        self.nf_atm_pe_symbol: Optional[str] = None
        self.nf_atm_ce_ltp: Optional[float] = None
        self.nf_atm_pe_ltp: Optional[float] = None
        # The strike these symbols were derived from — kept here (not just as
        # SchedulerService._bn_atm_watch_symbols/_nf_atm_watch_symbols — renamed
        # 2026-09-25 from _bn_atm_watch_strike/_nf_atm_watch_strike, now a plain
        # unlocked `tuple[str, str] | None` of the built (ce, pe) symbol pair,
        # used only for that method's own cheap did-it-change check) so
        # _build_payload can read strike + symbols +
        # LTP as ONE atomic group under _atm_watch_lock below. Reading the
        # scheduler's own unlocked copy here used to let _build_payload pair
        # the NEW strike (written first, before set_bn_atm_watch/set_nf_atm_
        # watch ran) with the PREVIOUS strike's still-stale symbol/LTP for
        # one payload push (2026-09-23 fix, found in review — the original
        # fix below only closed the race for the 4 symbol/LTP fields, not
        # this one too).
        self.bn_atm_watch_strike: Optional[int] = None
        self.nf_atm_watch_strike: Optional[int] = None
        # Guards the group writes above (MarketDataService.set_bn_
        # atm_watch/set_nf_atm_watch on a strike change, _process_tick's LTP
        # updates) against _build_payload's read of the same group, which
        # runs in a REAL executor thread (SchedulerService._push_dashboard_
        # loop) that can preempt mid-read — unlike the event-loop-only code
        # that writes these fields, which can't interleave with itself.
        # Without this lock, _build_payload could read a torn snapshot: the
        # NEW strike's ce/pe symbols paired with the PREVIOUS strike's
        # stale LTP (2026-09-23 fix, found in review).
        self._atm_watch_lock: threading.Lock = threading.Lock()

        # Latest REAL option last-traded price per option symbol, from the broker feed (every
        # option symbol on the dedicated option websocket connection: the ATM pair, the ITM
        # ladder and any held contract): symbol -> (ltp, time.time() of the tick). Written only
        # from the event loop (MarketDataService._process_tick); a single dict assignment per
        # tick, so readers need no lock. Cleared at EOD. See app/services/option_prices.py.
        self.opt_ltp: Dict[str, Tuple[float, float]] = {}

        # Guards self.ltp (2026-09-24, found in review) — MarketDataService.
        # _process_tick's write (`self.state.ltp[name] = ltp`) is event-loop-
        # only and can't interleave with itself, same reasoning as every
        # other unlocked event-loop-only field here, but app/api/dashboard.
        # py's `GET /api/prices` is a sync `def` route — FastAPI/Starlette
        # runs those in a REAL executor thread, the exact same class of
        # boundary _atm_watch_lock above was added for. That handler builds
        # its response via `prices.update(st.ltp)`, which can start
        # inserting a brand-new key into st.ltp (routine early in a
        # session — any of the ~54 tracked symbols' very first tick) at the
        # same moment the executor thread is mid-iteration over it.
        self._ltp_lock: threading.Lock = threading.Lock()

        # Tick-driven wakeup for the strategy loop (2026-09-24, explicit user
        # decision — replaces pure 100ms polling with "react to the live
        # feed directly"). MarketDataService._process_tick calls .set() on
        # this for every real 5m tick it processes (see there);
        # SchedulerService._run_active_phase awaits it (with a bounded
        # timeout — see there for why a pure event-wait alone isn't enough:
        # TIME_SCRATCH/FILL_MAX_WAIT/cooldown are wall-clock conditions that
        # must still get checked even if the feed goes quiet) instead of an
        # unconditional asyncio.sleep. Safe to construct here at AppState
        # singleton-creation time even before the event loop is running —
        # same reasoning already established for _BACKTEST_RUN_SEM in
        # app/backtest/engine.py: Python 3.10+ no longer binds an Event to a
        # specific event loop at construction, only at first await, and
        # AppState is only ever used within this one ASGI server process's
        # single event loop. Both .set()/.clear() are plain synchronous
        # calls (no lock needed) for the same reason every other
        # event-loop-only field in this class needs none — _process_tick
        # and the tick loop are both event-loop-only code that can't
        # interleave with each other, only with the REAL executor-thread
        # code _atm_watch_lock/_ltp_lock above actually guard against, and
        # this field is never read from that side.
        self.tick_event: asyncio.Event = asyncio.Event()

    @property
    def trades_today_combined(self) -> int:
        """
        The value SCALP_MAX_TRADES_PER_DAY actually gates on (2026-09-24 fix,
        found in review) — one shared count across BOTH instruments, matching
        risk_guardrails.max_trades_ok's own documented intent ("one shared
        cap... not a pair per instrument"). bn_trades_today/nf_trades_today
        individually still exist for the per-instrument diagnostic display.
        """
        return self.bn_trades_today + self.nf_trades_today

    def candle_lock(self, token: str) -> threading.Lock:
        """Return (and lazily create) the per-token candle lock."""
        try:
            return self._token_locks[token]
        except KeyError:
            with self._token_locks_meta:
                if token not in self._token_locks:
                    self._token_locks[token] = threading.Lock()
                return self._token_locks[token]


def get_state() -> AppState:
    return AppState()
