"""PSK31 "send as I type" (ProcyonEX): text that is still being written while it goes out.

A word at a time leaves the typing box when its turn comes, so everything still
in the box can be changed. A word without a space after it waits a moment: it
may not be finished. With nothing to send the signal idles (a PSK31 signal with
no letters in it), and it ends by itself after IDLE_SEC of that.
"""
import collections
import re
import threading
import time

import numpy as np

from . import pskenc, varicode

HOLD_SEC = 2.0                           # a last word without a space goes out when left alone this long
IDLE_SEC = 10.0                          # nothing to send for this long: stop
WORD_RE = re.compile(r"\s*\S+\s")


class Live:
    """The text and its signal. typed() comes from the screen, read() from the
    sound card's side (on some systems another thread)."""

    def __init__(self, hz, text="", plain=str, max_sec=300):
        self.hz, self.plain, self.max_sec = hz, plain, max_sec
        self.k = 0                       # words gone out of the box
        self.rest, self.done = text, False
        self.typed_at = time.monotonic()
        self.why = None                  # "idle" / "limit": ended by itself
        self.on_word = self.on_idle = lambda *a: None
        self.lock = threading.Lock()
        self.chars = []                  # (character as shown, symbols until it was out)
        self.fs = None

    # ------------------------------------------------------------- the text
    def typed(self, k, rest, done):
        """What's in the box now. k: how many words the screen has seen leave; if one
        just left, this is out of date and the screen sends it again."""
        with self.lock:
            if k != self.k or self.done:
                return False
            if rest != self.rest:
                self.rest, self.typed_at, self.idle = rest, time.monotonic(), 0
            self.done = bool(done)
            return True

    def _next(self):
        """The next word's length in `rest` (0 = nothing to send yet)."""
        m = WORD_RE.match(self.rest)
        if m:
            return m.end()
        if self.rest.strip() and (self.done or time.monotonic() - self.typed_at >= HOLD_SEC):
            return len(self.rest)
        return 0

    def ready(self):
        with self.lock:
            return self._next() > 0

    def quiet_sec(self):
        return time.monotonic() - self.typed_at

    def text(self, sec=None):
        """What has gone out (`sec` seconds into the signal)."""
        return "".join(c for c, n in self.chars if sec is None or (n + 0.5) / pskenc.BAUD <= sec).strip()

    # ----------------------------------------------------------- the signal
    idle = 0                             # symbols since the last letter

    def open(self, fs):
        self.fs, self.n = fs, round(fs * pskenc.SYMLEN / pskenc.FS)
        self.mix = 0.5 - 0.5 * np.cos(np.pi * (np.arange(self.n) + 0.5) / self.n)
        self.bits = collections.deque("0" * pskenc.LEAD + varicode.encode("\r\n"))
        self.symbols, self.level, self.t = 0, 1.0, 0
        self.closing = self.ended = False
        self.buf = self._tone(self.mix)
        return self

    def _tone(self, env):
        x = env * np.cos(2 * np.pi * self.hz * np.arange(self.t, self.t + len(env)) / self.fs)
        self.t += len(env)
        return x

    def _more_bits(self):
        """-> False when the signal is over."""
        if self.closing:
            return False
        if self.symbols / pskenc.BAUD >= self.max_sec:
            self.why = "limit"
        n = 0 if self.why else self._next()
        if n:
            raw, self.rest = self.rest[:n], self.rest[n:]
            self.k += 1
            self.idle = 0
            at = self.symbols
            for c in self.plain(raw if self.chars else raw.lstrip()):
                code = varicode.encode("\r\n" if c == "\n" else c)
                self.bits.extend(code)
                at += len(code)
                self.chars.append((c, at))
            self.on_word(self.k, raw)
            if self.bits:
                return True
        finished = self.done and not self.rest.strip()
        if not finished and not self.why and self.idle >= IDLE_SEC * pskenc.BAUD:
            self.why = "idle"
        if finished or self.why:
            self.closing = True
            self.bits.extend(varicode.encode("\r\n") + "00" + "1" * pskenc.LEAD)
            return True
        if not self.idle:
            self.on_idle()
        self.idle += 1
        self.bits.append("0")
        return True

    def read(self, count):
        """The next `count` samples; fewer at the end, none after it."""
        with self.lock:
            parts, have = [self.buf], len(self.buf)
            while have < count and not self.ended:
                if not self.bits and not self._more_bits():
                    parts.append(self._tone(self.level * self.mix[::-1]))
                    self.ended = True
                else:
                    to = self.level if self.bits.popleft() == "1" else -self.level
                    parts.append(self._tone(self.level * (1 - self.mix) + to * self.mix))
                    self.level = to
                    self.symbols += 1
                have += len(parts[-1])
            x = np.concatenate(parts)
            self.buf = x[count:]
            return x[:count]
