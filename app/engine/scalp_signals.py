from __future__ import annotations

"""
Top-N weighted-basket VWAP-momentum signal — shared by BN and NF (see
cfg.BN_SCALP_BASKET/NF_SCALP_BASKET, each the top cfg.SCALP_BASKET_SIZE
constituents by index weight, renormalized to sum to 1.0).

VWAP deviation is computed from 5-MINUTE bar data (typical price × volume,
cumulative from session start), not raw tick-by-tick prices — a deliberate
deviation from a literal "real-time tick VWAP", for the same reason
app.engine.bn_pricing.estimate_iv already made an equivalent tradeoff for
realized volatility (see its own docstring): backtest only ever has 5m
OHLC bars, never a tick stream, so a tick-level VWAP could never be
replayed there. Using bar data for both live and backtest keeps them on
the exact same evaluate_entry implementation — this repo's hard "shared
decision core" convention (see CLAUDE.md).

Entry is evaluated every tick (2026-09-22, explicit user decision — see
compute_basket_reading's own ltp_by_token param below), not once per
newly-closed 5m bar as before that change — the SCORE itself is therefore a
continuously-updating tick value (via ltp_by_token), even though VWAP, its
other half, still only ever moves at 5m-bar-close granularity (see
ltp_by_token's own docstring for why that half can't be tick-level too).
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Tuple

from app.models import Candle


def session_vwap(candles: List[Candle], today: date) -> Optional[float]:
    """
    Typical-price VWAP — sum((H+L+C)/3 * volume) / sum(volume) — over
    `candles` restricted to bars whose start_time falls on `today`. None if
    there's no volume yet today (session just started, or a feed gap for
    this stock) — callers must treat that leg as having no data, not zero.
    Pure/stateless — no caching here; see _session_vwap_cached below for the
    memoized wrapper compute_basket_reading actually calls on its hot path.
    """
    pv = vol = 0.0
    prefix = today.isoformat()
    # Candle lists are strictly chronological, so today's bars are a SUFFIX: find where it starts by
    # walking back from the end (a handful of bars), then sum forward in the original order (identical
    # floating-point result to a full forward scan, without touching the ~300-bar history each time).
    first = len(candles)
    while first > 0 and candles[first - 1].start_time.startswith(prefix):
        first -= 1
    for i in range(first, len(candles)):
        c = candles[i]
        if c.volume <= 0:
            continue
        typical = (c.high + c.low + c.close) / 3.0 if (c.high and c.low) else c.close
        pv += typical * c.volume
        vol += c.volume
    return (pv / vol) if vol > 0 else None


# Per-token VWAP memoization (2026-10-03, performance pass — found in review:
# evaluate_entry/nf_evaluate_entry call compute_basket_reading on EVERY tick
# while no trade is open, which is nearly the entire session; each call did a
# full O(len(candles)) rescan — up to MAX_CANDLE_BUFFER=300 bars, ~4 trading
# days — for ALL 8 basket legs, even though only the ONE leg whose own tick
# just arrived has any new data; the other 7 legs' forming bar is byte-
# identical to the previous pass, so re-scanning their full history produced
# the exact same result every time). Candle lists are strictly chronological
# (CLAUDE.md) — only the LAST bar can ever be mutated in place (the
# in-progress one); every earlier bar is immutable once a newer one is
# appended. So a cheap fingerprint of just the last bar (plus the list
# length, to detect a brand-new bar appending) is sufficient to detect ANY
# change to a token's day-to-date VWAP inputs — no need to rescan the whole
# buffer just to find out nothing changed.
#
# Keyed by the TOKEN STRING, not id(candles) (the latter was tried and
# rejected here, found in review before shipping: scheduler.py's
# _tick_entries/_tick_entries_nf build `basket_candles[token] =
# list(st.candles_5m.get(token, []))` — a BRAND NEW list object on every
# single tick — so an id()-based key would never hit the cache at all,
# silently providing zero speedup). Keying by token is also the semantically
# correct choice, not just the effective one: st.candles_5m is ONE shared
# dict keyed by token across BOTH instruments (CLAUDE.md's "Hard
# conventions" — BN and NF baskets share ~11 real tokens), so a token's VWAP
# is the same real-world quantity regardless of which strategy is asking,
# and correctly reusing one cached value for both is a feature, not a risk
# of cross-contamination. Backtest safety: each spawned day-worker PROCESS
# gets its own fresh, empty cache (separate interpreters, no shared memory)
# and every call's last bar carries a real, date-stamped start_time, so a
# fingerprint can never coincidentally match across two different simulated
# days or two different gidx positions within the same day.
# Live-only caveat (found in review, 2026-10-03): the invalidation proof
# above covers the INCREMENTAL live-tick mutation path only. scheduler.
# _load_all_historical() does a WHOLE-LIST REPLACE of a token's candles_5m
# entry at 09:15 WAIT_ZONE/15:30 EOD, which could in principle change an
# EARLIER bar's content while leaving an identical last-bar fingerprint
# (e.g. a vendor backfill revision) — not something this fingerprint alone
# could detect. Closed by having _load_all_historical explicitly evict each
# reloaded token from this cache right after replacing it, rather than
# relying on the fingerprint to catch a whole-list replace.
_vwap_cache: Dict[str, Tuple[tuple, Optional[float]]] = {}


def _session_vwap_cached(token: str, candles: List[Candle], today: date) -> Optional[float]:
    if not candles:
        return None
    last = candles[-1]
    # `today` is part of the key: the same candle list means "no bar today" (VWAP None) on one day
    # and would otherwise return the previous day's cached VWAP on the next.
    fingerprint = (today, len(candles), last.start_time, last.volume, last.close, last.high, last.low)
    cached = _vwap_cache.get(token)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    vwap = _session_vwap_incremental(token, candles, today)
    _vwap_cache[token] = (fingerprint, vwap)
    return vwap


# Closed-bar partial sums per token: (key, pv, vol). Only the LAST bar of a candle list is ever mutated (see
# the long note above), so the sums over the closed bars before it can be reused while the forming bar moves.
_closed_sums: Dict[str, Tuple[tuple, float, float]] = {}


def _bar_pv(c: Candle) -> Tuple[float, float]:
    """(typical*volume, volume) of one bar, or (0, 0) when it carries no volume - exactly session_vwap's per-bar step."""
    if c.volume <= 0:
        return 0.0, 0.0
    typical = (c.high + c.low + c.close) / 3.0 if (c.high and c.low) else c.close
    return typical * c.volume, c.volume


def _session_vwap_incremental(token: str, candles: List[Candle], today: date) -> Optional[float]:
    """Same value as session_vwap() (bit-identical: the same additions in the same order), but the
    sum over today's CLOSED bars is cached and only the forming last bar is added each time."""
    prefix = today.isoformat()
    n = len(candles)
    first = n
    while first > 0 and candles[first - 1].start_time.startswith(prefix):
        first -= 1
    if first >= n:
        return None                                    # no bar today
    last_closed = n - 1                                # index one past the last closed bar (the forming bar is n-1)
    if last_closed > first:
        lc = candles[last_closed - 1]
        key = (prefix, last_closed - first, candles[first].start_time, lc.start_time, lc.volume, lc.close, lc.high, lc.low)
        hit = _closed_sums.get(token)
        if hit is not None and hit[0] == key:
            pv, vol = hit[1], hit[2]
        else:
            pv = vol = 0.0
            for i in range(first, last_closed):
                bpv, bvol = _bar_pv(candles[i])
                if bvol:
                    pv += bpv
                    vol += bvol
            _closed_sums[token] = (key, pv, vol)
    else:
        pv = vol = 0.0
    bpv, bvol = _bar_pv(candles[n - 1])
    if bvol:
        pv += bpv
        vol += bvol
    return (pv / vol) if vol > 0 else None


@dataclass(slots=True)
class BasketLeg:
    name:          str
    token:         str
    weight:        float
    vwap:          Optional[float]
    ltp:           Optional[float]
    deviation_pct: Optional[float]   # (ltp - vwap) / vwap * 100


@dataclass(slots=True)
class BasketReading:
    legs:             List[BasketLeg] = field(default_factory=list)
    score:            float           = 0.0    # weighted sum of deviation_pct across legs with data
    top2_direction_ok: bool           = False   # the 2 heaviest-weighted legs both agree with score's sign
    top2_names:       Tuple[str, str] = ("", "")


def compute_basket_reading(
    basket: Dict[str, float],
    candles_by_token: Dict[str, List[Candle]],
    name_by_token: Dict[str, str],
    today: date,
    ltp_by_token: Optional[Dict[str, float]] = None,
) -> BasketReading:
    """
    basket: {token: weight}, already renormalized to sum 1.0 (see
        cfg.BN_SCALP_BASKET/NF_SCALP_BASKET).
    candles_by_token: this basket's own tokens' 5m candles for TODAY (may
        include the still-forming bar — session_vwap only filters by date,
        it doesn't care whether the last bar is closed).
    ltp_by_token: live current price per token (2026-09-22, explicit user
        decision — entry is now evaluated every tick, not once per closed
        bar). The live scheduler passes this from st.ltp/st.bn_index_ltp so
        the score reacts to the CURRENT price instantly; VWAP itself still
        comes from 5m bar history either way (a session-to-date average
        can't be tick-level without a whole new tick-accumulation pipeline
        — see this module's docstring). Backtest omits this entirely (it
        has no tick stream), falling back to the leg's last bar close —
        this is the one deliberate, CALLER-level live/backtest divergence
        this function allows, matching the class of divergence CLAUDE.md's
        "shared decision core" convention already permits for touch
        resolution.
    """
    legs: List[BasketLeg] = []
    score = 0.0
    for token, weight in basket.items():
        name = name_by_token.get(token, token)
        candles = candles_by_token.get(token) or []
        vwap = _session_vwap_cached(token, candles, today)
        ltp = (ltp_by_token or {}).get(token) or (candles[-1].close if candles else None)
        dev: Optional[float] = None
        if vwap and vwap > 0 and ltp:
            dev = (ltp - vwap) / vwap * 100.0
            score += weight * dev
        legs.append(BasketLeg(name=name, token=token, weight=weight,
                              vwap=vwap, ltp=ltp, deviation_pct=dev))

    top2 = sorted(legs, key=lambda l: -l.weight)[:2]
    top2_names = (top2[0].name, top2[1].name) if len(top2) == 2 else ("", "")
    if score > 0:
        top2_ok = len(top2) == 2 and all(l.deviation_pct is not None and l.deviation_pct > 0 for l in top2)
    elif score < 0:
        top2_ok = len(top2) == 2 and all(l.deviation_pct is not None and l.deviation_pct < 0 for l in top2)
    else:
        top2_ok = False

    return BasketReading(legs=legs, score=score, top2_direction_ok=top2_ok, top2_names=top2_names)
