"""
The combination space of the GPU run (added 2026-12-27) - plain numpy, no imports from the app, so the Colab notebook embeds
this file as it is.

A combination is one value picked for every dial (`combos.DIALS`, except `real_prices`, which stays ON, and `itm_offset`, which
selects the recorded tape). Combination number k of a run is generated from (seed, k) alone, so chunk c is the same on every
machine and a run can resume at any chunk. Half of the combinations are "local" (each dial moved from the live value with
probability ~1/7, like `combos.build_mix`), half are "wide" (every dial random). Sampling is with replacement from a space of
hundreds of billions, so repeats are negligible.

`spec` (built by `gpuspace_build.build_spec`, stored in the notebook as JSON):
  base   [NP]      kernel settings of the live combination (gpukernel.P_* / PI_* columns)
  dials  [ {name, tags, base, cols: [[col..] per value], vals: [[v..] per value], offsets: None | [[bn, nf] per value]} ]
  hash   short text identifying the dial table (part of the run id)
"""
from __future__ import annotations

import hashlib
import json
from typing import Dict, List, Tuple

import numpy as np

_M = np.uint64(0xFFFFFFFFFFFFFFFF)
_ALL = 0x7FFFFFFFFFFFFFFF


def _mix(x: np.ndarray) -> np.ndarray:
    """splitmix64 finaliser on uint64 arrays (wraps silently)."""
    with np.errstate(over="ignore"):
        x = x + np.uint64(0x9E3779B97F4A7C15)
        x = (x ^ (x >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
        x = (x ^ (x >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
        return x ^ (x >> np.uint64(31))


class Space:
    def __init__(self, spec: dict):
        self.spec = spec
        self.base = np.asarray(spec["base"], dtype=np.float64)
        self.dials = spec["dials"]
        self.nd = len(self.dials)
        self.nv = [len(d["tags"]) for d in self.dials]
        self.bidx = [int(d["base"]) for d in self.dials]
        self.offset_dial = next((i for i, d in enumerate(self.dials) if d.get("offsets")), None)
        self.pairs: List[Tuple[float, float]] = []
        if self.offset_dial is not None:
            self.pairs = [tuple(p) for p in self.dials[self.offset_dial]["offsets"]]
        self.size = 1
        for n in self.nv:
            self.size *= n

    # ---------------------------------------------------------------- sampling
    def picks(self, k0: int, n: int, seed: int) -> np.ndarray:
        """int8 [n, nd]: the dial values of combinations k0 .. k0+n-1."""
        k = np.arange(k0, k0 + n, dtype=np.uint64)
        out = np.empty((n, self.nd), dtype=np.int8)
        local = (k % np.uint64(2)) == np.uint64(0)
        s = np.uint64(seed & _ALL)
        for d in range(self.nd):
            nv, b = self.nv[d], self.bidx[d]
            c = (k * np.uint64(self.nd) + np.uint64(d)) * np.uint64(3) + s
            wide = (_mix(c) % np.uint64(nv)).astype(np.int64)
            moved = (_mix(c + np.uint64(1)) % np.uint64(1000)) < np.uint64(143)
            if nv > 1:
                o = (_mix(c + np.uint64(2)) % np.uint64(nv - 1)).astype(np.int64)
                o = np.where(o >= b, o + 1, o)                         # any value except the live one
            else:
                o = np.zeros(n, dtype=np.int64)
            out[:, d] = np.where(local, np.where(moved, o, b), wide)
        return out

    # ---------------------------------------------------------------- decoding
    def rows(self, picks: np.ndarray) -> np.ndarray:
        """float64 [n, NP]: the kernel settings of every combination."""
        n = picks.shape[0]
        pp = np.tile(self.base, (n, 1))
        for d, dial in enumerate(self.dials):
            for v in range(self.nv[d]):
                cols = dial["cols"][v]
                if v == self.bidx[d] or not cols:
                    continue
                idx = np.nonzero(picks[:, d] == v)[0]
                if idx.size:
                    pp[np.ix_(idx, cols)] = np.asarray(dial["vals"][v], dtype=np.float64)
        return pp

    def valid(self, pp: np.ndarray) -> np.ndarray:
        """The Settings-page rules (combos._valid) on kernel settings."""
        scan, cutoff, w1s, w1e, w2s, w2e = (pp[:, i] for i in range(6))
        ok = (scan < cutoff) & (cutoff < 15 * 3_600_000 + 30 * 60_000) & (w1s < w1e) & (w1e <= w2s) & (w2s < w2e) & (w2e <= cutoff)
        ok &= ~((pp[:, 8 + 4] > 0.5) & (pp[:, 8 + 5] > 0.5))
        ok &= ~((pp[:, 22 + 4] > 0.5) & (pp[:, 22 + 5] > 0.5))
        ok &= (pp[:, 8 + 2] > pp[:, 8 + 11]) & (pp[:, 22 + 2] > pp[:, 22 + 11])
        return ok

    def pair_index(self, picks: np.ndarray) -> np.ndarray:
        """Which recorded tape (ITM offset pair) each combination needs."""
        if self.offset_dial is None:
            return np.zeros(picks.shape[0], dtype=np.int64)
        return picks[:, self.offset_dial].astype(np.int64)

    def describe(self, pick_row) -> Dict[str, str]:
        return {d["name"]: d["tags"][int(pick_row[i])] for i, d in enumerate(self.dials)}


# ------------------------------------------------------------------ aggregation (chunk -> JSON; the server merges, see gpumerge.py)
HIST_LO, HIST_STEP, HIST_N = -30000.0, 100.0, 400      # net per combination: -30,000 .. +10,000 in steps of 100


CHUNK_FORMAT = 2


def summarize_chunk(space: Space, picks: np.ndarray, valid: np.ndarray, per_day: np.ndarray, top_k: int, k0: int) -> dict:
    """per_day: float64 [n, days, 3] = (trades, gross, fees); k0 = number of the first combination. Returns a JSON-able dict.

    Half of the combinations are "local" (close to the live settings), half "wide" (every dial random). The two halves are not
    comparable (local ones trade little and lose little), so everything that compares settings with each other - the per-value
    averages, the histogram, the profitable share - is computed over the WIDE half only, where every value of every dial is
    equally likely. The top list (best combinations) uses both halves, without repeats."""
    net = (per_day[:, :, 1] - per_day[:, :, 2]).sum(axis=1)
    gross = per_day[:, :, 1].sum(axis=1)
    trades = per_day[:, :, 0].sum(axis=1)
    netv = np.where(valid, net, -np.inf)
    nvalid = int(valid.sum())
    # best rows: a larger pool, then drop repeats (a near-live combination is drawn many times in a big run)
    pool = min(nvalid, max(top_k * 6, top_k))
    rows = []
    if pool > 0:
        cand = np.argpartition(-netv, pool - 1)[:pool]
        cand = cand[np.argsort(-netv[cand])]
        seen = set()
        for i in cand:
            key = picks[i].tobytes()
            if key in seen:
                continue
            seen.add(key)
            rows.append({"picks": [int(x) for x in picks[i]], "net": round(float(net[i]), 2), "gross": round(float(gross[i]), 2),
                         "trades": int(trades[i]), "days": [[int(a), round(float(b), 2), round(float(c), 2)] for a, b, c in per_day[i]]})
            if len(rows) >= top_k:
                break
    wide = valid & (((np.arange(len(valid), dtype=np.int64) + int(k0)) % 2) == 1)
    prof = (net > 0) & wide
    traded = (trades > 0) & wide
    nn = np.where(wide, net, 0.0)
    vals = np.zeros((space.nd, max(space.nv), 4))              # per dial value: combos, sum net, profitable combos, combos that traded
    for d in range(space.nd):
        for x in range(space.nv[d]):
            m = (picks[:, d] == x) & wide
            vals[d, x, 0] = m.sum()
            vals[d, x, 1] = nn[m].sum()
            vals[d, x, 2] = (prof & m).sum()
            vals[d, x, 3] = (traded & m).sum()
    nets = net[wide]
    hist = np.histogram(np.clip(nets, HIST_LO, HIST_LO + HIST_STEP * HIST_N - 1e-6), bins=HIST_N, range=(HIST_LO, HIST_LO + HIST_STEP * HIST_N))[0]
    return {"fmt": CHUNK_FORMAT, "valid": nvalid, "invalid": int(len(valid) - nvalid), "with_trades": int(((trades > 0) & valid).sum()),
            "profitable": int(((net > 0) & valid).sum()), "net_sum": round(float(net[valid].sum()), 2),
            "best": round(float(net[valid].max()), 2) if nvalid else 0.0,
            "wide_valid": int(wide.sum()), "wide_with_trades": int(traded.sum()), "wide_profitable": int(prof.sum()),
            "top": rows, "values": [[[round(float(x), 2) for x in vals[d, j]] for j in range(space.nv[d])] for d in range(space.nd)],
            "hist": [int(x) for x in hist]}


def run_id(days: List[str], seed: int, chunk: int, spec_hash: str, tape_ids: List[str]) -> str:
    key = json.dumps([sorted(days), seed, chunk, spec_hash, sorted(tape_ids), CHUNK_FORMAT], sort_keys=True)
    return hashlib.sha1(key.encode()).hexdigest()[:14]
