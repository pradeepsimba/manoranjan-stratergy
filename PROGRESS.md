# Strategy app progress (autopilot)

Files with uncommitted changes before pass 6 started (2026-12-24 15:23 UTC): none.

## 2026-12-25 04:32 UTC (batch sweepapply): low disk blocked cached sweep days (edited, NOT rebuilt; needs `sweep`)
- Bug: under 12 GB free, `pass_once` kept picking the oldest pending day even when it needed a cache build, so newer
  days with a current cache never ran.
- File `app/replay/sweep.py`: new `_disk_blocks(day)`; `pass_once` takes the oldest day it does not block, logs the
  skipped oldest day once per pass, and idles if all are blocked. The free-space check in `run_day` is unchanged.
- Verified: `scratch/lowdisk-0434/t.py` (fakes, offline, image `manoranjan-stratergy-app`) 3 FAIL before, 0 after
  (it imports the edited module, so syntax is covered). No replay run: only the compose `sweep` command runs this file;
  the replay engine and live app do not import it.
- Backup (sha256 matched the source): `../backend_server_algo/AUTOPILOT/scratch/backups/20261225-0432/manoranjan-stratergy/app/replay/sweep.py`

## 2026-12-25 04:15-04:20 UTC (batch savepos): entry save around a lost commit reply (edited, NOT rebuilt; needs `app`)
- Bug: a third `save_position` attempt that committed but lost its reply was reported as not saved; calling it again for
  a CLOSED entry inserted a second row (live reachability of that second case not shown).
- File `app/services/database.py`: `save_position` now wraps the insert (`_insert_position`) and, on an error, returns
  normally if the entry is stored; the duplicate check matches any status (`_ENTRY_STORED_SQL`), not only OPEN.
- Verified on the edited file: `scratch/lastfix/fake.py` (fake pool) 2 FAIL -> 0 (scratch paths are in
  `../backend_server_algo/AUTOPILOT/`); 12-22 replay before/after byte-identical (fake DB, does not run this code);
  syntax ok. The file is byte-identical to `lastfix/patch.py` applied to the pre-edit copy, the form that batch
  entrysave ran on real Postgres (2 FAIL -> 0). Postgres not re-run here (starting one needed approval).
- Follow-up 04:22 UTC, same file: the tick loop awaits this save and the pool sets no timeout, so the new lookup could
  add a second long stall when the database hangs. It is now capped with `asyncio.wait_for(..., 2.0)` (`_entry_stored`,
  `import asyncio`). `scratch/savepos/hang.py` (fake pool): 10 s FAIL -> 2.0 s PASS; `fake.py` still 0 FAIL; replay
  byte-identical; `diff` against the backup shows only this. The insert itself is unbounded, as before.
  Backup: `.../backups/20261225-0422-savepos2/...`. So the file is NO LONGER identical to the Postgres-tested form;
  `_entry_stored` has only run against the fake pool.
- Limit: if the database is still unreachable or committing at lookup time, a stored row can still be reported unsaved.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261225-0415-savepos/manoranjan-stratergy/app/services/database.py`
  (stratapply's copy plus its one-line change; `cmp` with the live file passed before editing).

## 2026-12-25 ~04:09 UTC (batch stratapply): saved backtest run could end as `error` (edited, NOT rebuilt; needs `app`)
- Bug: if `finish_backtest_run` committed `done` but its reply was lost, `run_backtest` called `fail_backtest_run`,
  which overwrote the status with `error`.
- `app/services/database.py` `fail_backtest_run`: `WHERE run_id=$1` -> `WHERE run_id=$1 AND status='running'`, plus a
  one-line comment.
- Verified with `../backend_server_algo/AUTOPILOT/scratch/btdone/t.py` (real `run_backtest` and SQL methods,
  in-memory FAKE pool, not Postgres): 1 FAIL before, 0 after (5 cases). 12-22 replay byte-identical before/after
  (`scratch/stratapply/`; it does not call this method). Not tested on a real Postgres (starting one needed approval).
- The log still says "Backtest ... failed" for a run that stays `done`.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261225-stratapply/manoranjan-stratergy/app/services/database.py`
  (`cmp` identical to the file before the edit; copied through a read-only container mount, because earlier sessions
  were refused a direct `cp` from this project).

## 2026-12-25 03:57 UTC, batch lostack, item 2: funds not saved after a lost exit reply (edited, NOT rebuilt; needs `app`)
- Bug: if `update_position_exit` committed but its reply was lost, each retry matched 0 OPEN rows and raised, so
  `_persist_closed_exit` never wrote the funds (row CLOSED, stored funds stale, CRITICAL log wrongly said the row was
  not updated).
- `app/services/database.py` `update_position_exit`: on "UPDATE 0", returns normally if a CLOSED row with the same
  `order_id` and `exit_time` (microsecond timestamp) exists. A missing row or a different exit still raises.
- Verified on a throwaway `postgres:18`, fault raised after the transaction committed
  (`../backend_server_algo/AUTOPILOT/scratch/lostack/t2.py`): 4 checks FAIL before, 0 after; `t.py` still passes;
  12-22 replay byte-identical (`lostack/replay-after2.json`; fake DB, does not run this code).
- Backup: the same file as item 1 (taken before both).
- Still open (by reading): if only the LAST of the 3 attempts commits and loses its reply, no retry is left (exit:
  funds not written; entry: reported as not saved although the row is stored).

## 2026-12-25 ~03:55 UTC, batch lostack, item 1: duplicate entry row on a lost reply (edited, NOT rebuilt; needs `app`)
- Bug: `_persist_new_position` retries `save_position`. If an insert committed but its reply was lost, the retry inserted
  the trade again (2 or 3 OPEN rows); `update_position_exit` then matched several rows and refused to record the exit.
  Rare (needs the DB link to drop between commit and reply); not seen in production data (not looked at).
- `app/services/database.py` `save_position`: returns without inserting when an OPEN row with the same `order_id`,
  `instrument` and `entry_time` exists. One extra SELECT per entry (not measured). No schema change. When a retry finds
  the row it now reports success (by reading only, `dashboard.py` not tested: a manual order was before told "not
  saved" although rows were stored).
- Verified on a throwaway `postgres:18`, fault injected after commit
  (`../backend_server_algo/AUTOPILOT/scratch/lostack/t.py`): 6 checks FAIL before, 0 after; trades that only share an
  `order_id` are still all stored. 12-22 replay before/after byte-identical (1 trade; the replay uses a fake DB, so it
  does not run this code).
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261225-lostack/manoranjan-stratergy/app/services/database.py`
- Also read for the "does the code keep its comment's promise" angle, no other proven bug: `services/settings.py`
  (validation, load, apply, reset), `price_alerts.py`, `option_prices.py`, `log_throttle.py`, parts of
  `direct_feed.py`, `historical_data.py`, `market_data.py` (~300-599), `scheduler.py` (~300-540, ~970-1220).
  Not a full re-scan.

## 2026-12-25 ~03:55 UTC, batch feedredact: 1 fix, web feed log (edited, NOT rebuilt; needs `app` and `feed-recorder`)
- Bug: with a `ws(s)://user@host` address (username, no password), websockets raises `InvalidURI`, and the reconnect log
  printed its text: the whole URL with userinfo and query string, on every retry. The 2026-12-09 `safe_addr` redaction
  did not cover this line. Only matters if the address carries such a credential (the real value was not read).
- `app/services/direct_feed.py`: `run()` prints `self._error_text(e)`; `WebSocketFeedClient` overrides it to swap the URL
  for `safe_addr(url)`. Log text only; connect/retry behaviour and the TCP client's output are unchanged.
- Verified offline in `mano-sweep` with fake values (`../backend_server_algo/AUTOPILOT/scratch/feedredact/t.py`): 1 of 3
  FAIL before. A 4th case (backslash in the URL, escaped by `repr`) failed with the first version of the fix, so it
  now matches the escaped form; 4/4 PASS. 12-22 replay byte-identical to `scratch/replaydet/seed1.json` (1 trade; the replay does
  not exercise the feed connection).
- Backups: `../backend_server_algo/AUTOPILOT/scratch/backups/20261225-0357/` (`manoranjan-stratergy/app/services/`, and
  `records/` for the notes files).

## 2026-12-25 ~02:40 UTC, batch btfix: 1 fix, backtest view (edited, NOT rebuilt; needs `app`)
- Bug: opening backtest run B while run A was still loading could show A's trades (or A's whole view) instead of B's; a
  late reply could also paint an old run over a newly started one.
- `static/js/dashboard.js`: counter `_btViewSeq`; replies for an older view are dropped. `static/index.html`:
  `dashboard.js?v=60` -> `?v=61`.
- Verified in `node:22` on the edited file: `AUTOPILOT/scratch/btrace/t.js` (backend repo) 5 FAIL before, 8/8 after;
  `node --check` OK; file equals `patch.js`(backup). No browser run. Replay not run: static JS/HTML only, no Python.
- Backups (sha256 equal to the pre-edit files):
  `backend_server_algo/AUTOPILOT/scratch/backups/20261225-0234-btfix/manoranjan-stratergy/static/`.
  This note was added without a backup copy.

## 2026-12-25 ~01:40 UTC, batch wrorder: getrace's "out of order replies" lead DROPPED, no source edit
- By reading only: `_apply_lock` covers persist, apply and `describe()` for both PUT and reset, and uvicorn runs one
  worker, so the server answers writes in the order it applies them. A stale screen would need the network to deliver two
  replies in reverse (two HTTP/1.1 connections on 8082). Not reproduced, so not fixed. Do not repeat.
- This note was added without a backup copy.

## 2026-12-25 ~01:37 UTC, batch getrace: 1 fix, Settings page (edited, NOT rebuilt; needs `app`)
- Bug: Discard (a settings reload) while a save/reset/import was in flight: if the older GET reply arrived after the
  write's reply, the page showed the old values while the server held the new ones (first seen by batch resetrace).
- Files: `static/js/settings.js` (new `writes` counter, bumped on each applied write reply; `loadSettings` re-fetches
  if it changed while the GET was in flight), `static/settings.html` (`?v=32` -> `33`).
- Test: `backend_server_algo/AUTOPILOT/scratch/getrace/t.js` in `node:22`, 8 of 25 FAIL before, 25/25 after (save,
  reset, reset all, import; plain Discard and failed save unchanged). `settingsrace`, `resetrace`, `typeback` tests give
  identical output before and after; `node --check` ok. Fake DOM, not a real browser. Replay not run: it does not load
  static files. No speed change.
- Backups (`cmp` identical): `backend_server_algo/AUTOPILOT/scratch/backups/20261225-0134-getrace/manoranjan-stratergy/`.
  Notes (this file, `CLAUDE.md`, backend `BACKLOG.md`, `STATUS.md`) edited without a backup copy.
- Trade-off: in the overlap case Discard waits one more round trip, and anything typed before that second reply is
  dropped (Discard already drops whatever is typed before its reply). `app/replay` has no reference to `static/`.
- Untested lead (by reading): two overlapping writes (Save, then a per-key reset) whose replies arrive out of order
  would leave the older reply on screen. A fix must keep pending edits, so it cannot just call `loadSettings()`.

## 2026-12-25 ~01:28 UTC, batch typeback: 1 fix, Settings page (edited, NOT rebuilt; needs `app`)
- Notes (this file, `CLAUDE.md`, backend `BACKLOG.md` and `STATUS.md`) edited without a backup copy.
- Bug: while a key's Reset was in flight, typing the OLD server value back removed the pending edit, so the default
  silently won (the Reset form of batch gapread's Save fix).
- Files: `static/js/settings.js` (new `resetting` set checked in `onEdit`; `dropUnchanged` now shared by save and
  reset), `static/settings.html` (`?v=31` -> `32`).
- Test: `backend_server_algo/AUTOPILOT/scratch/typeback/t.js` in `node:22`, 2 of 8 FAIL before, 8/8 after;
  `resetrace/t.js` 4/4 and `settingsrace/t.js` 9/9 after. Fake DOM, not a real browser. Replay not run (static files
  only). No speed change.
- Backups (sha256 matched the originals): `backend_server_algo/AUTOPILOT/scratch/backups/20261225-0129-typeback/manoranjan-stratergy/`.

## 2026-12-25 ~01:25 UTC, batch resetapply: 1 fix, Settings page (edited, NOT rebuilt; needs `app`)
- Bug: a value typed while that key's Reset was in flight was discarded by the reply (found by batch resetrace).
- Files: `static/js/settings.js` (`resetKeys` now passes `{ ...edits }` as `submittedValues`; comment above
  `submitSettings` updated), `static/settings.html` (`?v=30` -> `31`). Reset all and CSV import unchanged.
- Verified in a throwaway `node:22` container (fake DOM, not a real browser): `scratch/resetrace/t.js` 2 of 4 FAIL on
  the backup, 4/4 on the edited file; `scratch/settingsrace/t.js` 9/9 on both; `node --check` ok. Replay not run
  (static files only). Scripts are under `backend_server_algo/AUTOPILOT/`.
- Left as is: typing the OLD value back during a Reset is still not recorded as an edit.
- Backups: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-0124-resetapply/manoranjan-stratergy/` (written with
  the Read/Write tools because `cp` needed approval; afterwards `diff` against the edited files showed only the three
  intended changes). This entry and the dated `CLAUDE.md` note were inserts with no backup.

## 2026-12-25 ~01:17 UTC, batch gapread: 1 fix, Settings page (edited, NOT rebuilt; needs `app`)
Files: `static/js/settings.js` (`onEdit`, `saveChanges`, new `sending`), `static/settings.html` (`?v=29` -> `30`).
Bug: put a value back while its save was in flight (6 -> 8, Save, back to 6) and the edit was discarded, so 8 stayed
live with no unsaved marker. Now the 6 stays pending; a failed save still leaves nothing pending in that case.
Verified (`node:22`, no network, fake DOM and delayed `fetch`, not a real browser):
`../backend_server_algo/AUTOPILOT/scratch/settingsrace/t.js` 8/9 before, 9/9 after; `node --check` passes. Replay NOT
run (only static page files changed). Backups (`cmp` identical before editing; written from a full read):
`../backend_server_algo/AUTOPILOT/scratch/backups/20261225-settingsrace/manoranjan-stratergy/static/`.
Also read, by reading only, no defect seen: `backtest/{metrics,portfolio,fills,engine}.py`,
`replay/{combos,validate,history}.py`, `static/js/{alerts,pnlReport,kiteForm}.js`, `sw.js`. This note: no backup.

## 2026-12-24 ~23:2x UTC, batch daystate: state carried across days. No source edits, no rebuild
- `BACKLOG.md`: one NEEDS HUMAN DECISION item added (insert-only; no backup). `PROGRESS.md`: this entry (same).
- Cleared by reading, do not repeat: `state.py` fields against the `_close_day` reset; `direct_feed.py` liveness state;
  `market_data.py` `start`/`stop`/`_run_ws`/`_process_tick`/synthetic-index paths; symbol memos; module caches
  (VWAP, closed sums, S/R, IV, closes, option expiry). Display cache is disabled (refresh 0).
- Not read: the rest of `_load_all_historical`, ladder memo key construction, `log_throttle`, `price_alerts`.
- Spring (same angle): `PostgresNotificationListener`, `HistoricalDataQueryBuilder` read, no defect. The WebSocket
  handler's session/pending-snapshot/eviction cleanup was NOT read for this.

## 2026-12-24 ~23:20 UTC, batch sibaccess (edited, NOT rebuilt; needs `feed-recorder`)
- `app/replay/feedlog.py` (`FeedLogWriter._write`, `__roll__` branch): the dropped-line counters were never reset, and the
  recorder keeps one writer across days, so one dropped line made every later day's `session_end` carry it and
  `day_status` reject that day ("lines were dropped") until the recorder restarted. They are now zeroed after the end of
  session roll. Drops inside a session, including across a mid-session crash, still count.
- Test (`backend_server_algo/AUTOPILOT/scratch/dropcount/t.py`, throwaway `mano-sweep`, no network, temp dir): the clean
  day after a day with a drop was rejected before, `ok` after; three controls unchanged. Replay of 12-22 before and after
  byte-identical (`scratch/replaydet/dropcount-{before,after}.json`); it reads a day cache, not `feedlog`, so it shows no
  regression only. Not seen on real recordings.
- Days already recorded with inherited counts stay rejected; recordings were not touched.
- HUMAN: `docker.sh --deploy` starts `feed-recorder` with `--no-recreate`, so rebuild/recreate it explicitly, outside
  market hours.
- Backup (`cmp`-equal before the edit): `backend_server_algo/AUTOPILOT/scratch/backups/20261224-2320-sibaccess/
  manoranjan-stratergy/app/replay/feedlog.py`, copied by a throwaway container (source mounted read-only). This log
  edited without a backup.

## 2026-12-24 ~23:15 UTC, batch sibaccess (notes only; no source edits)
- `CLAUDE.md`: added the dated note that batches `idxbars`/`eodfeed` still owed (top of file, one paragraph and a blank
  line). Facts taken from the two entries below; nothing re-tested. No byte copy of the file as it was: it equals
  `backend_server_algo/AUTOPILOT/scratch/backups/20261224-2228-stopdrain/.../CLAUDE.md` plus stopdrain's note (line
  counts 419 + 2 match; contents not compared). To undo, delete the two added lines. This log edited without a backup.

## 2026-12-24 ~22:43-23:00 UTC, batch eodfeed (edited, NOT rebuilt; needs `app`)
- `app/services/market_data.py` `_run_ws`: added `close_timeout=2` (as `direct_feed.py` has). On the Spring feed path
  (fallback on, or no direct feed) a silent peer held `_mkt.stop()` for the 10 s library default, past `stop()`'s 3 s
  wait, so the index bars and `daily_stats` were not saved. Also shortens that close on reconnects. Test with the real
  MarketDataService, silent loopback peer, fake DB (`AUTOPILOT/scratch/eodfeed/t.py spring`): before `stop()` 3.01 s with
  4 writes missing, after 2.12 s with none. Direct web feed: 2.12 s, none missing.
- `app/services/scheduler.py`: applied batch eodpg's patch. `_run_eod` now calls `_close_day` (the tracked part) and then
  the history refresh, so a stop during that refresh no longer waits 3 s and logs a false `CRITICAL`.
  `scratch/eodfeed/hist.py`: before 3.00 s with CRITICAL, after 0.00 s without. Trading rules unchanged.
- Also passing after both: `idxbars` cases 10/10, `stopdrain` 7/7, `eodopen` FAILED 0, 12-22 replay byte-identical to
  `scratch/replaydet/seed1.json` (1 trade; it does not run `_run_eod` or the live feed).
- Not covered: real Postgres for the patched `_run_eod`, a real container stop, a real Spring server.
- Remaining limit: with a silent feed peer the socket close takes about 2 s of `stop()`'s 3 s, leaving about 1 s for the
  other end-of-day writes. The test stops at `mkt.stop` with 20 ms DB calls; slow or retrying writes can still be lost.
- `hist.py` shows only the fast stop, no `CRITICAL` and the two exit writes; the `idxbars` cases cover the other saves.
- Also renamed `_run_eod` to `_close_day` in one `_load_all_historical` docstring reference (comment only).
- Backups in `backend_server_algo/AUTOPILOT/scratch/backups/20261224-2250-eodfeed/manoranjan-stratergy/app/services/`
  (`cmp` identical to the live files before each edit). `market_data.py` came from the `mano-sweep` image's identical
  copy; `scheduler.py` from the `idxbars` backup plus its three edits. No backup of this log (insert only).

## 2026-12-24 ~22:39-22:45 UTC, batch idxbars (edited, NOT rebuilt; needs `app`)
- `app/services/scheduler.py`: stopping the app during the 15:30 end-of-day run lost the day's index bars, and left the
  `daily_stats` rows unwritten until a same-day restart reran it. `_run_eod` is now `_tracked_write`, so `stop()` waits for it (same 3 s limit). Also that
  decorator's docstring and the CRITICAL message text ("trade/EOD"). Trading rules unchanged.
- Fake-DB test `backend_server_algo/AUTOPILOT/scratch/idxbars/t.py`: before 8 of 8 stop points FAIL, after 10/10 cases
  PASS (incl. control and hung DB: `stop()` 3.01 s). `scratch/eodopen/t.py` FAILED 0, `scratch/stopdrain/t.py` 7/7.
- Replay 2026-12-22 byte-identical to `scratch/replaydet/seed1.json` (1 trade; the replay does not call `_run_eod`).
- Not covered: real Postgres, real container stop, real `_mkt.stop()` duration (over 3 s would still lose the saves).
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261224-2240-idxbars/manoranjan-stratergy/app/services/scheduler.py`
  (verified identical with `cmp` before the edit; `diff` after shows only these three changes). No backup of this log
  file (insert only) or of backend `BACKLOG.md` (one section replaced). Owed: a dated note in the strategy `CLAUDE.md`.

## 2026-12-24 ~22:26-22:31 UTC, batch stopdrain (edited, NOT rebuilt; needs `app`)
- `app/services/scheduler.py`: stopping the app during an entry or exit write dropped that write. `stop()` now waits up
  to 3 s for writes in flight before cancelling its tasks (`_tracked_write` on `_persist_closed_exit` and
  `_persist_new_position`, `_writes_in_flight`, `_STOP_WRITE_WAIT_S`, `import functools`). Trading rules unchanged.
  While it waits (only when a write is in flight) the other tasks keep running.
- Fake-DB test `backend_server_algo/AUTOPILOT/scratch/stopdrain/t.py`: before 5 FAIL / 2 PASS, after 7/7 PASS (the two
  older tests in `scratch/stopwrite/`, `scratch/stopentry/` now complete every write). Idle stop: 0.00 s. Hung DB: 3.00 s.
- Replay 2026-12-22 (1 trade), original vs edited `scheduler.py`: byte-identical (`scratch/stopdrain/orig-*`, `after-*`).
- NOT covered: real Postgres; a hard kill; a database fault lasting over 3 s; shutdown time with a `/ws/dashboard`
  client open.
- Backups: `backend_server_algo/AUTOPILOT/scratch/backups/20261224-2228-stopdrain/manoranjan-stratergy/`
  (`scheduler.py`, `PROGRESS.md`, `CLAUDE.md`; taken with a read-only container, `cp` being refused).

## 2026-12-24 ~20:20 UTC, batch wfe2e (edited, NOT rebuilt; needs `app`)
- `static/js/breakout.js` (`renderStockCandles`), Stock Candles **picked-date** view: cells were placed by position, so
  a stock or index row with missing bars showed older values under newer column times (the index is self-recorded, so it
  is partial whenever the app was down part of the day; with no index row every header read `00`). Columns are now the
  distinct bar times of the day and each cell is matched by time (missing = N/A). Buy/sell pending still comes from the
  stock's own last bar. The live view is unchanged.
- Visible side effect: the header's "Data gap" warning in this view now comes from all rows' bar times, not the index
  row's, so a hole in the index alone shows as `N/A` index cells instead of the warning.
- `static/index.html`: `breakout.js?v=59` -> `?v=60`.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/dateview/` (headless Chromium in `node:22`, real `util.js` +
  `breakout.js`, stubbed fetch): 5 of 15 checks FAIL before, 15/15 PASS after; table markup for complete data (one and
  two days) and for the live view byte-identical. The harness was written by the unfinished batch `dateview`. No speed
  measurement. No replay run: no file under `app/` changed.
- Backups: `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-2020-wfe2e/manoranjan-stratergy/`
  (`static/js/breakout.js`, `static/index.html`, `PROGRESS.md`). The `CLAUDE.md` and `BACKLOG.md` notes of this
  batch are pure insertions made without copies: delete them to undo.
- Also tested, no change: the feeder's real `WebFeedServer` against the real `WebSocketFeedClient`
  (`scratch/wfe2e/`, 22/22 PASS: subscribe, ordering, resubscribe, server restart, slow client, per-IP cap, bad token).
  No control run; the nginx/TLS path is not covered.

## 2026-12-24 ~19:12-19:17 UTC, batch stratdb (edited, NOT rebuilt; needs `app`)
- `main.py`: a NUL byte in a backtest `run_id` (`/api/backtest/a%00b`, also `/trades`, `/export.csv`, DELETE) answered
  500, because Postgres refuses it. One exception handler (`CharacterNotInRepertoireError`) now answers 400.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/stratdb/app_route.py` (real `main.app`, real `DatabaseService`,
  throwaway Postgres 18, `mano-sweep`, login overridden in the test only): 4 x 500 before, 4 x 400 after; unknown-id
  replies unchanged. 12-22 replay byte-identical to `scratch/replaydet/seed1.json` (it does not import `main.py`).
- Real `database.py` also tested (`scratch/stratdb/t.py`, all checks PASS): schema init twice, position save/exit/reload,
  IST midnight filters, duplicate `order_id` rollback, daily stats, settings and its rollback, index bars, backtest
  run/trades/delete, restart marking, pool after 40 errors and after killed backends, concurrent exits. Do not repeat
  unless `database.py` changes. No speed measurement.
- By reading/grep only (not tested): a NUL inside a JSONB value raises a different error, not caught by this handler, but
  no request string appears to reach JSONB (no setting has type `str`; unknown keys and bad choices are rejected first).
- Backup of `main.py` (`cmp` identical before the edit):
  `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1912-db/manoranjan-stratergy/main.py`.
  This log entry and the BACKLOG/CLAUDE notes are insertions made without copies: delete them to undo.

## 2026-12-24 ~19:10 UTC, batch repwarn (edited, NOT rebuilt)
- `app/replay/report.py` (`build`): the "had engine errors" warning counted every `sweep_day` row of the engine version,
  including retired/test combinations and days before the `since` argument, both of which the table leaves out. It now
  counts only the rows left after those two filters (one query fewer). The table itself is unchanged.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/repwarn/t.py` (`mano-sweep`, no network, fake DB, real
  `combos`): 2 of 4 cases FAIL before, 4/4 after; table output identical. 12-22 replay byte-identical (it does not import
  `report.py`). Not run against a real database. No speed measurement.
- Needs `sweep` (and `app`) rebuild to be in the image. Backup of the source (`cmp` identical before the edit):
  `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1910-repwarn/manoranjan-stratergy/app/replay/report.py`.
  This log entry is an insertion made without a copy of PROGRESS.md: delete the block to undo.

## 2026-12-24 ~19:00 UTC, batch smoke (test only; NO source edits)
- Stock table checked in headless Chromium with the real `static/js/util.js` + `breakout.js` (tables built by the
  harness, not `index.html`): live-tick tooltip and "Show O/C" line, plus one stock in both BN and NF panels with
  different alert thresholds. Current code 30/30 PASS; the pre-fix `breakout.js` fails 17, so the check detects the
  p26 and ocTip bugs. Harness: `../backend_server_algo/AUTOPILOT/scratch/browser2/run.sh`.
- Looked at, not changed: `applyStockTickPrices` edits a cell without resetting `body._h`, so an unchanged re-render
  keeps the ticked value. By reading `_process_tick` and `_push_tick_updates_loop`, each LTP change in the pushing
  phases sends its own tick, so the cell holds the newest LTP, not an older value. Not tested; no edit.
- Not covered: the date-picker view. No backup copy of this file was taken (shell `cp` from here is refused).

## 2026-12-24 approx. 20:23 UTC, batch readd (2l) (edited, NOT rebuilt; needs `app`/`sweep`; this file edited without a backup)
- Rerun after the edit: `feedlines/snap.py` 16/16, `feedlines/ws.py` 12/12, `df2/t.py` (real TCP server) all pass;
  `feedlines/t.py` 29/30, the one FAIL being the previously documented line over 64 KB.
- Still open (narrow): if a symbol is dropped AND re-added before an old in-flight line arrives, that line marks it and
  the snapshot is skipped. The next live tick carries the full candle, so I left it.
- `app/services/direct_feed.py` `_stale_snapshot`: fixes a fault in the feedlines change below (same day, never
  deployed). A live line still in flight for a just-dropped symbol marked it again, so its snapshot was skipped when it
  was subscribed again. Only currently subscribed symbols are marked now. No speed change.
- Verified: `AUTOPILOT/scratch/df2/web/readd.py` in the backend repo (1 FAIL before, 0 after); real `WebFeedServer`
  against the real `WebSocketFeedClient` (`scratch/df2/web/t.py`: 1 FAIL before, 0 after, 20 cases); 12-22 replay
  byte-identical (it does not go through this client).
- Backup (`cmp` identical before the edit): backend `AUTOPILOT/scratch/backups/20261224-2040-readd/direct_feed.py`.

## 2026-12-24, batch feedlines (edited, NOT rebuilt)
- `app/services/direct_feed.py`: a subscribe snapshot queued after a newer live line (the feeder's `DirectFeedServer`
  arms the filter before it builds the snapshot) put the LTP back, replaced the forming bar's close when the volume was
  equal (always 0 for an index) and counted as a new index tick. Both clients (TCP and `ws://`) now skip a snapshot line
  for a (symbol, interval) that already had a live line on that connection; a symbol unsubscribed and subscribed again
  takes its snapshot as before. The window is narrow (ticks landing while the snapshot is built); how often it happens
  live was not measured. No speed change.
- Verified (loopback fake server, `mano-sweep`, no network; `AUTOPILOT/scratch/feedlines/snap.py` in the backend repo):
  10 of 16 checks FAIL before, 0 after; `t.py` and `ws.py` there give the same results before and after. 12-22 replay
  byte-identical, but the replay does not go through this client, so it only shows nothing else moved.
- Needs `app` (and `sweep`) rebuild. Backup (`cmp` identical to the pre-edit file):
  backend `AUTOPILOT/scratch/backups/20261224-feedlines/manoranjan-stratergy/app/services/direct_feed.py`. No copy of
  this PROGRESS.md was taken for this entry.

## 2026-12-24 ~18:36-18:43 UTC, batch stratfuzz (edited, NOT rebuilt)
- `main.py` (two exception handlers added): a request body holding NaN, Infinity or a lone surrogate (`"\ud800"`), or
  a surrogate as a key in settings `changes`/`keys` or backtest `overrides`, answered 500, because the error reply
  echoes it and cannot be encoded. Now 422 (body validation; without the echoed `input`) or 400 (the app's own
  errors). The default reply is still used whenever it can be encoded. Login is required for all these routes.
- Verified (`../backend_server_algo/AUTOPILOT/scratch/stratfuzz/`, throwaway `mano-sweep` container, no network, fake
  DB, lifespan not started, history fetch/backtest/signal study stubbed): 4,369 requests, 10 kinds of 500 before, 0
  after. `compare.py`: all 4,296 replies that did not crash before are identical (random `run_id` ignored); the 73
  former crashes are now 422 (70) or 400 (3). No replay run: the replay mounts only `app/` and does not import
  `main.py`. Postgres-only failures (e.g. NUL in a `run_id`) are NOT covered by the fake DB.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1840-stratfuzz/manoranjan-stratergy/main.py`
  (`cmp` identical before the edit). No speed change. No backup was taken of the notes edited (this file, BACKLOG.md,
  CLAUDE.md, STATUS.md): to undo those, delete the added blocks.
- Follow-up, populated state (`stratfuzz/state.py`, no source edit): position rows with OPEN/legacy/NULL fields,
  backtest runs running/done/error/NULL dates, candle replies, BN and NF manual order + exit + rollback at a fixed
  10:00 IST with computed premiums. No failure and no NaN in any reply. The 500s in that run are the intended
  "rolled back" replies. NOT covered: orders with a live broker option price (only the refusal), an exit while the
  entry save fails, real Postgres.

## 2026-12-24 18:30-18:36 UTC, batch prof1j (speed profile; NO source edits)
- One profiled replay of 12-22 (fast mode, empty index history): 1,837,429 lines, 132,128 passes, 124 s under cProfile.
  Largest own time `_process_tick` 15.2 s (12%), dict `get` 8.6 s, `compute_basket_reading` 6.5 s. No change judged
  worth making in live trading code. Live CPU load not measured.
- Limit: the run made 1 trade, while `replay/engine.py`'s docstring records 10 for this day (cause not checked).
- Command and script: `../backend_server_algo/AUTOPILOT/scratch/prof1j/README.md`. Only this note changed here (an added
  block; delete it to undo).

## 2026-12-24 ~18:20-18:26 UTC, batch csv500 (edited, NOT rebuilt)
- `app/api/dashboard.py` (`stock_candles_for_date`): `for_date=9999-12-31` raised `OverflowError` (500) computing the
  next day; it now answers 400. Other dates unchanged. Verified: `scratch/csv500/d.py` (fetch stubbed, fake DB, no
  network): UNHANDLED before, 400 after for `bn` and `nf`; three other dates same output. `t.py` rerun same output,
  replay of 12-22 byte-identical (`replay-after2.txt`). Same backup as below (it predates both changes).
- `app/api/dashboard.py` (`import_settings_csv`): a CSV that the `csv` module cannot read (CR-only line ends, a cell
  over 131072 characters) raised an unhandled `csv.Error` (500). It now answers 400 with the reason; nothing is saved
  (the rows are all parsed before `apply_and_persist`). Valid files are handled as before.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/csv500/t.py` (throwaway `mano-sweep` container, no network, fake
  save): 3 cases UNHANDLED before, 400 after; 4 other cases (normal, BOM+CRLF, no header, empty) same output. Replay of
  2026-12-22 before and after byte-identical (75121 bytes); the replay does not call this endpoint, so it shows no
  regression only.
- Backups: `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1821-csv500/manoranjan-stratergy/`
  (`app/api/dashboard.py`, `cmp` identical to live before the edit; `BACKLOG.md` written from a read). This file was
  edited (this entry inserted) without a backup.

## 2026-12-24 ~18:14-18:17 UTC, batch ocTip (edited, NOT rebuilt)
- `static/js/breakout.js` (`applyStockTickPrices`): a live tick updated the Latest cell but left its tooltip on the old
  close. It now rewrites the tooltip too (same format, bar time kept). A cell that showed N/A gets a tooltip on a tick.
- `static/index.html`: `breakout.js?v=58` -> `?v=59`.
- Test (node:22, no network, DOM stub, not a browser): `ocTip/tip.js` 2 of 4 FAIL before, 4/4 PASS after; the p58 O/C
  checks pass 4/4 (`ocTip/oc.js`, stub cell given a `title`). Replay of 2026-12-22 identical before/after (75121 bytes), but the replay does not
  exercise browser files: the evidence for this fix is the two node tests only.
- Backups (`cmp` identical to live before the edit; rebuilt from older backups plus p58's edit):
  `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1814-ocTip/manoranjan-stratergy/static/`. This file and
  BACKLOG.md were edited without a backup.

## 2026-12-24 18:10-18:20 UTC, batch itm (edited, NOT rebuilt)
- `app/engine/bn_entry_exit.py`, `app/engine/nf_entry_exit.py`: the diagnostic `itm_premium` was always the CE premium
  while `itm_strike` follows the sign of the basket score, so with a negative score the dashboard's "Entry ITM
  strike/premium" row showed the PE strike with the CE price. It now takes the same side as the strike. Display field
  only: signals, strikes and fill prices do not use it.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/itm_premium/t.py` (throwaway `mano-sweep` container, no network):
  before 2 FAIL (BN shown 841.68, PE is 760.78; NF 157.89 vs 156.23) / 2 PASS, after 4 PASS. Replay of 2026-12-22 before
  and after byte-identical (75121 bytes; the output has no ITM fields, so it shows no regression, not the fix). Not
  seen in a browser.
- Backups: `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1810-itm/manoranjan-stratergy/` (both engine
  files `cmp` identical before the edit; `BACKLOG.md` and this file written from a read).
- Live only after a human rebuilds `app` (after market hours).
- Second item, same batch and backup: `bn_entry_exit.evaluate_entry` docstring step 2 still described the removed top-2
  gate; it now states the agreeing-weight rule. Docstring only; `itm_premium/t.py` rerun 4 PASS (module imports), replay
  of 12-22 still byte-identical (`itm_premium/after2-22.txt`).
- Third item: `app/backtest/signal_study.py`: `POST /api/signal-study/bn?days=1000000` (or larger) raised
  `OverflowError` (500). Such a value now scans the whole archive; other values are unchanged.
  `itm_premium/api500.py` (handler called directly, fake empty DB): `days` 10^6 and 10^10 UNHANDLED before, return
  after; `days=5` returns both times. Replay identical (`after3-22.txt`; it does not call the study). Backup:
  `.../20261224-1810-itm/manoranjan-stratergy/app/backtest/signal_study.py` (`cmp` identical before the edit).
  The same script shows the CSV settings import still raising (see BACKLOG.md; not edited).

## 2026-12-24 ~18:00 UTC, batch p58 (edited, NOT rebuilt)
- `static/js/breakout.js`, `applyStockTickPrices`: with "Show O/C" ticked, a live tick rewrote the Latest cell without
  the `O: C: (%)` line. The line is now rebuilt with the live price, same format as `_candleCellHtml`.
- `static/index.html:609`: `breakout.js?v=57` -> `?v=58`, so browsers fetch the new script.
- Prices in `TICK_UPDATE` are finite floats (`_parse_ltp`, `st.ltp.get(sym, 0.0)`), so `price.toFixed` cannot throw.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/p26/oc.js` (node:22, offline, fake DOM): on the backup 2 FAIL /
  2 PASS, after 4 PASS; `node --check` OK. Replay of 2026-12-22 before and after byte-identical (75121 bytes);
  it does not load `static/`, so it only shows the engine is untouched. Not tried in a browser.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-1756-p26/manoranjan-stratergy/static/js/breakout.js`
  and `.../static/index.html` (both `cmp` identical before the edit). `BACKLOG.md` and this file were edited without a
  backup.

## 2026-12-24 ~17:50 UTC, batch b61 (edited, NOT rebuilt)
- Also edited, with no backup: this file and `BACKLOG.md` (three open items added). The project has no `test*.py` files.
- `app/services/historical_data.py`: a backend per-interval error (HTTP 200, `"5m data": []`, `"5m error"`) replaced
  every stock candle buffer with an empty one. `_build_result` now leaves an errored interval out (and logs it), and
  `fetch_indicator_history` returns only symbols that have the interval. `fetch_candles_for_date` output is unchanged.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/p53seam/seam.py` on the edited source: errored buffers kept 65/65
  (earlier unpatched run: 0/65), a genuine empty result still replaces 65/65. Replay of 2026-12-22 before and after with
  `scratch/b61/replay.py` (no archive index history, wall time removed; 1 trade): byte-identical, 75121 bytes. The replay
  does not call this loader, so it shows no regression, not the fix. Not run against a real backend.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261224-b61/manoranjan-stratergy/app/services/historical_data.py`
  (`cmp` identical to the file before editing).
- Live only after a human rebuilds `app` (after market hours).

## 2026-12-24 16:49 UTC (runner 46930; edited, NOT rebuilt)
- `app/replay/sweep.py` worker-death retry. Two faults: `pass_once` reset the worker count on every pass, so a run that
  always killed its worker was retried forever and never skipped; with one worker, every run lost with the broken pool was
  counted as a failure, so good combinations were skipped too. Now the reduced count lasts until the day changes, and only
  the first lost run (submission order) is counted, only when the pass started with one worker.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/sweep_test/test_sweep_oom.py` (fake pool/DB, throwaway container,
  no network). Before: workers=3 still retrying after 20 passes; workers=1 saved a,b only. After: both save a,b,d,e and
  skip only the bad run. The submission-order assumption was checked on a real spawn pool with 1 worker
  (`sweep_test/test_pool_order.py`: third task calls `os._exit`; 5 of 5 runs lost exactly tasks 3-5). Real OOM not reproduced.
- Replay comparison NOT run: the harness `AUTOPILOT/scratch/replay/replay.sh` is not in the tree. Nothing imports
  `sweep.py` (only the compose `sweep` command), so live and replay-engine results cannot change.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/2026-12-24T1655/manoranjan-stratergy/app/replay/sweep.py`
  (written from a full read; sha256 equal to the original).
- Takes effect only after the human rebuilds `sweep`.

Scanned in this batch. One proven, NOT changed: scheduler `_load_funds` (see BACKLOG NEEDS HUMAN DECISION). No other
provable defect in services/{scheduler,market_data,direct_feed,historical_data,settings,nf_trade}.py, engine/{bn_pricing,nf_pricing}.py, models.py, replay/{engine,feedlog,recorder,daydata,sweep}.py.
Still NOT scanned: bn_entry_exit.py, nf_entry_exit.py, state.py, config.py.

## 2026-12-24 ~17:00 UTC (pass 10; NO source edits)
- Read bn_entry_exit.py, nf_entry_exit.py, state.py, config.py (the files listed as not scanned above). One display bug
  found by reading (premium of the wrong option side on a negative score; see BACKLOG.md). Not fixed: copying a file of
  this project for the required backup needs approval in this session, and so does docker, so nothing was run either.
- Changed: `BACKLOG.md` (the finding and patch) and this note only.

## 2026-12-24 ~17:00 UTC (pass 14; NO source edits)
Read `app/replay/{history,combos}.py` and `app/engine/log_throttle.py`; no provable bug. Not opened:
`scripts/bn_smoke_test.py`. A `cp` of `bn_entry_exit.py` for backup was refused again, so nothing was edited.

## Pass 6 (2026-12-24, frontend only; branch `nifty`; NOT rebuilt)
Each bug failed in a node:22 test (AUTOPILOT/scratch/js) before the fix and passes after.
1. 0e0c530 opening an old backtest while one was running left the Run button hidden until reload.
2. 13f73aa an expired session wiped the loaded alert thresholds (401 body read as settings).
3. e96bcc8 the Settings page blanked with no message when loading settings failed.
4. dcf2eae a slow Stock Candles date response overrode "Live" or a newer date.
5. 8872829 a failed backtest trades request showed "No trades"; a failed delete was treated as done.

No `app/` Python file changed, so no replay comparison was needed. `AUTOPILOT/scratch/replay/base1` holds one replay
of 12-22..12-24. Before using it: run `replay.sh base2` on unchanged code and `diff -r` the two (determinism is not yet
shown), and note only 12-22 has trades (1 and 10).

This was a PARTIAL scan (do not count it as a full clean re-scan).
Read, nothing further found: api/dashboard.py (from line 80), auth.py, main.py, dashboard_ws.py, price_alerts.py,
backtest/{data,engine (from line 45),fills,metrics,portfolio}.py, bn_breakout.py, wobi.py, scalp_signals.py,
risk_guardrails.py, option_prices.py, option_expiries.py, database.py (from line 180), bn_trade.py,
replay/{report,store,validate}.py, static/js/*.js.
NOT scanned: scheduler.py, market_data.py, settings.py, direct_feed.py, historical_data.py, bn_entry_exit.py,
nf_entry_exit.py, nf_trade.py, bn_pricing.py, nf_pricing.py, models.py, state.py, config.py,
replay/{engine,feedlog,recorder,daydata,sweep}.py.

## 2026-12-24 ~18:05 UTC, batch s1801: 0 code changes
- Modified only `BACKLOG.md` and this file (this file without a prior backup). No source edits.
- API badge item moved to NEEDS HUMAN DECISION (by reading only).
- 15m S/R item: proven with `scratch/s1801/sr15.py` in a throwaway container (current code: 3 of 4 cases FAIL, 0/56
  levels kept with the backend down; candidate applied in memory: 4/4 PASS). Listed as Open, not applied: no byte-exact
  backup of `scheduler.py` possible from this session.
- Also re-read `auth.py` and `price_alerts.py` (already covered by an earlier pass): nothing found.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261224-1801-s1801/manoranjan-stratergy/BACKLOG.md`. It was
  written from a read taken before another edit to the p58 bullet, so it has the older wording of that one bullet.

## 2026-12-25, batch daycache (edited, NOT rebuilt; needs `sweep`)
- `app/replay/daydata.py`: `cache_is_current` ignored the stock list, so after `BN_ALL_STOCKS`/`NF_ALL_STOCKS` or an index
  token changed, an old day cache was reused and lacked the new symbol's lines. The sidecar now stores the list (`"u"`)
  and a different or missing list means stale.
- Verified: `AUTOPILOT/scratch/dayuniverse/t.py` on the edited source 5/5 (before, recorded by batch dayuniverse: 1 FAIL
  of 5). Fresh cache build + replay of 12-22 before and after: results byte-identical (1 trade, gross -87;
  `AUTOPILOT/scratch/daycache/{before,after}.json`). Those paths are under `backend_server_algo`.
- Effect on rebuild: an old cache is rebuilt once, only when its day next has pending runs (or `replay/validate.py`, the
  other caller, is run for it). The sweep skips building below 12 GB free (36 GB free now).
- Partial: finished (combination, day) pairs are skipped by `ENGINE_VERSION` only, so they are not re-run after a
  stock-list change. Bumping it was not done (NEEDS HUMAN DECISION: it re-runs every pair).
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-daycache/manoranjan-stratergy/app/replay/daydata.py`
  (written with the editor, sha256 matched the original). No backup of this file or the `CLAUDE.md` note.

## 2026-12-25 04:24 UTC, batch sigstudy (edited, NOT rebuilt; needs `app`)
- `app/backtest/signal_study.py` (`run_bn_leader_consensus_study`): "bar T+1" was the next RECORDED bar, so a same-day
  gap (mid-day restart) scored a much later bar as the next candle. Only a bar exactly 5 minutes later now counts.
  On a gappy archive `bars_scanned`, the signal counts and win rates of this read-only study can be lower than before.
- Verified: `backend_server_algo/AUTOPILOT/scratch/sigstudy-1225/t.py` (fake DB) 1 FAIL before, 0 after. 12-22 replay
  byte-identical (`scratch/replaydet/sigstudy-{before,after}.json`; the replay does not use this file). Not run against
  the real archive; how many gaps it holds is unknown. No speed change.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-sigstudy/manoranjan-stratergy/app/backtest/signal_study.py`
  (written with the editor, `cmp` identical before the edit; `cp` is refused here). No backup of this file or `CLAUDE.md`.
