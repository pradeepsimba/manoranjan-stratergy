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
  GET  gpu/tapes?day= , gpu/tape?day=&bn=&nf=   the recorded market tapes of a day (built by app/replay/tapebuild.py)
  POST gpu/run , POST gpu/chunk , GET gpu/results , GET gpu/runs   a GPU run: register + resume, finished chunks, merged result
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


# ───────────────────────── GPU run (Colab notebook `colab/replay_gpu.ipynb`, added 2026-12-27) ─────────────────────────
# The notebook carries its own simulator; it only needs (1) the recorded market tapes of a day, built here by the real replay
# engine (app/replay/tapebuild.py -> table sweep_tape), and (2) a place to report progress and results. A run is identified by
# a hash of (days, seed, chunk size, combination table, tapes); chunk c of a run always contains the same combinations, so a
# restarted notebook asks `gpu/run` which chunks are done and continues. Only the best rows and per-dial-value statistics of
# each chunk are stored (never one row per combination).

MAX_GPU_CHUNKS = 2000                                   # a run of 2,000 chunks merges in well under a second
_RUN_ID_RE = re.compile(r"^[0-9a-f]{8,40}$")
_CHUNK_KEYS = {"fmt", "valid", "invalid", "with_trades", "profitable", "net_sum", "best", "top", "values", "hist",
               "wide_valid", "wide_with_trades", "wide_profitable"}


def _all_finite(x: Any, depth: int = 0) -> bool:
    if depth > 6:
        return False
    if isinstance(x, bool) or x is None or isinstance(x, str):
        return True
    if isinstance(x, (int, float)):
        return math.isfinite(x)
    if isinstance(x, list):
        return len(x) <= 5000 and all(_all_finite(v, depth + 1) for v in x)
    if isinstance(x, dict):
        return len(x) <= 50 and all(isinstance(k, str) and _all_finite(v, depth + 1) for k, v in x.items())
    return False


def _check_chunk(data: Any) -> None:
    if not isinstance(data, dict) or set(data) != _CHUNK_KEYS or not _all_finite(data):
        raise HTTPException(status_code=400, detail="bad chunk data")
    top = data["top"]
    if not isinstance(top, list) or len(top) > 1000:
        raise HTTPException(status_code=400, detail="bad top list")
    for r in top:
        if (not isinstance(r, dict) or not isinstance(r.get("picks"), list) or len(r["picks"]) > 64
                or not _finite(r.get("net")) or not _finite(r.get("gross")) or not isinstance(r.get("days"), list)):
            raise HTTPException(status_code=400, detail="bad top row")
    if data["fmt"] != 2:
        raise HTTPException(status_code=400, detail="unknown chunk format")
    for k in ("valid", "invalid", "with_trades", "profitable", "wide_valid", "wide_with_trades", "wide_profitable"):
        if not _finite(data[k]) or data[k] < 0:
            raise HTTPException(status_code=400, detail=f"bad {k}")
    if not isinstance(data["hist"], list) or not 1 <= len(data["hist"]) <= 512:
        raise HTTPException(status_code=400, detail="bad hist")
    vals = data["values"]
    if (not isinstance(vals, list) or not 1 <= len(vals) <= 64
            or any(not isinstance(v, list) or any(not isinstance(q, list) or len(q) != 4 for q in v) for v in vals)):
        raise HTTPException(status_code=400, detail="bad values")


@router.get("/gpu/tapes")
async def gpu_tapes(day: str) -> Dict[str, Any]:
    d = _parse_day(day)
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        rows = await conn.fetch(
            "SELECT bn_offset, nf_offset, tape_version, engine_version, length(data) AS bytes, meta->>'rows' AS rows "
            "FROM sweep_tape WHERE day = $1 ORDER BY bn_offset", d)
    return {"day": day, "tapes": [{"bn": float(r["bn_offset"]), "nf": float(r["nf_offset"]), "tape_version": r["tape_version"],
                                   "engine_version": r["engine_version"], "bytes": r["bytes"], "rows": int(r["rows"] or 0)} for r in rows]}


@router.get("/gpu/tape")
async def gpu_tape(day: str, bn: float, nf: float) -> Response:
    d = _parse_day(day)
    if not (_finite(bn) and _finite(nf)):
        raise HTTPException(status_code=400, detail="bn and nf must be finite numbers")
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        row = await conn.fetchrow(
            "SELECT data, tape_version, engine_version FROM sweep_tape WHERE day = $1 AND bn_offset = $2::real AND nf_offset = $3::real",
            d, float(bn), float(nf))
    if row is None:
        raise HTTPException(status_code=409, detail=f"no tape for {day} with ITM offsets {bn:g}/{nf:g}: build it on the server "
                                                    f"(python -m app.replay.tapebuild --day {day})")
    return Response(content=bytes(row["data"]), media_type="application/octet-stream",
                    headers={"X-Tape-Version": str(row["tape_version"]), "X-Engine-Version": str(row["engine_version"])})


@router.post("/gpu/run")
async def gpu_run(request: Request) -> Dict[str, Any]:
    body = await _body_json(request)
    rid = _text(body.get("run_id"), "run_id", 40)
    if not _RUN_ID_RE.match(rid or ""):
        raise HTTPException(status_code=400, detail="bad run_id")
    days = body.get("days")
    if not isinstance(days, list) or not 1 <= len(days) <= 10 or any(not isinstance(x, str) for x in days):
        raise HTTPException(status_code=400, detail="days must be 1 to 10 dates")
    for x in days:
        _parse_day(x)
    seed = int(_num(body.get("seed"), "seed"))
    chunk = int(_num(body.get("chunk"), "chunk"))
    total = int(_num(body.get("total_chunks"), "total_chunks"))
    if not (1000 <= chunk <= 4_000_000) or not (1 <= total <= MAX_GPU_CHUNKS) or abs(seed) > 2 ** 62:
        raise HTTPException(status_code=400, detail="chunk, total_chunks or seed out of range")
    data = {"days": sorted(days), "seed": seed, "chunk": chunk, "total_chunks": total,
            "spec_hash": _text(body.get("spec_hash"), "spec_hash", 20), "dials": body.get("dials") if _all_finite(body.get("dials")) else None,
            "created": datetime.now(IST).isoformat(timespec="seconds")}
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        await conn.execute(
            "INSERT INTO sweep_gpu_run (run_id, data, updated_at) VALUES ($1, $2::jsonb, now()) "
            "ON CONFLICT (run_id) DO UPDATE SET data = sweep_gpu_run.data || jsonb_build_object('total_chunks', $3::int), updated_at = now()",
            rid, json.dumps(data), total)
        done = [r["chunk"] for r in await conn.fetch("SELECT chunk FROM sweep_gpu_chunk WHERE run_id = $1 ORDER BY chunk", rid)]
    return {"ok": True, "done": done}


@router.post("/gpu/chunk")
async def gpu_chunk(request: Request) -> Dict[str, Any]:
    body = await _body_json(request)
    rid = _text(body.get("run_id"), "run_id", 40)
    if not _RUN_ID_RE.match(rid or ""):
        raise HTTPException(status_code=400, detail="bad run_id")
    c = int(_num(body.get("chunk"), "chunk"))
    _check_chunk(body.get("data"))
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        run = await conn.fetchrow("SELECT data FROM sweep_gpu_run WHERE run_id = $1", rid)
        if run is None:
            raise HTTPException(status_code=409, detail="unknown run: register it with POST gpu/run first")
        total = int(json.loads(run["data"]).get("total_chunks", 0)) if isinstance(run["data"], str) else int(run["data"].get("total_chunks", 0))
        if not 0 <= c < max(total, 1):
            raise HTTPException(status_code=400, detail="chunk number outside the run")
        await conn.execute(
            "INSERT INTO sweep_gpu_chunk (run_id, chunk, data, updated_at) VALUES ($1, $2, $3::jsonb, now()) "
            "ON CONFLICT (run_id, chunk) DO UPDATE SET data = EXCLUDED.data, updated_at = now()", rid, c, json.dumps(body["data"]))
        await conn.execute("UPDATE sweep_gpu_run SET updated_at = now() WHERE run_id = $1", rid)
    return {"ok": True}


@router.get("/gpu/results")
async def gpu_results(run_id: str, top: int = 50) -> Dict[str, Any]:
    if not _RUN_ID_RE.match(run_id or ""):
        raise HTTPException(status_code=400, detail="bad run_id")
    top = max(1, min(500, top))
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        run = await conn.fetchrow("SELECT data FROM sweep_gpu_run WHERE run_id = $1", run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="unknown run")
        rows = await conn.fetch("SELECT data FROM sweep_gpu_chunk WHERE run_id = $1 ORDER BY chunk", run_id)
    # decoding and merging up to a few hundred chunks is CPU work: not on the event loop that runs the trading engine
    info, merged = await asyncio.to_thread(_merge_run, run["data"], [r["data"] for r in rows], top)
    return {"run_id": run_id, "run": info, "chunks_done": len(rows), "chunks_total": info.get("total_chunks"), "merged": merged}


def _merge_run(run_data: Any, chunk_data: List[Any], top: int):
    from app.replay import gpumerge                       # standard-library-only module
    dec = lambda v: json.loads(v) if isinstance(v, str) else v            # noqa: E731  (asyncpg returns jsonb as text)
    return dec(run_data), gpumerge.merge_chunks([dec(x) for x in chunk_data], top)


@router.get("/gpu/runs")
async def gpu_runs() -> Dict[str, Any]:
    pool = await _conn_pool()
    async with pool.acquire() as conn:
        await _ensure_schema(conn)
        rows = await conn.fetch(
            "SELECT r.run_id, r.data, r.updated_at, (SELECT count(*) FROM sweep_gpu_chunk c WHERE c.run_id = r.run_id) AS done "
            "FROM sweep_gpu_run r ORDER BY r.updated_at DESC LIMIT 20")
    out = []
    for r in rows:
        d = json.loads(r["data"]) if isinstance(r["data"], str) else r["data"]
        out.append({"run_id": r["run_id"], "days": d.get("days"), "seed": d.get("seed"), "chunk": d.get("chunk"),
                    "chunks_total": d.get("total_chunks"), "chunks_done": r["done"], "updated_at": r["updated_at"].isoformat()})
    return {"runs": out}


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
