"""
Records the market tapes of one day WITHOUT a database (added 2026-12-27; used by the Colab GPU notebook).

    python -m app.replay.colabtape --day 2026-12-24 --out /content/tapes --cache-dir /content/daycache --index-json idx.json

Same steps as `tapebuild.py`, minus Postgres: the day's ticks come from the backend API (`apisource.build_day_cache`, never in
market hours), the index warm-up bars come from a JSON file (`{"bn": [[start_time, o, h, l, c, v], ...], "nf": [...]}`), the
REAL replay engine records one tape per ITM-offset pair in separate spawned processes (`tape.observe_day`), the .npz files are
written to `--out` as `tape-YYYY-MM-DD-BN-NF.npz`, and the day cache is deleted again.
A tape already in `--out` with the same tape version and engine version is kept (nothing is downloaded for it).
Nothing in the live app imports this module.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from typing import List, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PAIRS = "200/100,300/150,400/200"


def _parse_pairs(text: str) -> List[Tuple[float, float]]:
    out = []
    for part in text.split(","):
        a, b = part.strip().split("/")
        out.append((float(a), float(b)))
    return out


def tape_path(out_dir: str, day: str, bn: float, nf: float) -> str:
    return os.path.join(out_dir, f"tape-{day}-{int(bn)}-{int(nf)}.npz")


def _is_current(path: str, day: str, bn: float, nf: float) -> bool:
    """True if `path` is a valid tape of this day/pair with the current tape + engine version."""
    if not os.path.isfile(path):
        return False
    try:
        import numpy as np
        from app.replay import engine, tape
        with np.load(path) as z:
            meta = json.loads(bytes(z["meta_json"].tolist()).decode())
            rows = len(z["t"])
        return (meta["day"] == day and int(meta["bn_offset"]) == int(bn) and int(meta["nf_offset"]) == int(nf)
                and meta["version"] == tape.TAPE_VERSION and int(meta["engine_version"]) == engine.ENGINE_VERSION
                and not meta["engine_errors"] and meta["n_trades_in_observe_run"] == 0 and rows > 1000)
    except Exception:                                                            # noqa: BLE001
        return False


def _observe(args):
    cache_dir, day, hist, bn, nf, out = args
    from app.replay import tape
    t = time.time()
    meta = tape.observe_day(cache_dir, day, hist, bn, nf, out)
    meta["secs"] = round(time.time() - t, 1)
    return meta


def run(day: str, pairs: List[Tuple[float, float]], cache_dir: str, out_dir: str, index_json: str, workers: int,
        keep_cache: bool = False, log=print) -> int:
    """Returns the number of tapes that failed (0 = all present in `out_dir`)."""
    from app.replay import apisource, dbsource
    os.makedirs(out_dir, exist_ok=True)
    todo = [p for p in pairs if not _is_current(tape_path(out_dir, day, *p), day, *p)]
    if not todo:
        log(f"{day}: all {len(pairs)} tapes already there")
        return 0
    with open(index_json, "r", encoding="utf-8") as f:
        raw = json.load(f)
    hist = {k: [tuple(r) for r in raw[k]] for k in ("bn", "nf")}
    built = False
    if not dbsource.cache_is_current(cache_dir, day):
        ok, why = apisource.day_status(day)            # light check: candles all day and ticks still kept (an empty day gives a useless tape)
        if not ok:
            log(f"{day}: the API cannot give a usable day: {why}")
            return len(todo)
        os.makedirs(cache_dir, exist_ok=True)
        log(f"{day}: pulling the day's ticks from the historical API (about 10 minutes) ...")
        apisource.build_day_cache(day, cache_dir, log=log)
        built = True
    log(f"{day}: recording {len(todo)} tape(s) with the real replay engine: {todo}")
    jobs = [(cache_dir, day, hist, bn, nf, tape_path(out_dir, day, bn, nf) + ".part.npz") for bn, nf in todo]
    failures = 0
    ctx = mp.get_context("spawn")
    with ProcessPoolExecutor(max_workers=max(1, workers), mp_context=ctx, max_tasks_per_child=1) as pool:
        futs = [pool.submit(_observe, j) for j in jobs]
        for job, fut in zip(jobs, futs):
            bn, nf, part = job[3], job[4], job[5]
            try:
                meta = fut.result()
            except Exception as e:                                               # noqa: BLE001
                failures += 1
                log(f"{day} {bn:.0f}/{nf:.0f}: FAILED {type(e).__name__}: {e}")
                continue
            if meta["engine_errors"] or meta["n_trades_in_observe_run"] or meta["rows"] <= 1000:
                failures += 1
                log(f"{day} {bn:.0f}/{nf:.0f}: REFUSED (engine errors {meta['engine_errors'][:2]}, trades {meta['n_trades_in_observe_run']}, rows {meta['rows']}: too few = the day's data is incomplete)")
                continue
            os.replace(part, tape_path(out_dir, day, bn, nf))
            log(f"{day} {bn:.0f}/{nf:.0f}: tape ready, {meta['rows']} rows of {meta['passes']} passes, {meta['secs']} s")
    if built and not keep_cache:
        for p in (os.path.join(cache_dir, f"day-{day}.pkl"), os.path.join(cache_dir, f"day-{day}.sig.json")):
            try:
                os.remove(p)
            except OSError:
                pass
        if not os.listdir(cache_dir):
            shutil.rmtree(cache_dir, ignore_errors=True)
        log(f"{day}: tick cache removed again")
    return failures


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--day", required=True, help="YYYY-MM-DD, a weekday that is not in the future (today only after 15:40 IST)")
    ap.add_argument("--pairs", default=DEFAULT_PAIRS)
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--index-json", required=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--keep-cache", action="store_true")
    a = ap.parse_args()
    d = date.fromisoformat(a.day)
    if d.weekday() >= 5 or d > datetime.now(IST).date():       # today is allowed: the API guard refuses it while the market is open
        print("day must be a weekday that is not in the future", file=sys.stderr)
        return 2
    return 1 if run(a.day, _parse_pairs(a.pairs), a.cache_dir, a.out, a.index_json, a.workers, a.keep_cache) else 0


if __name__ == "__main__":
    sys.exit(main())
