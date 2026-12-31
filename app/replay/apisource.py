"""
API source for the replay (added 2026-12-26): reads the day's ticks from the backend REST API instead of the `algo` database.

Endpoint: `POST /api/historical-data/?from_date=..&to_date=..&include_info=true` (public, no login). Every candle of the
request comes back with the feeder's raw rows of its time window: `quote`, `ltp`, `snap` = [{recorded_at, value}], the same
rows as `algo.app_info_history`. `dbsource.rebuild_lines` turns those rows into the day cache, so the result is the same
cache format as the database and recorder sources.

How a day is fetched (kept small on purpose: the API has 12 request slots and also serves the live system):
  - one interval only ("1m"): ticks are attached per candle, a second interval would return every tick twice;
  - only `stock_symbol` is sent (no `stockname`), so the stockname-matching quirk and old numeric-token rows are not in play;
  - one 15-minute window at a time, a few symbols per request, one request at a time with a short pause;
  - each window is sorted and handed on before the next is fetched (memory stays bounded);
  - TODAY's data never while the market is open (09:00-15:40 IST on weekdays) - changed 2026-12-31: past days may be pulled at any
    time, but a full day is ~860 requests / 1.2 GB through the backend that also serves the live feed, so prefer after hours.
Option contracts of a past day cannot be listed from the API (the poller deletes old strikes), so the candidates are built:
every strike on the grid that the index could need (index range of the day +/- the largest ITM offset any combination uses
+ a margin), CE and PE, for the nearest expiry by the same local rule the replay engine uses. An empty reply is fine.

Known differences from the database build (measured, see PROGRESS.md): ticks of a minute without a candle row are not
returned; ticks before 09:15 (no candles) and a tick at exactly 15:30:00 are not returned (the first bar's volume can differ);
rows with an equal timestamp are ordered quote -> ltp -> snap, as the feeder inserts them.
"""
from __future__ import annotations

import math
import os
import re
import time
from datetime import datetime, timedelta
from typing import Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx

import app.config as cfg
from app.replay import daydata

IST = ZoneInfo("Asia/Kolkata")
_NAME_RE = re.compile(r"stock name (.*) symbol ")
_FIELD_RANK = {"quote": 0, "ltp": 1, "snap": 2}
_RETRIES = 3


class MarketOpen(RuntimeError):
    """Raised instead of fetching while the market is open."""


def api_base() -> str:
    explicit = os.environ.get("SWEEP_API_BASE", "").strip().rstrip("/")
    return explicit or f"https://{cfg.API_HOST}:8000/api"


def market_open_now(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(IST)
    return now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (15, 40)


def _guard(frm: Optional[datetime] = None) -> None:
    """Refuse while the market is open, but only for TODAY's data (user decision 2026-12-31: "restrict only the current day's data";
    a past day may be pulled at any time). `frm` is the start of the requested window (naive IST); None = treat as today."""
    if os.environ.get("SWEEP_API_ANYTIME", "0") == "1" or not market_open_now():
        return
    if frm is None or frm.date() >= datetime.now(IST).date():
        raise MarketOpen("market hours (09:00-15:40 IST): today's ticks are not pulled from the API now (past days are fine)")


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return min(hi, max(lo, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


class Api:
    """Small sync client: retries, a pause between requests, and a count of what was pulled."""

    def __init__(self) -> None:
        self.base = api_base()
        self.pause_s = _env_int("SWEEP_API_PAUSE_MS", 200, 0, 10000) / 1000.0
        self.http = httpx.Client(verify=False, timeout=httpx.Timeout(300.0, connect=15.0))   # self-signed cert, as everywhere here
        self.requests = 0
        self.bytes = 0

    def close(self) -> None:
        self.http.close()

    def history(self, symbols: List[str], frm: datetime, to: datetime, include_info: bool) -> Dict[str, list]:
        """{symbol: [candle dicts]} of 1m candles in [frm, to). Raises after `_RETRIES` failed attempts."""
        _guard(frm)
        params = {"from_date": frm.strftime("%Y-%m-%dT%H:%M:%S"), "to_date": to.strftime("%Y-%m-%dT%H:%M:%S")}
        if include_info:
            params["include_info"] = "true"
        body = [{"stock_symbol": s, "intervals": ["1m"]} for s in symbols]
        last: Optional[Exception] = None
        for attempt in range(_RETRIES):
            try:
                r = self.http.post(f"{self.base}/historical-data/", params=params, json=body)
                self.requests += 1
                self.bytes += len(r.content)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
                data = r.json()
                out: Dict[str, list] = {}
                for node in data:
                    if node.get("1m error"):
                        raise RuntimeError(f"1m error for {node.get('stock_symbol')}: {node['1m error']}")
                    pg = (node.get("pagination") or {}).get("has_more_by_interval") or {}
                    if pg.get("1m"):
                        raise RuntimeError(f"{node.get('stock_symbol')}: more candles than one page - window too large")
                    out[str(node.get("stock_symbol"))] = node.get("1m data") or []
                if self.pause_s:
                    time.sleep(self.pause_s)
                return out
            except (httpx.HTTPError, RuntimeError, ValueError) as e:
                last = e
                time.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"API request failed after {_RETRIES} attempts: {last}")


# ───────────── which symbols to ask for ─────────────

def _grid(step: int, lo: float, hi: float) -> List[int]:
    return list(range(int(math.floor(lo / step) * step), int(math.ceil(hi / step) * step) + step, step))


def option_candidates(day: str, bn_range: Tuple[float, float], nf_range: Tuple[float, float]) -> List[str]:
    """CE and PE symbols of the nearest expiry for every strike the replay could subscribe on `day`."""
    from app.engine import bn_pricing, nf_pricing
    from app.replay import combos as combos_mod
    noon = datetime.fromisoformat(day).replace(hour=9, minute=30, tzinfo=IST)
    out: List[str] = []
    seen = set()
    max_bn, max_nf = _max_offsets()
    bn_expiry = bn_pricing.get_next_expiry(noon)
    nf_expiry = nf_pricing.get_next_expiry(noon)
    for k in _grid(100, bn_range[0] - max_bn - 600, bn_range[1] + max_bn + 600):
        for t in ("CE", "PE"):
            s = bn_pricing.build_monthly_option_symbol(cfg.BN_OPTION_UNDERLYING, bn_expiry, k, t)
            if s not in seen:
                seen.add(s)
                out.append(s)
    for k in _grid(50, nf_range[0] - max_nf - 300, nf_range[1] + max_nf + 300):
        for t in ("CE", "PE"):
            s = nf_pricing.build_weekly_option_symbol(cfg.NF_OPTION_UNDERLYING, nf_expiry, k, t)
            if s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _max_offsets() -> Tuple[float, float]:
    """The largest ITM offsets any combination (or the live default) uses: the option ladder follows them."""
    from app.replay import combos as combos_mod
    bn, nf = float(cfg.BN_ITM_OFFSET_POINTS), float(cfg.NF_ITM_OFFSET_POINTS)
    for combo_list in combos_mod.COMBO_SETS.values():
        for c in combo_list:
            try:
                p = combos_mod.full_params(c)
            except Exception:                                              # noqa: BLE001
                continue
            bn = max(bn, float(p.get("BN_ITM_OFFSET_POINTS") or 0))
            nf = max(nf, float(p.get("NF_ITM_OFFSET_POINTS") or 0))
    return bn, nf


def _day_window(day: str, hhmm_from: Tuple[int, int], hhmm_to: Tuple[int, int]) -> Tuple[datetime, datetime]:
    d = datetime.fromisoformat(day)
    return (d.replace(hour=hhmm_from[0], minute=hhmm_from[1]), d.replace(hour=hhmm_to[0], minute=hhmm_to[1]))


def index_ranges(api: Api, day: str) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """(low, high) of BANKNIFTY and NIFTY 50 over the session, from the 1m candles (no ticks, a light request)."""
    frm, to = _day_window(day, (9, 15), (15, 30))
    res = api.history([cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN], frm, to, include_info=False)
    out = []
    for sym in (cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN):
        c = [x for x in res.get(sym, []) if x.get("low") and x.get("high")]
        if not c:
            raise RuntimeError(f"no {sym} candles for {day}")
        out.append((min(float(x["low"]) for x in c), max(float(x["high"]) for x in c)))
    return out[0], out[1]


# ───────────── the rows ─────────────

def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def fetch_rows(api: Api, day: str, symbols: List[str], t_from: Tuple[int, int] = (9, 15),
               t_to: Tuple[int, int] = (15, 30)) -> Iterator[tuple]:
    """Yields (recorded_at, stockname, stock_symbol, field, value) in time order, like `dbsource._fetch_rows`.
    `t_from`/`t_to` narrow the day (tests only)."""
    win_min = _env_int("SWEEP_API_WINDOW_MIN", 15, 1, 60)
    per_req = _env_int("SWEEP_API_SYMBOLS", 5, 1, 50)
    start, end = _day_window(day, t_from, t_to)
    if t_to == (15, 30):
        end = end + timedelta(seconds=1)                   # the session gate keeps a tick at exactly 15:30:00
    w0 = start
    while w0 < end:
        w1 = min(w0 + timedelta(minutes=win_min), end)
        batch: List[tuple] = []
        for i in range(0, len(symbols), per_req):
            part = symbols[i:i + per_req]
            res = api.history(part, w0, w1, include_info=True)
            for sym, candles in res.items():
                for c in candles:
                    name = None
                    for field in ("quote", "ltp", "snap"):
                        for t in c.get(field) or []:
                            v = t.get("value")
                            if not v:
                                continue
                            if name is None:
                                m = _NAME_RE.search(v) if field != "snap" else None
                                name = m.group(1) if m else None
                            batch.append((_parse_ts(t["recorded_at"]), name, sym, field, v))
        # the name sits in quote/ltp text only: fill it in for the snap rows of the same candle group
        names: Dict[str, str] = {r[2]: r[1] for r in batch if r[1]}
        batch = [(r[0], r[1] or names.get(r[2]), r[2], r[3], r[4]) for r in batch]
        batch.sort(key=lambda r: (r[0], _FIELD_RANK.get(r[3], 3)))
        for r in batch:
            yield r
        w0 = w1


# ───────────── day list and day check (replace the database versions) ─────────────

def _recent_weekdays(since_days: int) -> List[str]:
    today = datetime.now(IST).date()
    return [d.isoformat() for d in (today - timedelta(days=i) for i in range(since_days, -1, -1)) if d.weekday() < 5]


def list_days(since_days: int = 8) -> List[str]:
    """Weekdays within the tick retention (about 4 days). Whether a day is usable is decided by `day_status`."""
    return _recent_weekdays(min(since_days, int(os.environ.get("SWEEP_API_DAYS_BACK", "6"))))


def day_status(day: str, max_gap_s: float = 300.0) -> Tuple[bool, str]:
    """(ok, reason). Light checks only (candles, no tick dump): BANKNIFTY 1m candles must start by 09:20, run to 15:25 or
    later with no gap over `max_gap_s`, and ticks must still exist (a 2-minute tick sample mid-session)."""
    api = Api()
    try:
        frm, to = _day_window(day, (9, 15), (15, 30))
        res = api.history([cfg.BN_INDEX_TOKEN], frm, to + timedelta(seconds=1), include_info=False)
        candles = res.get(cfg.BN_INDEX_TOKEN, [])
        if not candles:
            return False, "no candles in the API (the market was closed that day - a holiday - or the day is older than the API keeps)"
        starts = sorted(_parse_ts(c["start_time"]) for c in candles)
        d0 = datetime.fromisoformat(day)
        if starts[0] > d0.replace(hour=9, minute=20):
            return False, f"first BANKNIFTY candle at {starts[0].time()}"
        if starts[-1] < d0.replace(hour=15, minute=25):
            return False, f"last BANKNIFTY candle at {starts[-1].time()}"
        gap = max((b - a).total_seconds() for a, b in zip(starts, starts[1:])) if len(starts) > 1 else 0
        if gap > max_gap_s:
            return False, f"BANKNIFTY candles missing for {gap:.0f}s"
        s0, s1 = d0.replace(hour=11, minute=0), d0.replace(hour=11, minute=2)
        probe = api.history([cfg.BN_INDEX_TOKEN], s0, s1, include_info=True).get(cfg.BN_INDEX_TOKEN, [])
        if not any(c.get("quote") for c in probe):
            return False, "ticks no longer kept for this day"
        return True, "ok"
    finally:
        api.close()


def symbols_for_day(api: Api, day: str) -> List[str]:
    universe = sorted(daydata._universe_symbols())
    bn, nf = index_ranges(api, day)
    return universe + option_candidates(day, bn, nf)


def build_day_cache(day: str, cache_dir: str, log=print) -> str:
    """Build the day cache of `day` from the API ticks (same file format as the other sources). Atomic."""
    from app.replay import dbsource
    t0 = time.time()
    dbsource.refuse_overwrite(cache_dir, day)
    universe = daydata._universe_symbols()
    index_syms = {cfg.BN_INDEX_TOKEN, cfg.NF_INDEX_TOKEN}
    opt_prefixes = (cfg.BN_OPTION_UNDERLYING, cfg.NF_OPTION_UNDERLYING)
    api = Api()
    try:
        symbols = symbols_for_day(api, day)
        lines, n_rows = dbsource.rebuild_lines(day, fetch_rows(api, day, symbols), universe, index_syms, opt_prefixes)
        stats = f"{api.requests} requests, {api.bytes / 1e6:.0f} MB"
    finally:
        api.close()
    path = dbsource.write_day_cache(cache_dir, day, lines, n_rows, universe, source="api")
    log(f"day cache {day} (from the API): {len(lines):,} lines from {n_rows:,} rows, {len(symbols)} symbols, {stats}, "
        f"{time.time() - t0:.0f}s -> {path}")
    return path
