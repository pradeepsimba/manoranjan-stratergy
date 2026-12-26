from __future__ import annotations

import asyncio
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

import app.config as cfg
from app.models import Candle
from app.state import get_state

IST = ZoneInfo("Asia/Kolkata")

# Persistent client — connection reuse across all historical fetches.
# Self-signed cert on remote server; verify=False intentional.
_HTTP: Optional[httpx.AsyncClient] = None


async def _http() -> httpx.AsyncClient:
    global _HTTP
    if _HTTP is None or _HTTP.is_closed:
        _HTTP = httpx.AsyncClient(
            verify=False,
            timeout=60.0,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )
    return _HTTP


# ── Candle parsing ─────────────────────────────────────────────────────────────

def _parse_candles(arr: list) -> List[Candle]:
    out: List[Candle] = []
    for n in arr:
        if not isinstance(n, dict):
            continue
        # An OHLC value that is missing or null is "no data for this bar", not zero: drop that one candle
        # (a 0.0 price would pollute VWAP/IV), and never let it fail the rest of the batch.
        if any(n.get(k) is None for k in ("open", "close", "high", "low")):
            print(f"Historical fetch: skipping candle with null OHLC field: {n!r:.200}")
            continue
        try:
            out.append(Candle(
                start_time=n.get("start_time", ""),
                open=float(n["open"]),
                close=float(n["close"]),
                high=float(n["high"]),
                low=float(n["low"]),
                volume=float(n.get("volume", 0.0)) if n.get("volume") is not None else 0.0,
            ))
        except (TypeError, ValueError) as e:
            print(f"Historical fetch: skipping malformed candle {n!r:.200}: {e}")
    return out


# ── Core fetch (one batch) ─────────────────────────────────────────────────────

async def _fetch(
    stocks:    List[Dict],
    intervals: List[str],
    from_date: str,
    to_date:   str,
    *,
    update_api_status: bool = True,
    max_pages: int = 1,
    page_limit: int = 5000,
    incomplete: Optional[set] = None,
) -> Dict[str, Dict[str, List[Candle]]]:
    """
    update_api_status (2026-10-02, found in review — default True preserves
    this function's original unconditional behavior): st.api_status is the
    SAME field the live dashboard's "API" health badge renders. This module
    is called from four genuinely unrelated places — the live scheduler's
    _load_all_historical (the one call that SHOULD reflect real live-feed
    health), the 15m S/R refresh loop (cosmetic Stock Candles panel data,
    every 5 min), signal_study.py (a standalone, documented-as-read-only
    analysis tool, reachable live via POST /api/signal-study/bn at any time),
    and backtest data loading (a background task in the same process/event
    loop). Before this flag existed, ANY of the latter three failing (e.g. a
    vendor timeout on a user-triggered backtest run) would flip the live
    dashboard's badge to "API Error" even though market_data.py's WS feed
    was completely healthy and ticks were still flowing — or, just as
    wrongly, mask a real live-feed outage with a stale "API OK" from an
    unrelated successful fetch. Callers that shouldn't affect the live
    badge pass update_api_status=False.

    max_pages / page_limit (2026-11-28): the vendor endpoint returns at most
    `limit` rows (default 1000, max 5000) PER (stock, interval) and reports
    `pagination.has_more_by_interval`; a longer range was silently truncated
    to its FIRST 1000 bars. With max_pages == 1 (default) the request is
    byte-for-byte the old one (no page/limit params, no paging) so live loads
    are unchanged. With max_pages > 1 (backtest data loading) the request
    carries ?page=N&limit=page_limit and keeps asking for the next page only
    for the (stock, interval) pairs that still report has_more, up to
    max_pages. Pages are offset-ordered by start_time, so concatenating them
    keeps the series chronological. A failure on page 2+ keeps what was
    already fetched (loudly logged); hitting max_pages with data still
    pending is logged as truncation.

    incomplete: if given, receives the (stock_symbol, interval) pairs whose
    series is cut short for any of the reasons above (page 2+ only; a page-1
    failure already shows as a missing series).
    """
    base_url = cfg.API_URL_TEMPLATE.format(cfg.API_HOST, from_date, to_date)
    paged    = max_pages > 1
    result: Dict[str, Dict[str, List[Candle]]] = {}
    # symbol -> intervals still to fetch (None on page 1 = everything requested)
    pending: Optional[Dict[str, List[str]]] = None

    for page in range(1, max(1, max_pages) + 1):
        if pending is None:
            batch = stocks
            ivs_for = {s["stock_symbol"]: list(intervals) for s in stocks}
        else:
            batch = [s for s in stocks if s["stock_symbol"] in pending]
            ivs_for = pending
        payload = [
            {"stockname": s["stockname"], "stock_symbol": s["stock_symbol"],
             "intervals": ivs_for[s["stock_symbol"]]}
            for s in batch
        ]
        url = f"{base_url}&page={page}&limit={page_limit}" if paged else base_url
        try:
            client = await _http()
            resp   = await client.post(url, json=payload)
            resp.raise_for_status()          # treat 4xx/5xx as an error, not as candle data
            # Long ranges decode to tens of MB of candles — run the JSON decode in
            # a worker thread so the event loop (dashboard WS, tick loop) never
            # stalls behind a big fetch.
            data   = await asyncio.to_thread(resp.json)
            if update_api_status:
                get_state().api_status = "API OK"
        except Exception as e:
            if page == 1:
                if update_api_status:
                    get_state().api_status = f"API Error: {e}"
                print(f"Historical fetch error: {e}")
                return {}
            print(f"Historical fetch: page {page} failed, keeping the {page - 1} "
                  f"page(s) already fetched (series may be truncated): {e}")
            if incomplete is not None:
                incomplete.update((s, iv) for s, ivs in ivs_for.items() for iv in ivs)
            return result

        if not isinstance(data, list):
            if page == 1:
                if update_api_status:
                    get_state().api_status = "API Error: unexpected response shape"
                print(f"Historical fetch: expected a list, got {type(data).__name__}: {data!r:.200}")
                return {}
            print(f"Historical fetch: page {page} had an unexpected shape, stopping "
                  f"(series may be truncated)")
            if incomplete is not None:
                incomplete.update((s, iv) for s, ivs in ivs_for.items() for iv in ivs)
            return result

        # Candle construction is pure CPU over the decoded payload — also off-loop.
        part = await asyncio.to_thread(_build_result, data, intervals)
        # (sym, iv) pairs whose page repeated/overlapped what we already hold (a server that ignores
        # page/limit returns the same rows every time) - drop that page and stop asking for them,
        # instead of re-fetching 40x and appending duplicate bars.
        stalled = set()
        for sym, node in part.items():
            if sym not in result:
                result[sym] = node
            else:
                for iv, bars in node.items():
                    have = result[sym].setdefault(iv, [])
                    if (bars and have and bars[0].start_time and have[-1].start_time
                            and bars[0].start_time <= have[-1].start_time):
                        stalled.add((sym, iv))
                        print(f"Historical fetch: page {page} for {sym}/{iv} overlaps data already "
                              f"fetched (server ignored paging?) - discarding it, stopping paging")
                        continue
                    have.extend(bars)

        if incomplete is not None and page > 1:
            # asked for more, but the pair came back with an error, not at all, or as a repeat
            incomplete.update(stalled)
            incomplete.update((s, iv) for s, ivs in ivs_for.items() for iv in ivs
                              if iv not in part.get(s, {}))

        if not paged:
            break
        pending = {}
        for node in data:
            if not isinstance(node, dict):
                continue
            sym = node.get("stock_symbol", "")
            pag = node.get("pagination")
            hm  = pag.get("has_more_by_interval") if isinstance(pag, dict) else None
            if not sym or not isinstance(hm, dict):
                continue
            more = [iv for iv in ivs_for.get(sym, [])
                    if hm.get(iv) and (sym, iv) not in stalled and part.get(sym, {}).get(iv)]
            if more:
                pending[sym] = more
        if not pending:
            break
    else:
        print(f"Historical fetch: still had more pages for {len(pending or {})} symbol(s) "
              f"after {max_pages} pages x {page_limit} rows - series truncated")
        if incomplete is not None:
            incomplete.update((s, iv) for s, ivs in (pending or {}).items() for iv in ivs)

    return result


def _build_result(data: list, intervals: List[str]) -> Dict[str, Dict[str, List[Candle]]]:
    result: Dict[str, Dict[str, List[Candle]]] = {}
    for node in data:
        if not isinstance(node, dict):
            continue
        symbol = node.get("stock_symbol", "")
        if not symbol:
            continue
        try:
            result[symbol] = {}
            for iv in intervals:
                # A per-interval server error arrives as HTTP 200 with empty data: leave the interval
                # out, so it does not replace a good buffer (2026-12-24).
                if node.get(f"{iv} error"):
                    print(f"Historical fetch: server error for {symbol}/{iv}: {node[f'{iv} error']}")
                    continue
                raw = node.get(f"{iv} data", [])
                if isinstance(raw, list):
                    result[symbol][iv] = _parse_candles(raw)
        except Exception as e:
            # Defense-in-depth alongside _parse_candles' own per-candle
            # guard above (found in review, 2026-09-23) — any OTHER
            # unexpected shape for this one symbol's node must not take
            # down every other symbol's already-parsed data in the batch.
            print(f"Historical fetch: skipping malformed node for {symbol!r}: {e}")
            result.pop(symbol, None)
    return result


# ── Batched parallel fetch ─────────────────────────────────────────────────────

async def _fetch_all(
    stocks:    List[Dict],
    intervals: List[str],
    from_date: str,
    to_date:   str,
    *,
    update_api_status: bool = True,
    max_pages: int = 1,
    page_limit: int = 5000,
    incomplete: Optional[set] = None,
) -> Dict[str, Dict[str, List[Candle]]]:
    """
    Split stocks into HIST_BATCH_SIZE chunks and POST all chunks concurrently.
    For 500 stocks with batch=100: 5 parallel requests instead of one giant one.
    Failed batches are silently dropped so healthy batches still populate state.
    update_api_status / max_pages / page_limit: see _fetch's own docstring.
    """
    if not stocks:
        return {}
    if len(stocks) <= cfg.HIST_BATCH_SIZE:
        return await _fetch(stocks, intervals, from_date, to_date,
                            update_api_status=update_api_status,
                            max_pages=max_pages, page_limit=page_limit, incomplete=incomplete)

    batches   = [stocks[i : i + cfg.HIST_BATCH_SIZE]
                 for i in range(0, len(stocks), cfg.HIST_BATCH_SIZE)]
    responses = await asyncio.gather(
        *[_fetch(b, intervals, from_date, to_date, update_api_status=update_api_status,
                 max_pages=max_pages, page_limit=page_limit, incomplete=incomplete)
          for b in batches],
        return_exceptions=True,
    )
    merged: Dict[str, Dict[str, List[Candle]]] = {}
    for r in responses:
        if isinstance(r, dict):
            merged.update(r)
        else:
            # _fetch's own except block already logs a network/HTTP-level
            # failure, but a parse-level exception surfacing here (found in
            # review, 2026-09-23 — before _build_result got its own guard
            # above, a malformed candle could raise all the way out to this
            # gather) was silently swallowed with zero log line, contra this
            # function's own docstring claim of "silently dropped so healthy
            # batches still populate state" (true for _fetch's network
            # errors, was NOT true for this path). Log it too.
            print(f"Historical fetch: batch failed and was dropped: {r!r}")
    return merged


# ── Public API ─────────────────────────────────────────────────────────────────

async def fetch_indicator_history(
    watchlist: Dict[str, str],
    interval:  str = cfg.INTERVAL_5M,
    days_back: int = 5,
    *,
    update_api_status: bool = True,
    max_pages: int = 1,
    incomplete: Optional[set] = None,
) -> Dict[str, List[Candle]]:
    """incomplete: see _fetch. update_api_status: see _fetch's own docstring — pass False for any
    caller other than the live scheduler's main historical load (e.g. the
    15m S/R refresh loop, signal_study.py)."""
    today     = datetime.now(IST).date()
    from_date = (today - timedelta(days=days_back)).isoformat()
    to_date   = (today + timedelta(days=1)).isoformat()
    stocks    = [{"stockname": sym, "stock_symbol": tok}
                 for sym, tok in watchlist.items()]
    if not stocks:
        return {}
    data = await _fetch_all(stocks, [interval], from_date, to_date,
                            update_api_status=update_api_status, max_pages=max_pages,
                            incomplete=incomplete)
    return {tok: node[interval] for tok, node in data.items() if interval in node}


async def fetch_candles_for_date(
    watchlist:   Dict[str, str],
    target_date: _date,
    interval:    str = cfg.INTERVAL_5M,
    *,
    update_api_status: bool = False,
) -> Dict[str, List[Candle]]:
    """
    One specific calendar day's bars for each stock in `watchlist` (keyed by
    our internal display name -> stock_symbol, same convention as
    fetch_indicator_history). Backs the Stock Candles panel's date picker
    (2026-09-16) — a targeted single-day fetch, unlike
    fetch_indicator_history's rolling "last N days" window for the live
    buffer. Only individual stocks have real vendor history at all — the
    BankNifty/Nifty 50 index itself never does (see CLAUDE.md); callers
    needing the index's own history for a past date must read it from this
    app's self-recorded bn_index_bars/nf_index_bars table instead.
    """
    from_date = target_date.isoformat()
    to_date   = (target_date + timedelta(days=1)).isoformat()
    stocks    = [{"stockname": sym, "stock_symbol": tok}
                 for sym, tok in watchlist.items()]
    if not stocks:
        return {}
    data = await _fetch_all(stocks, [interval], from_date, to_date,
                            update_api_status=update_api_status)
    return {tok: node.get(interval, []) for tok, node in data.items()}
