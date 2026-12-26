"""
Compare settings combinations over the days the sweep has finished.

  python -m app.replay.report            # all days, ranked by total net
  python -m app.replay.report 2026-12-01 # only days on/after this date

Only days that EVERY listed combination has a row for are counted (otherwise a combination that happened to be run on an
easy day would look better), so adding a new combination shows up here once it has caught up on the common days.
Reads only the sweep_* tables. Net = gross - modelled fees (same formula as the P&L report).
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import date


async def build(dsn: str, since: str | None) -> str:
    from app.replay import combos as combos_mod
    from app.replay import store
    from app.replay.engine import ENGINE_VERSION
    c = await store.connect(dsn)
    try:
        q = ("SELECT c.label, d.combo_id, d.day, d.n_trades, d.wins, d.gross, d.fees, d.net, d.no_price_passes, d.n_errors "
             "FROM sweep_day d JOIN sweep_combo c USING (combo_id) WHERE d.engine_version = $1")
        args = [ENGINE_VERSION]
        if since:
            q += " AND d.day >= $2"
            args.append(date.fromisoformat(since))
        rows = await c.fetch(q, *args)
        current = {combos_mod.combo_id(x): x["label"]
                   for x in combos_mod.COMBO_SETS[os.environ.get("SWEEP_COMBOS", "stage1")]}
        rows = [r for r in rows if r["combo_id"] in current]        # retired / test combinations are not ranked
        err_rows = sum(1 for r in rows if r["n_errors"] > 0)        # current combos and `since`; includes days not yet common
    finally:
        await c.close()
    if not rows:
        return "no finished sweep results yet"
    by_combo: dict = {}
    for r in rows:
        by_combo.setdefault(r["combo_id"], {"label": r["label"], "days": {}})["days"][r["day"]] = r
    common = None
    for v in by_combo.values():
        ds = set(v["days"])
        common = ds if common is None else common & ds
    common = sorted(common or [])
    if not common:
        return "no day is finished for every combination yet"
    out = [f"{len(by_combo)} combinations over {len(common)} common day(s): {common[0]} .. {common[-1]}", ""]
    out.append(f"{'combination':<22}{'trades':>7}{'win%':>6}{'gross':>10}{'fees':>9}{'net':>10}{'net/day':>9}{'worst day':>10}{'+days':>6}{'blocked':>8}")
    stats = []
    for cid, v in by_combo.items():
        ds = [v["days"][d] for d in common]
        n = sum(r["n_trades"] for r in ds)
        wins = sum(r["wins"] for r in ds)
        gross = sum(r["gross"] for r in ds)
        fees = sum(r["fees"] for r in ds)
        net = sum(r["net"] for r in ds)
        worst = min(r["net"] for r in ds)
        pos = sum(1 for r in ds if r["net"] > 0)
        blocked = sum(r["no_price_passes"] for r in ds)
        stats.append((net, v["label"], n, wins, gross, fees, worst, pos, blocked))
    for net, label, n, wins, gross, fees, worst, pos, blocked in sorted(stats, reverse=True):
        wr = f"{100.0 * wins / n:.0f}" if n else "-"
        out.append(f"{label:<22}{n:>7}{wr:>6}{gross:>10.0f}{fees:>9.0f}{net:>10.0f}{net / len(common):>9.0f}{worst:>10.0f}{pos:>6}{blocked:>8}")
    out.append("")
    missing = [label for cid, label in current.items() if cid not in by_combo]
    if missing:
        out.append(f"WARNING: {len(missing)} combination(s) have no results and are not ranked: {', '.join(missing)}")
    out.append("blocked = engine passes where a signal had no recent real option price (a large number means the combination "
               "asked for strikes the backend does not track - its result is not trustworthy)")
    if err_rows:
        out.append(f"WARNING: {err_rows} (combination, day) result(s) had engine errors (sweep_day.n_errors > 0) - check the sweep log")
    if len(common) < 10:
        out.append(f"only {len(common)} day(s): differences between combinations this small are noise, not evidence")
    return "\n".join(out)


def main(argv: list) -> int:
    print(asyncio.run(build(os.environ["POSTGRES_DSN"], argv[1] if len(argv) > 1 else None)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
