"""
Day cache for the replay: one streaming pass over a day's recording (gzip JSONL, see feedlog.py) that keeps ONLY
what the live strategy could have seen, in a compact form a replay worker can load in seconds and re-use for every
settings combination of that day.

Kept feed lines (everything else in the recording is ignored by the live app too, it never subscribes to it):
  * 5m lines of the two indices and of the BN/NF stocks the strategy subscribes (cfg.BN_ALL_STOCKS + NF_ALL_STOCKS),
  * 1m lines of the two indices (they count for the feed-health gate),
  * 1m lines of every BANKNIFTY*/NIFTY* option contract (the live app subscribes a ladder of them; the replay decides
    from its own subscription state which of these it may use - see engine.py).
Dropped: heartbeats, `quote`/`snap` text (only feeds display-only fields), option 5m lines, all other symbols' lines.

Markers kept: connected/disconnected (feed-health gate), the first `expiries` and `settings` markers (the replay uses
the settings the day was actually recorded with), and the day's first record time.

The cache is a pickle: {"day", "lines": [(r_ms, symbol, interval, snapshot, start_time, o, h, l, c, v, ltp_str)],
"conn": [(r_ms, bool connected)], "expiries": {...}, "settings": {...}, "n_total": int}. `lines` is sorted by r_ms
(the recorder writes in receive order; a stable sort keeps same-ms order).
"""
from __future__ import annotations

import glob
import os
import pickle
import time
from typing import Optional

import app.config as cfg
from app.replay import feedlog

CACHE_VERSION = 1


def _universe_symbols() -> set:
    syms = set(cfg.BN_ALL_STOCKS.values()) | set(cfg.NF_ALL_STOCKS.values())
    syms.add(cfg.BN_INDEX_TOKEN)
    syms.add(cfg.NF_INDEX_TOKEN)
    return syms


def source_signature(feed_dir: str, day: str) -> list:
    """(file name, size) of every segment of the day's recording: a cache built from a still-growing recording no longer matches."""
    out = []
    for f in feedlog.day_files(feed_dir, day):
        try:
            out.append((os.path.basename(f), os.path.getsize(f)))
        except OSError:
            pass
    return out


def _sig_path(cache_dir: str, day: str) -> str:
    return os.path.join(cache_dir, f"day-{day}.sig.json")


def cache_is_current(cache_dir: str, feed_dir: str, day: str) -> bool:
    """True if the cache exists and was built from exactly the recording files present now."""
    import json
    if not os.path.exists(cache_path(cache_dir, day)):
        return False
    try:
        with open(_sig_path(cache_dir, day)) as f:
            d = json.load(f)
        # Sidecar format: {"v": CACHE_VERSION, "src": [[file, size], ...]}; the original format was
        # a bare list (= cache version 1). A cache from another version is stale (a version bump
        # makes load_day_cache refuse it, so it has to be rebuilt, not reused).
        ver, src = (d.get("v"), d.get("src")) if isinstance(d, dict) else (1, d)
        return ver == CACHE_VERSION and [tuple(x) for x in src] == source_signature(feed_dir, day) \
            and d.get("u") == sorted(_universe_symbols())   # built for another stock list = lines are missing
    except Exception:                                                      # noqa: BLE001
        return False


def cache_path(cache_dir: str, day: str) -> str:
    return os.path.join(cache_dir, f"day-{day}.pkl")


def invalidate_cache(cache_dir: str, day: str) -> None:
    """Make cache_is_current() False for `day` (the sidecar goes; the next build replaces the pickle)."""
    try:
        os.remove(_sig_path(cache_dir, day))
    except OSError:
        pass


def build_day_cache(feed_dir: str, day: str, cache_dir: str, log=print) -> str:
    """Stream the recording of `day` once and write the day cache. Returns the cache path. Atomic (tmp + rename)."""
    t0 = time.time()
    sig = source_signature(feed_dir, day)          # taken BEFORE reading: a file that grows while we read makes the cache "stale"
    universe = _universe_symbols()
    index_syms = {cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN}
    opt_prefixes = (cfg.BN_OPTION_UNDERLYING, cfg.NF_OPTION_UNDERLYING)
    lines: list = []
    interned: dict = {}                 # one str object per distinct symbol / interval / bar time (pickle keeps the sharing)
    conn: list = []
    expiries: Optional[dict] = None
    settings: Optional[dict] = None
    n_total = 0
    for rec in feedlog.iter_day(feed_dir, day):
        r = rec.get("r")
        if r is None:
            continue
        ev = rec.get("ev")
        if ev is not None:
            if ev == "connected":
                conn.append((r, True))
            elif ev == "disconnected":
                conn.append((r, False))
            elif ev == "expiries" and expiries is None:
                expiries = rec.get("data")
            elif ev == "settings" and settings is None:
                settings = {"rows": rec.get("rows") or {}, "effective": rec.get("effective") or {}}
            continue
        m = rec.get("m")
        if not isinstance(m, dict):
            continue
        n_total += 1
        sym = m.get("stock_symbol")
        itv = m.get("interval")
        if not sym or "hb" in m:
            continue
        keep = False
        if sym in universe:
            keep = (itv == "5m") or (itv == "1m" and sym in index_syms)
        elif itv == "1m" and sym.startswith(opt_prefixes):
            keep = True
        if not keep:
            continue
        try:
            sym = interned.setdefault(sym, sym)
            itv = interned.setdefault(itv, itv)
            stt = str(m.get("start_time", ""))
            stt = interned.setdefault(stt, stt)
            lines.append((int(r), sym, itv, bool(m.get("snapshot")), stt,
                          float(m.get("open", 0) or 0), float(m.get("high", 0) or 0), float(m.get("low", 0) or 0),
                          float(m.get("close", 0) or 0), float(m.get("volume", 0) or 0), m.get("ltp")))
        except (TypeError, ValueError):
            continue
    lines.sort(key=lambda x: x[0])      # stable: same-ms lines keep recording order
    data = {"version": CACHE_VERSION, "day": day, "source": source_signature(feed_dir, day), "lines": lines, "conn": conn, "expiries": expiries,
            "settings": settings, "n_total": n_total}
    os.makedirs(cache_dir, exist_ok=True)
    path = cache_path(cache_dir, day)
    # Stale temp files from a build that was killed earlier (every spawned worker has a new pid,
    # so they would never be overwritten).
    for old in glob.glob(os.path.join(cache_dir, f"day-{day}.*tmp*")):
        try:
            if time.time() - os.path.getmtime(old) < 3600:
                continue                  # possibly another process's build in progress
            os.remove(old)
        except OSError:
            pass
    tmp = path + f".tmp{os.getpid()}"
    import json
    try:
        with open(tmp, "wb") as f:
            pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
        # Pickle first, sidecar second: a crash in between leaves a NEW pickle with an OLD
        # sidecar (= "stale", rebuilt), never an old pickle that looks current.
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    sig_tmp = _sig_path(cache_dir, day) + f".tmp{os.getpid()}"
    with open(sig_tmp, "w") as f:
        json.dump({"v": CACHE_VERSION, "src": sig, "u": sorted(universe)}, f)
    os.replace(sig_tmp, _sig_path(cache_dir, day))
    log(f"day cache {day}: kept {len(lines):,} of {n_total:,} feed lines in {time.time() - t0:.0f}s -> {path}")
    return path


def load_day_cache(cache_dir: str, day: str) -> dict:
    with open(cache_path(cache_dir, day), "rb") as f:
        d = pickle.load(f)
    if d.get("version") != CACHE_VERSION:
        raise ValueError("day cache version mismatch - rebuild it")
    return d
