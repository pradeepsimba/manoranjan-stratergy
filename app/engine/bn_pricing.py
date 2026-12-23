from __future__ import annotations

"""
Bank Nifty options pricing — pure, stateless functions, no real option-chain
data anywhere. Strike/expiry/premium are entirely synthetic: a theoretical
Black-Scholes premium computed from the BankNifty SPOT price plus a realized-
volatility estimate off its own 5m closes. No live or historical option-market
data is fetched or needed (confirmed absent from both this repo's data source
and the c.html prototype this strategy is ported from).

Ported from c.html's getATMStrike/getNextExpiryDate/getTimeToExpiry/
estimateHistoricalVol/calcBlackScholes/normalCDF, with one deliberate
deviation: the IV estimator uses 5-minute bar-close log-returns instead of
c.html's per-tick price buffer, so the SAME function replays identically in
backtest (which only has bar closes, never a tick stream) and live.
"""

import math
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np

import app.config as cfg
from app.services import option_expiries

IST = ZoneInfo("Asia/Kolkata")

# Trading bars/year for annualizing 5m log-return volatility: ~75 five-minute
# bars per 375-minute NSE session × 252 trading days/year.
_BARS_PER_DAY = 75
_TRADING_DAYS_PER_YEAR = 252


def get_atm_strike(spot: float) -> int:
    """Nearest 100-point BankNifty strike (round-half-up — NOT Python's
    round(), which is banker's/round-half-to-even and would silently round
    an exact x?50.0 spot DOWN to the lower strike half the time, e.g.
    round(234.5)==234 not 235; found in review, 2026-09-25)."""
    return int(math.floor(spot / 100.0 + 0.5) * 100)


def get_itm_strike(spot: float, option_type: str, offset: float) -> int:
    """
    Deep-ITM strike, `offset` points away from spot on the side that keeps
    the contract in-the-money — CE: spot - offset (a strike below spot is
    ITM for a call); PE: spot + offset (a strike above spot is ITM for a
    put) — then rounded to the nearest real 100-point strike via
    get_atm_strike. offset<=0 is the literal exact-ATM case (no ITM claim
    either way).

    Nearest-rounding is safe (matches this function's original design) for
    any offset that's "large relative to the 100-point step" — true for
    every value this repo has ever actually used (BN_ITM_OFFSET_POINTS
    default 300). But offset became a Settings-page/backtest-override
    dynamic value 2026-10-02, and nearest-rounding is NOT safe for every
    value a user could now dial in: an offset strictly between 0 and half
    the strike step (0 < offset < 50) can round back past spot, e.g.
    spot=56460, offset=5 -> raw=56455 -> nearest-rounds to 56500, which is
    ABOVE spot — an OTM strike despite asking for "ITM, offset 5," silently
    defeating the deep-ITM premise the W-OBI filter and premium/target/stop
    sizing all assume (found in review). Guarded below: fall back to
    floor (CE) / ceil (PE) — guaranteed correct side regardless of offset
    size — ONLY when nearest-rounding would land on the wrong side of spot.
    For every offset this repo currently actually uses (300/150, both far
    outside the danger zone), nearest always already lands correctly, so
    this guard never changes the selected strike from before this fix.
    """
    if offset <= 0:
        return get_atm_strike(spot)
    raw = (spot - offset) if option_type == "CE" else (spot + offset)
    nearest = get_atm_strike(raw)
    if option_type == "CE" and nearest >= spot:
        return int(math.floor(raw / 100.0) * 100)
    if option_type == "PE" and nearest <= spot:
        return int(math.ceil(raw / 100.0) * 100)
    return nearest


def build_monthly_option_symbol(underlying: str, expiry: datetime, strike: int, option_type: str) -> str:
    """
    Real vendor MONTHLY option-instrument symbol, e.g. "BANKNIFTY26SEP56400CE"
    — UNDERLYING + 2-digit year + 3-letter uppercase month + strike + CE/PE,
    with NO day-of-month: a monthly contract's expiry day is implied/fixed
    (see get_next_expiry below), so NSE's real trading-symbol convention
    omits it entirely. Used for BankNifty, which NSE restricted to monthly/
    quarterly expiry only (discontinuing weekly contracts, effective
    2025-09-01 — see CLAUDE.md's "External dependencies" note and
    get_next_expiry below). Originally built for the now-removed (2026-09-22)
    real-option-LTP paper-trading feature; now feeds the live ATM CE/PE
    watchlist instead (live only, never called from backtest) — matches a
    real 2026-09-18 example row from a user-supplied
    vendor instrument-master export ("BANKNIFTY26SEP22300CE" — "26" is the
    YEAR there, not a day, a mis-read corrected 2026-09-19) but is still
    NOT independently confirmed against the live feed for a CURRENT
    contract — if a subscribed symbol never produces a real tick, suspect
    this format first (same gotcha class as the Kotak Bank naming issue).
    """
    prefix = option_expiries.symbol_prefix(underlying, expiry)   # the broker's own symbol prefix
    if prefix is not None:
        return f"{prefix}{strike}{option_type}"
    return f"{underlying}{expiry.strftime('%y%b').upper()}{strike}{option_type}"


def get_next_expiry(now: datetime) -> datetime:
    """
    BankNifty's real expiry: MONTHLY, on the LAST TUESDAY of the month,
    15:30 IST — NSE discontinued BankNifty weekly options and moved the
    monthly/quarterly expiry day from Thursday to Tuesday, both effective
    2025-09-01 (confirmed via web search 2026-09-19; see CLAUDE.md). If the
    current month's (holiday-adjusted — see _previous_trading_day) last
    Tuesday has already passed, rolls to next month's.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    broker = option_expiries.next_expiry(cfg.BN_OPTION_UNDERLYING, now)
    if broker is not None:
        return broker
    option_expiries.warn_fallback(cfg.BN_OPTION_UNDERLYING)
    expiry = _adjusted_last_tuesday_of_month(now.year, now.month)
    if now > expiry:
        year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
        expiry = _adjusted_last_tuesday_of_month(year, month)
    return expiry


def _last_tuesday_of_month(year: int, month: int) -> datetime:
    """15:30 IST on the last Tuesday of (year, month) — the NOMINAL expiry
    day, before any holiday adjustment (see _adjusted_last_tuesday_of_month).
    Also reused by nf_pricing._is_last_tuesday_of_month/_nominal_tuesday to
    identify which week's contract a (possibly holiday-adjusted) NF expiry
    nominally belongs to."""
    first_of_next = (datetime(year + 1, 1, 1, tzinfo=IST) if month == 12
                     else datetime(year, month + 1, 1, tzinfo=IST))
    last_day = first_of_next - timedelta(days=1)
    offset = (last_day.weekday() - 1) % 7   # Tuesday = 1
    last_tue = last_day - timedelta(days=offset)
    return last_tue.replace(hour=15, minute=30, second=0, microsecond=0)


def _previous_trading_day(d: date) -> date:
    """
    Walks `d` back to the nearest NSE trading day (2026-10-15, found in
    review — see cfg.NSE_TRADING_HOLIDAYS's own comment for the production
    incident this fixes). NSE shifts an expiry landing on a holiday to the
    PREVIOUS trading day, not the next one — confirmed via web search for
    the real 2026-10-20 Dussehra case (real expiry: Monday 2026-10-19).
    Shared by both bn_pricing.get_next_expiry (monthly) and
    nf_pricing.get_next_expiry (weekly) — this is shared calendar DATA, not
    the diverging weekly-vs-monthly cycle RULE those two functions
    deliberately keep separate (see nf_pricing.py's module docstring).
    """
    while d.weekday() >= 5 or d in cfg.NSE_TRADING_HOLIDAYS:
        d -= timedelta(days=1)
    return d


def _adjusted_last_tuesday_of_month(year: int, month: int) -> datetime:
    """15:30 IST on the last Tuesday of (year, month), shifted back to the
    nearest earlier real trading day if that Tuesday is an NSE holiday."""
    raw = _last_tuesday_of_month(year, month)
    adj_date = _previous_trading_day(raw.date())
    return datetime(adj_date.year, adj_date.month, adj_date.day, 15, 30, tzinfo=IST)


def time_to_expiry_years(now: datetime, expiry: datetime) -> float:
    """Calendar-day fraction of a year to expiry — matches c.html (365-day convention)."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=IST)
    seconds = (expiry - now).total_seconds()
    return max(0.0, seconds / (365.0 * 86400.0))


def normal_cdf(x: float) -> float:
    """Abramowitz & Stegun 7.1.26 approximation of the standard normal CDF."""
    a1, a2, a3, a4, a5 = (0.254829592, -0.284496736, 1.421413741,
                          -1.453152027, 1.061405429)
    p = 0.3275911
    sign = -1.0 if x < 0 else 1.0
    ax = abs(x) / math.sqrt(2.0)
    t = 1.0 / (1.0 + p * ax)
    y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * math.exp(-ax * ax)
    return 0.5 * (1.0 + sign * y)


def black_scholes(S: float, K: float, T: float, r: float, sigma: float,
                  option_type: str) -> dict:
    """
    Standard European Black-Scholes. `option_type` is "CE" (call) or "PE" (put).
    T<=0 (at/after expiry) degenerates to pure intrinsic value.
    Returns {"price", "delta", "gamma", "theta"} (theta per calendar day, ≤ 0).
    """
    is_call = option_type == "CE"
    if T <= 0 or sigma <= 0:
        if is_call:
            price, delta = max(0.0, S - K), (1.0 if S > K else 0.0)
        else:
            price, delta = max(0.0, K - S), (-1.0 if S < K else 0.0)
        return {"price": price, "delta": delta, "gamma": 0.0, "theta": 0.0}

    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t

    disc = math.exp(-r * T)
    if is_call:
        price = S * normal_cdf(d1) - K * disc * normal_cdf(d2)
        delta = normal_cdf(d1)
    else:
        price = K * disc * normal_cdf(-d2) - S * normal_cdf(-d1)
        delta = normal_cdf(d1) - 1.0
    price = max(0.0, price)

    phi_d1 = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    gamma = phi_d1 / (S * sigma * sqrt_t)

    if is_call:
        theta_annual = (-(S * phi_d1 * sigma) / (2 * sqrt_t) - r * K * disc * normal_cdf(d2))
    else:
        theta_annual = (-(S * phi_d1 * sigma) / (2 * sqrt_t) + r * K * disc * normal_cdf(-d2))
    theta = -abs(theta_annual / 365.0)

    return {"price": price, "delta": delta, "gamma": gamma, "theta": theta}


_IV_MEMO: dict = {}


def estimate_iv(closes: np.ndarray, manual_override: Optional[float] = None) -> float:
    """
    Realized-volatility IV proxy from 5m bar-close log-returns — used
    identically by live (fed in-memory candle closes) and backtest (fed
    bars [..t] only, no look-ahead). Clamped to [BN_IV_MIN, BN_IV_MAX].
    """
    if manual_override is not None:
        return manual_override
    if cfg.BN_IV_MANUAL_ENABLED:
        return float(cfg.BN_IV_MANUAL_VALUE)

    lookback = cfg.BN_IV_LOOKBACK_BARS
    tail = closes[-(lookback + 1):] if closes.size > lookback else closes
    if tail.size < 4:
        return float(cfg.BN_IV_DEFAULT)

    # Performance (2026-12-23): the input only changes when a 5m bar closes but this runs on every
    # engine pass; an exact-input memo (bytes of the tail + the settings that shape the result).
    memo_key = (tail.tobytes(), cfg.BN_IV_DEFAULT, cfg.BN_IV_MIN, cfg.BN_IV_MAX)
    hit = _IV_MEMO.get(memo_key)
    if hit is not None:
        return hit

    log_returns = np.diff(np.log(tail))
    log_returns = log_returns[np.isfinite(log_returns)]
    if log_returns.size < 3:
        return float(cfg.BN_IV_DEFAULT)

    std_per_bar = float(np.std(log_returns, ddof=1))
    annual_vol = std_per_bar * math.sqrt(_BARS_PER_DAY * _TRADING_DAYS_PER_YEAR)
    result = max(cfg.BN_IV_MIN, min(cfg.BN_IV_MAX, annual_vol))
    if len(_IV_MEMO) >= 64:
        _IV_MEMO.clear()
    _IV_MEMO[memo_key] = result
    return result
