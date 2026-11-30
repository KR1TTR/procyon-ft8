// Procyon FSQ screen (ProcyonEX, listen only). Lives in a frame in Procyon's
// page: the engine's FSQ news comes in as {procyonFsq: {...}} messages, and this
// screen asks for things with {procyonFsqCmd: {...}} (the receive frequency).
// Every FSQ speed is read at once; each message says which it came at.
'use strict';

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const snrColor = s => s == null ? 'var(--muted)' : s >= -5 ? 'var(--snr1)' : s >= -12 ? 'var(--snr2)' : s >= -18 ? 'var(--snr3)' : 'var(--snr4)';
const fmtSnr = s => s == null ? '?' : (s >= 0 ? '+' : '-') + String(Math.abs(Math.round(s))).padStart(2, '0');
const hhmmss = t => new Date(t).toISOString().slice(11, 19);
const ago = t => { const s = Math.max(0, Math.round((Date.now() - t) / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
function setHTML(el, html) { if (el._html !== html) { el._html = html; el.innerHTML = html; } }
const cmd = c => parent.postMessage({ procyonFsqCmd: c }, location.origin);

// Procyon's look (Settings → Themes), shared through the browser's storage
let wfLut = makeLut(WF_SCHEMES.lightning);
function applyTheme() {
  const get = k => { try { return localStorage.getItem(k); } catch { return null; } };
  const root = document.documentElement.dataset;
  const pal = get('procyon.palette');
  if (pal === 'night' || !pal) delete root.palette; else root.palette = pal;
  if (get('procyon.textures') === 'off') root.plain = ''; else delete root.plain;
  const wf = get('procyon.wfScheme');
  wfLut = makeLut(WF_SCHEMES[wf] || WF_SCHEMES.lightning);
}
applyTheme();
addEventListener('storage', e => { if (!e.key || e.key.startsWith('procyon.')) applyTheme(); });

// ------------------------------------------------------------------ state
let hello = null;               // the engine's latest hello
let page = {};                  // from Procyon's page: dial, band, miles, demo
const msgs = new Map();         // id -> message (complete or arriving)
const heard = new Map();        // CALL -> {call, snr, last, freq, n}
let filter = '';                // show only messages from/to this call ('' = everyone)
let sortBy = 'last';
let cleared = 0;                // messages before this time are hidden (Clear)
let unclear = false;            // show text without a sender's call (noise, or a missed start)
let center = 1500, span = 350, width = 290, search = 250;
const CLEAR_KEY = 'procyon.fsq.cleared';
try { cleared = +localStorage.getItem(CLEAR_KEY) || 0; } catch { /* not stored */ }
try { unclear = localStorage.getItem('procyon.fsq.unclear') === '1'; } catch { /* not stored */ }
$('unclearBox').checked = unclear;
$('unclearBox').addEventListener('change', () => {
  unclear = $('unclearBox').checked;
  try { localStorage.setItem('procyon.fsq.unclear', unclear ? '1' : ''); } catch { /* not stored */ }
  renderMsgs();
});

function onMessage(m, history) {
  if (m.type === 'hello') {
    if (m.demo) { hello = { demo: true }; renderNote(); return; }
    hello = m;
    center = m.center; span = m.span; width = m.width; search = m.search;
    if (!sqlDragging) setSquelch(m.squelch);
    renderTop();
    renderNote();
    if (history) { history.forEach(h => addMsg({ ...h, old: true })); render(); }
  } else if (m.type === 'part' || m.type === 'msg') {
    addMsg(m);
    render();
  } else if (m.type === 'drop') {
    msgs.delete(`${m.t}-${m.id}`);
    render();
  } else if (m.type === 'wf') drawRow(m.v);
  else if (m.type === 'level') showLevel(m.snr);
}

function addMsg(m) {
  const key = `${m.t}-${m.id}`;  // ids start again with every listening session
  m.key = key;
  for (const [k, old] of msgs) if (old.id === m.id && old.t === m.t) msgs.delete(k);
  // a station's automatic soundings (just its call, every few minutes): one row, the latest
  if (m.sounding && m.type === 'msg') for (const [k, old] of msgs) if (old.sounding && old.from === m.from) msgs.delete(k);
  msgs.set(key, m);
  if (msgs.size > 400) msgs.delete(msgs.keys().next().value);
  if (m.from && m.type !== 'part') {
    const h = heard.get(m.from) || { call: m.from, n: 0 };
    Object.assign(h, { snr: m.snr, last: m.t || Date.now(), freq: m.freq, baud: m.baud, n: h.n + 1 });
    heard.set(m.from, h);
  }
}

// ------------------------------------------------------------------ render
function render() { renderHeard(); renderMsgs(); }

function renderTop() {
  if (!hello) return;
  $('rxLabel').textContent = `RX ${center} Hz`;
  $('rxReset').hidden = center === 1500;
  const x = hz => `${((hz - (center - span)) / (2 * span)) * 100}%`;
  const band = $('rxBand');
  band.style.left = x(center - width / 2);
  band.style.width = `${(width / (2 * span)) * 100}%`;
  band.title = `FSQ signals are about ${width} Hz wide. Procyon finds them ${search} Hz either side of ${center} Hz.`;
  let ticks = '';
  for (let hz = Math.ceil((center - span) / 100) * 100; hz <= center + span; hz += 100) ticks += `<span style="left:${x(hz)}">${hz}</span>`;
  setHTML($('wfScale'), ticks);
}

function renderNote() {
  const n = $('note');
  let text = '', bad = false;
  if (page.demo || (hello && hello.demo)) text = 'FSQ listens to the radio only, not the demo band. Switch the demo band off in Settings → Advanced to listen.';
  else if (!hello) text = 'Starting FSQ…';
  else if (hello.error) { text = `No audio from the radio: ${hello.error}`; bad = true; }
  else if (hello.quiet) { text = `Almost no audio is coming in from ${hello.device}. Is the radio on, with its volume up?`; bad = true; }
  n.hidden = !text;
  n.textContent = text;
  n.classList.toggle('bad', bad);
  const live = hello && !hello.demo && !hello.error;
  $('statusChip').classList.toggle('ok', !!live && !hello.quiet);
  $('statusText').textContent = !hello ? 'Starting…' : hello.demo ? 'Demo band' : hello.error ? 'No audio'
    : `Listening${page.dial ? ` · ${(page.dial / 1e6).toFixed(3)} MHz` : ''}`;
}

function renderHeard() {
  const list = [...heard.values()].sort(sortBy === 'snr' ? (a, b) => (b.snr ?? -99) - (a.snr ?? -99) : (a, b) => b.last - a.last);
  $('heardCount').textContent = list.length;
  setHTML($('heardList'), list.length ? list.map(h => `
    <div class="hrow ${h.call === filter ? 'open' : ''}" data-call="${esc(h.call)}" title="Click to show only messages from or to ${esc(h.call)}">
      <span class="call">${esc(h.call)}</span>
      <span class="snr" style="--c:${snrColor(h.snr)}">${fmtSnr(h.snr)}</span>
      <span class="ago" title="minutes:seconds since last heard">${ago(h.last)}</span>
      <span class="meta">${h.freq} Hz${h.baud ? ` · ${h.baud} baud` : ''} · ${h.n} message${h.n === 1 ? '' : 's'}</span>
    </div>`).join('') : '<div class="empty">Listening… stations show up here as they\'re heard.</div>');
}

function fmtText(m) {
  const text = m.sounding ? '<span class="sounding" title="An automatic sounding: the station says it is on the air (its call only). Only the latest one is shown.">sounding</span>'
    : esc(m.text).replace(/\n/g, '<span class="nl"> ⏎ </span>');
  const fix = m.repaired ? '<span class="repaired" title="The start of this call was lost or misread; Procyon put it right using the check that comes with it">~</span>' : '';
  const from = m.from ? `<span class="c-from" data-call="${esc(m.from)}">${esc(m.from)}</span>${fix}: ` : '<span class="muted">?: </span>';
  return from + text;
}

function renderMsgs() {
  const el = $('msgList'), stick = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  const rows = [...msgs.values()].filter(m => (m.t || 0) >= cleared && (m.from || unclear) && (!filter || m.from === filter || m.to === filter));
  $('msgsTitle').textContent = filter ? `Messages · ${filter}` : 'Messages';
  $('showAll').hidden = !filter;
  setHTML(el, rows.length ? rows.map(m => `
    <div class="brow ${m.type === 'part' ? 'arriving' : ''} ${m.old ? 'old' : ''} ${m.from ? '' : 'unclear'}" ${m.from ? `data-call="${esc(m.from)}"` : ''}>
      <span class="t">${hhmmss(m.t)}</span><span class="snr" style="--c:${snrColor(m.snr)}">${fmtSnr(m.snr)}</span>
      <span class="text">${fmtText(m)}${m.type === 'part' ? '<span class="more" title="Still coming in"><i></i><i></i><i></i></span>' : ''}${m.baud ? `<span class="bd">${m.baud} bd</span>` : ''}</span>
    </div>`).join('') : `<div class="empty">${filter ? `Nothing from or to ${esc(filter)} yet.` : 'Nothing heard yet. FSQ stations call on one frequency, at 1500 Hz audio.'}</div>`);
  if (stick) el.scrollTop = el.scrollHeight;
}

// ------------------------------------------------------------------ squelch
// The bar is the signal level the engine measures (dB SNR, like FSQCall's S/N
// graph); the mark is the squelch. Slider all the way left = off.
const SQL_LO = -25, SQL_HI = 15, SQL_OFF = -21;
let squelch = null, sqlDragging = false;
const sqlPct = db => `${Math.max(0, Math.min(100, (db - SQL_LO) / (SQL_HI - SQL_LO) * 100))}%`;
function setSquelch(db) {
  squelch = db == null ? null : db;
  $('sqlIn').value = squelch == null ? SQL_OFF : squelch;
  $('sqlOut').textContent = squelch == null ? 'off' : `${squelch > 0 ? '+' : ''}${Math.round(squelch)} dB`;
  $('sqlMark').hidden = squelch == null;
  $('sqlMark').style.left = squelch == null ? '0' : sqlPct(squelch);
}
let lastLevel = null;
function showLevel(snr) {
  lastLevel = snr;
  $('sqlBar').style.width = sqlPct(snr);
  $('sqlBar').classList.toggle('shut', squelch != null && snr < squelch);
  $('sqlMeter').title = `Signal level ${Math.round(snr)} dB`;
}
$('sqlIn').addEventListener('input', () => {
  sqlDragging = true;
  const v = +$('sqlIn').value;
  setSquelch(v <= SQL_OFF ? null : v);
  if (lastLevel != null) showLevel(lastLevel);
});
$('sqlIn').addEventListener('change', () => {
  sqlDragging = false;
  cmd({ type: 'squelch', db: squelch });
});

// --------------------------------------------------------------- waterfall
const cv = $('wf'), ctx = cv.getContext('2d');
let img = null;
function drawRow(v) {
  if (cv.width !== v.length || cv.height !== 84) { cv.width = v.length; cv.height = 84; img = null; }
  ctx.drawImage(cv, 0, 1);       // older rows move down
  if (!img || img.width !== v.length) img = ctx.createImageData(v.length, 1);
  for (let i = 0; i < v.length; i++) {
    const k = Math.max(0, Math.min(255, Math.round(v[i] * 255))) * 3;
    img.data.set([wfLut[k], wfLut[k + 1], wfLut[k + 2], 255], i * 4);
  }
  ctx.putImageData(img, 0, 0);
}

// ------------------------------------------------------------------ clicks
$('wfStrip').addEventListener('click', e => {
  if (!hello || hello.demo) return;
  const r = cv.getBoundingClientRect();
  const hz = Math.round((center - span + ((e.clientX - r.left) / r.width) * 2 * span) / 5) * 5;
  center = hz; renderTop();      // shows at once; the engine's hello confirms it
  ctx.clearRect(0, 0, cv.width, cv.height);
  cmd({ type: 'freq', hz });
});
$('rxReset').addEventListener('click', () => { center = 1500; renderTop(); ctx.clearRect(0, 0, cv.width, cv.height); cmd({ type: 'freq', hz: 1500 }); });
$('sortSeg').addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  sortBy = b.dataset.sort;
  [...$('sortSeg').children].forEach(x => x.classList.toggle('on', x === b));
  renderHeard();
});
for (const id of ['heardList', 'msgList']) $(id).addEventListener('click', e => {
  const row = e.target.closest('[data-call]');
  if (!row) return;
  filter = filter === row.dataset.call ? '' : row.dataset.call;
  render();
});
$('showAll').addEventListener('click', () => { filter = ''; render(); });
$('clearBtn').addEventListener('click', () => {
  cleared = Date.now();
  try { localStorage.setItem(CLEAR_KEY, String(cleared)); } catch { /* not stored */ }
  renderMsgs();
});
setInterval(renderHeard, 5000);  // "last heard" times

// ------------------------------------------------------------ Procyon link
window.addEventListener('message', e => {
  if (e.origin !== location.origin || e.source !== parent) return;
  const d = e.data || {};
  if (d.procyonFsqPage) { page = d.procyonFsqPage; renderNote(); return; }
  if (d.procyonFsq) onMessage(d.procyonFsq, d.history);
});
if (parent === window) {
  $('note').hidden = false;
  $('note').textContent = 'Open FSQ from Procyon: pick FSQ in the mode menu next to the band.';
} else {
  renderNote();
  cmd({ type: 'ready' });        // "catch me up"
}
render();
