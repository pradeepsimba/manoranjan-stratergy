"""
Replay engine: run ONE trading day of recorded feed through the REAL strategy code with ONE settings combination.

Nothing of the strategy is re-implemented. A worker process builds the live app's own `AppState`, `MarketDataService`
and `SchedulerService`, replaces only the things that touch the outside world, and drives the scheduler's own stage
functions (`_tick_exits`, `_tick_exits_nf`, `_tick_entries`, `_tick_entries_nf`, `_tick_atm_watch`) on a SIMULATED clock:

  * wall clock    : `scheduler._now`, and the `time` module used by `market_data` / `option_prices`, read the sim clock;
  * feed          : recorded lines are handed to `MarketDataService._on_direct_tick` exactly like the TCP feed does;
                    a fake feed client keeps the "which symbols are subscribed" and "feed health" bookkeeping;
  * database      : an in-memory fake (every persist call succeeds and is remembered);
  * dashboard WS  : none.

Run ONE day in a FRESH PROCESS (module-level state such as order counters, VWAP caches and cfg overrides is reset by
`reset_globals()` but the clean way to be sure is one process per run). Never import this from the live app.

Pass scheduling mirrors `SchedulerService._run_active_phase`: a pass per 5m feed line (any subscribed stock/index wakes the
live loop), at least TICK_MIN_PASS_MS apart, or TICK_EVAL_INTERVAL_MS after the previous one when the feed is quiet.
`exact=True` wakes on every 5m line of the whole universe like the live app (about 8x slower). The default ("fast") only
wakes on lines that can change a decision (indices + the 16 basket stocks) and, while no trade is open and no entry window is
open, passes once per simulated second (the option ladder and window boundaries still get their passes).
Fast and exact give the same trades (same instrument/strike/direction, entries within ~0.1 s) but NOT bit-identical fills:
passes happen at slightly different instants, so a fill can read a different option tick (measured 2026-12-22, Monday:
10 trades both ways, entry times differ by up to ~100 ms, two exit premiums differ by 0.3 - 2.6, day gross -607 vs -627).
That timing noise is inherent (live has it too); use fast for sweeps and compare settings only against each other.

ONE RUN PER PROCESS: module-level state (order counters, caches, static cfg attributes set by a settings combination) is
reset by `reset_globals()`, but static cfg values are never restored, so a second `run_day` in the same process raises.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import time as _real_time
import types
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import app.config as cfg

IST = ZoneInfo("Asia/Kolkata")
ENGINE_VERSION = 1          # bump when a change can alter replay results; the sweep then re-runs old (combo, day) pairs
_RAN = False
CONN_SYM = "\x00conn"          # pseudo-line carrying a connected/disconnected marker


# ───────────────────────────── simulated clock ─────────────────────────────

class SimClock:
    def __init__(self) -> None:
        self.ms = 0
        self._dt_ms = -1
        self._dt: Optional[datetime] = None

    def set(self, ms: int) -> None:
        self.ms = ms

    def now(self) -> datetime:
        if self._dt_ms != self.ms:
            self._dt = datetime.fromtimestamp(self.ms / 1000.0, IST)
            self._dt_ms = self.ms
        return self._dt                                    # type: ignore[return-value]

    def time(self) -> float:
        return self.ms / 1000.0


# ───────────────────────────── fakes ─────────────────────────────

class FakeDB:
    """Every persistence call succeeds. Remembers entries/exits so a run can be inspected."""
    def __init__(self) -> None:
        self.saved: list = []
        self.exits: list = []

    async def save_position(self, trade, instrument=None):
        self.saved.append((instrument, trade.order_id))

    async def update_position_exit(self, **kw):
        self.exits.append(kw)

    async def set_app_settings(self, d):
        return None

    async def get_app_settings(self):
        return {}

    async def get_today_positions(self):
        return []

    def __getattr__(self, name):                          # any other DB call: succeed with an empty result
        async def _noop(*a, **k):
            return []
        return _noop


class FakeWS:
    def count(self) -> int:
        return 0

    async def broadcast(self, *a, **k):
        return None


class FakeFeedClient:
    """Stands in for DirectFeedClient: connection flag, per-symbol liveness (feed-health gate), subscription set."""
    def __init__(self, clock: SimClock, on_new_symbols) -> None:
        self._clock = clock
        self._on_new = on_new_symbols
        self.connected = False
        self.ticks_received = 0
        self.symbols: frozenset = frozenset()
        self._last_tick_by_symbol: Dict[str, float] = {}

    def symbols_fresh(self, symbols, max_age_s: float) -> bool:
        if not self.connected:
            return False
        now = self._clock.time()
        last = self._last_tick_by_symbol
        return all(now - last.get(s, -1e9) < max_age_s for s in symbols)

    def set_symbols(self, symbols) -> None:
        new = frozenset(symbols)
        if new == self.symbols:
            return
        added = new - self.symbols
        self.symbols = new
        if added:
            self._on_new(added)

    def set_connected(self, flag: bool) -> None:
        if flag and not self.connected:
            self._last_tick_by_symbol.clear()              # DirectFeedClient._reset_liveness() on every (re)connect
        self.connected = flag


# ───────────────────────────── setup helpers ─────────────────────────────

def _epoch_ms(day: str, hh: int, mm: int, ss: int = 0) -> int:
    y, m, d = (int(x) for x in day.split("-"))
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=IST).timestamp() * 1000)


def apply_settings(effective: Optional[dict], overrides: Optional[dict]) -> None:
    """Dynamic keys -> cfg runtime overrides; static numeric attributes -> set on the module (this process only)."""
    cfg.clear_runtime_overrides()
    dyn: Dict[str, Any] = {}
    for strict, src in ((False, effective or {}), (True, overrides or {})):
        for k, v in src.items():
            if k in cfg._DEFAULTS:
                dyn[k] = v
            elif k in vars(cfg) and isinstance(v, (int, float, bool)) and not isinstance(vars(cfg)[k], (dict, list, tuple, set)):
                setattr(cfg, k, v)
            elif strict:
                raise KeyError(f"unknown or non-numeric setting {k!r} (a typo would silently do nothing)")
    cfg.set_runtime_overrides(dyn)


def reset_globals() -> None:
    """Clear module-level state that would otherwise leak from one run into the next one in the same process."""
    from app.engine import bn_breakout, scalp_signals
    from app.engine import log_throttle
    from app.services import bn_trade, nf_trade, option_expiries, price_alerts
    from app.state import get_state
    get_state()._init()
    scalp_signals._vwap_cache.clear()
    scalp_signals._closed_sums.clear()
    from app.engine import bn_entry_exit, nf_entry_exit, bn_pricing, nf_pricing
    from app import models
    bn_entry_exit._display_cache = None
    nf_entry_exit._display_cache = None
    bn_pricing._IV_MEMO.clear()
    nf_pricing._IV_MEMO.clear()
    models._CLOSES_MEMO.clear()
    bn_breakout._sr_cache.clear()
    log_throttle._last_printed.clear()
    bn_trade._order_seq = itertools.count(1)
    nf_trade._order_seq = itertools.count(1)
    option_expiries._CACHE.clear()
    option_expiries._warned.clear()
    price_alerts._was_consensus.clear()


def seed_expiries(day: str, expiries: Optional[dict]) -> bool:
    from app.services import option_expiries
    if not expiries:
        return False
    d0 = date.fromisoformat(day)
    for und, rows in expiries.items():
        lst = sorted((date.fromisoformat(d), prefix) for d, prefix in rows)
        option_expiries._CACHE[und.upper()] = (d0, lst)
    return True


def _candle(row):
    from app.models import Candle
    st, o, h, l, c, v = row
    return Candle(start_time=st, open=float(o), high=float(h), low=float(l), close=float(c), volume=float(v))


# ───────────────────────────── the run ─────────────────────────────

def _fees(instrument: str, entry_prem: float, exit_prem: float, qty: float) -> float:
    buy, sell = entry_prem * qty, exit_prem * qty
    if instrument == "NIFTY50":
        fl, stt, txn, gst, sebi = (cfg.NF_COST_BROKERAGE_FLAT, cfg.NF_COST_STT_SELL_PCT, cfg.NF_COST_TXN_PCT,
                                   cfg.NF_COST_GST_PCT, cfg.NF_COST_SEBI_PCT)
    else:
        fl, stt, txn, gst, sebi = (cfg.BN_COST_BROKERAGE_FLAT, cfg.BN_COST_STT_SELL_PCT, cfg.BN_COST_TXN_PCT,
                                   cfg.BN_COST_GST_PCT, cfg.BN_COST_SEBI_PCT)
    brokerage = fl * 2
    t = txn * (buy + sell)
    return brokerage + stt * sell + t + gst * (brokerage + t) + sebi * (buy + sell)


def _trade_row(instrument: str, t) -> dict:
    qty = float(getattr(t, "lot_size", 0) or 0)
    ep, xp = float(t.entry_premium or 0), float(t.exit_premium or 0)
    gross = float(t.pnl or 0)
    fees = _fees(instrument, ep, xp, qty)
    return {
        "instrument": instrument, "order_id": t.order_id, "direction": t.direction, "strike": t.strike,
        "option_type": t.option_type, "expiry": t.expiry, "entry_time": t.entry_time, "exit_time": t.exit_time,
        "entry_premium": ep, "exit_premium": xp, "qty": qty, "gross": gross, "fees": fees, "net": gross - fees,
        "exit_reason": getattr(t, "exit_reason", None) or getattr(t, "outcome", None),
        "score": float(getattr(t, "basket_score_at_entry", 0) or 0),
        "entry_index": float(t.entry_index_price or 0), "exit_index": float(getattr(t, "exit_index_price", 0) or 0),
    }


def _boundaries(day: str) -> List[int]:
    """Every wall-clock moment (ms) at which a gate can flip, from the CURRENT cfg."""
    pairs = [(cfg.SCAN_START_HOUR, cfg.SCAN_START_MIN), (cfg.CUTOFF_HOUR, cfg.CUTOFF_MIN),
             (cfg.SCALP_WINDOW1_START_HOUR, cfg.SCALP_WINDOW1_START_MIN), (cfg.SCALP_WINDOW1_END_HOUR, cfg.SCALP_WINDOW1_END_MIN),
             (cfg.SCALP_WINDOW2_START_HOUR, cfg.SCALP_WINDOW2_START_MIN), (cfg.SCALP_WINDOW2_END_HOUR, cfg.SCALP_WINDOW2_END_MIN),
             (cfg.SESSION_END_HOUR, cfg.SESSION_END_MIN)]
    return sorted({_epoch_ms(day, h, m) for h, m in pairs})


async def run_day(day_data: dict, index_hist: dict, overrides: Optional[dict] = None, *,
                  exact: bool = False, use_recorded_settings: bool = True, max_passes: int = 0,
                  probes: Optional[List[str]] = None, on_pass=None) -> dict:
    """
    day_data   : daydata.load_day_cache() result.
    index_hist : {"bn": [(start_time,o,h,l,c,v)...], "nf": [...]} archive bars from BEFORE this day (oldest first).
    overrides  : settings combination (dynamic cfg keys, or static numeric ones) applied on top of the recorded settings.
    Returns a result dict (trades, summary numbers, run stats). Raises nothing for strategy-side errors: those are
    counted in result["errors"].
    """
    from app.engine.risk_guardrails import in_trading_window
    from app.models import TradingPhase, closed_tail_closes, iv_lookback_closes
    from app.services import bn_trade, nf_trade, market_data, option_prices, scheduler
    from app.services.market_data import MarketDataService
    from app.state import get_state

    global _RAN
    if _RAN:
        raise RuntimeError("replay engine: one run per process (static cfg overrides are not restored) - start a fresh process")
    _RAN = True
    wall0 = _real_time.time()
    day = day_data["day"]
    clock = SimClock()

    # ── process-global state ──
    reset_globals()
    eff = ((day_data.get("settings") or {}).get("effective") or {}) if use_recorded_settings else {}
    apply_settings(eff, overrides)
    cfg.DIRECT_FEED_ADDR = "127.0.0.1:9"          # dummy: only makes MarketDataService run in direct-only mode (feed-health gate)
    cfg.DIRECT_FEED_TOKEN = "replay"
    cfg.LIVE_TICKS_WS_FALLBACK = False
    expiries_ok = seed_expiries(day, day_data.get("expiries"))

    shim = types.SimpleNamespace(time=clock.time, monotonic=clock.time)
    saved = (scheduler._now, market_data.time, option_prices.time)
    scheduler._now = clock.now
    market_data.time = shim
    option_prices.time = shim
    try:
        return await _run(day_data, index_hist, clock, exact, max_passes, wall0, expiries_ok, probes or [],
                          in_trading_window, TradingPhase, closed_tail_closes, iv_lookback_closes,
                          bn_trade, nf_trade, MarketDataService, scheduler, get_state, on_pass)
    finally:
        scheduler._now, market_data.time, option_prices.time = saved


async def _run(day_data, index_hist, clock, exact, max_passes, wall0, expiries_ok, probes, in_trading_window, TradingPhase,
               closed_tail_closes, iv_lookback_closes, bn_trade, nf_trade, MarketDataService, scheduler, get_state,
               on_pass=None) -> dict:
    day = day_data["day"]
    st = get_state()
    db = FakeDB()
    mkt = MarketDataService()
    sched = scheduler.SchedulerService(db, mkt, FakeWS())
    mkt._running = True

    # index buffers from the self-recorded archive of EARLIER days (what the live app restores at startup)
    for key, buf, lock in (("bn", st.bn_index_candles_5m, st._bn_index_lock), ("nf", st.nf_index_candles_5m, st._nf_index_lock)):
        for row in index_hist.get(key) or []:
            if str(row[0]) < day:
                with lock:
                    MarketDataService._upsert_list(buf, _candle(row))
    if st.bn_index_candles_5m:
        st.bn_synthetic_anchor = st.bn_index_candles_5m[-1].close
    else:
        st.bn_synthetic_anchor = 55000.0
    if st.nf_index_candles_5m:
        st.nf_synthetic_anchor = st.nf_index_candles_5m[-1].close
    else:
        st.nf_synthetic_anchor = 25000.0
    st.funds = cfg.BN_STARTING_FUNDS

    # which symbols the live app subscribes (universe now; option ladder as the scheduler asks for it)
    universe = {f["stock_symbol"] for f in mkt._build_filters()}
    mkt._universe_symbols = universe
    wake_syms = {cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN} | set(cfg.BN_SCALP_BASKET) | set(cfg.NF_SCALP_BASKET)
    index_syms = {cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN}

    # merged, time-ordered event list: feed lines + connection markers
    lines = day_data["lines"]
    conn = [(r, CONN_SYM, "1" if flag else "0", False, "", 0.0, 0.0, 0.0, 0.0, 0.0, None) for r, flag in day_data["conn"]]
    events = sorted(lines + conn, key=lambda x: x[0]) if conn else lines

    t_open = _epoch_ms(day, 9, 15)
    t_end = _epoch_ms(day, cfg.SESSION_END_HOUR, cfg.SESSION_END_MIN)
    n = len(events)

    # ── bookkeeping before the app starts (09:15): latest line per (symbol, interval), connection state ──
    last_line: Dict[tuple, tuple] = {}       # (symbol, interval) -> event tuple (non-heartbeat, any time)
    connected_now = False
    i = 0
    while i < n and events[i][0] <= t_open:
        ev = events[i]
        if ev[1] == CONN_SYM:
            connected_now = ev[2] == "1"
        else:
            last_line[(ev[1], ev[2])] = ev
        i += 1

    client = FakeFeedClient(clock, lambda added: _on_new_symbols(added))
    mkt._direct_client = client
    stats = {"lines_delivered": 0, "passes": 0, "hot_passes": 0}
    why: Dict[str, int] = {}                 # hot passes per "no trade" reason (BN / NF), for sanity-checking a run
    score_range = {"bn": [9.0, -9.0], "nf": [9.0, -9.0]}
    errors: List[str] = []
    last_conn_r = [t_open]                   # r of the latest connected marker (snapshot-burst window)

    def tick_dict(ev, snapshot: bool) -> dict:
        d = {"stock_symbol": ev[1], "interval": ev[2], "start_time": ev[4], "open": ev[5], "high": ev[6],
             "low": ev[7], "close": ev[8], "volume": ev[9], "ltp": ev[10]}
        if snapshot:
            d["snapshot"] = True
            d["ltp"] = str(ev[8])                      # a server snapshot line carries the stored candle's close as ltp
        return d

    def deliver_tick(ev, snapshot: bool) -> None:
        stats["lines_delivered"] += 1
        d = tick_dict(ev, snapshot)
        client.ticks_received += 1
        if not snapshot:
            client._last_tick_by_symbol[ev[1]] = clock.time()
        try:
            mkt._on_direct_tick(d)
        except Exception as e:                                               # noqa: BLE001
            if len(errors) < 20:
                errors.append(f"tick {ev[1]} {ev[2]}: {type(e).__name__}: {e}")

    def _on_new_symbols(added) -> None:
        """The live server sends a snapshot (latest stored candle) for every NEWLY subscribed symbol."""
        for sym in added:
            if sym in universe:
                continue                           # universe symbols got their snapshots at start / reconnect
            ev = last_line.get((sym, "1m"))        # newly subscribed option contract: latest stored 1-minute candle
            if ev is not None:
                deliver_tick(ev, True)

    def deliver_event(ev) -> None:
        """One recorded event at its own receive time (clock already set by the caller)."""
        nonlocal connected_now
        sym = ev[1]
        if sym == CONN_SYM:
            connected_now = ev[2] == "1"
            client.set_connected(connected_now)
            if connected_now:
                last_conn_r[0] = ev[0]
            return
        last_line[(sym, ev[2])] = ev
        if not client.connected or sym not in client.symbols:
            return
        snap = ev[3]
        if snap:
            # recorded snapshots are the RECORDER's own subscribe/reconnect artefacts: only a burst right after a
            # reconnect matches what the live app would also have received; option snapshots are synthesised on subscribe
            if sym not in universe or ev[0] - last_conn_r[0] > 10_000:
                return
        if not exact and sym not in wake_syms and sym in universe:
            return                                                          # stock lines that cannot change a decision
        deliver_tick(ev, snap)

    # ── 09:15: the app starts its feed; the server sends the latest stored candle of every subscribed symbol ──
    clock.set(t_open)
    st.phase = TradingPhase.WAIT_ZONE
    client.set_connected(connected_now)
    client.symbols = frozenset(universe)
    for key, ev in sorted(last_line.items(), key=lambda kv: kv[1][0]):
        if key[0] in universe and (key[1] == "5m" or key[0] in index_syms) and connected_now:
            if exact or key[0] in wake_syms:
                deliver_tick(ev, True)
    st.tick_event.clear()

    # ── main loop ──
    boundaries = _boundaries(day)
    tick_min = cfg.TICK_MIN_PASS_MS
    fallback_ms = max(10.0, cfg.TICK_EVAL_INTERVAL_MS)
    t = t_open
    bn_trade_open = lambda: (st.active_trade is not None or st.active_trade_nf is not None or
                             st.pending_entry is not None or st.pending_entry_nf is not None)

    probe_todo = sorted(probes)
    probe_out: Dict[str, dict] = {}

    def _probe(st_) -> dict:
        from app.engine import scalp_signals
        out = {}
        today_ = clock.now().date()
        for tag, basket, names in (("bn", cfg.BN_SCALP_BASKET, cfg.BN_NAME_BY_TOKEN), ("nf", cfg.NF_SCALP_BASKET, cfg.NF_NAME_BY_TOKEN)):
            cands = {tk: list(st_.candles_5m.get(tk, [])) for tk in basket}
            ltps = {tk: st_.ltp.get(names.get(tk, tk), 0.0) for tk in basket}
            rd = scalp_signals.compute_basket_reading(basket, cands, names, today_, ltp_by_token=ltps)
            out[tag] = {"score": rd.score, "legs": [(l.name, l.weight, l.vwap, l.ltp, l.deviation_pct,
                                                     len([c for c in cands[l.token] if c.start_time[:10] == str(today_)]))
                                                    for l in rd.legs]}
        return out

    async def one_pass() -> None:
        stats["passes"] += 1
        try:
            mkt.refresh_status()
        except Exception as e:                                               # noqa: BLE001
            errors.append(f"refresh_status: {e}")
        if scheduler._past(cfg.CUTOFF_HOUR, cfg.CUTOFF_MIN):
            st.phase = TradingPhase.CUTOFF
        elif scheduler._past(cfg.SCAN_START_HOUR, cfg.SCAN_START_MIN):
            st.phase = TradingPhase.ACTIVE
        else:
            st.phase = TradingPhase.WAIT_ZONE
        if probe_todo and clock.now().strftime("%H:%M:%S") >= probe_todo[0]:
            probe_out[probe_todo.pop(0)] = _probe(st)
        for stage in (sched._tick_exits, sched._tick_exits_nf, sched._tick_entries, sched._tick_entries_nf,
                      sched._tick_atm_watch):
            try:
                await stage()
            except Exception as e:                                           # noqa: BLE001
                if len(errors) < 20:
                    errors.append(f"{stage.__name__}: {type(e).__name__}: {e}")
        if on_pass is not None:                                              # observe-only hook (GPU tape recorder); None = off
            on_pass(clock, st)

    def advance_to(target_ms: int, stop_on_wake: bool) -> bool:
        """Deliver every event with r <= target_ms in order (clock = each event's own r). With stop_on_wake, return as
        soon as a delivered line woke the engine loop (tick_event set). Returns True if woken."""
        nonlocal i
        target_ms = min(target_ms, t_end)                       # never deliver (or move the clock) past the 15:30 square-off
        while i < n and events[i][0] <= target_ms:
            ev = events[i]
            i += 1
            if ev[0] > clock.ms:
                clock.set(ev[0])
            deliver_event(ev)
            if stop_on_wake and st.tick_event.is_set():
                return True
        return False

    while t < t_end:
        clock.set(t)
        advance_to(t, False)
        clock.set(t)
        st.tick_event.clear()                                     # consumed by the pass below, like the live loop
        hot = exact or bn_trade_open() or (st.phase == TradingPhase.ACTIVE and in_trading_window(clock.now()))
        await one_pass()
        if hot:
            stats["hot_passes"] += 1
            for tag, dg in (("BN", st.bn_diagnostic), ("NF", st.nf_diagnostic)):
                if dg is None:
                    continue
                reason = (getattr(dg, "no_trade_reason", None) or "SIGNAL/none")
                key = f"{tag}: " + "".join(ch for ch in str(reason)[:48] if not ch.isdigit())
                why[key] = why.get(key, 0) + 1
                sc = getattr(dg, "basket_score", None)
                if sc is not None:
                    rng = score_range[tag.lower()]
                    rng[0] = min(rng[0], sc)
                    rng[1] = max(rng[1], sc)
        if max_passes and stats["passes"] >= max_passes:
            break
        # when is the next pass?
        t_min = int(t + tick_min)
        if hot:
            # lines landing during the minimum spacing leave tick_event set -> next pass at t_min
            woke = advance_to(t_min, False)
            if st.tick_event.is_set():
                nt = t_min
            else:
                limit = int(t_min + fallback_ms)
                woke = advance_to(limit, True)
                nt = max(t_min, clock.ms) if woke else limit
            t = min(nt, t_end)
        else:
            nb = next((b for b in boundaries if b > t), t_end)
            t = min(t + 1000, nb, t_end)
    # ── 15:30: square-off like _run_eod ──
    clock.set(t_end)
    advance_to(t_end, False)
    clock.set(t_end)
    try:
        if st.active_trade is not None:
            with st._bn_index_lock:
                c = list(st.bn_index_candles_5m)
            fb = st.bn_index_ltp if st.bn_index_ltp > 0 else (c[-1].close if c else st.active_trade.entry_index_price)
            closed = bn_trade.force_close(clock.now(), fb, iv_lookback_closes(c, cfg.BN_IV_LOOKBACK_BARS))
            if closed:
                await sched._persist_closed_exit(closed, "BN EOD square-off")
        if st.active_trade_nf is not None:
            with st._nf_index_lock:
                c = list(st.nf_index_candles_5m)
            fb = st.nf_index_ltp if st.nf_index_ltp > 0 else (c[-1].close if c else st.active_trade_nf.entry_index_price)
            closed = nf_trade.force_close(clock.now(), fb, iv_lookback_closes(c, cfg.NF_IV_LOOKBACK_BARS))
            if closed:
                await sched._persist_closed_exit(closed, "NF EOD square-off")
    except Exception as e:                                                   # noqa: BLE001
        errors.append(f"eod: {type(e).__name__}: {e}")

    trades = [_trade_row("BANKNIFTY", x) for x in st.closed_trades] + [_trade_row("NIFTY50", x) for x in st.closed_trades_nf]
    trades.sort(key=lambda r: r["entry_time"])
    gross = sum(r["gross"] for r in trades)
    fees = sum(r["fees"] for r in trades)
    return {
        "day": day, "engine_version": ENGINE_VERSION,
        "trades": trades, "n_trades": len(trades), "gross": gross, "fees": fees, "net": gross - fees,
        "wins": sum(1 for r in trades if r["gross"] > 0),
        "expiries_from_recording": expiries_ok,
        "stats": {**stats, "events": n, "wall_s": round(_real_time.time() - wall0, 2), "exact": exact,
                  "sim_end": clock.now().strftime("%H:%M:%S")},
        "probes": probe_out,
        "final_bars": {tk: [(c.start_time, c.open, c.high, c.low, c.close, c.volume) for c in st.candles_5m.get(tk, [])
                            if c.start_time[:10] == day] for tk in list(cfg.BN_SCALP_BASKET) + list(cfg.NF_SCALP_BASKET)},
        "final_index_bars": {"bn": [(c.start_time, c.open, c.high, c.low, c.close, c.volume) for c in st.bn_index_candles_5m if c.start_time[:10] == day],
                             "nf": [(c.start_time, c.open, c.high, c.low, c.close, c.volume) for c in st.nf_index_candles_5m if c.start_time[:10] == day]},
        "errors": errors, "why": dict(sorted(why.items(), key=lambda kv: -kv[1])[:12]), "score_range": score_range,
        "no_price_passes": sum(v for k, v in why.items() if "No recent live broker price" in k),
        "offset_untracked_warned": len(sched._offset_warned) > 0,
        "still_open": [bool(st.active_trade), bool(st.active_trade_nf)],
    }


def run_day_sync(day_data: dict, index_hist: dict, overrides: Optional[dict] = None, *, quiet: bool = True, **kw) -> dict:
    """Convenience wrapper for a worker process: runs one day with stdout silenced."""
    ctx = contextlib.redirect_stdout(open(os.devnull, "w")) if quiet else contextlib.nullcontext()
    with ctx:
        return asyncio.run(run_day(day_data, index_hist, overrides, **kw))
