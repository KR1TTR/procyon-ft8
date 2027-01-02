"""PSK31 receive inside Procyon (ProcyonEX).

A few times a second this takes the radio audio that came in since last time
(from the engine's recording), runs it through the PSK31 receiver, and sorts
the characters into lines and bubbles for the PSK31 screen:

    a line     one audio frequency: a station, or two stations in a QSO taking turns
    a bubble   one turn: from when a station starts sending until it stops

A fade of a few seconds loses the signal, and it comes back as a new one; the
text goes on in the same bubble unless it reads like the other station's turn.

What you send (tx.py) is put on its line as a bubble too (Lines.say). This module
never plays audio and never keys the radio.

Messages to the page go out as {"type": "psk", "m": {...}}:
    hello                    what's being listened to, audio status
    line   {line: {...}}     a line that changed, with its newest bubbles
    gone   {id}              a line to take away
    wf     {v: "..."}        one waterfall row (LOW..HIGH), base64, a byte per bin
"""
import asyncio
import base64
import collections
import logging
import re
import time

import numpy as np

from . import pskdec, pskenc, varicode

FS = pskdec.FS
LOW, HIGH = pskdec.LOW, pskdec.HIGH
STEP_SEC = 0.25                          # how often new audio is decoded
SAME_HZ = 12                             # a new signal this close to a line belongs to it
SAME_SEC = 600                           # ... if that line had text this recently
JOIN_SEC, JOIN_HZ = 8, 4                 # a signal back this soon, this close: the same turn after a fade
BUSY_SEC = 3                             # text this recent = coming in now
GONE_SEC = 900                           # a line with no text for this long leaves the screen
MAX_LINES, MAX_BUBBLES = 60, 40
MIN_TEXT = 4                             # characters before a line without a callsign is shown
NEWEST = 3                               # bubbles sent along when a line changes
WF_BINS, WF_N, WF_ROW_SEC = 900, 4096, 0.125
WF_FLOOR_DB, WF_RANGE_DB = 2, 26
QUIET_DB, QUIET_SEC = -65, 5             # audio below this (dB of full scale) = nothing coming in

# Where PSK31 is found, by band (Hz). 40 m differs: 7.040 in Region 1, 7.070 elsewhere.
DIALS = {"160m": 1_838_000, "80m": 3_580_000, "40m": 7_070_000, "30m": 10_142_000, "20m": 14_070_000,
         "17m": 18_100_000, "15m": 21_070_000, "12m": 24_920_000, "10m": 28_120_000, "6m": 50_290_000,
         "2m": 144_144_000}


def dials(region=None):
    return {**DIALS, "40m": 7_040_000} if region == 1 else dict(DIALS)


BITS = [len(varicode.ENCODE[chr(i)]) + 2 for i in range(128)]     # for the screen: how long each character takes

CALL = r"(?:[A-Z0-9]{1,4}/)?(?:[A-Z]{1,2}[0-9]{1,2}|[0-9][A-Z]{1,2}[0-9])[A-Z0-9]{0,3}[A-Z](?:/[A-Z0-9]{1,4})?"
DE_RE = re.compile(r"(?<![A-Z0-9/])DE\s")
TO_RE = re.compile(rf"(?<![A-Z0-9/])({CALL})\s+DE\s")
ONE_RE = re.compile(rf"(?<![A-Z0-9/])({CALL})(?=[^A-Z0-9/]|$)")
CQ_RE = re.compile(r"(?<![A-Z0-9])CQ(?![A-Z0-9])")
NOT_A_CQ = re.compile(r"(?<![A-Z0-9])(?:UR|YOUR|THE|MY|FOR|FER|HIS|A)\s+$")   # "tnx for the CQ"
RST_RE = re.compile(r"(?<![A-Z0-9.])5[1-9N][9N](?![A-Z0-9.])")
OVER_WORDS = {"PSE", "K", "KN", "SK", "BK", "AR"}
OVER_RE = re.compile(r"(?:\b(?:P?SE\s+)?K|\b[KS]K|\bKN|\bBTU|\bBK)\W*$")      # "over to you" / "the end"

log = logging.getLogger("procyon.psk")


def clean(raw):
    """What was typed -> what to show: backspaces done, line ends as \\n, other control characters dropped."""
    out = []
    for c in raw:
        if c == "\b":
            if out:
                out.pop()
        elif c in "\r\n":
            if c == "\n" and out and out[-1] == "\r":
                out[-1] = "\n"
            else:
                out.append(c)
        elif c == "\t":
            out.append(" ")
        elif c >= " " and c != "\x7f":
            out.append(c)
    text = "".join(out).replace("\r", "\n")
    return re.sub(r" *\n *(?:\n *)+", "\n\n", text).strip()


def _without_de(t, known, heard, over, said):
    """(from, to) of a turn with no "de" in it, as contest stations often send:
    "CQ CQ WW5L WW5L Test", "KE8JVX KE8JVX", "WF4RC 599 LA NR 3028 WW5L"."""
    words = [w.strip(".,;:!-=") for w in t.split()]
    words = [w for w in words if len(w) > 1 or w == "K"]                 # (stray letters: a signal's first moment)

    def good(w):                         # (DE8XYM: a "de N8XYM" that lost letters; nobody sends with such a call)
        return bool(re.fullmatch(CALL, w)) and not re.match(r"DE\d", w) and known(w)
    call = [good(w) for w in words]
    cqs = set()
    for m in CQ_RE.finditer(t):          # the calls after "CQ", or after "CQ contest name"
        other, got = 0, False
        for w in [] if NOT_A_CQ.search(t[:m.start()]) else re.finditer(r"\S+", t[m.end():]):
            c = w.group().strip(".,;:!-=")
            if good(c):
                got = True
                if m.end() + w.end() < len(t) or said(c) > 1 or c in heard:
                    cqs.add(c)
            elif got:
                break
            elif c != "CQ":
                other += 1
                if other > 3:
                    break
    if cqs:
        return max(sorted(cqs), key=said), ""
    if not over or not any(call):        # the rest can't be told before the turn is over: "W1AW W1AW" + "de K1ABC"?
        return "", ""
    c = max((w for w, ok in zip(words, call) if ok), key=lambda c: (sum(w in c for w in words), said(c)))
    parts = [w for w in words if w not in OVER_WORDS]
    if len(parts) > 1 and all(w in c for w in parts):
        return c, ""                     # nothing but one call, over and over: whoever answers a CQ
    while words and words[-1] in OVER_WORDS:
        words.pop()
    first, last = words[0], words[-1]
    if call[0] and call[len(words) - 1] and first != last and last in heard and RST_RE.search(t):
        return last, first               # a contest report
    return "", ""


def calls(text, known=lambda call: True, heard=(), over=False):
    """(from, to) of one turn, by its "W1AW de K1ABC". The call said to be sending
    most often wins (one letter can come in wrong). A call said once, at the very
    end, may be missing letters (still coming in, or faded out), so it only counts
    if it was `heard` before. `over`: the turn has ended."""
    t = " ".join(text.upper().split())

    def said(c):
        return len(re.findall(rf"(?<![A-Z0-9/]){re.escape(c)}(?![A-Z0-9/])", t))
    if not DE_RE.search(t):
        return _without_de(t, known, heard, over, said)
    sends = {}
    for de in DE_RE.finditer(t):         # the calls right after "de"; the first may be garbled
        for i, word in enumerate(re.finditer(r"\S+", t[de.end():])):
            m = ONE_RE.search(t, de.end() + word.start(), de.end() + word.end())
            if m and known(m.group(1)):
                sends.setdefault(m.group(1), m)
            elif i:
                break
    sends = {c: m for c, m in sends.items() if m.end() < len(t) or said(c) > 1 or c in heard}
    frm = max(sends, key=said) if sends else ""
    to = collections.Counter(c for c in TO_RE.findall(t) if c != frm and known(c))
    return frm, (max(to, key=to.get) if to else "")


class Piece:
    """One signal from the receiver, start to end."""

    def __init__(self, n, t):
        self.n, self.t, self.last, self.raw, self.live = n, t, t, "", True
        self.goes_on = False             # it may continue the piece before it (a fade)
        self.mine = False                # sent by us


class Line:
    def __init__(self, n, hz):
        self.id, self.hz, self.snr = n, hz, None
        self.pieces = []
        self.last = 0.0
        self.shown = False
        self.sent = None

    def bubbles(self, known):
        """The turns: pieces, joined over fades."""
        groups, heard = [], set()
        for p in self.pieces:
            if p.goes_on and groups:
                g = groups[-1]
                before = calls(clean("".join(q.raw for q in g)), known)[0]
                now = calls(clean(p.raw), known)[0]
                if not (before and now and before != now):
                    g.append(p)
                    continue
            groups.append([p])
        out = []
        for g in groups:
            # a space where a fade took something away
            text = clean(" ".join(p.raw for p in g))
            if not text:
                continue
            live = g[-1].live
            if g[0].mine:
                out.append({"id": g[0].n, "t": int(g[0].t * 1000), "from": "", "to": "", "text": text,
                            "live": live, "cq": False, "mine": True})
                continue
            frm, to = calls(text, known, heard, over=not live)
            heard.add(frm)
            out.append({"id": g[0].n, "t": int(g[0].t * 1000), "from": frm, "to": to, "text": text,
                        "live": live, "cq": bool(CQ_RE.search(text.upper()))})
        return out


class Lines:
    """Characters from the receiver -> lines. `known(call)`: does its prefix belong to a country?"""

    def __init__(self, known=lambda call: True):
        self.known = known
        self.lines = {}
        self.by_signal = {}              # receiver's signal number -> (line, piece)
        self.n = 0

    def _next(self):
        self.n += 1
        return self.n

    def add(self, c, now):
        """One batch of characters {"id", "hz", "ch", "snr"} -> the line it went to."""
        if c["id"] in self.by_signal:
            line, piece = self.by_signal[c["id"]]
        else:
            near = [x for x in self.lines.values() if abs(x.hz - c["hz"]) <= SAME_HZ and now - x.last <= SAME_SEC
                    and not (x.pieces and x.pieces[-1].live and x.pieces[-1].mine)]
            # (its last signal may still count as live: lost and found again in the same
            # moment. The receiver never follows two signals this close together.)
            line = min(near, key=lambda x: abs(x.hz - c["hz"]), default=None)
            if line is None:
                line = Line(self._next(), c["hz"])
                self.lines[line.id] = line
            piece = Piece(self._next(), now)
            if line.pieces:
                prev = line.pieces[-1]
                text = " ".join(clean(prev.raw).upper().split())
                piece.goes_on = (now - prev.last <= JOIN_SEC and abs(line.hz - c["hz"]) <= JOIN_HZ and not prev.mine
                                 and not OVER_RE.search(text))
            line.pieces.append(piece)
            del line.pieces[:-3 * MAX_BUBBLES]
            self.by_signal[c["id"]] = (line, piece)
        piece.raw += c["ch"]
        piece.last = line.last = now
        line.hz = c["hz"]
        if c["snr"] is not None:
            line.snr = c["snr"]
        return line

    def _near(self, hz, now):
        near = [x for x in self.lines.values() if abs(x.hz - hz) <= SAME_HZ and now - x.last <= SAME_SEC]
        return min(near, key=lambda x: abs(x.hz - hz), default=None)

    def say(self, text, hz, now):
        """What we're sending -> (its line, its piece)."""
        line = self._near(hz, now)
        if line is None:
            line = Line(self._next(), float(hz))
            self.lines[line.id] = line
        piece = Piece(self._next(), now)
        piece.mine, piece.raw = True, text
        line.pieces.append(piece)
        line.last = now
        return line, piece

    def ended(self, still):
        """Signals the receiver no longer follows -> their lines."""
        out = []
        for i in [i for i in self.by_signal if i not in still]:
            line, piece = self.by_signal.pop(i)
            piece.live = False
            out.append(line)
        return out

    def old(self, now):
        """Take away lines nothing was heard on for a long time -> their numbers."""
        idle = sorted((x for x in self.lines.values() if not x.pieces[-1].live), key=lambda x: x.last)
        gone = [x for x in idle if now - x.last > GONE_SEC]
        gone += [x for x in idle if x not in gone][:max(0, len(self.lines) - len(gone) - MAX_LINES)]
        for x in gone:
            del self.lines[x.id]
        return [x.id for x in gone if x.shown]

    def moved(self, by):
        """The radio's dial moved: the same stations are now `by` Hz higher in the audio."""
        for x in self.lines.values():
            x.hz = round(x.hz + by, 1)

    def view(self, line, now, newest=NEWEST):
        """A line for the page, or None while there's nothing worth showing."""
        b = line.bubbles(self.known)
        if not b:
            return None
        theirs = [x for x in b if not x.get("mine")]
        call = theirs[-1]["from"] if theirs else ""
        if theirs and not call and not theirs[-1]["cq"]:     # most likely the same QSO going on (a CQ is someone new)
            call = next((x["from"] for x in reversed(b) if x["from"]), "")
        if not line.shown and len(theirs) == len(b) and not call and not b[-1]["cq"] and sum(len(x["text"].replace(" ", "")) for x in b) < MIN_TEXT:
            return None
        line.shown = True
        return {"id": line.id, "hz": round(line.hz), "snr": line.snr, "call": call, "cq": b[-1]["cq"],
                "busy": now - line.last <= BUSY_SEC and line.pieces[-1].live and not line.pieces[-1].mine,
                "last": int(line.last * 1000), "bubbles": b[-newest:]}


class PskRx:
    """One PSK31 listening session. The engine starts it when PSK31 is picked and
    stops it when the user picks another mode.

    since(i): (radio audio from sample number i on (int16), the next sample number)
    total(): how many samples have come in so far
    status(): (audio device name, audio error text)
    send(obj): coroutine that sends obj to every open page
    info(call): {"country", "km", ...}; known(call): is it a real prefix?
    """

    def __init__(self, since, total, status, send, info=lambda call: {}, known=lambda call: True, dial=lambda: 0):
        self.since, self.total, self.status, self.send = since, total, status, send
        self.info, self.dial = info, dial
        self.band = pskdec.Band()
        self.lines = Lines(known)
        self.quiet = False
        self.me = {}
        self.tasks = []
        self.pos = None                  # next sample number to decode
        self.dial_hz = dial()
        self.tx = None                   # for the screen: what Send goes out through (None = can't send)
        self.keyed = lambda: False       # are we transmitting?

    # ---------------------------------------------------------------- plumbing
    def start(self):
        self.tasks = [asyncio.create_task(self._decode_loop()), asyncio.create_task(self._wf_loop())]
        log.info("PSK31 listening started")

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []
        log.info("PSK31 listening stopped")

    async def _out(self, m):
        await self.send({"type": "psk", "m": m})

    def hello(self):
        device, error = self.status()
        return {"type": "hello", "tx": self.tx, "bits": BITS, "lead": pskenc.LEAD, "baud": pskenc.BAUD, "me": self.me, "device": device or "the radio's audio",
                "low": LOW, "high": HIGH, "error": error or None, "quiet": self.quiet}

    def _view(self, line, now, newest=NEWEST):
        v = self.lines.view(line, now, newest)
        if v and v["call"]:
            v["info"] = self.info(v["call"])
        return v

    def welcome(self):
        now = time.time()
        views = [self._view(x, now, MAX_BUBBLES) for x in self.lines.lines.values()]
        return {"type": "psk", "m": self.hello(), "history": [v for v in views if v]}

    async def new_band(self):
        """Other stations now: start with an empty screen."""
        self.band = pskdec.Band()
        self.lines = Lines(self.lines.known)
        self.dial_hz = self.dial()
        await self._out({"type": "clear"})

    # ---------------------------------------------------------------- decoding
    async def _decode_loop(self):
        while True:
            try:
                await asyncio.sleep(STEP_SEC)
                await self._step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep listening whatever one step does
                log.exception("PSK31 decode")
                await asyncio.sleep(1)

    async def _step(self, now=None):
        if self.pos is None:
            self.pos = self.total()      # start with what comes in from now on
            return
        audio, self.pos = self.since(self.pos)
        if audio is None or not len(audio):
            return
        if self.keyed():                 # only our own signal, leaking through
            if self.lines.by_signal:
                await self._send_changed({x.id: x for x in self.lines.ended(())}, time.time() if now is None else now)
            if self.band.t:
                self.band = pskdec.Band()
            return
        moved, self.dial_hz = self.dial_hz - self.dial(), self.dial()
        if moved:                        # tuned by hand on the same band
            self.band = pskdec.Band()
            self.lines.moved(moved)
        band, lines = self.band, self.lines
        chars = await asyncio.to_thread(band.feed, audio.astype(float))
        if band is not self.band:
            return                       # another band meanwhile
        now = time.time() if now is None else now
        changed = {}
        for c in chars:
            x = lines.add(c, now)
            changed[x.id] = x
        for x in lines.ended(set(band.tracks)):
            changed[x.id] = x
            b = x.bubbles(lines.known)
            if x.shown and b:
                log.info("PSK31 %4.0f Hz %s dB  %s: %s", x.hz, x.snr, b[-1]["from"] or "?", b[-1]["text"].replace("\n", " / "))
        for x in lines.lines.values():   # the caterpillar stops when the text does
            if x.sent and x.sent["busy"] and now - x.last > BUSY_SEC:
                changed[x.id] = x
        if moved:
            changed.update(lines.lines)
        await self._send_changed(changed, now)
        for i in lines.old(now):
            await self._out({"type": "gone", "id": i})

    async def _send_changed(self, changed, now):
        for x in changed.values():
            v = self._view(x, now)
            if v and v != x.sent:
                x.sent = v
                await self._out({"type": "line", "line": v})

    async def say(self, text, hz):
        """Show what we're sending -> (line, piece)."""
        now = time.time()
        line, piece = self.lines.say(text, hz, now)
        await self._send_changed({line.id: line}, now)
        return line, piece

    async def more(self, line, piece, text):
        """Sending as it's typed: another word has gone."""
        if piece.live:
            piece.raw, line.last = text, time.time()
            await self._send_changed({line.id: line}, line.last)

    async def said(self, line, piece, text):
        """It's over; text = what really went out."""
        piece.live, piece.raw, line.last = False, text, time.time()
        if not text and piece in line.pieces:
            line.pieces.remove(piece)
        if line.pieces:
            await self._send_changed({line.id: line}, line.last)
        elif self.lines.lines.pop(line.id, None):
            await self._out({"type": "gone", "id": line.id})

    # ------------------------------------------------- waterfall + input level
    async def _wf_loop(self):
        hz = np.fft.rfftfreq(WF_N, 1 / FS)
        win = np.hanning(WF_N)
        idx = np.searchsorted(hz, np.linspace(LOW, HIGH, WF_BINS + 1))
        low_since, n = None, 0
        due = time.monotonic()
        while True:
            due = max(due + WF_ROW_SEC, time.monotonic())
            await asyncio.sleep(due - time.monotonic())
            t = self.total()
            if t < WF_N:
                continue
            x, _ = self.since(t - WF_N)
            if x is None or len(x) < WF_N:
                continue
            x = x[-WF_N:].astype(float)
            p = np.abs(np.fft.rfft(x * win)) ** 2
            db = 10 * np.log10(np.array([p[a:max(b, a + 1)].mean() for a, b in zip(idx[:-1], idx[1:])]) + 1e-9)
            v = np.clip((db - np.percentile(db, 40) - WF_FLOOR_DB) / WF_RANGE_DB, 0, 1)
            await self._out({"type": "wf", "v": base64.b64encode((v * 255).astype(np.uint8).tobytes()).decode()})
            n += 1
            if n % round(1 / WF_ROW_SEC):
                continue
            lvl = 20 * np.log10(max(np.sqrt(np.mean(x * x)), 1e-3) / 32768)
            if self.keyed():             # the radio mutes itself while we transmit
                low_since = None
                continue
            low = lvl < (QUIET_DB + (5 if self.quiet else 0))
            low_since = (low_since or time.time()) if low else None
            quiet = low_since is not None and time.time() - low_since >= QUIET_SEC
            if quiet != self.quiet:
                self.quiet = quiet
                await self._out(self.hello())
