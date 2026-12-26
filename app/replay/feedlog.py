"""Durable recording of the exact live feed (Phase 0 of BACKTEST_REPLAY_PLAN.md).

One gzip file per IST date, `feed-YYYY-MM-DD.jsonl.gz`, one JSON object per line:
    {"r": <receive time, epoch ms>, "m": <feed line exactly as received>}   a candle/tick line
    {"r": <epoch ms>, "ev": "<name>", ...}                                   a marker (connect, disconnect, settings, ...)

`r` is when THIS process received the line (the clock a replay must follow); the line's own `ts` is the feeder's stamp.

Design rules (this must never disturb anything else on the machine):
  - record()/event() NEVER block and NEVER raise. Feed lines go on a bounded queue (a full queue drops and counts: a gap in a
    recording is acceptable, stalling the reader is not). Markers go on their own queue that is not dropped for a full tick
    queue or a low-disk pause, and every new segment starts with the latest universe/expiries/settings (`header_provider`).
  - A background thread does the gzip work. The file is sync-flushed every few seconds, so after a crash everything up to the last
    flush is readable; `iter_records` tolerates a truncated last gzip member.
  - Every (re)start opens a NEW segment file for the day (see feed_path); nothing is ever appended to an old file.
  - Disk guard: the recording stops (dropping and counting) while free space on the volume is below `min_free_gb`, and resumes with
    1 GB of hysteresis. The database lives on the same disk, so filling it would be far worse than losing a recording.
"""
from __future__ import annotations

import collections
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


_DISK_EVENTS = ("recording_paused_disk_low", "recording_resumed")

class FeedLogWriter:
    def __init__(self, directory: str, min_free_gb: float = 10.0, queue_max: int = 100_000,
                 flush_s: float = 2.0, now_fn: Callable[[], float] = time.time,
                 free_bytes_fn: Optional[Callable[[], int]] = None, compresslevel: int = 6,
                 log: Callable[[str], None] = print):
        self.directory = directory
        self.min_free = int(min_free_gb * (1024 ** 3))
        self._resume_free = self.min_free + 1024 ** 3
        self._q: "queue.Queue" = queue.Queue(maxsize=queue_max)          # feed lines: bounded, droppable
        # Markers (connected, settings, expiries, session_end, ...) are tiny and a replay depends on them, so they get
        # their own queue that is never dropped for a full tick queue or a low-disk pause (maxlen only as a runaway guard).
        self._markers: "collections.deque" = collections.deque(maxlen=20_000)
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
        # Called by the writer thread right after a new segment file is opened; returns [(name, extra_dict), ...] that are
        # written first (the latest universe / expiries / settings), so every segment is self-describing.
        self.header_provider: Optional[Callable[[], list]] = None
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
        except Exception:  # noqa: BLE001 - queue.Full or anything else: recording must never disturb the caller
            self.dropped_queue += 1

    def event(self, name: str, **extra) -> None:
        try:
            self._markers.append((int(self._now() * 1000), None, (name, extra)))
        except Exception:  # noqa: BLE001
            self.dropped_queue += 1

    # ---- lifecycle ----

    def start(self) -> None:
        # Fail loudly NOW if the directory cannot be written (wrong owner on the bind mount): otherwise the process would
        # run all day logging one error per line and recording nothing.
        probe = os.path.join(self.directory, f".write-test-{os.getpid()}")
        try:
            os.makedirs(self.directory, exist_ok=True)
            with open(probe, "wb") as f:
                f.write(b"x")
            os.remove(probe)
        except OSError as e:
            raise SystemExit(f"feed recorder: directory {self.directory} is not writable ({e})")
        self._thread = threading.Thread(target=self._run, name="feedlog-writer", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                self._log("feed recorder: writer thread did not finish in time - leaving the file for it to close")
                return           # closing the file here would race the writer thread
        self._close_file()

    def stats(self) -> dict:
        return {"written": self.written, "markers": self.markers, "dropped_queue": self.dropped_queue,
                "dropped_disk": self.dropped_disk, "queued": self._q.qsize() + len(self._markers),
                "paused_disk_low": self._paused, "day": self._day}

    # ---- writer thread ----

    def _close_file(self) -> None:
        f, self._f = self._f, None
        if f is not None:
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass

    def _open_for(self, day: str, r_ms: int) -> None:
        self._close_file()
        part = 1
        while True:
            try:
                # "xb": never open an existing segment (a second recorder process, or a leftover file), try the next part
                self._f = gzip.open(feed_path(self.directory, day, part), "xb", compresslevel=self._level)
                break
            except FileExistsError:
                part += 1
        self._day = day
        if self.header_provider is not None:
            try:
                hdr = self.header_provider() or []
            except Exception:  # noqa: BLE001
                hdr = []
            for name, extra in hdr:        # stamped with the triggering item's time so the file stays in `r` order
                self._write_obj({"r": r_ms, "ev": name, "hdr": True, **extra})

    def _check_disk(self) -> None:
        try:
            free = self._free()
        except Exception:  # noqa: BLE001
            return
        if not self._paused and free < self.min_free:
            self._paused = True
            self._log(f"feed recorder: free disk {free / 1024 ** 3:.1f} GB < {self.min_free / 1024 ** 3:.1f} GB - "
                      f"recording PAUSED until it recovers")
            self.event("recording_paused_disk_low")
        elif self._paused and free >= self._resume_free:
            self._paused = False
            self._log("feed recorder: disk space recovered - recording resumed")
            self.event("recording_resumed")

    def roll(self) -> None:
        """Close the current day file once everything queued before this call is written (end of session)."""
        self.event("__roll__")

    def _write_obj(self, obj: dict) -> None:
        line = (json.dumps(obj, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        self.bytes_in += len(line)
        self._f.write(line)

    def _write(self, r_ms: int, msg: Optional[dict], ev) -> None:
        if ev is not None and ev[0] == "__roll__":
            self._close_file()
            self._day = None
            # The next session is a new recording: its session_end must not report this one's drops (day_status rejects them).
            self.dropped_queue = self.dropped_disk = 0
            return
        if ev is not None and ev[0] in _DISK_EVENTS and self._f is None:
            # Disk-guard notices are meaningless with no file open (after the end-of-session roll
            # they would open a stray segment holding only this marker, and day_status would then
            # see the real last segment as not ending cleanly).
            return
        day = datetime.fromtimestamp(r_ms / 1000, IST).strftime("%Y-%m-%d")
        if day != self._day or self._f is None:
            self._open_for(day, r_ms)
        if msg is not None:
            self.written += 1
            self._write_obj({"r": r_ms, "m": msg})
        else:
            name, extra = ev
            self.markers += 1
            self._write_obj({"r": r_ms, "ev": name, **extra})

    def _fail(self, what: str, e: Exception) -> None:
        """A write/flush error (disk full, I/O error): the gzip stream may now hold a partial block, so nothing more may be
        appended to it - close it and let the next item open a fresh segment."""
        self._log(f"feed recorder: {what} failed ({e!r}) - starting a new segment")
        self._close_file()
        self._day = None
        time.sleep(0.5)

    def _run(self) -> None:
        last_flush = last_disk = time.monotonic()
        self._check_disk()
        pending = None                     # a feed line taken off the queue but not yet written
        while True:
            if pending is None:
                try:
                    pending = self._q.get(timeout=0.0 if self._markers else 0.2)
                except queue.Empty:
                    pending = None
            # write in receive-time order: whichever of the next marker / next feed line is older goes first
            marker = self._markers[0] if self._markers else None
            if marker is not None and pending is None:
                # A line received before this marker may have arrived since the get() above gave up.
                try:
                    pending = self._q.get_nowait()
                except queue.Empty:
                    pass
            item, is_marker = None, False
            # same millisecond: the line first, or `recorder_stop` / `session_end` would not end its segment
            if marker is not None and (pending is None or marker[0] < pending[0]):
                item, is_marker = self._markers.popleft(), True
            elif pending is not None:
                item, pending = pending, None
            if item is not None:
                try:
                    if self._paused and not is_marker:
                        self.dropped_disk += 1             # markers are tiny and still written while paused
                    else:
                        self._write(*item)
                except Exception as e:  # noqa: BLE001
                    if not is_marker:
                        self.dropped_disk += 1
                    self._fail("write", e)
            now = time.monotonic()
            if now - last_flush >= self._flush_s and self._f is not None:
                try:
                    self._f.flush()
                except Exception as e:  # noqa: BLE001
                    self._fail("flush", e)
                last_flush = now
            if now - last_disk >= 30.0:
                self._check_disk()
                last_disk = now
            if self._stop.is_set() and pending is None and self._q.empty() and not self._markers:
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


def _scan(path: str):
    """Yield ("tick", None) for a feed line and ("ev", record) for a marker. Only markers are parsed. Raises
    EOFError/zlib.error/OSError for a file that is cut short."""
    with gzip.open(path, "rb") as f:
        for line in f:
            if b',"ev":' in line[:40]:
                try:
                    yield "ev", json.loads(line)
                except ValueError:
                    continue
            elif line.strip():
                yield "tick", None


def day_status(directory: str, day: str, min_lines: int = 100_000, latest_start: str = "09:20",
               max_disconnected_s: float = 300.0, market_close: str = "15:30"):
    """(ok, reason): is this day a FULL, clean recording a replay may be trusted on? All of these must hold:
      - the first `connected` marker is at or before `latest_start` IST (the recorder was up from the open);
      - the final segment ends with the recorder's own `session_end`, and every earlier segment ends with a graceful
        `recorder_stop` (a redeploy/restart in the middle of the day is fine; a crash leaves no such marker and its gap is unknown);
      - no segment reports dropped lines (full queue / low-disk pause);
      - at least `min_lines` feed lines (a day with the feeder or backend down holds only markers);
      - the total time disconnected from the feeder - including the gaps between segments - is at most `max_disconnected_s`
        (the replay treats every disconnect as the live app did: no entries while the feed is down).
    Only marker lines are parsed (feed lines are just counted), so this is cheap even for a ~500 MB day."""
    files = day_files(directory, day)
    if not files:
        return False, "no recording"
    # The feeder legitimately closes its port at 15:30 (end of market); the recorder sits disconnected until 15:40. Only
    # disconnected time BEFORE the close counts.
    close_ms = datetime.strptime(f"{day} {market_close}", "%Y-%m-%d %H:%M").replace(tzinfo=IST).timestamp() * 1000

    def _down(start_ms, end_ms):
        return max(0.0, (min(end_ms, close_ms) - min(start_ms, close_ms)) / 1000.0)

    ticks = 0
    first_connect = None
    down_since = None
    down_total = 0.0
    last_ev = None
    stop_stats = []
    for i, path in enumerate(files):
        last_ev = None
        try:
            for kind, rec in _scan(path):
                if kind == "tick":
                    ticks += 1
                    last_ev = None
                    continue
                ev, r = rec.get("ev"), rec.get("r", 0)
                if ev in _DISK_EVENTS:       # informational only; must not count as a segment's last event
                    continue
                last_ev = ev
                if rec.get("hdr"):
                    continue
                if ev == "connected":
                    if first_connect is None:
                        first_connect = r
                    if down_since is not None:
                        down_total += _down(down_since, r)
                        down_since = None
                elif ev == "disconnected" and down_since is None:
                    down_since = r
                elif ev in ("session_end", "recorder_stop"):
                    stop_stats.append(rec.get("stats") or {})
                    if ev == "session_end" and down_since is not None:
                        down_total += _down(down_since, r)
                        down_since = None
        except (EOFError, zlib.error, gzip.BadGzipFile, OSError):
            return False, f"segment {i + 1} is cut short (crash)"
        want = "session_end" if i == len(files) - 1 else "recorder_stop"
        if last_ev != want:
            return False, (f"segment {i + 1} does not end cleanly (no {want}): " +
                           ("the recorder crashed or the day is unfinished" if want == "session_end"
                            else "the recorder crashed; the length of the gap is unknown"))
    limit = datetime.strptime(f"{day} {latest_start}", "%Y-%m-%d %H:%M").replace(tzinfo=IST).timestamp() * 1000
    if first_connect is None or first_connect > limit:
        return False, f"recording started late (first connect after {latest_start} IST)"
    dq = sum(st.get("dropped_queue", 0) for st in stop_stats)
    dd = sum(st.get("dropped_disk", 0) for st in stop_stats)
    if dq or dd:
        return False, f"lines were dropped (queue {dq}, disk {dd})"
    if ticks < min_lines:
        return False, f"only {ticks} feed lines (feeder or backend was down?)"
    if down_total > max_disconnected_s:
        return False, f"feeder disconnected for {down_total:.0f} s in total"
    return True, "ok"


def day_complete(directory: str, day: str, **kw) -> bool:
    return day_status(directory, day, **kw)[0]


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
