"""
Read-only API for the /replay page (added 2026-12-26): progress and results of the replay sweep.

The sweep runs in its own container (`mano-sweep`, app/replay/sweep.py) and keeps its numbers in the `nifty` database:
`sweep_status` (one row, what it is doing right now, refreshed every 30 s), `sweep_day` (one row per finished
combination x day), `sweep_combo`, `sweep_trade`. This module only READS them with plain SQL, through the app's own
connection pool. It deliberately imports nothing from `app/replay` (the live app never imports replay code, see CLAUDE.md)
and creates no tables: if the sweep has not created them yet, every endpoint answers 200 with an empty state.

The ranking follows `app/replay/report.py`: only the current combinations, only days that EVERY one of them has finished.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

import asyncpg
from fastapi import APIRouter, Depends, HTTPException

from app.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])

STALE_AFTER_S = 180          # the sweep refreshes its status every 30 s; older than this = it is not reporting
MAX_TRADES = 500

_db = None


def set_db(db) -> None:
    global _db
    _db = db


def _pool():
    return getattr(_db, "_pool", None) if _db is not None else None


async def _read_status(conn) -> Optional[Dict[str, Any]]:
    row = await conn.fetchrow(
        "SELECT data, extract(epoch FROM now() - updated_at) AS age_s, updated_at FROM sweep_status WHERE id = 1")
    if not row:
        return None
    import json
    data = row["data"]
    if isinstance(data, str):                      # asyncpg returns jsonb as text
        data = json.loads(data)
    return {"data": data or {}, "age_s": float(row["age_s"]), "updated_at": row["updated_at"].isoformat()}


async def _current_combos(conn, status: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """{combo_id: label} the ranking should cover: the sweep's own current list, else every registered combination."""
    listed = (status or {}).get("data", {}).get("combos") or []
    if listed:
        return {c["id"]: c["label"] for c in listed if c.get("id")}
    rows = await conn.fetch("SELECT combo_id, label FROM sweep_combo")
    return {r["combo_id"]: r["label"] for r in rows}


async def _engine_version(conn, status: Optional[Dict[str, Any]]) -> Optional[int]:
    v = (status or {}).get("data", {}).get("engine_version")
    if v is not None:
        return int(v)
    return await conn.fetchval("SELECT max(engine_version) FROM sweep_day")


def rank(rows: List[dict], current: Dict[str, str], since: Optional[date]) -> Dict[str, Any]:
    """Pure function (tested against report.build): rows = sweep_day rows of the engine version."""
    rows = [r for r in rows if r["combo_id"] in current and (since is None or r["day"] >= since)]
    err_rows = sum(1 for r in rows if r["n_errors"] > 0)
    out: Dict[str, Any] = {"rows": [], "commonDays": [], "warnings": [], "combinations": 0}
    if not rows:
        out["message"] = "no finished replay results yet"
        return out
    by_combo: Dict[str, Dict[date, dict]] = {}
    for r in rows:
        by_combo.setdefault(r["combo_id"], {})[r["day"]] = r
    common = None
    for days in by_combo.values():
        ds = set(days)
        common = ds if common is None else common & ds
    common = sorted(common or [])
    out["combinations"] = len(by_combo)
    missing = [label for cid, label in current.items() if cid not in by_combo]
    if missing:
        out["warnings"].append(f"{len(missing)} combination(s) have no results and are not ranked: {', '.join(missing)}")
    if not common:
        out["message"] = "no day is finished for every combination yet"
        return out
    out["commonDays"] = [d.isoformat() for d in common]
    for cid, days in by_combo.items():
        ds = [days[d] for d in common]
        n = sum(r["n_trades"] for r in ds)
        wins = sum(r["wins"] for r in ds)
        net = sum(r["net"] for r in ds)
        out["rows"].append({
            "comboId": cid, "label": current[cid], "trades": n,
            "winRate": (wins / n) if n else None,
            "gross": sum(r["gross"] for r in ds), "fees": sum(r["fees"] for r in ds), "net": net,
            "netPerDay": net / len(common), "worstDay": min(r["net"] for r in ds),
            "positiveDays": sum(1 for r in ds if r["net"] > 0),
            "blocked": sum(r["no_price_passes"] for r in ds),
            "perDay": {d.isoformat(): days[d]["net"] for d in common},
        })
    out["rows"].sort(key=lambda x: x["net"], reverse=True)
    if err_rows:
        out["warnings"].append(f"{err_rows} (combination, day) result(s) had engine errors - check the sweep log")
    if any(r["blocked"] for r in out["rows"]):
        out["warnings"].append("blocked = engine passes where a signal had no recent real option price; a large number means "
                               "the combination asked for strikes the backend does not track, so its result is not trustworthy")
    if len(common) < 10:
        out["warnings"].append(f"only {len(common)} day(s): differences between combinations this small are noise, not evidence")
    return out


async def _read_workers(conn) -> List[Dict[str, Any]]:
    """Remote workers (Colab) that reported in the last 2 days; [] if the table does not exist yet."""
    import json
    try:
        rows = await conn.fetch("SELECT worker_id, data, extract(epoch FROM now() - updated_at) AS age_s FROM sweep_worker "
                                "WHERE updated_at > now() - interval '2 days' ORDER BY updated_at DESC LIMIT 20")
    except asyncpg.UndefinedTableError:
        return []
    out = []
    for r in rows:
        d = r["data"]
        if isinstance(d, str):
            d = json.loads(d)
        age = float(r["age_s"])
        out.append({"id": r["worker_id"], "state": d.get("state"), "detail": d.get("detail", ""), "day": d.get("day"),
                    "runsDone": d.get("runs_done", 0), "runsTotal": d.get("runs_total", 0), "lastError": d.get("last_error"),
                    "where": d.get("where", ""), "startedAt": d.get("started_at"), "ageSeconds": round(age),
                    "reporting": age <= STALE_AFTER_S})
    return out


@router.get("/api/replay/status")
async def replay_status() -> Dict[str, Any]:
    pool = _pool()
    empty: Dict[str, Any] = {"available": False, "reporting": False, "state": "no_status",
                             "message": "the replay container has not reported yet", "days": [], "totals": {"done": 0, "total": 0}, "workers": []}
    if pool is None:
        return empty
    try:
        async with pool.acquire() as conn:
            status = await _read_status(conn)
            current = await _current_combos(conn, status)
            version = await _engine_version(conn, status)
            done_rows = await conn.fetch(
                "SELECT day, count(*) AS n FROM sweep_day WHERE engine_version = $1 AND combo_id = ANY($2::text[]) GROUP BY day",
                version, list(current)) if version is not None and current else []
            workers = await _read_workers(conn)
    except asyncpg.UndefinedTableError:
        empty["message"] = "the replay tables do not exist yet (the replay container creates them on its first pass)"
        return empty
    data = (status or {}).get("data", {})
    total_combos = len(current)
    done_by_day = {r["day"].isoformat(): int(r["n"]) for r in done_rows}
    queued = list(data.get("queued_days") or [])
    cur_day = data.get("day")
    days = set(done_by_day) | set(queued) | ({cur_day} if cur_day else set())
    day_rows = []
    for d in sorted(days):
        n = done_by_day.get(d, 0)
        state = "finished" if total_combos and n >= total_combos else (
            "running" if d == cur_day and data.get("state") in ("running", "building_cache") else (
                "partial" if n else "waiting"))
        day_rows.append({"day": d, "done": n, "total": total_combos, "state": state})
    reporting = status is not None and status["age_s"] <= STALE_AFTER_S
    state = data.get("state") if reporting else ("not_reporting" if status is not None else "no_status")
    return {
        "available": status is not None, "reporting": reporting, "state": state,
        "detail": data.get("detail", "") if reporting else
                  ("the replay container has stopped reporting (last news %.0f min ago)" % (status["age_s"] / 60.0)
                   if status is not None else "the replay container has not reported yet"),
        "source": data.get("source"), "engineVersion": version, "comboSet": data.get("combo_set"),
        "day": cur_day if reporting else None,
        "runsDone": data.get("runs_done", 0), "runsTotal": data.get("runs_total", 0),
        "startedAt": data.get("started_at"), "updatedAt": status["updated_at"] if status else None,
        "ageSeconds": round(status["age_s"]) if status else None, "lastError": data.get("last_error"),
        "combinations": total_combos, "days": day_rows,
        "totals": {"done": sum(r["done"] for r in day_rows), "total": total_combos * len(day_rows)},
        "workers": workers,
    }


@router.get("/api/replay/results")
async def replay_results(since: Optional[str] = None) -> Dict[str, Any]:
    since_d = None
    if since:
        try:
            since_d = date.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=400, detail="since must be YYYY-MM-DD")
    pool = _pool()
    if pool is None:
        return {"rows": [], "commonDays": [], "warnings": [], "message": "no database"}
    try:
        async with pool.acquire() as conn:
            status = await _read_status(conn)
            current = await _current_combos(conn, status)
            version = await _engine_version(conn, status)
            rows = await conn.fetch(
                "SELECT combo_id, day, n_trades, wins, gross, fees, net, no_price_passes, n_errors FROM sweep_day "
                "WHERE engine_version = $1", version) if version is not None else []
    except asyncpg.UndefinedTableError:
        return {"rows": [], "commonDays": [], "warnings": [], "message": "the replay tables do not exist yet"}
    return rank([dict(r) for r in rows], current, since_d)


@router.get("/api/replay/trades")
async def replay_trades(combo_id: str, day: str) -> Dict[str, Any]:
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    if not combo_id or len(combo_id) > 64 or "\x00" in combo_id:
        raise HTTPException(status_code=400, detail="bad combo_id")
    pool = _pool()
    if pool is None:
        return {"trades": [], "truncated": False}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT idx, instrument, direction, strike, option_type, entry_time, exit_time, entry_premium, exit_premium, "
                "gross, fees, exit_reason, score FROM sweep_trade WHERE combo_id = $1 AND day = $2 ORDER BY idx LIMIT $3",
                combo_id, d, MAX_TRADES + 1)
    except asyncpg.UndefinedTableError:
        return {"trades": [], "truncated": False}
    trades = [{"instrument": r["instrument"], "direction": r["direction"], "strike": r["strike"], "optionType": r["option_type"],
               "entryTime": r["entry_time"], "exitTime": r["exit_time"], "entryPremium": r["entry_premium"],
               "exitPremium": r["exit_premium"], "gross": r["gross"], "fees": r["fees"], "net": (r["gross"] or 0) - (r["fees"] or 0),
               "exitReason": r["exit_reason"], "score": r["score"]} for r in rows[:MAX_TRADES]]
    return {"trades": trades, "truncated": len(rows) > MAX_TRADES}
