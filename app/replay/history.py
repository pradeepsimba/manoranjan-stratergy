"""Index-bar history for the replay: the live app restores up to 14 days of its own self-recorded 5m index archive
(`bn_index_bars` / `nf_index_bars`, written at each EOD) at startup. The replay needs the same bars from BEFORE the
replayed day - never the day itself or later (look-ahead). Read-only."""
from __future__ import annotations

from datetime import date, timedelta


async def load_index_history(dsn: str, day: str, days: int = 14) -> dict:
    import asyncpg
    from_iso = (date.fromisoformat(day) - timedelta(days=days)).isoformat()
    conn = await asyncpg.connect(dsn, timeout=15)
    try:
        out = {}
        for key, table in (("bn", "bn_index_bars"), ("nf", "nf_index_bars")):
            rows = await conn.fetch(
                f"SELECT start_time, open, high, low, close, volume FROM {table} "
                "WHERE start_time >= $1 AND start_time < $2 ORDER BY start_time", from_iso, day)
            out[key] = [(r["start_time"], float(r["open"] or 0), float(r["high"] or 0), float(r["low"] or 0),
                         float(r["close"] or 0), float(r["volume"] or 0)) for r in rows]
        return out
    finally:
        await conn.close()
