"""
Result storage for the sweep: three small tables in the `nifty` database, created by the sweep itself (the live app's own
schema code is not touched). Reads/writes only these tables.

  sweep_combo(combo_id PK, label, params JSONB, first_seen)
  sweep_day(combo_id, day, engine_version, n_trades, wins, gross, fees, net, bn_trades, bn_net, nf_trades, nf_net,
            no_price_passes, n_errors, run_s, base JSONB, created_at)            PK (combo_id, day)
  sweep_trade(combo_id, day, idx, instrument, direction, strike, option_type, entry_time, exit_time, entry_premium,
              exit_premium, gross, fees, exit_reason, score)                      PK (combo_id, day, idx)
  sweep_worker(worker_id PK, data JSONB, updated_at)   one row per REMOTE worker (Colab), written through /api/replay-worker/progress
  sweep_tape(day, bn_offset, nf_offset PK, tape_version, engine_version, meta, data BYTEA)   the recorded market tapes the GPU run
                                                 simulates over (app/replay/tape.py, written by app/replay/tapebuild.py)
  sweep_gpu_run(run_id PK, data JSONB), sweep_gpu_chunk(run_id, chunk PK, data JSONB)   one row per finished chunk of a GPU run
                                                 (top rows + per-dial-value statistics only, never one row per combination)
  sweep_status(id = 1, data JSONB, updated_at)   one row, written by the running sweep (state, current day, runs done) and
                                                 read by the app's /replay page; a heartbeat refreshes `updated_at`

`day` is the trading date. A (combo_id, day) row is replaced when the engine version changes.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Iterable, Set, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS sweep_combo (
    combo_id   TEXT PRIMARY KEY,
    label      TEXT NOT NULL,
    params     JSONB NOT NULL,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sweep_day (
    combo_id        TEXT NOT NULL REFERENCES sweep_combo(combo_id) ON DELETE CASCADE,
    day             DATE NOT NULL,
    engine_version  INT  NOT NULL,
    n_trades        INT  NOT NULL,
    wins            INT  NOT NULL,
    gross           DOUBLE PRECISION NOT NULL,
    fees            DOUBLE PRECISION NOT NULL,
    net             DOUBLE PRECISION NOT NULL,
    bn_trades       INT  NOT NULL,
    bn_net          DOUBLE PRECISION NOT NULL,
    nf_trades       INT  NOT NULL,
    nf_net          DOUBLE PRECISION NOT NULL,
    no_price_passes INT  NOT NULL DEFAULT 0,
    n_errors        INT  NOT NULL DEFAULT 0,
    run_s           DOUBLE PRECISION,
    base            JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (combo_id, day)
);
CREATE TABLE IF NOT EXISTS sweep_trade (
    combo_id      TEXT NOT NULL,
    day           DATE NOT NULL,
    idx           INT  NOT NULL,
    instrument    TEXT NOT NULL,
    direction     TEXT NOT NULL,
    strike        INT,
    option_type   TEXT,
    entry_time    TEXT,
    exit_time     TEXT,
    entry_premium DOUBLE PRECISION,
    exit_premium  DOUBLE PRECISION,
    gross         DOUBLE PRECISION,
    fees          DOUBLE PRECISION,
    exit_reason   TEXT,
    score         DOUBLE PRECISION,
    PRIMARY KEY (combo_id, day, idx),
    FOREIGN KEY (combo_id, day) REFERENCES sweep_day(combo_id, day) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS sweep_status (
    id         INT PRIMARY KEY CHECK (id = 1),
    data       JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sweep_worker (
    worker_id  TEXT PRIMARY KEY,
    data       JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sweep_tape (
    day            DATE NOT NULL,
    bn_offset      REAL NOT NULL,
    nf_offset      REAL NOT NULL,
    tape_version   INTEGER NOT NULL,
    engine_version INTEGER NOT NULL,
    meta           JSONB NOT NULL,
    data           BYTEA NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, bn_offset, nf_offset)
);
CREATE TABLE IF NOT EXISTS sweep_gpu_run (
    run_id     TEXT PRIMARY KEY,
    data       JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sweep_gpu_chunk (
    run_id     TEXT NOT NULL REFERENCES sweep_gpu_run(run_id) ON DELETE CASCADE,
    chunk      INTEGER NOT NULL,
    data       JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, chunk)
);
"""


async def connect(dsn: str):
    import asyncpg
    return await asyncpg.connect(dsn, timeout=15)


async def ensure_schema(conn) -> None:
    await conn.execute(SCHEMA)


async def register_combos(conn, combos: Iterable[Tuple[str, str, dict]]) -> None:
    """combos: (combo_id, label, full params). Label is refreshed, params are immutable per id."""
    for cid, label, params in combos:
        await conn.execute(
            "INSERT INTO sweep_combo (combo_id, label, params) VALUES ($1,$2,$3::jsonb) "
            "ON CONFLICT (combo_id) DO UPDATE SET label = EXCLUDED.label", cid, label, json.dumps(params, sort_keys=True))


async def done_pairs(conn, engine_version: int) -> Set[Tuple[str, str]]:
    rows = await conn.fetch("SELECT combo_id, day FROM sweep_day WHERE engine_version = $1", engine_version)
    return {(r["combo_id"], r["day"].isoformat()) for r in rows}


async def save_result(conn, combo_id: str, day: str, res: dict, base: dict, save_trades: bool = True) -> None:
    trades = res["trades"]
    bn = [t for t in trades if t["instrument"] == "BANKNIFTY"]
    nf = [t for t in trades if t["instrument"] == "NIFTY50"]
    d = date.fromisoformat(day)
    async with conn.transaction():
        await conn.execute("DELETE FROM sweep_day WHERE combo_id = $1 AND day = $2", combo_id, d)   # cascades the old trades
        await conn.execute(
            "INSERT INTO sweep_day (combo_id, day, engine_version, n_trades, wins, gross, fees, net, bn_trades, bn_net, "
            "nf_trades, nf_net, no_price_passes, n_errors, run_s, base) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16::jsonb)",
            combo_id, d, int(res["engine_version"]), len(trades), int(res["wins"]), float(res["gross"]), float(res["fees"]),
            float(res["net"]), len(bn), float(sum(t["net"] for t in bn)), len(nf), float(sum(t["net"] for t in nf)),
            int(res.get("no_price_passes", 0)), len(res.get("errors") or []), float(res["stats"]["wall_s"]),
            json.dumps(base, sort_keys=True))
        if save_trades and trades:
            await conn.executemany(
                "INSERT INTO sweep_trade (combo_id, day, idx, instrument, direction, strike, option_type, entry_time, exit_time, "
                "entry_premium, exit_premium, gross, fees, exit_reason, score) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)",
                [(combo_id, d, i, t["instrument"], t["direction"], int(t["strike"] or 0), t["option_type"], str(t["entry_time"]),
                  str(t["exit_time"]), t["entry_premium"], t["exit_premium"], t["gross"], t["fees"], t["exit_reason"], t["score"])
                 for i, t in enumerate(trades)])


async def set_status(conn, data: dict) -> None:
    """Replace the one status row (what the sweep is doing right now). Never raises into the caller's loop: the caller wraps it."""
    await conn.execute(
        "INSERT INTO sweep_status (id, data, updated_at) VALUES (1, $1::jsonb, now()) "
        "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, updated_at = now()", json.dumps(data, default=str))
