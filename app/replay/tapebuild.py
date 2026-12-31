"""
Builds the market tapes of one day with the REAL replay engine and stores them in the database (added 2026-12-27).

    docker compose run --rm sweep python -m app.replay.tapebuild --day 2026-12-24

A tape (app/replay/tape.py) is what the GPU run simulates over: the engine runs the day once per ITM-offset pair with entries
switched off and records the market-only state of every pass (basket score, day colour, option prices...). The GPU notebook
downloads these tapes from /api/replay-worker/gpu/tape, so it needs no strategy code of its own.

Steps: make sure the day's tick cache exists (pulled from the backend API, today's day never in market hours - `apisource.MarketOpen`; a past day is allowed any time, but this runs three CPU-heavy replays on the live machine, so run it after hours),
run `tape.observe_day` in separate spawned processes (the engine allows one run per process; ~2-3 min each, 3 pairs), store
the .npz files in `sweep_tape`, delete the day cache again if this tool built it (`--keep-cache` keeps it).
An up-to-date tape (same tape and engine version) is skipped. Tapes of days older than the API keeps ticks (about 4 days)
cannot be rebuilt: build them while the day is recent.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import sys
import tempfile
import time
from datetime import date, datetime
from typing import List, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PAIRS = "200/100,300/150,400/200"          # the three values of the `itm_offset` dial


def _parse_pairs(text: str) -> List[Tuple[float, float]]:
    out = []
    for part in text.split(","):
        a, b = part.strip().split("/")
        out.append((float(a), float(b)))
    return out


def _observe(args):
    cache_dir, day, hist, bn, nf, out = args
    from app.replay import tape
    t = time.time()
    meta = tape.observe_day(cache_dir, day, hist, bn, nf, out)
    meta["secs"] = round(time.time() - t, 1)
    return meta


async def _run(day: str, pairs: List[Tuple[float, float]], cache_dir: str, workers: int, keep_cache: bool, log=print) -> int:
    from app.replay import apisource, dbsource, history, store, tape
    dsn = os.environ["POSTGRES_DSN"]
    conn = await store.connect(dsn)
    try:
        await store.ensure_schema(conn)
        have = {(float(r["bn_offset"]), float(r["nf_offset"])) for r in await conn.fetch(
            "SELECT bn_offset, nf_offset FROM sweep_tape WHERE day = $1 AND tape_version = $2",
            date.fromisoformat(day), tape.TAPE_VERSION)}
        todo = [p for p in pairs if p not in have]
        if not todo:
            log(f"{day}: all {len(pairs)} tapes already stored")
            return 0
        built_cache = False
        if not dbsource.cache_is_current(cache_dir, day):
            os.makedirs(cache_dir, exist_ok=True)
            ok, why = apisource.day_status(day)
            if not ok:
                log(f"{day}: the API cannot give a usable day: {why}")
                return len(todo)
            log(f"{day}: building the tick cache from the API ...")
            apisource.build_day_cache(day, cache_dir, log=log)
            built_cache = True
        hist = await history.load_index_history(dsn, day)
        log(f"{day}: recording {len(todo)} tape(s): {todo}")
        tmp = tempfile.mkdtemp(prefix="tapes-")
        jobs = [(cache_dir, day, hist, bn, nf, os.path.join(tmp, f"{int(bn)}-{int(nf)}.npz")) for bn, nf in todo]
        loop = asyncio.get_running_loop()
        ctx = mp.get_context("spawn")
        from concurrent.futures import ProcessPoolExecutor
        failures = 0
        with ProcessPoolExecutor(max_workers=max(1, workers), mp_context=ctx, max_tasks_per_child=1) as pool:
            futs = [loop.run_in_executor(pool, _observe, j) for j in jobs]
            for job, fut in zip(jobs, futs):
                bn, nf, path = job[3], job[4], job[5]
                try:
                    meta = await fut
                except Exception as e:                                           # noqa: BLE001
                    failures += 1
                    log(f"{day} {bn:.0f}/{nf:.0f}: FAILED {type(e).__name__}: {e}")
                    continue
                if meta["engine_errors"] or meta["n_trades_in_observe_run"] or meta["rows"] <= 1000:
                    failures += 1
                    log(f"{day} {bn:.0f}/{nf:.0f}: REFUSED (engine errors {meta['engine_errors'][:2]}, trades {meta['n_trades_in_observe_run']}, rows {meta['rows']}: too few = the day's data is incomplete)")
                    continue
                with open(path, "rb") as f:
                    blob = f.read()
                await conn.execute(
                    "INSERT INTO sweep_tape (day, bn_offset, nf_offset, tape_version, engine_version, meta, data) "
                    "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7) ON CONFLICT (day, bn_offset, nf_offset) DO UPDATE SET "
                    "tape_version = EXCLUDED.tape_version, engine_version = EXCLUDED.engine_version, meta = EXCLUDED.meta, "
                    "data = EXCLUDED.data, created_at = now()",
                    date.fromisoformat(day), float(bn), float(nf), tape.TAPE_VERSION, int(meta["engine_version"]),
                    json.dumps(meta), blob)
                log(f"{day} {bn:.0f}/{nf:.0f}: stored {len(blob) / 1e6:.1f} MB, {meta['rows']} rows of {meta['passes']} passes, {meta['secs']} s")
                os.remove(path)
        if built_cache and not keep_cache:
            daydata_path = os.path.join(cache_dir, f"day-{day}.pkl")
            for p in (daydata_path, os.path.join(cache_dir, f"day-{day}.sig.json")):
                try:
                    os.remove(p)
                except OSError:
                    pass
            log(f"{day}: tick cache removed again")
        return failures
    finally:
        await conn.close()


async def _import_dir(folder: str, log=print) -> int:
    """Store tape files recorded elsewhere (tape-YYYY-MM-DD-BN-NF.npz) after checking what is inside them."""
    import glob
    import re
    import numpy as np
    from app.replay import store, tape
    conn = await store.connect(os.environ["POSTGRES_DSN"])
    bad = 0
    try:
        await store.ensure_schema(conn)
        for f in sorted(glob.glob(os.path.join(folder, "tape-*.npz"))):
            m = re.match(r"tape-(\d{4}-\d\d-\d\d)-(\d+)-(\d+)\.npz$", os.path.basename(f))
            try:
                with np.load(f) as z:
                    meta = json.loads(bytes(z["meta_json"].tolist()).decode())
                    rows = len(z["t"])
                ok = (m and meta["day"] == m.group(1) and int(meta["bn_offset"]) == int(m.group(2)) and int(meta["nf_offset"]) == int(m.group(3))
                      and meta["version"] == tape.TAPE_VERSION and not meta["engine_errors"] and meta["n_trades_in_observe_run"] == 0 and rows > 1000)
            except Exception as e:                                               # noqa: BLE001
                ok, meta = False, {"err": str(e)}
            if not ok:
                bad += 1
                log(f"{os.path.basename(f)}: REFUSED (name, version or content does not check out)")
                continue
            with open(f, "rb") as fh:
                blob = fh.read()
            await conn.execute(
                "INSERT INTO sweep_tape (day, bn_offset, nf_offset, tape_version, engine_version, meta, data) "
                "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7) ON CONFLICT (day, bn_offset, nf_offset) DO UPDATE SET "
                "tape_version = EXCLUDED.tape_version, engine_version = EXCLUDED.engine_version, meta = EXCLUDED.meta, "
                "data = EXCLUDED.data, created_at = now()",
                date.fromisoformat(meta["day"]), float(meta["bn_offset"]), float(meta["nf_offset"]), tape.TAPE_VERSION,
                int(meta["engine_version"]), json.dumps(meta), blob)
            log(f"{os.path.basename(f)}: stored {len(blob) / 1e6:.1f} MB, {rows} rows")
        return bad
    finally:
        await conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--import-dir", help="store already recorded tape-*.npz files from this folder instead of recording")
    ap.add_argument("--day", help="YYYY-MM-DD, a weekday that is not in the future (today only after 15:40 IST)")
    ap.add_argument("--pairs", default=DEFAULT_PAIRS, help="ITM offset pairs BN/NF, comma separated")
    ap.add_argument("--cache-dir", default=os.environ.get("SWEEP_CACHE_DIR", "/data/replay-cache"))
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--keep-cache", action="store_true")
    a = ap.parse_args()
    if a.import_dir:
        return 1 if asyncio.run(_import_dir(a.import_dir)) else 0
    if not a.day:
        ap.error("--day is required (or --import-dir)")
    d = date.fromisoformat(a.day)
    if d.weekday() >= 5 or d > datetime.now(IST).date():       # today is allowed: the API guard refuses it while the market is open
        print("day must be a weekday that is not in the future", file=sys.stderr)
        return 2
    return 1 if asyncio.run(_run(a.day, _parse_pairs(a.pairs), a.cache_dir, a.workers, a.keep_cache)) else 0


if __name__ == "__main__":
    sys.exit(main())
