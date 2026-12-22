"""Feed recorder: a separate process that saves the exact live feed to disk for the daily replay (Phase 0 of
BACKTEST_REPLAY_PLAN.md). It touches nothing of the trading app: it is its own container (`feed-recorder` in
docker-compose.yml), its own connection to the feeder, its own files.

    python -m app.replay.recorder

Environment (never logged):
    DIRECT_FEED_ADDR / DIRECT_FEED_TOKEN   same meaning as for the strategy app (host:port TCP, or ws(s):// URL)
    FEED_RECORD_DIR            where the day files go                      (default /data/feed)
    FEED_RECORD_BACKEND        backend REST base for the symbol list        (default https://algo.vaangamart.com:8000)
    POSTGRES_DSN               read-only: app_settings snapshots (optional; no DSN = no settings snapshots)
    FEED_RECORD_MIN_FREE_GB    pause recording below this much free disk    (default 10)
    FEED_RECORD_INTERVALS      comma list                                   (default 1m,5m)
    FEED_RECORD_ADDR / _TOKEN  the recorder's own feed address/token; default to DIRECT_FEED_ADDR / _TOKEN. On the feeder's
                               own machine keep plain TCP (host:port): the wss:// feed allows only 200 symbols per client.
    FEED_RECORD_KEEP_DAYS      delete day files older than this at each session start (default 30)

What is recorded: every line the feeder sends for EVERY symbol the backend tracks (stocks, indices, the option contracts),
plus markers: `connected`/`disconnected`, `universe` (symbol-list changes), `expiries` (the broker's option expiry dates) and `settings` (the strategy's app_settings rows
whenever they change - a replay of a past day must use the settings that were live that day).
The recorder runs only inside 09:00-15:40 IST on weekdays; outside it just sleeps (no reconnect spam overnight).
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from app.replay.feedlog import FeedLogWriter, prune
from app.services.direct_feed import DirectFeedClient, WebSocketFeedClient, safe_addr

IST = ZoneInfo("Asia/Kolkata")
RUN_FROM = (9, 0)
RUN_UNTIL = (15, 40)
UNIVERSE_REFRESH_S = 60.0
UNIVERSE_RETRY_S = 30.0
SETTINGS_POLL_S = 60.0
STATUS_EVERY_S = 300.0


def log(msg: str) -> None:
    print(f"{datetime.now(IST):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def in_run_window(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(IST)
    if now.weekday() >= 5:
        return False
    return RUN_FROM <= (now.hour, now.minute) < RUN_UNTIL


def parse_symbols(rows) -> list:
    """Same key the feeder uses: trading_symbol trimmed + upper-cased (row = [id, name, exchange_token, trading_symbol,
    instrumental_type]); the feeder falls back to the name without whitespace."""
    out = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        sym = str(row[3] or "").strip().upper()
        if not sym:
            sym = "".join(str(row[1] or "").split()).upper()
        if sym:
            out.add(sym)
    return sorted(out)


def effective_settings(rows: dict) -> Optional[dict]:
    """What the strategy actually ran with: the code's static numbers + every dynamic default, overlaid with the stored
    override rows (rows equal to their default are DELETED from app_settings, and static values are never stored, so the
    rows alone cannot rebuild a day). Numbers/bools only, so no secret can get in. Assumes this image and the `app` image are
    built from the same code; None if app.config cannot be imported."""
    try:
        import app.config as cfg
        eff = {k: v for k, v in vars(cfg).items()
               if k.isupper() and isinstance(v, (int, float, bool)) and not k.startswith("_")}
        eff.update(cfg._DEFAULTS)
        eff.update(rows)
        return eff
    except Exception as e:  # noqa: BLE001
        log(f"effective settings unavailable ({type(e).__name__})")
        return None


def make_client(addr: str, token: str, on_tick, intervals):
    addr = addr.strip()
    if addr.lower().startswith(("ws://", "wss://")):
        return WebSocketFeedClient(addr, token, on_tick, intervals)
    host, port = addr.rsplit(":", 1)
    return DirectFeedClient(host.strip(), int(port), token, on_tick, intervals)


class Recorder:
    def __init__(self, addr: str, token: str, directory: str, backend: str, dsn: str,
                 min_free_gb: float, intervals, keep_days: int = 30):
        self.keep_days = keep_days
        self.addr, self.token, self.backend, self.dsn = addr, token, backend.rstrip("/"), dsn
        self.intervals = list(intervals)
        self.writer = FeedLogWriter(directory, min_free_gb=min_free_gb, log=log)
        self.client = make_client(addr, token, self.writer.record, self.intervals)
        self.symbols: list = []
        self._last_settings: Optional[str] = None
        self._warned: dict = {}
        self._marked_connected = False      # last connection state written as a marker
        self._last_expiries: Optional[dict] = None
        self._settings_payload: Optional[dict] = None   # latest {"rows":..., "effective":...} (for segment headers)
        self._unfinished = False                         # a session has run and not yet been closed with session_end
        self.writer.header_provider = self._header

    def _header(self) -> list:
        """Written at the top of every new segment file, so a segment is self-describing even if the marker that first
        announced these was in an earlier segment (or was lost)."""
        out = []
        if self.symbols:
            out.append(("universe", {"n": len(self.symbols), "symbols": list(self.symbols)}))
        if self._last_expiries:
            out.append(("expiries", {"data": self._last_expiries}))
        if self._settings_payload:
            out.append(("settings", dict(self._settings_payload)))
        return out

    def _end_session(self) -> None:
        """A clean end of the day's recording: the marker lets a replay tell a full day from a crashed one."""
        self.writer.event("session_end", stats=self.writer.stats())
        self.writer.roll()
        self._unfinished = False
        log("market window closed - idle")

    def _warn(self, key: str, msg: str, every: float = 60.0) -> None:
        now = time.monotonic()
        if now - self._warned.get(key, -1e9) >= every:
            self._warned[key] = now
            log(msg)

    # ---- option expiries (a replay of a past day cannot ask the broker which expiry was live then) ----
    async def _fetch_expiries(self) -> Optional[dict]:
        import httpx
        out = {}
        try:
            async with httpx.AsyncClient(verify=False, timeout=20.0) as c:
                for u in ("BANKNIFTY", "NIFTY"):
                    r = await c.get(f"{self.backend}/api/option-expiries/?underlying={u}")
                    if r.status_code != 200:
                        self._warn("exp", f"expiries: backend answered HTTP {r.status_code}")
                        return None
                    out[u] = sorted([str(x["expiry"]), str(x["symbol_prefix"])] for x in r.json())
            return out if all(out.values()) else None
        except Exception as e:  # noqa: BLE001
            self._warn("exp", f"expiries: fetch failed ({type(e).__name__})")
            return None

    # ---- universe ----
    async def _fetch_universe(self) -> Optional[list]:
        import httpx
        try:
            async with httpx.AsyncClient(verify=False, timeout=20.0) as c:   # self-signed cert on the backend
                r = await c.get(f"{self.backend}/api/clientstatus/?format=json")
            if r.status_code != 200:
                self._warn("uni", f"universe: backend answered HTTP {r.status_code}")
                return None
            syms = parse_symbols(r.json())
            return syms or None
        except Exception as e:  # noqa: BLE001
            self._warn("uni", f"universe: fetch failed ({type(e).__name__})")
            return None

    async def expiries_loop(self) -> None:
        """Own task, so a slow expiry call can never delay the symbol list."""
        while True:
            exp = await self._fetch_expiries()
            if exp is None:
                await asyncio.sleep(UNIVERSE_RETRY_S)
                continue
            if exp != self._last_expiries:
                self.writer.event("expiries", data=exp)
                self._last_expiries = exp
                log("expiries: " + ", ".join(f"{u} {v[0][0]}" for u, v in sorted(exp.items())))
            await asyncio.sleep(300.0)

    async def universe_loop(self) -> None:
        while True:
            syms = await self._fetch_universe()
            if syms is None:
                await asyncio.sleep(UNIVERSE_RETRY_S)
                continue
            # Only ever ADD during a session: a short or partial answer from the backend must never make the recorder drop
            # symbols (the contracts of the day stay subscribed until the session ends; extras cost almost nothing).
            merged = sorted(set(self.symbols) | set(syms))
            if merged != self.symbols:
                added = sorted(set(merged) - set(self.symbols))
                self.writer.event("universe", n=len(merged), added=added[:500])
                log(f"universe: {len(merged)} symbols (+{len(added)})")
                self.symbols = merged
                self.client.set_symbols(merged)
            await asyncio.sleep(UNIVERSE_REFRESH_S)

    # ---- connection markers ----
    async def connection_monitor(self) -> None:
        while True:
            now = bool(self.client.connected)
            if now != self._marked_connected:
                self.writer.event("connected" if now else "disconnected")
                log("feed " + ("connected" if now else "disconnected"))
                self._marked_connected = now
            await asyncio.sleep(0.25)

    # ---- strategy settings snapshots ----
    async def settings_loop(self) -> None:
        if not self.dsn:
            log("settings snapshots disabled (no POSTGRES_DSN)")
            return
        while True:
            try:
                data = await self.read_settings()
                blob = json.dumps(data, sort_keys=True, default=str)
                if blob != self._last_settings:
                    payload = {"rows": data, "effective": effective_settings(data)}
                    self.writer.event("settings", first=self._last_settings is None, **payload)
                    self._settings_payload = payload
                    self._last_settings = blob
            except Exception as e:  # noqa: BLE001
                self._warn("set", f"settings snapshot failed ({type(e).__name__})")
            await asyncio.sleep(SETTINGS_POLL_S)

    async def read_settings(self) -> dict:
        import asyncpg
        conn = await asyncio.wait_for(asyncpg.connect(self.dsn), timeout=10.0)
        try:
            rows = await asyncio.wait_for(conn.fetch("SELECT key, value FROM app_settings ORDER BY key"), timeout=10.0)
        finally:
            await conn.close()
        data = {}
        for r in rows:
            k = r["key"]
            if k.startswith("_"):          # internal rows (paper balance) are not settings
                continue
            v = r["value"]
            try:
                v = json.loads(v) if isinstance(v, str) else v
            except ValueError:
                pass
            data[k] = v
        return data

    async def status_loop(self) -> None:
        while True:
            await asyncio.sleep(STATUS_EVERY_S)
            s = self.writer.stats()
            log(f"status: lines={s['written']} markers={s['markers']} queued={s['queued']} dropped_queue={s['dropped_queue']} "
                f"dropped_disk={s['dropped_disk']} disk_pause={s['paused_disk_low']} received={self.client.ticks_received} "
                f"connected={self.client.connected}")

    async def session(self) -> None:
        """Everything that should run while the market is (about to be) open."""
        tasks = [asyncio.create_task(c) for c in (self.client.run(), self.universe_loop(), self.expiries_loop(), self.connection_monitor(),
                                                  self.settings_loop(), self.status_loop())]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # the client resets `connected` itself when cancelled, so go by what was last written, not by its flag
            if self._marked_connected:
                self.writer.event("disconnected")
                self._marked_connected = False

    async def run(self) -> None:
        self.writer.start()          # exits the process at once if the directory is not writable
        log(f"feed recorder started: feed {safe_addr(self.addr)}, intervals {self.intervals}, dir {self.writer.directory}")
        task: Optional[asyncio.Task] = None
        try:
            while True:
                if not in_run_window() and self._unfinished:
                    self._end_session()          # e.g. a session crashed just before the close and the window ended meanwhile
                if in_run_window():
                    log("market window open - recording")
                    try:
                        n = prune(self.writer.directory, self.keep_days, datetime.now(IST).strftime("%Y-%m-%d"), log)
                        if n:
                            log(f"pruned {n} old feed file(s) (keeping {self.keep_days} days)")
                    except Exception as e:  # noqa: BLE001
                        log(f"prune failed ({type(e).__name__})")
                    if not self._unfinished:
                        # only inside a session: a marker written after hours would open a stray extra segment and make a
                        # complete day look like it had a restart
                        self.writer.event("recorder_start", pid=os.getpid())
                    self._unfinished = True
                    task = asyncio.create_task(self.session())
                    while in_run_window() and not task.done():
                        await asyncio.sleep(5)
                    crashed = task.done()
                    task.cancel()
                    res = await asyncio.gather(task, return_exceptions=True)
                    task = None
                    if crashed:
                        log(f"recording session ended unexpectedly ({res[0]!r}) - restarting in 20 s")
                    # fresh client state for the next session; the writer is reused
                    self.client = make_client(self.addr, self.token, self.writer.record, self.intervals)
                    self.symbols = []
                    self._last_settings = None
                    self._last_expiries = None
                    self._settings_payload = None
                    self._marked_connected = False
                    if not in_run_window():
                        self._end_session()
                await asyncio.sleep(20)
        finally:
            # stop the session (its `disconnected` marker must be queued) BEFORE the writer drains and closes
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if self._unfinished:
                self.writer.event("recorder_stop", stats=self.writer.stats())   # a stop in the middle of a session
            self.writer.stop()


def main() -> None:
    addr = (os.environ.get("FEED_RECORD_ADDR") or os.environ.get("DIRECT_FEED_ADDR") or "").strip()
    token = (os.environ.get("FEED_RECORD_TOKEN") or os.environ.get("DIRECT_FEED_TOKEN") or "").strip()
    if not addr or not token:
        raise SystemExit("DIRECT_FEED_ADDR and DIRECT_FEED_TOKEN (or FEED_RECORD_ADDR/_TOKEN) must be set")
    rec = Recorder(
        addr, token,
        os.environ.get("FEED_RECORD_DIR", "/data/feed"),
        os.environ.get("FEED_RECORD_BACKEND", "https://algo.vaangamart.com:8000"),
        (os.environ.get("POSTGRES_DSN") or "").strip(),
        float(os.environ.get("FEED_RECORD_MIN_FREE_GB", "10")),
        [x.strip() for x in os.environ.get("FEED_RECORD_INTERVALS", "1m,5m").split(",") if x.strip()],
        int(os.environ.get("FEED_RECORD_KEEP_DAYS", "30")),
    )

    async def _main() -> None:
        loop = asyncio.get_running_loop()
        main_task = asyncio.current_task()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, main_task.cancel)
            except NotImplementedError:
                pass
        try:
            await rec.run()
        except asyncio.CancelledError:
            log("stopping")

    asyncio.run(_main())


if __name__ == "__main__":
    main()
