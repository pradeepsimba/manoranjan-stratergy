from __future__ import annotations

"""
Dynamic settings registry + persistence.

As of 2026-09-09 (explicit user decision, "remove all except threshold"),
most former tunables (strategy gates, risk, options pricing/costs, qty-surge
thresholds, engine tick interval) became plain static attributes in
app.config, no longer editable from Settings or per backtest run. BN/NF
Alerts (client-side price-move notification thresholds) remained the only
survivors — until 2026-09-23 (explicit user decision, "time management" —
see the "Scalp Timing" group below), which made the two trading windows and
the per-instrument scalp time-stop dynamic again. The "time" coercion
machinery, previously unused generic infrastructure, is now actually
exercised by that group's 4 virtual "HH:MM" keys.

SPEC declares every runtime-editable tunable: display metadata, type, bounds,
and whether it may be overridden per-backtest-run ("bt"). Values themselves
live in app.config (defaults + runtime overrides); this module validates user
input and persists overrides to the app_settings table so they survive
restarts.

Add a new tunable by adding its default to app.config._DEFAULTS AND an entry
here — nothing else is required for it to appear on the Settings page.
"""

import asyncio
import math
import re
from typing import Any, Dict, List, Optional

import app.config as cfg

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# Keys in app_settings that are NOT config overrides (day/persistent internal
# state). Prefixed with "_" and skipped by the settings loader.
INTERNAL_PREFIX = "_"
BN_FUNDS_KEY = "_BN_FUNDS"   # persisted running paper-account balance


def _s(key: str, label: str, type_: str, group: str, *,
       min_: Optional[float] = None, max_: Optional[float] = None,
       step: Optional[float] = None, help_: str = "", bt: bool = True,
       parts: Optional[tuple] = None,
       choices: Optional[list] = None,
       cond: Optional[str] = None) -> Dict[str, Any]:
    return {"key": key, "label": label, "type": type_, "group": group,
            "min": min_, "max": max_, "step": step, "help": help_,
            "bt": bt, "parts": parts, "choices": choices, "cond": cond}


SPEC: List[Dict[str, Any]] = [
    # ── Dashboard price-move alerts — client-side only (browser Notification
    # API), never read by the trading engine itself; see static/js/alerts.js.
    # Per leader stock (BN_PRICE_ALERT_ATTR/NF_PRICE_ALERT_ATTR wiring), in
    # raw POINTS — matches the Stock Candles table's own cell numbers
    # directly (an explicit user decision over %, which obscures that
    # relationship and was a recurring source of confusion). Split into
    # "BN Alerts"/"NF Alerts" (not one "Alerts" group) so the Settings
    # page's BankNifty/Nifty 50 instrument filter can tell them apart —
    # that filter keys off the "BN "/"NF " group-name prefix, same as every
    # other group.
    _s("BN_PRICE_ALERT_PTS_HDFC", "HDFC BANK move alert (pts)", "float", "BN Alerts",
       min_=0.1, max_=500, step=0.1, bt=False,
       help_="Browser notification when this leader's latest bar |close-open| move exceeds this many points."),
    _s("BN_PRICE_ALERT_PTS_ICICI", "ICICI BANK move alert (pts)", "float", "BN Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("BN_PRICE_ALERT_PTS_SBI", "STATE BANK OF INDIA move alert (pts)", "float", "BN Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("BN_PRICE_ALERT_PTS_AXIS", "AXIS BANK move alert (pts)", "float", "BN Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("BN_PRICE_ALERT_PTS_KOTAK", "KOTAK BANK move alert (pts)", "float", "BN Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("BN_PRICE_ALERT_PTS_INDUSIND", "INDUSIND BANK move alert (pts)", "float", "BN Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("BN_ALERT_CONSENSUS_REQUIRED", "Leaders required for consensus alert", "int", "BN Alerts",
       min_=1, max_=6, bt=False,
       help_="Separate alert when at least this many of the 6 leaders cross their own move-alert threshold in the SAME direction."),

    _s("NF_PRICE_ALERT_PTS_HDFC", "HDFC BANK move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False,
       help_="Browser notification when this leader's latest bar |close-open| move exceeds this many points."),
    _s("NF_PRICE_ALERT_PTS_RELIANCE", "RELIANCE INDUSTRIES move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_ICICI", "ICICI BANK move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_INFY", "INFOSYS move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_BHARTIARTL", "BHARTI AIRTEL move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_ITC", "ITC move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_HCLTECH", "HCL TECHNOLOGIES move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_LT", "LARSEN & TOUBRO move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_KOTAK", "KOTAK BANK move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_AXIS", "AXIS BANK move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_SBI", "STATE BANK OF INDIA move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_PRICE_ALERT_PTS_HUL", "HINDUSTAN UNILEVER move alert (pts)", "float", "NF Alerts",
       min_=0.1, max_=500, step=0.1, bt=False),
    _s("NF_ALERT_CONSENSUS_REQUIRED", "Leaders required for consensus alert", "int", "NF Alerts",
       min_=1, max_=12, bt=False,
       help_="Separate alert when at least this many of the 12 leaders cross their own move-alert threshold in the SAME direction."),

    # ── Scalp timing (2026-09-23, explicit user decision) — no "BN "/"NF "
    # prefix on this group's name, so it always shows regardless of the
    # Settings page's instrument filter (see settings.js's applyFilter —
    # only a prefixed group name is ever hidden by that filter). Windows are
    # genuinely shared by both instruments; the two time-stop entries below
    # are per-instrument but small enough to keep in the same group rather
    # than splitting it in two for just one setting each.
    # Added 2026-09-29 (explicit user decision — real confusion: setting
    # "Trading window 1 start" earlier than this had no effect, since the
    # session couldn't go ACTIVE that early anyway, and this value had NO
    # Settings-page control at all before now). Distinct from the two
    # trading windows below — this is the WHOLE-SESSION WAIT_ZONE->ACTIVE
    # transition, not a sub-window within an already-active session. bt=True:
    # app/backtest/engine.py's _simulate_day_impl reads this same value for
    # its own scan_start, so a per-run override genuinely changes which bars
    # a backtest day considers eligible for entry.
    _s("SCAN_START", "Session goes ACTIVE from", "time", "Scalp Timing",
       parts=("SCAN_START_HOUR", "SCAN_START_MIN"),
       help_="The session (both instruments) can't take its first entry before this time — WAIT_ZONE holds until then. Must be earlier than the CUTOFF setting below, or the session would never go active at all."),
    # Added the same day as SCAN_START above, for the same reason — a user
    # pointed at the dashboard's CUTOFF phase badge and asked for this same
    # treatment. WHOLE-SESSION ACTIVE->CUTOFF transition (exits only from
    # here on), not a trading sub-window. bt=True: app/backtest/engine.py's
    # _simulate_day_impl reads this same value for its own cutoff bound.
    _s("CUTOFF", "No new entries after (CUTOFF)", "time", "Scalp Timing",
       parts=("CUTOFF_HOUR", "CUTOFF_MIN"),
       help_="The session (both instruments) stops taking new entries from this time on — exits only until SESSION_END. Must be after SCAN_START and before the (static) 15:30 session end, or a whole phase would silently never trigger."),
    _s("SCALP_WINDOW1_START", "Trading window 1 — start", "time", "Scalp Timing",
       parts=("SCALP_WINDOW1_START_HOUR", "SCALP_WINDOW1_START_MIN"),
       help_="No new entries (either instrument) before this time. Checked live every tick."),
    _s("SCALP_WINDOW1_END", "Trading window 1 — end", "time", "Scalp Timing",
       parts=("SCALP_WINDOW1_END_HOUR", "SCALP_WINDOW1_END_MIN"),
       help_="No new entries after this time until window 2 opens."),
    _s("SCALP_WINDOW2_START", "Trading window 2 — start", "time", "Scalp Timing",
       parts=("SCALP_WINDOW2_START_HOUR", "SCALP_WINDOW2_START_MIN")),
    _s("SCALP_WINDOW2_END", "Trading window 2 — end", "time", "Scalp Timing",
       parts=("SCALP_WINDOW2_END_HOUR", "SCALP_WINDOW2_END_MIN"),
       help_="No new entries after this time for the rest of the day."),
    # bt=False (2026-09-24, found in review): app/backtest/engine.py's
    # _try_exit never reads pos.time_stop_s — per CLAUDE.md's documented
    # backtest-fidelity limitation, backtest has no sub-5-minute data, so it
    # always resolves on the entry bar's immediate next bar (open/high/low
    # touch, else a TIME_SCRATCH at that bar's close) regardless of this
    # value. Offering it as a per-run bt override silently misled whoever
    # used it into thinking a longer/shorter time-stop would change the
    # simulated outcome — it never did. Still a real, dynamic LIVE-only
    # tunable; only the backtest per-run override is disabled.
    _s("BN_SCALP_TIME_STOP_S", "BankNifty time-stop (s)", "float", "Scalp Timing",
       min_=1, max_=1800, step=1, bt=False,
       help_="Force a scratch exit if neither target nor stop is touched within this many seconds of entry. Frozen at entry — a live edit never affects an already-open trade. Live-only: has no effect on backtest, which always resolves on the next 5m bar regardless of this value (no sub-5-minute historical data exists to simulate the real time-stop)."),
    _s("NF_SCALP_TIME_STOP_S", "Nifty 50 time-stop (s)", "float", "Scalp Timing",
       min_=1, max_=1800, step=1, bt=False,
       help_="Force a scratch exit if neither target nor stop is touched within this many seconds of entry. Frozen at entry — a live edit never affects an already-open trade. Live-only: has no effect on backtest, which always resolves on the next 5m bar regardless of this value (no sub-5-minute historical data exists to simulate the real time-stop)."),
    # Added 2026-10-01 (found in review — this had been claimed "dynamic
    # since 2026-09-23" throughout this doc's own history, but was actually
    # still a plain static config.py attribute with no SPEC entry at all; a
    # user looking for it on the Settings page correctly found nothing
    # there). bt stays True, but (corrected 2026-11-28) a backtest per-run
    # override is effectively a NO-OP: backtest runs evaluate_entry once per
    # 5m bar with now = the bar START and Portfolio.last_exit_time = the exit
    # bar's start, so elapsed is 0 s for a same-bar re-entry (always blocked,
    # for any value >= 1) and >= 300 s for every later bar (never blocked,
    # since the max is 300). Not a code defect - there is no sub-bar time to
    # model - but it does NOT simulate trade spacing.
    _s("BN_SCALP_COOLDOWN_S", "BankNifty cooldown (s)", "float", "Scalp Timing",
       min_=1, max_=300, step=1,
       help_="Block new entries for this many seconds after a trade closes (win, loss, or time-scratch) — prevents immediately re-firing off the same still-settling move. Live only for practical purposes: a backtest decides once per 5m bar, so it can only block a re-entry in the SAME bar as the exit and does not model trade spacing (any value from 1 to 300 behaves identically there)."),
    _s("NF_SCALP_COOLDOWN_S", "Nifty 50 cooldown (s)", "float", "Scalp Timing",
       min_=1, max_=300, step=1,
       help_="Block new entries for this many seconds after a trade closes (win, loss, or time-scratch) — prevents immediately re-firing off the same still-settling move. Live only for practical purposes: a backtest decides once per 5m bar, so it can only block a re-entry in the SAME bar as the exit and does not model trade spacing (any value from 1 to 300 behaves identically there)."),
    # Added to this group 2026-09-25 (explicit user decision — target/stop
    # control from Settings). bt=True (the default, no override needed) —
    # unlike time-stop above, app/backtest/engine.py's _try_exit DOES
    # actually simulate a target/stop touch against these two values
    # (fills.resolve_premium_touch), so a per-run override here genuinely
    # changes simulated results, not a silent no-op.
    _s("BN_SCALP_TARGET_RS", "BankNifty target (₹)", "float", "Scalp Timing",
       min_=0.25, max_=50, step=0.25,
       help_="Exit profitably once the option premium rises this many rupees above the entry premium. Frozen at entry — a live edit never affects an already-open trade."),
    _s("BN_SCALP_STOP_RS", "BankNifty stop-loss (₹)", "float", "Scalp Timing",
       min_=0.25, max_=50, step=0.25,
       help_="Exit at a loss once the option premium falls this many rupees below the entry premium. Frozen at entry — a live edit never affects an already-open trade."),
    _s("NF_SCALP_TARGET_RS", "Nifty 50 target (₹)", "float", "Scalp Timing",
       min_=0.25, max_=50, step=0.25,
       help_="Exit profitably once the option premium rises this many rupees above the entry premium. Frozen at entry — a live edit never affects an already-open trade."),
    _s("NF_SCALP_STOP_RS", "Nifty 50 stop-loss (₹)", "float", "Scalp Timing",
       min_=0.25, max_=50, step=0.25,
       help_="Exit at a loss once the option premium falls this many rupees below the entry premium. Frozen at entry — a live edit never affects an already-open trade."),
    # Added to this group 2026-09-25 (explicit user decision — hit the "Max
    # 5 trades/day reached" rejection and wanted it Settings-adjustable).
    # bt=True (default) — evaluate_entry (the function backtest's
    # _try_entry calls directly) reads this same value for its own
    # trades_today gate, so a per-run override genuinely changes how many
    # trades a backtest day can take.
    _s("SCALP_MAX_TRADES_PER_DAY", "Max trades per day (shared)", "int", "Scalp Timing",
       min_=1, max_=200,
       help_="Hard cap on total executed trades per day, shared across BOTH BankNifty and Nifty 50 combined (not a separate limit per instrument). Checked live before every new entry — not frozen onto a trade."),
    # Trend-fade filter (2026-10-12, data-driven decision — see config.py's
    # own comment on these two keys for the real-trade-history numbers
    # behind this). bt=False: the caller-level gate lives in scheduler.py's
    # _tick_entries, which backtest's _try_entry doesn't go through (and
    # backtest has no day_candle_color concept at all currently), so a
    # per-run override would silently do nothing.
    _s("BN_REQUIRE_AGAINST_TREND", "BankNifty: only trade against today's trend", "bool", "Scalp Timing",
       bt=False,
       help_="When ON, rejects a BUY signal on a day already trading GREEN, or a SELL signal on a day already trading RED — i.e. only takes entries that fade today's established direction. Added after real trade history showed with-trend entries net heavily negative while against-trend entries were net positive over the same period. Cuts trade volume substantially — turn off to go back to taking every signal regardless of trend."),
    _s("NF_REQUIRE_AGAINST_TREND", "Nifty 50: only trade against today's trend", "bool", "Scalp Timing",
       bt=False,
       help_="When ON, rejects a BUY signal on a day already trading GREEN, or a SELL signal on a day already trading RED — i.e. only takes entries that fade today's established direction. Added after real trade history showed with-trend entries net heavily negative while against-trend entries were net positive over the same period. Cuts trade volume substantially — turn off to go back to taking every signal regardless of trend."),

    # Opposite filter (2026-10-23, explicit user decision) — see config.py's
    # own comment on these keys for why this can't be ON at the same time as
    # BN_REQUIRE_AGAINST_TREND/NF_REQUIRE_AGAINST_TREND (validated on save).
    _s("BN_REQUIRE_WITH_TREND", "BankNifty: only trade with today's trend", "bool", "Scalp Timing",
       bt=False,
       help_="When ON, rejects a SELL signal on a day already trading GREEN, or a BUY signal on a day already trading RED — i.e. only takes entries that follow today's established direction. The opposite of the filter above — conventional trading wisdom, but this app's own real trade history actually favored against-trend entries (see that filter's help text), so treat this as an available lever, not a recommendation. Cannot be ON at the same time as the against-trend filter above."),
    _s("NF_REQUIRE_WITH_TREND", "Nifty 50: only trade with today's trend", "bool", "Scalp Timing",
       bt=False,
       help_="When ON, rejects a SELL signal on a day already trading GREEN, or a BUY signal on a day already trading RED — i.e. only takes entries that follow today's established direction. The opposite of the filter above — conventional trading wisdom, but this app's own real trade history actually favored against-trend entries (see that filter's help text), so treat this as an available lever, not a recommendation. Cannot be ON at the same time as the against-trend filter above."),

    # Flat-market filter (2026-10-23, explicit user decision — see config.py's
    # own comment on these keys). bt=False: same reason as the trend filter
    # above — this is a caller-level gate in scheduler.py's _tick_entries,
    # which backtest's _try_entry doesn't go through.
    _s("BN_REQUIRE_MIN_VOLATILITY", "BankNifty: skip entries in a flat market", "bool", "Scalp Timing",
       bt=False,
       help_="When ON, rejects a new entry if BankNifty's index range over the last 3 closed 5m bars is below the threshold below — i.e. skips entering when the market genuinely isn't moving. ON by default since 2026-11-28 (was OFF): checked against one real bad day (2026-10-22) and that day's own range was NOT unusually low, so this is an available lever, not a validated fix — it catches a literally-quiet market, not general chop/whipsaw."),
    _s("NF_REQUIRE_MIN_VOLATILITY", "Nifty 50: skip entries in a flat market", "bool", "Scalp Timing",
       bt=False,
       help_="When ON, rejects a new entry if Nifty 50's index range over the last 3 closed 5m bars is below the threshold below — i.e. skips entering when the market genuinely isn't moving. ON by default since 2026-11-28 (was OFF): checked against one real bad day (2026-10-22) and that day's own range was NOT unusually low, so this is an available lever, not a validated fix — it catches a literally-quiet market, not general chop/whipsaw."),
    _s("BN_MIN_VOLATILITY_PTS", "BankNifty min 15-min range (pts)", "float", "Scalp Timing",
       min_=1, max_=500, step=1, bt=False,
       help_="Minimum BankNifty index range (high-low) required over the last 3 closed 5m bars before a new entry is allowed, when the toggle above is ON. Only matters if BN_REQUIRE_MIN_VOLATILITY is ON."),
    _s("NF_MIN_VOLATILITY_PTS", "Nifty 50 min 15-min range (pts)", "float", "Scalp Timing",
       min_=1, max_=500, step=1, bt=False,
       help_="Minimum Nifty 50 index range (high-low) required over the last 3 closed 5m bars before a new entry is allowed, when the toggle above is ON. Only matters if NF_REQUIRE_MIN_VOLATILITY is ON."),

    # ── Paper account (2026-09-25, explicit user decision — capital control
    # from Settings). bt=False: backtest has no notion of a running account
    # balance at all (app/backtest/metrics.py reports pure P&L/R-multiples,
    # never a starting-capital-relative return), so there's nothing for a
    # per-run override to actually change.
    _s("BN_STARTING_FUNDS", "Starting paper capital (₹)", "float", "Paper Account",
       min_=1000, max_=100_000_000, step=1000, bt=False,
       help_="Seeds the paper account balance the very first time this app ever runs (before any trade history exists), and what the dashboard's \"Reset Funds\" button resets the live balance back to. Does not change an already-running balance's current value — only future seeds/resets."),

    # ── Execution simulation (2026-09-24, explicit user decision) — see
    # config.py's own comment on these same keys in _DEFAULTS. No "BN "/"NF "
    # prefix on the group name (mixed per-instrument settings, same
    # convention as "Scalp Timing" above), so it always shows regardless of
    # the Settings page's instrument filter. All bt=False: backtest has no
    # tick stream to simulate a delayed/slipped fill against, same fidelity
    # gap as BN_SCALP_TIME_STOP_S/NF_SCALP_TIME_STOP_S above.
    _s("BN_ENTRY_FILL_DELAY_MS", "BankNifty entry fill delay (ms)", "float", "Execution Delay",
       min_=0, max_=5000, step=10, bt=False,
       help_="Simulated order-placement lag: an algo entry signal waits this long, then fills at the next live tick's price (not the signal's own price) — realistic slippage. Does not apply to a manual order. Live-only."),
    _s("NF_ENTRY_FILL_DELAY_MS", "Nifty 50 entry fill delay (ms)", "float", "Execution Delay",
       min_=0, max_=5000, step=10, bt=False,
       help_="Simulated order-placement lag: an algo entry signal waits this long, then fills at the next live tick's price (not the signal's own price) — realistic slippage. Does not apply to a manual order. Live-only."),
    _s("BN_EXIT_FILL_DELAY_MS", "BankNifty exit fill delay (ms)", "float", "Execution Delay",
       min_=0, max_=5000, step=10, bt=False,
       help_="Simulated close-order lag: an automatic target/stop/time-scratch exit waits this long, then fills at the next live tick's price — realistic slippage, symmetric with the entry delay above. Does not apply to a manual Exit click or the 15:30 EOD square-off, both immediate. Live-only."),
    _s("NF_EXIT_FILL_DELAY_MS", "Nifty 50 exit fill delay (ms)", "float", "Execution Delay",
       min_=0, max_=5000, step=10, bt=False,
       help_="Simulated close-order lag: an automatic target/stop/time-scratch exit waits this long, then fills at the next live tick's price — realistic slippage, symmetric with the entry delay above. Does not apply to a manual Exit click or the 15:30 EOD square-off, both immediate. Live-only."),
    _s("BN_FILL_MAX_WAIT_MS", "BankNifty fill max wait (ms)", "float", "Execution Delay",
       min_=0, max_=20000, step=100, bt=False,
       help_="If no genuinely new live tick arrives this long after a delayed entry/exit's fill time elapses, fill at whatever price is current instead of waiting indefinitely (feed momentarily idle)."),
    _s("NF_FILL_MAX_WAIT_MS", "Nifty 50 fill max wait (ms)", "float", "Execution Delay",
       min_=0, max_=20000, step=100, bt=False,
       help_="If no genuinely new live tick arrives this long after a delayed entry/exit's fill time elapses, fill at whatever price is current instead of waiting indefinitely (feed momentarily idle)."),

    # ── Strike & execution pricing (2026-10-02, explicit user decision) —
    # no "BN "/"NF " prefix on the group name (mixed per-instrument
    # settings, same convention as "Scalp Timing"/"Execution Delay" above).
    # ITM_OFFSET_POINTS is bt=True: app/engine/bn_entry_exit.py/
    # nf_entry_exit.py's evaluate_entry (the shared live+backtest ENTRY
    # decision core) reads cfg.BN_ITM_OFFSET_POINTS/NF_ITM_OFFSET_POINTS
    # directly via get_itm_strike, so a per-run override genuinely changes
    # which strike a backtest day trades. SPREAD_PENALTY_RS is bt=False:
    # backtest's exit side is a documented fork (app/backtest/engine.py's
    # _try_exit does NOT call evaluate_exit/resolve_delayed_exit_premium —
    # see CLAUDE.md's backtest-fidelity-limitation note) with its own
    # independent SLIPPAGE_BPS-based slip_buy_premium/slip_sell_premium
    # model; nothing in backtest reads this cfg key, so offering it as a
    # per-run override would silently do nothing — same reasoning as
    # BN_SCALP_TIME_STOP_S's bt=False above.
    _s("USE_REAL_OPTION_PRICES", "Price paper trades from real broker option prices", "bool", "Strike & Execution Pricing",
       bt=False,
       help_="When ON, a paper trade's entry and exit premiums are the broker's REAL option last-traded price (streamed live via the websocket server), plus/minus the spread penalty - not a Black-Scholes calculation. A signal is skipped (not priced from a model) if there is no recent real price for the contract. When OFF, the old calculated price is used. Live-only: backtest has no historical option ticks and always uses the calculated price. Needs the backend to track the strikes around your ITM offset (poll_index_options --strikes-each-side 7 covers offsets up to about 400 BankNifty / 200 Nifty points)."),
    _s("OPTION_PRICE_MAX_AGE_S", "Max age of a real option price to open a trade (s)", "float", "Strike & Execution Pricing",
       min_=1, max_=300, step=1, bt=False,
       help_="A new trade only opens if the broker's last price for its option contract arrived within this many seconds. An exit always uses the latest known price regardless of age. Only used when real option prices are ON."),
    _s("BN_ITM_OFFSET_POINTS", "BankNifty ITM offset (pts)", "float", "Strike & Execution Pricing",
       min_=0, max_=2000, step=50,
       help_="Deep-ITM strike offset from spot (CE: spot-offset, PE: spot+offset), snapped to the nearest 100-pt strike. 0 = trade the exact ATM strike instead."),
    _s("NF_ITM_OFFSET_POINTS", "Nifty 50 ITM offset (pts)", "float", "Strike & Execution Pricing",
       min_=0, max_=1000, step=25,
       help_="Deep-ITM strike offset from spot (CE: spot-offset, PE: spot+offset), snapped to the nearest 50-pt strike. 0 = trade the exact ATM strike instead."),
    _s("BN_SPREAD_PENALTY_RS", "BankNifty spread penalty (₹)", "float", "Strike & Execution Pricing",
       min_=0, max_=20, step=0.25, bt=False,
       help_="Flat ₹ simulating crossing the bid/ask spread: added to the Black-Scholes mark on every entry fill, subtracted on every exit fill (any reason). Frozen at entry — a live edit never affects an already-open trade. Live-only: backtest's exit side uses its own separate SLIPPAGE_BPS model instead."),
    _s("NF_SPREAD_PENALTY_RS", "Nifty 50 spread penalty (₹)", "float", "Strike & Execution Pricing",
       min_=0, max_=20, step=0.25, bt=False,
       help_="Flat ₹ simulating crossing the bid/ask spread: added to the Black-Scholes mark on every entry fill, subtracted on every exit fill (any reason). Frozen at entry — a live edit never affects an already-open trade. Live-only: backtest's exit side uses its own separate SLIPPAGE_BPS model instead."),
]

_BY_KEY: Dict[str, Dict[str, Any]] = {s["key"]: s for s in SPEC}
GROUP_ORDER = ["Scalp Timing", "Paper Account", "Execution Delay", "Strike & Execution Pricing", "BN Alerts", "NF Alerts"]

# cfg-attr key → (spec, role) where role is "value" | "hour" | "min" — lets the
# loader validate raw stored attrs (incl. expanded time parts) one by one.
_ATTR_SPEC: Dict[str, tuple] = {}
for _spec in SPEC:
    if _spec["type"] == "time":
        _ATTR_SPEC[_spec["parts"][0]] = (_spec, "hour")
        _ATTR_SPEC[_spec["parts"][1]] = (_spec, "min")
    else:
        _ATTR_SPEC[_spec["key"]] = (_spec, "value")

# Import-time consistency check: every SPEC entry must map to a real dynamic
# config default and every default must be editable — catches the "added a
# tunable in only one place" drift at startup instead of as a silent bug.
_defaults_keys = set(cfg.dynamic_defaults())
_spec_attr_keys = set(_ATTR_SPEC)
if _spec_attr_keys != _defaults_keys:
    raise RuntimeError(
        "settings SPEC / config._DEFAULTS drift — "
        f"missing from SPEC: {sorted(_defaults_keys - _spec_attr_keys)}, "
        f"unknown in SPEC: {sorted(_spec_attr_keys - _defaults_keys)}"
    )

# ── Value coercion / validation ───────────────────────────────────────────────

def _coerce(spec: Dict[str, Any], raw: Any) -> Any:
    key, typ = spec["key"], spec["type"]
    if typ == "bool":
        if isinstance(raw, bool):
            return raw
        if raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str) and raw.lower() in ("true", "false"):
            return raw.lower() == "true"
        raise ValueError(f"{key}: expected true/false")

    if typ == "str":
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{key}: expected a non-empty string")
        return raw.strip()

    if typ == "choice":
        val = raw.strip() if isinstance(raw, str) else raw
        if val not in (spec["choices"] or []):
            raise ValueError(f"{key}: must be one of {spec['choices']}")
        return val

    if typ == "time":
        if not isinstance(raw, str) or not _TIME_RE.match(raw.strip()):
            raise ValueError(f"{key}: expected \"HH:MM\" (24h)")
        h, m = raw.strip().split(":")
        return int(h), int(m)

    # int / float
    if isinstance(raw, bool):
        # float(True) == 1.0 would silently turn a JSON `true` into the number 1 (e.g. a 1 s cooldown). Audited 2026-12-10.
        raise ValueError(f"{key}: expected a number, not true/false")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):      # OverflowError: an integer too large for a float (10**400)
        raise ValueError(f"{key}: expected a number") from None
    if not math.isfinite(val):
        # NaN/Infinity: Python's json module accepts these non-standard
        # literals by default, and NaN compares False against every bound
        # below — a bare min/max check alone would silently let it through
        # and poison a live tunable (found in review, 2026-09-25).
        raise ValueError(f"{key}: must be a finite number")
    if typ == "int":
        if val != int(val):
            raise ValueError(f"{key}: expected an integer")
        val = int(val)
    if spec["min"] is not None and val < spec["min"]:
        raise ValueError(f"{key}: must be ≥ {spec['min']}")
    if spec["max"] is not None and val > spec["max"]:
        raise ValueError(f"{key}: must be ≤ {spec['max']}")
    return val


def expand_changes(changes: Dict[str, Any], *, bt_only: bool = False) -> Dict[str, Any]:
    """
    Validate {spec_key: value} user input and return {cfg_attr: value},
    expanding virtual time settings into their HOUR/MIN pairs.
    Raises ValueError with a user-facing message on any bad key/value.
    """
    out: Dict[str, Any] = {}
    for key, raw in changes.items():
        spec = _BY_KEY.get(key)
        if spec is None:
            raise ValueError(f"unknown setting: {key}")
        if bt_only and not spec["bt"]:
            raise ValueError(f"{key} cannot be overridden per backtest run")
        val = _coerce(spec, raw)
        if spec["type"] == "time":
            out[spec["parts"][0]], out[spec["parts"][1]] = val
        else:
            out[key] = val
    return out


def _coerce_attr(key: str, raw: Any) -> Any:
    """
    Validate one raw cfg-attr value (as stored in the DB) against its SPEC.
    Time settings are stored expanded as *_HOUR/*_MIN ints, so they are
    validated through _coerce with a synthetic int spec (one validation path,
    consistent error messages) instead of the "HH:MM" string coercion.
    """
    spec, role = _ATTR_SPEC[key]
    if role == "value":
        return _coerce(spec, raw)
    hi = 23 if role == "hour" else 59
    return _coerce({"key": key, "type": "int", "min": 0, "max": hi}, raw)


def _attr_keys(spec: Dict[str, Any]) -> List[str]:
    return list(spec["parts"]) if spec["type"] == "time" else [spec["key"]]


# ── Cross-field validation ────────────────────────────────────────────────────
# Trading-window start/end are two independent virtual SPEC keys (each
# validated individually as a plain "HH:MM" by _coerce), so an inverted pair
# (start >= end) would pass per-key validation yet silently make
# _in_trading_window(now) always False for that window for the rest of the
# day — checked wherever a change to either window could take effect: on
# save, on partial reset, and at startup load (self-heals instead of crash-
# looping, same convention this repo used for the now-removed
# validate_time_order/validate_bn_indicator_periods before 2026-09-09).
_WINDOWS = [
    ("SCALP_WINDOW1_START_HOUR", "SCALP_WINDOW1_START_MIN",
     "SCALP_WINDOW1_END_HOUR",   "SCALP_WINDOW1_END_MIN",   "Trading window 1"),
    ("SCALP_WINDOW2_START_HOUR", "SCALP_WINDOW2_START_MIN",
     "SCALP_WINDOW2_END_HOUR",   "SCALP_WINDOW2_END_MIN",   "Trading window 2"),
]
_SCALP_TIMING_ATTRS = [k for s in SPEC if s["group"] == "Scalp Timing" for k in _attr_keys(s)]


def validate_scalp_windows(effective: Dict[str, Any], *, check_stop_vs_spread: bool = True) -> None:
    """
    `effective` must have all 8 SCALP_WINDOW*_HOUR/MIN attrs (already-coerced
    ints), plus (since 2026-09-29) SCAN_START_HOUR/MIN and CUTOFF_HOUR/MIN.

    Despite the name, this also guards the whole-session phase chain
    SCAN_START -> CUTOFF -> SESSION_END:
      - SCAN_START must be before CUTOFF, or the session jumps straight
        from WAIT_ZONE to CUTOFF and never goes ACTIVE at all.
      - CUTOFF must be before the STATIC SESSION_END_HOUR/MIN (not itself a
        dynamic key as of 2026-09-29, so read directly off cfg rather than
        from `effective`), or the phase driver's "elif h < SESSION_END:
        check CUTOFF" branch never sees CUTOFF as reached before the
        session ends outright — CUTOFF (exits-only) silently never
        triggers, and ACTIVE runs all the way to SESSION_END instead.
    Both are the same class of "passes per-key validation but silently
    breaks a whole phase for the rest of the day" bug the window-ordering
    check below exists for. Kept in this one function (not split out) so
    every one of its 4 call sites (load_and_apply, apply_and_persist,
    reset, the backtest-overrides endpoint in dashboard.py) gets each new
    check for free, with no call site needing to know it now also covers
    SCAN_START/CUTOFF.
    """
    scan_start_m = effective["SCAN_START_HOUR"] * 60 + effective["SCAN_START_MIN"]
    cutoff_m = effective["CUTOFF_HOUR"] * 60 + effective["CUTOFF_MIN"]
    if scan_start_m >= cutoff_m:
        raise ValueError(
            f"Session goes ACTIVE from: must be earlier than the "
            f"{effective['CUTOFF_HOUR']:02d}:{effective['CUTOFF_MIN']:02d} "
            f"cutoff, or the session would never go active"
        )
    session_end_m = cfg.SESSION_END_HOUR * 60 + cfg.SESSION_END_MIN
    if cutoff_m >= session_end_m:
        raise ValueError(
            f"No new entries after (CUTOFF): must be earlier than the "
            f"{cfg.SESSION_END_HOUR:02d}:{cfg.SESSION_END_MIN:02d} session "
            f"end, or the exits-only CUTOFF phase would never trigger"
        )
    # The target/stop levels hang off the PADDED entry premium (entry mark + spread penalty) but are
    # compared with the RAW mark, so a stop distance <= the spread penalty is already breached on the
    # very first evaluation and every trade would stop out instantly.
    for pre in (("BN", "NF") if check_stop_vs_spread else ()):
        stop = effective.get(f"{pre}_SCALP_STOP_RS")
        pen = effective.get(f"{pre}_SPREAD_PENALTY_RS")
        if stop is not None and pen is not None and stop <= pen:
            raise ValueError(
                f"{pre} stop (Rs {stop:g}) must be larger than the {pre} spread penalty (Rs {pen:g}), "
                f"or every trade is stopped out on its first evaluation")
    for sh, sm, eh, em, label in _WINDOWS:
        if effective[sh] * 60 + effective[sm] >= effective[eh] * 60 + effective[em]:
            raise ValueError(f"{label}: start time must be before end time")
        # Found in review, 2026-10-13: nothing previously checked a window's
        # own end against CUTOFF, so e.g. WINDOW2_END=15:29 with CUTOFF=15:28
        # could be saved without error — CUTOFF (the stricter, phase-level
        # gate) silently makes that window's last minute dead/unreachable,
        # since _tick_entries/_tick_entries_nf block ALL new entries once
        # st.phase flips to CUTOFF regardless of what any window says. Not
        # dangerous (errs toward cutting off entries EARLIER than a window
        # alone implies, never later), but a real, silently-saveable
        # inconsistency the per-window-only and SCAN_START/CUTOFF/
        # SESSION_END-only checks above didn't cover.
        if effective[eh] * 60 + effective[em] > cutoff_m:
            raise ValueError(
                f"{label}: end time must not be after the "
                f"{effective['CUTOFF_HOUR']:02d}:{effective['CUTOFF_MIN']:02d} "
                f"cutoff, or that window's tail end would be unreachable "
                f"(CUTOFF blocks all new entries regardless of any window)"
            )

    # Against-trend / with-trend filters are mutually exclusive per
    # instrument (2026-10-23, found in review while adding the with-trend
    # filter) — both ON would reject every GREEN/RED-day signal and only
    # let FLAT-day ones through, a confusing state nobody actually wants.
    # Checked here (not a narrower helper) for the same "every call site
    # gets it for free" reason SCAN_START/CUTOFF joined this function.
    if effective["BN_REQUIRE_AGAINST_TREND"] and effective["BN_REQUIRE_WITH_TREND"]:
        raise ValueError(
            "BankNifty: \"only trade against today's trend\" and \"only trade "
            "with today's trend\" can't both be ON — turn one off first"
        )
    if effective["NF_REQUIRE_AGAINST_TREND"] and effective["NF_REQUIRE_WITH_TREND"]:
        raise ValueError(
            "Nifty 50: \"only trade against today's trend\" and \"only trade "
            "with today's trend\" can't both be ON — turn one off first"
        )


def effective_state(overrides: Dict[str, Any]) -> Dict[str, Any]:
    """
    Current live value of every dynamic key, with `overrides` layered on
    top — the merged state any cross-field validator (currently just
    validate_scalp_windows) should check against. One shared builder for
    load_and_apply/apply_and_persist/reset below (2026-09-23, found in
    review — each used to hand-roll this same merge slightly differently).
    At startup (load_and_apply, before any override is applied yet) current
    cfg values already equal the defaults, so this is equivalent to merging
    onto defaults there too — no special-casing needed.
    """
    return {**{k: getattr(cfg, k) for k in cfg.dynamic_defaults()}, **overrides}


def _read_value(spec: Dict[str, Any], source: Dict[str, Any]) -> Any:
    if spec["type"] == "time":
        h, m = spec["parts"]
        return f"{source[h]:02d}:{source[m]:02d}"
    return source[spec["key"]]


# ── Introspection for GET /api/settings ───────────────────────────────────────

def describe() -> Dict[str, Any]:
    defaults = cfg.dynamic_defaults()
    current = {k: getattr(cfg, k) for k in defaults}
    groups: Dict[str, list] = {g: [] for g in GROUP_ORDER}
    for spec in SPEC:
        value   = _read_value(spec, current)
        default = _read_value(spec, defaults)
        entry = {
            "key":        spec["key"],
            "label":      spec["label"],
            "type":       spec["type"],
            "help":       spec["help"],
            "min":        spec["min"],
            "max":        spec["max"],
            "step":       spec["step"],
            "choices":    spec["choices"],
            "cond":       spec["cond"],
            "bt":         spec["bt"],
            "value":      value,
            "default":    default,
            "overridden": value != default,
        }
        groups.setdefault(spec["group"], []).append(entry)
    return {"groups": [{"name": g, "settings": groups[g]}
                       for g in GROUP_ORDER if groups.get(g)]}


# ── Persistence glue ──────────────────────────────────────────────────────────

async def load_and_apply(db) -> None:
    """
    Startup: apply stored overrides from the app_settings table. Every value
    is re-validated against SPEC — a corrupt/out-of-range row (manual edit,
    schema drift) is skipped with a warning instead of poisoning the engine.
    """
    try:
        stored = await db.get_app_settings()
    except Exception as e:
        print(f"Settings load failed (using defaults): {e}")
        return
    valid: Dict[str, Any] = {}
    for k, v in stored.items():
        if k.startswith(INTERNAL_PREFIX) or k not in _ATTR_SPEC:
            continue
        try:
            valid[k] = _coerce_attr(k, v)
        except (ValueError, TypeError) as e:
            print(f"Settings: ignoring invalid stored override {k}={v!r} ({e})")

    if valid:
        # Mutually-exclusive trend filters (2026-11-28): a stored
        # *_REQUIRE_WITH_TREND=True row left over from before the
        # *_REQUIRE_AGAINST_TREND default became True now conflicts with that
        # default, which used to make the validation below revert the WHOLE
        # Scalp Timing group (dropping unrelated overrides such as cooldown
        # or the trading windows). Drop only the conflicting pair's stored
        # rows here (they fall back to the code defaults) and keep the rest.
        dyn_defaults = cfg.dynamic_defaults()
        for inst in ("BN", "NF"):
            ag, wi = f"{inst}_REQUIRE_AGAINST_TREND", f"{inst}_REQUIRE_WITH_TREND"
            if valid.get(ag, dyn_defaults[ag]) and valid.get(wi, dyn_defaults[wi]):
                dropped = [k for k in (ag, wi) if k in valid]
                for k in dropped:
                    valid.pop(k, None)
                print(f"Settings: stored {inst} trend filters conflict (against-trend and "
                      f"with-trend both ON) - dropped stored {dropped}, using defaults for "
                      f"those; other overrides kept")
        # A stored stop <= spread penalty (a penalty saved before that rule existed) would make every trade
        # stop out on its first evaluation. The two live in different groups, so drop just that instrument's
        # stop+penalty rows (code defaults apply) rather than reverting a whole group.
        eff = effective_state(valid)
        for inst in ("BN", "NF"):
            sk, pk = f"{inst}_SCALP_STOP_RS", f"{inst}_SPREAD_PENALTY_RS"
            if eff.get(sk) is not None and eff.get(pk) is not None and eff[sk] <= eff[pk]:
                dropped = [k for k in (sk, pk) if k in valid]
                for k in dropped:
                    valid.pop(k, None)
                print(f"Settings: stored {inst} stop is not above the spread penalty - dropped {dropped}, "
                      f"using defaults for those; other overrides kept")
        try:
            validate_scalp_windows(effective_state(valid))
        except ValueError as e:
            print(f"Settings: stored Scalp Timing overrides invalid ({e}) — reverting that group to defaults")
            for k in _SCALP_TIMING_ATTRS:
                valid.pop(k, None)
            try:
                validate_scalp_windows(effective_state(valid))
            except ValueError as e2:
                # still invalid after the group revert: never apply an invalid combination
                print(f"Settings: still invalid after the group revert ({e2}) - ignoring ALL stored overrides")
                valid.clear()
        cfg.set_runtime_overrides(valid)
        print(f"Settings: applied {len(valid)} stored overrides")


# Serializes validate -> persist -> apply across concurrent PUT/reset requests. Each one validated
# against the live cfg, then awaited the DB write before applying, so two overlapping requests
# (e.g. turning BN_REQUIRE_AGAINST_TREND and BN_REQUIRE_WITH_TREND on at once) could both pass
# validation and leave the mutually-exclusive combination applied and persisted.
_apply_lock = asyncio.Lock()


async def apply_and_persist(db, changes: Dict[str, Any]) -> Dict[str, Any]:
    async with _apply_lock:
        return await _apply_and_persist_locked(db, changes)


async def _apply_and_persist_locked(db, changes: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validate + apply {spec_key: value} changes, persist overrides, and drop
    stored rows for values set back to their default (so future default
    changes in code flow through). Returns the fresh describe() payload.
    """
    attr_changes = expand_changes(changes)
    validate_scalp_windows(effective_state(attr_changes))

    defaults   = cfg.dynamic_defaults()
    store      = {k: v for k, v in attr_changes.items() if v != defaults[k]}
    at_default = [k for k, v in attr_changes.items() if v == defaults[k]]

    # Persist FIRST (atomically — upsert + delete in one transaction), then
    # apply. Whatever the outcome, live behavior matches what a restart
    # would restore: DB failure → nothing persisted, nothing applied.
    await db.replace_app_settings(store, at_default)
    cfg.set_runtime_overrides(store)
    cfg.clear_runtime_overrides(at_default)
    return describe()


async def reset(db, keys: Optional[List[str]] = None) -> Dict[str, Any]:
    async with _apply_lock:
        return await _reset_locked(db, keys)


async def _reset_locked(db, keys: Optional[List[str]] = None) -> Dict[str, Any]:
    """Reset the given spec keys (or ALL settings) to defaults."""
    if keys is None:
        attr_keys = [k for s in SPEC for k in _attr_keys(s)]
    else:
        attr_keys = []
        for key in keys:
            spec = _BY_KEY.get(key)
            if spec is None:
                raise ValueError(f"unknown setting: {key}")
            attr_keys.extend(_attr_keys(spec))

    # A partial reset can only ever move a key TOWARD its (sane) default, but
    # a window attr NOT included in this reset could still be left overridden
    # in a now-invalid combination with the other window attr's fresh
    # default — check the resulting effective state before committing.
    defaults = cfg.dynamic_defaults()
    validate_scalp_windows(effective_state({k: defaults[k] for k in attr_keys}))

    await db.delete_app_settings(attr_keys)
    cfg.clear_runtime_overrides(attr_keys)
    return describe()
