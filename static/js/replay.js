'use strict';

// Replay page (2026-12-26): progress and results of the replay sweep (the `mano-sweep` container).
// Reads /api/replay/status (every 20 s) and /api/replay/results (every 60 s, and on Refresh).
// Everything printed from the server goes through escHtml.

const REPLAY_STATUS_MS = 20000;
const REPLAY_RESULTS_MS = 60000;
let replayRankRows = [];          // last ranking, for the click-through
let replayStatusSeq = 0;
let replayResultsSeq = 0;
let replayTradesSeq = 0;

function rpMoney(n) {
  if (n == null || !isFinite(n)) return '—';
  const sign = n < 0 ? '-' : '';
  return sign + '₹' + Math.abs(n).toLocaleString('en-IN', { maximumFractionDigits: 0 });
}
function rpMoney2(n) {
  if (n == null || !isFinite(n)) return '—';
  const sign = n < 0 ? '-' : '';
  return sign + '₹' + Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function rpCls(n) { return n > 0 ? 'pnl-pos' : (n < 0 ? 'pnl-neg' : ''); }
function rpEl(id) { return document.getElementById(id); }

// readJson (util.js) does not throw for an error reply: turn a non-2xx answer into an Error here.
async function rpGet(url) {
  const resp = await fetch(url);
  const data = await readJson(resp);
  if (!resp.ok) throw new Error((data && data.detail) || ('HTTP ' + resp.status));
  return data;
}

const RP_STATE_TEXT = {
  starting: 'Starting', checking: 'Checking days', idle: 'Idle', building_cache: 'Building a day',
  running: 'Running', error: 'Error', stopped: 'Stopped', not_reporting: 'Not reporting', no_status: 'No status yet',
};

function renderReplayStatus(s) {
  const badge = rpEl('rp-badge');
  badge.textContent = RP_STATE_TEXT[s.state] || String(s.state || '—');
  badge.className = 'rp-badge ' + String(s.state || '').replace(/[^a-z_]/g, '');

  let detail = s.detail || s.message || '';
  if (s.reporting && s.day && s.runsTotal) {
    detail += ' — ' + s.runsDone + ' of ' + s.runsTotal + ' runs of ' + s.day + ' finished';
  }
  rpEl('rp-detail').innerHTML = '<b>' + escHtml(detail || '—') + '</b>';

  const t = s.totals || { done: 0, total: 0 };
  const pct = t.total ? Math.min(100, Math.round(100 * t.done / t.total)) : 0;
  rpEl('rp-bar-fill').style.width = pct + '%';

  const meta = [];
  meta.push('All known days: ' + t.done + ' of ' + t.total + ' runs finished (' + pct + '%)');
  if (s.combinations) meta.push(s.combinations + ' setting combinations');
  if (s.source) meta.push('data source: ' + s.source);
  if (s.engineVersion != null) meta.push('engine v' + s.engineVersion);
  if (s.ageSeconds != null) meta.push('last news ' + s.ageSeconds + ' s ago');
  rpEl('rp-meta').textContent = meta.join(' · ');

  const err = rpEl('rp-error');
  if (s.lastError) { err.style.display = ''; err.textContent = 'Last error: ' + s.lastError; }
  else { err.style.display = 'none'; err.textContent = ''; }

  renderReplayWorkers(s.workers || []);

  const body = rpEl('rp-days-body');
  const days = s.days || [];
  if (!days.length) {
    body.innerHTML = '<tr><td colspan="4">No days yet.</td></tr>';
    return;
  }
  body.innerHTML = days.map(function (d) {
    const p = d.total ? Math.round(100 * d.done / d.total) : 0;
    return '<tr>' +
      '<td class="card-title">' + escHtml(d.day) + '</td>' +
      '<td data-label="Finished runs">' + d.done + ' / ' + d.total + '</td>' +
      '<td data-label="Progress"><div class="rp-bar"><span style="width:' + p + '%"></span></div></td>' +
      '<td data-label="State">' + escHtml(d.state) + '</td></tr>';
  }).join('');
}

function renderReplayWorkers(list) {
  const panel = rpEl('rp-workers-panel');
  if (!list.length) { panel.style.display = 'none'; return; }
  panel.style.display = '';
  rpEl('rp-workers-body').innerHTML = list.map(function (w) {
    const state = w.reporting ? (RP_STATE_TEXT[w.state] || String(w.state || '—')) : 'Not reporting';
    const runs = w.runsTotal ? (w.runsDone + ' / ' + w.runsTotal) : '—';
    const age = w.ageSeconds == null ? '—' : (w.ageSeconds < 120 ? w.ageSeconds + ' s ago' : Math.round(w.ageSeconds / 60) + ' min ago');
    const note = w.lastError ? ' — ' + w.lastError : (w.detail ? ' — ' + w.detail : '');
    return '<tr>' +
      '<td class="card-title">' + escHtml(w.id) + '</td>' +
      '<td data-label="State">' + escHtml(state + note) + '</td>' +
      '<td data-label="Day">' + escHtml(w.day || '—') + '</td>' +
      '<td data-label="Runs">' + escHtml(runs) + '</td>' +
      '<td data-label="Last news">' + escHtml(age) + '</td></tr>';
  }).join('');
}

function renderReplayResults(r) {
  replayRankRows = r.rows || [];
  const warn = rpEl('rp-warnings');
  const warns = (r.warnings || []).slice();
  if (r.commonDays && r.commonDays.length) {
    warns.unshift(r.combinations + ' combinations over ' + r.commonDays.length + ' common day(s): ' +
                  r.commonDays[0] + ' … ' + r.commonDays[r.commonDays.length - 1]);
  }
  if (warns.length) { warn.style.display = ''; warn.innerHTML = warns.map(escHtml).join('<br>'); }
  else { warn.style.display = 'none'; warn.textContent = ''; }

  const body = rpEl('rp-rank-body');
  if (!replayRankRows.length) {
    body.innerHTML = '<tr><td colspan="10">' + escHtml(r.message || 'No results yet.') + '</td></tr>';
    return;
  }
  body.innerHTML = replayRankRows.map(function (x, i) {
    return '<tr class="rp-click" data-i="' + i + '">' +
      '<td class="card-title">' + escHtml(x.label) + '</td>' +
      '<td data-label="Trades">' + x.trades + '</td>' +
      '<td data-label="Win %">' + (x.winRate == null ? '—' : Math.round(x.winRate * 100)) + '</td>' +
      '<td data-label="Gross" class="' + rpCls(x.gross) + '">' + rpMoney(x.gross) + '</td>' +
      '<td data-label="Fees">' + rpMoney(-x.fees) + '</td>' +
      '<td data-label="Net" class="' + rpCls(x.net) + '">' + rpMoney(x.net) + '</td>' +
      '<td data-label="Net / day" class="' + rpCls(x.netPerDay) + '">' + rpMoney(x.netPerDay) + '</td>' +
      '<td data-label="Worst day" class="' + rpCls(x.worstDay) + '">' + rpMoney(x.worstDay) + '</td>' +
      '<td data-label="+ days">' + x.positiveDays + '</td>' +
      '<td data-label="Blocked">' + x.blocked + '</td></tr>';
  }).join('');
  Array.prototype.forEach.call(body.querySelectorAll('tr.rp-click'), function (tr) {
    tr.addEventListener('click', function () { showComboDays(Number(tr.getAttribute('data-i'))); });
  });
}

function showComboDays(i) {
  const x = replayRankRows[i];
  if (!x) return;
  rpEl('rp-detail-panel').style.display = '';
  rpEl('rp-trades-panel').style.display = 'none';
  rpEl('rp-detail-title').textContent = x.label + ' — net per day (click a day for its trades)';
  const days = Object.keys(x.perDay).sort();
  const body = rpEl('rp-combo-days-body');
  body.innerHTML = days.map(function (d) {
    return '<tr class="rp-click" data-day="' + escHtml(d) + '"><td class="card-title">' + escHtml(d) + '</td>' +
      '<td data-label="Net" class="' + rpCls(x.perDay[d]) + '">' + rpMoney(x.perDay[d]) + '</td></tr>';
  }).join('');
  Array.prototype.forEach.call(body.querySelectorAll('tr.rp-click'), function (tr) {
    tr.addEventListener('click', function () { loadTrades(x.comboId, x.label, tr.getAttribute('data-day')); });
  });
}

async function loadTrades(comboId, label, day) {
  const seq = ++replayTradesSeq;
  try {
    const data = await rpGet('/api/replay/trades?combo_id=' + encodeURIComponent(comboId) + '&day=' + encodeURIComponent(day));
    if (seq !== replayTradesSeq) return;           // a later click owns the panel
    rpEl('rp-trades-panel').style.display = '';
    rpEl('rp-trades-title').textContent = label + ' — trades on ' + day + (data.truncated ? ' (first 500)' : '');
    const body = rpEl('rp-trades-body');
    rpEl('rp-trades-empty').style.display = data.trades.length ? 'none' : '';
    body.innerHTML = data.trades.map(function (t) {
      return '<tr>' +
        '<td class="card-title">' + escHtml(String(t.entryTime || '')) + '</td>' +
        '<td data-label="Exit">' + escHtml(String(t.exitTime || '')) + '</td>' +
        '<td data-label="Instrument">' + escHtml(t.instrument) + '</td>' +
        '<td data-label="Dir">' + escHtml(t.direction) + '</td>' +
        '<td data-label="Type">' + escHtml(t.optionType || '') + '</td>' +
        '<td data-label="Strike">' + escHtml(String(t.strike == null ? '' : t.strike)) + '</td>' +
        '<td data-label="Entry ₹">' + (t.entryPremium == null ? '—' : Number(t.entryPremium).toFixed(2)) + '</td>' +
        '<td data-label="Exit ₹">' + (t.exitPremium == null ? '—' : Number(t.exitPremium).toFixed(2)) + '</td>' +
        '<td data-label="Reason">' + escHtml(t.exitReason || '') + '</td>' +
        '<td data-label="Gross" class="' + rpCls(t.gross) + '">' + rpMoney2(t.gross) + '</td>' +
        '<td data-label="Fees">' + rpMoney2(-t.fees) + '</td>' +
        '<td data-label="Net" class="' + rpCls(t.net) + '">' + rpMoney2(t.net) + '</td></tr>';
    }).join('');
  } catch (e) {
    if (seq === replayTradesSeq) toast('Trades failed: ' + e.message, 'err');
  }
}

async function loadStatus() {
  const seq = ++replayStatusSeq;
  try {
    const data = await rpGet('/api/replay/status');
    if (seq !== replayStatusSeq) return;           // a newer answer is already on screen
    renderReplayStatus(data);
  } catch (e) {
    if (seq !== replayStatusSeq) return;
    renderReplayStatus({ state: 'no_status', detail: 'Could not read the replay status: ' + e.message, days: [], totals: { done: 0, total: 0 } });
  }
}

async function loadResults() {
  const seq = ++replayResultsSeq;
  const since = rpEl('rp-since').value;
  const btn = rpEl('rp-refresh');
  btn.disabled = true;
  try {
    const data = await rpGet('/api/replay/results' + (since ? '?since=' + encodeURIComponent(since) : ''));
    if (seq !== replayResultsSeq) return;
    renderReplayResults(data);
  } catch (e) {
    if (seq !== replayResultsSeq) return;
    rpEl('rp-rank-body').innerHTML = '<tr><td colspan="10">Could not load the results: ' + escHtml(e.message) + '</td></tr>';
  } finally {
    btn.disabled = false;
  }
}

function startReplayPage() {
  loadStatus();
  loadResults();
  setInterval(function () { if (!document.hidden) loadStatus(); }, REPLAY_STATUS_MS);
  setInterval(function () { if (!document.hidden) loadResults(); }, REPLAY_RESULTS_MS);
  rpEl('rp-since').addEventListener('change', loadResults);
}

if (typeof document !== 'undefined' && document.getElementById('rp-badge')) startReplayPage();
