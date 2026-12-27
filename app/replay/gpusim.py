"""
Settings-dependent part of the replay, run over a recorded tape (see tape.py). Added 2026-12-27.

`simulate_reference` is a plain scalar implementation, written to mirror the real code line by line:
  scheduler._tick_exits / _tick_exits_nf      -> exit stage (bn_trade.check_tick_exit, _try_fill_pending_exit)
  scheduler._tick_entries / _tick_entries_nf  -> entry stage (evaluate_entry gates, caller filters, arm/fill of a pending entry)
It is the ground truth for the vectorised version (`simulate_torch`, same results for every combination) and is itself checked
against the real replay engine (see PROGRESS.md for the agreement numbers).

Pass order inside one engine pass: BN exit, NF exit, BN entry, NF entry. Shared state: the daily trade cap (counted at fill).
Per-instrument state: cooldown clock, pending entry, open trade, pending exit.

What the tape fixes (so these are NOT free settings here): the engine passes (instants), the basket score and agreeing weights,
the W-OBI filter (it cannot fail for entry thresholds >= 0.20), real option prices (USE_REAL_OPTION_PRICES stays on), the ITM
ladder per offset pair (one tape per offset pair). Black-Scholes pricing is not modelled.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np

from app.replay.gpupack import IST, LOT, STEP, Tape, itm_strike, itm_strike_vec, pack_tape  # noqa: F401



def _hm(P: Dict[str, Any], name: str) -> int:
    return (int(P[f"{name}_HOUR"]) * 60 + int(P[f"{name}_MIN"])) * 60_000


class _Eff(dict):
    """combos.full_params only lists what differs from the code defaults; everything else is read from app.config."""

    def __missing__(self, key):
        import app.config as cfg
        return getattr(cfg, key)

    def __contains__(self, key):
        return True

    def get(self, key, default=None):
        return self[key]


def prep_params(P0: Dict[str, Any]) -> Dict[str, float]:
    """Engine setting names (combos.full_params) -> the numbers the simulator uses (BN_ and NF_ values kept apart)."""
    P = _Eff(P0)
    q: Dict[str, float] = {
        "scan": _hm(P, "SCAN_START"), "cutoff": _hm(P, "CUTOFF"),
        "w1s": _hm(P, "SCALP_WINDOW1_START"), "w1e": _hm(P, "SCALP_WINDOW1_END"),
        "w2s": _hm(P, "SCALP_WINDOW2_START"), "w2e": _hm(P, "SCALP_WINDOW2_END"),
        "cap": float(P["SCALP_MAX_TRADES_PER_DAY"]),
    }
    for i, pre in ((0, "BN_"), (1, "NF_")):
        q.update({
            f"cool{i}": P[pre + "SCALP_COOLDOWN_S"] * 1000.0, f"target{i}": P[pre + "SCALP_TARGET_RS"],
            f"stop{i}": P[pre + "SCALP_STOP_RS"], f"tstop{i}": P[pre + "SCALP_TIME_STOP_S"] * 1000.0,
            f"against{i}": 1.0 if P[pre + "REQUIRE_AGAINST_TREND"] else 0.0, f"with{i}": 1.0 if P[pre + "REQUIRE_WITH_TREND"] else 0.0,
            f"flat{i}": 1.0 if P[pre + "REQUIRE_MIN_VOLATILITY"] else 0.0, f"minrng{i}": P[pre + "MIN_VOLATILITY_PTS"],
            f"edelay{i}": P[pre + "ENTRY_FILL_DELAY_MS"],
            f"xdelay{i}": P[pre + "EXIT_FILL_DELAY_MS"],
            f"wait{i}": P[pre + "FILL_MAX_WAIT_MS"],
            f"offset{i}": P[pre + "ITM_OFFSET_POINTS"], f"spread{i}": P[pre + "SPREAD_PENALTY_RS"],
            f"thr{i}": P[pre + "SCALP_SCORE_THRESHOLD"], f"agree{i}": P[pre + "SCALP_AGREEING_WEIGHT_MIN"],
        })
    q["maxage"] = float(P.get("OPTION_PRICE_MAX_AGE_S", 20.0)) * 1000.0
    q["real"] = 1.0 if P.get("USE_REAL_OPTION_PRICES", True) else 0.0
    return q


def _fee(cfgc: Dict[str, float], ep: float, xp: float, qty: float) -> float:
    buy, sell = ep * qty, xp * qty
    br = cfgc["flat"] * 2
    t = cfgc["txn"] * (buy + sell)
    return br + cfgc["stt"] * sell + t + cfgc["gst"] * (br + t) + cfgc["sebi"] * (buy + sell)


def default_costs() -> Dict[str, float]:
    import app.config as cfg
    return {"flat": cfg.BN_COST_BROKERAGE_FLAT, "stt": cfg.BN_COST_STT_SELL_PCT, "txn": cfg.BN_COST_TXN_PCT,
            "gst": cfg.BN_COST_GST_PCT, "sebi": cfg.BN_COST_SEBI_PCT}


def simulate_reference(tp: Tape, P: Dict[str, Any], costs: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    q = prep_params(P)
    if (float(q["offset0"]), float(q["offset1"])) != (float(tp.meta["bn_offset"]), float(tp.meta["nf_offset"])):
        raise ValueError("this tape was recorded for ITM offsets %s/%s, the settings ask for %s/%s" % (
            tp.meta["bn_offset"], tp.meta["nf_offset"], q["offset0"], q["offset1"]))
    costs = costs or default_costs()
    A = tp.a
    cap = q["cap"]
    trades_today = 0
    # per-instrument state
    pend = [None, None]          # dict(dir, strike, ty, fill_after, seq)
    openp = [None, None]         # dict(entry_t, entry_prem, strike, ty, target, stop, mark, pend_exit)
    last_exit = [None, None]
    out_trades: List[dict] = []
    seqs = (A["bn_seq"], A["nf_seq"])
    ltps = (A["bn_ltp"], A["nf_ltp"])
    score = (A["bn_score"], A["nf_score"])
    agb = (A["bn_agree_buy"], A["nf_agree_buy"])
    ags = (A["bn_agree_sell"], A["nf_agree_sell"])
    color = (A["bn_color"], A["nf_color"])
    rng = (A["bn_range"], A["nf_range"])
    bars = (A["bn_bars"], A["nf_bars"])

    def in_window(tod: float) -> bool:
        return (q["w1s"] <= tod <= q["w1e"]) or (q["w2s"] <= tod <= q["w2e"])

    def mark_of(i: int, r: int) -> Optional[float]:
        o = openp[i]
        p, _ = tp.opt(i, o["ty"], o["strike"], r)
        return p

    def settle(i: int, r: int, t: int, label: str) -> None:
        o = openp[i]
        raw = mark_of(i, r)
        if raw is None:
            raw = o["mark"]
        if raw is None:
            raw = max(0.0, o["entry_prem"] - q[f"spread{i}"])
        xp = round(max(0.0, raw - q[f"spread{i}"]), 2)
        gross = round((xp - o["entry_prem"]) * LOT[i], 2)
        fees = _fee(costs, o["entry_prem"], xp, LOT[i])
        out_trades.append({"inst": i, "dir": "BUY" if o["ty"] == 0 else "SELL", "strike": o["strike"], "ty": o["ty"],
                           "entry_t": o["entry_t"], "exit_t": t, "entry_prem": o["entry_prem"], "exit_prem": xp,
                           "gross": gross, "fees": fees, "net": gross - fees, "reason": label, "score": o["score"]})
        openp[i] = None
        last_exit[i] = t

    n_rows = tp.R
    for r in range(n_rows):
        t = int(tp.t[r])
        tod = float(tp.tod[r])
        feed = bool(A["feed_ok"][r])
        for stage in ("exit0", "exit1", "entry0", "entry1"):
            i = int(stage[-1])
            if stage.startswith("exit"):
                o = openp[i]
                if o is None:
                    continue
                pe = o["pend_exit"]
                if pe is not None:
                    if t < pe["fill_after"]:
                        continue
                    if not (int(seqs[i][r]) > pe["seq"] or (t - pe["fill_after"]) >= q[f"wait{i}"]):
                        continue
                    settle(i, r, t, pe["reason"] + " HIT")
                    continue
                m = mark_of(i, r)
                if m is None:
                    m = o["mark"]
                if m is None:
                    m = max(0.0, o["entry_prem"] - q[f"spread{i}"])
                o["mark"] = m
                reason = None
                if m >= o["target"]:
                    reason = "TARGET"
                elif m <= o["stop"]:
                    reason = "STOP"
                elif (t - o["entry_t"]) >= q[f"tstop{i}"]:
                    reason = "TIME_SCRATCH"
                if reason:
                    o["pend_exit"] = {"reason": reason, "fill_after": t + q[f"xdelay{i}"], "seq": int(seqs[i][r])}
                continue
            # ---------------- entry stage ----------------
            if openp[i] is not None:
                continue
            price = float(ltps[i][r])
            if int(bars[i][r]) == 0 or price <= 0:
                continue
            pp = pend[i]
            if pp is not None:
                if not feed:
                    pend[i] = None
                    continue
                if t < pp["fill_after"]:
                    continue
                if not (int(seqs[i][r]) > pp["seq"] or (t - pp["fill_after"]) >= q[f"wait{i}"]):
                    continue
                pend[i] = None
                live, stamp = tp.opt(i, pp["ty"], pp["strike"], r)
                if live is None or (t - stamp) > q["maxage"]:
                    continue                                              # no fresh real price: abandoned
                if not (in_window(tod) and trades_today < cap):
                    continue                                              # place_paper_order guard
                ep = live + q[f"spread{i}"]
                openp[i] = {"entry_t": t, "entry_prem": ep, "strike": pp["strike"], "ty": pp["ty"],
                            "target": ep + q[f"target{i}"], "stop": ep - q[f"stop{i}"], "mark": None, "pend_exit": None,
                            "score": pp["score"]}
                trades_today += 1
                continue
            if not (q["scan"] <= tod < q["cutoff"]):
                continue                                                  # phase must be ACTIVE
            if last_exit[i] is not None and (t - last_exit[i]) < q[f"cool{i}"]:
                continue
            if not (in_window(tod) and trades_today < cap):
                continue
            sc = float(score[i][r])
            thr = q[f"thr{i}"]
            buy, sell = sc >= thr, sc <= -thr
            if not (buy or sell):
                continue
            if (float(agb[i][r]) if buy else float(ags[i][r])) < q[f"agree{i}"]:
                continue
            ty = 0 if buy else 1
            col = int(color[i][r])                                          # 0 none, 1 GREEN, 2 RED, 3 FLAT
            if q[f"against{i}"] and ((buy and col == 1) or (sell and col == 2)):
                continue
            if q[f"with{i}"] and ((buy and col == 2) or (sell and col == 1)):
                continue
            if q[f"flat{i}"]:
                rg = float(rng[i][r])
                if not math.isnan(rg) and rg < q[f"minrng{i}"]:
                    continue
            if not feed:
                continue
            strike = itm_strike(price, ty, q[f"offset{i}"], i)
            live, stamp = tp.opt(i, ty, strike, r)
            if live is None or (t - stamp) > q["maxage"]:
                continue
            pend[i] = {"ty": ty, "strike": strike, "fill_after": t + q[f"edelay{i}"], "seq": int(seqs[i][r]), "score": sc}
    # end of day: square off what is still open at the last recorded state
    r = n_rows - 1
    for i in (0, 1):
        if openp[i] is not None:
            settle(i, r, int(tp.t[r]), "EOD SQUARE-OFF")
    gross = sum(x["gross"] for x in out_trades)
    fees = sum(x["fees"] for x in out_trades)
    return {"trades": out_trades, "n_trades": len(out_trades), "gross": gross, "fees": fees, "net": gross - fees,
            "wins": sum(1 for x in out_trades if x["gross"] > 0)}


def params_row(P: Dict[str, Any]) -> List[float]:
    """One row of the kernel's `pp` matrix from engine settings."""
    from app.replay import gpukernel as K
    q = prep_params(P)
    row = [0.0] * K.NP
    row[K.P_SCAN], row[K.P_CUTOFF] = q["scan"], q["cutoff"]
    row[K.P_W1S], row[K.P_W1E], row[K.P_W2S], row[K.P_W2E] = q["w1s"], q["w1e"], q["w2s"], q["w2e"]
    row[K.P_CAP], row[K.P_MAXAGE] = q["cap"], q["maxage"]
    for i in (0, 1):
        b = K.P_INST0 + i * K.P_INSTN
        for col, key in ((K.PI_COOL, "cool"), (K.PI_TARGET, "target"), (K.PI_STOP, "stop"), (K.PI_TSTOP, "tstop"),
                         (K.PI_AGAINST, "against"), (K.PI_WITH, "with"), (K.PI_FLAT, "flat"), (K.PI_MINRNG, "minrng"),
                         (K.PI_EDELAY, "edelay"), (K.PI_XDELAY, "xdelay"), (K.PI_WAIT, "wait"), (K.PI_SPREAD, "spread"),
                         (K.PI_THR, "thr"), (K.PI_AGREE, "agree")):
            row[b + col] = float(q[f"{key}{i}"])
    return row


def cost_arrays(costs: Optional[Dict[str, float]] = None):
    c = costs or default_costs()
    return (np.array([c["flat"], c["stt"], c["txn"], c["gst"], c["sebi"]], dtype=np.float64),
            np.array([LOT[0], LOT[1]], dtype=np.float64))
