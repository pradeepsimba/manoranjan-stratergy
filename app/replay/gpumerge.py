"""
Merging of the per-chunk results of a GPU run (added 2026-12-27). Standard library only, because the live app's
/api/replay-worker/gpu/results imports it lazily (same exception as `store`). The chunk format is written by
`gpuspace.summarize_chunk`.
"""
from __future__ import annotations

from typing import List


def merge_chunks(chunks: List[dict], top_k: int) -> dict:
    """Merge chunk dicts (any order, duplicates already removed) into the overall result. The best list has no repeated
    combination; per-value averages and the histogram come from the fully random ("wide") half only (see gpuspace)."""
    if not chunks:
        return {"chunks": 0}
    best = {}
    for c in chunks:
        for r in c["top"]:
            key = tuple(r["picks"])
            if key not in best or r["net"] > best[key]["net"]:
                best[key] = r
    top = sorted(best.values(), key=lambda r: -r["net"])[:top_k]
    nd = len(chunks[0]["values"])
    values = [[[0.0] * 4 for _ in chunks[0]["values"][d]] for d in range(nd)]
    for c in chunks:
        for d in range(nd):
            for j, row in enumerate(c["values"][d]):
                for q in range(4):
                    values[d][j][q] += row[q]
    hist = [sum(c["hist"][i] for c in chunks) for i in range(len(chunks[0]["hist"]))]
    keys = ("valid", "invalid", "with_trades", "profitable", "wide_valid", "wide_with_trades", "wide_profitable")
    out = {k: sum(c[k] for c in chunks) for k in keys}
    out.update({"chunks": len(chunks), "net_sum": round(sum(c["net_sum"] for c in chunks), 2), "best": max(c["best"] for c in chunks),
                "top": top, "values": values, "hist": hist})
    return out
