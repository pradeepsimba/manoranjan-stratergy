"""
Resumable settings sweep. Run as its own container (`python -m app.replay.sweep`, compose service `sweep`).

Loop forever:
  1. complete recorded days = feedlog.day_status(...) is True (a clean full 09:15-15:30 recording),
  2. pending (combination, day) pairs = every combination in app/replay/combos.py x every complete day that has no row
     in `sweep_day` for the current engine version (oldest day first),
  3. run them, one fresh process per run (niced to the lowest priority, `SWEEP_WORKERS` at a time), and save each finished
     pair immediately, so a power-off (the machine is only on 09:00-16:00) loses at most the runs in flight,
  4. nothing pending -> sleep and look again (a new day completes at 15:40 IST).

Environment: POSTGRES_DSN (the nifty DB), SWEEP_FEED_DIR=/data/feed, SWEEP_CACHE_DIR=/data/replay-cache,
SWEEP_WORKERS=3, SWEEP_COMBOS=stage1, SWEEP_SAVE_TRADES=1, SWEEP_IDLE_S=300, SWEEP_EXACT=0, SWEEP_ONLY_DAYS (comma list, tests).
Never imports the live app's server code paths that talk to the outside; the replay engine uses fakes for the DB/feed.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
from concurrent.futures.process import BrokenProcessPool
import multiprocessing as mp
import os
import signal
import sys
import time
import traceback
from typing import Dict, List, Tuple

from app.replay import combos as combos_mod
from app.replay import daydata, feedlog, history, store
from app.replay.engine import ENGINE_VERSION


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ───────────── worker side (fresh process per task) ─────────────

def _init_worker() -> None:
    try:
        os.nice(19)
    except OSError:
        pass


def build_cache_task(feed_dir: str, day: str, cache_dir: str) -> str:
    return daydata.build_day_cache(feed_dir, day, cache_dir, log=lambda m: None)


def run_one(cache_dir: str, day: str, params: dict, index_hist: dict, exact: bool) -> dict:
    """Runs in its own process. Returns a slim result (no bars)."""
    from app.replay import engine
    data = daydata.load_day_cache(cache_dir, day)
    res = engine.run_day_sync(data, index_hist, params, exact=exact, use_recorded_settings=False, quiet=True)
    for k in ("final_bars", "final_index_bars", "probes"):
        res.pop(k, None)
    res["base_rows"] = (data.get("settings") or {}).get("rows") or {}
    return res


# ───────────── parent side ─────────────

class Sweep:
    def __init__(self) -> None:
        self.dsn = os.environ["POSTGRES_DSN"]
        self.feed_dir = os.environ.get("SWEEP_FEED_DIR", "/data/feed")
        self.cache_dir = os.environ.get("SWEEP_CACHE_DIR", "/data/replay-cache")
        self.workers = max(1, int(os.environ.get("SWEEP_WORKERS", "3")))
        self.combo_set = os.environ.get("SWEEP_COMBOS", "stage1")
        self.save_trades = os.environ.get("SWEEP_SAVE_TRADES", "1") != "0"
        self.idle_s = max(10, int(os.environ.get("SWEEP_IDLE_S", "300")))
        self.exact = os.environ.get("SWEEP_EXACT", "0") == "1"
        only = os.environ.get("SWEEP_ONLY_DAYS", "").strip()
        self.only_days = {d.strip() for d in only.split(",") if d.strip()}
        self.stop = False
        self.failures: Dict[Tuple[str, str], int] = {}
        self._complete_memo: Dict[str, Tuple[tuple, bool]] = {}      # day -> (file signature, complete?) : day_status decompresses the whole day
        self.ctx = mp.get_context("spawn")

    def complete_days(self) -> List[str]:
        out = []
        for day in feedlog.list_days(self.feed_dir):
            if self.only_days and day not in self.only_days:
                continue
            sig = tuple(daydata.source_signature(self.feed_dir, day))
            memo = self._complete_memo.get(day)
            if memo is not None and memo[0] == sig:
                ok = memo[1]
            else:
                ok, why = feedlog.day_status(self.feed_dir, day)
                self._complete_memo[day] = (sig, ok)
            if ok:
                out.append(day)
        return sorted(out)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: setattr(self, "stop", True))
        combo_list = combos_mod.COMBO_SETS[self.combo_set]
        limit = int(os.environ.get("SWEEP_LIMIT", "0") or 0)          # tests: only the first N combinations
        by_id = {combos_mod.combo_id(c): c for c in (combo_list[:limit] if limit else combo_list)}
        log(f"sweep start: {len(by_id)} combinations ({self.combo_set}), workers {self.workers}, engine v{ENGINE_VERSION}")
        while not self.stop:
            try:
                did_work = await self.pass_once(by_id)
            except Exception:                                                        # noqa: BLE001
                log("sweep pass failed:\n" + traceback.format_exc())
                did_work = False
            if self.stop:
                break
            if not did_work:
                await self._sleep(self.idle_s)
        log("sweep stopped")

    async def _sleep(self, s: float) -> None:
        end = time.time() + s
        while not self.stop and time.time() < end:
            await asyncio.sleep(1)

    async def pass_once(self, by_id: dict) -> bool:
        conn = await store.connect(self.dsn)
        try:
            await store.ensure_schema(conn)
            await store.register_combos(conn, [(cid, c["label"], combos_mod.full_params(c)) for cid, c in by_id.items()])
            done = await store.done_pairs(conn, ENGINE_VERSION)
        finally:
            await conn.close()
        days = await asyncio.get_running_loop().run_in_executor(None, self.complete_days)
        todo: Dict[str, List[str]] = {}
        for day in days:
            if self.failures.get(("__cache__", day), 0) >= 2:
                continue                                   # this day's cache cannot be built: do not let it block newer days
            pend = [cid for cid in by_id if (cid, day) not in done and self.failures.get((cid, day), 0) < 2]
            if pend:
                todo[day] = pend
        if not todo:
            return False
        day = sorted(todo)[0]
        await self.run_day(day, todo[day], by_id)
        return True

    async def run_day(self, day: str, pending: List[str], by_id: dict) -> None:
        loop = asyncio.get_running_loop()
        log(f"day {day}: {len(pending)} runs pending")
        pool = cf.ProcessPoolExecutor(max_workers=self.workers, mp_context=self.ctx, initializer=_init_worker,
                                      max_tasks_per_child=1)
        try:
            if not daydata.cache_is_current(self.cache_dir, self.feed_dir, day):
                log(f"day {day}: building day cache")
                try:
                    await loop.run_in_executor(pool, build_cache_task, self.feed_dir, day, self.cache_dir)
                except Exception:                                                    # noqa: BLE001
                    self.failures[("__cache__", day)] = self.failures.get(("__cache__", day), 0) + 1
                    log(f"day {day}: cache build FAILED\n{traceback.format_exc()}")
                    return
            ih = await history.load_index_history(self.dsn, day)

            async def one(cid: str):
                params = combos_mod.full_params(by_id[cid])
                try:
                    return cid, await loop.run_in_executor(pool, run_one, self.cache_dir, day, params, ih, self.exact), None
                except BrokenProcessPool:
                    return cid, None, "POOLBROKEN"
                except Exception:                                                    # noqa: BLE001
                    return cid, None, traceback.format_exc()

            pool_broken: list = []
            tasks = [asyncio.ensure_future(one(cid)) for cid in pending]
            conn = await store.connect(self.dsn)
            try:
                for coro in asyncio.as_completed(tasks):
                    cid, res, err = await coro
                    if err == "POOLBROKEN":
                        # a worker died (likely out of memory): not this combination's fault. Retry the day with fewer workers.
                        if not pool_broken:
                            pool_broken.append(1)
                            self.workers = max(1, self.workers - 1)
                            log(f"day {day}: a worker process died (memory?) - retrying with {self.workers} worker(s)")
                        continue
                    if err is not None:
                        self.failures[(cid, day)] = self.failures.get((cid, day), 0) + 1
                        log(f"day {day} {by_id[cid]['label']}: run FAILED\n{err}")
                        continue
                    if res["errors"]:
                        log(f"day {day} {by_id[cid]['label']}: engine errors {res['errors'][:3]}")
                    await store.save_result(conn, cid, day, res, res.get("base_rows") or {}, self.save_trades)
                    log(f"day {day} {by_id[cid]['label']:<20s} trades {res['n_trades']:3d} net {res['net']:9.1f} "
                        f"({res['stats']['wall_s']:.0f}s{', ENGINE ERRORS' if res['errors'] else ''})")
                    if self.stop:
                        break
            finally:
                for t in tasks:
                    t.cancel()
                await conn.close()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


def main() -> int:
    sw = Sweep()
    asyncio.run(sw.run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
