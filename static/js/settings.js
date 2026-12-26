'use strict';

// ── State ──────────────────────────────────────────────────────────────────────
// specData: the last server describe() payload; edits: {key: newValue} not yet
// saved (removed again when the input returns to the server value).

let specData = null;
let edits = {};
let sending = {};   // {key: value} of the save now in flight
let resetting = {}; // {key: true} while a per-key reset is in flight
let writes = 0;     // save/reset/import replies applied

const wrap = document.getElementById('settings-wrap');

// ── Fetch + render ─────────────────────────────────────────────────────────────

function loadSettings() {
  const seen = writes;
  fetch('/api/settings')
    .then(async r => {
      const d = await readJson(r);
      if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : r.statusText);
      // A write was answered meanwhile, so this reply may hold the old values.
      if (seen !== writes) return loadSettings();
      specData = d; edits = {}; render();
    })
    .catch(e => _settingsToast('Failed to load settings: ' + e.message, false));
}

// (escHtml lives in the shared /js/util.js)

function fmtVal(setting, v) {
  if (setting.type === 'bool') return v ? 'on' : 'off';
  return String(v);
}

function controlHtml(s) {
  const key = escHtml(s.key);
  // Show the PENDING edit when one exists — a re-render (e.g. after resetting a
  // different key) must not repaint controls with server values and visually
  // discard the user's unsaved input.
  const v = (s.key in edits) ? edits[s.key] : s.value;
  if (s.type === 'bool') {
    return `<label class="switch">
      <input type="checkbox" data-key="${key}" ${v ? 'checked' : ''}>
      <span class="slider"></span></label>`;
  }
  if (s.type === 'time') {
    return `<input class="field-input" type="time" data-key="${key}" value="${escHtml(v)}">`;
  }
  if (s.type === 'str') {
    return `<input class="field-input wide" type="text" data-key="${key}" value="${escHtml(v)}">`;
  }
  if (s.type === 'choice') {
    const opts = (s.choices || []).map(c =>
      `<option value="${escHtml(c)}"${c === v ? ' selected' : ''}>${escHtml(c)}</option>`).join('');
    return `<select class="field-input" data-key="${key}">${opts}</select>`;
  }
  const step = s.step != null ? s.step : (s.type === 'int' ? 1 : 'any');
  const min  = s.min  != null ? `min="${s.min}"` : '';
  const max  = s.max  != null ? `max="${s.max}"` : '';
  return `<input class="field-input" type="number" data-key="${key}" value="${v}"
          step="${step}" ${min} ${max}>`;
}

// One setting row. `nested` = rendered indented under its condition toggle.
function rowHtml(s, nested) {
  return `
    <div class="set-row${nested ? ' set-nested' : ''}" data-row="${escHtml(s.key)}">
      <div class="set-info">
        <div class="set-label">
          ${s.overridden ? '<span class="dot-override" title="Differs from default"></span>' : ''}
          ${escHtml(s.label)}
        </div>
        ${s.help ? `<div class="set-help">${escHtml(s.help)}</div>` : ''}
        <div class="set-default">default: ${escHtml(fmtVal(s, s.default))}${s.bt ? '' : ' · live only'}</div>
      </div>
      <div class="set-ctl">
        ${controlHtml(s)}
        ${s.overridden ? `<button class="btn-mini" data-reset="${escHtml(s.key)}" title="Reset to default">↺</button>` : ''}
      </div>
    </div>`;
}

function render() {
  const groups = (specData && specData.groups) || [];
  wrap.querySelectorAll('.panel').forEach(p => p.remove());
  const loading = document.getElementById('loading-note');
  if (loading) loading.remove();

  // Map COND_* toggle key → its linked value settings (gathered across ALL
  // groups) so each condition's thresholds render inline under its toggle.
  const linked = {};
  groups.forEach(g => g.settings.forEach(s => {
    if (s.cond) (linked[s.cond] = linked[s.cond] || []).push(s);
  }));

  groups.forEach(g => {
    // Skip settings that are shown nested under a condition elsewhere.
    const own = g.settings.filter(s => !s.cond);
    // Count "changed" over what actually RENDERS in this panel: own rows plus
    // any linked value rows nested under this group's condition toggles (which
    // may live in another group). Otherwise the badge and visible rows disagree.
    const rendered = own.concat(...own.map(s => linked[s.key] || []));
    const overridden = rendered.filter(s => s.overridden).length;
    const panel = document.createElement('div');
    panel.className = 'panel';
    // Any group named "BN ..." → "bn"; "NF ..." → "nf" (generic prefix match,
    // works for whatever groups SPEC currently defines — only "BN Alerts"/
    // "NF Alerts" remain as of 2026-09-09's settings cleanup).
    if (g.name.startsWith('BN ')) panel.dataset.instr = 'bn';
    else if (g.name.startsWith('NF ')) panel.dataset.instr = 'nf';
    const rows = own.map(s => {
      let html = rowHtml(s, false);
      // A condition toggle with linked values: render them indented below it.
      if (linked[s.key]) html += linked[s.key].map(ls => rowHtml(ls, true)).join('');
      return html;
    }).join('');
    panel.innerHTML = `
      <div class="panel-header">
        <span class="panel-title">${escHtml(g.name)}</span>
        ${overridden ? `<span class="badge yellow grp-badge">${overridden} changed</span>` : ''}
      </div>
      ${rows}
    `;
    wrap.appendChild(panel);
  });

  wrap.querySelectorAll('[data-key]').forEach(el => {
    const evt = (el.type === 'checkbox' || el.tagName === 'SELECT') ? 'change' : 'input';
    el.addEventListener(evt, onEdit);
  });
  wrap.querySelectorAll('[data-reset]').forEach(el => {
    el.addEventListener('click', () => resetKeys([el.getAttribute('data-reset')]));
  });

  // Pending (unsaved) edits survive a re-render — restore their dirty markers.
  Object.keys(edits).forEach(k => {
    const row = wrap.querySelector(`[data-row="${CSS.escape(k)}"]`);
    if (row) row.classList.add('dirty');
  });

  updateSaveBar();
  applyFilter();   // re-apply the active text filter to the freshly built panels
}

// ── Live filter ────────────────────────────────────────────────────────────────
let _filter = '';

function filterSettings(q) { _filter = (q || '').trim().toLowerCase(); applyFilter(); }

// Which instrument's groups to show — independent of the dashboard's own
// Both/BankNifty/Nifty 50 toggle (separate localStorage key), and defaults
// to Nifty 50 here rather than Both.
let _settingsInstrFilter = localStorage.getItem('settingsInstrFilter') || 'nf';

function setSettingsInstrFilter(which) {
  _settingsInstrFilter = which;
  localStorage.setItem('settingsInstrFilter', which);
  ['both', 'bn', 'nf'].forEach(w => {
    const btn = document.getElementById('settings-instr-btn-' + w);
    if (btn) btn.classList.toggle('active', w === which);
  });
  applyFilter();
}

function applyFilter() {
  const q = _filter;
  let anyVisible = false;
  wrap.querySelectorAll('.panel').forEach(panel => {
    const instrOk = _settingsInstrFilter === 'both'
      || !panel.dataset.instr || panel.dataset.instr === _settingsInstrFilter;
    let shown = 0;
    panel.querySelectorAll('.set-row').forEach(row => {
      const hay = (row.textContent + ' ' + (row.getAttribute('data-row') || '')).toLowerCase();
      const hit = !q || hay.indexOf(q) !== -1;
      row.classList.toggle('filtered-out', !hit);
      if (hit) shown++;
    });
    const visible = instrOk && shown > 0;
    panel.classList.toggle('filtered-out', !visible);
    if (visible) anyVisible = true;
  });
  let nr = document.getElementById('no-results');
  if (q && !anyVisible) {
    if (!nr) {
      nr = document.createElement('div');
      nr.id = 'no-results'; nr.className = 'no-results';
      wrap.appendChild(nr);
    }
    nr.textContent = 'No settings match “' + q + '”';
    nr.style.display = '';
  } else if (nr) {
    nr.style.display = 'none';
  }
}

// ── Edit tracking ──────────────────────────────────────────────────────────────

function findSetting(key) {
  for (const g of specData.groups)
    for (const s of g.settings)
      if (s.key === key) return s;
  return null;
}

function readControl(el, setting) {
  if (setting.type === 'bool') return el.checked;
  if (setting.type === 'time' || setting.type === 'str' || setting.type === 'choice') return el.value;
  const n = parseFloat(el.value);
  return Number.isNaN(n) ? null : n;
}

function onEdit(e) {
  const key = e.target.getAttribute('data-key');
  const s   = findSetting(key);
  if (!s) return;
  const val = readControl(e.target, s);
  // While a key is being saved or reset, s.value is still the OLD value: putting it back is a real edit.
  if (val === null || (!(key in sending) && !(key in resetting)
      && (val === s.value || String(val) === String(s.value)))) {
    delete edits[key];
  } else {
    edits[key] = val;
  }
  const row = wrap.querySelector(`[data-row="${CSS.escape(key)}"]`);
  if (row) row.classList.toggle('dirty', key in edits);
  updateSaveBar();
}

function updateSaveBar() {
  const n   = Object.keys(edits).length;
  const bar = document.getElementById('save-bar');
  bar.classList.toggle('visible', n > 0);
  document.getElementById('save-count').textContent =
    n + ' unsaved change' + (n !== 1 ? 's' : '');
}

// ── Actions ────────────────────────────────────────────────────────────────────

// Shared submit: every mutation endpoint returns the fresh describe() payload,
// so success handling is identical — re-render from the response.
// keepMode: how to reconcile pending edits once the response arrives — 'all'
// clears every pending edit (resetAll), or an array of the specific keys THIS
// request touched (save / reset-some-keys). Applied against the LIVE `edits`
// object at response time, not a snapshot captured when the request was sent
// (2026-09-24, found in review) — the old snapshot-and-restore approach
// (`edits = keepEdits || {}`) silently discarded any edit the user made to a
// DIFFERENT key, or a newer edit to the SAME key, during the in-flight
// request, with no warning — a real data-loss risk given these are live
// trading risk parameters. For a save or a per-key reset, a key is only
// cleared if its live value still matches the edit at send time
// (`submittedValues`) — if the user changed it again mid-flight, that newer
// edit survives instead of being silently wiped by the reply.
function submitSettings(method, url, body, okMsg, failLabel, keepMode, submittedValues) {
  return fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body:    JSON.stringify(body),
  })
    .then(async r => {
      const d = await readJson(r);
      if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : r.statusText);
      specData = d;
      writes++;
      if (keepMode === 'all') {
        edits = {};
      } else {
        (keepMode || []).forEach(k => {
          if (!submittedValues || edits[k] === submittedValues[k]) delete edits[k];
        });
      }
      render();
      _settingsToast(okMsg, true);
    })
    .catch(e => _settingsToast(failLabel + ': ' + e.message, false));
}

function saveChanges() {
  const changes = { ...edits };
  const keys = Object.keys(changes);
  if (!keys.length) return;
  const btn = document.getElementById('btn-save');
  btn.disabled = true;
  sending = changes;
  submitSettings('PUT', '/api/settings', { changes },
                 'Settings saved — applied live', 'Save failed', keys, changes)
    .finally(() => {
      btn.disabled = false;
      sending = {};
      dropUnchanged(keys);   // e.g. a failed save
    });
}

// Drop pending edits that match what the server holds now, unless still in flight.
function dropUnchanged(keys) {
  const same = keys.filter(k => k in edits && !(k in sending) && !(k in resetting)
    && String(edits[k]) === String((findSetting(k) || {}).value));
  if (same.length) { same.forEach(k => delete edits[k]); render(); }
}

function discardChanges() { loadSettings(); }

function resetKeys(keys) {
  keys.forEach(k => { resetting[k] = true; });
  submitSettings('POST', '/api/settings/reset', { keys },
                 'Reset to default', 'Reset failed', keys, { ...edits })
    .finally(() => {
      keys.forEach(k => delete resetting[k]);
      dropUnchanged(keys);
    });
}

function resetAll() {
  if (!confirm('Reset ALL settings to their built-in defaults?')) return;
  submitSettings('POST', '/api/settings/reset', {},
                 'All settings reset to defaults', 'Reset failed', 'all');
}

// ── CSV export / import ──────────────────────────────────────────────────────
// Export is a plain browser download (same pattern as dashboard.js's backtest
// exportCsv) — the server streams every current setting's key/value/label/
// group/type/default/bounds as CSV. Import re-uploads a key/value CSV (only
// those two columns are read server-side; everything else is for a human
// editing the file in a spreadsheet) through the SAME apply_and_persist
// validation path a manual Settings-page edit uses — no separate, weaker
// validation for the bulk path.

function exportSettingsCsv() {
  window.location.href = '/api/settings/export.csv';
}

function importSettingsCsv(input) {
  const file = input.files && input.files[0];
  input.value = '';   // allow re-selecting the same file name next time
  if (!file) return;

  const form = new FormData();
  form.append('file', file);

  _settingsToast('Importing ' + file.name + '…', true);
  fetch('/api/settings/import', { method: 'POST', body: form })
    .then(async r => {
      const d = await readJson(r);
      if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : r.statusText);
      specData = d;
      writes++;
      // A CSV import can touch any number of settings at once — clear every
      // pending unsaved edit rather than trying to reconcile key-by-key
      // (same 'all' semantics resetAll already uses above), since the
      // just-imported values now ARE the live state.
      edits = {};
      render();
      _settingsToast('Imported settings from ' + file.name, true);
    })
    .catch(e => _settingsToast('Import failed: ' + e.message, false));
}

// ── Toast / theme ──────────────────────────────────────────────────────────────
// Renamed from toast() to _settingsToast() (2026-09-24, found in review) —
// this was silently SHADOWING static/js/util.js's shared global toast(msg,
// type, ms) (settings.html loads util.js first, so the later settings.js
// declaration always won). Targets THIS page's own real #toast element
// (settings.html) rather than util.js's dynamically-created #toast-host —
// kept as-is functionally, just renamed so it stops hiding the shared one
// from any future code on this page that expects util.js's version.
let toastTimer = null;
function _settingsToast(msg, ok) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast show ' + (ok ? 'ok' : 'err');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 3200);
}

// (toggleTheme lives in the shared /js/util.js)

// ── Init ───────────────────────────────────────────────────────────────────────

['both', 'bn', 'nf'].forEach(w => {
  const btn = document.getElementById('settings-instr-btn-' + w);
  if (btn) btn.classList.toggle('active', w === _settingsInstrFilter);
});
loadSettings();
