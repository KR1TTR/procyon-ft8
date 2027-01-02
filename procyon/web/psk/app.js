// Procyon PSK31 screen (ProcyonEX). Lives in a frame in Procyon's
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
const stored = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch { return null; } };
const QUIET_SEC = 180;          // a station leaves the list this long after its last text
const SIGNAL_HZ = 31, CLICK_HZ = 45, ROWS = 176, ZOOM_HZ = 75;
const TX_LOW = 300, TX_HIGH = 2900;
let hello = null, page = {}, picked = null, spot = null, filter = 'all';
let low = 300, high = 3000;
const lines = new Map();        // id -> {id, hz, snr, call, cq, busy, last, info, bubbles: Map}
const pct = hz => `${(hz - low) / (high - low) * 100}%`;
const ageSec = l => (Date.now() - l.last) / 1000;
const onlyMe = l => [...l.bubbles.values()].every(b => b.mine);
const label = l => l.call || (l.bubbles.size && onlyMe(l) ? 'You' : '?');
const isCq = l => l.cq && ageSec(l) < CQ_SEC;
// On the list: heard lately and not cleared away. The one picked stays, and so do stations
// you've sent to. The engine keeps them all a while longer, so one that comes back
// has its conversation (and Log QSO still finds it).
let cleared = +stored('procyon.pskCleared') || 0;       // Clear pressed: what was last heard before this is hidden
const sentTo = l => [...l.bubbles.values()].some(b => b.mine);
const moved = l => !!l.call && [...lines.values()].some(x => x !== l && x.call && baseCall(x.call) === baseCall(l.call)
  && (x.last > l.last || x.last === l.last && x.id > l.id));          // heard on another frequency since
const listed = l => l.id === picked || (l.busy || l.last > cleared) && (sentTo(l) || !moved(l) && (l.busy || ageSec(l) < QUIET_SEC));
const inOrder = () => [...lines.values()].filter(listed).sort((a, b) => a.hz - b.hz || a.id - b.id);

function onMessage(m, history) {
  if (m.type === 'wf') return drawRow(m.v);
  if (m.type === 'hello') {
    hello = m;
    if (history) typed();        // connected again: is it still going?
    if (!m.demo) { low = m.low; high = m.high; }
    if (history) { lines.clear(); history.forEach(addLine); if (!lines.has(picked)) picked = null; }
    renderScale();
  } else if (m.type === 'line') addLine(m.line);
  else if (m.type === 'gone') {
    if (picked === m.id) { spot = canSend() ? lines.get(m.id)?.hz ?? null : null; picked = null; }   // what you're typing keeps its frequency
    lines.delete(m.id);
  } else if (m.type === 'txstart') onTxStart(m);
  else if (m.type === 'txdone') onTxDone(m);
  else if (m.type === 'txword') onTxWord(m);
  else if (m.type === 'txidle') { const g = going.get(m.id); if (g) g.idle = Date.now(); }
  else if (m.type === 'logfill') return openLog(m);
  else if (m.type === 'logged') return onLogged(m);
  else if (m.type === 'clear') { lines.clear(); logged.clear(); picked = spot = null; ctx.clearRect(0, 0, cv.width, cv.height); }
  render();
}

function addLine(n) {
  const l = lines.get(n.id) || { bubbles: new Map() };
  const { bubbles, ...rest } = n;
  Object.assign(l, rest);
  // these are the newest turns: a turn that was divided in two, or joined, must not stay behind
  if (!bubbles.length) l.bubbles.clear();
  else for (const id of l.bubbles.keys()) if (id >= bubbles[0].id) l.bubbles.delete(id);
  for (const b of bubbles) l.bubbles.set(b.id, b);
  while (l.bubbles.size > 40) l.bubbles.delete(l.bubbles.keys().next().value);
  lines.set(n.id, l);
  if (picked === null && spot === null && !$('txt').value && listed(l)) picked = n.id;       // something to read from the start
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
    put(el, label(l));
    el.title = `${l.call || (onlyMe(l) ? 'You called here' : 'No callsign heard yet')}, ${l.hz} Hz`;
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
    put(hz, String(l.hz)); put(call, label(l)); put(db, fmtDb(l.snr));
    put(tick.firstElementChild, b ? b.text.replace(/\s+/g, ' ').slice(-160) : '');
    tick.classList.toggle('long', tick.scrollWidth > tick.clientWidth || tick.firstElementChild.offsetWidth > tick.clientWidth);
    el.title = `Last heard ${hhmm(l.last)} UTC`;
  });
  const e = $('rowsEmpty');
  e.hidden = !!shown.length;
  $('clearBtn').disabled = !all.some(l => !l.busy);
  put(e, filter === 'cq' && all.length ? 'Nobody is calling CQ right now.' : "Listening… signals show up here as they're read.");
  renderCompose();          // first: it changes how much room the bubbles have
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
  put($('talkEmpty'), spot === null ? 'Pick a signal on the waterfall or in the list to read it here.'
    : `You picked ${spot} Hz. Listen a moment to be sure it's free, then call CQ from here.`);
  $('sel').hidden = !l && spot === null;
  $('sel').classList.toggle('spot', !l);
  if (!l && spot !== null) { $('sel').style.left = pct(spot); $('sel').style.width = `${SIGNAL_HZ * 1.4 / (high - low) * 100}%`; }
  if (l) {
    put($('wCall'), l.call || (onlyMe(l) ? 'No answer yet' : 'No call yet'));
    const where = l.info && l.info.country ? `, ${l.info.country}${distance(l.info)}` : '';
    put($('wMeta'), `${l.hz} Hz${l.snr == null ? '' : `, ${fmtDb(l.snr)} dB`}${where}`);
    $('wQrz').hidden = !l.call;
    if (l.call) $('wQrz').href = `https://www.qrz.com/db/${encodeURIComponent(baseCall(l.call))}`;
    renderLogBtn(l);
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
    el.className = `bub${b.live ? ' live' : ''}${b.mine ? ' mine' : ''}${mine && b.to === mine ? ' me' : ''}`;
    put(el.querySelector('b'), b.mine ? 'You' : b.from || '?');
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
function pick(id) { picked = id; spot = null; render(); }
for (const id of ['rows', 'flags']) $(id).addEventListener('click', e => {
  const b = e.target.closest('[data-k]');
  if (b) pick(+b.dataset.k);
});
$('clearBtn').onclick = () => {
  cleared = Math.max(cleared, ...[...lines.values()].map(l => l.last));
  stored('procyon.pskCleared', String(cleared));
  const l = lines.get(picked);  // a contact you're in, or something half typed, isn't touched
  if (l && !l.busy && !$('txt').value && !going.size && !waiting.size && !sentTo(l)) picked = null;
  render();
};
$('wfBox').addEventListener('click', e => {
  const r = cv.getBoundingClientRect(), hz = low + (e.clientX - r.left) / r.width * (high - low);
  const near = inOrder().filter(l => Math.abs(l.hz - hz) <= CLICK_HZ).sort((a, b) => Math.abs(a.hz - hz) - Math.abs(b.hz - hz))[0];
  if (near) pick(near.id);
  else if (canSend() && hz >= TX_LOW && hz <= TX_HIGH) { picked = null; spot = Math.round(hz); render(); }
});
$('seg').addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  filter = b.dataset.f;
  [...$('seg').children].forEach(x => x.classList.toggle('on', x === b));
  render();
});

// ----------------------------------------------------------------- sending
// Nothing goes out but by Send (or Enter). The buttons above the box only write text in it.
const post = c => parent.postMessage({ procyonPskCmd: c }, location.origin);
const canSend = () => !!(hello && hello.tx && !hello.demo && !page.demo);
const waiting = new Map(), going = new Map();     // id -> text (ours, not started); id -> {line, bubble, t0, ms}
let sendN = 0, sendErr = '';
// "Send as I type": Procyon takes the text a word at a time. Words that have gone stay
// where they are in the box, greyed out and locked; what's after them still has to go.
const IDLE_SEC = 10;            // the engine's: nothing to send for this long ends it
let live = null;                // {id, k: words gone, done, hz, at: when the head start is over}
let sent = '', wasRest = '';    // the locked words at the start of the box; what stood after them
const rest = () => $('txt').value.slice(sent.length);
$('liveIn').checked = stored('procyon.pskLive') === '1';
$('delayIn').value = stored('procyon.pskDelay') ?? '5';
if (!$('delayIn').value) $('delayIn').value = '5';
const tag = Math.random().toString(36).slice(2, 8);

function target() {             // where Send goes: the picked signal's frequency, or the picked empty spot
  const l = lines.get(picked);
  if (!l) return spot === null ? null : { hz: spot, call: '' };
  if (!(Math.abs(l.tx - l.hz) <= 12)) l.tx = l.hz;       // stay put in a QSO: don't chase the other station
  return { hz: l.tx, call: l.call || '' };
}
const bitsOf = c => c === '\n' ? hello.bits[13] + hello.bits[10] : hello.bits[c.charCodeAt(0)] ?? 0;
const secondsFor = t => ([...`\n${t}\n`].reduce((n, c) => n + bitsOf(c), 0) + 2 * hello.lead + 3) / hello.baud;

function helpers() {
  const me = hello.me.call, to = target()?.call, name = hello.me.name, grid = hello.me.grid;
  const about = [name && `Name is ${name[0]}${name.slice(1).toLowerCase()}`, grid && `grid ${grid}`].filter(Boolean).join(', ');
  return [
    !to && ['CQ', `CQ CQ CQ de ${me} ${me} ${me} pse k`, 'Call anyone'],
    to && ['Call', `${to} ${to} de ${me} ${me} kn`, `Answer ${to}'s CQ`],
    to && ['Start', `${to} de ${me} `, 'Begin your turn with both calls'],
    about && ['About me', `${about}. `, 'Your name and grid, from Settings → Station'],
    to && ['Over', `btu ${to} de ${me} kn`, `Hand it back to ${to}`],
    to && ['73', `73 ${to} and thanks for the QSO. ${to} de ${me} sk`, 'Say goodbye'],
  ].filter(Boolean);
}
function renderCompose() {
  const on = canSend(), demo = page.demo || (hello && hello.demo);
  $('compose').hidden = !on;
  $('rxOnly').hidden = on || !hello || !!demo;
  put($('wfHint'), on ? 'Click a caterpillar to read it, or an empty spot to call CQ there' : 'Click a caterpillar to read it');
  if (!on) return;
  keep($('macros'), helpers().map(([id, text, title]) => ({ id, text, title })), () => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'macro';
    return b;
  }, (el, m) => { put(el, m.id); el.dataset.text = m.text; el.title = `${m.title}. Writes: ${m.text}`; });
  const to = target(), text = rest().trim(), busy = going.size + waiting.size > 0;
  const asTyped = $('liveIn').checked;
  $('sendBtn').disabled = live ? live.done : !to || (asTyped ? busy : !text);
  put($('sendBtn'), live ? 'Finish' : (asTyped ? 'Start' : 'Send') + (hello.tx.test ? ' (test)' : ''));
  $('txt').readOnly = !!(live && live.done);
  $('txt').placeholder = live ? 'Keep typing… (Enter sends the rest and finishes)'
    : asTyped ? 'Type, press Start and keep typing… (Enter starts, Enter again finishes)'
    : 'Type a message… (Enter sends, Shift+Enter starts a new line)';
  $('txt').rows = asTyped ? 3 : 2;
  $('compose').classList.toggle('sending', !!live);
  $('liveIn').disabled = $('delayIn').disabled = !!live;
  renderSent();
  $('delayBox').hidden = !asTyped;
  $('sendBtn').title = `Goes out through ${hello.tx.to}, PTT by ${hello.tx.ptt}`;
  $('stopTx').classList.toggle('idle', !busy);
  const m = [], g = [...going.values()][0];
  if (sendErr) m.push(['bad', `Not sent: ${sendErr}`]);
  if (g && g.live) {
    const left = g.idle && !text ? Math.max(0, Math.ceil((g.idle - Date.now()) / 1000) + IDLE_SEC) : null;
    m.push(['bad', live && live.done ? 'Sending the rest' : left === null ? 'Sending as you type' : `Waiting for more text, stops in ${left} s`]);
  } else if (g) m.push(['bad', `Sending, ${Math.max(0, Math.ceil((g.t0 + g.ms - Date.now()) / 1000))} s left`]);
  if (live && !g) {
    const s = Math.ceil((live.at - Date.now()) / 1000);
    m.push(['warn', live.done ? 'Starting' : s > 0 ? `Starts in ${s} s` : 'Starts as soon as there is a word to send']);
  } else if (waiting.size) m.push(['', `${waiting.size} waiting`]);
  if (live) m.push(['', `At ${live.hz} Hz`]);
  else if (!to) m.push(['', 'Pick a signal, or an empty spot on the waterfall']);
  else if (text) {
    m.push(['', `${to.call ? `To ${to.call} at` : 'At'} ${to.hz} Hz, about ${Math.round(secondsFor(text))} s`]);
    if (!text.toUpperCase().includes(hello.me.call)) m.push(['warn', "Your call isn't in this message"]);
  } else if (!g) m.push(['', `Sends at ${to.hz} Hz${to.call ? ` to ${to.call}` : ''}`]);
  keep($('meter'), m.map(([cls, s], i) => ({ id: i + 1, cls, s })), () => document.createElement('span'),
    (el, x) => { el.className = x.cls; put(el, x.s); });
}
// A text box can't show two colours: while sending live its own letters are see-through,
// and the same text behind it shows them, the words that have gone in grey.
function renderSent() {
  const t = $('txt'), b = $('txtBack');
  b.hidden = !live;
  if (!live) return;
  put(b.firstElementChild, sent);
  put(b.lastElementChild, rest() + '\u200b');     // (a last empty line counts too)
  b.style.width = `${t.clientWidth}px`; b.style.height = `${t.clientHeight}px`;
  b.scrollTop = t.scrollTop;
}
$('txt').addEventListener('scroll', renderSent);
new ResizeObserver(renderSent).observe($('txt'));
// The words that have gone can't be changed: typing there lands just after them instead.
function keepOffSent(e) {
  const t = $('txt'), n = sent.length, ctrl = e.ctrlKey || e.metaKey;
  if (!n || e.isComposing || (ctrl && !/^(v|x|backspace|delete)$/i.test(e.key))) return;
  if (!ctrl && e.key.length > 1 && !/^(Backspace|Delete|Enter|Unidentified|Process)$/.test(e.key)) return;
  const [a, b] = [t.selectionStart, t.selectionEnd];
  if (a < n) t.setSelectionRange(n, Math.max(n, b));
  if (e.key === 'Backspace' && b <= n || e.key === 'Delete' && a < b && b <= n) e.preventDefault();
}
function insertAfterSent(e) {   // pasted, or typed by an on-screen keyboard
  const t = $('txt'), n = sent.length, text = e.inputType === 'insertLineBreak' ? '\n' : e.data;
  if (!n || e.isComposing || t.selectionStart >= n || !text || !e.inputType.startsWith('insert')) return;
  e.preventDefault();
  t.setSelectionRange(n, Math.max(n, t.selectionEnd));
  document.execCommand('insertText', false, text);
}
function restoreSent() {        // changed all the same (undo, dropped text ...): put them back
  const t = $('txt');
  if (!t.value.startsWith(sent)) {
    let n = 0;
    while (n < wasRest.length && n < t.value.length && t.value.at(-1 - n) === wasRest.at(-1 - n)) n++;
    t.value = sent + (n ? wasRest.slice(-n) : '');
  }
  wasRest = rest();
}
function typed() {
  if (live) post({ type: 'typed', id: live.id, k: live.k, text: rest(), done: live.done });
}
function startLive() {
  const to = canSend() && target();
  if (!to || going.size + waiting.size) return;
  const id = `${tag}-${++sendN}`, delay = +$('delayIn').value;
  live = { id, k: 0, done: false, hz: to.hz, at: Date.now() + delay * 1000 };
  waiting.set(id, '');
  sendErr = ''; sent = ''; wasRest = $('txt').value;
  post({ type: 'tx', id, text: $('txt').value, hz: to.hz, live: true, delay });
  $('txt').focus();
  render();
}
function finishLive() {
  live.done = true;
  typed();
  renderCompose();
}
function onTxWord(m) {
  const g = going.get(m.id), t = $('txt');
  if (g) {                      // its letters brighten in the bubble as they go
    g.idle = null;
    g.from = g.len; g.len += m.raw.length; g.raw = m.raw;
    g.t0 = Math.max(Date.now() + 300, g.t0 + (hello.lead + bitsOf('\n')) / hello.baud * 1000 * (g.from ? 0 : 1));
  }
  progress();
  if (!live || live.id !== m.id) return;
  // grey the word out; if it was being changed just then, the box shows what really went
  const now = rest(), to = sent.length + m.raw.length;
  if (!now.startsWith(m.raw)) {
    let n = 0;
    while (n < m.raw.length && now[n] === m.raw[n]) n++;
    if (n) n += /^\S*\s?/.exec(now.slice(n))[0].length;
    const d = m.raw.length - n, [a, b] = [t.selectionStart, t.selectionEnd];
    t.value = sent + m.raw + now.slice(n);
    if (document.activeElement === t) t.setSelectionRange(Math.max(to, a + d), Math.max(to, b + d));
  }
  sent += m.raw; wasRest = rest();
  live.k = m.k;
  typed();
  renderCompose();
}
function sendIt() {
  if (live) { if (!live.done) finishLive(); return; }
  if ($('liveIn').checked) return startLive();
  const to = canSend() && target(), text = $('txt').value.trim();
  if (!to || !text) return;
  const id = `${tag}-${++sendN}`;
  waiting.set(id, text);
  sendErr = '';
  $('txt').value = '';
  post({ type: 'tx', id, text, hz: to.hz });
  render();
}
function onTxStart(m) {
  going.set(m.id, { line: m.line, bubble: m.bubble, t0: Date.now() + m.wait, ms: m.ms, live: m.live, len: 0, raw: '', from: 0 });
  if (waiting.delete(m.id) && picked === null) { picked = m.line; spot = null; }     // our CQ has its own line now
}
function onTxDone(m) {
  const text = waiting.get(m.id);
  if (m.error) sendErr = m.error;
  if (text && !$('txt').value) $('txt').value = text;        // never went out: give it back
  if (live && live.id === m.id) {
    const started = going.has(m.id);
    live = null;
    const t = $('txt'), n = sent.length, [a, b] = [t.selectionStart, t.selectionEnd];
    if (n) {                    // only what didn't go stays in the box
      t.value = rest(); sent = '';
      if (document.activeElement === t) t.setSelectionRange(Math.max(0, a - n), Math.max(0, b - n));
    }
    if (!m.error && !m.stopped && !started) sendErr = 'nothing was typed';
    if (m.why === 'limit') sendErr = 'the rest (5 minutes is the most at a time)';
  }
  waiting.delete(m.id); going.delete(m.id);
}
function progress() {           // the part still to go is dimmed in the bubble going out
  for (const g of going.values()) {
    const p = $('talk').querySelector(`[data-k="${g.line}-${g.bubble}"] p`);
    if (!p) continue;
    const text = p.textContent;
    if (g.live) {               // only the newest word can still be on its way
      let left = (Date.now() - g.t0) / 1000 * hello.baud, k = 0;
      const word = g.raw.trim();
      while (k < word.length && (left -= bitsOf(word[k])) >= 0) k++;
      const rest = document.createElement('span'), at = g.len ? text.length - word.length + k : 0;
      rest.className = 'to-go'; rest.textContent = text.slice(at);
      p.replaceChildren(text.slice(0, at), rest);
      continue;
    }
    let bits = (Date.now() - g.t0) / 1000 * hello.baud - hello.lead - bitsOf('\n'), n = 0;
    while (n < text.length && (bits -= bitsOf(text[n])) >= 0) n++;
    const rest = document.createElement('span');
    rest.className = 'to-go'; rest.textContent = text.slice(n);
    p.replaceChildren(text.slice(0, n), rest);
  }
  if (going.size || live) renderCompose();
}
setInterval(progress, 250);
$('macros').addEventListener('click', e => {
  const b = e.target.closest('button'), t = $('txt');
  if (!b || t.readOnly) return;
  t.value += (t.value && !/\s$/.test(t.value) ? ' ' : '') + b.dataset.text;
  wasRest = rest();
  t.focus(); t.setSelectionRange(t.value.length, t.value.length);
  typed();
  renderCompose();
});
$('sendBtn').onclick = sendIt;
$('stopTx').onclick = () => post({ type: 'txstop' });
$('txt').addEventListener('input', e => { sendErr = ''; if (!e.isComposing) restoreSent(); typed(); renderCompose(); });
$('liveIn').addEventListener('change', () => { stored('procyon.pskLive', $('liveIn').checked ? '1' : ''); renderCompose(); });
$('delayIn').addEventListener('change', () => stored('procyon.pskDelay', $('delayIn').value));
$('txt').addEventListener('keydown', keepOffSent);
$('txt').addEventListener('beforeinput', insertAfterSent);
$('txt').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!e.repeat) sendIt(); } });
addEventListener('keydown', e => { if (e.key === 'Escape' && !$('logDlg').open) post({ type: 'txstop' }); });

// ---------------------------------------------------------------- Log QSO
// PSK31 is free typing, so a contact is logged when you say so. Procyon reads
// the conversation for the call, grid, reports and name; you check them.
const logged = new Set();       // logged since this page opened: callsigns, or '#line' where none was read
const logKey = l => l.call || `#${l.id}`;
let logFor = '';                // which one the form is open for
function renderLogBtn(l) {
  const b = $('logBtn'), done = logged.has(logKey(l));
  b.hidden = !canSend() || !(l.call || [...l.bubbles.values()].some(x => !x.mine));
  b.classList.toggle('done', done);
  put(b, done ? 'Logged ✓' : 'Log QSO');
}
$('logBtn').onclick = () => {
  const l = lines.get(picked);
  if (!l) return;
  logFor = logKey(l);
  post({ type: 'logfill', line: l.id, call: l.call });
};
function openLog(m) {
  if ($('logDlg').open) return;
  const f = $('logForm');
  for (const k of ['call', 'grid', 'rst_sent', 'rst_rcvd', 'name']) f[k].value = m[k] || '';
  f.comment.value = '';
  f.dataset.timeOn = m.time_on || Date.now();
  f.dataset.hz = m.hz ?? '';
  const missing = [!m.rst_sent && 'the report you sent', !m.rst_rcvd && 'the one you got'].filter(Boolean).join(' or ');
  $('logInfo').textContent = `Started ${hhmm(+f.dataset.timeOn)} UTC. Filled in from the conversation, so check it.`
    + (missing ? ` It didn't find ${missing}.` : '');
  $('logErr').hidden = true;
  $('logOk').disabled = false;
  $('logDlg').showModal();
  (['call', 'rst_sent', 'rst_rcvd', 'name'].map(k => f[k]).find(x => !x.value) || $('logOk')).focus();
}
const logError = text => { $('logErr').textContent = text; $('logErr').hidden = false; };
$('logForm').addEventListener('submit', e => {
  if (e.submitter?.value !== 'log') return;
  e.preventDefault();
  const f = $('logForm'), v = k => f[k].value.trim();
  for (const [k, who] of [['rst_sent', 'Sent'], ['rst_rcvd', 'Rcvd']]) {
    f[k].value = v(k).toUpperCase().replace(/N/g, '9');
    if (v(k) && !/^[1-5][1-9]{1,2}$/.test(v(k))) return logError(`${who} should be a report like 599 (or empty).`);
  }
  if (v('grid') && !/^[A-R]{2}\d{2}([A-X]{2})?$/i.test(v('grid'))) return logError('Grid should look like EN80 or EN80ma (or be empty).');
  post({ type: 'log', call: v('call'), grid: v('grid'), rst_sent: v('rst_sent'), rst_rcvd: v('rst_rcvd'), name: v('name'),
    comment: v('comment'), time_on: +f.dataset.timeOn, freq: f.dataset.hz === '' ? undefined : +f.dataset.hz });
  $('logOk').disabled = true;
});
function onLogged(m) {
  $('logOk').disabled = false;
  if (m.error) return logError(m.error);
  logged.add(logFor).add(m.call);
  $('logDlg').close();
  render();
}

let driveTimer = null;
$('driveIn').addEventListener('input', () => {
  put($('driveOut'), `${$('driveIn').value}%`);
  clearTimeout(driveTimer);
  driveTimer = setTimeout(() => post({ type: 'drive', v: +$('driveIn').value }), 120);
});
function renderDrive() {
  if (document.activeElement !== $('driveIn')) $('driveIn').value = page.drive;
  put($('driveOut'), `${page.drive}%`);
}
setInterval(render, 5000);       // tags and CQs that have grown old

// ------------------------------------------------------------ Procyon link
window.addEventListener('message', e => {
  if (e.origin !== location.origin || e.source !== parent) return;
  const d = e.data || {};
  if (d.procyonPskPage) { page = d.procyonPskPage; renderDrive(); render(); }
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
