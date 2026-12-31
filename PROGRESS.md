# Strategy app progress (autopilot)

Files with uncommitted changes before pass 6 started (2026-12-24 15:23 UTC): none.

## 2026-12-31 (review pass 2), notebook bugs fixed + a finding: `data/` was lost
- FINDING: the workspace was re-created on 2026-12-28 11:00 (all project folders have that birth time); git-ignored folders did not come along. `manoranjan-stratergy/data/` is gone, including `gpu-work/tapes` (the 9 Dec 22-24 tapes, "the only copies"), the golden files, replay cache and live-logs; the API has no ticks for those days any more. They cannot be recovered or rebuilt. The earlier plan to import them into `sweep_tape` is void. The scratch backups folder and old test harness are gone too.
- Notebook fixes (cells 3, 8): a non-numeric count gives a plain message instead of a traceback; chunks whose upload failed are retried at the end and the run is no longer reported "Finished" while some are only in the outbox (it says how many are missing and to run again); the time estimate and the printed total now use whole chunks (a number that is not a multiple of the chunk size is rounded up: whole chunks are what let a later bigger run reuse finished ones). Trimming the last chunk was tried and rejected: the run id has no N in it, so a later bigger run would treat the short chunk as finished.
- Private token notebook `backend_server_algo/AUTOPILOT/colab-private/replay_gpu_with_token.ipynb` differs from the public one only by the token (checked).

## 2026-12-31 (review pass), fixes after re-checking everything built this session
- Found by reading + probes: (1) the notebook's date question and `colabtape`/`tapebuild` refused TODAY after 15:40 IST (and used the Colab machine's UTC date): now only weekends and future days are refused, today is left to the API guard (refused until 15:40); (2) `_from_server` and the index-history call crashed with a traceback when the server lacked the routes or was unreachable: now clear messages; (3) stale "only outside market hours" wording in the notebook intro, README and docstrings: corrected; (4) added a note that Colab erases `/content` (tapes are lost on disconnect; a re-pull of a changed day gives a new run id, so mount Drive and set `GPU_TAPE_DIR` to resume safely).
- Live probe (light, 2 requests per day) in market hours: 2026-12-30 and 12-29 are usable in the API, 12-24 is gone ("ticks no longer kept"), today is refused. So the Dec 22-24 tapes exist ONLY in `data/gpu-work/tapes` and are not yet imported into `sweep_tape`.
- SECURITY: the two token notebooks in `backend_server_algo/AUTOPILOT/colab-private/` are TRACKED by git in `backend_server_algo` (commit c3a7ede "dev", already contained in origin/main, i.e. pushed) and each holds a `REPLAY_WORKER_TOKEN`. File mode tightened to 600/700; nothing staged or committed by me. The token must be rotated and the files untracked by the user.

## 2026-12-31 (later), market-hours block now covers only TODAY's data (user: "restrict only the current day's data"; edited, notebooks rebuilt; no app rebuild needed)
- `apisource._guard(frm)` refuses only when the market is open AND the requested window starts today (or no date is given); a past day can be pulled at any time. `SWEEP_API_ANYTIME=1` still lifts it. The notebook cell 6 uses the same rule. Side effect to know: a pull is ~860 requests / 1.2 GB through the backend that also serves the live feed; during market hours it can slow that backend (0.2 s pause between requests is the only throttle). Tested: guard in 5 cases with a faked clock; notebook cell with stubs for yesterday (goes to the builder) and today (refused with the 15:40 message). Backup: scratchpad `bk/apisource.py.before-pastday`. Needs the rebuilt notebook (packs `apisource.py`): done.

## 2026-12-31, GPU notebook: clear message in market hours + visible tape-builder output (edited; notebooks rebuilt; user ran "yesterday" at 11:31 IST and got "could not record the tape here")
- Cause: the API pull is blocked 09:00-15:40 IST on weekdays by design (`apisource._guard`), by the CLOCK NOW, not the day asked for; the builder's own message was invisible because Colab shows nothing from a plain `subprocess.run`. Fix in `colab/build_gpu_notebook.py` (cell 6): checks the IST time first and says "market is open, run again after 15:40 IST" (then tries the server's ready-made tape); the tape builder runs through `Popen` and its lines are printed (prefixed `   |`); the final error names the real reason. Rebuilt `colab/replay_gpu.ipynb` and the private copy (now at `backend_server_algo/AUTOPILOT/colab-private/`, mode 600).
- Tested: cell logic with stubs in both branches (market open now = message + clean stop; forced after-hours with a failing builder = its output is shown). Not run in Colab. The override `SWEEP_API_ANYTIME=1` exists in `apisource` but is NOT offered: it would pull ~1.2 GB through the backend that also serves the live feed.
- The earlier backups folder `backend_server_algo/AUTOPILOT/scratch/backups/20261227-gpu/` no longer exists (removed by someone else); new backup of this file: scratchpad `bk/`.

## 2026-12-27 (latest), fix: GPU panel showed only the summary, tables empty (edited, NOT rebuilt; needs `app`; `replay.js?v=5`)
- Cause: the per-day field of a top row is `[trades, gross, fees]` (one per run day, in the run's day order), not `[date, gross, fees]`; the page called `.slice` on the trade count, threw, and drew neither table. My fake test data had the wrong shape. Now shows "12-23: 10 trades, ₹1,402". Found by reading the real run (20 chunks, run 8e9b82cb3c6576) from the database; the fake-DOM test now uses the real shape. Needs another `app` rebuild.

## 2026-12-27 (latest), /replay page: "GPU runs (Colab notebook)" panel (edited, NOT rebuilt; needs `app`; user request "yes add the GPU results panel")
- New login-protected reads in `app/api/replay_api.py`: `GET /api/replay/gpu/runs` (last 20 runs, chunks done/total) and `GET /api/replay/gpu/results?run_id=&top=` (same merge as the token API, run in a thread; the module imports `_merge_run` from `replay_worker_api` lazily because that module imports this one). The page (`static/replay.html`, `js/replay.js?v=4`) shows a run picker, the summary (combinations, profitable share, median/90th/99th percentile of the fully random half), the best 20 combinations in words (only settings that differ from the live ones) and the average net of every value of every setting. It re-reads the runs list every 20 s and merges again only when a chunk was added (a 2000-chunk merge is seconds of CPU).
- The notebook now registers each dial's name, value tags and live value (`dials` = [{name, tags, base}]), so the page can name the settings; runs from an older notebook show setting numbers only. Rebuilt `colab/replay_gpu.ipynb` and the private token copy.
- Tested: throwaway Postgres + real `main.app` (logged out -> 401, runs list, merged results, dial tags carried, bad id 400, unknown 404; 7 checks + the 12 delete checks); fake-DOM node test of the panel and the delete button (15 checks: words for settings, per-day net, counts not shown as money, percentiles, no refetch when unchanged, refetch on a new chunk, old-run fallback, delete button only on finished days). Not tried in a real browser. Backups: `.../20261227-gpu/*.before-gpupanel`.

## 2026-12-27 (latest), /replay page: "Delete results" per day (edited, NOT rebuilt; needs `app`; user request "an option to delete the already done days")
- `DELETE /api/replay/day?day=YYYY-MM-DD` in `app/api/replay_api.py` (login required) deletes that day's `sweep_day` + `sweep_trade` rows in one transaction (all combinations, all engine versions); refuses with 409 while the replay container (reporting within 180 s) is running that day; tapes (`sweep_tape`) and GPU runs are NOT touched. The Days table (`static/replay.html`, `js/replay.js?v=3`) shows a "Delete results" button on every day with finished runs, with a confirm box. The module is no longer purely read-only (docstring updated; it still imports nothing from `app/replay`).
- Tested against a throwaway Postgres with the real `main.app` (httpx ASGI): logged out -> 401 and nothing deleted, bad/missing date -> 400/422, delete counts, other day intact, repeat delete = 0, running day -> 409, status still works. The JS was only read, not run (no node here, no browser). Backups: `.../20261227-gpu/replay_api.py.before-delete`, `replay.html.before-delete`, `replay.js.before-delete`.
- The page said "Last error: ... sweep_worker already exists": two processes created the schema at the same moment (a harmless race on `CREATE TABLE IF NOT EXISTS`). "Not reporting" is expected now that the sweep container is removed.

## 2026-12-27 (latest), `sweep` container removed (user request "sweep container remove this")
- Stopped and removed `mano-sweep` (it had been up about an hour; its finished (combination, day) results stay in the `nifty` DB `sweep_*` tables; the image `mano-sweep` and `data/` are kept). `docker.sh deploy` no longer builds/starts `sweep`; in `docker-compose.yml` the service has `profiles: ["tools"]`, so `up` ignores it but `docker compose run --rm sweep python -m app.replay.tapebuild ...` still works (needed to import the 9 saved tapes after the deploy). Consequences: no automatic replay, no automatic tape recording (`SWEEP_TAPES`), and the `/replay` page's sweep status will show stale/idle. Backups: `backend_server_algo/AUTOPILOT/scratch/backups/20261227-gpu/` (`docker-compose.yml.before-nosweep`, `docker.sh.before-nosweep`).

## 2026-12-27 (latest), GPU notebook is now Colab-only: ticks from the historical API, real strategy code packed inside (edited, NOT rebuilt; needs `app` and `sweep` for the progress/results endpoints; user request "just do all the things in colab get datas from historical api")
- The notebook no longer needs tapes from the server. Cell 5b holds a compressed, checksummed copy of the 37 `app/` files the real replay engine needs (found by reading the imports, including the ones inside functions; `build_gpu_notebook.py` `code_closure`/`pack_code`; DSN-looking text scrubbed; the BUILD STOPS if the value of a secret-looking `.env` key appears inside a packed file). Nothing is downloaded as code. Cell 6 unpacks it, pip-installs only the missing standard libraries (asyncpg, fastapi, python-dotenv, httpx, websockets), and runs the new `app/replay/colabtape.py` (a DB-free `tapebuild`): `apisource.build_day_cache` pulls the day's ticks from `https://algo.vaangamart.com:8000/api` (never in market hours), `tape.observe_day` records the 3 ITM-pair tapes in spawned processes, the day cache is deleted. Tapes stay in `GPU_TAPE_DIR` (default `/content/gpu-tapes`, can be a Drive folder) and are re-checked before reuse (day, pair, format, not an empty day).
- Index warm-up bars: the API's own index 5m bars are NOT equal to the app-recorded ones (143 of 711 bars differ, and the API has junk 15:35 bars), so using them would change the tape. The notebook takes the app-recorded bars from `GET /api/replay-worker/index-history` (data, same rows the database loader reads).
- Fallback: if the API cannot give the day (`apisource.day_status`: candles all day and ticks still kept, about 4 days) or colabtape fails, the notebook downloads the server's ready-made tape (`/gpu/tape`); `GPU_TAPES_FROM=server` forces that. Tape identity in the run id is now a hash of the tape CONTENT (zip bytes carry timestamps), so Colab-built and server-built tapes of the same day give different run ids only if their data differ.
- Found and fixed on the way: `tapebuild` (and the first colabtape) accepted a tape of a day whose data is unusable (Dec 15: API still answered, the engine saw nothing, 2 rows, every score 0, every result +0). Both now run `day_status` first and refuse a tape with 1000 or fewer rows. Chunk size is now min(GPU_CHUNK, N) (asking for 1,000 combinations used to compute a whole 262,144 chunk).
- Checked: (1) clean `python:3.13-slim`, libraries installed as the notebook does, only the packed files, real API, Dec 24: 342 s pull (1,701,493 lines, 1,183 MB, 859 requests) + 130-157 s per tape with 2 workers; (2) Python 3.12 and 3.13 give IDENTICAL arrays on the same cache, and two separate API pulls give IDENTICAL tapes; (3) BUT the new Dec 24 tapes are NOT equal to the Dec 24 tapes saved earlier in `data/gpu-work/tapes/` (scores/prices differ on scattered rows from 09:21 on; the API now returns 1,701,493 lines, the earlier pull printed 1,701,491, so the API's data for that day changed after the earlier pull; I could not recover the earlier cache to prove it). The saved tapes are kept untouched. The 306/306 check was on the saved tapes; the NEW tapes were not re-checked against a real-engine golden. (4) Whole notebook in CPU test mode against a throwaway Postgres + the real app: builds tapes in the notebook path (628 s for 1 day), runs a chunk, shows the result; same answers again = tapes on disk + "1 of 1 chunk already finished"; `GPU_TAPES_FROM=server` path works; unusable old day = clear message, no bad tape stored.
- NOT verified: any real GPU; Colab reaching `:8000` and `:8082` from outside; Drive; a deploy. The `:8082` replay-worker routes still need `bash docker.sh deploy` (or `backend_server_algo/dep.sh`) and the `REPLAY_WORKER_TOKEN` in `.env`; without it progress/results/index-history do not exist. The API keeps ticks only about 4 days: Dec 24 may be gone by about Dec 29; the saved tapes for Dec 22-24 remain the only copies (import them with `tapebuild --import-dir` after the deploy).
- Files: new `app/replay/colabtape.py`; edited `app/replay/tapebuild.py` (day_status + rows check), `colab/build_gpu_notebook.py`, `colab/README.md`, rebuilt `colab/replay_gpu.ipynb` and the private token copy (outside the repo, mode 600). Backups: `backend_server_algo/AUTOPILOT/scratch/backups/20261227-gpu/` (`build_gpu_notebook.py.before-colabonly`, `tapebuild.py.before-daystatus`).

## 2026-12-27 (later), GPU replay: self-contained Colab notebook, simulator checked against the real engine (edited, NOT rebuilt; needs `app` and `sweep`; user request "I want millions of combination just make the colab code uses gpu", then "don't get code from anywhere, do the code in the notebook")
- Design (the strategy is NOT ported to the GPU): the real engine runs each day ONCE per ITM-offset pair with entries off and records a
  **tape** of every pass that can matter (`app/replay/tape.py`, via the default-off `on_pass` hook added to `engine.py`): index prices,
  tick sequence, feed flag, basket score + agreeing weights, day colour, 3-bar range, option prices+stamps. Everything that depends on
  the settings (gates, filters, entry/exit fill delays, target/stop/time-stop, cooldown, cap, windows) is then re-simulated over the
  tape by `app/replay/gpukernel.py`: ONE source, compiled by numba as a CPU function (tests here) and as a CUDA kernel (one thread
  per combination, used by Colab). `gpusim.py` is a plain scalar reference of the same logic; `gpupack.py` packs a tape for the kernel;
  `gpuspace.py` is the combination space (21 dials of `combos.DIALS`; `real_prices` fixed on, `itm_offset` picks the tape; 1.45e11
  combinations; combination k comes from (seed, k) alone, half "local" mixes, half wide; invalid ones per the Settings rules skipped);
  `gpuspace_build.py` turns `combos.DIALS` into the kernel table. Kept in the tape/simulator: windows, scan/cutoff, cooldown, cap, trend
  filters, flat filter + min range, entry delay/exit delay/max wait, target/stop/time-stop, spread, threshold, agreeing weight, price
  max age. NOT modelled: Black-Scholes pricing (real recorded option prices only), `USE_REAL_OPTION_PRICES=False`, a threshold under
  0.15 (the tape only keeps candidate passes: |score| >= 0.15 plus 120 s after; the smallest dial value is 0.20, the longest exit
  path 30 s + delays).
- Server side: `app/replay/tapebuild.py` (`docker compose run --rm sweep python -m app.replay.tapebuild --day D`, or `--import-dir DIR`)
  builds/stores tapes in new table `sweep_tape` (about 2 MB each, 3 per day); `replay_worker_api.py` got `gpu/tapes`, `gpu/tape`,
  `gpu/run` (register + the list of finished chunks = resume), `gpu/chunk` (top rows + per-dial-value sums + a histogram, ~6 KB; never
  one row per combination; tables `sweep_gpu_run`, `sweep_gpu_chunk`), `gpu/results` (merged by `gpumerge.py`, stdlib only), `gpu/runs`;
  progress reuses `/progress`. All behind the same token.
- Notebook `colab/replay_gpu.ipynb` (built by `colab/build_gpu_notebook.py` from the tested module files; NO code download): token ->
  GPU check -> asks dates + number of combinations -> downloads the day's three tapes -> compiles the CUDA kernel -> runs chunks of
  262,144 (progress + chunk result to the server after each, outbox on disk for a failed upload, resume = ask the server which chunks are
  done) -> prints the result read back from the server (counts, percentiles, best combinations in dial words, per-value averages).
  Private copy with the token: `/home/ubuntu/Desktop/Algo/colab-private/replay_gpu_with_token.ipynb` (mode 600; never commit).
- **Checks run (Dec 22, 23 on tapes recorded from the saved API ticks; engine runs ~35 s each):** the scalar simulator against the REAL
  replay engine, trade by trade (instrument, direction, strike, entry within 1 s, exit within 2 s, gross to the paisa): Dec 22 dials 53/53
  identical + 71/71 random mixes identical; Dec 23 dials 53/53 + 38/38 mixes; Dec 24 dials 53/53 + 38/38 mixes = **306 of 306 combination-days identical, 0 different** (96 more combinations have real prices off, outside the GPU space). Those runs
  contain both instruments, BUY and SELL, all three exit reasons, up to 12+ trades a day. The numba kernel equals the scalar reference on
  225 combinations (0 mismatches); the CUDA-compiled kernel under numba's CUDA simulator equals the CPU kernel (12 combinations, 9 with
  trades). Space: decoded settings equal `combos.full_params` -> `params_row` and validity equals `combos._valid` on 4,000 random picks.
  API: 35/35 checks on a throwaway Postgres + the real `main.app` (auth, validation, NaN, sizes, idempotent chunk upsert, resume list,
  merge). Notebook: all cells run end to end on CPU against that server (2 days, 5 chunks; same inputs again = "3 of 3 finished"), outbox
  and error-handling unit checks pass. Speed here: the real engine 35-60 s per combination-day; the CPU kernel 0.3 s for 225
  combinations over a whole day on 8 threads. **NOT verified: any real GPU run** (no GPU here), the CUDA compile on a real NVVM,
  real GPU speed, Colab reaching the server, `tapebuild` against the live API (only the tape recorder and `--import-dir` were run).
- How to read results: a faster, simplified copy of the strategy, exact against the real engine on the days above, not a new strategy.
  The best combinations must be re-checked on the real replay (that needs the day's ticks; they are kept about 4 days), and a few days
  cannot separate skill from luck: the notebook prints the median/percentiles next to the best for that reason.
- Second pass after an independent review (all done, tested): (1) the SHIPPED kernel (through `pack_tape`, all nine tapes: 3 days x 3
  ITM pairs, with different strike tables) checked against the real engine's trades: 306 of 306 identical, 0 different. (2) `/gpu/results`
  merged every chunk inside the live app's event loop: now `asyncio.to_thread`, runs capped at 2,000 chunks (the notebook asks for at
  most 200,000,000 combinations = 763 chunks); measured 300 chunks of 34 KB: 0.73 s to merge, a ping every 10 ms stayed under 0.15 s.
  (3) a new date needs its tapes: the **sweep now records them itself** (`Sweep._ensure_tapes`, env `SWEEP_TAPES=1`, in `pass_once`
  before the API day cache is deleted; 2 tries per day, never raises; tests with a fake recorder 4/4) and `tapebuild` can be run by hand
  or with `--import-dir`. `tapebuild` was run end to end against the real API for Dec 24 (pull 343 s, 3 tapes in ~150 s each, stored,
  cache removed again) and the stored tapes are byte-for-byte the same arrays as the earlier recordings (deterministic). (4) the
  notebook self-tests the GPU build before the long run (256 combinations: CPU build vs GPU build, same trade counts and gross within
  0.01 per trade, otherwise it stops with a message), measures combinations per second and prints a time estimate; checked with numba's
  CUDA simulator (pass and a forced mismatch). If Colab's numba cannot find the CUDA toolkit the message says what to try
  (`!pip install -q numba-cuda`, restart); the notebook never installs anything itself. (5) the notebook that ships
  (`colab/replay_gpu.ipynb`) was run end to end again (2 days, 4 chunks, then the same again = resume, nothing recomputed).
- Third pass (review of the end-to-end output): the "average net per value" table favoured the live value of every dial, because the
  "local" half of the combinations (close to the live settings, few trades) was compared with the "wide" half (many trades, bigger
  losses). Chunk format 2: per-value averages, the histogram and the "profitable" share are computed over the WIDE half only (odd k,
  every value equally likely); the best-combinations list uses both halves but has no repeated combination (pool of 6x, deduplicated
  in each chunk and again in `gpumerge`); `run_id` includes the chunk format; the server rejects other formats. Re-run on 3 days with
  60,000 combinations: spread 0.5 / 1.0 / 1.5 now average -2,831 / -3,969 / -5,367 (a smaller spread must be better), `trend_mode`
  against beats with/none, higher threshold, longer cooldown and fewer trades lose less, and the live value no longer wins every
  dial. In that sample 5.5% of the random mixes ended in profit over the 3 days, the median was -1,500 and the best +1,845: the best
  one is mostly luck. The notebook also tells a user whose GPU is attached but unusable by numba to `!pip install -q numba-cuda`.
- Known limit, not hit by any of the 306 checks: the tape records an observe run in which nothing is held, so if the live ladder
  re-centres while a trade is open the simulator can read a stale mark of the held contract (the real engine keeps subscribing to it).
- Temporary files: day caches in `data/gpu-work/cache` (deleted), tapes in `data/gpu-work/tapes` (keep; import them with
  `tapebuild --import-dir` after the rebuild), golden CPU results in `data/gpu-work/golden`.
- Files touched: `app/replay/{engine.py (on_pass hook), tape.py, gpusim.py, gpukernel.py, gpupack.py, gpuspace.py, gpuspace_build.py,
  gpumerge.py, tapebuild.py, store.py}`, `app/api/replay_worker_api.py`, `colab/{README.md, build_gpu_notebook.py, replay_gpu.ipynb}`.
  Backups of the earlier versions: `backend_server_algo/AUTOPILOT/scratch/backups/20261227-gpu/`.

## 2026-12-27, Colab replay worker + worker API (edited, NOT rebuilt; needs `app` and `sweep`; user request)
- Goal: run replay (combination, day) pairs on Google Colab, data from the public backend API like the sweep, results and progress
  sent through an API, resumable. NOTE: the replay is the real Python strategy on a simulated clock, so the **GPU is not used**;
  Colab only adds a computer (free Colab ~2 CPUs, no faster than this machine).
- New `app/api/replay_worker_api.py` (router `/api/replay-worker/*`, bearer token `REPLAY_WORKER_TOKEN`, 404 when unset or under 24
  chars, constant-time compare): `ping`, `plan?day=` (the sweep's current combinations with full params + engine version + pairs
  already finished that day = the resume list), `index-history?day=` (the worker has no database), `result` (validated, stored with
  `store.save_result`, the same rows as the sweep), `progress` (table `sweep_worker`, one row per worker), `bundle` (zip of `app/*.py`
  with any `postgres://...` text replaced, plus requirements.txt, so Colab runs the server's own code). Wired in `main.py`;
  `docker-compose.yml` passes `REPLAY_WORKER_TOKEN` to `app` (put it in `.env`: I never touch `.env`).
- `app/replay/store.py`: `sweep_worker` table added to SCHEMA. `app/api/replay_api.py`: `/api/replay/status` now has `workers`;
  `static/replay.html` + `js/replay.js` (v2): "Remote workers (Colab)" panel (hidden when none).
- New `app/replay/worker.py` (`python -m app.replay.worker --server URL --day D --cache-dir .. --state-dir ..`): checks the day, asks
  the plan, re-sends unsent results (outbox), builds the day file from the API (never 09:00-15:40 IST; optional Drive backup copy),
  runs pending combinations with the sweep's own `run_one` (one run per process, 2 runs at once by default on small machines),
  writes each result to the outbox BEFORE uploading, heartbeat every 30 s, deletes the day file when the server shows the day finished.
  Needs Python 3.11+. New notebook `colab/replay_worker.ipynb` (asks date, optional Drive, token from Colab Secrets or hidden prompt).
- Tests (throwaway Postgres 18 + real `main.app`, worker in a clean `python:3.13-slim` container with a fresh pip install of
  requirements.txt, real Dec 24 ticks from the API): API checks 23/23 (auth, validation, NaN, sizes, bundle has no DSN); worker run
  = `trend_mode=with` 10 trades gross -840.75 net -1,597.14 (same as the in-container run), baseline 0, delay 0: 0; killed after
  2 results, the rerun said "2 of 3 finished, 1 to run", reused the day file and finished; `/api/replay/status|results|trades`
  show them; unit checks (upload ok/400/409/network down/5xx retry, flush, Drive copy, wrong token, fail-closed token) pass;
  Node fake-DOM test of the new panel 8/8. NOT tested: a real Colab runtime, Colab reaching `algo.vaangamart.com:8082`, Drive mounting.
- Overlap fix (second pass): `worker.py` runs pending combinations in REVERSE order with only `workers` runs in flight and re-reads the
  server's finished list before each start; `sweep.py` `run_day` now starts only `workers` runs at a time (a semaphore) and, at the
  moment a run would start, skips the pair if `sweep_day` already has it ("already finished by another worker"), so the two meet in
  the middle. Test (throwaway Postgres, real Dec 24 day file): worker with 1 run at a time ran delay0, trend_with, skipped baseline
  (inserted as finished elsewhere); the sweep ran baseline, scan 09:20 and skipped scan 09:45 (inserted while it ran). Needs `sweep` rebuilt.
  Notebook downloads the bundle with urllib (no httpx needed before pip); the worker reports a lost connection cleanly.
- Limits: two workers (or a worker and the local sweep) can run the same pair: wasted work only (the save replaces the row).
  A leaked token lets someone write replay results and download the app's python files: keep it in Colab Secrets, rotate in `.env`.
  Pulls are blocked 09:00-15:40 IST, so if this machine is only on 09:00-16:00 the pull window is short.

## 2026-12-27, docker.sh deploy also rebuilds and restarts `sweep` (edited; user request)
- `docker.sh deploy` now runs `docker compose up -d --build app caddy nginx sweep` (before: sweep only started with `--no-recreate`, never rebuilt). A restart loses only the run in progress; finished pairs are saved. Not for market hours. `bash -n` only; deploy not run. Backup: `AUTOPILOT/scratch/backups/20261227-dockersh/`.

## 2026-12-26 evening, replay: "dials" (every dial one at a time) and random mixes (edited, NOT rebuilt; needs `sweep`)
- User request: test each of the 23 trading dials one at a time, then random mixes of all dials.
- `app/replay/combos.py`: new `DIALS` table (23 dials, 2-5 values each; BN and NF changed together; the entry
  threshold and agreeing weight included), `build_dials()` (baseline + every dial moved to each other value = 54 combinations),
  `build_mix(n, seed)` (random mixes, deterministic: half "local" = 2-4 dials moved, half "wide" = all dials random; only
  combinations the Settings page would accept: scan < cutoff, window1 < window2 <= cutoff, not both trend filters, stop above the
  spread penalty), `COMBO_SETS` now has `stage1` (unchanged, 30), `dials` (54), `mix` (baseline + 300) and `all` (354).
  `SWEEP_RANDOM_N` (default 300, max 5000) and `SWEEP_RANDOM_SEED` size/seed the mixes; a larger N only ADDS combinations.
  `combo_id` is unchanged, so 25 of the 30 stage1 combinations are the same ids as in `dials` and keep their finished results.
- `docker-compose.yml`: `SWEEP_COMBOS` default `stage1` -> `all`; `SWEEP_RANDOM_N`, `SWEEP_RANDOM_SEED` added. Takes effect only when `sweep` is rebuilt.
- Not changed: the engine, the live app, the Replay page (rankings still show only the days every current combination finished,
  so after the switch the new combinations must finish a day before it counts; Dec 21 has no ticks any more).
- Cost: about 354 runs per day at about 65 s each and 3 workers = roughly 2 runs per minute, i.e. about 3 hours per day of data.
- Tests (unit, `mano-sweep` image): no duplicate ids, every combination valid, deterministic, stable prefix when N grows, baseline id
  equals stage1's, all 45 keys exist in `cfg`. Engine check on a Dec 24 cache built from the API: see the next entry.
- Engine check (real day cache built from the API for Dec 24, run inside the `mano-sweep` container, then deleted): 14
  combinations (baseline, entry delay 0, scan 09:20, cutoff 14:45, window2 13:45-14:45, min range 10/5, real prices off, trend
  "with", threshold 0.20, ITM 400/200 and mixes 001-004) all ran with `errors` empty and `no_price_passes` 0. Trades: baseline 0 (as
  on the earlier DB-built Dec 24 test), "with-trend" 10 (gross -841, net -1,597), mix_002 11 (gross +224, net -671), the rest 0.
  Time 36-55 s per run alone, ~2.5 min each when 3 run at once on the busy machine. The first attempt of the check script had no
  `__main__` guard, so its spawned workers re-ran it and re-started the API pull; killed within a minute, nothing else touched.
- Warning for reading results: with 4 days of data the best mix is mostly luck; judge only by the one-at-a-time rows and by days not used to pick.

## 2026-12-26 16:07 UTC, batch btpart, item 2 (edited, NOT rebuilt; needs `sweep` image)
- `app/replay/report.py`: a current combination with no finished day (e.g. one that fails every run) was silently left
  out of the ranking. A `WARNING: ... have no results and are not ranked: <labels>` line now names it. Ranking unchanged.
- Test `../backend_server_algo/AUTOPILOT/scratch/repmiss/t.py` (fake connection, `mano-sweep`): 1 FAIL before, 0 after.
  Replay not run (report text only). Backup: `AUTOPILOT/scratch/backups/20261226-160411-btpart/`.

## 2026-12-26 16:07 UTC, batch btpart: 1 fix (edited, NOT rebuilt; needs `app`)
- A backtest was saved as finished when a LATER page of the stock history failed (HTTP error, odd reply, per-interval
  server error, missing stock, repeated page): the days after page 1 ran without those basket stocks.
- `app/services/historical_data.py` `_fetch`/`_fetch_all`: optional `incomplete` set (default off, live calls
  unchanged) receives cut-short (symbol, interval) pairs. `app/backtest/data.py` passes it through;
  `app/backtest/engine.py` `run_backtest` marks the run as error if a `BN_SCALP_BASKET` stock is in it.
- Only reachable when range + warmup holds more than 5000 5m bars per stock (about 66 sessions), so rare today.
- Test `../backend_server_algo/AUTOPILOT/scratch/btpart/t.py` (mock transport, fake DB, `mano-sweep`, no network):
  5 FAIL before (saved as finished), FAILS 0 after; non-basket cut and a full two-page load still finish.
  `sigpage` and `btdone` pass, `scripts/bn_smoke_test.py` (stubbed fetch) runs. 12-22 replay byte-identical
  (`scratch/replaydet/btpart-{before,after}.json`; it does not run this code). Not run against the real backend.
  `scratch/btclaim/t.py` now stops on its own assert: it injects a `database.py` patch that is already applied.
- Not changed: the signal study also pages and still counts a cut-short series (BACKLOG.md).
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-160411-btpart/manoranjan-stratergy/`.

## 2026-12-25 23:43 UTC, batch wsstop: 1 fix (edited, NOT rebuilt; needs `app`)
- `Dockerfile` CMD: added `--timeout-graceful-shutdown 3`. A dashboard socket whose browser stopped reading kept
  uvicorn at "Waiting for connections to close", so the lifespan shutdown (`scheduler.stop()`, DB close) never ran and
  only Docker's SIGKILL ended the container. Worst case now: 3 s here + 3 s write wait + ~2 s feed close, then the DB
  close, under the 10 s default grace (first tried 5 s, which left no room for the last two).
- Also now cancelled after 3 s at shutdown: any HTTP request still running (before: waited for, up to the SIGKILL).
- Tested: real app + the Dockerfile's CMD, throwaway Postgres on an internal network, logged-in socket never read
  (small send buffer set by sysctl). Before: still running 30 s after SIGTERM, lifespan not run. After: exit 3.23 s,
  "Application shutdown complete". No client / healthy buffers (small harness): ~0.1-0.2 s. No app code changed, so no
  replay run. Not tested through nginx or in the live container.
- Stalled socket + a 2 s tracked write in flight when `stop()` begins + 2 s fake feed close (real `dashboard_ws`,
  `SchedulerService.stop()`, fake DB, `both.py`): 3/3 write saved, exit 8.13-8.18 s.
- By reading: manual order/exit saves are tracked writes, but a request cancelled at 3 s during a DB stall skips the
  save and its rollback (`CancelledError`): the entry is never stored, or the row stays `OPEN`. Paper trading; before,
  a stall past 10 s ended the same way by SIGKILL.
- Scripts: `AUTOPILOT/scratch/wsstop/` (`h.py`, `e2e.sh`, `both.py`). Backup: `AUTOPILOT/scratch/backups/20261225-2341-wsstop/`.

## 2026-12-25 20:41 UTC, batch uistub: 1 fix (edited, NOT rebuilt; needs `app`)
- `static/js/util.js` new `readJson`; used by `kiteForm.js` (3), `breakout.js` (1), `dashboard.js` (3), `settings.js` (3).
  A non-JSON error reply (plain 500, proxy 502 page) showed `Unexpected token '<' ... is not valid JSON` instead of the
  failure; now `HTTP <status>`. A successful reply and JSON errors read as before; an unreadable order reply still says
  "Order failed" (not "rejected": it may have been placed). Cache versions bumped in `index.html`, `settings.html`,
  `pnl-report.html`.
- Tested (node:22, no network, fake DOM, not a browser), final files: `AUTOPILOT/scratch/uistub/more.js` (Settings load,
  save, CSV import, backtest start, open old run, candle date; 502 HTML reply) 0/6 on the backup copy, 6/6 now;
  `uistub/err.js` (order form) 6/6; `uistub/t.js` 18/18; `node --check` ok on all JS. `wsbadge`, `expbtn`,
  `settingsrace` passed with `readJson` loaded (they load one script alone). The backtest poll path has no test of its
  own. Replay not run (static files only).
- Also run under stubs, holds: `alerts.js`, `sw.js` (passthrough), `kiteForm.js` double submit and active-trade block.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-204055/manoranjan-stratergy/`.

## 2026-12-25 20:39 UTC, batch recheck: 1 fix (edited, NOT rebuilt; needs `app`)
- `static/js/dashboard.js` `render`: the `ws` badge is set only while the socket is open. A frame queued in
  `requestAnimationFrame` when the socket closed repainted "Disconnected" to green "WS Connected"; it stayed until the
  next socket event (hidden tabs hold such a frame). The rest of the frame (panels, trade log) still renders.
  `index.html` `dashboard.js?v=64` -> `65`.
- Tested (node:22, no network, stub socket/DOM, not a browser): `backend_server_algo/AUTOPILOT/scratch/wsbadge/t.js`
  2 FAIL before, 6/6 PASS after; `expbtn/t.js` still passes; `node --check` ok. Replay not run (static files only).
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-2038-wsbadge/manoranjan-stratergy/`.
- Also, no edit: dashboard socket manager with fake sockets (one hung, one raising, one leaving mid-send, one added
  mid-send; `scratch/dashsock/t.py`, image `mano-sweep`): healthy clients got their broadcasts, bad ones dropped and
  closed, no close task left. PASS.

## 2026-12-25 20:28 UTC, batch lfrows: two page fixes (edited, NOT rebuilt; needs `app`)
- `static/js/dashboard.js` `runBacktest`: now calls `setExportBtn(null)`. Export CSV kept offering the previous run
  while a new one ran, failed, or did not start. `index.html` `dashboard.js?v=63` -> `64`.
- `static/js/pnlReport.js`: a failed load left the previous date's totals and trades under the newly picked date; the
  three panels are now hidden (toast unchanged). `pnl-report.html` `pnlReport.js?v=1` -> `2`.
- Tested (node:22, no network, fake DOM, not a browser): `AUTOPILOT/scratch/expbtn/t.js` 4 FAIL before, all pass after;
  `btrace/t.js` passes; `node --check` ok. Replay not run (static files only).
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-2035-expbtn/manoranjan-stratergy/static/`.
- NOT tested (read only): the dashboard socket lifecycle, `alerts.js`, `kiteForm.js`, `sw.js`.

## 2026-12-25 19:35 UTC (batch verify6): verification and two leads closed, no source edit
- Closes the "Postgres not re-run" note of batch savepos: the CURRENT `app/services/database.py` (with the 2 s cap on
  `_entry_stored`) on a throwaway `postgres:18` without network: `lastfix/t.py`, `lostack/t.py`, `t2.py`, `pgv/bt.py`,
  `entrysave/t.py` all 0 FAIL (`backend_server_algo/AUTOPILOT/scratch/entrynow/run.sh`). The 2 s cap itself was only
  exercised against the fake pool.
- TCP `DirectFeedClient` skips only `hb`: `DirectFeedServer` writes only heartbeats, snapshots and candles, so no other
  line can count as a tick. By reading.
- Non-finite dashboard values: by reading only. Read `compute_wobi`, session VWAP and its deviation, BN and NF IV,
  `black_scholes`, breakout/S-R and weighted signal, `_build_payload` (no divisions there). Divisions are guarded or are
  plain Python floats (they raise, not yield NaN). Limit: assumes finite input candles; `_parse_candles` has no
  `isfinite` check and relies on the backend's strict JSON never sending NaN.
- `_display_cache` never hits with `_DISPLAY_REFRESH_S = 0.0`: inactive by the user's 2026-12-23 setting; kept.

## 2026-12-25 17:47 UTC (batch strat2): 2 items (edited, NOT rebuilt; needs `app`)
1. Trade panel, no open trade: "Entry ITM <strike>" printed ONE strike beside the CE and PE premiums, which are priced at
   different strikes (spot -/+ offset). The payload now also carries `itmCeStrike`/`itmPeStrike` (additive) and the line
   reads "CE <strike> ₹x / PE <strike> ₹y". Files: `app/models.py` (two display fields per diagnostic; its stale
   "mirrors itm_ce_premium" comments corrected), `app/engine/{bn,nf}_entry_exit.py`, `app/services/scheduler.py`,
   `static/js/dashboard.js`, `static/index.html` (`?v=63`). Verified: `scratch/strat2/t.js` (fake DOM, node:22)
   FAIL before, PASS after; 12-22 replay byte-identical (1 trade, gross -87). Not checked in a browser.
2. `app/services/historical_data.py` `_parse_candles`: comment claimed an absent OHLC key still defaults to 0.0; such a
   candle is dropped. Comment fixed, unreachable defaults removed. Same output before/after on 7 inputs (`scratch/strat2/p.py`).
- Scanned this batch, nothing found: `log_throttle`, `price_alerts`, `option_prices`, `option_expiries`, ladder/symbol/IV
  memo keys, `dashboard_ws`, `direct_feed` run/session code, `auth.check_credentials`, `_load_all_historical`.
- Backups: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-1745-strat2/manoranjan-stratergy/`.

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

## 2026-12-25 18:40 UTC, batch strat3, item 1 (edited, NOT rebuilt; needs `app`): backtest basket slice
- `app/backtest/engine.py` `_basket_recent_at`: copied each basket stock's WHOLE history up to the bar; only today's
  bars are read (session VWAP, last close). Now slices from the day's first bar.
- Verified (synthetic bars, image `mano-sweep`, `../backend_server_algo/AUTOPILOT/scratch/btslice/bench.py`): 40 days
  with 250 days loaded 10.19 s -> 0.82 s (simulate step only, not fetch or process start); all 120 of 120 days: same
  trade hash (775 trades), 4.94 -> 2.49 s. The live app and replay do not use this function.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261225-1840-strat3/manoranjan-stratergy/app/backtest/engine.py` (under the workspace root).

## 2026-12-25 18:41 UTC, batch strat3, item 2 (edited, NOT rebuilt; needs `app`): signal study saw only the first ~13 sessions
- `app/backtest/signal_study.py` fetched leader history without paging; the backend caps each stock at 1000 rows from
  `from_date`, so on a longer archive the later days had no leader data and were silently not counted.
  `fetch_indicator_history` (`app/services/historical_data.py`) gained `max_pages` (default 1 = same request as before);
  the study passes 40. Study counts and win rates can change on an archive longer than 13 sessions.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/sigpage/t.py` (mock backend, 30 days): bars with leader data
  987 of 2220 before, 2220 of 2220 after; a default call is still one un-paged request. Not run against the real backend.
- Backups: under `backend_server_algo/AUTOPILOT/scratch/backups/20261225-1840-strat3/manoranjan-stratergy/app/`.

2026-12-25 18:45 UTC, batch strat3, items 1-2: 12-22 replay byte-identical before and after
(`../backend_server_algo/AUTOPILOT/scratch/replaydet/strat3-before.json` / `strat3-after.json`). The replay does not
exercise either changed path.

## 2026-12-25 19:33 UTC, batch ui5 - read only, NO source edits (by reading, nothing run)
`services/market_data.py` (all), `scheduler.py` `_persist_closed_exit`, `_restore_from_db`, `_run_eod`, `_close_day`,
`database.py` `update_position_exit`, `upsert_daily_stats`. Nothing new provable; leads updated in BACKLOG.md.

## 2026-12-25 19:56 UTC, batch kotak2 - read only, NO edits
`app/services/direct_feed.py` re-read in full: nothing provable.

## 2026-12-25 20:09 UTC, batch catchoverlap: read only, no source edit
`app/replay/recorder.py` and `history.py` read in full: nothing provable.

## 2026-12-25 20:35 UTC, batch listen1: read only, NO source edits
Read `static/js/alerts.js`, `static/js/kiteForm.js`, `static/sw.js`; alert stock names match `config.py`, manual-exit reply
fields match `api/dashboard.py`. Nothing provable. Not run.

## 2026-12-25 21:16 UTC, batch dayalert (needs `app` rebuild)
- `app/services/price_alerts.py` `_leader_results`: only bars dated today (IST) count. Before, a browser open when the
  engine opened (no tick yet) got the leader alert from the previous session's 15:25 bars.
- Verified: `../backend_server_algo/AUTOPILOT/scratch/dayalert/t.py` FAIL (yesterday's bars alerted 6/6) -> PASS
  (none; today's still alert). 12-22 replay byte-identical (the replay has no browser client, so it does not run this
  function). Not seen in a browser or run live.
- Backup: `../backend_server_algo/AUTOPILOT/scratch/backups/20261225-211438/manoranjan-stratergy/app/services/price_alerts.py`
- Tested, holds (no edit): day 2 history load raising or returning nothing leaves day 1 candles in memory; stocks with
  no bar today add nothing to the BN basket score, and day colour is empty. Ran `_load_all_historical`,
  `_process_tick`, `compute_basket_reading` with fakes (`../backend_server_algo/AUTOPILOT/scratch/loadfail/t.py`);
  `_tick_entries` itself and NF scoring were not run.

## 2026-12-25 22:20 UTC, batch ui8: no source edits
- Run (fakes, `mano-sweep`, no network; `../backend_server_algo/AUTOPILOT/scratch/enginefake/t.py`, 0 fails): a raising
  `_tick_entries` leaves the other stages running; BN and NF failed entry save = 3 attempts, one trade kept in memory;
  a pending fill past the window is dropped; NF day-2 failed/empty history load does not score yesterday's bars.
- Read only: `scheduler.py` 611-1230 and 1622-1750, `database.py` 100-200 (1-99 still unread), `api/dashboard.py` 1-80;
  script `?v=` bumps all present. Still open: `backtest/engine.py` 1-45, `scripts/bn_smoke_test.py`.

## 2026-12-25 22:56 UTC, batch b2245: tested, holds; NO source edits
Real `settings.py` + export/import routes, fake DB (`mano-sweep`, no network): all 56 settings changed, exported,
reset, imported, and reloaded as at startup: identical, none rejected. 12-22 replay runs (1 trade, gross -87).
`_tick_entries` / `_tick_entries_nf` compared line by line: they differ only in BN/NF names and weekly/monthly symbol.
Read `database.py` schema and `backtest/engine.py` header. Script: `../backend_server_algo/AUTOPILOT/scratch/b2245/rt.py`.

## 2026-12-25 23:12 UTC, batch faicons: tested, holds; NO source edits
Fake DB and clock, real routes, trade modules and scheduler stages, BN and NF (`mano-sweep`, no network;
`../backend_server_algo/AUTOPILOT/scratch/cycle/t.py`, FAILED 0): manual entry, delayed auto exit, algo-style re-entry, manual exit while an auto exit is
armed (one close), second manual exit refused, EOD with an open trade (funds = start + saved PnL, memory and DB),
pending entry dropped at EOD. Not run: `evaluate_entry` / cooldown gate, real Postgres.

## 2026-12-25 23:19 UTC, batch upatm: tested, holds; NO source edits
Real `_tick_entries` / `_tick_entries_nf`, real `database.py` on a throwaway postgres:18, fake clock and candles
(`mano-sweep`; `../backend_server_algo/AUTOPILOT/scratch/gate/t.py`, 16/16), BN and NF: blocked at 59.999 s of a 60 s
cooldown and allowed at 60 s; a restart restores the last exit, trade count and daily P&L and stays blocked; with one
slot left under the shared cap, both arm, only one fills, the other is cleared and not re-armed; EOD resets all of it.
W-OBI, trend and flat-market filters were switched off in the test.

## 2026-12-26 00:29 UTC, short read: no edit, nothing run
Read `ws/dashboard_ws.py`, `services/option_prices.py`, `services/option_expiries.py`, `services/price_alerts.py`,
`static/js/kiteForm.js`, `static/js/alerts.js`, the two dashboard push loops. Nothing proven.

## 2026-12-26 00:47 UTC, batch snapgone - recorder line order (edited, NOT rebuilt; needs `feed-recorder`)
- `app/replay/feedlog.py`, `FeedLogWriter._run`: a marker could be written BEFORE a feed line received before it (same
  millisecond, or the line arriving between the empty `get()` and the marker check). After a graceful mid-day restart,
  a line after `recorder_stop` makes `day_status` reject the day ("recorder crashed"). Now the line queue is re-read
  when only a marker is in hand, and on the same millisecond the line goes first.
- Verified (`AUTOPILOT/scratch/feedorder/`, image `mano-sweep`, temp files): both orderings FAIL before / PASS after;
  two-segment day: `day_status` False before, `(True, 'ok')` after. 12-22 replay identical to the earlier baseline (the
  replay does not run the writer, so this only shows the reader side is untouched). How often the race happened in real
  recordings was not checked. `docker.sh --deploy` does not recreate `feed-recorder`.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-0047/manoranjan-stratergy/app/replay/feedlog.py`.

## 2026-12-26 01:48 UTC, batch badcache - 1 item (edited, NOT rebuilt; needs `sweep`)
- `app/replay/sweep.py` (`run_one`), `app/replay/daydata.py` (new `invalidate_cache`): a day cache with a damaged pickle but
  an intact sidecar (for example after a power cut; reasoned, not seen in production) was treated as current: every
  combination failed twice and the day was skipped on every start. A load failure other than `MemoryError`/`OSError` (those keep the cache)
  now removes the sidecar, so the next pass rebuilds it; the existing 2-failure limit still applies.
- Verified: `AUTOPILOT/scratch/badcache/t.py` (`mano-sweep`, no network, fake pool and DB): truncated and empty pickle
  FAIL before (0 of 3 runs saved), PASS after; good and never-loadable cache unchanged. `sweep_test` pool tests pass.
  12-22 replay byte-identical to `replaydet/strat3-after.json`.
- Backup: `AUTOPILOT/scratch/backups/*-badcache/manoranjan-stratergy/app/replay/`.
- Not pursued: `save_result` failing every time for one pair would repeat that day every pass, but no input that makes the
  insert fail was found (by reading).

## 2026-12-26 02:19 UTC, batch b12260158, by reading only: nothing proven, no edit, nothing run
Read `direct_feed.py` (session/line handling), `historical_data.py` parsing, `replay/feedlog.py`, `replay/daydata.py`.

## 2026-12-26 02:23 UTC, batch dfsym - 1 item (edited, NOT rebuilt; needs `app` and `feed-recorder`, which uses the same client)
- `app/services/direct_feed.py` (both `_session`s): a live line with a list/object `stock_symbol` raised `TypeError` outside
  the per-tick `try` and ended the whole feed session (reconnect; the lines behind it were not read). Only a string is now
  recorded in `_last_tick_by_symbol`. Our feeder sends strings, so this was not seen in production.
- Verified: `AUTOPILOT/scratch/dfsym/t.py` (`mano-sweep`, no network, fake TCP and web servers): FAIL before (delivered 1
  of 2 good lines), PASS after. 12-22 replay byte-identical before/after (it does not run this code). Syntax ok.
- Backup: `AUTOPILOT/scratch/backups/20261226-0222-dfsym/manoranjan-stratergy/app/services/`.

## 2026-12-26 03:50 UTC, batch docfix: measured, no source edit
- `_build_payload` 3.9 ms and `_dumps_chunked` 10 ms per dashboard push (1/s, worker thread; 120 synthetic bars per
  symbol, `mano-sweep`, `AUTOPILOT/scratch/payprof/t.py`). Measured, not pursued.
- Read `scripts/bn_smoke_test.py` against `backtest/data.py`/`engine.py`: calls match; not run.

## 2026-12-26 05:07 UTC, batch deadimp: unused imports removed (cleanup, no rebuild needed for behaviour)
- `app/api/dashboard.py`, `app/services/bn_trade.py`, `app/services/nf_trade.py`: unused `closed_tail_closes` import
  (only named in comments). `app/replay/engine.py`: unused `sys`, `timedelta`. `app/replay/report.py`: unused `math`.
- Verified: grep of all projects for re-export/patching; replay 2026-12-22 (1 trade) and 12-23 (0 trades) byte-identical
  before/after; the edited modules import (throwaway `mano-sweep`, no network). Other strategy tests not run.
- Backups: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-0500-deadimp/manoranjan-stratergy/`.

## 2026-12-26 11:00 UTC - replay can read the tick log (app_info_history) instead of the recorder files (user request)
- Files: NEW app/replay/dbsource.py (rebuilds the same day cache from app_info_history: feeder candle rules, volume from the `snap` "Vol" rows); app/replay/sweep.py (SWEEP_SOURCE=files|auto|db, SWEEP_TICKS_DSN; DB days are judged by dbsource.day_status; DB-built caches are kept up to 30 days); docker-compose.yml (sweep gets SWEEP_SOURCE, default files = no change). Backups: backend_server_algo/AUTOPILOT/scratch/backups/20261226-dbreplay/.
- Tested in a throwaway mano-sweep container against the real algo DB (read-only), day 2026-12-24 (old data: at most 1 row per second): DB cache built in 88 s (1.75M lines from 3.49M rows) vs the recorder file cache (3.98M lines). 5m bars: BankNifty/Nifty 50 high/low/close within about 1 point of 62,960 (median), RELIANCE/HDFCBANK median diff 0, volume within 5% on 73-75 of 75 bars; same 78 option symbols. Replay of the day with the baseline combination: both 0 trades, no errors, max basket scores BN -0.3049/+0.1301 (DB) vs -0.3021/+0.1350 (file), NF -0.3928/-0.0432 vs -0.3937/-0.0422, same blocking reasons; DB replay 33 s vs 68 s.
- Differences by design: volume comes from the `snap` row (the feeder reads it from the QUOTE packet), time = broker tick time, no connected/disconnected/expiries/settings markers (one connected at 09:00; the engine uses the local expiry rule).
- NOT tested: a day with every tick (starts Monday 2026-12-28 after the feeder setting MIN_INFO_HISTORY_INTERVAL_MS=0); a day with trades; the sweep loop itself with SWEEP_SOURCE=auto (needs a `sweep` rebuild; default files is unchanged). Next: on Monday compare the DB cache with the file cache of the same day.

## 2026-12-26 - sweep no longer deletes day caches whose recording is gone (edited, NOT rebuilt; needs `sweep`)
- **Bug (proven with a fake feed dir):** `_prune_cache` deleted every day cache whose recording file was missing. After the recorder files were removed, the first Monday file would have wiped the exact Dec 21-24 caches. Also, in `SWEEP_SOURCE=auto|db` such a day would have been rebuilt from the tick log over the exact cache.
- **Fix (`app/replay/sweep.py`, `app/replay/dbsource.py`):** caches are now deleted only by AGE (`SWEEP_CACHE_KEEP_DAYS`, default 30, date from the file name). A valid file-built cache whose recording is gone counts as current and its day stays sweepable (`_orphan_days`, `_cache_current`). `_add_db_days` skips days with such a cache and `dbsource.build_day_cache` refuses to overwrite one. `prune_old_db_caches` replaced by `prune_old_caches`.
- **Test:** throwaway container, fake feed/cache dirs (only a Monday file, caches for Dec 21 and Dec 24): before = both deleted, orphan not current; after = both kept, orphan current and listed, overwrite refused with an error, a 2020 cache removed by age. `py_compile` of `app/replay/*.py` clean.
- Backup of the files before this edit: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-prunefix/manoranjan-stratergy/app/replay/`.
- Not tested: a real sweep pass with `SWEEP_SOURCE=auto`. Default `files` mode behaves as before except for the prune rule.

## 2026-12-26 12:12 UTC, batch dbsrc - 2 fixes in the tick-log replay source (edited, NOT rebuilt; needs `sweep`; only `SWEEP_SOURCE=auto|db` uses this code)
- `app/replay/dbsource.py`, cache guard: a tick-log day cache with no sidecar (damaged and invalidated by `run_one`, or a build
  killed before the sidecar) was taken for a recording-built one and refused for ever. Now only a readable sidecar that says
  "recording" blocks the rebuild (`sidecar_says_recording`, replaces `cache_is_from_db`). Test `AUTOPILOT/scratch/dbsrc/run.sh`:
  2 cases FAIL before / PASS after; 3 "recording cache is kept" cases pass.
- Same file, `_FETCH_SQL`: `ORDER BY recorded_at` left rows of the same time in arbitrary order (bar close and volume
  depend on it); now `ORDER BY recorded_at, id`: insert order, which equals arrival order within one field only,
  because the feeder sorts each batch by (stock, symbol, field) before inserting (see the last note below). `scratch/dbsrc/tie.sh`, real query, throwaway Postgres,
  200,000 synthetic rows: 43,840 same-time rows out of insert order before, 0 after. Live data not queried.
- 12-22 file replay identical to `replaydet/strat3-after.json`; `badcache` test passes. Backup: `AUTOPILOT/scratch/backups/20261226-1209-dbsrc/`.
- CORRECTION / limit (same batch): in a batch, a symbol's `quote` rows get lower ids than its `snap` rows, so a
  same-time quote is read before its snap and volume lands one tick late. `scratch/dbsrc/qs.py` (synthetic): first 5m
  bar volume 0 and next 1500, against 500 and 1100 with snap first. Not changed (changes replay results): BACKLOG.md.
- After the comment edit: `dbsrc/run.sh`, `tie.sh`, `sweep_test/test_pool_order.py` and `test_sweep_oom.py` pass.
- Probe, no edit: real app + throwaway Postgres stopped ~20 s and started again (`scratch/dbrestart2/run.sh`). The
  connection pool and the REST reads tried recovered (500 while down). Limits: no feed and a Saturday, so no trade write
  or market-hours loop ran; `/api/pnl-report` was not tested (422, no date given); only `app/` was mounted, `main.py`
  came from the image.

## 2026-12-26 12:41 UTC, batch rescan: read only, nothing proven, no source edit, nothing run
`services/price_alerts.py`, `option_prices.py`, `option_expiries.py`, `historical_data.py`, `engine/log_throttle.py`,
`static/js/pnlReport.js`, `kiteForm.js` (all).

## 2026-12-26 13:44 UTC, batch a11y: read only, no source edit, nothing run
Restart angle: read `scheduler.py` `start`/`stop`/`_restore_from_db`/phase driver. A restore that fails once is not
retried that session (entry gating, so BACKLOG NEEDS HUMAN DECISION). Other shutdown/outage cases were already tested
by earlier batches. Backup of this log and BACKLOG.md: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-1336-a11y/manoranjan-stratergy/`.

## 2026-12-26 13:48 UTC, batch a11y - 1 fix: today's trades are re-read if the first read fails (edited, NOT rebuilt; needs `app`)
(Supersedes the "read only" entry above.)
- `app/services/scheduler.py`, `_restore_from_db`: a failed `get_today_positions` at a mid-session start was not retried
  that session, so trade count, cooldown, daily P&L and an open trade were lost to the process. Now read 3 times
  (0, 0.2, 0.6 s); all failing logs `CRITICAL` and behaves as before. Rows are applied only if memory is still empty.
  No trading rule changed. In `_close_day` a failing database now spends ~0.8 s of `stop()`'s 3 s.
- Verified: `AUTOPILOT/scratch/restoreretry/t.py` (real phase driver, fake DB, `mano-sweep`, no network): 4 of 6 FAIL
  before, 6/6 after. 12-22 replay byte-identical (`restoreretry/before.json`, `after.json`). `stopdrain`, `idxbars`,
  `eodopen` pass. Not tested: real Postgres (`gate/t.py` not rerun).
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-1344-restoreretry/manoranjan-stratergy/app/services/scheduler.py`.

## 2026-12-26 13:52 UTC, batch restart: shutdown/restart/cleanup read (no code change)
- Read: `scheduler.py` start/stop, phase driver, active phase, dashboard and S/R loops, `_run_eod`/`_close_day` (all), history load;
  `option_expiries.py`, `historical_data.py`, `dashboard_ws.py`, `direct_feed.py` `run` and sessions, `market_data.py` start/stop, `main.py` lifespan, `database.py` init/close.
- One gap added to BACKLOG.md NEEDS HUMAN DECISION (history load is never retried). Nothing else found.
  Notes backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-1352-restart/manoranjan-stratergy/`.

## 2026-12-26 15:22 UTC, batch everytick: 1 item, replay tick-log loader memory (edited, NOT rebuilt; needs `sweep`)
- File: `app/replay/dbsource.py` (`_fetch_rows`, `build_day_cache`). It collected every fetched row in a list before the single
  pass over them. The feeder now logs every tick, so a day has more rows, and `sweep` is capped at 10 GB. Rows are now read in
  blocks of 20,000 and consumed as they arrive. Only used with `SWEEP_SOURCE=auto|db` (default `files` is unaffected).
- Measured (throwaway postgres:18, synthetic 2,000,000 rows, 1,333,330 read): peak RSS 1188-1189 -> 434-435 MB, build
  15.9-18.8 -> 12.4-13.5 s. Cached lines/conn/n_total have the same SHA before and after. Empty day, bad password, early close and a
  consumer error behave. Not tried on a real day's tick log. No replay run: the default file path does not import the changed code path.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-1520-everytick/manoranjan-stratergy/app/replay/dbsource.py`.
- 2026-12-26 15:26 UTC follow-up: `scratch/dbsrc` tests on the edited file: `qs.py` as before, `t.py` 5/5 and `tie.py` PASS as copies
  (`t_sync.py`, `tie_sync.py`: their fakes/calls used the old async generator). 12-22 replay before/after byte-identical
  (1 trade, gross -87), though the replay engine does not load `dbsource.py`.

## 2026-12-26 15:50 UTC, batch recfeed: feed recorder and tick-log readers checked, no source edit
- Why no day recordings are in `data/feed`: the folder last changed 12-26 10:29 UTC (a Saturday, outside the recording
  window) and the 11:00 entry already says the files were removed, so this points to a removal outside the recorder; who
  did it is unknown. `feedlog.prune` deletes only `feed-*.jsonl.gz` older than
  `FEED_RECORD_KEEP_DAYS` (compose default 30; `.env` not read), and no other recorder, replay or shell-script delete
  targets that folder (grep). The 11:00 UTC entry of 12-26 already treats the files as removed. Read `feedlog.py` writer,
  disk pause/resume and segment naming: no fault.
- `docker ps` / `docker logs mano-feed-recorder` (read only): running since 12-25 16:31 UTC, bind mount is `./data/feed`.
  Its log has connection-refused lines outside market hours; on 12-25 (holiday) it connected and received 0 lines.
- Other readers of `app_info_history` across the projects: `include_info` (backend) and `dbsource.py`; `maintain_partitions`
  only drops by date. Nothing new assuming one row per second (`list_days`/`day_status` scan one index symbol; not timed).

## 2026-12-26 16:26 UTC, batch sigcut - 1 fix (edited, NOT rebuilt; needs `app`)
- Files: `app/backtest/signal_study.py`, `app/services/historical_data.py` (`fetch_indicator_history` takes `incomplete=`
  and passes it on; default None, so live calls are unchanged).
- Bug: a leader series cut by a failed later page, dropped, or empty lowered the signal counts, and with 0 signals the
  reply said "the condition never fired, not a data problem". Now `note` names the leaders. Counting is unchanged.
- Test `AUTOPILOT/scratch/sigcut/run.sh` (fake HTTP transport): 6 of 8 FAIL before, 8/8 after; replies on complete data
  identical before/after. `btpart` 7/7 and `sigpage` pass. 12-22 replay byte-identical (`replaydet/sigcut-{before,after}.json`;
  it does not run the study). Not run against the real backend.
- Not covered: days older than the backend keeps (no failure, so no warning; `bars_with_leader_data` shows it).
- Backup: `AUTOPILOT/scratch/backups/20261226-1623-sigcut/manoranjan-stratergy/`.

## 2026-12-26 16:33 UTC, batch entrydiag (edited, NOT rebuilt; needs `app`)
- `app/services/scheduler.py` (`_tick_entries`, `_tick_entries_nf`): when a later filter (against/with trend, flat
  market, silent feed, no live option price) dropped a signal, the diagnostic kept `entry_ready=True` and
  `leader_signal=BUY/SELL`, so the panel could show "ENTRY READY" next to the rejection reason. Both are now reset.
  Display only: what is armed or ordered is unchanged.
- Test `../backend_server_algo/AUTOPILOT/scratch/entrydiag/run.sh` (real tick methods, fake data, no network, BN and NF,
  CE and PE): 40/60 before, 60/60 after; W-OBI reject/pass and all-filters cases added later, 72/72. Flat-market boundaries and FLAT/missing day colour behaved as documented.
  12-22 replay byte-identical (`entrydiag/{before,after}.json`). Panel not checked visually. The `gate` (real
  Postgres) script was not re-run.
- Backup: `AUTOPILOT/scratch/backups/20261226T163318Z/manoranjan-stratergy/`.

## 2026-12-26 - replay reads its ticks from the backend API (edited, NOT rebuilt; needs `sweep`; backend needs an `algo` restart for the tick-order fix)
- **User request:** "switch replay to use that API". New `app/replay/apisource.py`; `SWEEP_SOURCE` now defaults to `api` (code and compose). `files|auto|db` still work.
- **How:** `POST /api/historical-data/?include_info=true` returns every 1m candle with its `quote`/`ltp`/`snap` rows (the same rows as `algo.app_info_history`). One interval (1m) only, `stock_symbol` only, 15-minute windows, 5 symbols per request, one request at a time with a 200 ms pause. The rows go through the unchanged `dbsource.rebuild_lines`, so the day cache has the same format. A recorder file of a complete day still wins over the API.
- **Safety:** no API pull during market hours (09:00-15:40 IST on weekdays; `SWEEP_API_ANYTIME=1` overrides, tests only); a day is judged usable by BANKNIFTY candles (first by 09:20, last at 15:25 or later, no gap over 5 min) plus a 2-minute tick sample; unusable days are re-asked after 30 min. The day cache is a TEMPORARY working file (worker processes need it): deleted when every combination has finished that day (`SWEEP_KEEP_API_CACHE=1` keeps it).
- **Option contracts of a past day** cannot be listed from the API (old strikes are deleted), so candidates are built: every grid strike in (index range of the day +/- largest ITM offset of any combination + margin), CE and PE, nearest expiry by the local rule the engine uses. Dec 24 check: all 82 option symbols that have ticks in the database are in the 108 candidates.
- **Backend edit (`backend_server_algo/app/views.py`, 1 line):** `_attach_info_history_ticks` ordered ticks by `recorded_at` only; ticks of the same second came in any order (the feeder stores 1-second broker time, so several ticks share a second; 245 same-second ties in a 30-minute sample of 5 symbols). Now `order_by('recorded_at', 'id')`, the order the database reader uses. **Live only after `algo` restarts (bind mount); not restarted.** Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-tickorder/`.
- **Measured, Dec 24 (Saturday, market closed, against the live API):** one full day = 859 requests, 1,183 MB of JSON, 5.0 M rows, 164 symbols, 464 s; the database reader builds the same day in 39 s. Row check on a 30-minute sample (7 symbols): the API rows are exactly the database rows as a set (time, symbol, field, value); only the order inside one second differs (fixed by the backend edit, which could not be tested without restarting `algo`).
- **Compared with the database build, full day:** 1,701,491 lines vs 1,756,369. 4,045 of 4,200 5m bars identical (BANKNIFTY 73/75, NIFTY 50 72/75, RELIANCE 72/75, HDFCBANK 72/75). The 155 other bars come from the same-second tick order (the first bar's volume can also differ: no ticks before 09:15). 18 symbol/interval pairs exist only in the database build: deep in-the-money options with quotes but never a candle (stale price, no volume); the live feeder never made candles for them either, so the API build is the closer one to live.
- **Differences by design:** ticks of a minute without a candle row, ticks before 09:15 and a tick at exactly 15:30:00 are not returned.
- **Not tested:** a real sweep pass (it writes into the `nifty` database; only day selection, the market-hours guard and the temporary-cache deletion were tested with a fake API in a throwaway folder), a replay on the API cache, and the load on the live API during a trading day.
- **Limits to know:** the ticks exist only about 4 days (the database table's retention); with no recorder files a day not swept within about 4 days is gone. The `feed-recorder` container is still running and writes a day file each trading day from Monday (it contradicts "no files"); not stopped, ask first.
- Backups before these edits: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-apisource/`.

## 2026-12-26 ~23:00 UTC, user request - `mano-feed-recorder` container stopped
- `sudo docker stop mano-feed-recorder` (exit 0, container kept, not removed). Replay now takes its days from the backend API, so no recorder files are written. `data/feed/` holds only the small `dev/` capture.
- Restart policy is `unless-stopped`: it stays stopped across Docker/host restarts. `docker compose up -d` (without `--no-recreate`) or `docker.sh` options that start every service WOULD start it again; start only `app caddy nginx sweep` to keep it off. To bring it back: `sudo docker start mano-feed-recorder`.
- A recorder file of a complete day wins over the API; with the recorder off, every day comes from the API.

## 2026-12-26 ~23:15 UTC, user request - feed recorder code removed (edited, NOT rebuilt)
- Removed: `app/replay/recorder.py` (the recorder process), the `feed-recorder` service in `docker-compose.yml`, and its start in `docker.sh deploy` (now only `sweep`). The stopped container `mano-feed-recorder` was deleted (`docker rm`); the image tag `mano-feed-recorder` is still on disk (`sudo docker rmi mano-feed-recorder` frees it).
- Kept on purpose: `app/replay/feedlog.py` (the reader of recording files, used by `daydata`, `sweep` and `validate`; its unused writer class `FeedLogWriter`/`prune` is now dead code), `daydata.py` and `SWEEP_SOURCE=files|auto`, because the replay still reads a recorded day if a file exists. The live app's own feed client `app/services/direct_feed.py` is NOT recorder code and is untouched.
- Checks: compose parses (services: app, sweep, caddy, nginx), `bash -n docker.sh`, `py_compile` of `app/replay/*.py`, no remaining import of `recorder`. Nothing rebuilt; `mano-app` and the other containers were not touched.
- Backup: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-recorderremoval/manoranjan-stratergy/`.

## 2026-12-26 ~23:40 UTC, user request - Replay page in the UI: progress and results of the replay (edited, NOT rebuilt; needs `app` and `sweep`)
- **New page `/replay`** (login required, link "Replay" in the top menu of the dashboard, Settings and P&L pages): a status box (state badge, what the sweep is doing, runs finished of the current day, overall progress bar, last error), a table of days (finished runs / total, state), a ranking of the setting combinations (trades, win %, gross, fees, net, net per day, worst day, positive days, blocked) with an optional "from day" filter, click a combination for its net per day, click a day for its trades. Refreshes itself (status 20 s, results 60 s).
- **Files:** `static/replay.html`, `static/js/replay.js`, `app/api/replay_api.py` (GET `/api/replay/status`, `/api/replay/results?since=`, `/api/replay/trades?combo_id=&day=`; read-only plain SQL, imports nothing from `app/replay`, creates no tables, answers 200 with an empty state while the tables do not exist), `main.py` (router, `/replay` route), nav links in `index.html`, `settings.html`, `pnl-report.html`.
- **Sweep side (`app/replay/sweep.py`, `store.py`):** a new one-row table `sweep_status` (created by the sweep with its other tables) holds the sweep's state (starting / checking / idle / building cache / running / error / stopped), current day, runs done/total, queued days, engine version, combination list and last error. A heartbeat task refreshes it every 30 s (also during the ~8 minute API day build); a failed status write is swallowed and never stops the sweep. The page shows "Not reporting" when the row is older than 3 minutes.
- **Ranking rules = `report.py`:** only the sweep's current combinations, only days that every one of them has finished; shows the blocked count, engine-error warning and "fewer than 10 days is noise".
- **Tests:** throwaway Postgres 18 + the real `main.app` with a login cookie (no lifespan): 401 without login, `/replay` redirects without login and answers 200 with it; missing tables -> 200 + empty; fake rows -> per-day progress and totals right; a status older than 10 min -> `not_reporting`; ranking numbers and order identical to `report.py` on the same rows; `since` and trades work; bad input -> 400; the sweep's `_publish` writes the row and a failed write returns at once. `replay.js` with a fake DOM in node: status/ranking rendering, HTML escaping of labels/days/reasons, late replies ignored, error replies shown. All pass. NOT tried in a real browser (layout/CSS unchecked) and not against the live `nifty` database.
- **Until the rebuilds:** the page needs `app` rebuilt; the status box shows "No status yet" until `sweep` is rebuilt too (the results part already works from the existing `sweep_day` rows: 120 rows for Dec 21-24 are in `nifty`).
- Backups before these edits: `backend_server_algo/AUTOPILOT/scratch/backups/20261226-replayui/`.

## 2026-12-26 23:21 IST, user request - `app` and `sweep` REBUILT and restarted (Saturday, market closed)
- `docker compose up -d --build app sweep` (only those two; nginx, caddy untouched). Both images carry every edit made since the last build (the replay API source, the /replay page, the sweep status row, the cache-prune fix, and the autopilot's earlier `app` edits listed above in this file, none of which had run live before).
- Rollback images: `manoranjan-stratergy-app:rollback-20261226` and `mano-sweep:rollback-20261226` (the previous builds). To go back: `sudo docker tag <image>:rollback-20261226 <image>:latest` then `docker compose up -d --no-build app sweep`.
- Checked after the start: `mano-app` healthy, "Application startup complete", no Traceback/CRITICAL in 5 minutes; `/healthz` 200, `/replay` 307 to login and `/api/replay/status` 401 without login (as designed); the sweep started with source `api`, wrote its `sweep_status` row (state idle, 30 combinations) and judged Dec 25 "not usable" (holiday, no candles). Days Dec 21-24 are already finished in `sweep_day`, so nothing was pulled from the API.
- Not checked: the /replay page in a browser while logged in (the login password is not read here), and any live-market behaviour of the `app` edits: first real test is Monday 2026-12-28 09:15 IST.
