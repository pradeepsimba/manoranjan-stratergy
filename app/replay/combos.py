"""
Settings combinations the sweep compares (edit this file; the sweep picks up new/changed combinations by itself and
back-fills them over every complete recorded day).

Every combination is PINNED_BASE + its own changes, applied on top of the code defaults and NOT on top of whatever the
day was recorded with, so a result depends only on (the combination, that day's recorded market data) - changing the live
settings later does not silently change what an old combination means.

PINNED_BASE reproduces the live app's settings as of 2026-12-22 (stored rows in app_settings + code defaults). `baseline`
is therefore "what the live app would have done" and every other combination is one deliberate change from it.

Keys are cfg attribute names: dynamic ones (the Settings page) and static ones (score threshold, agreeing weight) both work
in the replay; both instruments (BN_/NF_) are changed together unless a combination says otherwise.

NOTE the backend only publishes real option prices for ATM +/- 7 strikes (+ the ITM ladder); an ITM offset above ~500 BN /
~250 NF points lands outside that, the replay then reports `no_price_passes` and the combination looks like "no trades".
"""
from __future__ import annotations

import hashlib
import json
from typing import Dict, List

BASE_VERSION = 1

PINNED_BASE: Dict[str, object] = {
    # Scalp timing
    "SCAN_START_HOUR": 9, "SCAN_START_MIN": 30, "CUTOFF_HOUR": 15, "CUTOFF_MIN": 0,
    "SCALP_WINDOW1_START_HOUR": 10, "SCALP_WINDOW1_START_MIN": 0, "SCALP_WINDOW1_END_HOUR": 11, "SCALP_WINDOW1_END_MIN": 15,
    "SCALP_WINDOW2_START_HOUR": 14, "SCALP_WINDOW2_START_MIN": 44, "SCALP_WINDOW2_END_HOUR": 14, "SCALP_WINDOW2_END_MIN": 45,
    "SCALP_MAX_TRADES_PER_DAY": 10,
    "BN_SCALP_COOLDOWN_S": 60.0, "NF_SCALP_COOLDOWN_S": 60.0,
    "BN_SCALP_TARGET_RS": 6.0, "NF_SCALP_TARGET_RS": 6.0,
    "BN_SCALP_STOP_RS": 4.0, "NF_SCALP_STOP_RS": 4.0,
    "BN_SCALP_TIME_STOP_S": 12.0, "NF_SCALP_TIME_STOP_S": 12.0,
    "BN_REQUIRE_AGAINST_TREND": True, "NF_REQUIRE_AGAINST_TREND": True,
    "BN_REQUIRE_WITH_TREND": False, "NF_REQUIRE_WITH_TREND": False,
    "BN_REQUIRE_MIN_VOLATILITY": True, "NF_REQUIRE_MIN_VOLATILITY": True,
    "BN_ITM_OFFSET_POINTS": 300.0, "NF_ITM_OFFSET_POINTS": 150.0,
    "BN_SPREAD_PENALTY_RS": 1.0, "NF_SPREAD_PENALTY_RS": 1.0,
    # Static (restart-only in the live app)
    "BN_SCALP_SCORE_THRESHOLD": 0.30, "NF_SCALP_SCORE_THRESHOLD": 0.30,
    "BN_SCALP_AGREEING_WEIGHT_MIN": 0.60, "NF_SCALP_AGREEING_WEIGHT_MIN": 0.60,
}


def _both(key_suffix: str, value) -> dict:
    return {f"BN_{key_suffix}": value, f"NF_{key_suffix}": value}


def _c(label: str, **changes) -> dict:
    return {"label": label, "changes": changes}


# Stage 1: one change at a time from the baseline (about 30 runs per day).
STAGE1: List[dict] = [
    _c("baseline"),
    # entry strength
    _c("thr_0.20", **_both("SCALP_SCORE_THRESHOLD", 0.20)),
    _c("thr_0.25", **_both("SCALP_SCORE_THRESHOLD", 0.25)),
    _c("thr_0.40", **_both("SCALP_SCORE_THRESHOLD", 0.40)),
    _c("thr_0.50", **_both("SCALP_SCORE_THRESHOLD", 0.50)),
    _c("agree_0.50", **_both("SCALP_AGREEING_WEIGHT_MIN", 0.50)),
    _c("agree_0.70", **_both("SCALP_AGREEING_WEIGHT_MIN", 0.70)),
    # bracket
    _c("tgt4_stop3", **_both("SCALP_TARGET_RS", 4.0), **_both("SCALP_STOP_RS", 3.0)),
    _c("tgt5_stop3", **_both("SCALP_TARGET_RS", 5.0), **_both("SCALP_STOP_RS", 3.0)),
    _c("tgt8_stop4", **_both("SCALP_TARGET_RS", 8.0), **_both("SCALP_STOP_RS", 4.0)),
    _c("tgt8_stop6", **_both("SCALP_TARGET_RS", 8.0), **_both("SCALP_STOP_RS", 6.0)),
    _c("tgt10_stop5", **_both("SCALP_TARGET_RS", 10.0), **_both("SCALP_STOP_RS", 5.0)),
    _c("tgt6_stop6", **_both("SCALP_TARGET_RS", 6.0), **_both("SCALP_STOP_RS", 6.0)),
    _c("timestop_6s", **_both("SCALP_TIME_STOP_S", 6.0)),
    _c("timestop_20s", **_both("SCALP_TIME_STOP_S", 20.0)),
    _c("timestop_30s", **_both("SCALP_TIME_STOP_S", 30.0)),
    # trade spacing / count
    _c("cooldown_30", **_both("SCALP_COOLDOWN_S", 30.0)),
    _c("cooldown_120", **_both("SCALP_COOLDOWN_S", 120.0)),
    _c("cooldown_300", **_both("SCALP_COOLDOWN_S", 300.0)),
    _c("cap_5", SCALP_MAX_TRADES_PER_DAY=5),
    _c("cap_100", SCALP_MAX_TRADES_PER_DAY=100),
    # filters
    _c("with_trend_only", **_both("REQUIRE_AGAINST_TREND", False), **_both("REQUIRE_WITH_TREND", True)),
    _c("no_trend_filter", **_both("REQUIRE_AGAINST_TREND", False)),
    _c("no_flat_filter", **_both("REQUIRE_MIN_VOLATILITY", False)),
    # when
    _c("windows_default", SCALP_WINDOW1_START_HOUR=9, SCALP_WINDOW1_START_MIN=45,
       SCALP_WINDOW2_START_HOUR=13, SCALP_WINDOW2_START_MIN=45),
    _c("window1_only_0945", SCALP_WINDOW1_START_HOUR=9, SCALP_WINDOW1_START_MIN=45),
    # strike
    _c("itm_offset_small", BN_ITM_OFFSET_POINTS=200.0, NF_ITM_OFFSET_POINTS=100.0),
    _c("itm_offset_large", BN_ITM_OFFSET_POINTS=400.0, NF_ITM_OFFSET_POINTS=200.0),
    # execution cost (what-if the simulated spread were smaller / larger)
    _c("spread_0.5", **_both("SPREAD_PENALTY_RS", 0.5)),
    _c("spread_1.5", **_both("SPREAD_PENALTY_RS", 1.5)),
]

def full_params(combo: dict) -> dict:
    p = dict(PINNED_BASE)
    p.update(combo["changes"])
    return p


def combo_id(combo: dict) -> str:
    """Stable id of the EFFECTIVE settings (base + changes) so renaming a label never re-runs, and editing a value does."""
    blob = json.dumps({"v": BASE_VERSION, "p": full_params(combo)}, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


# ───────────── all dials: one at a time + random mixes (added 2026-12-26) ─────────────
#
# DIALS = every trading setting of the Settings page (BankNifty and Nifty changed together) plus the two fixed in code, each
# with a short list of values. The FIRST value of every dial is NOT special: the dial's base value is the one whose changes
# are {} (it reproduces PINNED_BASE). "dials" = the baseline + every dial moved to each of its other values, one at a time.
# "mix" = random mixes: half "local" (2-4 dials moved) and half "wide" (every dial picked at random). The mixes are seeded
# (SWEEP_RANDOM_SEED), so the list is the same on every start and a bigger SWEEP_RANDOM_N only ADDS combinations.
# Only combinations the Settings page would accept are generated (see `_valid`). combo_id depends on the effective
# settings only, so a combination that equals an older one (stage1) keeps its finished results.

def _hm(h: int, m: int, name: str) -> dict:
    return {f"{name}_HOUR": h, f"{name}_MIN": m}


def _w2(s_h, s_m, e_h, e_m) -> dict:
    return {**_hm(s_h, s_m, "SCALP_WINDOW2_START"), **_hm(e_h, e_m, "SCALP_WINDOW2_END")}


DIALS: List[tuple] = [
    # name, [(tag, changes), ...]  (the tag with changes {} is the live/base value)
    ("scan_start", [("0920", _hm(9, 20, "SCAN_START")), ("0930", {}), ("0945", _hm(9, 45, "SCAN_START"))]),
    ("cutoff", [("1445", _hm(14, 45, "CUTOFF")), ("1500", {}), ("1515", _hm(15, 15, "CUTOFF"))]),
    ("win1_start", [("0945", _hm(9, 45, "SCALP_WINDOW1_START")), ("1000", {}), ("1015", _hm(10, 15, "SCALP_WINDOW1_START"))]),
    ("win1_end", [("1045", _hm(10, 45, "SCALP_WINDOW1_END")), ("1115", {}), ("1145", _hm(11, 45, "SCALP_WINDOW1_END"))]),
    ("win2", [("1444-1445", {}), ("1345-1445", _w2(13, 45, 14, 45)), ("1315-1415", _w2(13, 15, 14, 15)),
              ("1400-1500", _w2(14, 0, 15, 0))]),
    ("time_stop_s", [(str(v), {} if v == 12 else _both("SCALP_TIME_STOP_S", float(v))) for v in (6, 12, 20, 30)]),
    ("cooldown_s", [(str(v), {} if v == 60 else _both("SCALP_COOLDOWN_S", float(v))) for v in (30, 60, 120, 300)]),
    ("target_rs", [(str(v), {} if v == 6 else _both("SCALP_TARGET_RS", float(v))) for v in (4, 5, 6, 8, 10)]),
    ("stop_rs", [(str(v), {} if v == 4 else _both("SCALP_STOP_RS", float(v))) for v in (3, 4, 5, 6)]),
    ("max_trades", [(str(v), {} if v == 10 else {"SCALP_MAX_TRADES_PER_DAY": v}) for v in (5, 10, 100)]),
    ("trend_mode", [("against", {}), ("with", {**_both("REQUIRE_AGAINST_TREND", False), **_both("REQUIRE_WITH_TREND", True)}),
                    ("none", _both("REQUIRE_AGAINST_TREND", False))]),
    ("flat_filter", [("on", {}), ("off", _both("REQUIRE_MIN_VOLATILITY", False))]),
    ("min_range", [("10/5", {"BN_MIN_VOLATILITY_PTS": 10.0, "NF_MIN_VOLATILITY_PTS": 5.0}), ("20/10", {}),
                   ("30/15", {"BN_MIN_VOLATILITY_PTS": 30.0, "NF_MIN_VOLATILITY_PTS": 15.0}),
                   ("40/20", {"BN_MIN_VOLATILITY_PTS": 40.0, "NF_MIN_VOLATILITY_PTS": 20.0})]),
    ("entry_delay_ms", [(str(v), {} if v == 300 else _both("ENTRY_FILL_DELAY_MS", float(v))) for v in (0, 150, 300, 600)]),
    ("exit_delay_ms", [(str(v), {} if v == 200 else _both("EXIT_FILL_DELAY_MS", float(v))) for v in (0, 100, 200, 400)]),
    ("fill_max_wait_ms", [(str(v), {} if v == 1500 else _both("FILL_MAX_WAIT_MS", float(v))) for v in (750, 1500, 3000)]),
    ("real_prices", [("on", {}), ("off", {"USE_REAL_OPTION_PRICES": False})]),
    ("price_max_age_s", [(str(v), {} if v == 20 else {"OPTION_PRICE_MAX_AGE_S": float(v)}) for v in (5, 20, 60)]),
    ("itm_offset", [("200/100", {"BN_ITM_OFFSET_POINTS": 200.0, "NF_ITM_OFFSET_POINTS": 100.0}), ("300/150", {}),
                    ("400/200", {"BN_ITM_OFFSET_POINTS": 400.0, "NF_ITM_OFFSET_POINTS": 200.0})]),
    ("spread_rs", [(str(v), {} if v == 1.0 else _both("SPREAD_PENALTY_RS", v)) for v in (0.5, 1.0, 1.5)]),
    ("threshold", [(f"{v:.2f}", {} if v == 0.30 else _both("SCALP_SCORE_THRESHOLD", v)) for v in (0.20, 0.25, 0.30, 0.40, 0.50)]),
    ("agree_weight", [(f"{v:.2f}", {} if v == 0.60 else _both("SCALP_AGREEING_WEIGHT_MIN", v)) for v in (0.50, 0.60, 0.70)]),
]


def _t(params: dict, name: str) -> int:
    return int(params[f"{name}_HOUR"]) * 60 + int(params[f"{name}_MIN"])


def _valid(p: dict) -> bool:
    """The rules the Settings page enforces (validate_scalp_windows), plus stop > spread penalty."""
    scan, cutoff = _t(p, "SCAN_START"), _t(p, "CUTOFF")
    w1s, w1e = _t(p, "SCALP_WINDOW1_START"), _t(p, "SCALP_WINDOW1_END")
    w2s, w2e = _t(p, "SCALP_WINDOW2_START"), _t(p, "SCALP_WINDOW2_END")
    if not (scan < cutoff < 15 * 60 + 30):
        return False
    if not (w1s < w1e <= w2s < w2e <= cutoff):
        return False
    if p["BN_REQUIRE_AGAINST_TREND"] and p["BN_REQUIRE_WITH_TREND"]:
        return False
    return p["BN_SCALP_STOP_RS"] > p["BN_SPREAD_PENALTY_RS"] and p["NF_SCALP_STOP_RS"] > p["NF_SPREAD_PENALTY_RS"]


def _dial_combo(label: str, picks: Dict[str, int]) -> dict:
    changes: dict = {}
    for name, values in DIALS:
        changes.update(values[picks.get(name, _base_index(values))][1])
    return {"label": label, "changes": changes}


def _base_index(values) -> int:
    return next(i for i, (_tag, ch) in enumerate(values) if not ch)


def build_dials() -> List[dict]:
    """Baseline + every dial moved to each of its other values (invalid ones skipped)."""
    out = [_c("baseline")]
    for name, values in DIALS:
        b = _base_index(values)
        for i, (tag, _ch) in enumerate(values):
            if i == b:
                continue
            c = _dial_combo(f"{name}={tag}", {name: i})
            if _valid(full_params(c)):
                out.append(c)
    return out


def build_mix(n: int, seed: int = 20261226) -> List[dict]:
    """n random combinations (deterministic for a seed): alternately local (2-4 dials moved) and wide (all dials random)."""
    import random
    rng = random.Random(seed)
    seen = {combo_id(c) for c in build_dials()}
    out: List[dict] = []
    tries = 0
    while len(out) < n and tries < n * 200:
        tries += 1
        local = len(out) % 2 == 0
        if local:
            moved = rng.sample(range(len(DIALS)), rng.randint(2, 4))
            picks = {}
            for di in moved:
                name, values = DIALS[di]
                b = _base_index(values)
                picks[name] = rng.choice([i for i in range(len(values)) if i != b])
        else:
            picks = {name: rng.randrange(len(values)) for name, values in DIALS}
        c = _dial_combo(f"mix_{len(out) + 1:03d}", picks)
        cid = combo_id(c)
        if cid in seen or not _valid(full_params(c)):
            continue
        seen.add(cid)
        out.append(c)
    return out


def _random_n() -> int:
    import os
    try:
        return max(0, min(5000, int(os.environ.get("SWEEP_RANDOM_N", "300"))))
    except ValueError:
        return 300


def _random_seed() -> int:
    import os
    try:
        return int(os.environ.get("SWEEP_RANDOM_SEED", "20261226"))
    except ValueError:
        return 20261226


_DIALS = build_dials()
_MIX = build_mix(_random_n(), _random_seed())

COMBO_SETS = {
    "stage1": STAGE1,
    "dials": _DIALS,                                   # baseline + every dial one at a time (about 55 runs per day)
    "mix": [_DIALS[0]] + _MIX,                         # baseline + random mixes (SWEEP_RANDOM_N, default 300)
    "all": _DIALS + _MIX,                              # both
}
