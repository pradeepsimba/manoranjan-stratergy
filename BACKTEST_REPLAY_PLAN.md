# Daily tick-replay backtest and settings sweep: plan

Status (2026-12-22): Phase 0 (recorder) deployed and recording; Phase 1 (replay engine), the first Phase 3 pieces (result tables, runner, 30-combination Stage 1, report) and the Phase 4 compose service `sweep` are BUILT and tested on Monday 2026-12-21's recording, not yet validated against a live-traded day (section 12c).

## 1. Goal

Every evening, after the market closes, replay that day's recorded market data through the real strategy code once for
each combination of settings, and save one small result row per day and combination in the database. After a few weeks,
add the rows up to see which setting values did better across many days.

Why this shape: raw ticks are kept for only 4 days (see section 3), but the result rows are tiny, so they can be kept
forever. Each day is used once, before its ticks are deleted.

Non-goals:
- Proving real-money profit. Fees and spread are simulated, so results compare settings against each other only.
- Changing live trading. The replay runs in its own process and never writes to the live tables.

## 2. What the replay must reproduce

The live engine (`app/services/scheduler.py`, `market_data.py`, `bn_trade.py`, `nf_trade.py`, `app/engine/*`) works like this:
- It receives candle-state lines from the feed: `stock_symbol`, `interval` (1m/5m), `open/high/low/close/volume`, `ltp`, `quote`, `snap`.
- A tick-driven loop evaluates entries and exits: filters, cooldown, daily cap, pending-fill delays (300 ms entry, 200 ms exit),
  the 12-second time-stop, and target and stop on the option premium.
- It prices trades from real option prices when available, otherwise Black-Scholes.

The replay must feed the SAME code with recorded input and a simulated clock, so the 12-second exits and fill delays
behave as they do live. The existing candle backtest (`app/backtest/`) cannot do this: it decides on 5-minute bars.

## 3. Data sources (what exists today)

| Need | Source | Notes |
|---|---|---|
| Intraday prices | `algo.app_info_history` (columns: stockname, stock_symbol, field = quote/ltp/snap, value text, recorded_at) | Daily partitions, kept 4 days, about 10 M rows and 4.3 GB per day. Written at most once per symbol and field per second (`MIN_INFO_HISTORY_INTERVAL_MS`=1000), so resolution is about 1 s, NOT every tick. |
| Pre-session history (volatility lookback, VWAP warm-up, day colour) | Backend history API `POST https://algo.vaangamart.com:8000/api/historical-data/` (paged, default 1000 rows, max 5000) | Only data from BEFORE the replayed moment may be used (look-ahead guard, section 9). |
| Candles | `algo.app_historical_data`, trading-symbol keys from 2026-11-20 | Only the final state of each candle, not its path through the bar. |
| Index bars | `nifty.bn_index_bars` / `nf_index_bars` | 75 bars per day since 2026-11-20. |
| Option prices | ticks of tracked CE/PE contracts in `app_info_history` | The backend poller tracks 7 strikes each side. |
| Expiries | `/api/option-expiries/` or the local rule | Past days use the local rule (as the current backtest does). |

KEY LIMIT: because `app_info_history` is throttled to about 1 s, a replay from it cannot see moves inside one second.
Target and stop touches and the first seconds after an entry will be approximate.

## 4. Improvement: record the exact feed from now on (recommended Phase 0)

Have the strategy app (or a small side process) write every feed line it receives for its symbols (about 56 stocks and
indices plus option contracts, both intervals) to a compressed file per day, for example `data/feed/YYYY-MM-DD.jsonl.gz`.
- Replay then uses exactly what the live engine saw: perfect fidelity.
- It is much smaller than the DB tick table, since it covers only the strategy's symbols. Size is NOT measured yet: measure
  on the first live day before choosing a retention period.
- It removes the 4-day limit, so any past day can be re-swept when new settings ideas appear.
- Until enough recorded days exist, the DB ticks (1 s resolution) can be used for the last 4 days.

**Phase 0 built 2026-12-18** (code in `app/replay/feedlog.py` + `app/replay/recorder.py`, service `feed-recorder` in
`docker-compose.yml`, files in `./data/feed/` = `feed-YYYY-MM-DD.jsonl.gz`, one segment per process start: `.2.jsonl.gz`, ...).
- A separate container with its own feeder connection: the trading app is untouched. Records every symbol the backend tracks
  (267 on 2026-12-18: stocks, indices, option contracts), intervals 1m+5m, each line with the receive time `r` (epoch ms), plus
  markers (`connected`, `disconnected`, `universe`, `expiries` = the broker's option expiry dates, `settings` = the strategy's `app_settings` rows and the effective values, written again whenever they change, `session_end` = a clean end of day).
- Runs only 09:00-15:40 IST on weekdays, drops (and counts) instead of ever blocking, pauses itself below 10 GB free disk.
- **Measured** (150 s read-only capture at 12:08 IST, real feeder): ~570 lines/s, 0 dropped, ~1.3 MB/min compressed =
  **~480 MB per session** (midday rate; open/close are busier, so plan for 0.5-0.8 GB). With 58 GB free and the 10 GB guard,
  keep about 30 days (15-25 GB) and delete older files, unless the disk is enlarged.
- Strike range: the backend tracks only 7 strikes each side of the money (about +-700 BankNifty / +-350 Nifty points). An ITM
  offset beyond that has NO recorded option prices, so the sweep of the ITM offsets must stay inside that range (or be marked
  Black-Scholes-only).

## 5. Design

Separate process, same code:
- `app/replay/` (new): `SimClock`, `ReplayFeed` (reads recorded lines in time order), `ReplayRunner`, `SweepRunner`.
- Replace direct wall-clock reads in the strategy path (`datetime.now`, `time.time`, `time.monotonic`, `asyncio.sleep`
  timing) with an injectable clock. Phase 1 starts by inventorying every use. The live app keeps the real clock, so live
  behaviour is unchanged.
- Each run gets its own in-memory `AppState`, a fake database service (no writes to live tables), and a collector that
  records every trade.
- Settings per run use the existing override mechanism (`cfg` thread-local and runtime overrides). Combinations run in a
  `spawn` process pool, as the existing backtest does.
- Deterministic: same input and settings give the same result, so any run can be re-checked.

## 6. Which settings and values to test (updated 2026-12-18: every value, time settings every minute)

Requirement: test EVERY allowed value of the Settings-page settings, with time-of-day settings stepped one minute at a time
(09:15 to 15:30 = 376 values).

The full cross-product is impossible. Counting min, max and step from the SPEC table in CLAUDE.md section 9 gives about
10^49 combinations (6 time settings x 376 values, time-stops x 1800, cooldowns x 300, targets and stops x 200, volatility
points x 500, and so on). So the sweep is done in two stages, not all values together.

### Stage 1: one setting at a time (every value)
Each setting is swept across its whole range while all others stay at the current live values. Runs per day = the SUM of
the value counts, not the product:

| Setting (BN and NF counted separately where they are separate keys) | Range and step | Values x keys |
|---|---|---|
| SCAN_START, CUTOFF, WINDOW1 start, WINDOW1 end, WINDOW2 start, WINDOW2 end | 09:15 to 15:30, every minute | 376 x 6 |
| Time-stop | 1 to 1800 s, step 1 | 1800 x 2 |
| Cooldown | 1 to 300 s, step 1 | 300 x 2 |
| Target (option premium Rs) | 0.25 to 50, step 0.25 | 200 x 2 |
| Stop (option premium Rs) | 0.25 to 50, step 0.25 | 200 x 2 |
| Max trades per day (shared) | 1 to 200 | 200 x 1 |
| Min-volatility points | 1 to 500, step 1 | 500 x 2 |
| ITM offset | BN 0 to 2000 step 50, NF 0 to 1000 step 25 | 41 x 2 |
| On/off filters (against-trend, with-trend, flat-market skip) | on or off | 2 x 6 |
| **Total** | | **about 8,550 runs per day** |

Invalid combinations are skipped: a window start must be before its end, a window end must be at or before CUTOFF, SCAN_START
before CUTOFF, and the two trend filters cannot both be on for one instrument.

Compute budget rule: runs per night = (time between about 15:45 and 08:00, minus a margin, with N niced workers) divided by the
measured time of ONE one-day replay. That time is not measured yet; measuring it is a required output of Phase 2. If 8,550 runs do
not fit, start coarse and refine: for example time-stop in steps of 5 to 10 s (1800 values alone is 1800 runs), then add finer
steps near the good regions on later nights. Time-of-day settings are cheap to start at every minute if the replay supports
early exit, but measure first.

### Expected run time of ONE day (ESTIMATE, not measured; Phase 2 must replace it with a measurement)
- Existing candle backtest (5-minute bars, bar-level exits): about 0.1 s per day (documented: ~250 days in 28 s with processes).
- Tick replay, naive (one engine pass per recorded event, as live): the strategy's ~80 symbols produce roughly 1 to 4 million recorded
  rows per day (the whole database table has ~10 M rows per day for ~650 symbols; this is a guess for the subset), and one engine pass
  costs about 0.5 ms, so roughly 10 to 30+ minutes per run. Too slow.
- Tick replay, with engine passes batched per 100 ms of simulated time (about 225,000 passes for a 6.25 h session): roughly 2 to 5 minutes
  per run.
- Tick replay, with shared precomputation (prices -> candles -> VWAP/score timeline computed ONCE per day and reused by every setting
  combination; each run then only simulates entries, fills and exits): a guess of 5 to 30 seconds per run.
- **CORRECTED 2026-12-18: there is no night.** The machine is ON only 09:00-16:00 on weekdays (it powers off automatically), so the
  sweep runs DURING market hours as a low-priority job on 4 cores (the live feeder/strategy keep priority): about 7 h x 4 cores =
  ~100,000 core-seconds per trading day at most, and less while the live system needs CPU. At 3 minutes per run that is ~550 runs; at
  15 seconds ~6,500 runs. The full Stage 1 list (about 8,550 runs) therefore does not fit in a day even with shared precomputation:
  a day's sweep (about 3-18 h on 4 cores) can fall behind and the backlog of unswept days would grow. Start with a SMALL Stage 1
  (coarse steps, few settings) and size it from the measured run time. Treat all numbers as +/- 3x until measured.

### Stage 2: small joint grid, only where it matters
After enough days of Stage 1, take the 2 or 3 settings whose curves actually move and run a small grid around their flat good
region. Target and stop MUST be varied together because they interact (the stop level changes how often the target is reached).

### Deliberately NOT swept
- Alert thresholds and consensus counts: they never affect trades.
- Starting funds: only scales the paper account.
- Execution-simulation parameters: spread penalty, entry and exit fill delays, fill max wait, the real-price switch and its max age
  (about 2,900 extra runs). Sweeping these only finds the most optimistic cost model, not a better strategy. A separate small
  sensitivity run can vary them to show how dependent results are on the assumption, but it must never be used to pick winners.
- Fixed-in-code values (score threshold 0.30, agreeing weight 0.60, W-OBI, lot sizes): static, restart-only; add later if wanted.

### Overfitting warning
With thousands of values over about 20 days, neighbouring minutes are nearly the same test and the single best value will mostly be
noise. Read smoothed curves (is the whole region around a value good?), look for plateaus, and confirm on hold-out days (section 11).

## 7. Results tables (in the `nifty` database)

- `sweep_combo(combo_id, params jsonb, created_at)`
- `sweep_day(run_date, combo_id, trades, wins, gross, fees, net, max_drawdown, avg_hold_s, data_source, engine_version, created_at)`, unique on (run_date, combo_id)
- optional `sweep_trade(run_date, combo_id, instrument, direction, entry_ts, exit_ts, entry_premium, exit_premium, outcome, pnl)` for the best and baseline combinations only

Fees use the same cost model as `/api/pnl-report` (`_trade_costs`), so replay and live numbers are comparable.

## 8. The sweep job (REVISED 2026-12-18: not nightly; resumable, runs while the machine is on)

- Its own compose service with `restart: unless-stopped` (starts by itself after the machine boots at 09:00) and `cpus: "4"`; every worker
  process niced to the lowest priority.
- On start: find the oldest recorded day that is COMPLETE (`feedlog.day_status()` is True: first connect by 09:20 IST, ends with `session_end` (earlier segments with a graceful `recorder_stop`), no dropped lines, enough lines, little disconnected time before 15:30) and not fully swept, and work
  through its list of combinations. The weekdays-only machine means "yesterday" is simply the last trading day with a recording.
- Each finished (day, combination) is upserted to `sweep_day` immediately, so a power-off at 16:00 loses only the runs in progress; the next
  morning it resumes at the first missing (day, combination), then moves to the next recorded day. Nothing recorded = it idles.
- Idempotent per (date, combo); safe to re-run. One combination per process (the AppState singleton and module-level `cfg` overrides
  cannot be shared).
- Logs a summary line per finished day.

## 9. Correctness rules

1. Look-ahead guard: a decision at simulated time T may use only data stamped before T. History fetched from the API is cut off at the start of the replayed day; bars of the replayed day are built from replayed ticks only.
2. No writes to live tables or the broker; the replay never imports the broker client.
3. Same engine code path as live; no replay-only shortcuts in decision logic.
4. Store `engine_version` (git commit) with each row so results from different code versions are never mixed.

## 10. Validation before trusting any result

Replay days the live app already traded (for example 2026-12-09, 12-15, 12-18) with the live settings of that day and
compare against the real trade list: trade count, direction, instrument, entry and exit times, outcome, P&L. Expect small
differences from the 1 s data resolution (unless Phase 0 recording exists). Write down what differs and why. If the
replay cannot reproduce live behaviour within a stated tolerance, do not use its sweep results.

## 11. Reading the results after a few weeks

- Need at least 20 trading days before drawing any conclusion; more is better.
- Compare each combination to the baseline using the daily differences (paired), not just the total.
- Look for plateaus (neighbouring values behave similarly), not the single best cell; with 100+ combinations the best one
  is partly luck.
- Hold out the most recent days: choose on older days, confirm on newer ones.
- A combination that only wins because of one big day is not a result.
- Every number includes the simulated cost model; a winner means "better under these assumptions".

## 12. Phases

| Phase | Deliverable | Notes |
|---|---|---|
| 0 | Daily recorder of the exact feed lines (compressed) | BUILT 2026-12-18, tested on a fake feed + a 150 s real capture; deploy after 15:30 IST, then check the first full day (section 4). |
| 1 | Clock abstraction plus single-day replay from the RECORDED feed | BUILT 2026-12-22 (`app/replay/engine.py`, `daydata.py`). See section 12c. |
| 2 | Validation against 3 or more live-traded days | Tool built (`python -m app.replay.validate DAY`); waiting for recorded days on which the live app traded (Monday had none). Gate: do not trust sweep results until it reproduces. |
| 3 | Sweep runner plus results tables | BUILT (`sweep.py`, `store.py`, `combos.py`, `report.py`); first grid = 30 one-change-from-baseline combinations. |
| 4 | Resumable sweep service | Compose service `sweep` written (4 cpus, low CPU share, niced workers, 10 GB cap, restart unless-stopped). Start with `docker compose up -d --build sweep`. |
| 5 | Weekly report query or page | Ranks combinations with the rules in section 11. |

## 12c. What was built and measured (2026-12-22)

Files (all under `app/replay/`, nothing in the live app imports them): `daydata.py` (one streaming pass over a recording -> compact per-day pickle in `data/replay-cache/`, keeps ~30% of the lines: indices, the 54 stocks, option 1m lines), `engine.py` (one day x one settings combination, real `SchedulerService` stage functions on a simulated clock, fake DB/WS/feed client, one run per process), `history.py` (index bars of EARLIER days from `bn_index_bars`/`nf_index_bars`, what the live app restores at startup), `combos.py` (PINNED_BASE = live settings of 2026-12-22 + `STAGE1`), `store.py` (`sweep_combo`, `sweep_day`, `sweep_trade` in the `nifty` DB, created by the sweep itself), `sweep.py` (the resumable runner), `report.py`, `validate.py`.

Measured on Monday 2026-12-21 (a day with NO signal: basket score never reached 0.30 inside a window; live took 0 trades too):
- one run = ~105-125 s wall in "fast" mode (1 CPU, niced, while the live app ran; 131k passes, 1.8M feed lines delivered); "exact" mode (a pass on every 5m line of every stock) 510-550 s. Day cache build 145 s, 3.9M of 13.2M lines kept.
- 30 combinations x ~115 s = ~1 core-hour per day; with 3 workers ~20 min per recorded day. The 8,550-run full grid of section 6 does NOT fit in one machine-day (4 cores x 7 h = ~900 runs); grow Stage 1 in steps.
- With a loose setting (threshold 0.08, filters off) the engine produced 10 trades with sane behaviour: entries only at window start and 60 s+ after the previous exit (cooldown), exits at +12.2 s for TIME_SCRATCH (12 s stop + 0.2 s exit delay), the cap of 10 stopped trading at 10:10. Fast and exact modes produced the same 10 trades (same instrument/strike/direction, entry times within ~0.1 s) but not bit-identical premiums (pass timing differs; two exit premiums differed by 0.3 and 2.6, day gross -607 vs -627).
- Index bars after the replay equal the live app's own archive for 12-21 (35 of 36 bars identical OHLCV; the 36th is the bar the live app was restarted in, the replay's is the complete one). The live app's archive is partial on days it was restarted - the preload history for the NEXT day inherits that gap exactly as the live app does.
- Live evidence cross-check: the live app logged no `[filter]`/`[cooldown]` signal lines on 12-21, consistent with the replay's max in-window score (BN +0.10/-0.24, NF +0.16/-0.25 vs threshold 0.30). (The live app's container logs were saved to `data/live-logs/` before the 12-22 rebuild.)

Things to know when reading results:
- The stored `settings` marker comes from the RECORDER's own reading of `app_settings` (defaults + stored rows), not from the live app's startup validation. On one earlier day the live app's window 2 ran about 13:45-14:45 while the stored rows said 14:44-14:45; the sweep therefore does NOT use the recorded settings: every combination is PINNED_BASE + changes (see `combos.py`).
- No stock history is loaded (the strategy's VWAP uses today's bars only); index history comes from the archive tables (`< day`, no look-ahead). Expiries come from the recording's `expiries` marker.
- Combinations whose ITM offset needs strikes the backend does not track show `no_price_passes > 0` / "blocked" in the report: not a trustworthy "no trades".
- Acceptance check still open: `python -m app.replay.validate <day>` on a recorded day on which the live app traded (same instrument/strike/direction, entry within 2 s). Do this before believing any ranking.

## 12b. Phase 1 design notes and traps (added 2026-12-18; each one gives a plausible but WRONG result if missed)

Approach: do not re-implement the strategy. Run the real code: `SchedulerService`'s four stage methods (`_tick_exits`, `_tick_exits_nf`,
`_tick_entries`, `_tick_entries_nf`) plus `MarketDataService._on_direct_tick`/`_process_tick`, in a worker process with a simulated clock,
a fake DB and a fake dashboard manager. One setting combination per process (the `AppState` singleton and `cfg` overrides are global).
Never call `start()`, `_run_eod()` or `_tick_alerts()`; send worker stdout to /dev/null (per-pass prints would dominate the run time).

1. **Clock.** Patch `scheduler._now` and the `time` module that `market_data` and `option_prices` use. `option_prices.py:38`
   (`time.time() - ts > max_age_s`) is the real-price age check: left unpatched every option price looks months old and every signal is
   dropped as "No recent live broker price" (zero trades, no error). Also check `option_expiries.py` and `historical_data.py` for wall-clock use.
   Seed `option_expiries._CACHE` for the replayed day from the recording's `expiries` marker (a past-dated lookup otherwise falls back to the
   local rule, which only knows 2026 holidays).
2. **Do not call `_run_active_phase`** (it waits on the real clock). Drive it: apply every line with `r <= t` through `_on_direct_tick`; run
   one pass in live order (BN exit, NF exit, BN entry, NF entry, `_tick_atm_watch`); schedule the next pass at the later of `t + TICK_MIN_PASS_MS`
   and the next line's `r`; if no line arrives within `TICK_EVAL_INTERVAL_MS`, run a timer pass anyway (12 s time-stop, fill max-wait); compute
   the phase from simulated time; at 15:30 only force-close open trades.
3. **Feed-health gate.** Without `DIRECT_FEED_ADDR` in the worker, `_is_direct_only()` is False and `live_feed_ok()` is always True (the 15 s
   index-silence block never fires). Set a dummy address and install a fake `_direct_client` whose `connected` follows the recorded
   `connected`/`disconnected` markers and whose `symbols_fresh` uses simulated time.
4. **Match what live was subscribed to.** The recording holds ~270 symbols; live saw only the 56 stocks/indices plus its option ladder, ATM pair
   and held contract. Feed only those (let `_tick_atm_watch` drive `_option_symbols`, stub the network side of `set_option_ladder` /
   `set_*_atm_watch`), and when a symbol is added feed a synthetic snapshot built from its last recorded line (live gets a snapshot stamped at bar
   start for a new symbol). Otherwise the replay has fresher option prices than live had and takes extra trades.
5. **Look-ahead in the warm-up.** For day D: REST history with `to_date` = the previous trading day; index archive filtered to `start_time < D`.
6. **Settings.** Use the recording's `settings` marker (`effective` = code defaults + static numbers + stored rows) for D, not today's rows.
   Only days where `feedlog.day_status()` is True are valid.
7. **Acceptance check for Phase 1.** Replay one combination with the day's recorded settings and compare with that day's `positions` rows: entry
   times, direction, strike, exit reason. Before a full day exists, smoke-test on `data/feed/dev/capture-2026-12-18-1208-150s.jsonl.gz` (150 s of
   real feed) and on the partial 2026-12-18 afternoon recording.
8. **Runner.** Its own compose service (`restart: unless-stopped`, `cpus: "4"`), workers niced, results upserted per (day, combination).

## 13. Risks and limits

- Tick resolution (about 1 s) until the exact-feed recorder has data.
- The engine reads the wall clock in many places; the refactor must not change live behaviour. Mitigation: injectable clock with the real clock as default, plus tests that the live path is unchanged.
- Compute time per combination per day is not measured; with several hundred combinations it may need limits or fewer symbols.
- Disk: raw ticks stay at 4 days; the recorder adds a small compressed file per day (size to be measured).
- History API must be reachable when the job runs; cache the fetched pre-session data per day.
- Option contract ticks exist only for contracts the backend tracked that day.
- Results do not prove profit; they rank settings under simulated costs.

## 14. Open questions for the owner

1. Which Stage 1 settings to start with if the nightly run time does not fit all of them (section 6)?
2. Disk budget for the exact-feed recorder (suggest measuring one live day first)?
3. Should the nightly job run on this machine or on the second machine?
