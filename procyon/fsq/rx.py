"""FSQ receive inside Procyon - LISTEN ONLY (ProcyonEX).

FSQ has no time slots: characters come in one by one as they're sent. A
few times a second this takes the radio audio that came in since last time
(from the engine's recording), runs it through the FSQ receiver and groups
the characters into messages for the FSQ screen:

    a message starts with  "  \\n" + call + ":"  (and in directed mode the
    call's CRC-8 as 2 hex digits right after the colon, e.g. "w4zsc:15")
    and ends with  "  \\b  "  (directed) or  "\\n "  (plain), or when the
    signal stops.

It never plays audio and never keys the radio.

Messages to the page go out as {"type": "fsq", "m": {...}}:
    hello                          receive frequency, squelch, audio status
    level       {snr}              signal level for the squelch meter (twice a second)
    part / msg  {id, from, to, text, snr, freq, baud, t}   arriving / complete

Every FSQ speed is read at once (fsqdec.MultiDemod), like fldigi.
    wf          {v: [...]}         one waterfall row (LOW..HIGH)
"""
import asyncio
import collections
import logging
import os
import re
import time
import wave

import numpy as np

from . import fsqdec, fsqenc

FS = fsqenc.FS
STEP_SEC = 0.25                          # how often new audio is decoded
SPAN_HZ = 350                            # the waterfall shows the receive frequency +- this
WF_BINS = 240
WF_N = 4096
WF_FLOOR_DB = 3
WF_RANGE_DB = 15
WF_ROW_SEC = 0.125
QUIET_DB = -65                           # audio below this (dB of full scale) = nothing coming in
QUIET_SEC = 5
HISTORY = 300
RX_LO, RX_HI = 600, 2600                 # where the receive frequency may go
SQUELCH_MIN, SQUELCH_MAX = -20, 10      # the squelch slider's range (dB SNR); None = off
RECORD_SEC = 600                         # one recording file per 10 minutes
MIN_TEXT = 3                             # shorter scraps with no caller are noise, not shown

CALL_RE = re.compile(r"^([a-z0-9]{0,3}/)?[a-z0-9]{1,3}[0-9][a-z0-9]{0,4}(/[a-z0-9]{1,4})?$", re.I)
HEADER_RE = re.compile(r"^([a-z0-9/]{3,20}):", re.I)
GROUPS = ("allcall", "cqcqcq")

log = logging.getLogger("procyon.fsq")


def is_call(w):
    return bool(CALL_RE.match(w)) and sum(c.isalpha() for c in w) >= 1


crc8 = fsqenc.crc8


HEX2_RE = re.compile(r"^[0-9a-f]{2}")
CALL_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"


def repair_call(frag, check, known=()):
    """A sender's call damaged at its start (its first characters lost or
    misread when the signal began), put right with the help of its check:
    the call heard before (`known`) whose end matches and whose CRC is
    `check`, else the only valid call one first character away (put back
    or swapped) whose CRC is `check`. None if there's no single answer."""
    frag = frag.lower()
    hits = {k for k in known if crc8(k) == check and len(frag) >= 3
            and (k.endswith(frag) or (len(frag) > 3 and k.endswith(frag[1:])))}
    if len(hits) == 1:
        return hits.pop()
    cands = {c + frag for c in CALL_CHARS} | {c + frag[1:] for c in CALL_CHARS}
    hits = {k for k in cands if is_call(k) and crc8(k) == check}
    return hits.pop() if len(hits) == 1 else None


def split_message(raw, known=(), info=None):
    """Raw characters of one message -> (from, to, text).

        "kr1ttr:a7 w1aw? "  -> ("KR1TTR", "W1AW", "w1aw? ")   (text keeps the call it's for)

    In directed mode (the message ends with "  \\b  ") the call is always
    followed by its CRC, so a call whose CRC doesn't match was damaged: it's
    repaired with repair_call() when that gives one answer, and info["repaired"]
    is set. `known`: calls heard before (lower case)."""
    directed = "\b" in raw
    s = raw.replace("\b", "").strip(" \n")
    frm = to = ""
    m = HEADER_RE.match(s) or (re.search(r"([a-z0-9/]{2,20}):", s[:30], re.I) if directed else None)
    if m:
        call, rest = m.group(1).lower(), s[m.end():]
        has_check = bool(HEX2_RE.match(rest.lower()))
        if is_call(call) and has_check and rest[:2].lower() == crc8(call):
            frm, s = call.upper(), rest[2:]          # directed mode: the call and its check
        elif directed and has_check and repair_call(call, rest[:2].lower(), known):
            frm, s = repair_call(call, rest[:2].lower(), known).upper(), rest[2:]
            if info is not None:
                info["repaired"] = True
        elif is_call(call):
            frm, s = call.upper(), rest              # chat mode: no check after the call
    s = " ".join(s.split())
    first = re.match(r"^([a-z0-9/]+)", s, re.I)
    if first:
        w = first.group(1)
        if w.lower() in GROUPS:
            to = w.upper()
        elif is_call(w):
            to = w.upper()
    return frm, to, s


class Assembler:
    """Characters -> messages."""

    def __init__(self):
        self.raw = ""
        self.snr, self.freq, self.t, self.baud = [], None, None, None
        self.n = 0                       # message ids
        self.known = set()               # calls heard (lower case): for repairing damaged ones
        self.id = None

    def _start(self):
        self.n += 1
        self.id, self.raw, self.snr, self.t = self.n, "", [], time.time()

    def add(self, c):
        """One character from the receiver -> [('part'|'msg', message), ...]"""
        out = []
        if self.id is None:
            if c["ch"] in " \n\b":
                return out               # nothing worth showing yet
            self._start()
        self.raw += c["ch"]
        if c["snr"] is not None:
            self.snr.append(c["snr"])
        if c["hz"] is not None:
            self.freq = c["hz"]
        self.baud = c.get("baud")
        tail = self.raw[-6:]
        if self.raw.rstrip(" ").endswith("  \b") or tail.endswith("\n "):
            out += self.close()
        elif self.raw.endswith(" \n") and self.raw.strip(" \n"):
            # the start of a new message: whatever came before it is done
            before = self.raw[:-2]
            self.raw = before
            out += self.close()
        else:
            out.append(("part", self._msg()))
        return out

    def close(self):
        """The message is over (its end mark, or the signal stopped)."""
        if self.id is None:
            return []
        m = self._msg()
        self.id = None
        if not m["from"] and len(m["text"]) < MIN_TEXT:
            return [("drop", m)]         # a scrap of noise: the screen removes it if it showed it
        return [("msg", m)]

    def _msg(self):
        info = {}
        frm, to, text = split_message(self.raw, self.known, info)
        if frm:
            self.known.add(frm.lower())
        snr = round(float(np.median(self.snr))) if self.snr else None
        return {"id": self.id, "from": frm, "to": to, "text": text, "snr": snr,
                "freq": self.freq, "baud": self.baud, "t": int(self.t * 1000),
                "repaired": bool(info.get("repaired")), "sounding": bool(frm) and not text}


class FsqRx:
    """One FSQ listening session. The engine starts it when FSQ is picked and
    stops it when the user picks another mode.

    since(i): (radio audio from sample number i on (int16), the next sample number)
    total(): how many samples have come in so far
    status(): (audio device name, audio error text)
    send(obj): coroutine that sends obj to every open page
    """

    def __init__(self, since, total, status, send, center=fsqenc.CENTER, squelch=None):
        self.since, self.total, self.status, self.send = since, total, status, send
        self.center = int(center)
        self.squelch = squelch           # dB: characters heard at a lower signal level aren't shown (None = off)
        self._steps = 0
        self.demod = fsqdec.MultiDemod(self.center)
        self.asm = Assembler()
        self.history = collections.deque(maxlen=HISTORY)
        self.since_ms = int(time.time() * 1000)
        self.quiet, self.level = False, None
        self.me = {}
        self.tasks = []
        self.pos = None                  # next sample number to decode
        # Recording what FSQ hears (PROCYON_FSQ_RECORD=1, for tuning the receiver
        # on real band audio): WAV files of RECORD_SEC each in record_dir.
        self.record_dir = None
        self.dial = lambda: 0            # the radio's dial frequency, for the file names (set by the engine)
        self._wav, self._wav_t = None, 0.0

    # ---------------------------------------------------------------- plumbing
    def start(self):
        self.tasks = [asyncio.create_task(self._decode_loop()), asyncio.create_task(self._wf_loop())]
        log.info("FSQ listening started (%d Hz, all speeds)", self.center)

    def _record(self, audio):
        if not self.record_dir:
            return
        try:
            if self._wav is None or time.time() - self._wav_t >= RECORD_SEC:
                self._close_wav()
                os.makedirs(self.record_dir, exist_ok=True)
                name = time.strftime("fsq-%Y%m%d-%H%M%SZ", time.gmtime()) + f"-{self.dial() / 1e3:.1f}kHz.wav"
                self._wav = wave.open(os.path.join(self.record_dir, name), "wb")
                self._wav.setnchannels(1)
                self._wav.setsampwidth(2)
                self._wav.setframerate(FS)
                self._wav_t = time.time()
                log.info("FSQ recording to %s", name)
            self._wav.writeframes(np.asarray(audio, dtype=np.int16).tobytes())
        except OSError as e:
            log.warning("FSQ recording stopped: %s", e)
            self.record_dir = None

    def _close_wav(self):
        if self._wav is not None:
            try:
                self._wav.close()
            except OSError:
                pass
            self._wav = None

    async def stop(self):
        self._close_wav()
        for t in self.tasks:
            t.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []
        log.info("FSQ listening stopped")

    async def _out(self, m):
        await self.send({"type": "fsq", "m": m})

    def hello(self):
        device, error = self.status()
        return {"type": "hello", "listen_only": True, "me": self.me, "device": device or "the radio's audio",
                "center": self.center, "squelch": self.squelch, "span": SPAN_HZ,
                "width": round(fsqenc.WIDTH), "search": fsqdec.SEARCH_HZ,
                "error": error or None, "quiet": self.quiet, "level": self.level, "since": self.since_ms}

    def welcome(self):
        return {"type": "fsq", "m": self.hello(), "history": list(self.history)}

    async def _restart_rx(self):
        """New receive frequency: a message half heard is as complete as it gets."""
        self.demod = fsqdec.MultiDemod(self.center)
        await self._emit(self.asm.close())
        await self._out(self.hello())

    async def set_squelch(self, db):
        """The squelch slider: None (off) or a level in dB."""
        self.squelch = None if db is None else float(max(SQUELCH_MIN, min(SQUELCH_MAX, db)))
        log.info("FSQ squelch %s", "off" if self.squelch is None else f"{self.squelch:+.0f} dB")
        await self._out(self.hello())

    async def set_center(self, hz):
        hz = int(max(RX_LO, min(RX_HI, round(float(hz)))))
        if hz != self.center:
            self.center = hz
            log.info("FSQ receive frequency %d Hz", hz)
            await self._restart_rx()

    async def new_band(self):
        self._close_wav()                # a new file, named for the new frequency
        self.demod.reset()
        await self._emit(self.asm.close())

    # ---------------------------------------------------------------- decoding
    async def _decode_loop(self):
        while True:
            try:
                await asyncio.sleep(STEP_SEC)
                await self._step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep listening whatever one step does
                log.exception("FSQ decode")
                await asyncio.sleep(1)

    async def _step(self):
        if self.pos is None:
            self.pos = self.total()      # start with what comes in from now on
            return
        audio, self.pos = self.since(self.pos)
        if audio is None or not len(audio):
            return
        self._record(audio)
        demod = self.demod
        chars = await asyncio.to_thread(demod.feed, audio.astype(float))
        if demod is not self.demod:
            return                       # receive frequency changed meanwhile
        self._steps += 1
        if self._steps % 2 == 0:
            await self._out({"type": "level", "snr": round(demod.level, 1)})
        if self.squelch is not None:
            # below the squelch: as if nothing came (FSQCall's squelch)
            chars = [c for c in chars if c.get("lvl", 99) >= self.squelch]
        out = []
        for c in chars:
            out += self.asm.add(c)
        if demod.picked is None and demod.quiet >= fsqdec.QUIET_SYMBOLS * fsqdec.LOOKS:
            out += self.asm.close()      # the signal stopped: the message is done
        await self._emit(out)

    async def _emit(self, out):
        for kind, m in out:
            m = dict(m, type=kind)
            if kind == "msg":
                self.history.append(m)
                log.info("FSQ %s %s dB %4s Hz %s baud  %s: %s", time.strftime("%H:%M:%S", time.gmtime(m["t"] / 1000)),
                         m["snr"], m["freq"], m["baud"], m["from"] or "?", m["text"])
            await self._out(m)

    # ------------------------------------------------- waterfall + input level
    async def _wf_loop(self):
        hz = np.fft.rfftfreq(WF_N, 1 / FS)
        win = np.hanning(WF_N)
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
            idx = np.searchsorted(hz, np.linspace(self.center - SPAN_HZ, self.center + SPAN_HZ, WF_BINS + 1))
            p = np.abs(np.fft.rfft(x * win)) ** 2
            bins = np.array([p[idx[i]:max(idx[i + 1], idx[i] + 1)].mean() for i in range(WF_BINS)])
            db = 10 * np.log10(bins + 1e-9)
            v = np.clip((db - np.median(db) - WF_FLOOR_DB) / WF_RANGE_DB, 0, 1)
            await self._out({"type": "wf", "v": [round(float(a), 2) for a in v]})
            n += 1
            if n % round(1 / WF_ROW_SEC):
                continue
            lvl = 20 * np.log10(max(np.sqrt(np.mean(x * x)), 1e-3) / 32768)
            self.level = round(lvl)
            low = lvl < (QUIET_DB + (5 if self.quiet else 0))
            low_since = (low_since or time.time()) if low else None
            quiet = low_since is not None and time.time() - low_since >= QUIET_SEC
            if quiet != self.quiet:
                self.quiet = quiet
                await self._out(self.hello())
