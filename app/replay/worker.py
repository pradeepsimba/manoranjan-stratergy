"""
Remote replay worker (added 2026-12-27): runs replay (combination, day) pairs on ANOTHER machine (Google Colab) and reports
back to the strategy app through /api/replay-worker/* (see app/api/replay_worker_api.py).

    python -m app.replay.worker --server https://algo.vaangamart.com:8082 --day 2026-12-24 \
           --cache-dir DIR --state-dir DIR            (token in the environment variable REPLAY_WORKER_TOKEN)

What it does, in order:
  1. checks the day (a past weekday; today only after 15:41 IST) and asks the server for the PLAN: the sweep's current
     combinations (id, label, full params), the engine version, and which pairs of that day are already finished;
  2. first re-sends any result saved in the outbox that the server never confirmed (a previous session died mid-upload);
  3. if everything is finished: stops. Otherwise it builds the day cache from the public backend API (ticks), never during
     market hours (09:00-15:40 IST), or reuses the one on disk (keep --cache-dir on Google Drive to survive a disconnect);
  4. gets the index warm-up bars from the server (the worker has no database), then runs the pending combinations in separate
     processes (one run per process, the engine's rule) with the SAME `run_one` the sweep container uses;
  5. every finished run is written to the outbox FIRST, then uploaded; the outbox file is removed once the server confirms.
     A heartbeat reports progress every 30 s. Stop it any time: starting it again resumes from the server's finished list.

Needs Python 3.11+ (`max_tasks_per_child`). The token is never printed or written anywhere.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import multiprocessing as mp
import os
import random
import signal
import sys
import threading
import time
import traceback
from concurrent.futures.process import BrokenProcessPool
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

os.environ.setdefault("TZ", "Asia/Kolkata")            # Colab runs in UTC; every time rule of the replay is IST
if hasattr(time, "tzset"):
    time.tzset()

import httpx                                           # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
MAX_FAILURES = 2
HEARTBEAT_S = 30


def log(msg: str) -> None:
    print(datetime.now(IST).strftime("%H:%M:%S"), msg, flush=True)


class ServerError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status


class Server:
    """Thin client of /api/replay-worker/*. The token comes from the environment and is only ever sent as a header."""

    def __init__(self, base: str, token: str, verify: bool = True):
        self.base = base.rstrip("/") + "/api/replay-worker"
        self._http = httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0), verify=verify,
                                  headers={"Authorization": "Bearer " + token})

    def _call(self, method: str, path: str, **kw) -> httpx.Response:
        last: Optional[Exception] = None
        for attempt in range(4):
            try:
                r = self._http.request(method, self.base + path, **kw)
            except httpx.HTTPError as e:                                   # network trouble: retry
                last = e
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 500 and attempt < 3:
                last = ServerError(r.status_code, r.text[:200])
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                try:
                    detail = r.json().get("detail", r.text[:200])
                except ValueError:
                    detail = r.text[:200]
                raise ServerError(r.status_code, str(detail))
            return r
        raise ConnectionError(f"the server could not be reached ({last.__class__.__name__ if last else 'unknown'})")

    def get_json(self, path: str, **params) -> Dict[str, Any]:
        return self._call("GET", path, params=params).json()

    def post_json(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._call("POST", path, content=json.dumps(body, default=str),
                          headers={"Content-Type": "application/json"}).json()

    def close(self) -> None:
        self._http.close()


# ───────────────────────────── outbox (results not yet confirmed by the server) ─────────────────────────────

class Outbox:
    def __init__(self, state_dir: str):
        self.dir = os.path.join(state_dir, "outbox")
        self.rejected = os.path.join(state_dir, "rejected")
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(self.rejected, exist_ok=True)

    def path(self, day: str, cid: str) -> str:
        return os.path.join(self.dir, f"{day}__{cid}.json")

    def put(self, day: str, cid: str, payload: dict) -> str:
        p = self.path(day, cid)
        tmp = p + f".tmp{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(payload, f, default=str)
        os.replace(tmp, p)
        return p

    def files(self) -> List[str]:
        return sorted(os.path.join(self.dir, f) for f in os.listdir(self.dir) if f.endswith(".json"))


def upload_file(server: Server, path: str) -> str:
    """'ok' (stored, file removed), 'kept' (network trouble, will retry later) or 'rejected' (moved aside)."""
    try:
        with open(path) as f:
            payload = json.load(f)
    except (OSError, ValueError):
        return "rejected"
    try:
        server.post_json("/result", payload)
    except ServerError as e:
        if e.status in (401, 404, 409):
            raise                                                           # wrong token / worker off / engine mismatch: stop
        log(f"the server rejected {os.path.basename(path)}: {e}")
        return "rejected"
    except ConnectionError as e:
        log(f"upload of {os.path.basename(path)} postponed: {e}")
        return "kept"
    try:
        os.remove(path)
    except OSError:
        pass
    return "ok"


def flush_outbox(server: Server, outbox: Outbox) -> int:
    n = 0
    for path in outbox.files():
        res = upload_file(server, path)
        if res == "ok":
            n += 1
        elif res == "rejected":
            try:
                os.replace(path, os.path.join(outbox.rejected, os.path.basename(path)))
            except OSError:
                pass
    return n


# ───────────────────────────── progress heartbeat ─────────────────────────────

class Progress:
    def __init__(self, server: Server, worker_id: str, where: str):
        self.server, self.worker_id, self.where = server, worker_id, where
        self.state: Dict[str, Any] = {"state": "starting", "detail": "", "day": None, "runs_done": 0, "runs_total": 0,
                                      "last_error": None, "started_at": datetime.now(IST).isoformat(timespec="seconds")}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def set(self, **kw) -> None:
        with self._lock:
            self.state.update(kw)

    def start(self) -> None:
        self._t.start()

    def push(self) -> None:
        with self._lock:
            body = dict(self.state, worker_id=self.worker_id, where=self.where)
        try:
            self.server.post_json("/progress", body)
        except Exception as e:                                              # noqa: BLE001  a status never stops the work
            log(f"(progress not sent: {e})")

    def _loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            self.push()

    def stop(self) -> None:
        self._stop.set()


# ───────────────────────────── helpers ─────────────────────────────

def memory_gb() -> float:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1048576
    except OSError:
        pass
    return 4.0


def default_workers() -> int:
    return max(1, min(os.cpu_count() or 1, int(memory_gb() // 3)))     # a run holds the day (about 1.5 GB) in memory


def check_day(day: str) -> None:
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise SystemExit(f"'{day}' is not a date (use YYYY-MM-DD)")
    now = datetime.now(IST)
    if d.weekday() >= 5:
        raise SystemExit(f"{day} is a weekend: there is no trading data")
    if d > now.date() or (d == now.date() and (now.hour, now.minute) < (15, 41)):
        raise SystemExit(f"{day}: the day is not finished yet (a day can be replayed after 15:41 IST)")


def worker_identity(state_dir: str) -> str:
    p = os.path.join(state_dir, "worker_id")
    try:
        with open(p) as f:
            wid = f.read().strip()
        if wid:
            return wid
    except OSError:
        pass
    wid = "colab-%04x" % random.randrange(65536)
    os.makedirs(state_dir, exist_ok=True)
    with open(p, "w") as f:
        f.write(wid)
    return wid


def result_payload(cid: str, day: str, res: dict) -> dict:
    trades = [{k: t.get(k) for k in ("instrument", "direction", "strike", "option_type", "entry_time", "exit_time",
                                     "entry_premium", "exit_premium", "gross", "fees", "net", "exit_reason", "score")}
              for t in res["trades"]]
    return {"combo_id": cid, "day": day, "engine_version": int(res["engine_version"]), "wins": int(res["wins"]),
            "gross": float(res["gross"]), "fees": float(res["fees"]), "net": float(res["net"]),
            "no_price_passes": int(res.get("no_price_passes", 0)), "n_errors": len(res.get("errors") or []),
            "run_s": float(res["stats"]["wall_s"]), "base": res.get("base_rows") or {}, "trades": trades}


def _copy_cache(day: str, src_dir: str, dst_dir: str) -> None:
    import shutil
    from app.replay import daydata
    os.makedirs(dst_dir, exist_ok=True)
    for p in (daydata.cache_path(src_dir, day), daydata._sig_path(src_dir, day)):             # day file first, sidecar last
        tmp = os.path.join(dst_dir, os.path.basename(p) + f".tmp{os.getpid()}")
        shutil.copyfile(p, tmp)
        os.replace(tmp, os.path.join(dst_dir, os.path.basename(p)))


def build_cache_if_needed(day: str, cache_dir: str, progress: Progress, backup_dir: Optional[str] = None) -> None:
    """Day file on the local disk (fast to read for every run). `backup_dir` (Google Drive) keeps a copy so a disconnected
    session does not have to download the day again."""
    from app.replay import apisource, daydata, dbsource
    if dbsource.cache_is_current(cache_dir, day):
        log(f"day {day}: using the day file already in {cache_dir}")
        return
    if backup_dir and dbsource.cache_is_current(backup_dir, day):
        log(f"day {day}: copying the saved day file from {backup_dir}")
        _copy_cache(day, backup_dir, cache_dir)
        if dbsource.cache_is_current(cache_dir, day):
            return
    if apisource.market_open_now() and os.environ.get("SWEEP_API_ANYTIME", "0") != "1":
        raise SystemExit("market hours (09:00-15:40 IST): the replay does not pull ticks now. Try again after 15:40.")
    progress.set(state="building_cache", detail=f"day {day}: downloading ticks from the API (about 5-10 minutes)")
    progress.push()
    ok, why = apisource.day_status(day)
    if not ok:
        raise SystemExit(f"day {day} cannot be used: {why}")
    path = apisource.build_day_cache(day, cache_dir, log=log)
    log(f"day file ready: {path}")
    if backup_dir:
        try:
            _copy_cache(day, cache_dir, backup_dir)
            log(f"a copy of the day file was saved to {backup_dir}")
        except OSError as e:
            log(f"(could not save the backup copy: {e})")


def run_pending(server: Server, outbox: Outbox, progress: Progress, day: str, cache_dir: str, plan: dict, pending: List[dict],
                workers: int, stop: threading.Event) -> int:
    from app.replay import sweep
    ih_raw = server.get_json("/index-history", day=day)
    ih = {k: [tuple(r) for r in v] for k, v in ih_raw.items()}
    log(f"index warm-up bars: BN {len(ih.get('bn', []))}, NF {len(ih.get('nf', []))}")
    if not ih.get("bn") or not ih.get("nf"):
        log("WARNING: the server has no index bars for the days before; entries need them for the trend filters")
    failures: Dict[str, int] = {}
    done_now = 0
    total = len(plan["combos"])
    base_done = total - len(pending)
    # REVERSE order, and only `workers` runs in flight: the local sweep works through the same list from the front, so the two
    # meet in the middle instead of repeating each other. Before every start the server's finished list is read again.
    queue = list(reversed(pending))
    finished_elsewhere: set = set()
    ctx = mp.get_context("spawn")
    pool = None
    inflight: Dict[Any, dict] = {}
    try:
        while (queue or inflight) and not stop.is_set():
            if pool is None:
                pool = cf.ProcessPoolExecutor(max_workers=workers, mp_context=ctx, initializer=sweep._init_worker,
                                              max_tasks_per_child=1)
            while queue and len(inflight) < workers and not stop.is_set():
                c = queue.pop(0)
                try:
                    finished_elsewhere = set(server.get_json("/plan", day=day)["done"])
                except Exception:                                           # noqa: BLE001  keep the last known list
                    pass
                if c["id"] in finished_elsewhere:
                    log(f"{c['label']}: already finished by another worker - skipped")
                    base_done += 1
                    continue
                inflight[pool.submit(sweep.run_one, cache_dir, day, c["params"], ih, False)] = c
            if not inflight:
                break
            done_set, _ = cf.wait(list(inflight), return_when=cf.FIRST_COMPLETED)
            broken = False
            for fut in done_set:
                c = inflight.pop(fut)
                try:
                    res = fut.result()
                except BrokenProcessPool:
                    broken = True
                    queue.insert(0, c)
                    continue
                except Exception:                                           # noqa: BLE001
                    err = traceback.format_exc()
                    failures[c["id"]] = failures.get(c["id"], 0) + 1
                    log(f"{c['label']}: run FAILED\n{err}")
                    progress.set(last_error=f"{c['label']}: " + err.strip().splitlines()[-1][:250])
                    if failures[c["id"]] < MAX_FAILURES:
                        queue.append(c)
                    continue
                payload = result_payload(c["id"], day, res)
                path = outbox.put(day, c["id"], payload)                    # safe on disk BEFORE the upload
                outcome = upload_file(server, path)
                if outcome == "rejected":
                    os.replace(path, os.path.join(outbox.rejected, os.path.basename(path)))
                done_now += 1
                progress.set(runs_done=base_done + done_now,
                             detail=f"day {day}: {base_done + done_now} of {total} combinations finished")
                log(f"{c['label']:<22s} trades {len(payload['trades']):3d} net {payload['net']:9.1f} "
                    f"({payload['run_s']:.0f}s{', ENGINE ERRORS' if payload['n_errors'] else ''}) [{outcome}]")
            if broken:
                # every run in flight is lost with the pool: requeue them all and start a fresh pool with fewer workers
                for fut, c in list(inflight.items()):
                    queue.insert(0, c)
                inflight.clear()
                pool.shutdown(wait=False, cancel_futures=True)
                pool = None
                if workers > 1:
                    workers -= 1
                    log(f"a worker process died (memory?) - continuing with {workers} worker(s)")
                else:
                    culprit = queue[0]
                    failures[culprit["id"]] = failures.get(culprit["id"], 0) + 1
                    if failures[culprit["id"]] >= MAX_FAILURES:
                        queue.pop(0)
    finally:
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
    skipped = [c["label"] for c in pending if failures.get(c["id"], 0) >= MAX_FAILURES]
    if skipped:
        log(f"gave up on {len(skipped)} combination(s) after repeated failures: {', '.join(skipped)}")
    return done_now


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Remote replay worker")
    ap.add_argument("--server", required=True, help="base URL of the strategy app, e.g. https://algo.vaangamart.com:8082")
    ap.add_argument("--day", required=True, help="trading day YYYY-MM-DD")
    ap.add_argument("--cache-dir", required=True)
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--workers", type=int, default=0, help="parallel runs (default: by CPUs and memory)")
    ap.add_argument("--cache-backup-dir", default="", help="optional second folder (Google Drive) holding a copy of the day file")
    ap.add_argument("--keep-cache", action="store_true", help="do not delete the day file when the day is finished")
    ap.add_argument("--insecure", action="store_true", help="do not verify the server's TLS certificate")
    ap.add_argument("--limit", type=int, default=0, help="tests: run only the first N pending combinations")
    args = ap.parse_args(argv)

    if sys.version_info < (3, 11):
        raise SystemExit("Python 3.11 or newer is needed")
    token = os.environ.get("REPLAY_WORKER_TOKEN", "").strip()
    if not token:
        raise SystemExit("REPLAY_WORKER_TOKEN is not set")
    check_day(args.day)
    os.makedirs(args.cache_dir, exist_ok=True)
    os.makedirs(args.state_dir, exist_ok=True)

    from app.replay.engine import ENGINE_VERSION
    server = Server(args.server, token, verify=not args.insecure)
    outbox = Outbox(args.state_dir)
    wid = worker_identity(args.state_dir)
    progress = Progress(server, wid, os.environ.get("WORKER_WHERE", "worker"))
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: (log("stopping after the runs in flight"), stop.set()))
    try:
        info = server.get_json("/ping")
    except ServerError as e:
        raise SystemExit(f"the server refused the request ({e}). Check the token and that REPLAY_WORKER_TOKEN is set on the app.")
    except ConnectionError as e:
        raise SystemExit(str(e))
    log(f"worker {wid}: server reachable, engine v{info.get('engineVersion')} (this code: v{ENGINE_VERSION})")
    if info.get("engineVersion") != ENGINE_VERSION:
        raise SystemExit("engine version differs between this worker and the server: download the code bundle again "
                         "(and make sure the sweep container was rebuilt)")
    progress.set(day=args.day, state="checking", detail=f"day {args.day}: asking the server what is left")
    progress.push()
    progress.start()
    try:
        sent = flush_outbox(server, outbox)
        if sent:
            log(f"re-sent {sent} result(s) from the previous session")
        plan = server.get_json("/plan", day=args.day)
        if plan["engineVersion"] != ENGINE_VERSION:
            raise SystemExit("engine version differs between this worker and the server's plan")
        done = set(plan["done"])
        pending = [c for c in plan["combos"] if c["id"] not in done]
        if args.limit:
            pending = pending[:args.limit]
        total = len(plan["combos"])
        log(f"day {args.day}: {total - len(pending) if not args.limit else len(done)} of {total} combinations already finished, "
            f"{len(pending)} to run" + (f" ({plan['notRegistered']} not registered yet by the sweep)" if plan.get("notRegistered") else ""))
        progress.set(runs_total=total, runs_done=total - len(pending))
        if pending:
            build_cache_if_needed(args.day, args.cache_dir, progress, args.cache_backup_dir or None)
            workers = args.workers or default_workers()
            log(f"running {len(pending)} combinations with {workers} parallel run(s)")
            progress.set(state="running", detail=f"day {args.day}: running {len(pending)} combinations")
            progress.push()
            run_pending(server, outbox, progress, args.day, args.cache_dir, plan, pending, workers, stop)
            flush_outbox(server, outbox)
        plan2 = server.get_json("/plan", day=args.day)
        left = [c for c in plan2["combos"] if c["id"] not in set(plan2["done"])]
        if not left and not args.keep_cache and not args.limit:
            from app.replay import daydata
            for d in filter(None, (args.cache_dir, args.cache_backup_dir)):
                for p in (daydata.cache_path(d, args.day), daydata._sig_path(d, args.day)):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            log(f"day {args.day} is finished on the server: the day file was deleted")
        state = "idle" if not left else ("stopped" if stop.is_set() else "error")
        progress.set(state=state, runs_done=len(plan2["combos"]) - len(left), runs_total=len(plan2["combos"]),
                     detail=f"day {args.day}: {'finished' if not left else str(len(left)) + ' combination(s) left'}")
        progress.push()
        log(f"done: {len(plan2['combos']) - len(left)} of {len(plan2['combos'])} combinations of {args.day} are finished on the server")
        return 0 if not left else 2
    except (ServerError, ConnectionError) as e:
        progress.set(state="error", last_error=str(e)[:250])
        progress.push()
        log(f"stopped: {e}. Run it again to continue (finished work is kept).")
        return 1
    finally:
        progress.stop()
        server.close()


if __name__ == "__main__":
    sys.exit(main())
