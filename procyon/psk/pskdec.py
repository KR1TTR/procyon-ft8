"""PSK31 receiver: every signal in the passband at once.

A short spectrum many times per symbol gives, for each narrow frequency step,
the signal as a filter tuned there would hear it. From one symbol to the next
a PSK31 signal's phase either stays or turns half way round, never anything
in between, and its level dips at the turns. A frequency where both hold is a
signal; it then gets a Track of its own that follows its timing and frequency
and reads the bits. The last few seconds are kept, so a signal's first
characters, heard before it was recognised, are read too.

Other signals can look right for a moment: Olivia's hopping tones, PSK63 (twice
the speed), a bare carrier with a little noise on it. So a signal's text is held
back until it has earned some credit (Track._judge), and then all comes at once.
"""
import numpy as np

from . import varicode
from .pskenc import BAUD, FS, SYMLEN

LOW, HIGH = 300, 3000                    # Hz: where to look for signals
STEPS = 8                                # looks per symbol
HOP = SYMLEN // STEPS
NFFT = SYMLEN * 4                        # 7.8 Hz steps: a quarter turn per symbol from one to the next
WINDOW = 576                             # samples per look (1.5 symbols: narrow enough, little smear between symbols)
MEMORY = 24                              # symbols the averages reach back
FOUND_Q, FOUND_DIP = 0.60, 0.85          # a signal: phase this tidy, and level dipping to this share (stricter missed weak real ones)
FOUND_CHECKS = 3                         # ... at this many checks in a row (a click isn't a signal)
LOST_Q = 0.3                             # a tracked signal this untidy ...
LOST_SYMBOLS = 14                        # ... for this many symbols has ended
LOST_LEVEL = 0.002                       # as has one this far below its usual level (-27 dB)
CHAR_Q = 0.50                            # characters from a patch untidier than this aren't shown
CHECK = 12                               # symbols either side that patch covers: characters come this much later
STEADY, UNSTEADY = 0.88, 0.84            # level from symbol to symbol (1 = no change): PSK31 is above, Olivia and PSK63 below
CARRIER = 16                             # symbols without a turn: longer than any character, so no text
CREDIT_BITS = 2.6                        # noise makes the shortest characters: only longer ones count for a signal
CREDIT_OPEN, CREDIT_MAX = 6.0, 40.0      # credit that shows a signal's text; the most it can save up for a fade
CREDIT_KEEP = 4                          # characters still held when there's no credit
KEEP = 64                                # symbols kept to read a new signal's beginning
APART = 31.0                             # Hz: closer than this is the same signal
# within this many Hz of a stronger signal and weaker than this share of it: only its
# edge (the last one: faint echoes of a very strong signal anywhere in the band)
SKIRTS = ((40, 0.3), (55, 0.04), (130, 0.004), (HIGH, 0.0002))
BETTER = 1.35                            # a place near a tracked signal that fits this much better takes over ...
BETTER_CHECKS = 3                        # ... after this many checks in a row
BETTER_Q, BETTER_DIP = 0.72, 0.78        # ... if it looks like a signal without any doubt
FLOOR_DB = -14.0                         # weakest signal looked at (dB in 2500 Hz)


class Track:
    """One signal: feed it every look, it reads one symbol in STEPS."""

    def __init__(self, k, t):
        self.k, self.next_t = k, t       # frequency step, and the look its next symbol is due at
        self.vdec = varicode.Decoder()
        self.soft = []                   # per symbol: (how tidy the phase was -1..1, weight)
        self.count = 0
        self.pending = []                # (symbol number, character)
        self.avg2 = 0j                   # mean of the squared phase step: its angle is twice the frequency error
        self.bad = 0
        self.usual = 0.0                 # its level while tidy
        self.rival = 0                   # checks in a row that a place close by fitted better
        self.levels = []                 # signal level at the last symbols (dB)
        self.still = 0                   # symbols since the phase last turned
        self.credit, self.open = 0.0, False
        self.held = []                   # characters waiting for enough credit

    def symbol(self, d):
        """One symbol's phase step (complex) -> characters now certain."""
        w = abs(d)
        if w > 0:
            u = d * d / w
            self.avg2 = u if self.avg2 == 0 else self.avg2 + (u - self.avg2) / min(self.count + 1, MEMORY)
        turn = np.angle(self.avg2) / 2
        z = d * np.exp(-1j * turn)
        self.soft.append((np.cos(2 * np.angle(z)) if w > 0 else 0.0, w))
        ch = self.vdec.push(z.real > 0)
        if ch:
            self.pending.append((self.count, ch))
        self.still = self.still + 1 if z.real > 0 else 0
        if self.still == CARRIER:
            self.pending.append((self.count, None))
        self.count += 1
        lately = self._tidy(self.count - CHECK // 2, CHECK // 2)
        if lately > 0.7:
            self.usual += (w - self.usual) / min(self.count, 4 * MEMORY)
        self.bad = self.bad + 1 if lately < LOST_Q or w < LOST_LEVEL * self.usual else 0
        del self.soft[:-4 * CHECK]
        out = []
        while self.pending and self.count - self.pending[0][0] > CHECK:
            n, ch = self.pending.pop(0)
            if ch is None:                    # a bare carrier: whatever comes next has to earn it again
                self.credit, self.open, self.held = 0.0, False, []
                continue
            half = CHECK // 2 + 2             # noise just before or after a signal: untidy on one side
            if self._tidy(n) >= CHAR_Q and min(self._tidy(n - half, half), self._tidy(n + half, half)) >= CHAR_Q - 0.15:
                out += self._judge(n, ch)
        return out, turn

    def _judge(self, n, ch):
        """A character and how it was heard -> the characters that can be shown."""
        steady, bits = self._steady(n), len(varicode.ENCODE[ch])
        if steady >= STEADY:
            self.credit = min(self.credit + bits - CREDIT_BITS, CREDIT_MAX)
        elif steady < UNSTEADY:
            self.credit -= bits
        self.held.append(ch)
        if self.credit <= 0:
            self.credit, self.open = 0.0, False
            self.held = self.held[-CREDIT_KEEP:]
        elif self.credit >= CREDIT_OPEN:
            self.open = True
        if not self.open:
            return []
        out, self.held = self.held, []
        return out

    @property
    def snr(self):
        """Its level when the characters coming out now were sent (it may have stopped since)."""
        return round(self.levels[max(0, len(self.levels) - CHECK - 1)]) if self.levels else None

    def _part(self, n, reach):
        first = self.count - len(self.soft)
        return self.soft[max(0, n - reach - first):max(0, n + reach - first)]

    def _steady(self, n, reach=CHECK):
        """How even the level was around symbol n: 1 = the same all along."""
        w = np.array([w for _, w in self._part(n, reach)])
        return float(np.sqrt(w).mean() ** 2 / w.mean()) if w.sum() else 0.0

    def _tidy(self, n, reach=CHECK):
        part = self._part(n, reach)
        total = sum(w for _, w in part)
        return sum(q * w for q, w in part) / total if total else 0.0


class Band:
    """feed(samples) -> [{"t": seconds, "id": signal number, "hz": Hz, "ch": text, "snr": dB}, ...]

    snr is in 2500 Hz, like FT8's and JS8's.
    """

    def __init__(self, low=LOW, high=HIGH):
        self.k0, self.k1 = int(np.ceil(low * NFFT / FS)), int(high * NFFT / FS)
        self.ks = np.arange(self.k0, self.k1 + 1)
        n = len(self.ks)
        self.win = np.hanning(WINDOW + 2)[1:-1]
        self.buf = np.zeros(0)
        self.t = 0                                      # looks taken
        self.z = np.zeros((KEEP * STEPS, n), complex)   # the last looks (a ring)
        self.power = np.zeros((STEPS, n))               # averages for each of the STEPS places in a symbol
        self.sq = np.zeros((STEPS, n), complex)
        self.mag = np.full((STEPS, n), 1e-30)
        self.seen = np.zeros(n, int)                    # checks in a row that looked like a signal
        self.tracks = {}
        self.last_id = 0

    def signals(self):
        return [{"id": i, "hz": self._hz(tr), "snr": tr.snr} for i, tr in self.tracks.items()]

    def feed(self, x):
        self.buf = np.concatenate([self.buf, np.asarray(x, float)])
        out = []
        while len(self.buf) >= WINDOW:
            out += self._look(np.fft.rfft(self.buf[:WINDOW] * self.win, NFFT)[self.k0:self.k1 + 1])
            self.buf = self.buf[HOP:]
        return out

    # ------------------------------------------------------------------
    def _look(self, z):
        t, ring = self.t, len(self.z)
        # as if every step had its own steady tone to compare with
        z = z * np.exp(-2j * np.pi * ((self.ks * HOP * t) % NFFT) / NFFT)
        d = z * np.conj(self.z[(t - STEPS) % ring]) if t >= STEPS else np.zeros_like(z)
        self.z[t % ring] = z
        p, a = t % STEPS, max(1.0 / MEMORY, 1.0 / (1 + t // STEPS))
        w = np.abs(d)
        self.power[p] += a * (np.abs(z) ** 2 - self.power[p])
        self.sq[p] += a * (d * d / np.maximum(w, 1e-30) - self.sq[p])
        self.mag[p] += a * (w - self.mag[p])
        self.t += 1
        out = []
        for i in list(self.tracks):
            tr = self.tracks[i]
            if t == tr.next_t:
                out += self._follow(i, tr, d[tr.k])
        if p == STEPS - 1 and t >= 16 * STEPS and (t // STEPS) % 4 == 0:
            out += self._search()
        return out

    def _noise(self):
        """Noise power in one step's filter: the quiet part of the band."""
        return float(np.percentile(self.power.mean(axis=0), 30)) / 0.95 + 1e-30

    def _snr(self, k):
        # noise in the filter -> in 2500 Hz: the window's noise bandwidth
        enbw = FS * (self.win ** 2).sum() / self.win.sum() ** 2
        s = max(self.power[:, k].mean() * 1.25 / self._noise() - 1.0, 1e-3)
        return 10 * np.log10(s * enbw / 2500)

    def _hz(self, tr, turn=None):
        turn = np.angle(tr.avg2) / 2 if turn is None else turn
        return round((tr.k + self.k0) * FS / NFFT + turn / (2 * np.pi) * BAUD, 1)

    def _follow(self, i, tr, d):
        chars, turn = tr.symbol(d)
        # timing: lean towards the neighbour look with more signal
        p = tr.next_t % STEPS
        pw = self.power[:, tr.k]
        early, late, now = pw[(p - 1) % STEPS], pw[(p + 1) % STEPS], pw[p]
        tr.next_t += STEPS + (1 if late > now * 1.02 and late > early else -1 if early > now * 1.02 else 0)
        # frequency: past half way to the next step, change over to it
        if abs(turn) > np.pi / 4 * 1.2:
            s = 1 if turn > 0 else -1
            if 0 <= tr.k + s < len(self.ks):
                tr.k += s
                tr.avg2 *= np.exp(-1j * np.pi * s)      # a quarter turn less, squared
        tr.levels = tr.levels[-CHECK:] + [self._snr(tr.k)]
        if tr.bad >= LOST_SYMBOLS:
            del self.tracks[i]
        if not chars:
            return []
        return [{"t": self.t * HOP / FS, "id": i, "hz": self._hz(tr), "ch": "".join(chars), "snr": tr.snr}]

    def _search(self):
        """New signals: tidy phase, dipping level, stronger than what's around."""
        best = self.power.argmax(axis=0)
        cols = np.arange(len(self.ks))
        top = self.power[best, cols]
        q = np.abs(self.sq[best, cols]) / self.mag[best, cols]
        dip = self.power.min(axis=0) / np.maximum(top, 1e-30)
        noise = self._noise()
        fit = q * (1 - dip)
        ok = (q > FOUND_Q) & (dip < FOUND_DIP) & (top > noise * 1.6)
        self.seen = np.where(ok, self.seen + 1, 0)
        step = FS / NFFT
        out = []
        for k in sorted(np.nonzero(self.seen >= FOUND_CHECKS)[0], key=lambda k: -top[k] * fit[k]):
            # the turning-over between messages is two steady lines 31 Hz apart: the
            # signal is in the middle, where the level dips, not on either line
            near = slice(max(0, k - 3), k + 4)
            if fit[k] < (fit * ok * (top > 0.25 * top[k]))[near].max():
                continue
            if self._snr(k) < FLOOR_DB or self._skirt(k, top):
                continue
            close = [(i, tr) for i, tr in self.tracks.items() if abs(tr.k - k) * step < APART]
            sure = q[k] > BETTER_Q and dip[k] < BETTER_DIP
            if any(not sure or abs(tr.k - k) <= 1 or fit[k] < BETTER * fit[tr.k] for _, tr in close):
                for _, tr in close:
                    tr.rival = 0
                continue
            for _, tr in close:
                tr.rival += 1
            if any(tr.rival < BETTER_CHECKS for _, tr in close):
                continue
            for i, _ in close:
                del self.tracks[i]
            self.last_id += 1
            out += self._start(self.last_id, int(k), int(best[k]))
        return out

    def _skirt(self, k, top):
        """Is this only the edge of a stronger signal?"""
        for hz, share in SKIRTS:
            n = int(hz * NFFT / FS)
            if top[k] < share * top[max(0, k - n):k + n + 1].max():
                return True
        return False

    def _start(self, i, k, p):
        """A new signal: read what's kept of it first."""
        ring = len(self.z)
        t0 = max(STEPS, self.t - ring + STEPS)
        t0 += (p - t0) % STEPS
        tr = self.tracks[i] = Track(k, t0)
        tr.avg2 = self.sq[p, k]                          # its frequency is known already
        tr.levels = [self._snr(k)]
        text = []
        while tr.next_t < self.t:
            t = tr.next_t
            chars, _ = tr.symbol(self.z[t % ring, k] * np.conj(self.z[(t - STEPS) % ring, k]))
            tr.avg2 = self.sq[p, k]
            text += chars
            tr.next_t += STEPS
        if not text:
            return []
        return [{"t": self.t * HOP / FS, "id": i, "hz": self._hz(tr), "ch": "".join(text), "snr": tr.snr}]
