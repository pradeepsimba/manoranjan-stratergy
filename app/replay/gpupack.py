"""
Reading and packing of a recorded tape for the kernel (added 2026-12-27). numpy only, no imports from the app: the Colab
notebook embeds this file (lines ending in `# EMBED-SKIP` are dropped there; the names they import are defined by the embedded
gpukernel text).

`Tape`       a tape .npz (see tape.py) with the lookups the scalar reference simulator (gpusim.py) uses.
`pack_tape`  tape -> the arrays of the kernel (gpukernel.py); the ITM offsets are baked into the signal-strike columns.
"""
from __future__ import annotations

import io
import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np

from app.replay.gpukernel import (NC, R_TOD, R_FEED, R_INST0, R_INSTN, RI_LTP, RI_SEQ, RI_SCORE, RI_AGB, RI_AGS,  # EMBED-SKIP
                                  RI_COLOR, RI_RANGE, RI_BARS, RI_BUY_PX, RI_SELL_PX)  # EMBED-SKIP

IST = timezone(timedelta(hours=5, minutes=30))
LOT = {0: 30.0, 1: 65.0}            # BN_LOT_SIZE / NF_LOT_SIZE (the spec carries the real values; checked against cfg in the tests)
STEP = {0: 100, 1: 50}


class Tape:
    def __init__(self, path_or_arrays):
        if isinstance(path_or_arrays, (bytes, bytearray)):
            path_or_arrays = io.BytesIO(path_or_arrays)
        a = np.load(path_or_arrays) if isinstance(path_or_arrays, (str, io.IOBase)) else path_or_arrays
        self.a = {k: a[k] for k in a.files} if hasattr(a, "files") else dict(a)
        self.meta = json.loads(bytes(self.a["meta_json"].tolist()).decode())
        y, m, d = (int(x) for x in self.meta["day"].split("-"))
        self.day_start_ms = int(datetime(y, m, d, tzinfo=IST).timestamp() * 1000)
        self.t = self.a["t"]
        self.R = len(self.t)
        self.tod = self.t - self.day_start_ms

    def opt(self, inst: int, ty: int, strike: int, r: int):
        """(price, stamp_ms) of the option at row r, or (None, None) if the tape has no such contract."""
        name = "bn" if inst == 0 else "nf"
        lo = int(self.a[f"{name}_strike_lo"][0])
        px = self.a[f"{name}_opt_px"]
        k = (strike - lo) // STEP[inst]
        if (strike - lo) % STEP[inst] or k < 0 or k >= px.shape[2]:
            return None, None
        p = px[r, ty, k]
        if math.isnan(p):
            return None, None
        return float(p), int(self.a[f"{name}_opt_stamp"][r, ty, k])


def itm_strike(spot: float, ty: int, offset: float, inst: int) -> int:
    """bn_pricing / nf_pricing.get_itm_strike. ty 0 = CE (BUY), 1 = PE (SELL)."""
    step = float(STEP[inst])

    def atm(x: float) -> int:
        return int(math.floor(x / step + 0.5) * step)
    if offset <= 0:
        return atm(spot)
    raw = (spot - offset) if ty == 0 else (spot + offset)
    nearest = atm(raw)
    if ty == 0 and nearest >= spot:
        return int(math.floor(raw / step) * step)
    if ty == 1 and nearest <= spot:
        return int(math.ceil(raw / step) * step)
    return nearest


def itm_strike_vec(spot: np.ndarray, ty: int, offset: float, inst: int) -> np.ndarray:
    """Vector form of `itm_strike` (same rounding: half up on the grid, floor/ceil guard). NaN/<=0 spot -> 0."""
    step = float(STEP[inst])
    s = np.where(np.isfinite(spot) & (spot > 0), spot, 0.0)
    if offset <= 0:
        return (np.floor(s / step + 0.5) * step).astype(np.int64)
    raw = (s - offset) if ty == 0 else (s + offset)
    nearest = np.floor(raw / step + 0.5) * step
    if ty == 0:
        alt = np.floor(raw / step) * step
        out = np.where(nearest >= s, alt, nearest)
    else:
        alt = np.ceil(raw / step) * step
        out = np.where(nearest <= s, alt, nearest)
    return out.astype(np.int64)


def pack_tape(tp: "Tape", bn_offset: float, nf_offset: float):
    """-> (rowf, bpx, bst, npx, nst) for the kernel. The ITM offsets are baked in (one tape per offset pair)."""
    A = tp.a
    R = tp.R
    rowf = np.full((R, NC), np.nan, dtype=np.float64)
    rowf[:, R_TOD] = tp.tod
    rowf[:, R_FEED] = A["feed_ok"]
    tabs = []
    ar = np.arange(R)
    for i, name, off in ((0, "bn", bn_offset), (1, "nf", nf_offset)):
        b = R_INST0 + i * R_INSTN
        ltp = A[f"{name}_ltp"]
        rowf[:, b + RI_LTP] = ltp
        rowf[:, b + RI_SEQ] = A[f"{name}_seq"]
        rowf[:, b + RI_SCORE] = A[f"{name}_score"]
        rowf[:, b + RI_AGB] = A[f"{name}_agree_buy"]
        rowf[:, b + RI_AGS] = A[f"{name}_agree_sell"]
        rowf[:, b + RI_COLOR] = A[f"{name}_color"]
        rowf[:, b + RI_RANGE] = A[f"{name}_range"]
        rowf[:, b + RI_BARS] = A[f"{name}_bars"]
        lo = int(A[f"{name}_strike_lo"][0])
        px = A[f"{name}_opt_px"]
        stp = A[f"{name}_opt_stamp"]
        n = px.shape[2]
        rel = np.where(stp >= 0, stp - tp.day_start_ms, -1.0e18).astype(np.float64)
        tabs.append((np.ascontiguousarray(px, dtype=np.float64), np.ascontiguousarray(rel)))
        for ty, c0 in ((0, RI_BUY_PX), (1, RI_SELL_PX)):
            strikes = itm_strike_vec(ltp, ty, off, i)
            d = strikes - lo
            kk = d // STEP[i]
            ok = (d % STEP[i] == 0) & (kk >= 0) & (kk < n)
            kc = np.where(ok, kk, 0)
            p = np.where(ok, px[ar, ty, kc], np.nan)
            s = np.where(ok, rel[ar, ty, kc], -1.0e18)
            rowf[:, b + c0] = p
            rowf[:, b + c0 + 1] = s
            rowf[:, b + c0 + 2] = np.where(ok, kk, -1)
    return rowf, tabs[0][0], tabs[0][1], tabs[1][0], tabs[1][1]
