# Strategy app backlog (autopilot)

## Open
- FIXED in batch sigstudy (needs `app` rebuild): the BN signal study scored the next recorded bar as "T+1" across a gap.
- FIXED in batch stratapply (needs `app` rebuild; fake-pool test only, see PROGRESS.md): a saved backtest run could end
  as `error`. lastfix's entry-save patch is also applied (batch savepos, needs `app` rebuild; do not re-apply).
- FIXED in batch feedredact (see PROGRESS.md): the web feed's reconnect log printed the full URL for a username-only
  address.
- Not pursued (batch feedredact, by reading): `bn/nf_atm_*_ltp` (`market_data.py`, display only) has no older-tick check
  like `opt_ltp`; snapshots after a live line are already dropped (`_stale_snapshot`), no reachable rollback was shown.
- Comment only: `historical_data.py` `_parse_candles` says an absent OHLC key still defaults to 0.0; `n.get(k) is None`
  drops that candle too.
- FIXED in batch lostack (see PROGRESS.md): a retried entry save could store the trade twice; a retried exit save
  after a committed exit never wrote the funds.
- FIXED in batch repwarn (see PROGRESS.md): the sweep report's engine-error warning counted retired combinations and
  days before `since`.
- FIXED in batch p58: `O: C:` line erased by live ticks; batch ocTip: cell tooltip kept the old close (`?v=59`).
- (2026-12-24, pass 10: bn_entry_exit.py, nf_entry_exit.py, state.py and config.py have now been read.)
- FIXED in batch itm (see PROGRESS.md): `itm_premium` was always the CE premium, so a negative basket score showed it
  beside the PE strike. Left over: the comments at `models.py:478,542` still say "mirrors itm_ce_premium" (now "premium
  of the same side as itm_strike"); comment only.
- Related, by reading only: `dashboard.js:206-208` prints one strike beside both CE and PE premiums, which are priced at
  different strikes (spot -/+ offset). A correct line needs both strikes in the payload.
- FIXED in batch itm: `bn_entry_exit.evaluate_entry` docstring step 2 described the removed top-2 gate.
- FIXED in batch csv500 (see PROGRESS.md): `POST /api/settings/import` answered 500 for a CSV with CR-only line ends or
  a cell over 131072 characters; now 400.
- FIXED in batch itm: the signal study answered 500 for a huge `days`.

- FIXED in batch stratfuzz: NaN / lone surrogate in a request body answered 500; now 422/400 (`main.py`).
- FIXED in batch stratdb: a NUL byte in a backtest `run_id` answered 500; now 400 (`main.py`). The real `database.py`
  passed its checks on a throwaway Postgres.

## NEEDS HUMAN DECISION
- (batch sigstudy, by reading only) `backtest/engine.py` `_try_exit` resolves a trade on the next RECORDED bar with no
  time check, so across a recording gap (mid-day restart) it prices a "12 s" trade on a bar that may be hours later.
  Days are dropped only below 20 bars. Choose: keep, scratch at the entry bar, skip entries before a gap, or drop the
  day. Any change alters backtest P&L. How many gaps the archive holds was not checked.
- (batch daycache) After a stock-list change, finished sweep (combination, day) pairs are not re-run: they are skipped by
  `ENGINE_VERSION` only. Bumping it re-runs every pair. The day-cache half of this is fixed (PROGRESS.md).
- (batch daystate, 2026-12-24 ~23:2x UTC) Only when the app is NOT direct-only (`LIVE_TICKS_WS_FALLBACK=true`, or no
  usable `DIRECT_FEED_ADDR`/token): after the EOD reset zeroes `bn_index_ltp`, yesterday's last stock bar rebuilds the
  synthetic index and sets it above 0 again, and `live_feed_ok()` is True, so the "no live price yet" guards pass.
  Reproduced for BankNifty via `_process_tick` (`../backend_server_algo/AUTOPILOT/scratch/daystate/t.py`, image
  `mano-sweep`). By reading only: Spring's `LIVE_FEED_INIT` latest-row query has no date bound, so it can send that row;
  NF has the same code. Harm needs the feed to be dead during the trading window. Direct-only mode is gated; the
  feeder's own snapshot is memory-only (by reading). Possible fix: ignore bars dated before today for the LTP/synthetic
  update (changes when orders are accepted, so not applied).
- A trade closed while the database rejects connections for longer than the retries stays `OPEN` in `positions` (3
  attempts over ~0.8 s by reading, then only a CRITICAL log), and a same-day restart brings it back as the active trade.
  Proven (batch dbout, `../backend_server_algo/AUTOPILOT/scratch/dbout/t.py`, throwaway Postgres with
  `ALLOW_CONNECTIONS false` and killed backends; server not restarted): 0.3 s outage row `CLOSED`, funds 100210; 2 s
  outage row `OPEN`, funds 100000, trade restored as open. By reading only: if a later funds write succeeds before the
  restart, stored funds already include this P&L, so closing the restored trade would count it twice. Options: retry
  pending exit writes in the background until they succeed (new behaviour; must also handle a row that was never
  saved, or it retries forever), or correct such rows by hand from the CRITICAL log.
- Live Stock Candles view places cells by position, not bar time (batch wfe2e). A stock with no bar yet for the newest
  time (or missing one) shows its older bar under "Latest" and that column's time; shown by
  `../backend_server_algo/AUTOPILOT/scratch/dateview/out/after.txt` (`LIVE` markup: header 10:05 over a 10:10 bar when
  the index row lags). The picked-date view is fixed; the live one was left alone because `N/A` until the first tick
  of each bar, and the live tick flash and alert tick on that column, would change what you see. Choose: line up by
  time like the date view, or keep.
- A failed 15m history fetch erases the S/R levels on the panel until the next refresh (proven, batch s1801; backend
  down: 0 of 56 kept). Choose: (a) keep old levels on failure (one-line merge in `scheduler._refresh_15m_sr_loop`; but
  nothing would then clear stale levels, e.g. at end of day, so it needs a staleness rule), or (b) leave as is.
  Test and patch: `backend_server_algo/AUTOPILOT/scratch/s1801/README.md`.
- "API" badge after a partial history failure (by reading only, batch s1801): each fetch overwrites `st.api_status`, so
  the last of the four fetches in `_load_all_historical` (NF index) decides it, and HTTP 200 with every interval errored
  counts as OK. The `"API OK"` assignment after the BN block has no lasting effect (NF fetches run after it). What the
  badge should show for a partial failure is your choice.
- `app/services/scheduler.py` `_load_funds`: if the one startup read of `app_settings` fails, `st.funds` becomes the
  starting capital, and the next exit or the 15:30 EOD writes it over the real `_BN_FUNDS`. Proven with a fake DB
  (`../backend_server_algo/AUTOPILOT/scratch/sweep_test/test_funds_load.py`: stored 87654 -> 100000). Options: retry
  the read, or never persist funds until one load has succeeded. Account state, and on the replay path: not edited.
- `app/backtest/signal_study.py`: `days=N` cuts the oldest day at the current time of day (it compares an ISO timestamp
  with offset to naive bar times). Unclear whether N means N x 24 h or N calendar days; either fix changes study numbers.
