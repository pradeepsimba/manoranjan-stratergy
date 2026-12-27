"""
One-combination-per-thread simulator of the settings-dependent part of the replay (added 2026-12-27).

The SAME source text (`KERNEL_SRC`) is compiled two ways with numba:
  * `compile_cpu()`  - `njit` + `prange` over combinations. Used here to check the kernel against the scalar reference
    (`gpusim.simulate_reference`) and against real replay-engine results.
  * `compile_cuda()` - a `cuda.jit` kernel, one thread per combination. Used by the Colab notebook (not testable here:
    this machine has no GPU; the CUDA path only swaps the decorator and the local-array call).
The notebook embeds this file's text, so it needs no download.

Inputs (all float64 unless noted):
  rowf  [R, NC]   one row per recorded engine pass (see `ROW_*`): time of day in ms, feed flag, and per instrument the
                  index price, tick sequence, basket score, agreeing weights, day colour, 3-bar range, bar count and, for the
                  signal strike of each side (CE for BUY, PE for SELL), its option price / stamp / table column.
  bpx,bst [R,2,nB] / npx,nst [R,2,nN]   option price and stamp (ms of the day, NaN/-1 = none) of every contract on the tape.
  pp    [N, NP]   one row of settings per combination (see `P_*`).
  costs [5]       brokerage per order, STT on sell, transaction, GST, SEBI rates.
  lots  [2]       lot sizes BN, NF.
Output: out [N, 4] = gross, fees, trades, wins (per combination, one day).
"""
from __future__ import annotations

import numpy as np

# ---- columns of `rowf` ----
R_TOD, R_FEED = 0, 1
R_INST0, R_INSTN = 2, 14         # per-instrument block of 14 columns
RI_LTP, RI_SEQ, RI_SCORE, RI_AGB, RI_AGS, RI_COLOR, RI_RANGE, RI_BARS = 0, 1, 2, 3, 4, 5, 6, 7
RI_BUY_PX, RI_BUY_ST, RI_BUY_K, RI_SELL_PX, RI_SELL_ST, RI_SELL_K = 8, 9, 10, 11, 12, 13
NC = R_INST0 + 2 * R_INSTN

# ---- columns of `pp` ----
P_SCAN, P_CUTOFF, P_W1S, P_W1E, P_W2S, P_W2E, P_CAP, P_MAXAGE = range(8)
P_INST0, P_INSTN = 8, 14
(PI_COOL, PI_TARGET, PI_STOP, PI_TSTOP, PI_AGAINST, PI_WITH, PI_FLAT, PI_MINRNG, PI_EDELAY, PI_XDELAY, PI_WAIT,
 PI_SPREAD, PI_THR, PI_AGREE) = range(14)
NP = P_INST0 + 2 * P_INSTN

KERNEL_SRC = r'''
def _round2(x):
    return math.floor(x * 100.0 + 0.5) / 100.0


def _fee(costs, ep, xp, qty):
    buy = ep * qty
    sell = xp * qty
    br = costs[0] * 2.0
    t = costs[2] * (buy + sell)
    return br + costs[1] * sell + t + costs[3] * (br + t) + costs[4] * (buy + sell)


def _nan():
    return math.nan


def simulate_one(pp, ci, rowf, bpx, bst, npx, nst, costs, lots, log, logn, want_log):
    S = ALLOC_STATE
    for j in range(40):
        S[j] = 0.0
    S[17] = -1.0e18
    S[37] = -1.0e18
    S[12] = math.nan
    S[32] = math.nan
    gross_t = 0.0
    fees_t = 0.0
    ntr = 0
    wins = 0
    trades_today = 0.0
    cap = pp[ci, 6]
    scan = pp[ci, 0]
    cutoff = pp[ci, 1]
    w1s = pp[ci, 2]
    w1e = pp[ci, 3]
    w2s = pp[ci, 4]
    w2e = pp[ci, 5]
    maxage = pp[ci, 7]
    R = rowf.shape[0]
    for r in range(R + 1):
        eod = r == R
        rr = R - 1 if eod else r
        tod = rowf[rr, 0]
        feed = rowf[rr, 1] > 0.5
        inwin = (tod >= w1s and tod <= w1e) or (tod >= w2s and tod <= w2e)
        # ---------------- exits (BN, NF) ----------------
        for i in range(2):
            sb = i * 20
            if S[sb + 5] < 0.5:
                continue
            pb = 8 + i * 14
            rb = 2 + i * 14
            ty = int(S[sb + 6])
            k = int(S[sb + 7])
            if i == 0:
                mk = bpx[rr, ty, k]
            else:
                mk = npx[rr, ty, k]
            spread = pp[ci, pb + 11]
            do_settle = False
            reason = 0.0
            if eod:
                do_settle = True
                reason = 3.0
            elif S[sb + 13] > 0.5:
                if tod < S[sb + 14]:
                    continue
                if (rowf[rr, rb + 1] > S[sb + 15]) or ((tod - S[sb + 14]) >= pp[ci, pb + 10]):
                    do_settle = True
                    reason = S[sb + 16]
                else:
                    continue
            else:
                m = mk
                if math.isnan(m):
                    m = S[sb + 12]
                if math.isnan(m):
                    m = max(0.0, S[sb + 9] - spread)
                S[sb + 12] = m
                trig = 0.0
                if m >= S[sb + 10]:
                    trig = 1.0
                elif m <= S[sb + 11]:
                    trig = 2.0
                elif (tod - S[sb + 8]) >= pp[ci, pb + 3]:
                    trig = 4.0
                if trig > 0.0:
                    S[sb + 13] = 1.0
                    S[sb + 14] = tod + pp[ci, pb + 9]
                    S[sb + 15] = rowf[rr, rb + 1]
                    S[sb + 16] = trig
                continue
            if do_settle:
                raw = mk
                if math.isnan(raw):
                    raw = S[sb + 12]
                if math.isnan(raw):
                    raw = max(0.0, S[sb + 9] - spread)
                xp = _round2(max(0.0, raw - spread))
                lot = lots[i]
                gross = _round2((xp - S[sb + 9]) * lot)
                fee = _fee(costs, S[sb + 9], xp, lot)
                gross_t += gross
                fees_t += fee
                if gross > 0.0:
                    wins += 1
                if want_log and ntr < logn:
                    log[ci, ntr, 0] = i
                    log[ci, ntr, 1] = ty
                    log[ci, ntr, 2] = S[sb + 8]
                    log[ci, ntr, 3] = tod
                    log[ci, ntr, 4] = S[sb + 9]
                    log[ci, ntr, 5] = xp
                    log[ci, ntr, 6] = gross
                    log[ci, ntr, 7] = reason
                ntr += 1
                S[sb + 5] = 0.0
                S[sb + 13] = 0.0
                S[sb + 17] = tod
        if eod:
            break
        # ---------------- entries (BN, NF) ----------------
        for i in range(2):
            sb = i * 20
            if S[sb + 5] > 0.5:
                continue
            pb = 8 + i * 14
            rb = 2 + i * 14
            price = rowf[rr, rb]
            if rowf[rr, rb + 7] < 0.5 or price <= 0.0:
                continue
            if S[sb + 0] > 0.5:
                # a pending entry waits for its fill
                if not feed:
                    S[sb + 0] = 0.0
                    continue
                if tod < S[sb + 3]:
                    continue
                if not ((rowf[rr, rb + 1] > S[sb + 4]) or ((tod - S[sb + 3]) >= pp[ci, pb + 10])):
                    continue
                S[sb + 0] = 0.0
                pty = int(S[sb + 1])
                pk = int(S[sb + 2])
                if i == 0:
                    live = bpx[rr, pty, pk]
                    stamp = bst[rr, pty, pk]
                else:
                    live = npx[rr, pty, pk]
                    stamp = nst[rr, pty, pk]
                if math.isnan(live) or (tod - stamp) > maxage:
                    continue
                if not (inwin and trades_today < cap):
                    continue
                ep = live + pp[ci, pb + 11]
                S[sb + 5] = 1.0
                S[sb + 6] = pty
                S[sb + 7] = pk
                S[sb + 8] = tod
                S[sb + 9] = ep
                S[sb + 10] = ep + pp[ci, pb + 1]
                S[sb + 11] = ep - pp[ci, pb + 2]
                S[sb + 12] = math.nan
                S[sb + 13] = 0.0
                trades_today += 1.0
                continue
            if not (tod >= scan and tod < cutoff):
                continue
            if (tod - S[sb + 17]) < pp[ci, pb + 0]:
                continue
            if not (inwin and trades_today < cap):
                continue
            sc = rowf[rr, rb + 2]
            thr = pp[ci, pb + 12]
            buy = sc >= thr
            sell = sc <= -thr
            if not (buy or sell):
                continue
            if buy:
                ag = rowf[rr, rb + 3]
            else:
                ag = rowf[rr, rb + 4]
            if ag < pp[ci, pb + 13]:
                continue
            col = rowf[rr, rb + 5]
            if pp[ci, pb + 4] > 0.5 and ((buy and col == 1.0) or ((not buy) and col == 2.0)):
                continue
            if pp[ci, pb + 5] > 0.5 and ((buy and col == 2.0) or ((not buy) and col == 1.0)):
                continue
            if pp[ci, pb + 6] > 0.5:
                rg = rowf[rr, rb + 6]
                if (not math.isnan(rg)) and rg < pp[ci, pb + 7]:
                    continue
            if not feed:
                continue
            if buy:
                live = rowf[rr, rb + 8]
                stamp = rowf[rr, rb + 9]
                kk = rowf[rr, rb + 10]
                pty = 0
            else:
                live = rowf[rr, rb + 11]
                stamp = rowf[rr, rb + 12]
                kk = rowf[rr, rb + 13]
                pty = 1
            if math.isnan(live) or (tod - stamp) > maxage:
                continue
            S[sb + 0] = 1.0
            S[sb + 1] = pty
            S[sb + 2] = kk
            S[sb + 3] = tod + pp[ci, pb + 8]
            S[sb + 4] = rowf[rr, rb + 1]
    return gross_t, fees_t, float(ntr), float(wins)
'''

_CPU_DRIVER = r'''
@numba.njit(parallel=True, cache=False)
def run_all(pp, rowf, bpx, bst, npx, nst, costs, lots, out, log, logn, want_log):
    for ci in numba.prange(pp.shape[0]):
        g, f, n, w = simulate_one(pp, ci, rowf, bpx, bst, npx, nst, costs, lots, log, logn, want_log)
        out[ci, 0] = g
        out[ci, 1] = f
        out[ci, 2] = n
        out[ci, 3] = w
'''

_CUDA_DRIVER = r'''
@cuda.jit
def run_all(pp, rowf, bpx, bst, npx, nst, costs, lots, out, log, logn, want_log):
    ci = cuda.grid(1)
    if ci < pp.shape[0]:
        g, f, n, w = simulate_one(pp, ci, rowf, bpx, bst, npx, nst, costs, lots, log, logn, want_log)
        out[ci, 0] = g
        out[ci, 1] = f
        out[ci, 2] = n
        out[ci, 3] = w
'''


def compile_cpu():
    """Returns run_all(pp, rowf, bpx, bst, npx, nst, costs, lots, out, log, logn, want_log) running on the CPU."""
    import math
    import numba
    ns = {"math": math, "numba": numba, "np": np}
    src = KERNEL_SRC.replace("ALLOC_STATE", "np.zeros(40)")
    # the helper functions are jitted first, the driver after them
    head = (
        "_round2 = numba.njit(_round2)\n_fee = numba.njit(_fee)\n"
    )
    code = src.split("def simulate_one")
    exec(code[0], ns)
    exec(head, ns)
    exec("def simulate_one" + code[1], ns)
    ns["simulate_one"] = numba.njit(ns["simulate_one"])
    exec(_CPU_DRIVER, ns)
    return ns["run_all"]


def compile_cuda():
    """Returns run_all[blocks, threads](...) for a CUDA device (Colab GPU runtime)."""
    import math
    import numba
    from numba import cuda
    ns = {"math": math, "numba": numba, "np": np, "cuda": cuda}
    src = KERNEL_SRC.replace("ALLOC_STATE", "cuda.local.array(40, numba.float64)")
    code = src.split("def simulate_one")
    exec(code[0], ns)
    ns["_round2"] = cuda.jit(device=True)(ns["_round2"])
    ns["_fee"] = cuda.jit(device=True)(ns["_fee"])
    exec("def simulate_one" + code[1], ns)
    ns["simulate_one"] = cuda.jit(device=True)(ns["simulate_one"])
    exec(_CUDA_DRIVER, ns)
    return ns["run_all"]
