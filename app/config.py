from __future__ import annotations

"""
Configuration — static system settings plus a small DYNAMIC tunables layer.

Static values (endpoints, credentials, structural pool/buffer sizes, the
Bank Nifty instrument universe, and — as of 2026-09-09, explicit user
decision — every strategy/risk/pricing/cost/session-timing parameter for
both BN and NF) are plain module attributes and require a restart to change.

The BN/NF Alerts settings (per-stock move-alert point thresholds +
consensus-required counts, purely client-side notification tuning — never
read by the trading engine) live dynamic in _DEFAULTS, resolved through the
module-level __getattr__ (PEP 562) with this precedence:

    1. thread-local overrides  — active only inside a thread that shares
                                 memory with the live event loop
    2. runtime overrides       — dashboard Settings page, persisted in the
                                 app_settings table and applied at startup
    3. the hard default below

CORRECTED 2026-09-24 (found in review — this section was stale on two counts
since the 2026-09-23 "Scalp Timing" Settings-page group was added): (a) Alerts
are NOT the only dynamic group any more — SCALP_WINDOW1/2_START/END_HOUR/MIN
and BN_SCALP_TIME_STOP_S/NF_SCALP_TIME_STOP_S are also in _DEFAULTS, and ARE
read directly by the live trading engine every tick (app.engine.
risk_guardrails.in_trading_window, which gates every evaluate_entry call).
(b) "no bt=True tunable remains" is also false — the Scalp Timing SPEC
entries (app/services/settings.py) don't set bt=False, so per _s()'s own
default (bt: bool = True) they ARE currently valid per-backtest-run
overrides. Do not copy either of these into a module-level constant or
default-argument value on the strength of the old wording above — they are
genuinely live-tunable, load-bearing risk parameters now, not inert
notification config.

(Thread-local overrides above are, separately, ALSO effectively moot now for
an unrelated reason: app/backtest/engine.py's day-level parallelism moved
from a ThreadPoolExecutor to real OS processes on 2026-09-23 — see
CLAUDE.md's "Backtest day-level parallelism" note — so cfg.thread_overrides
currently has zero real callers repo-wide, not because no bt=True tunable
exists, but because nothing runs backtest workers as threads any more.)

`import app.config as cfg; cfg.BN_ALERT_CONSENSUS_REQUIRED` therefore always
returns the CURRENT value. Code must read a dynamic cfg attribute at call
time — never copy it into a module-level constant or default-argument value,
or it freezes at import and stops being dynamic. A STATIC attribute (the vast
majority now) has no such restriction — it's just a plain Python value.

The editable registry (labels, types, bounds, grouping) for the remaining
dynamic tunables lives in app/services/settings.py — add new ones in BOTH
places.
"""

import os
import threading
from contextlib import contextmanager
from datetime import date
from typing import Any, Dict, Iterator, List, Optional

# ── Static: custom market data server ────────────────────────────────────────
API_HOST          = "algo.vaangamart.com"
API_URL_TEMPLATE  = "https://{}:8000/api/historical-data/?from_date={}&to_date={}"
OPTION_EXPIRIES_URL_TEMPLATE = "https://{}:8000/api/option-expiries/?underlying={}"
WS_URL            = f"ws://{API_HOST}:8083/historical-data"

# ── Static: credentials / DSN ─────────────────────────────────────────────────
POSTGRES_DSN = os.getenv(
    "POSTGRES_DSN",
    "postgresql://postgres:postgres@localhost/mano_trading_db",
)

# Whole-app login (see app/auth.py) - single shared credential, gates every
# page/API route except /login itself (/ws/dashboard checks the same cookie in its handler). Same credential the
# Settings page used to gate on its own before this covered the whole app.
SETTINGS_USER     = os.getenv("SETTINGS_USER", "admin")
# Direct live-tick channel from the feed process (see app/services/direct_feed.py). Both must be set
# to enable it. Two forms: "host:port" (plain TCP, strategy app on the SAME machine as the feeder), e.g.
# "host.docker.internal:8091"; or a "wss://host:port/live" URL (strategy app on ANOTHER machine; the token is then
# one of the feeder's WEB_FEED_TOKENS). Unset = websocket path only.
DIRECT_FEED_ADDR  = os.getenv("DIRECT_FEED_ADDR", "")
# Floor on how often the tick-driven engine loop runs a full pass (ms). The direct feed delivers every
# tick unthrottled, and every tick wakes the loop; a pass costs ~0.5 ms, so at ~1000 ticks/s an
# uncapped loop would burn about half a core. 5 ms caps it at 200 passes/s (~10% of a core) and adds
# at most 5 ms of reaction delay - small next to the ~1 ms transport.
TICK_MIN_PASS_MS  = 5.0
# Must match backend_server_algo's `poll_index_options --strikes-each-side` (docker-compose.yml): the broker only
# streams contracts the backend tracks. The option ladder (scheduler._option_ladder) needs the ITM strike
# distance n + 2 (band) + 1 (centre drift) + 1 (rounding / backend-vs-strategy ATM difference) within it.
BACKEND_TRACKED_STRIKES_EACH_SIDE = 7
# When the direct feed is configured, live ticks come ONLY from it (the database/Spring-websocket path is
# not opened at all) - one source, no duplicate or out-of-order ticks. Set LIVE_TICKS_WS_FALLBACK=true to
# ALSO keep the Spring websocket connections open as an automatic fallback.
LIVE_TICKS_WS_FALLBACK = os.getenv("LIVE_TICKS_WS_FALLBACK", "false").strip().lower() in ("1", "true", "yes")
# During market hours, no live tick for this long = the feed is considered dead: new entries are blocked
# (an index ticks every second or so, so 15 s of silence is never normal).
LIVE_FEED_MAX_SILENCE_S = 15.0
DIRECT_FEED_TOKEN = os.getenv("DIRECT_FEED_TOKEN", "")
SETTINGS_PASSWORD = os.getenv("SETTINGS_PASSWORD", "")

# Signs the login session cookie (itsdangerous) - a random signing key, not a
# password; generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
SESSION_SECRET = os.getenv("SESSION_SECRET", "")

# ── Static: data intervals ────────────────────────────────────────────────────
INTERVAL_5M = "5m"

# ── Static: Bank Nifty options strategy universe ──────────────────────────────
# The vendor migrated its WS/REST protocol from numeric Kite-style instrument
# tokens to real NSE trading-symbol strings (verified directly against the
# live server, 2026-07-23) — the OLD numeric tokens now silently return
# nothing for most instruments. BN_INDEX_TOKEN/BN_ALL_STOCKS values below are
# the new trading symbols; dict KEYS (our own internal display names) did
# NOT need to change — confirmed the vendor's stockname-matching accepts our
# existing ALL-CAPS names fine when paired with the new stock_symbol.
#
# BankNifty index previously returned ZERO data (live or historical) with
# BN_INDEX_TOKEN="NIFTY BANK" (an unconfirmed guess made at migration time,
# not sourced from the vendor's own instrument list) and the pre-migration
# numeric "26009". A user-supplied instrument reference (exchange_token=
# 26009, trading_symbol="BANKNIFTY", instrumental_token=26009) shows the
# correct stock_symbol is the plain trading symbol "BANKNIFTY" — matching
# the same trading-symbol-string convention BN_ALL_STOCKS already uses post-
# migration, not "NIFTY BANK". A second, independent instrument-master export
# (2026-09-17) confirms the same row again (exchange_token 26009,
# trading_symbol "BANKNIFTY", instrument_type INDEX). Retrying with this
# corrected value; if the vendor still returns nothing, app/services/
# market_data.py's synthetic index (from the BN stocks' BN_INDEX_WEIGHTS-
# weighted % change — see MarketDataService._update_synthetic_index) remains
# the fallback either way.
BN_INDEX_NAME = "BANKNIFTY"
BN_INDEX_TOKEN = "BANKNIFTY"   # was "NIFTY BANK", before that "26009" — both unconfirmed guesses

# Options-underlying symbol prefix used to build a real option instrument
# symbol (e.g. "BANKNIFTY26SEP56400CE" — monthly, no day; see app/engine/
# bn_pricing.build_monthly_option_symbol) for the paper-trading engine's
# real-LTP feature (2026-09-17, explicit user decision). Same as
# BN_INDEX_TOKEN for BankNifty, but kept as its own constant since NF's
# equivalent (NF_OPTION_UNDERLYING, below) deliberately differs from
# NF_INDEX_TOKEN.
BN_OPTION_UNDERLYING = BN_INDEX_TOKEN

# The 6 stocks that actually drive the trade decision (leader-vote + BN
# composite indicator gate).
BN_LEADER_STOCKS: Dict[str, str] = {
    "HDFC BANK":            "HDFCBANK",     # was "1333"
    "ICICI BANK":           "ICICIBANK",    # was "4963"
    "AXIS BANK":            "AXISBANK",     # was "5900"
    "STATE BANK OF INDIA":  "SBIN",         # was "3045"
    "KOTAK BANK":           "KOTAKBANK",    # was "1922" — server's canonical name for this stock (NOT "Kotak Mahindra Bank")
    "INDUSIND BANK":        "INDUSINDBK",   # was "5258"
}

# Exact c.html STOCK_QTY_THRESHOLD table (per-stock, at 1m granularity),
# mapped onto this repo's leader-stock names (Kotak's key here is "KOTAK
# BANK", not c.html's "KOTAK MAHINDRA BANK" — same stock, see the Kotak
# naming gotcha above). c.html compares these against a raw per-trade qty
# field; the new vendor protocol finally exposes one too (embedded in each
# tick's `quote` text, parsed into Candle.last_qty — see market_data.py),
# so this threshold table is now used against real per-trade quantities
# again, not the bar-volume proxy this repo used while that field was
# unavailable.
#
# The actual threshold VALUES are dynamic tunables (see _DEFAULTS below,
# BN_QTY_THRESHOLD_* keys) — editable live from the Settings page. This map
# is just the static "which stock uses which settings key" wiring, not a
# tunable itself.
BN_QTY_THRESHOLD_ATTR: Dict[str, str] = {
    "HDFC BANK":            "BN_QTY_THRESHOLD_HDFC",
    "ICICI BANK":           "BN_QTY_THRESHOLD_ICICI",
    "STATE BANK OF INDIA":  "BN_QTY_THRESHOLD_SBI",
    "AXIS BANK":            "BN_QTY_THRESHOLD_AXIS",
    "KOTAK BANK":           "BN_QTY_THRESHOLD_KOTAK",
    "INDUSIND BANK":        "BN_QTY_THRESHOLD_INDUSIND",
}

# Per-stock dashboard price-move alert threshold wiring — same "which stock
# uses which settings key" shape as BN_QTY_THRESHOLD_ATTR above, not itself a
# tunable. Values are in raw index/stock POINTS (matching the Stock Candles
# table's own cell numbers directly), not a % — an explicit user decision,
# since % obscures the relationship to what's actually displayed on screen.
# The alert-firing check itself moved server-side 2026-09-09 into
# app/services/price_alerts.py (see CLAUDE.md's "Server-side price alerts"
# section) — this comment used to say "client-side only" (static/js/
# alerts.js), which stopped being true that day; static/js/alerts.js still
# reads the same shape purely for its own cosmetic per-leader badge.
BN_PRICE_ALERT_ATTR: Dict[str, str] = {
    "HDFC BANK":            "BN_PRICE_ALERT_PTS_HDFC",
    "ICICI BANK":           "BN_PRICE_ALERT_PTS_ICICI",
    "STATE BANK OF INDIA":  "BN_PRICE_ALERT_PTS_SBI",
    "AXIS BANK":            "BN_PRICE_ALERT_PTS_AXIS",
    "KOTAK BANK":           "BN_PRICE_ALERT_PTS_KOTAK",
    "INDUSIND BANK":        "BN_PRICE_ALERT_PTS_INDUSIND",
}

# The real 14-member NIFTY BANK index universe (2026-09-16 addition of Bank
# of Baroda/Union Bank of India/Yes Bank + 2026-09-17 correction, both
# below; 2026-09-17 removal of the 11 non-index "extras" this dict briefly
# also carried, per explicit user decision to track only the real index
# members). BN_LEADER_STOCKS' 6 drive the entry decision; the other 8 below
# are tracked for display/weighted-signal purposes only.
BN_ALL_STOCKS: Dict[str, str] = {
    **BN_LEADER_STOCKS,
    "AU SMALL FINANCE BANK": "AUBANK",      # was "21238"
    "FEDERAL BANK":          "FEDERALBNK",  # was "1023"
    "IDFC FIRST BANK":       "IDFCFIRSTB",  # was "11184"
    "PUNJAB NATIONAL BANK":  "PNB",         # was "10666"
    "CANARA BANK":           "CANBK",       # was "10794"
    # Completes the real NIFTY BANK index (2026-09-16 + correction 2026-09-17)
    # — previously left out as BN_UNTRACKED_WEIGHTS-only (no confirmed vendor
    # symbol). Now wired as a real instrument, and the "BANKBARODA" guess is
    # confirmed correct (2026-09-17) against a user-supplied vendor
    # instrument-master export (exchange_token/trading_symbol/
    # instrumental_token/instrument_type columns) — exact match: trading_
    # symbol "BANKBARODA".
    "BANK OF BARODA":        "BANKBARODA",
    # These 2 complete the real NIFTY BANK index's roster of 14 members
    # (2026-09-17 correction — the official NSE factsheet, fetched live, says
    # "No. of Constituents: 14", and a full constituent listing — later also
    # independently confirmed by a user-supplied NSE screenshot listing all
    # 14 symbols, exact match — confirmed the other 12 already tracked above
    # plus exactly these two; earlier that same day I had wrongly assumed 12
    # was the complete index and briefly filed both of these under a "non-
    # index extras" block instead). Real members, but — like PNB/CANBK above
    # — with no confirmed individual weight number, so they sit on the
    # equal-weight placeholder rather than in BN_INDEX_WEIGHTS_CONFIRMED
    # below.
    "UNION BANK OF INDIA":   "UNIONBANK",
    "YES BANK":              "YESBANK",
}

# Precomputed inverse of BN_ALL_STOCKS (token -> internal display name).
# BN_ALL_STOCKS is a static, immutable dict, so this only needs building
# once here — bn_entry_exit.py/scheduler.py used to independently rebuild
# this same dict comprehension every ~100ms tick (twice per tick, per
# instrument), pure wasted CPU in the app's most latency-sensitive loop
# (found in review, 2026-09-23). Same pattern already used for
# BN_QTY_THRESHOLD_ATTR etc. above.
BN_NAME_BY_TOKEN: Dict[str, str] = {tok: name for name, tok in BN_ALL_STOCKS.items()}

# Nifty Bank per-stock weight, % — keyed by the same trading-symbol strings
# as BN_ALL_STOCKS' values (this repo's candles_5m is likewise stock_symbol-
# keyed — see CLAUDE.md's "candles_5m is keyed by TOKEN" convention, now
# token = trading symbol). Used for the weighted global-signal/contribution-
# analysis port (app/engine/bn_breakout.py) and the synthetic BankNifty
# index candle (app/services/market_data.py). Equal weight across all
# BN_ALL_STOCKS is the base — the fallback for any stock not covered by the
# real-weight overlay below (mirrors NF_INDEX_WEIGHTS' own pattern).
BN_INDEX_WEIGHTS: Dict[str, float] = {
    token: 100.0 / len(BN_ALL_STOCKS) for token in BN_ALL_STOCKS.values()
}
# Real weights for 10 of the 14 actual NIFTY BANK index members — 9 from a
# 2026-09-07 user-supplied snapshot (HDFCBANK/ICICIBANK/SBIN/KOTAKBANK/
# AXISBANK/INDUSINDBK/AUBANK/IDFCFIRSTB/FEDERALBNK, replacing the older
# "Oct 30, 2025" c.html figures), and BANKBARODA folded in from the old
# BN_UNTRACKED_WEIGHTS side-channel now that it's a real tracked instrument
# (2026-09-16, see BN_ALL_STOCKS above). Independently re-confirmed
# 2026-09-17 against the live NSE factsheet (archives.nseindia.com/content/
# indices/ind_nifty_bank.pdf, dated August 31, 2026) — its "Top constituents
# by weightage" table lists these exact same 10 names at these exact same
# weight values. The remaining 4 real members — PNB/CANBK (unchanged at an
# older snapshot's values, not in the 2026-09-07 one) and Union Bank of
# India/Yes Bank (no weight ever supplied — these two were even miscategorized
# as non-index "extras" until the 2026-09-17 correction above) — have no
# current weight number and are NOT part of the rescale below.
#
# The 10-stock snapshot below sums to 86.81, not 100 — the snapshot just
# didn't cover the full index. Rescaled proportionally (preserving each
# stock's relative size) so the "Weightage (confirmed stocks)" badge's
# denominator reads a clean 100 instead of that partial-coverage number
# (2026-09-17, same fix already applied to NF's equivalent badge) — PNB/
# CANBK/UNIONBANK/YESBANK are NOT part of this rescale, since they're
# excluded from BN_INDEX_WEIGHTS_CONFIRMED below and don't feed that badge.
_BN_REAL_WEIGHTS_CONFIRMED_RAW = {
    "HDFCBANK":   17.02,   # HDFC BANK
    "ICICIBANK":  14.86,   # ICICI BANK
    "SBIN":       10.27,   # STATE BANK OF INDIA
    "KOTAKBANK":  9.88,    # KOTAK BANK
    "AXISBANK":   9.20,    # AXIS BANK
    "FEDERALBNK": 7.15,    # FEDERAL BANK
    "INDUSINDBK": 5.45,    # INDUSIND BANK
    "AUBANK":     4.82,    # AU SMALL FINANCE BANK
    "IDFCFIRSTB": 4.68,    # IDFC FIRST BANK
    "BANKBARODA": 3.48,    # BANK OF BARODA
}
_bn_confirmed_scale = 100.0 / sum(_BN_REAL_WEIGHTS_CONFIRMED_RAW.values())
_BN_REAL_WEIGHTS = {
    tok: round(w * _bn_confirmed_scale, 2) for tok, w in _BN_REAL_WEIGHTS_CONFIRMED_RAW.items()
}
_BN_REAL_WEIGHTS.update({
    "PNB":   2.86,    # PUNJAB NATIONAL BANK — unchanged, not in the new snapshot, not rescaled (excluded from BN_INDEX_WEIGHTS_CONFIRMED)
    "CANBK": 2.40,    # CANARA BANK — unchanged, not in the new snapshot, not rescaled (excluded from BN_INDEX_WEIGHTS_CONFIRMED)
})
BN_INDEX_WEIGHTS.update(_BN_REAL_WEIGHTS)

# The 10 index members with a real, user-verified weight — the weighted
# red/green split's TOTAL is computed over this set only (see
# app.engine.bn_breakout.compute_weighted_red_green), and sums to exactly 100
# thanks to the rescale above. The other 4 real members (PNB/CANBK — the user
# did not re-supply weights for those two — and Union Bank of India/Yes Bank
# — no weight ever supplied) are deliberately excluded, and so are all 11
# non-index "extras" above, which have no real weight at all, only the
# equal-weight placeholder.
# Derived from _BN_REAL_WEIGHTS_CONFIRMED_RAW's own keys (2026-09-24, found
# in review), not hand-duplicated — this used to be a separate hardcoded set
# literal that had to be kept manually in sync with that dict's keys, the
# exact drift risk NF's mirror (NF_INDEX_WEIGHTS_CONFIRMED below) already
# avoids by deriving the same way. A future edit to
# _BN_REAL_WEIGHTS_CONFIRMED_RAW that forgot to also update a separate
# hardcoded set here would have silently desynced BN_SCALP_BASKET's ranking
# pool from compute_weighted_red_green's confirmed-weight badge.
BN_INDEX_WEIGHTS_CONFIRMED = set(_BN_REAL_WEIGHTS_CONFIRMED_RAW.keys())

# BankNifty exchange lot size — a contract-spec fact, not a user tunable.
BN_LOT_SIZE = 30

# ── Static: Nifty 50 options strategy universe (parallel to the BN block
# above — a second, independent instrument, not a replacement) ──────────────
# The 32-stock stock_symbol list originally supplied for this universe used
# the OLD pre-migration Kite-style numeric tokens (e.g. "1333" for HDFC
# BANK) — the exact dead scheme BN_ALL_STOCKS already moved off of (see the
# migration note above). Values below are the corrected current NSE trading-
# symbol strings; dict KEYS (stockname text sent to the vendor) are kept as
# originally supplied, with the same Kotak fix BN_ALL_STOCKS already needed
# ("KOTAK BANK", not "KOTAK MAHINDRA BANK" — vendor matches by stockname text).
#
# NF_INDEX_NAME was "NIFTY50" (no space) — exactly the same class of bug as
# the Kotak fix above: a user-supplied instrument reference (name/
# trading_symbol="NIFTY 50", WITH a space) shows the vendor's exact stockname
# text needs the space; the previous no-space value would have silently
# returned zero data the same way "Kotak Mahindra Bank" did for Kotak Bank.
# A second, independent instrument-master export (2026-09-17) confirms the
# same row again (exchange_token 99926000, trading_symbol "NIFTY 50" with the
# space, instrument_type INDEX).
NF_INDEX_NAME = "NIFTY 50"
NF_INDEX_TOKEN = "NIFTY 50"

# Options-underlying symbol prefix (2026-09-17, see BN_OPTION_UNDERLYING
# above) — deliberately "NIFTY", NOT NF_INDEX_TOKEN's "NIFTY 50": real NSE
# Nifty 50 index options trade under the plain "NIFTY" underlying symbol,
# unlike the index/stock candle data feed's "NIFTY 50" (with the space).
# Confirmed correct 2026-09-19 against a real user-supplied example symbol
# ("NIFTY2692223250PE" — see app/engine/nf_pricing.build_weekly_option_symbol)
# — but this vendor's feed still doesn't stream any option data at all under
# that (or any other) symbol, confirmed via direct WS/REST probing the same
# day; see CLAUDE.md's "Real-option-LTP paper trading" note.
# NSE/BSE full-day trading holidays (2026-10-15, found in review from a real
# production incident) — bn_pricing.get_next_expiry/nf_pricing.get_next_expiry
# used pure weekday arithmetic ("last Tuesday of month" / "next Tuesday") with
# NO holiday awareness, so a week whose computed Tuesday falls on an NSE
# holiday produced a NON-EXISTENT contract symbol. Confirmed live: NF's
# 2026-10-20 weekly expiry (a Tuesday) is Dussehra — the vendor's REST API
# returned zero candles across 120 different strikes for that symbol, while
# the correct, holiday-shifted real contract (expiry Monday 2026-10-19 — NSE
# moves an expiry landing on a holiday to the PREVIOUS trading day) returned
# hundreds of real candles per strike when queried directly. Both
# get_next_expiry functions now shift their computed Tuesday back to the
# nearest earlier trading day via this list (see
# bn_pricing._previous_trading_day). Static, not a Settings-page value — a
# holiday calendar isn't a strategy tunable. Sourced by cross-referencing
# several 2026 NSE-holiday-calendar aggregator sites against each other, NOT
# fetched from NSE's own circular directly — re-verify against the official
# NSE trading-holiday circular if a symbol ever again returns zero vendor
# data around a suspected holiday, and extend this set for 2027+ as each
# year's circular is published (this list intentionally only covers 2026).
# FALLBACK ONLY: real expiry dates now come from the broker's instrument master via
# backend_server_algo (app/services/option_expiries.py). This hand-kept list is used solely when
# that data has never been reachable - see bn_pricing/nf_pricing get_next_expiry.
NSE_TRADING_HOLIDAYS = frozenset({
    date(2026, 1, 26),   # Republic Day
    date(2026, 3, 3),    # Holi
    date(2026, 3, 26),   # Ram Navami
    date(2026, 3, 31),   # Mahavir Jayanti
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 5, 28),   # Bakri Id
    date(2026, 6, 26),   # Muharram
    date(2026, 9, 14),   # Ganesh Chaturthi
    date(2026, 10, 2),   # Gandhi Jayanti
    date(2026, 10, 20),  # Dussehra
    date(2026, 11, 10),  # Diwali Balipratipada
    date(2026, 11, 24),  # Guru Nanak Jayanti
    date(2026, 12, 25),  # Christmas
})

NF_OPTION_UNDERLYING = "NIFTY"

# The 12 highest-weighted of the 51 NF_ALL_STOCKS (by real-world NSE index weight) — drive
# the leader-vote + volume-surge gates, same role BN_LEADER_STOCKS plays.
NF_LEADER_STOCKS: Dict[str, str] = {
    "HDFC BANK":                "HDFCBANK",
    "RELIANCE INDUSTRIES":      "RELIANCE",
    "ICICI BANK":               "ICICIBANK",
    "INFOSYS":                  "INFY",
    "BHARTI AIRTEL":            "BHARTIARTL",
    "ITC":                      "ITC",
    "HCL TECHNOLOGIES":         "HCLTECH",   # was TCS (any stockname/symbol variant tried) — confirmed via direct vendor query that TCS has NO data at all under this vendor, not a naming mismatch; swapped for HCL Technologies, which does
    "LARSEN & TOUBRO":          "LT",
    "KOTAK BANK":               "KOTAKBANK",   # was "KOTAK MAHINDRA BANK" — same gotcha as BN_ALL_STOCKS
    "AXIS BANK":                "AXISBANK",
    "STATE BANK OF INDIA":      "SBIN",
    "HINDUSTAN UNILEVER":       "HINDUNILVR",
}

NF_QTY_THRESHOLD_ATTR: Dict[str, str] = {
    "HDFC BANK":                "NF_QTY_THRESHOLD_HDFC",
    "RELIANCE INDUSTRIES":      "NF_QTY_THRESHOLD_RELIANCE",
    "ICICI BANK":               "NF_QTY_THRESHOLD_ICICI",
    "INFOSYS":                  "NF_QTY_THRESHOLD_INFY",
    "BHARTI AIRTEL":            "NF_QTY_THRESHOLD_BHARTIARTL",
    "ITC":                      "NF_QTY_THRESHOLD_ITC",
    "HCL TECHNOLOGIES":         "NF_QTY_THRESHOLD_HCLTECH",
    "LARSEN & TOUBRO":          "NF_QTY_THRESHOLD_LT",
    "KOTAK BANK":               "NF_QTY_THRESHOLD_KOTAK",
    "AXIS BANK":                "NF_QTY_THRESHOLD_AXIS",
    "STATE BANK OF INDIA":      "NF_QTY_THRESHOLD_SBI",
    "HINDUSTAN UNILEVER":       "NF_QTY_THRESHOLD_HUL",
}

# NF mirror of BN_PRICE_ALERT_ATTR above — also raw points, not %.
NF_PRICE_ALERT_ATTR: Dict[str, str] = {
    "HDFC BANK":                "NF_PRICE_ALERT_PTS_HDFC",
    "RELIANCE INDUSTRIES":      "NF_PRICE_ALERT_PTS_RELIANCE",
    "ICICI BANK":               "NF_PRICE_ALERT_PTS_ICICI",
    "INFOSYS":                  "NF_PRICE_ALERT_PTS_INFY",
    "BHARTI AIRTEL":            "NF_PRICE_ALERT_PTS_BHARTIARTL",
    "ITC":                      "NF_PRICE_ALERT_PTS_ITC",
    "HCL TECHNOLOGIES":         "NF_PRICE_ALERT_PTS_HCLTECH",
    "LARSEN & TOUBRO":          "NF_PRICE_ALERT_PTS_LT",
    "KOTAK BANK":               "NF_PRICE_ALERT_PTS_KOTAK",
    "AXIS BANK":                "NF_PRICE_ALERT_PTS_AXIS",
    "STATE BANK OF INDIA":      "NF_PRICE_ALERT_PTS_SBI",
    "HINDUSTAN UNILEVER":       "NF_PRICE_ALERT_PTS_HUL",
}

# All NF_ALL_STOCKS (51 stocks) fetched/displayed — those beyond the 12 leaders never feed the
# entry decision but are kept for parity with the BN universe's own
# "leaders + extras" shape.
NF_ALL_STOCKS: Dict[str, str] = {
    **NF_LEADER_STOCKS,
    # Re-added 2026-09-21 for the Top-8 weighted-basket scalp strategy (see
    # "Static: Scalping strategy" below) — the user's own basket spec names
    # TCS explicitly. Previously swapped OUT for HCL Technologies (2026-07
    # era comment on NF_LEADER_STOCKS above) after a direct vendor query
    # found zero data under any stockname/symbol variant at the time; if
    # that's still true, TCS's VWAP/score will just sit at None/0 weight
    # contribution — the same "missing candle -> skipped" tolerance every
    # other stock in this universe already has, not a crash.
    "TATA CONSULTANCY SERVICES": "TCS",
    "BAJAJ FINANCE":            "BAJFINANCE",
    "ASIAN PAINTS":             "ASIANPAINT",
    "TITAN":                    "TITAN",   # was "TITAN COMPANY" — vendor returned zero candles for that stockname; "TITAN" itself matches (same gotcha class as Kotak/HCL Tech above)
    "WIPRO":                    "WIPRO",
    "NTPC":                     "NTPC",
    "ULTRATECH CEMENT":         "ULTRACEMCO",
    "JSW STEEL":                "JSWSTEEL",
    "TATA MOTORS":              "TATAMOTORS",
    "TECH MAHINDRA":            "TECHM",
    "BAJAJ AUTO":               "BAJAJ-AUTO",
    "INDUSIND BANK":            "INDUSINDBK",
    "AU SMALL FINANCE BANK":    "AUBANK",
    "FEDERAL BANK":             "FEDERALBNK",
    "IDFC FIRST BANK":          "IDFCFIRSTB",
    "PUNJAB NATIONAL BANK":     "PNB",
    "CANARA BANK":              "CANBK",
    # Replacements for MARUTI SUZUKI INDIA / SUN PHARMACEUTICAL IND L /
    # POWER GRID CORP. — all three confirmed to have ZERO vendor data under
    # every stockname/symbol variant tried (not a naming mismatch, a genuine
    # coverage gap). These 4 were confirmed working via direct vendor query.
    "MAHINDRA & MAHINDRA":      "M&M",
    "TATA STEEL":               "TATASTEEL",
    "SBI LIFE INSURANCE":       "SBILIFE",
    "HDFC LIFE INSURANCE":      "HDFCLIFE",
    # Remaining Nifty 50 index constituents not previously tracked (2026-09-16,
    # explicit user decision to add the "rest of Nifty 50" — originally filled
    # in from general knowledge, not vendor-confirmed). As of 2026-09-17, the
    # surviving 15 symbols were cross-checked against a user-supplied vendor
    # instrument-master export (exchange_token/trading_symbol/
    # instrumental_token/instrument_type columns) and are an exact match — no
    # longer a guess for the symbol, though live/historical data flow through
    # this specific vendor feed is still unverified beyond that (the master
    # list only proves the identifier is valid, not that this vendor actually
    # streams it — same caveat as BANKNIFTY/NIFTY 50's own tokens).
    #
    # LTIMINDTREE / NESTLE INDIA / OIL & NATURAL GAS CORP were tried and
    # REMOVED (2026-09-17) — confirmed via direct vendor query (a live POST to
    # the historical-data endpoint, with a known-good control stock in the
    # same request batch to rule out a broader outage) that all three return
    # zero candles under every stockname/symbol variant tried, over a 5-day
    # window — a genuine coverage gap, not a naming mismatch (LTIMINDTREE
    # wasn't even in the instrument-master export to begin with; NESTLEIND
    # and ONGC were, so being listed there is no guarantee of real data). Same
    # class as the confirmed-dead Maruti/Sun Pharma/Power Grid/TCS entries
    # below — don't re-add any of these six without a fresh direct vendor
    # query confirming they now return real bars.
    "ADANI ENTERPRISES":        "ADANIENT",
    "ADANI PORTS & SEZ":        "ADANIPORTS",
    "APOLLO HOSPITALS":         "APOLLOHOSP",
    "BAJAJ FINSERV":            "BAJAJFINSV",
    "BHARAT ELECTRONICS":       "BEL",
    "CIPLA":                    "CIPLA",
    "COAL INDIA":               "COALINDIA",
    "DR REDDYS LABORATORIES":   "DRREDDY",
    "EICHER MOTORS":            "EICHERMOT",
    "GRASIM INDUSTRIES":        "GRASIM",
    "HERO MOTOCORP":            "HEROMOTOCO",   # NOT in the official current Nifty 50 list the user supplied 2026-09-17 (dropped in a reconstitution) — kept for now, unconfirmed whether to remove; see config.py's NF_ALL_STOCKS module comment
    "HINDALCO INDUSTRIES":      "HINDALCO",
    "SHRIRAM FINANCE":          "SHRIRAMFIN",
    "TATA CONSUMER PRODUCTS":   "TATACONSUM",
    "TRENT":                    "TRENT",
    # Added 2026-09-17 against a user-supplied official Nifty 50 constituent
    # list (50 rows: name/sector/symbol/series/ISIN) that revealed several
    # index members this dict was missing entirely. Direct vendor query
    # confirmed real data (218 bars, same as a healthy control) for these 3:
    "INTERGLOBE AVIATION":      "INDIGO",
    "JIO FINANCIAL SERVICES":   "JIOFIN",
    "MAX HEALTHCARE INSTITUTE": "MAXHEALTH",
    # The same list also named 5 more real members not yet added here:
    # MARUTI/NESTLEIND/ONGC/POWERGRID/SUNPHARMA/TCS are the already-
    # confirmed-dead six noted above (still correctly excluded); "Eternal
    # Ltd." (the current name for the former Zomato) — vendor query timed
    # out before a working stockname/symbol variant could be confirmed, so
    # it's deliberately left out rather than guessed; and "Tata Motors
    # Passenger Vehicles Ltd." (symbol TMPV) — the post-demerger index
    # constituent — returned zero data under that name/symbol, while the
    # pre-demerger combined "TATA MOTORS"/"TATAMOTORS" entry below still
    # returns real, current data, so that's deliberately kept as-is rather
    # than swapped to the technically-correct-but-vendor-dead TMPV symbol.
}

# Precomputed inverse of NF_ALL_STOCKS — see BN_NAME_BY_TOKEN's comment above.
NF_NAME_BY_TOKEN: Dict[str, str] = {tok: name for name, tok in NF_ALL_STOCKS.items()}

# Equal weight across all 50 (100/50) as the base — the fallback for any
# stock not covered by the overlay below. Keyed by stock_symbol, same
# convention as BN_INDEX_WEIGHTS. Used for the weighted global-signal/
# contribution-analysis port (app/engine/bn_breakout.py) and the synthetic
# Nifty 50 index candle (app/services/market_data.py).
NF_INDEX_WEIGHTS: Dict[str, float] = {
    token: 100.0 / len(NF_ALL_STOCKS) for token in NF_ALL_STOCKS.values()
}
# Overlay real/approximate Nifty 50 index weights so the "Weightage
# (confirmed stocks)" badge covers as much of the universe as possible
# instead of falling back to the flat equal-weight placeholder above, and
# sums to exactly 100 so the badge's denominator reads as a clean "% of the
# real index" total rather than a partial-coverage number.
#
# Real, user-supplied weights (2026-09-07 snapshot) — kept exactly as given,
# never rescaled.
_NF_REAL_WEIGHTS = {
    "HDFCBANK":   9.97,    # HDFC BANK
    "ICICIBANK":  9.32,    # ICICI BANK
    "RELIANCE":   8.17,    # RELIANCE INDUSTRIES
    "BHARTIARTL": 5.12,    # BHARTI AIRTEL
    "LT":         4.24,    # LARSEN & TOUBRO
    "SBIN":       3.84,    # STATE BANK OF INDIA
    "INFY":       3.62,    # INFOSYS
    "AXISBANK":   3.34,    # AXIS BANK
    "KOTAKBANK":  2.86,    # KOTAK BANK
    "BAJFINANCE": 2.60,    # BAJAJ FINANCE
}
# Best-known approximate weights for the rest of the real Nifty 50
# constituents (2026-09-16, explicit user decision — same "fill in from
# general knowledge" risk accepted as the NF_ALL_STOCKS expansion above). NOT
# sourced from an official NSE factsheet — the RELATIVE size of each number
# is the meaningful part; rescaled below (proportionally, preserving those
# relative sizes) to fill exactly the 100 - sum(_NF_REAL_WEIGHTS) budget left
# after the real block above. If the displayed split ever looks obviously
# wrong for one of these, suspect this number first.
_NF_APPROX_WEIGHTS_RAW = {
    "TCS":        3.50,    # TATA CONSULTANCY SERVICES — re-added 2026-09-21, see NF_ALL_STOCKS above;
                           # approximate like every other value in this block (not an NSE factsheet figure)
    "ITC":        3.90,    # ITC
    "HCLTECH":    1.35,    # HCL TECHNOLOGIES
    "HINDUNILVR": 2.10,    # HINDUSTAN UNILEVER
    "ASIANPAINT": 1.05,    # ASIAN PAINTS
    "TITAN":      1.15,    # TITAN
    "WIPRO":      0.85,    # WIPRO
    "NTPC":       1.30,    # NTPC
    "ULTRACEMCO": 1.10,    # ULTRATECH CEMENT
    "JSWSTEEL":   0.95,    # JSW STEEL
    "TATAMOTORS": 1.45,    # TATA MOTORS
    "TECHM":      0.75,    # TECH MAHINDRA
    "BAJAJ-AUTO": 0.95,    # BAJAJ AUTO
    "INDUSINDBK": 0.70,    # INDUSIND BANK
    "M&M":        1.80,    # MAHINDRA & MAHINDRA
    "TATASTEEL":  0.90,    # TATA STEEL
    "SBILIFE":    0.90,    # SBI LIFE INSURANCE
    "HDFCLIFE":   1.10,    # HDFC LIFE INSURANCE
    "ADANIENT":   0.80,    # ADANI ENTERPRISES
    "ADANIPORTS": 0.85,    # ADANI PORTS & SEZ
    "APOLLOHOSP": 0.55,    # APOLLO HOSPITALS
    "BAJAJFINSV": 0.95,    # BAJAJ FINSERV
    "BEL":        0.65,    # BHARAT ELECTRONICS
    "CIPLA":      0.60,    # CIPLA
    "COALINDIA":  0.80,    # COAL INDIA
    "DRREDDY":    0.60,    # DR REDDYS LABORATORIES
    "EICHERMOT":  0.55,    # EICHER MOTORS
    "GRASIM":     0.55,    # GRASIM INDUSTRIES
    "HEROMOTOCO": 0.45,    # HERO MOTOCORP
    "HINDALCO":   0.65,    # HINDALCO INDUSTRIES
    "SHRIRAMFIN": 0.55,    # SHRIRAM FINANCE
    "TATACONSUM": 0.55,    # TATA CONSUMER PRODUCTS
    "TRENT":      0.65,    # TRENT
    "INDIGO":     0.75,    # INTERGLOBE AVIATION — added 2026-09-17
    "JIOFIN":     0.50,    # JIO FINANCIAL SERVICES — added 2026-09-17
    "MAXHEALTH":  0.45,    # MAX HEALTHCARE INSTITUTE — added 2026-09-17
}
# Deliberately NOT included above: AU SMALL FINANCE BANK, FEDERAL BANK, IDFC
# FIRST BANK, PUNJAB NATIONAL BANK, CANARA BANK — these are BN's own "extras"
# (see NF_ALL_STOCKS comment above), not real Nifty 50 constituents, so they
# have no genuine index weight to assign. They stay on the equal-weight
# placeholder and are excluded from the "confirmed" badge/set below.
# (LTIMindtree/Nestle India/ONGC needed no such placeholder-exclusion note —
# they were removed from NF_ALL_STOCKS entirely, see above, so there's no
# symbol left for a weight to attach to either way.)
_nf_approx_budget = 100.0 - sum(_NF_REAL_WEIGHTS.values())
_nf_approx_scale  = _nf_approx_budget / sum(_NF_APPROX_WEIGHTS_RAW.values())
_NF_INDEX_WEIGHTS_CONFIRMED_VALUES = {
    **_NF_REAL_WEIGHTS,
    **{tok: round(w * _nf_approx_scale, 2) for tok, w in _NF_APPROX_WEIGHTS_RAW.items()},
}
NF_INDEX_WEIGHTS.update(_NF_INDEX_WEIGHTS_CONFIRMED_VALUES)

# NF mirror of BN_INDEX_WEIGHTS_CONFIRMED above — the NF_INDEX_WEIGHTS keys
# with a real-or-approximated weight (see the two blocks above for which is
# which), as opposed to the 5 non-constituent extras still on the
# equal-weight placeholder. Derived from the overlay dict itself so the two
# can never drift apart.
NF_INDEX_WEIGHTS_CONFIRMED = set(_NF_INDEX_WEIGHTS_CONFIRMED_VALUES.keys())

# Nifty 50 exchange lot size — a contract-spec fact, not a user tunable.
NF_LOT_SIZE = 65

# ── Static: structural sizes (pools/buffers built once — restart to change) ──
HIST_BATCH_SIZE   = 100   # max stocks per single historical API request
MAX_CANDLE_BUFFER = 300   # per-symbol in-memory candle buffer (deque maxlen)

# The vendor's documented output-buffer limit is ~40 symbol-interval pairs per
# WS connection (see market_data.py). Adding the rest of the Nifty 50
# universe (2026-09-16) pushed the combined BN+NF filter count past that cap,
# so MarketDataService now splits filters into chunks of this size, one
# connection per chunk, instead of a single connection. Kept a few below the
# documented ~40 as a safety margin.
WS_MAX_FILTERS_PER_CONN = 35

# Backtest v1 is intraday/5m only — nothing in c.html holds an option position
# across days, so positional (delivery / 1d) replay is not built. (Removed
# 2026-09-22: BACKTEST_TIMEFRAMES/BACKTEST_MODES constants — leftover from a
# removed Backtest-panel dropdown, confirmed zero readers anywhere in the repo.)
SCAN_WORKERS        = min(8, max(4, os.cpu_count() or 4))   # per-day backtest parallelism (ProcessPoolExecutor, since 2026-09-23 — see app/backtest/engine.py)
# Caps TOTAL concurrent /api/backtest runs (found in review, 2026-09-23) —
# each run's own ProcessPoolExecutor spawns up to SCAN_WORKERS OS processes,
# and nothing previously capped how many runs could be in flight at once, so
# two concurrent runs could oversubscribe the host by 2x SCAN_WORKERS
# processes. app/backtest/engine.py's run_backtest acquires a module-level
# asyncio.Semaphore(MAX_CONCURRENT_BACKTEST_RUNS) before calling simulate(),
# giving a hard ceiling of MAX_CONCURRENT_BACKTEST_RUNS * SCAN_WORKERS
# worker processes regardless of how many runs are requested concurrently.
MAX_CONCURRENT_BACKTEST_RUNS = 1

# Moved out of the dynamic Settings-page tunables (2026-09-09, explicit user
# decision) — the Backtest UI panel is gone from the dashboard, so per-run
# tuning from Settings no longer has a use; the backtest engine/API/DB history
# all still work exactly as before, just with these fixed instead of editable.
BACKTEST_WARMUP_DAYS = 7     # days of pre-range history loaded so indicators have converged by from_date
SLIPPAGE_BPS         = 2.0   # applied to the option premium fill

# ── Static: session timings (IST) — SESSION_END reproduces c.html's real
# 09:30-15:00 trading window using the existing phase-driver machinery.
# Moved out of the dynamic Settings-page tunables 2026-09-09 (explicit user
# decision, "remove all except threshold") — restart-only to change now.
# SCAN_START_HOUR/MIN and CUTOFF_HOUR/MIN are the two exceptions — both
# moved BACK OUT of this static block into _DEFAULTS/dynamic (2026-09-29,
# explicit user decision; SCAN_START first, after a user found "Trading
# window 1 start" set earlier than it silently had no effect, then CUTOFF
# the same day for consistency — a user pointed at the dashboard's CUTOFF
# phase badge and asked for this same treatment). See _DEFAULTS's "Scalp
# Timing" block below for their current defaults/SPEC entries — neither
# lives here any more.
PREMARKET_HOUR,   PREMARKET_MIN   = 9,  0
MARKET_OPEN_HOUR, MARKET_OPEN_MIN = 9,  15   # historical load + WS subscribe
SESSION_END_HOUR, SESSION_END_MIN = 15, 30   # terminate session

# ── Static: BN Strategy.
#
# BN_SAME_DIRECTION_REQUIRED is the last survivor of the old (2026-09-19)
# leader-vote rule and the (2026-07-era) sideways-range/momentum/volume-
# surge/composite-indicator gate sequence before it — both fully REMOVED
# 2026-09-21 alongside app/engine/bn_signals.py/nf_signals.py (which
# implemented them) once the Top-8 weighted-basket scalp strategy replaced
# bn_entry_exit.evaluate_entry entirely (see "Static: Scalping strategy"
# below). NOW FULLY DEAD CODE, read by nothing (corrected 2026-10-02, found
# in review — this comment used to claim app/backtest/signal_study.py still
# reads it for its own "what would the old leader-vote rule have done"
# study; that was true until a 2026-09-23 fix inside that same tool changed
# its mode="direction" default to cfg.BN_ALERT_CONSENSUS_REQUIRED instead,
# since BN_SAME_DIRECTION_REQUIRED's value of 9 is sized for the old
# 14-stock leader population and is mathematically unreachable against that
# tool's fixed 6-leader population — see signal_study.py's own docstring. A
# repo-wide grep confirms zero remaining reads. Kept only as inert
# historical context, not deleted — safe to remove entirely if ever noticed
# again).
BN_SAME_DIRECTION_REQUIRED  = 9     # of 14 real NIFTY BANK stocks — dead, see above

# BN Strategy — per-stock volume-surge thresholds, compared against each
# leader's latest 5m bar volume (see BN_QTY_THRESHOLD_ATTR above and
# bn_entry_exit._leader_qty_surge) — an unrelated, purely informational
# "surged" annotation on the stockCandles payload's Big Trades panel, NOT
# part of the trading decision. Calibrated 2026-07-27 from ~15 live
# bars/stock (~1.5x each stock's observed average bar volume, so a genuine
# spike is needed to fire, not every bar):
#   HDFC ~37.5k avg -> 55k | ICICI ~32.3k avg -> 48k | AXIS ~18.7k avg -> 28k
#   SBI ~11.8k avg -> 18k  | KOTAK ~28.7k avg -> 43k | INDUSIND ~11k avg -> 16.5k
BN_QTY_THRESHOLD_HDFC       = 55_000.0
BN_QTY_THRESHOLD_ICICI      = 48_000.0
BN_QTY_THRESHOLD_SBI        = 18_000.0
BN_QTY_THRESHOLD_AXIS       = 28_000.0
BN_QTY_THRESHOLD_KOTAK      = 43_000.0
BN_QTY_THRESHOLD_INDUSIND   = 16_500.0
BN_QTY_INTERVAL_MULTIPLIER  = 1.0

# Sizes the IV-estimate lookback window (app.engine.bn_pricing.estimate_iv
# is fed a slice of this many closes — see scheduler.py/backtest/data.py/
# backtest/engine.py) and backtest's warmup-days calculation. Originally
# sized for the now-removed composite RSI/MACD/EMA indicator gate's own
# convergence requirement (hence the name) — repurposed, not dead, so it
# stays; the RSI/EMA/MACD/pattern-score constants that gate actually used
# were removed with bn_signals.py itself.
BN_INDICATOR_LOOKBACK_BARS = 200

# BN Risk — starting paper-account balance. The old index-points target/
# stop/breakeven/trail constants (BN_TARGET_POINTS etc.) were removed
# 2026-09-21 alongside the scalp-strategy rewrite — see BN_SCALP_TARGET_RS/
# STOP_RS/TIME_STOP_S under "Static: Scalping strategy" below, which are
# premium-₹-denominated, not index-points, and frozen into the trade the
# same way these used to be.
# DYNAMIC (2026-09-25, explicit user decision — Settings page paper capital
# control) — see _DEFAULTS below / app/services/settings.py's "Paper
# Account" group. Read live by scheduler._load_funds (first-ever startup
# seed, before any `_BN_FUNDS` row exists in app_settings) and dashboard.
# reset_funds (the "Reset Funds" button) — both already read this via
# cfg.BN_STARTING_FUNDS at call time, so making it dynamic needed no other
# code change. Does NOT retroactively change an already-running balance —
# same "new decisions only" contract every other dynamic setting has.

# BN Options Pricing — synthetic Black-Scholes premium, no real option data
BN_RISK_FREE_RATE      = 0.065
BN_IV_MIN               = 0.20
BN_IV_MAX               = 0.70
BN_IV_DEFAULT            = 0.28
BN_IV_LOOKBACK_BARS      = 50
BN_IV_MANUAL_ENABLED     = False
BN_IV_MANUAL_VALUE       = 0.30

# BN Options Costs — placeholder rates (India options STT/txn charges change
# periodically; confirm current figures before trusting absolute backtest
# ₹ P&L — relative signal quality is insensitive to this).
BN_COST_BROKERAGE_FLAT = 20.0        # ₹ per executed order, flat
BN_COST_STT_SELL_PCT   = 0.001       # STT on sell-side premium value
BN_COST_TXN_PCT        = 0.0005      # exchange transaction charge
BN_COST_GST_PCT        = 0.18        # GST on (brokerage + txn)
BN_COST_SEBI_PCT       = 0.000001    # SEBI turnover fee

# Tick-wise engine — the BOUNDED-FALLBACK cadence, not the primary trigger
# any more (2026-09-24, explicit user decision): SchedulerService.
# _run_active_phase now wakes immediately on every real WebSocket tick
# (st.tick_event, set by MarketDataService._process_tick) and only falls
# back to this interval when the feed goes quiet, so wall-clock-only
# conditions (TIME_SCRATCH, FILL_MAX_WAIT, cooldown, phase transitions)
# still get checked on schedule. See scheduler.py's _run_active_phase
# docstring for the full reasoning.
TICK_EVAL_INTERVAL_MS = 100

# ── Static: NF (Nifty 50) Strategy — parallel to the BN block above.
#
# The old sideways-range/momentum/leader-vote/volume-surge/composite-
# indicator gate sequence (NF_SIDEWAYS_RANGE_MIN, NF_MOMENTUM_THRESHOLD,
# NF_ATR_PERIOD, NF_SAME_DIRECTION_REQUIRED, NF_ENTRY_COOLDOWN_S, and the
# RSI/EMA/MACD/score constants below) was fully REMOVED 2026-09-21 alongside
# nf_signals.py (which implemented it) — see BN's equivalent comment above.
# Unlike BN_SAME_DIRECTION_REQUIRED, NF's own version had no other reader
# (no NF equivalent of signal_study.py exists), so it's gone with the rest.

# NF Strategy — per-stock volume-surge thresholds. PLACEHOLDER values — no
# live volume data yet for these stocks on this feed; calibrate the same way
# BN's own thresholds were (see BN_QTY_THRESHOLD_* comment above). Same
# "informational stockCandles annotation, not the trading decision" caveat.
NF_QTY_THRESHOLD_HDFC       = 55_000.0
NF_QTY_THRESHOLD_RELIANCE   = 40_000.0
NF_QTY_THRESHOLD_ICICI      = 48_000.0
NF_QTY_THRESHOLD_INFY       = 35_000.0
NF_QTY_THRESHOLD_BHARTIARTL = 30_000.0
NF_QTY_THRESHOLD_ITC        = 30_000.0
NF_QTY_THRESHOLD_HCLTECH    = 20_000.0
NF_QTY_THRESHOLD_LT         = 15_000.0
NF_QTY_THRESHOLD_KOTAK      = 43_000.0
NF_QTY_THRESHOLD_AXIS       = 28_000.0
NF_QTY_THRESHOLD_SBI        = 18_000.0
NF_QTY_THRESHOLD_HUL        = 15_000.0
NF_QTY_INTERVAL_MULTIPLIER  = 1.0

# IV-estimate lookback window sizing — see BN_INDICATOR_LOOKBACK_BARS's
# comment above (repurposed the same way, not dead).
NF_INDICATOR_LOOKBACK_BARS = 200

# No NF_STARTING_FUNDS — BN and NF share one paper account balance
# (st.funds), seeded once from BN_STARTING_FUNDS; see scheduler._load_funds.

# NF Options Pricing — synthetic Black-Scholes premium, no real option data
NF_RISK_FREE_RATE      = 0.065
NF_IV_MIN               = 0.20
NF_IV_MAX               = 0.70
NF_IV_DEFAULT            = 0.28
NF_IV_LOOKBACK_BARS      = 50
NF_IV_MANUAL_ENABLED     = False
NF_IV_MANUAL_VALUE       = 0.30

# NF Options Costs — same placeholder rates as BN (confirm current India
# options STT/exchange-txn figures before trusting absolute ₹ P&L).
NF_COST_BROKERAGE_FLAT = 20.0
NF_COST_STT_SELL_PCT   = 0.001
NF_COST_TXN_PCT        = 0.0005
NF_COST_GST_PCT        = 0.18
NF_COST_SEBI_PCT       = 0.000001

# ── Static: Scalping strategy — Top-8 weighted-basket VWAP momentum + deep-
# ITM strike + weighted-order-book-imbalance (W-OBI) execution filter + a
# 12-second target/stop/time-scratch lifecycle. REPLACES the leader-vote/
# composite-indicator entry condition and the index-points target/stop
# above for BOTH instruments (2026-09-21, explicit user decision) — see
# app/engine/bn_entry_exit.py / nf_entry_exit.py's rewritten evaluate_entry/
# evaluate_exit. bn_signals.py/nf_signals.py themselves were fully DELETED
# (not just left unused) as part of this same 2026-09-21 rewrite — see this
# file's own note near BN_SAME_DIRECTION_REQUIRED above; a stale copy of
# this comment used to claim they were "left in place, unused, per this
# repo's existing revert-safety convention," which was true of the 2026-
# 09-19 leader-vote rewrite but became false the moment bn_signals.py/
# nf_signals.py were actually deleted (2026-09-23 fix, found in review —
# confirmed via `find app/engine -iname 'bn_signals*'` returning nothing but
# a stale .pyc). The BN_SIDEWAYS_RANGE_MIN-style constants above ARE still
# genuinely left in place, unused (they're plain config constants, not code
# to delete) — only the "bn_signals.py/nf_signals.py" part of the old claim
# was wrong.
#
# Fully simulated, live AND backtest — no real broker/order-routing or
# option order-book connection exists anywhere in this repo (see
# app/engine/wobi.py's module docstring for why W-OBI is a documented
# synthetic proxy, not real market depth, and CLAUDE.md's "Options pricing"
# note for why strike/premium always were synthetic Black-Scholes too).
#
# Following the 2026-09-09 "remove all except threshold" precedent (see
# this file's own module docstring + settings.py's), every value below is a
# plain STATIC attribute, not a Settings-page dynamic tunable — restart-only
# to change, same as everything else in this file (e.g. BN_STARTING_FUNDS
# above).

def _top_n_basket(weights: Dict[str, float], n: int) -> Dict[str, float]:
    """Top `n` tokens by index weight, renormalized to sum to 1.0."""
    top = sorted(weights.items(), key=lambda kv: -kv[1])[:n]
    total = sum(w for _, w in top)
    return {tok: w / total for tok, w in top}


SCALP_BASKET_SIZE = 8

# Top 8 of each index's own already-researched weight table (BN_INDEX_WEIGHTS/
# NF_INDEX_WEIGHTS above — see their own "real weights" provenance comments),
# renormalized to sum to 1.0 over just these 8. Restricted to
# BN_INDEX_WEIGHTS_CONFIRMED/NF_INDEX_WEIGHTS_CONFIRMED FIRST — ranking over
# the raw weight dicts directly would let an unconfirmed stock's flat
# equal-weight PLACEHOLDER (e.g. Union Bank of India/Yes Bank at BankNifty's
# 100/14=7.14%, since neither has ever had a real weight supplied — see
# BN_INDEX_WEIGHTS_CONFIRMED's own comment above) outrank a real, smaller,
# CONFIRMED weight (IndusInd Bank 6.28%, AU Small Finance Bank 5.55%) —
# caught by inspection when this ranked Union Bank/Yes Bank into BN's top 8
# ahead of both. For Nifty 50 this reproduces the user-supplied basket
# almost exactly (HDFC Bank/Reliance/ICICI/Bharti Airtel/TCS/ITC/L&T/SBI all
# rank in the real top 8); computed programmatically (not hand-copied) so a
# future weight-table correction flows through automatically instead of
# silently drifting out of sync.
BN_SCALP_BASKET: Dict[str, float] = _top_n_basket(
    {tok: w for tok, w in BN_INDEX_WEIGHTS.items() if tok in BN_INDEX_WEIGHTS_CONFIRMED},
    SCALP_BASKET_SIZE)
NF_SCALP_BASKET: Dict[str, float] = _top_n_basket(
    {tok: w for tok, w in NF_INDEX_WEIGHTS.items() if tok in NF_INDEX_WEIGHTS_CONFIRMED},
    SCALP_BASKET_SIZE)

# Composite momentum score threshold (%, weighted sum of each basket leg's
# (ltp-vwap)/vwap*100 — see app/engine/scalp_signals.compute_basket_reading).
# Score is a small percentage (basket legs rarely deviate >0.5% from session
# VWAP intraday), so this is deliberately a small number, not points.
# 2026-11-19 (user: "improve the strategy, continuous loss"): raised 0.08 -> 0.30. 70 live trades since
# 30 Oct by |score| at entry: <0.15 -> 36% wins, -1,165; 0.15-0.30 -> 46%, -582; >=0.30 -> 70%, +1,128
# (10 trades only - small sample, re-check after ~2 weeks). Fewer, stronger trades also cut fees (~89/trade).
# 2026-11-28: briefly raised to 0.50 (user request), then restored to 0.30 after analysing all 25 recorded
# trades (20-27 Nov): scores ranged only 0.30-0.51 and showed no win-rate gain above 0.30 (0.30-0.50: 8/23
# wins; >=0.50: 1/2), and the only profitable subset (3 SELL-on-GREEN against-trend trades, +308) had scores
# of 0.30-0.31 - a 0.50 threshold would have blocked all of them. Trades 22/25 were with-trend and lost.
# Static: needs an app restart.
BN_SCALP_SCORE_THRESHOLD = 0.30
NF_SCALP_SCORE_THRESHOLD = 0.30

# 60% Cumulative Weight Rule (2026-10-01, explicit user decision — REPLACES
# the old "top 2 heaviest-weighted legs must individually agree with the
# score's sign" direction-confirmation gate entirely). Once the composite
# score crosses the threshold above, this requires a genuine MAJORITY of
# the basket's total weight (not just its 2 heaviest names) to actually be
# on the signal's side of its own VWAP — closes a real gap the old rule
# had: 2 extreme-moving heavyweights could drag the score past threshold
# and both happen to agree with it, while the other 6 (54%+ of the
# basket's weight) sat on the opposite side the whole time. Static, same
# as BN_SCALP_SCORE_THRESHOLD/NF_SCALP_SCORE_THRESHOLD above (not a
# Settings-page value — not requested as one).
BN_SCALP_AGREEING_WEIGHT_MIN = 0.60
NF_SCALP_AGREEING_WEIGHT_MIN = 0.60

# Deep-ITM offset (points) from spot — CE: spot - offset, PE: spot + offset
# (app/engine/bn_pricing.get_itm_strike / nf_pricing.get_itm_strike). NF's
# 150 is the user-specified value (~3 strikes ITM at Nifty 50's real
# 50-point strike step); BN's 300 is this repo's own equivalent for
# BankNifty's real 100-point strike step (~3 strikes ITM the same way) —
# BankNifty has no source-of-truth value for this the way NF's does.
#
# TESTED 2026-09-21 against this repo's own black_scholes (IV floor 0.20,
# realistic T out to BankNifty's real ~30-day monthly cycle / NF's ~7-day
# weekly one): NEITHER offset reliably clears delta > 0.75 except very
# close to expiry — typical delta at these offsets runs ~0.58-0.72
# depending on days-to-expiry, only crossing 0.75 within a day or so of
# expiry. This is an explicit, confirmed user decision to keep both
# offsets as-is anyway (treating "delta > 0.75" as an aspirational target
# consistent with "a few strikes ITM," not a hard runtime guarantee) —
# see the code-review conversation this was confirmed in. To actually
# force delta > 0.75 across the full cycle would need a MUCH deeper
# offset (roughly BN~1200+, NF~500+ per that same test), which was
# considered too far from real strike liquidity to be worth it.
#
# DYNAMIC (2026-10-02, explicit user decision — "Dynamic Strike Selection")
# — moved into _DEFAULTS below / app/services/settings.py's "Strike &
# Execution Pricing" group, DEFAULTS UNCHANGED (300.0/150.0 — explicit user
# decision to keep current behavior rather than reset to 0). get_itm_strike
# already mathematically reduces to the exact ATM strike when offset==0
# (raw = spot, unchanged math) — no call-site logic needed changing, only
# making the value Settings-adjustable.

# W-OBI execution filter minimum ratio — see app/engine/wobi.py. Same
# formula and threshold for BOTH CE and PE entries: W-OBI is computed on
# the CHOSEN option's OWN synthetic depth (not the underlying's), and for
# either option type a bid-heavy top-2 book is what "path of least
# resistance" means for someone about to go long that specific contract.
BN_WOBI_MIN_RATIO = 2.5
NF_WOBI_MIN_RATIO = 2.5

# 12-second execution lifecycle — target/stop are on the OPTION PREMIUM
# (₹), not the underlying index, and apply identically regardless of
# CE/PE: either way this strategy is LONG one option leg, so "premium up
# ₹target = win, premium down ₹stop = loss" needs no direction branching
# (unlike the old index-points target/stop, which did). See
# bn_entry_exit.evaluate_exit / nf_entry_exit.evaluate_exit.
# DYNAMIC (2026-09-25, explicit user decision — Settings page target/stop
# control) — see _DEFAULTS below / app/services/settings.py's "Scalp
# Timing" group (joins BN_SCALP_TIME_STOP_S/NF_SCALP_TIME_STOP_S there,
# same risk-parameter family). Frozen onto the trade at entry like every
# other risk parameter (BNTrade/NFTrade.target_rs/stop_rs), so a live edit
# never affects an already-open trade. Unlike TIME_STOP_S, these ARE
# meaningful backtest per-run overrides (bt=True) — app/backtest/engine.py
# actually simulates a target/stop touch (fills.resolve_premium_touch), so
# there's no fidelity gap here the way there is for the 12s time-stop.

# Hard time-stop (seconds) — if neither target nor stop is touched first,
# force a scratch exit the instant this elapses. Checked every tick-loop
# pass against (now - trade.entry_time), NOT a separate asyncio.sleep(12)-
# based task — see the handover note on why: short version, a second
# concurrent timer task racing to mutate the SAME st.active_trade/
# st.active_trade_nf (this engine's hard "at most one active trade"
# invariant, see CLAUDE.md) would only add risk, not precision. The tick
# loop itself is now tick-DRIVEN, not purely a 100ms timer (2026-09-24 —
# see scheduler.py's _run_active_phase), but TICK_EVAL_INTERVAL_MS is still
# the worst-case bound this 12s window gets checked against even during a
# quiet feed with no new ticks at all.
# DYNAMIC (2026-09-23, explicit user decision — Settings page time
# management) — see _DEFAULTS below / app/services/settings.py's "Scalp
# Timing" group. Frozen onto the trade at entry like every other risk
# parameter (BNTrade/NFTrade.time_stop_s), so a live edit never affects an
# already-open trade.

# Marketable-exit slippage (₹) modeled on a forced time-scratch — "cancel
# the resting passive target order and fire a marketable limit exit (Bid-1
# tick)" crosses the spread, so the fill is a little worse than the
# last-marked premium. Same idea as the existing (index-side) SLIPPAGE_BPS
# backtest convention, just premium-denominated here since that's what this
# strategy's exit is denominated in.
#
# VESTIGIAL as of 2026-10-02 (explicit user decision — "Dynamic Spread
# Penalty... spread_penalty replaces it entirely") — BN_SPREAD_PENALTY_RS/
# NF_SPREAD_PENALTY_RS below now models spread-crossing slippage on EVERY
# entry/exit fill (not just TIME_SCRATCH), so these two values are no
# longer read by any real settlement math (bn_entry_exit.py/nf_entry_exit.py
# evaluate_exit/resolve_delayed_exit_premium, bn_trade.py/nf_trade.py
# force_close). Kept only because BNTrade/NFTrade.scratch_slippage_rs stays
# a real dataclass field (duck-type compatibility with any code still
# constructing a trade the old way) — same "kept, not deleted" treatment
# this file already gives breakeven_trigger/trail_trigger/trail_distance.
BN_SCALP_SCRATCH_SLIPPAGE_RS = 0.10
NF_SCALP_SCRATCH_SLIPPAGE_RS = 0.10

# Cooldown between scalp trades — default much shorter than the old
# (now-removed) 60s BN_ENTRY_COOLDOWN_S/NF_ENTRY_COOLDOWN_S, since a trade
# now resolves in ~12s, not minutes. Moved into _DEFAULTS/dynamic below
# (2026-10-01, found in review — this had been described as "dynamic since
# 2026-09-23" throughout this doc's own history, but was actually still a
# plain static attribute with no SPEC entry at all; the Settings page
# genuinely never had a cooldown control until now, which is exactly what a
# user noticed: "cooldown time set option not showing in settings page").

# ── Risk guardrails (shared by BOTH instruments — one set of limits, not a
# separate pair per instrument): trading windows + a hard cap on executed
# trades/day, enforced inside evaluate_entry for the algo path and again
# inside bn_trade.place_paper_order/nf_trade.place_paper_order (covers the
# manual-order path too — see there) so nothing can exceed it either way.
# The window HOUR/MIN pairs are DYNAMIC as of 2026-09-23 (explicit user
# decision — Settings page time management, "when to start the trading") —
# see _DEFAULTS below / settings.py's "Scalp Timing" group; read live every
# tick via _in_trading_window(now), so an edit takes effect immediately,
# same as every other dynamic tunable (never frozen onto a trade — the
# window only gates NEW entries, not an already-open trade's exit).
# SCALP_MAX_TRADES_PER_DAY moved into _DEFAULTS below, DYNAMIC as of
# 2026-09-25 (explicit user decision — hit the "Max 5 trades/day reached"
# rejection and wanted it Settings-adjustable). Also joins the "Scalp
# Timing" group, and — like target/stop, unlike time-stop — a genuine
# `bt: True` backtest override: evaluate_entry (the function backtest's
# _try_entry calls directly) reads this same cfg value for its own
# trades_today gate, so a per-run override really does change how many
# trades a backtest day can take, not a silent no-op.

# Shared lookback (bars) for risk_guardrails.is_flat_market — static, not a
# Settings-page value, same treatment as every other "how many bars" detail
# in this file (e.g. BN_INDICATOR_LOOKBACK_BARS's own IV lookback). 3 closed
# 5m bars = a 15-minute window.
FLAT_MARKET_LOOKBACK_BARS = 3

# ── Dynamic tunables — hard defaults. Only BN/NF Alerts remain here (2026-
# 09-09, explicit user decision "remove all except threshold") — everything
# else above is now a plain static attribute. ─────────────────────────────
_DEFAULTS: Dict[str, Any] = {
    # ── Dashboard price-move alerts (browser Notification API, client-side
    # only — not read anywhere in the trading engine) — per-leader-stock,
    # fires when THAT stock's latest bar |close-open| move exceeds its own
    # threshold, in raw POINTS (see BN_PRICE_ALERT_ATTR/NF_PRICE_ALERT_ATTR
    # above — matches the Stock Candles table's own cell numbers directly,
    # an explicit user decision over %, which obscures that relationship).
    # Defaults are ballparked per stock's own price level (roughly what a
    # 0.5% move would have been), not one flat number — a flat points value
    # would be trivially crossed on an expensive stock (e.g. LT ~4000) and
    # nearly unreachable on a cheap one (e.g. KOTAK ~400). Recalibrate from
    # observed live bars, same caveat as the qty-surge thresholds.
    "BN_PRICE_ALERT_PTS_HDFC":     0.4,
    "BN_PRICE_ALERT_PTS_ICICI":    0.4,
    "BN_PRICE_ALERT_PTS_SBI":      0.4,
    "BN_PRICE_ALERT_PTS_AXIS":     0.4,
    "BN_PRICE_ALERT_PTS_KOTAK":    0.4,
    "BN_PRICE_ALERT_PTS_INDUSIND": 0.4,

    "NF_PRICE_ALERT_PTS_HDFC":       3.5,   # ~725
    "NF_PRICE_ALERT_PTS_RELIANCE":   6.5,   # ~1300
    "NF_PRICE_ALERT_PTS_ICICI":      7.0,   # ~1413
    "NF_PRICE_ALERT_PTS_INFY":       5.5,   # ~1130
    "NF_PRICE_ALERT_PTS_BHARTIARTL": 9.5,   # ~1945
    "NF_PRICE_ALERT_PTS_ITC":        1.5,   # ~270
    "NF_PRICE_ALERT_PTS_HCLTECH":    8.0,   # ~1600
    "NF_PRICE_ALERT_PTS_LT":         20.0,  # ~4077
    "NF_PRICE_ALERT_PTS_KOTAK":      2.0,   # ~398
    "NF_PRICE_ALERT_PTS_AXIS":       6.0,   # ~1237
    "NF_PRICE_ALERT_PTS_SBI":        5.0,   # ~1035
    "NF_PRICE_ALERT_PTS_HUL":        10.0,  # ~2043

    # "Leader consensus" alert — fires when at least this many leaders have
    # BOTH crossed their own BN_PRICE_ALERT_PTS_*/NF_PRICE_ALERT_PTS_*
    # threshold AND are moving the same direction (all up or all down) on
    # the same tick. Separate from (and in addition to) the per-stock alert
    # above. Client-side only, see static/js/alerts.js.
    "BN_ALERT_CONSENSUS_REQUIRED": 4,   # of 6 leaders
    "NF_ALERT_CONSENSUS_REQUIRED": 8,   # of 12 leaders

    # ── Scalp timing + risk (2026-09-23/25, explicit user decisions) — the
    # two trading windows (shared by BOTH instruments, see bn_entry_exit.
    # _in_trading_window/nf_entry_exit._in_trading_window), the per-
    # instrument hard time-stop (seconds) on the 12-second execution
    # lifecycle, and (since 2026-09-25) the premium target/stop themselves.
    # Read live — windows gate new entries only; time-stop/target/stop are
    # all frozen onto the trade at entry (BNTrade/NFTrade.time_stop_s/
    # target_rs/stop_rs).
    # SCAN_START/CUTOFF (2026-09-29, explicit user decision) — the
    # WAIT_ZONE->ACTIVE and ACTIVE->CUTOFF phase-driver transitions
    # themselves, previously static/restart-only (see their own comment near
    # the now-removed static declarations above). Not trading windows like
    # SCALP_WINDOW1/2 below — these gate the WHOLE session's phase, so
    # SCAN_START >= CUTOFF or CUTOFF >= the (still-static) SESSION_END would
    # each silently break a whole phase transition for the rest of the day —
    # both validated in settings.py's validate_scalp_windows.
    "SCAN_START_HOUR": 9, "SCAN_START_MIN": 30,
    "CUTOFF_HOUR": 15, "CUTOFF_MIN": 0,
    "SCALP_WINDOW1_START_HOUR": 9,  "SCALP_WINDOW1_START_MIN": 45,
    "SCALP_WINDOW1_END_HOUR":   11, "SCALP_WINDOW1_END_MIN":   15,
    "SCALP_WINDOW2_START_HOUR": 13, "SCALP_WINDOW2_START_MIN": 45,
    "SCALP_WINDOW2_END_HOUR":   14, "SCALP_WINDOW2_END_MIN":   45,
    "BN_SCALP_TIME_STOP_S": 12.0,
    "NF_SCALP_TIME_STOP_S": 12.0,
    # Cooldown between scalp trades (2026-10-01, found in review — see the
    # now-removed static declaration's own comment above). Backtest uses the
    # same gate (evaluate_entry's last_exit_time check) but a per-run override
    # is effectively a no-op there (corrected 2026-11-28): decisions are once
    # per 5m bar, so it only blocks a same-bar re-entry (any value 1..300
    # behaves identically) and does not model trade spacing.
    # 2026-11-28 (explicit user decision, "give gap to trades"): default raised 15 -> 60 s. On
    # 2026-11-23 the 15 s gap let BN and NF each re-fire off the same signal every ~16 s and the
    # shared cap of 5 was spent in 35 s (4 stop hits).
    "BN_SCALP_COOLDOWN_S": 60.0,
    "NF_SCALP_COOLDOWN_S": 60.0,
    # Target/stop on the OPTION PREMIUM itself (₹), added to this group
    # 2026-09-25 (explicit user decision — Settings page target/stop
    # control): frozen onto the trade at entry same as time-stop above, and
    # (unlike time-stop) a real, meaningful bt=True backtest override —
    # see config.py's own comment on the now-removed static originals of
    # these four keys for why.
    "BN_SCALP_TARGET_RS": 6.00,
    "BN_SCALP_STOP_RS":   4.00,
    "NF_SCALP_TARGET_RS": 6.00,
    "NF_SCALP_STOP_RS":   4.00,
    # Shared (not per-instrument) daily trade cap, added to this group
    # 2026-09-25 (explicit user decision). NOT frozen onto a trade — it
    # gates whether a NEW trade can open, read live every check via
    # risk_guardrails.max_trades_ok, same as the trading windows above.
    # 2026-11-28 (explicit user decision): default raised 5 -> 100. The old cap of 5 used to bound a same-signal
    # re-entry burst (all 5 spent in 35 s on 2026-11-23); now only the 60 s cooldown and the entry filters do.
    "SCALP_MAX_TRADES_PER_DAY": 100,

    # Trend-fade entry filter (2026-10-12, data-driven decision — real trade
    # history analysis of 1200 live trades showed WITH-trend entries (BUY on
    # a day already trading GREEN, SELL on a day already RED) net
    # -₹32,266.76 combined, while AGAINST-trend entries (BUY on RED, SELL on
    # GREEN) net +₹1,282.70 over the same period — a real, if modest-sample,
    # reversal across both instruments. Gated at the CALLER level in
    # scheduler.py's _tick_entries/_tick_entries_nf, reusing the existing
    # risk_guardrails.day_candle_color diagnostic (already computed every
    # trade, previously informational-only) as an actual entry gate — does
    # NOT touch evaluate_entry's own signature, matching CLAUDE.md's "do it
    # at the caller level" convention. Defaults to ON since that's the
    # change being deployed, but fully toggleable live with no restart if it
    # doesn't hold up — this is a real behavior change (cuts trade volume by
    # roughly 90%), not a bug fix, so it's a dynamic setting, not hardcoded.
    # 2026-11-28: switched to False earlier that day, then back to True (explicit user decision) after the
    # review showed with-trend entries lost (-32,267 vs +1,283 against-trend, 2026-10-12 analysis).
    "BN_REQUIRE_AGAINST_TREND": True,
    "NF_REQUIRE_AGAINST_TREND": True,

    # Opposite of the filter above (2026-10-23, explicit user decision) —
    # "only trade WITH today's established trend" instead of against it.
    # Mutually exclusive with BN_REQUIRE_AGAINST_TREND/NF_REQUIRE_AGAINST_
    # TREND (enabling both for the same instrument would reject every
    # GREEN/RED-day signal and only let FLAT-day signals through, a
    # confusing state nobody actually wants) — enforced by
    # settings.validate_scalp_windows, which despite its name is this
    # repo's one shared cross-field validation checkpoint (see its own
    # docstring). Defaults to OFF, same as BN_REQUIRE_MIN_VOLATILITY —
    # conventional "trade with the trend" wisdom, but NOT what this app's
    # own real trade history showed (see BN_REQUIRE_AGAINST_TREND's
    # comment above) — offered as an available lever, not a recommendation.
    # 2026-11-28: briefly True, back to False (explicit user decision). Must never be True together with
    # the matching *_REQUIRE_AGAINST_TREND (rejected by validate_scalp_windows); that one is now True.
    "BN_REQUIRE_WITH_TREND": False,
    "NF_REQUIRE_WITH_TREND": False,

    # Flat-market entry filter (2026-10-23, explicit user decision — "don't
    # trade in a flat market" toggle). Gated at the CALLER level in
    # scheduler.py's _tick_entries/_tick_entries_nf, same convention as
    # BN_REQUIRE_AGAINST_TREND above — see risk_guardrails.is_flat_market for
    # the actual check. Defaults to OFF, unlike the trend filter: this
    # hasn't been validated against real trade history, only sanity-checked
    # against one real incident (2026-10-22's BankNifty chop), where it
    # turned out that day's own 3-bar range was NOT unusually low — so this
    # is offered as an available lever, not a proven fix. Thresholds are
    # instrument-specific (BankNifty trades ~2.4x Nifty 50's index level, so
    # the same ₹/point move is a much bigger % move for NF) — picked from
    # this app's own recorded 5m-bar ranges (BN's quietest observed 3-bar
    # stretches were single digits to ~20pts; NF scaled proportionally).
    # 2026-11-28 (explicit user decision): default switched False -> True (flat-market skip ON).
    "BN_REQUIRE_MIN_VOLATILITY": True,
    "NF_REQUIRE_MIN_VOLATILITY": True,
    "BN_MIN_VOLATILITY_PTS": 20.0,
    "NF_MIN_VOLATILITY_PTS": 10.0,

    # ── Paper account (2026-09-25, explicit user decision — Settings page
    # capital control). Seeds st.funds on a genuinely first-ever startup
    # (before any `_BN_FUNDS` row exists in app_settings — scheduler.
    # _load_funds) and is what "Reset Funds" (dashboard.reset_funds)
    # resets the live balance back to. Does NOT retroactively change an
    # already-running balance's current value.
    "BN_STARTING_FUNDS": 100_000.0,

    # ── Execution simulation (2026-09-24, explicit user decision) — realistic
    # order-placement lag. An algo-fired entry signal does not fill instantly
    # at the signal's own price: it waits ENTRY_FILL_DELAY_MS (simulated API
    # lag), then fills at whatever the NEXT genuinely-new live tick shows —
    # not the price the signal fired at (realistic slippage). The automatic
    # target/stop/time-scratch exit gets the same treatment via
    # EXIT_FILL_DELAY_MS, symmetric fill-at-next-tick semantics. Neither
    # delay applies to a manual order/exit or the 15:30 EOD square-off — see
    # bn_trade.py/nf_trade.py's arm_pending_entry/try_fill_pending_entry and
    # check_tick_exit. FILL_MAX_WAIT_MS is a bounded fallback: if no
    # genuinely new tick arrives this long after the delay elapses (a
    # momentarily idle feed), fill at whatever price is current rather than
    # stalling the single-trade slot indefinitely. Live-only (bt=False in
    # settings.py's "Execution Delay" group) — backtest has no tick stream to
    # simulate any of this against, same fidelity gap as BN_SCALP_TIME_STOP_S.
    "BN_ENTRY_FILL_DELAY_MS": 300.0,
    "NF_ENTRY_FILL_DELAY_MS": 300.0,
    "BN_EXIT_FILL_DELAY_MS":  200.0,
    "NF_EXIT_FILL_DELAY_MS":  200.0,
    "BN_FILL_MAX_WAIT_MS":    1500.0,
    "NF_FILL_MAX_WAIT_MS":    1500.0,

    # Paper-trade option pricing (live only): price entries/exits from the broker's REAL option
    # LTP (streamed via the websocket server) instead of a Black-Scholes calculation. See
    # app/services/option_prices.py. OPTION_PRICE_MAX_AGE_S is how recent a real tick must be to
    # OPEN a trade (an exit always uses the latest known price, however old).
    "USE_REAL_OPTION_PRICES": True,
    "OPTION_PRICE_MAX_AGE_S": 20.0,

    # ── Strike & execution pricing (2026-10-02, explicit user decision —
    # "Dynamic Strike Selection" + "Dynamic Spread Penalty"). ITM_OFFSET is
    # bt=True (backtest's shared evaluate_entry calls get_itm_strike with
    # this same value); SPREAD_PENALTY_RS is bt=False (backtest's exit side
    # is a documented fork with its own independent SLIPPAGE_BPS model —
    # see settings.py's SPEC comment on these two keys for the full
    # reasoning).
    #
    # ITM_OFFSET_POINTS: see the now-removed static declaration's own
    # comment above for the offset-vs-delta analysis. Defaults UNCHANGED
    # (300.0/150.0) — an explicit user decision to preserve current live
    # behavior; set to 0 from the Settings page to trade the exact ATM
    # strike instead of a deep-ITM one.
    "BN_ITM_OFFSET_POINTS": 300.0,
    "NF_ITM_OFFSET_POINTS": 150.0,
    # SPREAD_PENALTY_RS: flat ₹ amount simulating crossing the bid/ask
    # spread on every real fill — ADDED to the Black-Scholes mark on every
    # entry fill (fill_delayed_entry, place_manual_order), SUBTRACTED on
    # every exit fill (resolve_delayed_exit_premium, force_close), for
    # EVERY exit reason (TARGET/STOP/TIME_SCRATCH/EOD/MANUAL EXIT alike) —
    # replaces BN_SCALP_SCRATCH_SLIPPAGE_RS/NF_SCALP_SCRATCH_SLIPPAGE_RS
    # above entirely (that only ever applied to TIME_SCRATCH). Frozen onto
    # the trade at entry (BNTrade/NFTrade.spread_penalty), same as every
    # other risk parameter, so a live Settings edit never affects an
    # already-open trade's own economics.
    "BN_SPREAD_PENALTY_RS": 1.00,
    "NF_SPREAD_PENALTY_RS": 1.00,
}

_runtime_overrides: Dict[str, Any] = {}
_thread_ctx = threading.local()


def __getattr__(name: str) -> Any:
    """PEP 562 resolver for dynamic tunables (static attrs never reach here)."""
    try:
        default = _DEFAULTS[name]
    except KeyError:
        raise AttributeError(
            f"module 'app.config' has no attribute {name!r}"
        ) from None
    local = getattr(_thread_ctx, "overrides", None)
    if local is not None and name in local:
        return local[name]
    return _runtime_overrides.get(name, default)


def __dir__() -> List[str]:
    return sorted(list(globals().keys()) + list(_DEFAULTS.keys()))


# ── Runtime-override management (Settings page / DB) ──────────────────────────
# (is_dynamic/runtime_overrides/settings_generation removed 2026-09-22 — a
# read-only introspection API with zero callers anywhere in the repo; the
# _settings_generation counter that fed settings_generation() was write-only
# for the same reason. dynamic_defaults() stays — settings.py's import-time
# drift assertion and describe() both genuinely use it.)

def dynamic_defaults() -> Dict[str, Any]:
    return dict(_DEFAULTS)


def set_runtime_overrides(changes: Dict[str, Any]) -> None:
    """Apply validated overrides globally (event-loop callers only)."""
    unknown = set(changes) - set(_DEFAULTS)
    if unknown:
        raise KeyError(f"unknown config keys: {sorted(unknown)}")
    _runtime_overrides.update(changes)


def clear_runtime_overrides(keys: Optional[List[str]] = None) -> None:
    if keys is None:
        _runtime_overrides.clear()
    else:
        for k in keys:
            _runtime_overrides.pop(k, None)


# ── Per-thread overrides (backtest workers ONLY — never the event loop) ──────

@contextmanager
def thread_overrides(overrides: Dict[str, Any]) -> Iterator[None]:
    """
    Scope config overrides to the current thread. Used by backtest day-workers
    so a run's parameters never leak into the live engine, whose event loop
    keeps reading the global runtime values.
    """
    prev = getattr(_thread_ctx, "overrides", None)
    merged = dict(prev) if prev else {}
    merged.update(overrides)
    _thread_ctx.overrides = merged
    try:
        yield
    finally:
        _thread_ctx.overrides = prev
