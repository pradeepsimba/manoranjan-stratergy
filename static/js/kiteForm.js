'use strict';

// ── Kite-style manual order form — wired to the REAL paper-trading engine
// (explicit user decision, 2026-09-01, reversing this form's original
// decorative-only c.html-parity behavior). Submit/Exit call /api/manual-order
// (+/-nf) and /api/manual-exit(-nf), which place/close the SAME
// st.active_trade/active_trade_nf the automated strategy uses
// (app/services/bn_trade.py/nf_trade.py's place_manual_order/force_close) —
// a manual trading-desk override, not a second trade slot. Pricing (deep-
// ITM strike/expiry/Black-Scholes premium) is computed server-side from the
// real BankNifty/Nifty 50 spot + realized-vol estimate, same as an algo
// fill — there's no client-side pricing preview to keep in sync anymore.
//
// Generalized to both instruments 2026-09-18 (explicit user decision, NF
// manual trading previously didn't exist) using the same ids-object pattern
// as STOCK_IDS_BN/STOCK_IDS_NF etc. elsewhere in this app, rather than a
// second copy of this whole file.
//
// Lot size is always cfg.BN_LOT_SIZE/NF_LOT_SIZE — this engine has no
// position-sizing concept (see CLAUDE.md), so the Qty field is fixed/
// display-only, not sent to the server.
//
// Order Type stays MARKET-only in effect: every fill in this engine is a
// synthetic Black-Scholes mark at the moment of the click, so there's no
// real order book for a LIMIT price to rest on. (The "or, once a real tick
// arrives, real-LTP" alternative this comment used to describe was the
// real-option-LTP paper-trading feature — REMOVED 2026-09-22 after it
// caused a real production bug on this strategy's tight premium bracket;
// see CLAUDE.md. Settlement is unconditionally synthetic now, for a
// trade's entire life.)

const KITE_IDS_BN = {
  buy: 'kite-buy', sell: 'kite-sell', funds: 'kite-funds', status: 'kite-status',
  submitBtn: 'kite-submit-btn', hasActiveFlag: '_hasActiveTradeBn',
  orderUrl: '/api/manual-order', exitUrl: '/api/manual-exit', label: 'BankNifty',
};
const KITE_IDS_NF = {
  buy: 'kite-buy-nf', sell: 'kite-sell-nf', funds: 'kite-funds-nf', status: 'kite-status-nf',
  submitBtn: 'kite-submit-btn-nf', hasActiveFlag: '_hasActiveTradeNf',
  orderUrl: '/api/manual-order-nf', exitUrl: '/api/manual-exit-nf', label: 'Nifty 50',
};

const _kiteType = { bn: 'BUY', nf: 'BUY' };
const _kiteSubmitting = { bn: false, nf: false };

function _kiteKey(ids) { return ids === KITE_IDS_NF ? 'nf' : 'bn'; }

function kiteSetType(type, ids) {
  ids = ids || KITE_IDS_BN;
  _kiteType[_kiteKey(ids)] = type;
  const buyEl = document.getElementById(ids.buy);
  const sellEl = document.getElementById(ids.sell);
  if (buyEl) buyEl.classList.toggle('active', type === 'BUY');
  if (sellEl) sellEl.classList.toggle('active', type === 'SELL');
}

function kiteUpdateFundsDisplay(ids) {
  ids = ids || KITE_IDS_BN;
  const el = document.getElementById(ids.funds);
  if (!el) return;
  el.value = window._lastFunds != null ? `₹${Number(window._lastFunds).toFixed(2)}` : '—';
}

function _setKiteStatus(ids, text) {
  const el = document.getElementById(ids.status);
  if (el) el.textContent = text;
}

function _kiteSetSubmitting(ids, v) {
  const key = _kiteKey(ids);
  _kiteSubmitting[key] = v;
  const submitBtn = document.getElementById(ids.submitBtn);
  if (submitBtn) submitBtn.disabled = v || !!window[ids.hasActiveFlag];
}

function kiteSubmitOrder(ids) {
  ids = ids || KITE_IDS_BN;
  const key = _kiteKey(ids);
  if (_kiteSubmitting[key]) return;
  if (window[ids.hasActiveFlag]) {
    _setKiteStatus(ids, 'A trade is already active — exit it before placing a new one.');
    return;
  }
  _kiteSetSubmitting(ids, true);
  _setKiteStatus(ids, 'Submitting…');
  fetch(ids.orderUrl, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ direction: _kiteType[key] }),
  })
    .then(r => readJson(r).then(body => ({ ok: r.ok, body })))
    .then(({ ok, body }) => {
      if (!ok) { _setKiteStatus(ids, `Order ${body.unreadable ? 'failed' : 'rejected'}: ${body.detail || 'unknown error'}`); return; }
      _setKiteStatus(ids,
        `${body.direction} ${body.strike}${body.optionType} @ premium ₹${Number(body.entryPremium).toFixed(2)} ` +
        `(index ${Number(body.entryIndexPrice).toFixed(2)}) — order ${body.orderId}`
      );
    })
    .catch(e => _setKiteStatus(ids, `Order failed: ${e.message}`))
    .finally(() => _kiteSetSubmitting(ids, false));
}

// Reset Funds (2026-09-19 backend endpoint, /api/reset-funds — see
// app/api/dashboard.py) had no frontend control anywhere in the app until
// now (found in review, 2026-09-25): the button/wiring this comment implies
// existed was referenced by config.py's/CLAUDE.md's own dated comments but
// was never actually built. Resets the SHARED paper account back to
// cfg.BN_STARTING_FUNDS — funds/dailyPnl are one combined BN+NF balance
// (see kiteUpdateFundsDisplay above, which already renders the same
// window._lastFunds into both instruments' funds fields), so there is
// deliberately only ONE button for this, not a per-instrument pair, and the
// backend itself refuses while EITHER instrument has an open trade.
let _resetFundsInFlight = false;
function resetFunds() {
  if (_resetFundsInFlight) return;
  if (!confirm('Reset the paper account back to its starting capital? This clears the shown balance and today\'s running P&L — it does not touch trade history.')) return;
  _resetFundsInFlight = true;
  const btn = document.getElementById('reset-funds-btn');
  if (btn) btn.disabled = true;
  fetch('/api/reset-funds', { method: 'POST' })
    .then(r => readJson(r).then(body => ({ ok: r.ok, body })))
    .then(({ ok, body }) => {
      if (!ok) { toast(`Reset failed: ${body.detail || 'unknown error'}`, 'err'); return; }
      window._lastFunds = body.funds;
      kiteUpdateFundsDisplay(KITE_IDS_BN);
      kiteUpdateFundsDisplay(KITE_IDS_NF);
      toast(`Funds reset to ₹${Number(body.funds).toFixed(2)}`, 'ok');
    })
    .catch(e => toast(`Reset failed: ${e.message}`, 'err'))
    .finally(() => { _resetFundsInFlight = false; if (btn) btn.disabled = false; });
}

function manualExit(ids) {
  ids = ids || KITE_IDS_BN;
  const key = _kiteKey(ids);
  if (_kiteSubmitting[key]) return;
  _kiteSetSubmitting(ids, true);
  _setKiteStatus(ids, 'Exiting…');
  fetch(ids.exitUrl, { method: 'POST' })
    .then(r => readJson(r).then(body => ({ ok: r.ok, body })))
    .then(({ ok, body }) => {
      if (!ok) { _setKiteStatus(ids, `Exit failed: ${body.detail || 'unknown error'}`); return; }
      const pnl = Number(body.pnl);
      _setKiteStatus(ids, `Exited @ premium ₹${Number(body.exitPremium).toFixed(2)} — P&L ₹${pnl.toFixed(2)}`);
    })
    .catch(e => _setKiteStatus(ids, `Exit failed: ${e.message}`))
    .finally(() => _kiteSetSubmitting(ids, false));
}

setInterval(() => {
  [KITE_IDS_BN, KITE_IDS_NF].forEach(ids => {
    kiteUpdateFundsDisplay(ids);
    const key = _kiteKey(ids);
    const submitBtn = document.getElementById(ids.submitBtn);
    if (submitBtn && !_kiteSubmitting[key]) submitBtn.disabled = !!window[ids.hasActiveFlag];
  });
}, 1000);
kiteUpdateFundsDisplay(KITE_IDS_BN);
kiteUpdateFundsDisplay(KITE_IDS_NF);
