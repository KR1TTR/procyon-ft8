// Procyon PSK31 screen (ProcyonEX, listen only). Lives in a frame in Procyon's
// page: the engine's PSK31 news comes in as {procyonPsk: {...}} messages.
// Every signal is a line: a tag over the waterfall, a row in "On the band",
// and its turns as chat bubbles when it's picked.
'use strict';

const $ = id => document.getElementById(id);
const hhmm = t => new Date(t).toISOString().slice(11, 16);
const fmtDb = s => s == null ? '' : (s > 0 ? '+' : '') + s;
const put = (el, text) => { if (el.textContent !== text) el.textContent = text; };

let wfLut = makeLut(WF_SCHEMES.lightning);
function applyTheme() {         // Procyon's look (Settings → Themes), shared through the browser's storage
  const get = k => { try { return localStorage.getItem(k); } catch { return null; } };
  const root = document.documentElement.dataset, pal = get('procyon.palette');
  if (pal === 'night' || !pal) delete root.palette; else root.palette = pal;
  if (get('procyon.textures') === 'off') root.plain = ''; else delete root.plain;
  wfLut = makeLut(WF_SCHEMES[get('procyon.wfScheme')] || WF_SCHEMES.lightning);
}
applyTheme();
addEventListener('storage', e => { if (!e.key || e.key.startsWith('procyon.')) applyTheme(); });

// ------------------------------------------------------------------ state
const TAG_SEC = 90;             // a signal keeps its tag over the waterfall this long after its last text
const CQ_SEC = 180;             // "Calling CQ" shows a CQ for this long
const SIGNAL_HZ = 31, CLICK_HZ = 45, ROWS = 176, ZOOM_HZ = 75;
let hello = null, page = {}, picked = null, filter = 'all';
let low = 300, high = 3000;
const lines = new Map();        // id -> {id, hz, snr, call, cq, busy, last, info, bubbles: Map}
const pct = hz => `${(hz - low) / (high - low) * 100}%`;
const ageSec = l => (Date.now() - l.last) / 1000;
const isCq = l => l.cq && ageSec(l) < CQ_SEC;
const inOrder = () => [...lines.values()].sort((a, b) => a.hz - b.hz || a.id - b.id);

function onMessage(m, history) {
  if (m.type === 'wf') return drawRow(m.v);
  if (m.type === 'hello') {
    hello = m;
    if (!m.demo) { low = m.low; high = m.high; }
    if (history) { lines.clear(); history.forEach(addLine); if (!lines.has(picked)) picked = null; }
    renderScale();
  } else if (m.type === 'line') addLine(m.line);
  else if (m.type === 'gone') { lines.delete(m.id); if (picked === m.id) picked = null; }
  else if (m.type === 'clear') { lines.clear(); picked = null; ctx.clearRect(0, 0, cv.width, cv.height); }
  render();
}

function addLine(n) {
  const l = lines.get(n.id) || { bubbles: new Map() };
  const { bubbles, ...rest } = n;
  Object.assign(l, rest);
  // these are the newest turns: a turn that was divided in two, or joined, must not stay behind
  if (bubbles.length) for (const id of l.bubbles.keys()) if (id >= bubbles[0].id) l.bubbles.delete(id);
  for (const b of bubbles) l.bubbles.set(b.id, b);
  while (l.bubbles.size > 40) l.bubbles.delete(l.bubbles.keys().next().value);
  lines.set(n.id, l);
  if (picked === null) picked = n.id;       // something to read from the start
}

// ------------------------------------------------------------------ render
// Rows, tags and bubbles are changed in place, not made anew: a click never
// lands on something just replaced, and text can be marked while more comes in.
function keep(box, items, make, fill, key = 'k') {
  const old = new Map([...box.children].filter(e => e.dataset[key]).map(e => [e.dataset[key], e]));
  let at = null;
  for (const it of items) {
    let el = old.get(String(it.id));
    if (el) old.delete(String(it.id)); else { el = make(it); el.dataset[key] = it.id; }
    fill(el, it);
    const next = at ? at.nextElementSibling : box.firstElementChild;
    if (next !== el) box.insertBefore(el, next);
    at = el;
  }
  old.forEach(e => e.remove());
}
const CAT = '<svg class="cat" viewBox="0 0 34 14" aria-hidden="true"><path class="rails" d="M3 3h27M3 11h27"/>'
  + '<path class="legs" d="M3 3v2M8 2v3M13 3v2M18 2v3M23 3v2M28 2v3M3 10v2M8 9v3M13 10v2M18 9v3M23 10v2M28 9v3"/></svg>';

function render() {
  const all = inOrder(), shown = filter === 'cq' ? all.filter(isCq) : all;
  keep($('flags'), all.filter(l => ageSec(l) < TAG_SEC || l.id === picked), () => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'flag';
    return b;
  }, (el, l) => {
    el.className = `flag${l.call ? '' : ' un'}${isCq(l) ? ' cq' : ''}${l.id === picked ? ' on' : ''}`;
    el.style.left = pct(l.hz);
    put(el, l.call || '?');
    el.title = `${l.call || 'No callsign heard yet'}, ${l.hz} Hz`;
  });
  put($('count'), String(all.length));
  keep($('rows'), shown, () => {
    const b = document.createElement('button');
    b.type = 'button';
    b.innerHTML = `<span class="hz"></span>${CAT}<span class="call"></span><span class="tick"><span></span></span><span class="db"></span>`;
    return b;
  }, (el, l) => {
    el.className = `row${l.call ? '' : ' un'}${isCq(l) ? ' cq' : ''}${l.busy ? ' busy' : ' idle'}${l.id === picked ? ' on' : ''}`;
    el.setAttribute('aria-pressed', l.id === picked);
    const [hz, , call, tick, db] = el.children, b = [...l.bubbles.values()].pop();
    put(hz, String(l.hz)); put(call, l.call || '?'); put(db, fmtDb(l.snr));
    put(tick.firstElementChild, b ? b.text.replace(/\s+/g, ' ').slice(-160) : '');
    tick.classList.toggle('long', tick.scrollWidth > tick.clientWidth || tick.firstElementChild.offsetWidth > tick.clientWidth);
    el.title = `Last heard ${hhmm(l.last)} UTC`;
  });
  const e = $('rowsEmpty');
  e.hidden = !!shown.length;
  put(e, filter === 'cq' && all.length ? 'Nobody is calling CQ right now.' : "Listening… signals show up here as they're read.");
  renderTalk();
}

function distance(info) {
  if (!info || info.km == null) return '';
  const v = page.miles ? info.km * 0.621371 : info.km;
  return `, ${info.approx ? 'about ' : ''}${Math.round(v).toLocaleString('en-US')} ${page.miles ? 'mi' : 'km'}`;
}

let talkOf = null;
function renderTalk() {
  const l = lines.get(picked), box = $('talk');
  $('who').hidden = !l;
  $('talkEmpty').hidden = !!l;
  $('sel').hidden = !l;
  if (l) {
    put($('wCall'), l.call || 'No call yet');
    const where = l.info && l.info.country ? `, ${l.info.country}${distance(l.info)}` : '';
    put($('wMeta'), `${l.hz} Hz${l.snr == null ? '' : `, ${fmtDb(l.snr)} dB`}${where}`);
    $('wQrz').hidden = !l.call;
    if (l.call) $('wQrz').href = `https://www.qrz.com/db/${encodeURIComponent(baseCall(l.call))}`;
    $('sel').style.left = pct(l.hz);
    $('sel').style.width = `${SIGNAL_HZ * 1.4 / (high - low) * 100}%`;
  }
  const stick = talkOf !== picked || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  talkOf = picked;
  const mine = hello && hello.me && hello.me.call;
  keep(box, l ? [...l.bubbles.values()].map(b => ({ ...b, id: `${l.id}-${b.id}` })) : [], () => {
    const d = document.createElement('div');
    d.innerHTML = '<small><b></b><span></span></small><p></p>';
    return d;
  }, (el, b) => {
    el.className = `bub${b.live ? ' live' : ''}${mine && b.to === mine ? ' me' : ''}`;
    put(el.querySelector('b'), b.from || '?');
    put(el.querySelector('span'), `${b.to ? ` to ${b.to}` : ''}, ${hhmm(b.t)}`);
    put(el.querySelector('p'), b.text);
  });
  if (stick) box.scrollTop = box.scrollHeight;
}
const baseCall = c => c.split('/').reduce((a, b) => b.length > a.length ? b : a, '');

function renderNote() {
  const demo = page.demo || (hello && hello.demo), n = $('note');
  let text = '', bad = false;
  if (demo) text = 'PSK31 listens to the radio only, not the demo band. Switch the demo band off in Settings → Advanced to listen.';
  else if (hello && hello.error) { text = `No audio from the radio: ${hello.error}`; bad = true; }
  else if (hello && hello.quiet) { text = `Almost no audio is coming in from ${hello.device}. Is the radio on, with its volume up?`; bad = true; }
  n.hidden = !text;
  put(n, text);
  n.classList.toggle('bad', bad);
  $('statusChip').classList.toggle('ok', !!hello && !demo && !hello.error && !hello.quiet);
  put($('statusText'), demo ? 'Demo band' : !hello ? 'Starting…' : hello.error ? 'No audio' : 'Listening');
}
function renderScale() {
  const box = $('scale');
  if (box.dataset.for === `${low}-${high}`) return;
  box.dataset.for = `${low}-${high}`;
  box.textContent = '';
  for (let hz = Math.ceil((low + 60) / 500) * 500; hz <= high - 60; hz += 500) {
    const s = document.createElement('span');
    s.style.left = pct(hz); s.textContent = hz;
    box.append(s);
  }
}

// --------------------------------------------------------------- waterfall
const cv = $('wf'), ctx = cv.getContext('2d'), zctx = $('zoom').getContext('2d');
let img = null;
function drawRow(b64) {
  const s = atob(b64), n = s.length;
  if (cv.width !== n || cv.height !== ROWS) { cv.width = n; cv.height = ROWS; img = ctx.createImageData(n, 1); }
  ctx.drawImage(cv, 0, 1);       // older rows move down
  for (let i = 0; i < n; i++) {
    const k = s.charCodeAt(i) * 3;
    img.data.set([wfLut[k], wfLut[k + 1], wfLut[k + 2], 255], i * 4);
  }
  ctx.putImageData(img, 0, 0);
  const l = lines.get(picked);
  if (l) {
    const px = n / (high - low);
    zctx.drawImage(cv, (l.hz - ZOOM_HZ - low) * px, 0, 2 * ZOOM_HZ * px, 48, 0, 0, 150, 48);
  }
}

// ------------------------------------------------------------------ clicks
function pick(id) { picked = id; render(); }
for (const id of ['rows', 'flags']) $(id).addEventListener('click', e => {
  const b = e.target.closest('[data-k]');
  if (b) pick(+b.dataset.k);
});
$('wfBox').addEventListener('click', e => {
  const r = cv.getBoundingClientRect(), hz = low + (e.clientX - r.left) / r.width * (high - low);
  const near = inOrder().filter(l => Math.abs(l.hz - hz) <= CLICK_HZ).sort((a, b) => Math.abs(a.hz - hz) - Math.abs(b.hz - hz))[0];
  if (near) pick(near.id);
});
$('seg').addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  filter = b.dataset.f;
  [...$('seg').children].forEach(x => x.classList.toggle('on', x === b));
  render();
});
setInterval(render, 5000);       // tags and CQs that have grown old

// ------------------------------------------------------------ Procyon link
window.addEventListener('message', e => {
  if (e.origin !== location.origin || e.source !== parent) return;
  const d = e.data || {};
  if (d.procyonPskPage) { page = d.procyonPskPage; render(); }
  if (d.procyonPsk) onMessage(d.procyonPsk, d.history);
  if (!d.procyonPsk || d.procyonPsk.type === 'hello') renderNote();
});
renderScale();
render();
if (parent === window) {
  $('note').hidden = false;
  $('note').textContent = 'Open PSK31 from Procyon: pick PSK31 in the mode menu next to the band.';
} else {
  renderNote();
  parent.postMessage({ procyonPskCmd: { type: 'ready' } }, location.origin);   // "catch me up"
}
