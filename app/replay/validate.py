"""
Acceptance check for the replay: replay a recorded day with the settings the day was recorded with (no overrides) and
compare with what the live app actually did that day (`positions` rows in the `nifty` DB).

Same trades = same instrument, direction, strike and (within `tol_s` seconds) entry time. Exact premiums/exit times
cannot be identical (the recorder's connection is a second, independent client of the feed, receive times differ by
milliseconds), so premiums are only reported, not required to be equal.

CLI (inside the app image):  python -m app.replay.validate 2026-12-22 [/data/feed /data/replay-cache]
needs POSTGRES_DSN (read-only queries).
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import date, datetime
from typing import List

IST_SUFFIX = "+05:30"


def _parse(ts) -> float:
    """Naive or aware ISO string / datetime -> epoch seconds, naive values read as IST."""
    if isinstance(ts, datetime):
        dt = ts
    else:
        dt = datetime.fromisoformat(str(ts))
    if dt.tzinfo is None:
        from zoneinfo import ZoneInfo
        dt = dt.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    return dt.timestamp()


async def load_live_positions(dsn: str, day: str) -> List[dict]:
    import asyncpg
    c = await asyncpg.connect(dsn, timeout=15)
    try:
        rows = await c.fetch(
            "SELECT order_id, instrument, direction, strike, option_type, entry_time, exit_time, entry_premium, "
            "exit_premium, pnl, outcome, basket_score_at_entry FROM positions "
            "WHERE (created_at AT TIME ZONE 'Asia/Kolkata')::date = $1 ORDER BY created_at", date.fromisoformat(day))
        return [dict(r) for r in rows]
    finally:
        await c.close()


def compare(replay_trades: List[dict], live_rows: List[dict], tol_s: float = 2.0) -> dict:
    live = [dict(r, _t=_parse(r["entry_time"])) for r in live_rows if r.get("entry_time")]
    rep = [dict(r, _t=_parse(r["entry_time"])) for r in replay_trades]
    used = set()
    matched, only_replay = [], []
    for r in rep:
        best = None
        for j, l in enumerate(live):
            if j in used or l["instrument"] != r["instrument"] or l["direction"] != r["direction"]:
                continue
            if int(l["strike"] or 0) != int(r["strike"] or 0):
                continue
            dt = abs(l["_t"] - r["_t"])
            if dt <= tol_s and (best is None or dt < best[0]):
                best = (dt, j)
        if best is None:
            only_replay.append(r)
        else:
            used.add(best[1])
            matched.append((r, live[best[1]], best[0]))
    only_live = [l for j, l in enumerate(live) if j not in used]
    return {"live": len(live), "replay": len(rep), "matched": len(matched), "only_replay": only_replay,
            "only_live": only_live, "pairs": matched}


def format_report(cmp: dict) -> str:
    out = [f"live trades {cmp['live']}, replay trades {cmp['replay']}, matched {cmp['matched']}, "
           f"only in replay {len(cmp['only_replay'])}, only live {len(cmp['only_live'])}"]
    for r, l, dt in cmp["pairs"]:
        out.append(f"  OK  {r['instrument']:9s} {r['direction']:4s} {r['strike']} entry dt={dt:.2f}s  "
                   f"premium live {float(l['entry_premium'] or 0):.2f}->{float(l['exit_premium'] or 0):.2f} ({l['outcome']})  "
                   f"replay {r['entry_premium']:.2f}->{r['exit_premium']:.2f} ({r['exit_reason']})")
    for r in cmp["only_replay"]:
        out.append(f"  REPLAY-ONLY {r['instrument']} {r['direction']} {r['strike']} {r['entry_time']} score {r['score']:.3f}")
    for l in cmp["only_live"]:
        out.append(f"  LIVE-ONLY   {l['instrument']} {l['direction']} {l['strike']} {l['entry_time']} score {l.get('basket_score_at_entry')}")
    return "\n".join(out)


def main(argv: list) -> int:
    from app.replay import daydata, engine, feedlog, history
    day = argv[1]
    feed_dir = argv[2] if len(argv) > 2 else "/data/feed"
    cache_dir = argv[3] if len(argv) > 3 else "/data/replay-cache"
    dsn = os.environ["POSTGRES_DSN"]
    ok, why = feedlog.day_status(feed_dir, day)
    print(f"recording {day}: {'complete' if ok else 'INCOMPLETE'} ({why})")
    if not ok:
        cache_dir = "/tmp/replay-validate-cache"            # never write a cache of an incomplete day where the sweep could use it
    if not daydata.cache_is_current(cache_dir, feed_dir, day):
        daydata.build_day_cache(feed_dir, day, cache_dir)
    data = daydata.load_day_cache(cache_dir, day)
    ih = asyncio.run(history.load_index_history(dsn, day))
    res = engine.run_day_sync(data, ih, {})
    live = asyncio.run(load_live_positions(dsn, day))
    print(format_report(compare(res["trades"], live)))
    print("replay errors:", res["errors"][:5])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
