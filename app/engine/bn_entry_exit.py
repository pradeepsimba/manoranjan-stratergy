from __future__ import annotations

"""
Shared Bank Nifty entry/exit decision core — called identically by the live
scheduler and the backtest replay loop (this repo's hard convention: live
and backtest must share one strategy core).

REWRITTEN 2026-09-21 (explicit user decision) — REPLACES the prior 9-of-14-
same-direction leader vote AND the index-points target/stop entirely with a
Top-8 weighted-basket VWAP-momentum entry + deep-ITM strike + W-OBI
execution filter + a 12-second premium-based target/stop/time-scratch exit.
See config.py's "Static: Scalping strategy" block for every tunable this
introduces, and app/engine/scalp_signals.py / app/engine/wobi.py for the
two new pure-function modules this pulls in.

bn_signals.py (the sideways/momentum/leader-vote/composite-indicator gates
this replaced) and its dedicated config constants were fully DELETED
2026-09-21 — this repo's earlier "kept unused for revert safety" stance
(the 2026-09-19 rewrite's own comments) was explicitly superseded by a
follow-up user decision to actually remove dead code once the replacement
was confirmed working. BN_SAME_DIRECTION_REQUIRED is now fully dead code
itself (corrected 2026-10-02, found in review — see its own comment in
config.py for the full history of why this claim went stale).

_leader_qty_surge/_stock_qty_threshold below are UNRELATED to this
strategy — kept only because scheduler.py separately uses them to annotate
the (informational, non-decision) stockCandles payload's "surged" flag for
the leader stocks. Do not wire them into evaluate_entry.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import numpy as np

import app.config as cfg
from app.engine.log_throttle import log_throttled
from app.engine.bn_pricing import (
    black_scholes,
    build_monthly_option_symbol,
    estimate_iv,
    get_itm_strike,
    get_next_expiry,
    time_to_expiry_years,
)
from app.engine.risk_guardrails import in_trading_window as _in_trading_window
from app.engine.risk_guardrails import max_trades_ok as _max_trades_ok
from app.engine.risk_guardrails import trading_window_description as _trading_window_description
from app.engine.risk_guardrails import which_window as _which_window
from app.engine.scalp_signals import compute_basket_reading
from app.engine.wobi import compute_wobi, synthetic_depth
from app.models import BNDiagnostic, BNSignal, BNTrade, Candle, PositionStatus


def _stock_qty_threshold(name: str) -> float:
    """
    A leader stock's live volume-surge threshold — UNRELATED to the scalp
    strategy above; kept only for scheduler.py's informational stockCandles
    "surged" annotation. See cfg.BN_QTY_THRESHOLD_ATTR.
    """
    attr = cfg.BN_QTY_THRESHOLD_ATTR.get(name)
    base = getattr(cfg, attr) if attr else 10_000
    return base * cfg.BN_QTY_INTERVAL_MULTIPLIER


def _leader_qty_surge(leader_recent: Dict[str, List[Candle]]) -> Dict[str, bool]:
    """UNRELATED to the scalp strategy — see _stock_qty_threshold above."""
    out: Dict[str, bool] = {}
    for name, candles in leader_recent.items():
        out[name] = bool(candles) and candles[-1].volume >= _stock_qty_threshold(name)
    return out


# in_trading_window/max_trades_ok moved to app.engine.risk_guardrails
# 2026-09-23 (found in review) — was byte-identical copy-pasted code in both
# this file and nf_entry_exit.py despite each docstring calling it "shared".
# Imported above under a leading-underscore alias so the call sites below
# (window_ok = _in_trading_window(now), max_trades_ok = _max_trades_ok(...))
# read the same as before.


# (now, itm offset, expiry, iv, ce strike, pe strike, ce premium, pe premium) of the last display pricing.
_display_cache: Optional[tuple] = None
_DISPLAY_REFRESH_S = 0.0   # 0 = recompute the display pricing on EVERY evaluation (user decision 2026-12-23: every tick)


def evaluate_entry(
    now: datetime,
    bn_recent_candles: List[Candle],
    bn_closes_lookback: np.ndarray,
    basket_candles: Dict[str, List[Candle]],
    last_exit_time: Optional[datetime] = None,
    trades_today: int = 0,
    current_index_price: Optional[float] = None,
    basket_ltp: Optional[Dict[str, float]] = None,
) -> Tuple[Optional[BNSignal], BNDiagnostic]:
    """
    Evaluate a scalp entry against the CURRENT market state.

    Evaluated every tick (2026-09-22, explicit user decision — was
    previously once per closed 5m bar): `current_index_price`/`basket_ltp`
    let the live scheduler feed the CURRENT live tick price for BankNifty
    and each basket leg, so the score reacts within ~100ms of a real move
    instead of waiting up to 5 minutes for the next bar close. Both
    default to None, in which case this falls back to the last available
    bar close (`bn_recent_candles[-1].close` / each leg's own last close)
    — that fallback is what backtest uses, since it has no tick stream at
    all (see scalp_signals.compute_basket_reading's own docstring) — this
    is the one deliberate, CALLER-level live/backtest divergence this
    function allows, not a fork of the decision logic itself.

    1. Composite score = sum(weight_i * (ltp_i-vwap_i)/vwap_i*100) over
       cfg.BN_SCALP_BASKET's 8 heaviest-weighted BN constituents (VWAP is a
       5m-bar typical-price VWAP, not tick-level — see scalp_signals.py's
       module docstring for why).
    2. Fires BUY when score >= +BN_SCALP_SCORE_THRESHOLD, SELL when score
       <= -BN_SCALP_SCORE_THRESHOLD, AND the 2 heaviest-weighted basket legs
       both deviate in that same direction (top2_direction_ok) — mirrors
       the strategy spec's "top 2 (Reliance & HDFC) moving in the same
       direction" confirmation, generalized to whichever 2 legs are
       heaviest in THIS basket.
    3. Deep-ITM strike off the just-closed close (bn_pricing.get_itm_strike,
       BN_ITM_OFFSET_POINTS).
    4. W-OBI execution filter (app.engine.wobi) on that option's own
       synthetic depth must clear BN_WOBI_MIN_RATIO before the signal
       actually fires.

    `basket_candles` is caller-supplied per-token candle history for
    cfg.BN_SCALP_BASKET's 8 tokens, UNTRIMMED up to and including the
    latest available bar per token — session VWAP needs every bar from
    today's open (see scalp_signals.compute_basket_reading's own
    docstring). Live (scheduler.py's _tick_entries) and backtest
    (app/backtest/engine.py's _basket_recent_at) both build it this way;
    they differ only in whether that latest bar is still actively forming
    (live, mutating every tick) or already a fully-closed historical bar
    (backtest, which evaluates once per bar close) — the same
    live/backtest divergence documented for `current_index_price`/
    `basket_ltp` above, not a contract this function itself enforces.
    `trades_today` is the caller's running count of trades opened so far
    today (the SCALP_MAX_TRADES_PER_DAY guardrail) — mirrors how
    last_exit_time is caller-supplied runtime state, not something this
    pure function tracks itself.
    """
    bn_bar_time = bn_recent_candles[-1].start_time if bn_recent_candles else ""
    # `is not None`, not truthy (2026-09-24, found in review) — a genuine
    # current_index_price of exactly 0.0 must still fall through to the bar
    # close, not be treated as "a live price of 0.0 was given". Currently
    # unreachable in practice (both scheduler.py call sites already guard on
    # st.bn_index_ltp > 0 before calling this), but that's an invariant this
    # function's own signature shouldn't have to trust its caller to hold.
    bn_close = current_index_price if current_index_price is not None else (
        bn_recent_candles[-1].close if bn_recent_candles else 0.0)

    no_trade_reason: Optional[str] = None

    cooldown_ok = True
    cooldown_remaining_s = 0.0
    if last_exit_time is not None:
        elapsed = (now - last_exit_time).total_seconds()
        if elapsed < cfg.BN_SCALP_COOLDOWN_S:
            cooldown_ok = False
            cooldown_remaining_s = cfg.BN_SCALP_COOLDOWN_S - elapsed
            no_trade_reason = f"Cooldown {cooldown_remaining_s:.0f}s remaining"

    window_ok = _in_trading_window(now)
    if no_trade_reason is None and not window_ok:
        no_trade_reason = f"Outside scalp trading window ({_trading_window_description()})"

    max_trades_ok = _max_trades_ok(trades_today)
    if no_trade_reason is None and not max_trades_ok:
        no_trade_reason = f"Max {cfg.SCALP_MAX_TRADES_PER_DAY} trades/day reached"

    name_by_token = cfg.BN_NAME_BY_TOKEN
    reading = compute_basket_reading(cfg.BN_SCALP_BASKET, basket_candles, name_by_token,
                                     now.date(), ltp_by_token=basket_ltp)
    threshold = cfg.BN_SCALP_SCORE_THRESHOLD

    score_buy_ok = reading.score >= threshold
    score_sell_ok = reading.score <= -threshold

    # 60% Cumulative Weight Rule (2026-10-01, explicit user decision —
    # REPLACES the old "top 2 heaviest-weighted legs must individually
    # agree" direction-confirmation gate entirely; see
    # cfg.BN_SCALP_AGREEING_WEIGHT_MIN's own comment for the full
    # rationale). reading.top2_direction_ok/top2_names are still computed
    # and still recorded on the trade (see open_trade_from_signal below) —
    # only their use AS A GATE here is removed, not the underlying
    # top-2-identification data itself, which stays useful historical
    # context regardless of whether it's required any more.
    agreeing_weight_min = cfg.BN_SCALP_AGREEING_WEIGHT_MIN
    agreeing_weight = 0.0
    if score_buy_ok:
        agreeing_weight = sum(leg.weight for leg in reading.legs
                              if leg.deviation_pct is not None and leg.deviation_pct > 0)
    elif score_sell_ok:
        agreeing_weight = sum(leg.weight for leg in reading.legs
                              if leg.deviation_pct is not None and leg.deviation_pct < 0)
    weight_filter_ok = agreeing_weight >= agreeing_weight_min

    if no_trade_reason is None and not (score_buy_ok or score_sell_ok):
        no_trade_reason = f"Basket score {reading.score:+.3f} within ±{threshold}"
    elif no_trade_reason is None and not weight_filter_ok:
        no_trade_reason = (f"Agreeing weight {agreeing_weight * 100:.1f}% below "
                           f"{agreeing_weight_min * 100:.0f}% minimum")

    gates_clear = cooldown_ok and window_ok and max_trades_ok
    buy_ready = gates_clear and score_buy_ok and weight_filter_ok
    sell_ready = gates_clear and score_sell_ok and weight_filter_ok

    # Weight-filter drop log (2026-10-01, explicit user decision) — logged
    # only when the score actually crossed the threshold (a real signal
    # candidate), not on every idle tick — same noise-avoidance reasoning
    # as the [cooldown] log below.
    if (score_buy_ok or score_sell_ok) and not weight_filter_ok:
        direction_label = "BUY" if score_buy_ok else "SELL"
        log_throttled(f"bn-weight-{direction_label}", f"[filter] {direction_label} dropped — agreeing weight only "
              f"{agreeing_weight * 100:.1f}% (needed {agreeing_weight_min * 100:.0f}%)")

    # Cooldown skip log (2026-09-30, explicit user decision) — logged only
    # when a real signal candidate (score past threshold AND the weight
    # filter would otherwise pass — updated 2026-10-01 to use
    # weight_filter_ok, not the now-removed top2_direction_ok gate) was
    # specifically blocked by cooldown, NOT on every idle tick cooldown
    # happens to be active for. evaluate_entry runs every tick (see
    # CLAUDE.md's "Entry is evaluated every tick" gotcha) and cooldown can
    # now last up to 300s (Settings-adjustable) — logging unconditionally
    # here would print hundreds of near-identical lines per cooldown window
    # for ticks that were never going to fire anyway. This still logs every
    # genuinely-blocked signal, just not every no-op tick alongside it.
    if not cooldown_ok and (score_buy_ok or score_sell_ok) and weight_filter_ok:
        log_throttled("bn-cooldown", f"[cooldown] Signal skipped — {cooldown_remaining_s:.1f}s remaining")

    # Deep-ITM CE/PE strike/premium — computed unconditionally (both sides)
    # for the live dashboard's "what would this cost right now" display,
    # same convention the old ATM quote used.
    # Performance (2026-12-23): this block is DISPLAY-ONLY unless a signal is ready (the strike/premium
    # that matter are recomputed fresh in that case), yet it ran two Black-Scholes pricings + an IV
    # estimate + an expiry lookup on every engine pass (up to ~200/s). While no signal is ready it is
    # now refreshed at most every _DISPLAY_REFRESH_S seconds; a ready signal always gets a fresh value.
    global _display_cache
    itm_iv: Optional[float] = None
    itm_ce_strike = itm_pe_strike = None
    itm_ce_premium = itm_pe_premium = None
    cached = _display_cache
    if (not (buy_ready or sell_ready) and bn_close > 0 and cached is not None
            and 0.0 <= (now - cached[0]).total_seconds() < _DISPLAY_REFRESH_S
            and cached[1] == cfg.BN_ITM_OFFSET_POINTS):
        itm_expiry, itm_iv, itm_ce_strike, itm_pe_strike, itm_ce_premium, itm_pe_premium = cached[2:]
    else:
        itm_expiry = get_next_expiry(now)
        if bn_close > 0:
            T = time_to_expiry_years(now, itm_expiry)
            itm_iv = estimate_iv(bn_closes_lookback)
            itm_ce_strike = get_itm_strike(bn_close, "CE", cfg.BN_ITM_OFFSET_POINTS)
            itm_pe_strike = get_itm_strike(bn_close, "PE", cfg.BN_ITM_OFFSET_POINTS)
            itm_ce_premium = black_scholes(bn_close, itm_ce_strike, T, cfg.BN_RISK_FREE_RATE, itm_iv, "CE")["price"]
            itm_pe_premium = black_scholes(bn_close, itm_pe_strike, T, cfg.BN_RISK_FREE_RATE, itm_iv, "PE")["price"]
            _display_cache = (now, cfg.BN_ITM_OFFSET_POINTS, itm_expiry, itm_iv, itm_ce_strike, itm_pe_strike,
                              itm_ce_premium, itm_pe_premium)

    signal: Optional[BNSignal] = None
    wobi_value: Optional[float] = None
    if (buy_ready or sell_ready) and bn_close > 0:
        direction = "BUY" if buy_ready else "SELL"
        option_type = "CE" if direction == "BUY" else "PE"
        strike = itm_ce_strike if option_type == "CE" else itm_pe_strike
        premium = itm_ce_premium if option_type == "CE" else itm_pe_premium

        # seed keys on the basket score ITSELF (rounded to 3dp), not
        # bn_bar_time and NOT wall-clock time. Two failed attempts, in
        # order:
        #  1. bn_bar_time (the forming bar's start) — constant for up to 5
        #     minutes, so every tick within the same bar got the IDENTICAL
        #     synthetic depth/W-OBI verdict, silently freezing this gate
        #     even while score/top2 above genuinely re-sample every tick.
        #  2. now.isoformat() (tick-precision wall clock) — swung too far
        #     the other way: a FRESH independent random roll every ~100ms
        #     means a persistent signal gets 10-20+ independent tries per
        #     second, so the cumulative chance of at least one clearing
        #     BN_WOBI_MIN_RATIO approaches ~100% within a second or two —
        #     defeating W-OBI as a real filter (found in review).
        # Keying on the score instead ties W-OBI to something that only
        # changes when the market genuinely moves (score is itself driven
        # by the live tick every cycle — see compute_basket_reading), with
        # no free re-rolls: the same score always yields the same verdict,
        # so a marginal signal can't just wait out a lucky dice roll.
        depth = synthetic_depth(cfg.BN_LOT_SIZE, itm_iv, reading.score,
                                seed=f"BN{option_type}{strike}:{reading.score:.3f}")
        wobi_value = compute_wobi(depth)
        wobi_ok = wobi_value > cfg.BN_WOBI_MIN_RATIO

        if wobi_ok:
            signal = BNSignal(
                direction=direction,
                entry_index_price=bn_close,
                bar_time=bn_bar_time,
                confidence=round(min(100.0, abs(reading.score) / threshold * 50.0), 1),
                green=0, red=0, strong_qty=0,
                leader_signal=direction,
                bn_bull=0.0, bn_bear=0.0,
                strike=strike,
                expiry=itm_expiry.isoformat(),
                entry_premium=premium,
                iv_used=itm_iv,
                basket_score=reading.score,
                wobi=wobi_value,
                top2_names=reading.top2_names,
                basket_legs=[
                    {"name": leg.name, "vwap": leg.vwap, "ltp": leg.ltp,
                     "deviation_pct": leg.deviation_pct, "weight": leg.weight}
                    for leg in reading.legs
                ],
            )
        else:
            no_trade_reason = f"W-OBI {wobi_value:.2f} ≤ {cfg.BN_WOBI_MIN_RATIO} (path not clear)"

    diagnostic = BNDiagnostic(
        time=bn_bar_time,
        bn_ltp=bn_close,
        green=0, red=0, strong_qty=0,
        leader_rows=[
            {"stock": leg.name, "weight": round(leg.weight, 4),
             "vwap": round(leg.vwap, 2) if leg.vwap is not None else None,
             "ltp": leg.ltp,
             "deviationPct": round(leg.deviation_pct, 4) if leg.deviation_pct is not None else None,
             "open": None, "close": leg.ltp, "volume": None, "surged": False}
            for leg in reading.legs
        ],
        leader_signal=(signal.direction if signal is not None else "Nobuysell"),
        no_trade_reason=no_trade_reason,
        candle_close_ok=True,
        cooldown_ms=0.0 if cooldown_ok else max(0.0, cfg.BN_SCALP_COOLDOWN_S -
                                                 (now - last_exit_time).total_seconds()) * 1000.0,
        market_open=True,
        itm_strike=itm_ce_strike if reading.score >= 0 else itm_pe_strike,
        itm_premium=itm_ce_premium,   # kept for the (currently unused) Entry Loop Monitor UI
        itm_iv=itm_iv,
        itm_ce_premium=itm_ce_premium,
        itm_pe_premium=itm_pe_premium,
        # momentum_ok/macd_dir/ema_bullish/ema_bearish/bn_bullish/bn_bearish
        # are dashboard.js's Entry Loop Monitor fields for the now-removed
        # composite-indicator gate — mirrored onto the basket-score
        # condition (same True/False as dir_count_ok below) rather than
        # left at their False/None dataclass defaults, which would
        # permanently cap the "N/14 gates passed" banner below "ready" even
        # at the exact instant a real trade fires (found in review).
        momentum_ok=score_buy_ok or score_sell_ok,
        macd_dir=("BUY" if score_buy_ok else ("SELL" if score_sell_ok else None)),
        ema_bullish=score_buy_ok,
        ema_bearish=score_sell_ok,
        bn_bullish=score_buy_ok,
        bn_bearish=score_sell_ok,
        cooldown_ok=cooldown_ok,
        sideways_ok=True,    # no longer a real gate — see the module docstring
        dir_count_ok=score_buy_ok or score_sell_ok,
        qty_surge_ok=True,   # no longer a real gate — see the module docstring
        same_direction_required=0,
        gates_clear=gates_clear,
        entry_ready=signal is not None,
        basket_score=round(reading.score, 4),
        score_threshold=threshold,
        top2_ok=reading.top2_direction_ok,
        top2_names=[n for n in reading.top2_names if n],
        wobi=wobi_value,
        wobi_min_ratio=cfg.BN_WOBI_MIN_RATIO,
        window_ok=window_ok,
        trades_today=trades_today,
        max_trades_today=cfg.SCALP_MAX_TRADES_PER_DAY,
        itm_offset_points=cfg.BN_ITM_OFFSET_POINTS,
        target_rs=cfg.BN_SCALP_TARGET_RS,
        stop_rs=cfg.BN_SCALP_STOP_RS,
        time_stop_s=cfg.BN_SCALP_TIME_STOP_S,
    )
    return signal, diagnostic


@dataclass(slots=True)
class ExitEvaluation:
    new_sl: float
    sl_stage: str
    current_premium: float
    current_iv: float
    current_delta: float
    current_theta: float
    should_exit: bool
    exit_reason: Optional[str] = None   # "TARGET" | "STOP" | "TIME_SCRATCH"


def evaluate_exit(trade: BNTrade, now: datetime, current_index_price: float,
                  bn_closes_lookback: np.ndarray, live_premium: Optional[float] = None) -> ExitEvaluation:
    """
    12-second premium-based lifecycle (2026-09-21) — REPLACES the old
    index-points target/stop/breakeven/trail state machine entirely.
    trade.target/trade.current_sl are now absolute PREMIUM levels, frozen at
    entry as entry_premium + target_rs / entry_premium - stop_rs (see
    open_trade_from_signal below) — no direction branching needed: this
    strategy is always LONG one option leg (CE or PE), so "premium up
    target_rs = win, premium down stop_rs = loss" applies identically
    either way. If neither is touched before trade.time_stop_s elapses
    since entry, force a TIME_SCRATCH exit (the actual spread-crossing
    settlement price is applied by the caller at fill time — see
    trade.spread_penalty / BN_SPREAD_PENALTY_RS in config.py).

    STALE NOTE (corrected 2026-11-28): the paragraph below describes the
    2026-09-22 behaviour. Since 2026-10-29 the `live_premium` argument (the
    real broker option price, when USE_REAL_OPTION_PRICES is on and a fresh
    tick exists) IS used for the mark; the Black-Scholes value is only the
    fallback.

    Always uses its own freshly-computed Black-Scholes mark — this used to
    accept a `live_premium_override` so the caller could substitute a real
    option-LTP tick for the decision itself, but that was REMOVED
    2026-09-22 (explicit user decision): a real tick could arrive within
    the same second a trade opened (especially when a repeated strike kept
    the option WS subscription already flowing) and snap the premium
    straight past this strategy's whole ~₹2-3 target/stop bracket — the
    confirmed root cause of a real production bug (same-second entry/exit
    at a huge, inconsistent loss with the index barely moving). Settlement
    is now consistently synthetic for a trade's entire life; see
    bn_trade.check_tick_exit's docstring for the full incident writeup.

    This is a pure DECISION function (touch check + live dashboard mark) —
    current_premium is always the raw Black-Scholes mark, never slippage-
    adjusted (2026-10-02, explicit user decision — "Dynamic Spread Penalty
    replaces scratch_slippage_rs entirely"). Real settlement slippage
    (trade.spread_penalty, added/subtracted) is applied exactly once, at
    the actual FILL call sites — resolve_delayed_exit_premium (the
    algo-fired delayed-exit path) and bn_trade.force_close (EOD/manual
    exit, which settles directly off this function's own current_premium)
    — never here, or a should_exit=True call through both paths would
    double-apply it.
    """
    expiry = datetime.fromisoformat(trade.expiry)
    T = time_to_expiry_years(now, expiry)
    iv = estimate_iv(bn_closes_lookback)
    # >0 guard (2026-09-24, found in review) — evaluate_entry already guards
    # its own black_scholes call this same way (`if bn_close > 0:` above);
    # this one didn't, even though black_scholes' math.log(S/K) raises
    # ValueError for S<=0. Not reachable today (every current caller already
    # guards on ltp>0 or falls back to a real candle close before calling
    # in), but the exit/settlement path is exactly where this invariant
    # shouldn't depend on every future caller getting it right.
    safe_price = current_index_price if current_index_price > 0 else trade.entry_index_price
    bs = black_scholes(safe_price, trade.strike, T, cfg.BN_RISK_FREE_RATE, iv, trade.option_type)
    # live_premium: the broker's REAL option price for this trade's contract (passed by the live
    # caller when USE_REAL_OPTION_PRICES is on - see app/services/option_prices.py). None (backtest,
    # or the setting off) keeps the Black-Scholes mark. delta/theta/iv below stay model values: they
    # are display-only and never feed a decision.
    premium = live_premium if live_premium is not None else bs["price"]

    entry_time = datetime.fromisoformat(trade.entry_time)
    elapsed_s = (now - entry_time).total_seconds()

    should_exit = False
    exit_reason: Optional[str] = None
    # Target/stop are compared to the RAW mark. (2026-11-06: an attempt to compare them to the executable
    # price - mark minus the spread penalty - was REVERTED the same day. Those levels are frozen from
    # entry_premium, which already contains the penalty paid on entry, so on the executable basis the
    # round-trip spread (2 x penalty) is subtracted before any price move: with the defaults, stop_rs 2.0
    # and penalty 1.0, an UNCHANGED price already sat exactly on the stop and every trade was stopped out
    # on its first evaluation. The levels/spread interplay needs a proper redesign - see CLAUDE.md.)
    if premium >= trade.target:
        should_exit, exit_reason = True, "TARGET"
    elif premium <= trade.current_sl:
        should_exit, exit_reason = True, "STOP"
    elif elapsed_s >= trade.time_stop_s:
        should_exit, exit_reason = True, "TIME_SCRATCH"

    return ExitEvaluation(
        new_sl=trade.current_sl, sl_stage=trade.sl_stage,
        current_premium=premium,
        current_iv=iv, current_delta=bs["delta"], current_theta=bs["theta"],
        should_exit=should_exit, exit_reason=exit_reason,
    )


def open_trade_from_signal(signal: BNSignal, now: datetime, order_id: str = "") -> BNTrade:
    """
    Convert a fired BNSignal into the single active BNTrade, freezing this
    trade's target_rs/stop_rs/time_stop_s from the CURRENT cfg values (and
    deriving target/current_sl as absolute premium levels from them) — a
    later Settings-page/config change must never retroactively alter an
    already-open trade's economics.
    """
    target_rs = cfg.BN_SCALP_TARGET_RS
    stop_rs = cfg.BN_SCALP_STOP_RS
    time_stop_s = cfg.BN_SCALP_TIME_STOP_S
    scratch_slippage_rs = cfg.BN_SCALP_SCRATCH_SLIPPAGE_RS
    spread_penalty = cfg.BN_SPREAD_PENALTY_RS

    option_type = "CE" if signal.direction == "BUY" else "PE"
    option_symbol = build_monthly_option_symbol(
        cfg.BN_OPTION_UNDERLYING, datetime.fromisoformat(signal.expiry), signal.strike, option_type)

    return BNTrade(
        direction=signal.direction,
        entry_index_price=signal.entry_index_price,
        entry_time=now.isoformat(),
        target=signal.entry_premium + target_rs,
        current_sl=signal.entry_premium - stop_rs,
        strike=signal.strike,
        option_type=option_type,
        expiry=signal.expiry,
        entry_premium=signal.entry_premium,
        target_rs=target_rs,
        stop_rs=stop_rs,
        time_stop_s=time_stop_s,
        scratch_slippage_rs=scratch_slippage_rs,
        spread_penalty=spread_penalty,
        basket_score_at_entry=signal.basket_score,
        wobi_at_entry=signal.wobi,
        top2_names_at_entry=signal.top2_names,
        entry_window=_which_window(now),
        basket_legs_at_entry=signal.basket_legs,
        lot_size=cfg.BN_LOT_SIZE,
        order_id=order_id,
        confidence=signal.confidence,
        entry_signal=signal,
        option_symbol=option_symbol,
    )


def fill_delayed_entry(signal: BNSignal, now: datetime, current_index_price: float,
                       bn_closes_lookback: np.ndarray, live_premium: Optional[float] = None) -> BNSignal:
    """
    Recompute a pending entry's ACTUAL fill (2026-09-24, explicit user
    decision: "300ms Entry Delay ... Realistic Slippage"). `signal`'s
    direction/strike/expiry were the trading DECISION made when
    evaluate_entry fired it — those carry over unchanged. entry_index_price/
    entry_premium/iv_used are recomputed fresh at `now`/`current_index_price`
    (whatever the next genuinely-new live tick shows after
    BN_ENTRY_FILL_DELAY_MS has elapsed — see bn_trade.try_fill_pending_entry)
    and NEVER reused from signal time — that discontinuity IS the simulated
    slippage this feature models.

    entry_premium additionally adds cfg.BN_SPREAD_PENALTY_RS to the raw
    Black-Scholes mark (2026-10-02, explicit user decision — "Dynamic
    Spread Penalty": simulates crossing the Ask on a real entry order).
    """
    option_type = "CE" if signal.direction == "BUY" else "PE"
    expiry = datetime.fromisoformat(signal.expiry)
    T = time_to_expiry_years(now, expiry)
    iv = estimate_iv(bn_closes_lookback)
    bs = black_scholes(current_index_price, signal.strike, T, cfg.BN_RISK_FREE_RATE, iv, option_type)
    # Real broker price when supplied (see evaluate_exit's live_premium note), else the model mark.
    raw_premium = live_premium if live_premium is not None else bs["price"]
    entry_premium = raw_premium + cfg.BN_SPREAD_PENALTY_RS
    return replace(signal, entry_index_price=current_index_price,
                   entry_premium=entry_premium, iv_used=iv)


def resolve_delayed_exit_premium(trade: BNTrade, now: datetime, current_index_price: float,
                                 bn_closes_lookback: np.ndarray, live_premium: Optional[float] = None) -> float:
    """
    Recompute a pending exit's ACTUAL settlement premium (2026-09-24,
    explicit user decision: "200ms Exit Delay", filled symmetrically to
    fill_delayed_entry above at whatever the next genuinely-new live tick
    shows after BN_EXIT_FILL_DELAY_MS — not the premium at the instant
    target/stop/time-scratch first triggered). Subtracts trade.spread_penalty
    from the fresh mark UNCONDITIONALLY (2026-10-02, explicit user decision
    — "Dynamic Spread Penalty replaces scratch_slippage_rs entirely"):
    every exit reason (TARGET/STOP/TIME_SCRATCH alike) crosses the spread on
    a real exit order, not just a forced time-scratch — simulates crossing
    the Bid.
    """
    expiry = datetime.fromisoformat(trade.expiry)
    T = time_to_expiry_years(now, expiry)
    iv = estimate_iv(bn_closes_lookback)
    safe_price = current_index_price if current_index_price > 0 else trade.entry_index_price
    bs = black_scholes(safe_price, trade.strike, T, cfg.BN_RISK_FREE_RATE, iv, trade.option_type)
    raw_premium = live_premium if live_premium is not None else bs["price"]
    return max(0.0, raw_premium - trade.spread_penalty)


def finalize_exit(trade: BNTrade, now: datetime, exit_index_price: float,
                  exit_premium: float) -> BNTrade:
    """
    Close `trade` in place and return it. Settlement is the OPTION PREMIUM
    P&L x lot size (unchanged from before this rewrite) — index_pnl_points
    is kept purely as a diagnostic.
    """
    trade.status = PositionStatus.CLOSED
    trade.exit_index_price = round(exit_index_price, 2)
    trade.exit_time = now.isoformat()
    trade.exit_premium = round(exit_premium, 2)
    trade.index_pnl_points = round(
        (exit_index_price - trade.entry_index_price) if trade.direction == "BUY"
        else (trade.entry_index_price - exit_index_price), 2)
    trade.pnl = round((trade.exit_premium - trade.entry_premium) * trade.lot_size, 2)
    return trade
