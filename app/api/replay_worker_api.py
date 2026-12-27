"""
Remote replay worker API (added 2026-12-27): lets a machine that is NOT this server (a Google Colab notebook) run replay
(combination, day) pairs and report back. The worker pulls the day's ticks from the public backend API itself; it never
touches a database. Everything here is plain SQL through the app's own pool.

Endpoints (all under /api/replay-worker/, header `Authorization: Bearer <REPLAY_WORKER_TOKEN>`):
  GET  ping                      token check + the engine version the server's replay uses
  GET  plan?day=YYYY-MM-DD       the sweep's current combinations (id, label, full params) and which ones are already finished
                                 for that day: this is what makes a restarted worker resume where it stopped
  GET  index-history?day=        the self-recorded index bars before that day (the engine needs them as warm-up; the worker
                                 has no database)
  POST result                    one finished (combination, day) run; stored exactly like the sweep stores it
  POST progress                  what the worker is doing now (shown on the /replay page)
  GET  bundle                    zip of the app's own `app/` python files (database default scrubbed), so the worker runs the
                                 SAME code and engine version as the server

Safety: no `REPLAY_WORKER_TOKEN` (or a short one) = every endpoint answers 404. The token is compared in constant time.
Inputs are validated (day format and range, ids must be registered, numbers finite, sizes bounded). The one exception to
"the live app imports nothing from app/replay": `app.replay.store` (standard-library only) is imported lazily inside the
handlers, so the rows written are the same ones the sweep writes; a failure there only affects these endpoints.
"""
from __future__ import annotations

import asyncio
import hmac
import io
import json
import math
import os
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from app.api import replay_api

IST = ZoneInfo("Asia/Kolkata")
MAX_BODY = 2_000_000
MAX_TRADES = 500
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_COMBO_ID_RE = re.compile(r"^[0-9a-f]{6,40}$")


async def _require_token(request: Request) -> None:
    token = os.environ.get("REPLAY_WORKER_TOKEN", "").strip()
    if len(token) < 24:                                   # fail closed: not configured = not there
        raise HTTPException(status_code=404, detail="Not Found")
    header = request.headers.get("authorization", "")
    given = header[7:].strip() if header[:7].lower() == "bearer " else ""
    if not hmac.compare_digest(given.encode("utf-8", "replace"), token.encode("utf-8")):
        await asyncio.sleep(1.0)                          # slows down guessing
        raise HTTPException(status_code=401, detail="bad token")


router = APIRouter(prefix="/api/replay-worker", dependencies=[Depends(_require_token)])
_schema_ready = False


def _pool():
    return replay_api._pool()


async def _conn_pool():
    pool = _pool()
    if pool is None:
        raise HTTPException(status_code=503, detail="database not ready")
    return pool


async def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    from app.replay import store                         # standard-library-only module: the table definitions
    await conn.execute(store.SCHEMA)
    _schema_ready = True


def _parse_day(day: str) -> date:
    try:
        d = date.fromisoformat(day)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    if d.weekday() >= 5 or d > datetime.now(IST).date() or d < date(2020, 1, 1):
        raise HTTPException(status_code=400, detail="day must be a past weekday")
    return d


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _num(v: Any, name: str, optional: bool = False) -> Optional[float]:
    if v is None and optional:
        return None
    if not _finite(v):
        raise HTTPException(status_code=400, detail=f"{name} must be a finite number")
    return float(v)


def _text(v: Any, name: str, limit: int = 60, optional: bool = False) -> Optional[str]:
    if v is None and optional:
        return None
    if not isinstance(v, str) or len(v) > limit or "\x00" in v:
        raise HTTPException(status_code=400, detail=f"{name} must be text of at most {limit} characters")
    return v


async def _body_json(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="body too large")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="body must be JSON")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return data


@router.get("/ping")
async def ping() -> Dict[str, Any]:
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        status = await replay_api._read_status(conn)
        version = await replay_api._engine_version(conn, status)
    return {"ok": True, "engineVersion": version, "serverTime": datetime.now(IST).isoformat(timespec="seconds")}


@router.get("/plan")
async def plan(day: str) -> Dict[str, Any]:
    d = _parse_day(day)
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        status = await replay_api._read_status(conn)
        data = (status or {}).get("data", {})
        listed = [c["id"] for c in (data.get("combos") or []) if c.get("id")]
        version = data.get("engine_version")
        if not listed or version is None:
            raise HTTPException(status_code=409, detail="the replay sweep has not published its combination list yet "
                                                        "(start or rebuild the sweep container first)")
        rows = await conn.fetch("SELECT combo_id, label, params FROM sweep_combo WHERE combo_id = ANY($1::text[])", listed)
        found = {r["combo_id"]: r for r in rows}
        done = await conn.fetch("SELECT combo_id FROM sweep_day WHERE day = $1 AND engine_version = $2", d, int(version))
    combos = []
    for cid in listed:                                   # the sweep's own order
        r = found.get(cid)
        if r is None:
            continue
        params = r["params"]
        if isinstance(params, str):
            params = json.loads(params)
        combos.append({"id": cid, "label": r["label"], "params": params})
    return {"day": d.isoformat(), "engineVersion": int(version), "comboSet": data.get("combo_set"),
            "combos": combos, "notRegistered": len(listed) - len(combos),
            "done": sorted(r["combo_id"] for r in done)}


@router.get("/index-history")
async def index_history(day: str, days: int = 14) -> Dict[str, Any]:
    d = _parse_day(day)
    days = max(1, min(days, 30))
    pool = await _conn_pool()
    from_iso = (d - timedelta(days=days)).isoformat()
    out: Dict[str, Any] = {}
    async with pool.acquire() as conn:
        for key, table in (("bn", "bn_index_bars"), ("nf", "nf_index_bars")):
            try:
                rows = await conn.fetch(
                    f"SELECT start_time, open, high, low, close, volume FROM {table} "
                    "WHERE start_time >= $1 AND start_time < $2 ORDER BY start_time", from_iso, d.isoformat())
            except asyncpg.UndefinedTableError:
                rows = []
            out[key] = [[r["start_time"], float(r["open"] or 0), float(r["high"] or 0), float(r["low"] or 0),
                         float(r["close"] or 0), float(r["volume"] or 0)] for r in rows]
    return out


@router.post("/result")
async def result(request: Request) -> Dict[str, Any]:
    body = await _body_json(request)
    cid = _text(body.get("combo_id"), "combo_id", 40)
    if not _COMBO_ID_RE.match(cid or ""):
        raise HTTPException(status_code=400, detail="bad combo_id")
    d = _parse_day(_text(body.get("day"), "day", 10) or "")
    version = body.get("engine_version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise HTTPException(status_code=400, detail="engine_version must be an integer")
    trades_in = body.get("trades")
    if not isinstance(trades_in, list) or len(trades_in) > MAX_TRADES:
        raise HTTPException(status_code=400, detail=f"trades must be a list of at most {MAX_TRADES}")
    trades: List[Dict[str, Any]] = []
    for i, t in enumerate(trades_in):
        if not isinstance(t, dict):
            raise HTTPException(status_code=400, detail="each trade must be an object")
        inst = _text(t.get("instrument"), "instrument", 20)
        if inst not in ("BANKNIFTY", "NIFTY50"):
            raise HTTPException(status_code=400, detail="instrument must be BANKNIFTY or NIFTY50")
        trades.append({
            "instrument": inst, "direction": _text(t.get("direction"), "direction", 10),
            "strike": _num(t.get("strike"), "strike", optional=True) or 0, "option_type": _text(t.get("option_type"), "option_type", 4, True),
            "entry_time": _text(str(t.get("entry_time")), "entry_time", 40), "exit_time": _text(str(t.get("exit_time")), "exit_time", 40),
            "entry_premium": _num(t.get("entry_premium"), "entry_premium", True), "exit_premium": _num(t.get("exit_premium"), "exit_premium", True),
            "gross": _num(t.get("gross"), "gross"), "fees": _num(t.get("fees"), "fees"), "net": _num(t.get("net"), "net"),
            "exit_reason": _text(t.get("exit_reason"), "exit_reason", 40, True), "score": _num(t.get("score"), "score", True),
        })
    base = body.get("base") or {}
    if not isinstance(base, dict) or len(json.dumps(base)) > 100_000:
        raise HTTPException(status_code=400, detail="base must be a small object")
    n_errors = body.get("n_errors", 0)
    if not isinstance(n_errors, int) or isinstance(n_errors, bool) or not 0 <= n_errors <= 100000:
        raise HTTPException(status_code=400, detail="n_errors must be a small integer")
    res = {
        "trades": trades, "engine_version": version, "wins": int(_num(body.get("wins"), "wins")),
        "gross": _num(body.get("gross"), "gross"), "fees": _num(body.get("fees"), "fees"), "net": _num(body.get("net"), "net"),
        "no_price_passes": int(_num(body.get("no_price_passes", 0), "no_price_passes")),
        "errors": ["worker"] * n_errors, "stats": {"wall_s": _num(body.get("run_s"), "run_s")},
    }
    pool = await _conn_pool()
    from app.replay import store
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        status = await replay_api._read_status(conn)
        server_version = await replay_api._engine_version(conn, status)
        if server_version is None or int(server_version) != version:
            raise HTTPException(status_code=409, detail=f"engine version mismatch (server {server_version}, worker {version})")
        known = await conn.fetchval("SELECT 1 FROM sweep_combo WHERE combo_id = $1", cid)
        if not known:
            raise HTTPException(status_code=400, detail="unknown combo_id (not registered by the sweep)")
        await store.save_result(conn, cid, d.isoformat(), res, base, True)
    return {"ok": True}


@router.post("/progress")
async def progress(request: Request) -> Dict[str, Any]:
    body = await _body_json(request)
    wid = _text(body.get("worker_id"), "worker_id", 64)
    if not _WORKER_ID_RE.match(wid or ""):
        raise HTTPException(status_code=400, detail="bad worker_id")
    day = _text(body.get("day"), "day", 10, True)
    if day is not None:
        try:
            date.fromisoformat(day)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad day")
    data = {
        "state": _text(body.get("state"), "state", 30), "detail": _text(body.get("detail", ""), "detail", 300),
        "day": day, "runs_done": int(_num(body.get("runs_done", 0), "runs_done")),
        "runs_total": int(_num(body.get("runs_total", 0), "runs_total")),
        "last_error": _text(body.get("last_error"), "last_error", 300, True),
        "started_at": _text(body.get("started_at"), "started_at", 40, True), "where": _text(body.get("where", ""), "where", 40),
    }
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        await conn.execute(
            "INSERT INTO sweep_worker (worker_id, data, updated_at) VALUES ($1, $2::jsonb, now()) "
            "ON CONFLICT (worker_id) DO UPDATE SET data = EXCLUDED.data, updated_at = now()", wid, json.dumps(data))
        await conn.execute("DELETE FROM sweep_worker WHERE updated_at < now() - interval '3 days'")
    return {"ok": True}


_SECRET_DSN = re.compile(r"postgres(?:ql)?://[^\"'\s]*")


def build_bundle() -> bytes:
    """Zip of the `app/` python files (no caches). Anything that looks like a database URL is replaced."""
    app_dir = Path(__file__).resolve().parents[1]
    root = app_dir.parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(app_dir.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            text = p.read_text(encoding="utf-8")
            text = _SECRET_DSN.sub("postgresql://localhost/unused", text)
            z.writestr(str(p.relative_to(root)), text)
        req = root / "requirements.txt"
        if req.is_file():
            z.write(req, "requirements.txt")
    return buf.getvalue()


@router.get("/bundle")
async def bundle() -> Response:
    data = await asyncio.get_running_loop().run_in_executor(None, build_bundle)
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=replay-app.zip", "Cache-Control": "no-store"})
