"""
Direct live-tick channel from the feed process (ws_real_time_data's DirectFeedServer).

The old live path was broker -> feed -> Postgres (<=1 write per candle per 200 ms) -> NOTIFY -> websocket
server -> this app: 0.3-0.7 s end to end. This client connects straight to the feed process over plain TCP
and receives every candle update the moment the feed processes the tick (measured: ~1 ms feed-to-client on
the local link; ~80 ms from the exchange timestamp, whose own resolution is one second).

When configured (DIRECT_FEED_ADDR + DIRECT_FEED_TOKEN) it is the ONLY live-tick source: MarketDataService
opens no websocket connections to the Spring service unless LIVE_TICKS_WS_FALLBACK=true. Because nothing
backs it up, MarketDataService watches its health (see ticks_fresh/symbols_fresh) and the engine stops
opening trades while ticks are not flowing.

Protocol: newline-delimited JSON (see DirectFeedServer's class comment). Candle updates carry the full
current candle state, in the same shape MarketDataService._process_tick consumes, so they go through exactly
the same code.
"""
import asyncio
import json
import time
from typing import Callable, Iterable, Optional

# No message (tick or heartbeat) for this long = treat the channel as dead (with LIVE_TICKS_WS_FALLBACK=true the
# websocket path carries the data; in direct-only mode there is no fallback and the feed-health gate blocks trading). The server sends a heartbeat every second when idle.
LIVE_TIMEOUT_S = 5.0
# readline() waits at most this long for ANY line (tick or heartbeat). The server heartbeats every
# second, so this much silence means the link is dead (e.g. a half-open TCP connection after the feed
# host hung or the network partitioned, which never delivers a FIN/RST) - drop it and reconnect.
_READ_TIMEOUT_S = LIVE_TIMEOUT_S + 3.0
_YIELD_EVERY = 200   # ticks processed before handing the event loop back, bounding stalls under a flood
_INITIAL_BACKOFF_S = 1.0
_MAX_BACKOFF_S = 10.0


class DirectFeedClient:
    def __init__(self, host: str, port: int, token: str, on_tick: Callable[[dict], None],
                 intervals: Iterable[str] = ("1m", "5m")):
        self._host = host
        self._port = port
        self._token = token
        self._on_tick = on_tick
        self._intervals = list(intervals)
        self._symbols: frozenset = frozenset()
        self._writer: Optional[asyncio.StreamWriter] = None
        self._last_msg = 0.0           # time.monotonic() of the last line received (tick OR heartbeat)
        self._last_tick = 0.0          # time.monotonic() of the last real LIVE tick (not a heartbeat or snapshot)
        self._last_tick_by_symbol: dict = {}   # symbol -> time.monotonic() of its last live tick
        self._live_keys: set = set()   # (symbol, interval) that got a live line on this connection
        self.connected = False
        self.ticks_received = 0

    # ── public ────────────────────────────────────────────────────────────────

    def is_live(self) -> bool:
        """True while the channel is delivering (a line arrived within LIVE_TIMEOUT_S)."""
        return self.connected and (time.monotonic() - self._last_msg) < LIVE_TIMEOUT_S

    def symbols_fresh(self, symbols: Iterable[str], max_age_s: float) -> bool:
        """True only if EVERY given symbol had a live tick within max_age_s. Lets the caller insist on the
        instruments that matter (the two indices) rather than 'some tick for something' - option or stock
        ticks must not keep the feed looking healthy while an index is frozen."""
        if not self.connected:
            return False
        now = time.monotonic()
        return all(now - self._last_tick_by_symbol.get(s, -1e9) < max_age_s for s in symbols)

    def ticks_fresh(self, max_age_s: float) -> bool:
        """True if a real live tick arrived within max_age_s. Heartbeats do NOT count: they keep flowing
        while the feed's broker stream is dead, so only ticks prove prices are actually arriving."""
        return self.connected and self._last_tick > 0 and (time.monotonic() - self._last_tick) < max_age_s

    def _reset_liveness(self) -> None:
        """Forget which symbols ticked before this (re)connect (audited 2026-12-10). The per-symbol timestamps used
        to survive a reconnect, so right after a dropped link (judged dead only after _READ_TIMEOUT_S) the feed-health
        gate saw `connected` plus index timestamps from BEFORE the outage (< LIVE_FEED_MAX_SILENCE_S old) and reported
        a healthy feed for up to ~15 s without a single tick on the new link. Now the gate needs live (non-snapshot)
        index lines on the new connection, exactly as at the first connect. `ticks_received` is kept (diagnostics)."""
        self._last_tick = 0.0
        self._last_tick_by_symbol.clear()
        self._live_keys.clear()

    def _stale_snapshot(self, msg: dict) -> bool:
        """True for a snapshot line that follows a live line of the same (symbol, interval). The server arms the
        subscription before it builds the snapshot, so such a line can be older than the live one already sent; it
        put the LTP and forming bar back and counted as a new index tick (fixed 2026-12-24)."""
        key = (msg.get("stock_symbol"), msg.get("interval"))
        if msg.get("snapshot"):
            return key in self._live_keys
        # A line still in flight for a just-dropped symbol must not mark it: its re-subscribe snapshot would be skipped.
        if key[0] in self._symbols:
            self._live_keys.add(key)
        return False

    def set_symbols(self, symbols: Iterable[str]) -> None:
        """Replace the subscription. Takes effect on the open connection immediately (no reconnect),
        and is re-sent automatically after any reconnect."""
        new = frozenset(symbols)
        if new == self._symbols:
            return
        self._symbols = new
        # A dropped symbol gets a fresh snapshot if it is subscribed again, and that one must be applied.
        self._live_keys = {k for k in self._live_keys if k[0] in new}
        if self._writer is not None and self.connected:
            try:
                self._send(self._subscribe_msg())
            except Exception as e:  # noqa: BLE001 - the read loop will notice a dead socket
                print(f"Direct feed: could not send subscription update: {e}")

    async def run(self) -> None:
        """Connect, read, reconnect forever. Cancel the task to stop."""
        backoff = _INITIAL_BACKOFF_S
        while True:
            started = time.monotonic()
            try:
                await self._session()
                # Reset the backoff only if the session actually held for a while: a server that accepts
                # and immediately closes (e.g. a rejected token) must not be retried every second forever.
                if time.monotonic() - started >= 10.0:
                    backoff = _INITIAL_BACKOFF_S
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"Direct feed: connection error: {self._error_text(e)}")
                # Same rule on the error path (audited 2026-12-10): a long, healthy session that ends in a reset
                # (ConnectionResetError from readline) used to keep the grown backoff, so the next reconnect
                # after a feeder restart waited up to 10 s instead of 1 s.
                if time.monotonic() - started >= 10.0:
                    backoff = _INITIAL_BACKOFF_S
            finally:
                self.connected = False
                self._writer = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _MAX_BACKOFF_S)

    # ── internals ─────────────────────────────────────────────────────────────

    def _error_text(self, e: Exception) -> str:
        return repr(e)

    def _subscribe_msg(self) -> dict:
        return {"subscribe": sorted(self._symbols), "intervals": self._intervals}

    def _send(self, msg: dict) -> None:
        assert self._writer is not None
        self._writer.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))

    async def _session(self) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self._host, self._port), timeout=5.0)
        self._writer = writer
        try:
            # Mark connected BEFORE sending: a set_symbols() call that lands while the first message is
            # still draining then sends its own update, instead of seeing connected=False and being
            # silently lost until the next reconnect.
            self._reset_liveness()
            self.connected = True
            self._last_msg = time.monotonic()
            # Auth in a line of its own, subscription in the next: the server caps the pre-auth line at
            # 64 KB, and a large watchlist put into the same line as the token exceeded it, so the very
            # first message was rejected and the client reconnect-looped forever.
            self._send({"auth": self._token})
            self._send(self._subscribe_msg())
            await writer.drain()
            print(f"Direct feed: connected to {self._host}:{self._port} "
                  f"({len(self._symbols)} symbols, intervals {self._intervals})")
            batch = 0
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=_READ_TIMEOUT_S)
                except asyncio.TimeoutError:
                    print(f"Direct feed: nothing received for {_READ_TIMEOUT_S:.0f}s - treating the link as dead")
                    return
                if not line:
                    print("Direct feed: server closed the connection")
                    return
                self._last_msg = time.monotonic()
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "hb" in msg:
                    continue
                self.ticks_received += 1
                if not msg.get("snapshot"):
                    self._last_tick = time.monotonic()
                    sym = msg.get("stock_symbol")
                    if sym and isinstance(sym, str):
                        self._last_tick_by_symbol[sym] = self._last_tick
                try:
                    if not self._stale_snapshot(msg):
                        self._on_tick(msg)
                except Exception as e:  # noqa: BLE001 - one bad tick must not drop the connection
                    print(f"Direct feed: tick handler error: {e!r}")
                batch += 1
                if batch >= _YIELD_EVERY:
                    # readline() does not suspend while the buffer already holds complete lines, so a
                    # flood was processed in one uninterrupted run (measured stalls up to ~90 ms for
                    # other tasks). Yield periodically.
                    batch = 0
                    await asyncio.sleep(0)
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass


def safe_addr(addr: str) -> str:
    """DIRECT_FEED_ADDR for log lines: a ws(s):// URL is shown as scheme://host[:port]/path only, with any
    user:password@ userinfo, query string and fragment removed (a URL may legitimately carry credentials and
    must never reach the logs). Anything else (host:port) is returned unchanged."""
    addr = (addr or "").strip()
    if "://" not in addr:
        return addr
    from urllib.parse import urlsplit
    try:
        u = urlsplit(addr)
        host = u.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        return f"{u.scheme}://{host}{':' + str(u.port) if u.port else ''}{u.path}"
    except ValueError:
        return addr.split("://", 1)[0] + "://<invalid>"


class WebSocketFeedClient(DirectFeedClient):
    """Same job and the same public interface as DirectFeedClient, but over a WebSocket (ws:// or wss://), for a
    strategy app running on ANOTHER machine from the feeder (added 2026-12-09).

    The feeder serves this as wss://<host>:8084/live (ws_real_time_data's WebFeedServer behind its TLS nginx).
    Protocol (one JSON object per frame): first frame {"auth": "<token>"} -> {"ok": "authenticated"}; then
    {"subscribe": [...], "intervals": [...]} (replaces the subscription); the server then sends a snapshot line
    (flagged "snapshot": true) per symbol and live candle lines identical to the TCP feed, {"hb": ms} after 1 s
    idle, and control/error frames ({"subscribed": n}, {"error": ...}) which are not ticks.

    The token here is one of the feeder's WEB_FEED_TOKENS (NOT its DIRECT_FEED_TOKEN). On the SAME machine prefer
    the plain TCP client: no TLS, no nginx hop.

    Unlike the TCP client, `connected` only becomes True once the server has answered {"ok": "authenticated"}, so
    a rejected token is visible as "disconnected" instead of looking connected.
    """

    def __init__(self, url: str, token: str, on_tick: Callable[[dict], None],
                 intervals: Iterable[str] = ("1m", "5m"), ssl_context=None):
        super().__init__("", 0, token, on_tick, intervals)
        self._url = url
        self._shown = safe_addr(url)     # what the log lines print: never the userinfo / query of the URL
        self._ssl = ssl_context
        self._pending_sends: set = set()

    def _error_text(self, e: Exception) -> str:
        # websockets' InvalidURI (e.g. a username without a password) repeats the whole URL in its text
        return repr(e).replace(repr(self._url)[1:-1], self._shown)     # [1:-1]: the URL as repr() escapes it

    def _send(self, msg: dict) -> None:
        # set_symbols() calls this synchronously while connected; schedule the frame on the loop.
        ws = self._writer
        assert ws is not None
        task = asyncio.ensure_future(ws.send(json.dumps(msg, separators=(",", ":"))))
        self._pending_sends.add(task)

        def _done(t: "asyncio.Future") -> None:
            self._pending_sends.discard(t)
            # A send that races a closing connection raises ConnectionClosed; the read loop already notices the
            # drop and reconnects (re-sending the subscription), so just mark the exception as retrieved instead
            # of letting asyncio log "Task exception was never retrieved".
            if not t.cancelled():
                t.exception()
        task.add_done_callback(_done)

    async def _session(self) -> None:
        import websockets   # imported lazily: only needed in this mode

        # close_timeout: leaving the `async with` (a link judged dead after _READ_TIMEOUT_S, or the EOD cancel) waits
        # for the peer's close frame; the 10 s default made a half-open link cost ~19 s per reconnect and the EOD stop 10 s.
        kwargs = dict(open_timeout=5, max_size=8 * 1024 * 1024, compression=None,
                      ping_interval=20, ping_timeout=20, close_timeout=2)
        if self._ssl is not None:
            kwargs["ssl"] = self._ssl
        async with websockets.connect(self._url, **kwargs) as ws:
            self._last_msg = time.monotonic()
            await ws.send(json.dumps({"auth": self._token}, separators=(",", ":")))
            try:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            except asyncio.TimeoutError:
                print(f"Web feed: no answer to auth from {self._shown} within 5 s")
                return
            except ValueError:
                first = None
            if not (isinstance(first, dict) and first.get("ok") == "authenticated"):
                print(f"Web feed: server did not accept the token ({repr(first)[:200]}) - check DIRECT_FEED_TOKEN "
                      f"(for a ws(s):// address it must be one of the feeder's WEB_FEED_TOKENS)")
                return
            # connected and _writer are set together with no await in between, so a set_symbols() landing during
            # the next send schedules its own update instead of being lost; subscribe frames REPLACE each other.
            self._writer = ws
            self._reset_liveness()
            self.connected = True
            self._last_msg = time.monotonic()
            await ws.send(json.dumps(self._subscribe_msg(), separators=(",", ":")))
            print(f"Web feed: connected to {self._shown} ({len(self._symbols)} symbols, intervals {self._intervals})")
            batch = 0
            try:
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=_READ_TIMEOUT_S)
                    except asyncio.TimeoutError:
                        print(f"Web feed: nothing received for {_READ_TIMEOUT_S:.0f}s - treating the link as dead")
                        return
                    except websockets.ConnectionClosed as e:
                        print(f"Web feed: connection closed ({e.rcvd.code if e.rcvd else '?'} "
                              f"{e.rcvd.reason if e.rcvd else ''})")
                        return
                    self._last_msg = time.monotonic()
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict) or "hb" in msg or "ok" in msg or "subscribed" in msg:
                        continue
                    if "error" in msg:
                        print(f"Web feed: server error frame: {str(msg)[:200]}")
                        continue
                    self.ticks_received += 1
                    if not msg.get("snapshot"):
                        self._last_tick = time.monotonic()
                        sym = msg.get("stock_symbol")
                        if sym and isinstance(sym, str):
                            self._last_tick_by_symbol[sym] = self._last_tick
                    try:
                        if not self._stale_snapshot(msg):
                            self._on_tick(msg)
                    except Exception as e:  # noqa: BLE001 - one bad tick must not drop the connection
                        print(f"Web feed: tick handler error: {e!r}")
                    batch += 1
                    if batch >= _YIELD_EVERY:
                        batch = 0
                        await asyncio.sleep(0)
            finally:
                self.connected = False
                self._writer = None

