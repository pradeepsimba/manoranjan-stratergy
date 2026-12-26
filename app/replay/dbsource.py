"""
Database source for the replay (added 2026-12-26): builds the SAME day cache as `daydata.build_day_cache`, but from the
feeder's own tick log `algo.app_info_history` instead of the recorder's feed files.

What the table holds per tick (written by `ws_real_time_data` `Launcher.java`):
  field `quote`: "token <tok> price <p> qty <last trade qty> stock name <name> symbol <sym>"   (price = the tick)
  field `snap` : "... | LTP p Qty q | O:.. H:.. L:.. C:.. | Vol <cumulative volume today> | BuyQty .. SellQty .. | ..."
`recorded_at` = the broker's tick time (naive IST). Since 2026-12-26 the feeder runs with MIN_INFO_HISTORY_INTERVAL_MS=0, so
EVERY tick is stored; older days hold at most one row per symbol and field per second (a coarser replay).

The candles are rebuilt with the feeder's own rules (`Launcher.java` alignTime / handleQuote / Candle):
  - session gate 09:15:00.000 <= t <= 15:30:00.000, bucket start = 09:15 + floor(minutes since open / N) * N, capped at the
    last valid bucket (floor(374 / N) * N minutes after the open);
  - validTick = price > 0 and (last trade qty > 0 or the symbol is an index); freshTrade = index or volume delta > 0;
  - volume = delta of the cumulative day volume (first in-session tick of a symbol = 0, a negative step clamps to 0 but moves the
    baseline); a new bucket opens only on a valid fresh tick;
  - one line (full candle state) per accepted tick, like the direct feed.
Differences from the recorded feed, by design: the cumulative volume comes from the latest `snap` row (the feeder reads it from
the QUOTE packet, which is not stored), so a bar's volume can differ a little; the time is the broker's tick time, not the
receive time; there are no connected/disconnected markers (one `connected` at 09:00 IST is added) and no `expiries` marker
(the engine then uses the local expiry rule) and no `settings` marker.
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import pickle
import re
import time
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import app.config as cfg
from app.replay import daydata

IST = ZoneInfo("Asia/Kolkata")
_OPEN_MIN = 9 * 60 + 15
_CLOSE_MIN = 15 * 60 + 30
_QUOTE_RE = re.compile(r"^token (\S+) price ([0-9.]+) qty (-?\d+) ")
_VOL_RE = re.compile(r"\| Vol (\d+)")
_INTERVAL_MIN = {"1m": 1, "5m": 5}


def default_ticks_dsn(nifty_dsn: str) -> str:
    """The tick log lives in database `algo` on the same server as the strategy's `nifty` database."""
    explicit = os.environ.get("SWEEP_TICKS_DSN", "").strip()
    if explicit:
        return explicit
    base, sep, _db = nifty_dsn.rpartition("/")
    if not sep:
        return nifty_dsn
    tail = _db.partition("?")
    return f"{base}/algo{tail[1]}{tail[2]}"


def _wanted_intervals(sym: str, universe: set, index_syms: set, opt_prefixes: tuple) -> Tuple[str, ...]:
    """The intervals `daydata.build_day_cache` keeps for a symbol (all other lines are dropped there)."""
    if sym in universe:
        return ("5m", "1m") if sym in index_syms else ("5m",)
    if sym.startswith(opt_prefixes):
        return ("1m",)
    return ()


def _bucket_start_min(minute_of_day: int, n: int) -> int:
    since_open = minute_of_day - _OPEN_MIN
    cap = (374 // n) * n
    return _OPEN_MIN + min((since_open // n) * n, cap)


def _fmt_start(day: str, minute_of_day: int) -> str:
    return f"{day}T{minute_of_day // 60:02d}:{minute_of_day % 60:02d}:00"


class _Cand:
    __slots__ = ("start", "o", "h", "l", "c", "v")

    def __init__(self, start: int, price: float, vol: float) -> None:
        self.start, self.o, self.h, self.l, self.c, self.v = start, price, price, price, price, vol


def rebuild_lines(day: str, rows: Iterable[tuple], universe: set, index_syms: set, opt_prefixes: tuple) -> Tuple[list, int]:
    """rows: (recorded_at naive IST datetime, stockname, stock_symbol, field, value) in time order.
    Returns (lines in the day-cache tuple format, number of rows read)."""
    day_start = datetime.fromisoformat(day).replace(tzinfo=IST)
    lines: list = []
    cum_vol: Dict[str, float] = {}           # latest cumulative day volume per symbol (from `snap` rows)
    baseline: Dict[str, float] = {}          # volume baseline per symbol (feeder VolumeBaseline)
    live: Dict[Tuple[str, str], _Cand] = {}  # (symbol, interval) -> open candle
    interned: Dict[str, str] = {}
    n_rows = 0
    for rec_at, name, sym, field, value in rows:
        n_rows += 1
        if not sym or not value:
            continue
        sym = interned.setdefault(sym, sym)
        if field == "snap":
            m = _VOL_RE.search(value)
            if m:
                cum_vol[sym] = float(m.group(1))
            continue
        if field != "quote":
            continue
        ivs = _wanted_intervals(sym, universe, index_syms, opt_prefixes)
        if not ivs:
            continue
        q = _QUOTE_RE.match(value)
        if not q:
            continue
        price = float(q.group(2))
        qty = int(q.group(3))
        minute = rec_at.hour * 60 + rec_at.minute
        sec_ms = (rec_at.second * 1000) + rec_at.microsecond // 1000
        # session gate: 09:15:00.000 <= t <= 15:30:00.000 (inclusive)
        if minute < _OPEN_MIN or minute > _CLOSE_MIN or (minute == _CLOSE_MIN and sec_ms > 0):
            continue
        is_index = sym in index_syms
        cv = cum_vol.get(sym)
        if cv is None:
            delta = 0.0                                    # no volume seen yet: nothing to add
        elif sym not in baseline:
            baseline[sym] = cv                             # first in-session tick of the symbol: delta 0
            delta = 0.0
        else:
            delta = max(0.0, cv - baseline[sym])
            baseline[sym] = cv
        valid = price > 0 and (qty > 0 or is_index)
        fresh = is_index or delta > 0
        r_ms = int(rec_at.replace(tzinfo=IST).timestamp() * 1000)
        ltp = f"token {q.group(1)} LTP {price:.2f} stock name {name} symbol {sym}"
        for iv in ivs:
            n = _INTERVAL_MIN[iv]
            start = _bucket_start_min(minute, n)
            key = (sym, iv)
            cand = live.get(key)
            if cand is None:
                if not valid:
                    continue
                cand = live[key] = _Cand(start, price, delta)
            elif start < cand.start:
                continue                                   # an older bucket: the feeder ignores a stale tick
            elif start > cand.start:
                if valid and fresh:
                    cand = live[key] = _Cand(start, price, delta)
                else:
                    del live[key]                          # interval left candle-less until a fresh valid tick
                    continue
            else:
                if not valid:
                    continue
                if price > cand.h:
                    cand.h = price
                if price < cand.l:
                    cand.l = price
                cand.c = price
                cand.v += delta
            lines.append((r_ms, sym, iv, False, _fmt_start(day, cand.start), cand.o, cand.h, cand.l, cand.c, cand.v, ltp))
    return lines, n_rows


# ───────────── reading the tick log ─────────────

_FETCH_SQL = (
    "SELECT recorded_at, stockname, stock_symbol, field, value FROM app_info_history "
    "WHERE recorded_at >= $1 AND recorded_at < $2 AND field IN ('quote', 'snap') "
    "AND (stock_symbol = ANY($3::text[]) OR stock_symbol LIKE ANY($4::text[])) "
    "ORDER BY recorded_at, id")      # id = insert order = arrival order within one field only (writer sorts a batch)


def _fetch_rows(dsn: str, day: str, universe: set, opt_prefixes: tuple):
    """The day's rows, one at a time. Fetched in blocks so a whole session is never held in memory at once."""
    import asyncpg
    d0 = datetime.fromisoformat(day)
    d1 = d0 + timedelta(days=1)
    loop = asyncio.new_event_loop()
    try:
        conn = loop.run_until_complete(asyncpg.connect(dsn, timeout=15))
        try:
            tx = conn.transaction()
            loop.run_until_complete(tx.start())
            cur = loop.run_until_complete(conn.cursor(_FETCH_SQL, d0, d1, sorted(universe),
                                                      [p + "%" for p in opt_prefixes]))
            while True:
                block = loop.run_until_complete(cur.fetch(20000))
                if not block:
                    break
                for r in block:
                    yield (r["recorded_at"], r["stockname"], r["stock_symbol"], r["field"], r["value"])
            loop.run_until_complete(tx.commit())
        finally:
            loop.run_until_complete(conn.close())
    finally:
        loop.close()


async def day_status(dsn: str, day: str, max_gap_s: float = 300.0) -> Tuple[bool, str]:
    """(ok, reason): the tick log covers the session of `day` well enough to replay it. Judged on the BankNifty index
    quotes: first tick by 09:20, last tick at or after 15:25, no gap longer than `max_gap_s` between 09:15 and 15:30."""
    import asyncpg
    d0 = datetime.fromisoformat(day)
    conn = await asyncpg.connect(dsn, timeout=15)
    try:
        row = await conn.fetchrow(
            "SELECT count(*) AS n, min(t) AS first, max(t) AS last, max(gap) AS gap FROM ("
            " SELECT recorded_at AS t, extract(epoch FROM recorded_at - lag(recorded_at) OVER (ORDER BY recorded_at)) AS gap"
            " FROM app_info_history WHERE recorded_at >= $1 AND recorded_at < $2 AND field = 'quote' AND stock_symbol = $3"
            "   AND recorded_at::time BETWEEN '09:15:00' AND '15:30:00') x",
            d0, d0 + timedelta(days=1), cfg.BN_INDEX_TOKEN)
    finally:
        await conn.close()
    if not row or not row["n"]:
        return False, "no ticks in the database"
    first, last = row["first"], row["last"]
    if first.hour * 60 + first.minute > 9 * 60 + 20:
        return False, f"first tick at {first:%H:%M}"
    if last.hour * 60 + last.minute < 15 * 60 + 25:
        return False, f"last tick at {last:%H:%M}"
    if row["gap"] is not None and float(row["gap"]) > max_gap_s:
        return False, f"gap of {float(row['gap']):.0f} s in the index ticks"
    return True, "ok"


async def list_days(dsn: str, since_days: int = 8) -> List[str]:
    """Calendar days (IST) with index ticks in the log, from the last `since_days` days (the log keeps about 4)."""
    import asyncpg
    conn = await asyncpg.connect(dsn, timeout=15)
    try:
        since = datetime.now(IST).replace(tzinfo=None) - timedelta(days=since_days)
        rows = await conn.fetch(
            "SELECT DISTINCT recorded_at::date AS d FROM app_info_history WHERE recorded_at >= $1 AND field = 'quote' "
            "AND stock_symbol = $2 ORDER BY 1", since, cfg.BN_INDEX_TOKEN)
    finally:
        await conn.close()
    return [r["d"].isoformat() for r in rows]


def build_day_cache(dsn: str, day: str, cache_dir: str, log=print) -> str:
    """Rebuild the day cache of `day` from the tick log (same file format as `daydata.build_day_cache`). Atomic."""
    t0 = time.time()
    refuse_overwrite(cache_dir, day)
    universe = daydata._universe_symbols()
    index_syms = {cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN}
    opt_prefixes = (cfg.BN_OPTION_UNDERLYING, cfg.NF_OPTION_UNDERLYING)
    lines, n_rows = rebuild_lines(day, _fetch_rows(dsn, day, universe, opt_prefixes), universe, index_syms, opt_prefixes)
    path = write_day_cache(cache_dir, day, lines, n_rows, universe)
    log(f"day cache {day} (from the tick log): {len(lines):,} lines from {n_rows:,} rows in {time.time() - t0:.0f}s -> {path}")
    return path


def refuse_overwrite(cache_dir: str, day: str) -> None:
    """An exact cache built from a recording must never be replaced by a rebuilt one."""
    if os.path.exists(daydata.cache_path(cache_dir, day)) and sidecar_says_recording(cache_dir, day):
        raise RuntimeError(f"day {day}: a cache built from the recording exists - not replacing it with the tick log")


def write_day_cache(cache_dir: str, day: str, lines: list, n_rows: int, universe: set, source: str = "db") -> str:
    """Sort the lines and write the day cache + sidecar atomically (the format of `daydata.build_day_cache`)."""
    lines.sort(key=lambda x: x[0])
    t_conn = int(datetime.fromisoformat(day).replace(hour=9, minute=0, tzinfo=IST).timestamp() * 1000)
    data = {"version": daydata.CACHE_VERSION, "day": day, "source": [], "lines": lines, "conn": [(t_conn, True)],
            "expiries": None, "settings": None, "n_total": n_rows, "from_db": True, "tick_source": source}
    os.makedirs(cache_dir, exist_ok=True)
    path = daydata.cache_path(cache_dir, day)
    tmp = path + f".tmp{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    sig_tmp = daydata._sig_path(cache_dir, day) + f".tmp{os.getpid()}"
    with open(sig_tmp, "w") as f:
        json.dump({"v": daydata.CACHE_VERSION, "src": [], "u": sorted(universe), "db": True, "from": source}, f)
    os.replace(sig_tmp, daydata._sig_path(cache_dir, day))
    return path


def cache_is_current(cache_dir: str, day: str) -> bool:
    """True if a cache built from the tick log exists for `day` and was built for the current stock list."""
    try:
        if not os.path.exists(daydata.cache_path(cache_dir, day)):
            return False
        with open(daydata._sig_path(cache_dir, day)) as f:
            d = json.load(f)
        return (isinstance(d, dict) and bool(d.get("db")) and d.get("v") == daydata.CACHE_VERSION
                and d.get("u") == sorted(daydata._universe_symbols()))
    except Exception:                                                      # noqa: BLE001
        return False


def sidecar_says_recording(cache_dir: str, day: str) -> bool:
    """True only if a readable sidecar says the cache was built from a recording. A missing or unreadable one (a damaged
    cache that was invalidated, or a build killed before writing it) must not block a rebuild."""
    try:
        with open(daydata._sig_path(cache_dir, day)) as f:
            d = json.load(f)
        return not (isinstance(d, dict) and d.get("db"))
    except Exception:                                                      # noqa: BLE001
        return False


def cache_is_file_built(cache_dir: str, day: str) -> bool:
    """True if a valid cache built from a recording (not the tick log) exists for `day` and fits the current
    stock list. It stays usable after its recording file has been pruned away."""
    try:
        if not os.path.exists(daydata.cache_path(cache_dir, day)):
            return False
        with open(daydata._sig_path(cache_dir, day)) as f:
            d = json.load(f)
        return (isinstance(d, dict) and not d.get("db") and bool(d.get("src")) and d.get("v") == daydata.CACHE_VERSION
                and d.get("u") == sorted(daydata._universe_symbols()))
    except Exception:                                                      # noqa: BLE001
        return False


def prune_old_caches(cache_dir: str, keep_days: int = 30) -> None:
    """Day caches may be the only copy of their day (the recording or the tick log is gone): delete them by AGE
    (the day in the file name), never because their source disappeared."""
    limit = (datetime.now(IST) - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    for f in glob.glob(os.path.join(cache_dir, "day-*")):
        m = re.match(r"day-(\d{4}-\d{2}-\d{2})\.", os.path.basename(f))
        if m and m.group(1) < limit:
            try:
                os.remove(f)
            except OSError:
                pass
