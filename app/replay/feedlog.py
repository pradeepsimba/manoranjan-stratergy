"""Durable recording of the exact live feed (Phase 0 of BACKTEST_REPLAY_PLAN.md).

One gzip file per IST date, `feed-YYYY-MM-DD.jsonl.gz`, one JSON object per line:
    {"r": <receive time, epoch ms>, "m": <feed line exactly as received>}   a candle/tick line
    {"r": <epoch ms>, "ev": "<name>", ...}                                   a marker (connect, disconnect, settings, ...)

`r` is when THIS process received the line (the clock a replay must follow); the line's own `ts` is the feeder's stamp.

Design rules (this must never disturb anything else on the machine):
  - record()/event() NEVER block and NEVER raise: they only put on a bounded queue. If the queue is full the item is dropped and
    counted (a gap in a recording is acceptable, stalling the reader is not).
  - A background thread does the gzip work. The file is sync-flushed every few seconds, so after a crash everything up to the last
    flush is readable; `iter_records` tolerates a truncated last gzip member.
  - Every (re)start opens a NEW segment file for the day (see feed_path); nothing is ever appended to an old file.
  - Disk guard: the recording stops (dropping and counting) while free space on the volume is below `min_free_gb`, and resumes with
    1 GB of hysteresis. The database lives on the same disk, so filling it would be far worse than losing a recording.
"""
from __future__ import annotations

import gzip
import json
import os
import queue
import shutil
import threading
import time
import zlib
from datetime import datetime
from typing import Callable, Iterator, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
_FILE_PREFIX = "feed-"
_FILE_SUFFIX = ".jsonl.gz"


def feed_path(directory: str, day: str, part: int = 1) -> str:
    """Segment `part` of a day: feed-DAY.jsonl.gz, feed-DAY.2.jsonl.gz, ... A restart (or a crash-truncated file) never
    appends to an existing segment: bytes appended after a truncated gzip member are unreadable, so each process start
    opens the next free segment."""
    mid = "" if part == 1 else f".{part}"
    return os.path.join(directory, f"{_FILE_PREFIX}{day}{mid}{_FILE_SUFFIX}")


def day_files(directory: str, day: str) -> list:
    """All segments of a day, in order."""
    out, part = [], 1
    while os.path.exists(feed_path(directory, day, part)):
        out.append(feed_path(directory, day, part))
        part += 1
    return out


def iter_day(directory: str, day: str) -> Iterator[dict]:
    for path in day_files(directory, day):
        yield from iter_records(path)


class FeedLogWriter:
    def __init__(self, directory: str, min_free_gb: float = 10.0, queue_max: int = 100_000,
                 flush_s: float = 2.0, now_fn: Callable[[], float] = time.time,
                 free_bytes_fn: Optional[Callable[[], int]] = None, compresslevel: int = 6,
                 log: Callable[[str], None] = print):
        self.directory = directory
        self.min_free = int(min_free_gb * (1024 ** 3))
        self._resume_free = self.min_free + 1024 ** 3
        self._q: "queue.Queue" = queue.Queue(maxsize=queue_max)
        self._flush_s = flush_s
        self._now = now_fn
        self._free = free_bytes_fn or (lambda: shutil.disk_usage(self.directory).free)
        self._level = compresslevel
        self._log = log
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._f = None
        self._day: Optional[str] = None
        self._paused = False
        # counters (read from other threads: plain ints, only for logging)
        self.written = 0
        self.markers = 0
        self.dropped_queue = 0
        self.dropped_disk = 0
        self.bytes_in = 0

    # ---- producer side (called from the event loop; must be cheap and must not raise) ----

    def record(self, msg: dict) -> None:
        try:
            self._q.put_nowait((int(self._now() * 1000), msg, None))
        except queue.Full:
            self.dropped_queue += 1
        except Exception:  # noqa: BLE001 - recording must never disturb the caller
            self.dropped_queue += 1

    def event(self, name: str, **extra) -> None:
        try:
            self._q.put_nowait((int(self._now() * 1000), None, (name, extra)))
        except Exception:  # noqa: BLE001
            self.dropped_queue += 1

    # ---- lifecycle ----

    def start(self) -> None:
        os.makedirs(self.directory, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="feedlog-writer", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._close_file()

    def stats(self) -> dict:
        return {"written": self.written, "markers": self.markers, "dropped_queue": self.dropped_queue,
                "dropped_disk": self.dropped_disk, "queued": self._q.qsize(), "paused_disk_low": self._paused,
                "day": self._day}

    # ---- writer thread ----

    def _close_file(self) -> None:
        f, self._f = self._f, None
        if f is not None:
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass

    def _open_for(self, day: str) -> None:
        self._close_file()
        part = 1
        while os.path.exists(feed_path(self.directory, day, part)):
            part += 1
        self._f = gzip.open(feed_path(self.directory, day, part), "wb", compresslevel=self._level)
        self._day = day

    def _check_disk(self) -> None:
        try:
            free = self._free()
        except Exception:  # noqa: BLE001
            return
        if not self._paused and free < self.min_free:
            self._paused = True
            self._log(f"feed recorder: free disk {free / 1024 ** 3:.1f} GB < {self.min_free / 1024 ** 3:.1f} GB - "
                      f"recording PAUSED until it recovers")
        elif self._paused and free >= self._resume_free:
            self._paused = False
            self._log("feed recorder: disk space recovered - recording resumed")

    def roll(self) -> None:
        """Close the current day file once everything queued before this call is written (end of session)."""
        self.event("__roll__")

    def _write(self, r_ms: int, msg: Optional[dict], ev) -> None:
        if ev is not None and ev[0] == "__roll__":
            self._close_file()
            self._day = None
            return
        day = datetime.fromtimestamp(r_ms / 1000, IST).strftime("%Y-%m-%d")
        if day != self._day or self._f is None:
            self._open_for(day)
        if msg is not None:
            obj = {"r": r_ms, "m": msg}
            self.written += 1
        else:
            name, extra = ev
            obj = {"r": r_ms, "ev": name}
            obj.update(extra)
            self.markers += 1
        line = (json.dumps(obj, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        self.bytes_in += len(line)
        self._f.write(line)

    def _run(self) -> None:
        last_flush = last_disk = time.monotonic()
        self._check_disk()
        while True:
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                item = None
            if item is not None:
                try:
                    if self._paused:
                        self.dropped_disk += 1
                    else:
                        self._write(*item)
                except Exception as e:  # noqa: BLE001 - e.g. disk full / permission: count it, keep the thread alive
                    self.dropped_disk += 1
                    self._log(f"feed recorder: write failed ({e!r})")
                    self._close_file()
                    self._day = None
                    time.sleep(0.5)
            now = time.monotonic()
            if now - last_flush >= self._flush_s and self._f is not None:
                try:
                    self._f.flush()
                except Exception:  # noqa: BLE001
                    pass
                last_flush = now
            if now - last_disk >= 30.0:
                self._check_disk()
                last_disk = now
            if self._stop.is_set() and self._q.empty():
                return


# ---- reader (used by the replay and by the tests) ----

def iter_records(path: str) -> Iterator[dict]:
    """Yield every record of a recording. A truncated last gzip member (crash) or a half-written last line ends the
    iteration quietly instead of raising; corrupt lines in the middle are skipped."""
    try:
        with gzip.open(path, "rb") as f:
            try:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
            except (EOFError, zlib.error, gzip.BadGzipFile, OSError):
                return
    except FileNotFoundError:
        return


def list_days(directory: str) -> list:
    days = set()
    for name in os.listdir(directory):
        if name.startswith(_FILE_PREFIX) and name.endswith(_FILE_SUFFIX):
            days.add(name[len(_FILE_PREFIX):len(_FILE_PREFIX) + 10])
    return sorted(days)


def day_complete(directory: str, day: str) -> bool:
    """True if the day's last segment ends with the recorder's own `session_end` marker (a clean end of session).
    A crash or a restart without a clean end leaves no marker, and replays should not treat such a day as full."""
    files = day_files(directory, day)
    if not files:
        return False
    last = None
    for rec in iter_records(files[-1]):
        last = rec
    return bool(last) and last.get("ev") == "session_end"


def prune(directory: str, keep_days: int, today: str, log: Callable[[str], None] = print) -> int:
    """Delete day files older than keep_days (day strings compare as dates). Returns the number of files removed."""
    from datetime import date, timedelta
    try:
        cutoff = (date.fromisoformat(today) - timedelta(days=keep_days)).isoformat()
    except ValueError:
        return 0
    removed = 0
    for name in os.listdir(directory):
        if name.startswith(_FILE_PREFIX) and name.endswith(_FILE_SUFFIX):
            day = name[len(_FILE_PREFIX):len(_FILE_PREFIX) + 10]
            if day < cutoff:
                try:
                    os.remove(os.path.join(directory, name))
                    removed += 1
                except OSError as e:
                    log(f"prune: could not remove {name}: {e}")
    return removed
