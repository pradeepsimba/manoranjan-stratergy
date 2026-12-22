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

COMBO_SETS = {"stage1": STAGE1}


def full_params(combo: dict) -> dict:
    p = dict(PINNED_BASE)
    p.update(combo["changes"])
    return p


def combo_id(combo: dict) -> str:
    """Stable id of the EFFECTIVE settings (base + changes) so renaming a label never re-runs, and editing a value does."""
    blob = json.dumps({"v": BASE_VERSION, "p": full_params(combo)}, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]
