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
SWEEP_WORKERS=3, SWEEP_COMBOS=stage1|dials|mix|all (compose default all; SWEEP_RANDOM_N, SWEEP_RANDOM_SEED size/seed the random mixes), SWEEP_SAVE_TRADES=1, SWEEP_IDLE_S=300, SWEEP_EXACT=0, SWEEP_ONLY_DAYS (comma list, tests),
SWEEP_SOURCE=api|files|auto|db (default api: the ticks come from the backend REST API `historical-data?include_info=true`, see
apisource.py: no database access, never during market hours, the day cache is a TEMPORARY working file that is deleted when the
day's runs are all finished; `files` = only the recorder's files; `auto` = the file when the day's recording is complete, else the
feeder's tick log `app_info_history`; `db` = the tick log only; see dbsource.py), SWEEP_TICKS_DSN (the `algo` database for
`auto`/`db`; default = POSTGRES_DSN with the database name replaced by `algo`), SWEEP_KEEP_API_CACHE=1 (keep the API day caches),
SWEEP_API_BASE, SWEEP_API_PAUSE_MS, SWEEP_API_WINDOW_MIN, SWEEP_API_SYMBOLS, SWEEP_API_DAYS_BACK (see apisource.py).
Never imports the live app's server code paths that talk to the outside; the replay engine uses fakes for the DB/feed.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import glob
import json
import re
import shutil
from datetime import date, datetime
from zoneinfo import ZoneInfo
from concurrent.futures.process import BrokenProcessPool
import multiprocessing as mp
import os
import signal
import sys
import time
import traceback
from typing import Dict, List, Optional, Tuple

from app.replay import combos as combos_mod
from app.replay import apisource, daydata, dbsource, feedlog, history, store
from app.replay.engine import ENGINE_VERSION

IST = ZoneInfo("Asia/Kolkata")
MIN_FREE_FOR_BUILD = 12 * 1024 ** 3      # the recorder pauses below 10 GB free; keep 2 GB of headroom


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ───────────── worker side (fresh process per task) ─────────────

def _init_worker() -> None:
    try:
        os.nice(19)
    except OSError:
        pass


def build_cache_task(feed_dir: str, day: str, cache_dir: str, ticks_dsn: Optional[str] = None, use_api: bool = False) -> str:
    if use_api:                                     # a day taken from the backend API (ticks of the feeder's tick log)
        return apisource.build_day_cache(day, cache_dir, log=lambda m: None)
    if ticks_dsn:                                   # a day taken from the feeder's tick log, not from a recording
        return dbsource.build_day_cache(ticks_dsn, day, cache_dir, log=lambda m: None)
    return daydata.build_day_cache(feed_dir, day, cache_dir, log=lambda m: None)


def run_one(cache_dir: str, day: str, params: dict, index_hist: dict, exact: bool) -> dict:
    """Runs in its own process. Returns a slim result (no bars)."""
    from app.replay import engine
    try:
        data = daydata.load_day_cache(cache_dir, day)
    except (MemoryError, OSError):
        raise                      # says nothing about the file: keep a cache that may be perfectly good
    except Exception:
        # A damaged pickle (power cut) still has a matching sidecar, so it looked current for ever: drop the sidecar to get
        # it rebuilt on the next pass (the failure count in the parent still bounds the retries).
        daydata.invalidate_cache(cache_dir, day)
        raise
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
        self.workers_cfg = max(1, int(os.environ.get("SWEEP_WORKERS", "3")))
        self.workers = self.workers_cfg
        self._workers_day: Optional[str] = None            # the day the current (possibly reduced) worker count belongs to
        self.combo_set =os.environ.get("SWEEP_COMBOS", "stage1")
        self.save_trades = os.environ.get("SWEEP_SAVE_TRADES", "1") != "0"
        self.idle_s = max(10, int(os.environ.get("SWEEP_IDLE_S", "300")))
        self.exact = os.environ.get("SWEEP_EXACT", "0") == "1"
        only = os.environ.get("SWEEP_ONLY_DAYS", "").strip()
        self.only_days = {d.strip() for d in only.split(",") if d.strip()}
        src = os.environ.get("SWEEP_SOURCE", "api").strip().lower()
        self.source = src if src in ("api", "files", "auto", "db") else "api"
        self.ticks_dsn = dbsource.default_ticks_dsn(self.dsn) if self.source in ("auto", "db") else None
        self._api_not_ok: Dict[str, float] = {}              # day -> time of the last "tick log not usable" answer (retry later)
        self._api_ok: Dict[str, float] = {}                  # day -> time of the last "usable" answer (not asked again at once)
        self._db_days: set = set()                          # days that are built from the tick log (this pass)
        self._api_days: set = set()                         # the part of them that is read through the API (this pass)
        self.stop = False
        self.status: dict = {"state": "starting", "detail": "", "day": None, "runs_done": 0, "runs_total": 0, "queued_days": [],
                             "last_error": None, "source": self.source, "engine_version": ENGINE_VERSION,
                             "combo_set": self.combo_set, "combos": [],
                             "started_at": datetime.now(IST).isoformat(timespec="seconds")}
        self._schema_ok = False
        self.failures: Dict[Tuple[str, str], int] = {}
        self._complete_memo: Dict[str, Tuple[tuple, bool]] = {}      # day -> (file signature, complete?) : day_status decompresses the whole day
        self.ctx = mp.get_context("spawn")

    def complete_days(self, by_id: Optional[dict] = None, done: Optional[set] = None) -> List[str]:
        """Days with a full clean recording. With `by_id`/`done` given, days that have nothing pending are
        skipped WITHOUT the (slow, whole-file decompression) day_status check."""
        out = []
        now_ist = datetime.now(IST)
        today = now_ist.strftime("%Y-%m-%d")
        for day in feedlog.list_days(self.feed_dir):
            if self.only_days and day not in self.only_days:
                continue
            if day == today and (now_ist.hour, now_ist.minute) < (15, 41):
                continue                                    # still being recorded (the session_end marker is written at 15:40)
            if by_id is not None and done is not None and all((cid, day) in done for cid in by_id):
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
        if self.source == "api":
            out = self._add_api_days(out, now_ist, today, by_id, done)
        elif self.source != "files":
            out = self._add_db_days(out, now_ist, today, by_id, done)
        return sorted(set(out) | set(self._orphan_days(by_id, done)))

    def _add_api_days(self, out: List[str], now_ist, today: str, by_id: Optional[dict], done: Optional[set]) -> List[str]:
        """Days without a complete recording, read through the backend API. A day whose (temporary) cache is still valid
        needs no API call; a new build is never started during market hours."""
        have = set(out)
        self._db_days, self._api_days = set(), set()
        market = apisource.market_open_now(now_ist)
        try:
            days = apisource.list_days()
        except Exception:                                                            # noqa: BLE001
            log("API day list failed:\n" + traceback.format_exc())
            return out
        for day in days:
            if day in have or (self.only_days and day not in self.only_days):
                continue
            if dbsource.cache_is_file_built(self.cache_dir, day):
                continue                                    # an exact cache from the recording is never replaced
            if day == today and (now_ist.hour, now_ist.minute) < (15, 41):
                continue                                    # the session is still running
            if by_id is not None and done is not None and all((cid, day) in done for cid in by_id):
                continue
            if dbsource.cache_is_current(self.cache_dir, day):
                out.append(day)                             # a cache from an earlier pass: no API call
                self._db_days.add(day)
                self._api_days.add(day)
                continue
            if market:
                continue                                    # no tick pull while the market is open
            if time.time() - self._api_not_ok.get(day, 0.0) < 1800:
                continue                                    # judged not usable a moment ago
            if time.time() - self._api_ok.get(day, 0.0) < 1800:
                ok, why = True, "ok"                        # judged usable a moment ago (its build is still to come)
            else:
                try:
                    ok, why = apisource.day_status(day)
                except Exception:                                                    # noqa: BLE001
                    log(f"day {day}: API check failed:\n" + traceback.format_exc())
                    continue
                if ok:
                    self._api_ok[day] = time.time()
            if ok:
                out.append(day)
                self._db_days.add(day)
                self._api_days.add(day)
            else:
                self._api_not_ok[day] = time.time()
                log(f"day {day}: not usable through the API ({why})")
        return out

    def _drop_finished_api_caches(self, by_id: dict, done: set) -> None:
        """The API day cache is a temporary working file: delete it once every combination has finished that day."""
        if os.environ.get("SWEEP_KEEP_API_CACHE", "0") == "1":
            return
        for sig in glob.glob(os.path.join(self.cache_dir, "day-*.sig.json")):
            m = re.match(r"day-(\d{4}-\d{2}-\d{2})\.sig\.json$", os.path.basename(sig))
            if not m:
                continue
            day = m.group(1)
            try:
                with open(sig) as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("from") == "api" and all((cid, day) in done for cid in by_id):
                    for f2 in glob.glob(os.path.join(self.cache_dir, f"day-{day}.*")):
                        os.remove(f2)
                    log(f"day {day}: all runs finished - temporary API day cache deleted")
            except (OSError, ValueError):
                pass

    def _orphan_days(self, by_id: Optional[dict], done: Optional[set]) -> List[str]:
        """Days whose recording is gone but whose exact day cache is still valid: they stay sweepable (new combinations)."""
        have = set(feedlog.list_days(self.feed_dir))
        out = []
        for f in glob.glob(os.path.join(self.cache_dir, "day-*.pkl")):
            m = re.match(r"day-(\d{4}-\d{2}-\d{2})\.pkl$", os.path.basename(f))
            if not m or m.group(1) in have:
                continue
            day = m.group(1)
            if self.only_days and day not in self.only_days:
                continue
            if by_id is not None and done is not None and all((cid, day) in done for cid in by_id):
                continue
            if dbsource.cache_is_file_built(self.cache_dir, day):
                out.append(day)
        return out

    def _add_db_days(self, out: List[str], now_ist, today: str, by_id: Optional[dict], done: Optional[set]) -> List[str]:
        """Days judged on the tick log: all of them (SWEEP_SOURCE=db) or only those without a complete recording (auto)."""
        have = set(out) if self.source == "auto" else set()
        self._db_days = set()
        if self.source == "db":
            out = []
        try:
            days = asyncio.run(dbsource.list_days(self.ticks_dsn))
            for day in days:
                if day in have or (self.only_days and day not in self.only_days):
                    continue
                if dbsource.cache_is_file_built(self.cache_dir, day):
                    continue                                # an exact cache from the recording is never replaced by a tick-log one
                if day == today and (now_ist.hour, now_ist.minute) < (15, 41):
                    continue                                # the session is still running
                if by_id is not None and done is not None and all((cid, day) in done for cid in by_id):
                    continue
                ok, why = asyncio.run(dbsource.day_status(self.ticks_dsn, day))
                if ok:
                    out.append(day)
                    self._db_days.add(day)
                else:
                    log(f"day {day}: tick log not usable ({why})")
        except Exception:                                                            # noqa: BLE001
            log("tick-log day check failed:\n" + traceback.format_exc())
        return out

    def _cache_current(self, day: str) -> bool:
        if day in self._db_days:
            return dbsource.cache_is_current(self.cache_dir, day)
        if daydata.cache_is_current(self.cache_dir, self.feed_dir, day):
            return True
        # recording pruned away: its exact cache is still the day's data
        return not daydata.source_signature(self.feed_dir, day) and dbsource.cache_is_file_built(self.cache_dir, day)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: setattr(self, "stop", True))
        combo_list = combos_mod.COMBO_SETS[self.combo_set]
        limit = int(os.environ.get("SWEEP_LIMIT", "0") or 0)          # tests: only the first N combinations
        by_id = {combos_mod.combo_id(c): c for c in (combo_list[:limit] if limit else combo_list)}
        log(f"sweep start: {len(by_id)} combinations ({self.combo_set}), workers {self.workers}, engine v{ENGINE_VERSION}")
        self.status["combos"] = [{"id": cid, "label": c["label"]} for cid, c in by_id.items()]
        beat = asyncio.ensure_future(self._heartbeat())
        try:
            while not self.stop:
                try:
                    did_work = await self.pass_once(by_id)
                except Exception:                                                    # noqa: BLE001
                    err = traceback.format_exc()
                    log("sweep pass failed:\n" + err)
                    self._set("error", "the last pass failed; it will try again", last_error=err.strip().splitlines()[-1][:300])
                    await self._publish()
                    did_work = False
                if self.stop:
                    break
                if not did_work:
                    await self._sleep(self.idle_s)
        finally:
            beat.cancel()
            self._set("stopped", "the sweep container is stopping", day=None)
            await self._publish()
        log("sweep stopped")

    # ── status row for the app's /replay page (never allowed to disturb the sweep) ──

    def _set(self, state: str, detail: str = "", **kw) -> None:
        self.status.update(state=state, detail=detail, **kw)

    async def _publish(self) -> None:
        try:
            conn = await asyncio.wait_for(store.connect(self.dsn), 10)
            try:
                if not self._schema_ok:
                    await store.ensure_schema(conn)
                    self._schema_ok = True
                await asyncio.wait_for(store.set_status(conn, dict(self.status)), 10)
            finally:
                await conn.close()
        except Exception:                                                            # noqa: BLE001
            pass

    async def _heartbeat(self) -> None:
        """Refresh the status row every 30 s, also while a long day-cache build blocks the main loop."""
        while True:
            await self._publish()
            await asyncio.sleep(30)

    async def _sleep(self, s: float) -> None:
        end = time.time() + s
        while not self.stop and time.time() < end:
            await asyncio.sleep(1)

    async def _ensure_tapes(self) -> None:
        """GPU run (2026-12-27): while a day's API cache is still on disk, record its market tapes (3 ITM-offset pairs, ~8 min,
        one at a time) into `sweep_tape`, so every finished day can be used by the GPU notebook. Never raises: a failure is
        counted per day (2 tries) and only costs the tapes. `SWEEP_TAPES=0` switches it off."""
        if os.environ.get("SWEEP_TAPES", "1") != "1" or self.source != "api":
            return
        from app.replay import tapebuild
        pairs = tapebuild._parse_pairs(tapebuild.DEFAULT_PAIRS)
        for sig in sorted(glob.glob(os.path.join(self.cache_dir, "day-*.sig.json"))):
            m = re.match(r"day-(\d{4}-\d{2}-\d{2})\.sig\.json$", os.path.basename(sig))
            if not m or self.failures.get(("__tape__", m.group(1)), 0) >= 2:
                continue
            day = m.group(1)
            try:
                with open(sig) as f:
                    if (json.load(f) or {}).get("from") != "api":
                        continue
                if not dbsource.cache_is_current(self.cache_dir, day):
                    continue
                self._set("recording_tapes", f"day {day}: recording the market tapes for the GPU run", day=day)
                await self._publish()
                failed = await tapebuild._run(day, pairs, self.cache_dir, 1, True, log=log)
                if failed:
                    self.failures[("__tape__", day)] = self.failures.get(("__tape__", day), 0) + 1
            except Exception:                                                        # noqa: BLE001
                self.failures[("__tape__", day)] = self.failures.get(("__tape__", day), 0) + 1
                log(f"day {day}: recording the tapes FAILED\n{traceback.format_exc()}")

    async def pass_once(self, by_id: dict) -> bool:
        conn = await store.connect(self.dsn)
        try:
            await store.ensure_schema(conn)
            await store.register_combos(conn, [(cid, c["label"], combos_mod.full_params(c)) for cid, c in by_id.items()])
            done = await store.done_pairs(conn, ENGINE_VERSION)
        finally:
            await conn.close()
        self._set("checking", "looking for days to run")
        self._prune_cache()
        await self._ensure_tapes()
        self._drop_finished_api_caches(by_id, done)
        days = await asyncio.get_running_loop().run_in_executor(None, self.complete_days, by_id, done)
        todo: Dict[str, List[str]] = {}
        for day in days:
            if self.failures.get(("__cache__", day), 0) >= 2:
                continue                                   # this day's cache cannot be built: do not let it block newer days
            pend = [cid for cid in by_id if (cid, day) not in done and self.failures.get((cid, day), 0) < 2]
            if pend:
                todo[day] = pend
        self.status["queued_days"] = sorted(todo)
        if not todo:
            wait = (" (market hours: no API pulls until 15:40 IST)"
                    if self.source == "api" and apisource.market_open_now() else "")
            self._set("idle", "nothing pending" + wait, day=None, runs_done=0, runs_total=0)
            await self._publish()
            return False
        # skip days whose cache cannot be built for lack of disk: they must not block newer, already cached days
        order = sorted(todo)
        day = next((d for d in order if not self._disk_blocks(d)), None)
        if day != order[0]:
            log(f"day {order[0]}: not enough free disk to build the day cache - skipping it for now")
        if day is None:
            return False
        if day != self._workers_day:                       # a worker-death retry reduces the count for ONE day only
            self.workers, self._workers_day = self.workers_cfg, day
        return await self.run_day(day, todo[day], by_id)

    def _disk_blocks(self, day: str) -> bool:
        """True if `day` needs a cache build and there is not enough free disk for one."""
        if self._cache_current(day):
            return False
        free = shutil.disk_usage(self.cache_dir).free if os.path.isdir(self.cache_dir) else 1 << 60
        return free < MIN_FREE_FOR_BUILD

    def _prune_cache(self) -> None:
        """Delete day caches older than SWEEP_CACHE_KEEP_DAYS (default 30, as the recorder's files). Never because the
        recording or the tick log is gone: the cache may be the only copy of that day."""
        try:
            keep = max(1, int(os.environ.get("SWEEP_CACHE_KEEP_DAYS", "30")))
        except ValueError:
            keep = 30
        try:
            dbsource.prune_old_caches(self.cache_dir, keep)
        except OSError:
            pass

    async def run_day(self, day: str, pending: List[str], by_id: dict) -> bool:
        """True if the pass did (or attempted) work; False to make the caller idle instead of retrying at once."""
        loop = asyncio.get_running_loop()
        log(f"day {day}: {len(pending)} runs pending")
        self._set("running", f"day {day}: starting", day=day, runs_done=0, runs_total=len(pending))
        await self._publish()
        pool = cf.ProcessPoolExecutor(max_workers=self.workers, mp_context=self.ctx, initializer=_init_worker,
                                      max_tasks_per_child=1)
        try:
            if not self._cache_current(day):
                free = shutil.disk_usage(self.cache_dir).free if os.path.isdir(self.cache_dir) else 1 << 60
                if free < MIN_FREE_FOR_BUILD:
                    # the recorder pauses (and the day is lost) below its own 10 GB guard: never eat into it
                    log(f"day {day}: only {free / 1024 ** 3:.1f} GB free - not building the day cache now")
                    return False
                log(f"day {day}: building day cache" + (" from the API" if day in self._api_days
                                                         else " from the tick log" if day in self._db_days else ""))
                self._set("building_cache", f"day {day}: building the day cache" + (" from the API (about 8 minutes)" if day in self._api_days
                                                                                  else ""), day=day)
                await self._publish()
                try:
                    await loop.run_in_executor(pool, build_cache_task, self.feed_dir, day, self.cache_dir,
                                               self.ticks_dsn if day in self._db_days and day not in self._api_days else None,
                                               day in self._api_days)
                except Exception:                                                    # noqa: BLE001
                    self.failures[("__cache__", day)] = self.failures.get(("__cache__", day), 0) + 1
                    log(f"day {day}: cache build FAILED\n{traceback.format_exc()}")
                    self._set("error", f"day {day}: the day cache could not be built", day=day,
                              last_error=traceback.format_exc().strip().splitlines()[-1][:300])
                    await self._publish()
                    return True
            self._set("running", f"day {day}: running combinations", day=day)
            await self._publish()
            ih = await history.load_index_history(self.dsn, day)

            gate = asyncio.Semaphore(self.workers)             # only `workers` runs are really started at a time (see below)

            async def finished_elsewhere(cid: str) -> bool:
                """A remote worker (Colab) may have finished this pair while it waited: do not run it twice. Checked at the
                moment the run really starts; any trouble reading the table means 'run it'."""
                try:
                    c2 = await store.connect(self.dsn)
                    try:
                        return bool(await c2.fetchval(
                            "SELECT 1 FROM sweep_day WHERE combo_id = $1 AND day = $2 AND engine_version = $3",
                            cid, date.fromisoformat(day), ENGINE_VERSION))
                    finally:
                        await c2.close()
                except Exception:                                                    # noqa: BLE001
                    return False

            async def one(cid: str):
                params = combos_mod.full_params(by_id[cid])
                async with gate:
                    if self.stop:
                        return cid, None, "STOPPED"
                    if await finished_elsewhere(cid):
                        return cid, None, "ALREADY_DONE"
                    return await run_it(cid, params)

            async def run_it(cid: str, params: dict):
                try:
                    return cid, await loop.run_in_executor(pool, run_one, self.cache_dir, day, params, ih, self.exact), None
                except BrokenProcessPool:
                    return cid, None, "POOLBROKEN"
                except Exception:                                                    # noqa: BLE001
                    return cid, None, traceback.format_exc()

            broken: set = set()                               # runs lost because a worker process died
            single = self.workers == 1
            tasks = [asyncio.ensure_future(one(cid)) for cid in pending]
            conn = await store.connect(self.dsn)
            try:
                for coro in asyncio.as_completed(tasks):
                    cid, res, err = await coro
                    if err == "STOPPED":
                        continue
                    if err == "ALREADY_DONE":
                        log(f"day {day} {by_id[cid]['label']}: already finished by another worker - skipped")
                        self.status["runs_done"] = int(self.status.get("runs_done", 0)) + 1
                        continue
                    if err == "POOLBROKEN":
                        # a worker died (likely out of memory): not this combination's fault. Retry the day with fewer workers.
                        if not broken:
                            self.workers = max(1, self.workers - 1)
                            log(f"day {day}: a worker process died (memory?) - retrying with {self.workers} worker(s)")
                        broken.add(cid)
                        continue
                    if err is not None:
                        self.failures[(cid, day)] = self.failures.get((cid, day), 0) + 1
                        log(f"day {day} {by_id[cid]['label']}: run FAILED\n{err}")
                        self.status["last_error"] = f"{by_id[cid]['label']} on {day}: " + err.strip().splitlines()[-1][:250]
                        continue
                    if res["errors"]:
                        log(f"day {day} {by_id[cid]['label']}: engine errors {res['errors'][:3]}")
                    await store.save_result(conn, cid, day, res, res.get("base_rows") or {}, self.save_trades)
                    log(f"day {day} {by_id[cid]['label']:<20s} trades {res['n_trades']:3d} net {res['net']:9.1f} "
                        f"({res['stats']['wall_s']:.0f}s{', ENGINE ERRORS' if res['errors'] else ''})")
                    self.status["runs_done"] = int(self.status.get("runs_done", 0)) + 1
                    await self._publish()
                    if self.stop:
                        break
                if single and broken:
                    # One worker runs in submission order, so the FIRST lost run is the one that kills its process;
                    # the others only lost the pool. Count just that one (skipped after 2).
                    cid = min(broken, key=pending.index)
                    self.failures[(cid, day)] = self.failures.get((cid, day), 0) + 1
            finally:
                for t in tasks:
                    t.cancel()
                await conn.close()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return True


def main() -> int:
    sw = Sweep()
    asyncio.run(sw.run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
