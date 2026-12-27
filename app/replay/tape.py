"""
Market "tape" of one day for the GPU simulator (added 2026-12-27).

Most of a replay run depends only on the MARKET, not on the settings combination: the basket score and agreeing weights, the
day colour, the recent index range, the index prices and tick counters, and every option price. This module records those
from the REAL replay engine once per day (an observe-only run: entries switched off, windows open all day so the engine
passes exactly as it does inside a trading window) and stores them compactly. The GPU simulator (`gpusim.py`) then only has
to run the part that depends on the settings (gates + the trade bracket) over this tape, for millions of combinations.

Which rows are kept: every engine pass at which either basket score reaches `CAND_SCORE` (below the lowest entry
threshold any combination uses) and every pass during the `KEEP_MS` after such a pass (enough for the longest exit), plus
the first and last pass of the day. All other passes cannot start a trade for any combination, so they are dropped.

The option table depends on the ITM offset (the engine subscribes the strikes around the traded one), so one tape is recorded
per ITM-offset pair (`bn_offset`, `nf_offset`).

Nothing in the live app imports this module.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional

import numpy as np

CAND_SCORE = 0.15           # below the smallest entry threshold in combos.DIALS (0.20)
KEEP_MS = 120_000           # rows kept after a candidate pass (longest exit: 30 s time-stop + delays + waits)
TAPE_VERSION = 1
_OPT_RE = re.compile(r"^(BANKNIFTY|NIFTY)\w*?(\d{5})(CE|PE)$")
COLOR = {"": 0, "GREEN": 1, "RED": 2, "FLAT": 3}


def observe_overrides(bn_offset: float, nf_offset: float) -> Dict[str, Any]:
    """Settings of an observe run: PINNED_BASE with entries off and the windows open all day."""
    from app.replay import combos
    p = dict(combos.PINNED_BASE)
    p.update({
        "SCAN_START_HOUR": 9, "SCAN_START_MIN": 15, "CUTOFF_HOUR": 15, "CUTOFF_MIN": 29,
        "SCALP_WINDOW1_START_HOUR": 9, "SCALP_WINDOW1_START_MIN": 15, "SCALP_WINDOW1_END_HOUR": 15, "SCALP_WINDOW1_END_MIN": 29,
        "SCALP_WINDOW2_START_HOUR": 15, "SCALP_WINDOW2_START_MIN": 29, "SCALP_WINDOW2_END_HOUR": 15, "SCALP_WINDOW2_END_MIN": 29,
        "BN_SCALP_SCORE_THRESHOLD": 99.0, "NF_SCALP_SCORE_THRESHOLD": 99.0,
        "BN_ITM_OFFSET_POINTS": float(bn_offset), "NF_ITM_OFFSET_POINTS": float(nf_offset),
        "SCALP_MAX_TRADES_PER_DAY": 200,
    })
    return p


class TapeRecorder:
    def __init__(self, day: str):
        self.day = day
        self.rows: List[list] = []
        self.opts: List[Dict[tuple, tuple]] = []
        self.until = -1
        self.n_passes = 0
        self.last: Dict[str, Optional[tuple]] = {"bn": None, "nf": None}
        self._restore: List[tuple] = []

    # -- capture of the real basket reading (called once per instrument per pass by evaluate_entry) --
    def install(self) -> None:
        from app.engine import bn_entry_exit, nf_entry_exit, scalp_signals
        import app.config as cfg
        real = scalp_signals.compute_basket_reading
        rec = self

        def spy(basket, candles_by_token, name_by_token, today, ltp_by_token=None):
            rd = real(basket, candles_by_token, name_by_token, today, ltp_by_token=ltp_by_token)
            ab = sum(l.weight for l in rd.legs if l.deviation_pct is not None and l.deviation_pct > 0)
            asell = sum(l.weight for l in rd.legs if l.deviation_pct is not None and l.deviation_pct < 0)
            key = "bn" if basket is cfg.BN_SCALP_BASKET else ("nf" if basket is cfg.NF_SCALP_BASKET else None)
            if key:
                rec.last[key] = (float(rd.score), float(ab), float(asell))
            return rd
        for mod in (bn_entry_exit, nf_entry_exit):
            self._restore.append((mod, mod.compute_basket_reading))
            mod.compute_basket_reading = spy

    def uninstall(self) -> None:
        for mod, fn in self._restore:
            mod.compute_basket_reading = fn
        self._restore = []

    # -- hook called by engine.run_day after every pass --
    def on_pass(self, clock, st) -> None:
        from app.engine.risk_guardrails import day_candle_color
        self.n_passes += 1
        t = int(clock.ms)
        bn, nf = self.last["bn"], self.last["nf"]
        self.last = {"bn": None, "nf": None}
        cand = (bn is not None and abs(bn[0]) >= CAND_SCORE) or (nf is not None and abs(nf[0]) >= CAND_SCORE)
        if cand:
            self.until = t + KEEP_MS
        if not (t <= self.until or not self.rows):
            return
        with st._bn_index_lock:
            bc = list(st.bn_index_candles_5m)
        with st._nf_index_lock:
            nc = list(st.nf_index_candles_5m)

        def rng(c):
            closed = c[-4:-1]
            return (max(x.high for x in closed) - min(x.low for x in closed)) if len(closed) >= 3 else math.nan
        bl, nl = float(st.bn_index_ltp), float(st.nf_index_ltp)
        bn = bn or (0.0, 0.0, 0.0)
        nf = nf or (0.0, 0.0, 0.0)
        self.rows.append([t, bl, nl, int(st.bn_index_tick_seq), int(st.nf_index_tick_seq), 1 if st.live_feed_ok else 0,
                          bn[0], bn[1], bn[2], nf[0], nf[1], nf[2],
                          COLOR.get(day_candle_color(bc, bl, self.day), 0), COLOR.get(day_candle_color(nc, nl, self.day), 0),
                          rng(bc), rng(nc), len(bc), len(nc)])
        snap: Dict[tuple, tuple] = {}
        for sym, (ltp, stamp) in st.opt_ltp.items():
            m = _OPT_RE.match(sym)
            if not m:
                continue
            snap[(0 if m.group(1) == "BANKNIFTY" else 1, 0 if m.group(3) == "CE" else 1, int(m.group(2)))] = (float(ltp), int(round(stamp * 1000)))
        self.opts.append(snap)

    def finish(self, clock, st) -> None:
        """Make sure the very last state of the day is on the tape (square-off price)."""
        self.until = 1 << 60
        self.on_pass(clock, st)

    # -- arrays --
    def arrays(self, meta: Dict[str, Any]) -> Dict[str, np.ndarray]:
        rows = np.array(self.rows, dtype=np.float64)
        out: Dict[str, np.ndarray] = {
            "t": rows[:, 0].astype(np.int64), "bn_ltp": rows[:, 1], "nf_ltp": rows[:, 2],
            "bn_seq": rows[:, 3].astype(np.int64), "nf_seq": rows[:, 4].astype(np.int64), "feed_ok": rows[:, 5].astype(np.int8),
            "bn_score": rows[:, 6], "bn_agree_buy": rows[:, 7], "bn_agree_sell": rows[:, 8],
            "nf_score": rows[:, 9], "nf_agree_buy": rows[:, 10], "nf_agree_sell": rows[:, 11],
            "bn_color": rows[:, 12].astype(np.int8), "nf_color": rows[:, 13].astype(np.int8),
            "bn_range": rows[:, 14], "nf_range": rows[:, 15], "bn_bars": rows[:, 16].astype(np.int32), "nf_bars": rows[:, 17].astype(np.int32),
        }
        R = len(self.rows)
        for inst, name, step in ((0, "bn", 100), (1, "nf", 50)):
            strikes = sorted({k[2] for o in self.opts for k in o if k[0] == inst})
            if not strikes:
                lo = hi = 0
            else:
                lo, hi = strikes[0], strikes[-1]
            n = (hi - lo) // step + 1
            px = np.full((R, 2, n), np.nan)
            stp = np.full((R, 2, n), -1, dtype=np.int64)
            for r, o in enumerate(self.opts):
                for (i, ty, k), (p, s) in o.items():
                    if i == inst and (k - lo) % step == 0:
                        px[r, ty, (k - lo) // step] = p
                        stp[r, ty, (k - lo) // step] = s
            out[f"{name}_opt_px"] = px
            out[f"{name}_opt_stamp"] = stp
            out[f"{name}_strike_lo"] = np.array([lo], dtype=np.int64)
        out["meta_json"] = np.frombuffer(__import__("json").dumps(meta).encode(), dtype=np.uint8)
        return out


def observe_day(cache_dir: str, day: str, index_hist: dict, bn_offset: float, nf_offset: float, out_path: str) -> dict:
    """Run in its OWN process (the engine allows one run per process). Writes the tape .npz and returns a small summary."""
    import numpy as _np
    from app.replay import daydata, engine
    data = daydata.load_day_cache(cache_dir, day)
    rec = TapeRecorder(day)
    rec.install()
    holder: Dict[str, Any] = {}

    def hook(clock, st):
        holder["last"] = (clock, st)
        rec.on_pass(clock, st)
    try:
        res = engine.run_day_sync(data, index_hist, observe_overrides(bn_offset, nf_offset), exact=False,
                                  use_recorded_settings=False, quiet=True, on_pass=hook)
    finally:
        rec.uninstall()
    if "last" in holder:
        rec.finish(*holder["last"])
    meta = {"version": TAPE_VERSION, "day": day, "bn_offset": bn_offset, "nf_offset": nf_offset,
            "engine_version": res["engine_version"], "passes": rec.n_passes, "rows": len(rec.rows),
            "engine_errors": res["errors"], "n_trades_in_observe_run": res["n_trades"]}
    _np.savez_compressed(out_path, **rec.arrays(meta))
    return meta
