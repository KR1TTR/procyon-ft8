"""FSQ receiver: audio -> characters, as it comes in (FSQ has no time slots).

Many times per symbol it takes a spectrum of the newest symbol's worth of
audio (more at the fast speeds: WINDOW) around the receive frequency and
finds the strongest tone. A tone that stays put for a few looks, and is in
a different place than the last one, is the next symbol: the step from the
last tone, in tone places, minus one, is the symbol (IFK+). Varicode turns
symbols into characters.

Like fldigi's FSQ it needs no symbol timing and doesn't care exactly where
the signal sits within the search range, or if it drifts slowly: only the
steps between tones count.
"""
import numpy as np

from . import varicode
from .fsqenc import CENTER, FS, NTONES, SPACING, SYMLEN

SEARCH_HZ = 250                          # look this far either side of the receive frequency (fldigi: 211)
LOOKS = 16                               # spectra per symbol
HITS = 5                                 # ... a tone must stay put this many looks running to count
WINDOW = 4096                            # samples in a spectrum, or a whole symbol if that's longer: the fast
                                         # speeds' short tones stand out of the noise better (fldigi's length)
SMOOTH = 2                               # spectra averaged (looks)
SQUELCH_DB = 10.0                        # strongest bin this far above the band's average = a signal
PACE_SYMBOLS = 6                         # symbols before a receiver's pace counts
RUN_MISS = 1.0                           # an off-beat symbol undoes this many on the beat (finding a signal's start)
PACE_TOL = 0.12                          # ... and how close to its own symbol length it must be
LOSE_TOL = 0.25                          # a picked receiver this far off its pace has lost the signal
LEVEL_DECAY_DB_S = 4.0                   # the squelch's signal level falls this fast after a signal
QUIET_SYMBOLS = 4                        # no signal for this many symbols: the transmission is over
NFFT = 8192                              # 1.46 Hz bins: 6 to a tone step


class Demod:
    """One FSQ receiver at one speed and receive frequency.

    feed(samples) -> [{"t": seconds, "ch": char, "snr": dB, "hz": Hz}, ...]
    t counts from the first sample fed; snr is in 2500 Hz like FT8/JS8's.
    """

    def __init__(self, baud="3", center=CENTER, squelch_db=SQUELCH_DB):
        self.baud, self.center, self.squelch_db = baud, center, squelch_db
        self.symlen = SYMLEN[baud]
        self.hop = self.symlen // LOOKS
        n = self.winlen = max(self.symlen, WINDOW)
        self.win = np.hanning(n)
        hz = np.fft.rfftfreq(NFFT, 1 / FS)
        self.lo = int(np.searchsorted(hz, center - SEARCH_HZ))
        self.hi = int(np.searchsorted(hz, center + SEARCH_HZ))
        self.bin_hz = FS / NFFT
        # tone power in the peak bin -> signal power; noise per bin -> per Hz (Hann window;
        # 1.3 = the peak bin misses some of the tone, measured on test signals)
        # (a window longer than a symbol: the tone only fills its middle part)
        mid = (n - self.symlen) // 2
        sw, sw2 = self.win[mid:n - mid].sum(), (self.win ** 2).sum()
        self.snr_k = 1.3 * 2 * sw2 * (FS / 2) / (sw * sw * 2500)
        self.buf = np.zeros(0)
        self.t = 0                       # samples consumed (start of the next window)
        self.recent = []                 # the last SMOOTH spectra
        self.run_hz, self.run_n, self.run_snr = None, 0, []
        self.last_hz = None              # where the last symbol's tone was
        self.quiet = 0                   # looks in a row without a signal
        self.sym_snr = []                # SNR of symbols since the last character
        self.sym_t = []                  # when the last symbols came (sample numbers): the signal's speed
        self.run_from = None             # first symbol of the current run of (mostly) evenly paced ones
        self.run_score = 0.0             # ... and how convincing that run is
        self.vdec = varicode.Decoder()
        self.level = -99.0               # smoothed signal level (dB SNR in 2500 Hz): the squelch's measure

    def reset(self):
        self.__init__(self.baud, self.center, self.squelch_db)

    def feed(self, x):
        self.buf = np.concatenate([self.buf, np.asarray(x, dtype=float)])
        out = []
        n = self.winlen
        while len(self.buf) >= n:
            out += self._look(self.buf[:n])
            self.buf = self.buf[self.hop:]
            self.t += self.hop
        return out

    def flush(self):
        """End of the audio: a character still waiting is complete."""
        return self._char(self.vdec.flush())

    # ------------------------------------------------------------------
    def _look(self, x):
        p = np.abs(np.fft.rfft(x * self.win, NFFT)) ** 2
        self.recent = (self.recent + [p[self.lo:self.hi]])[-SMOOTH:]
        band = np.mean(self.recent, axis=0)
        k = int(np.argmax(band))
        peak = band[k]
        # noise: the band without the tone (and its neighbours)
        guard = int(SPACING / self.bin_hz) + 1
        rest = np.concatenate([band[:max(0, k - guard)], band[k + guard + 1:]])
        noise = float(np.median(rest)) / np.log(2) if len(rest) else 0.0   # median of noise power = mean * ln 2
        if noise <= 0:
            return []
        # signal level for the squelch and its meter, like FSQCall's: rises at
        # once with a signal, falls slowly after it (so fades don't cut it)
        now = 10 * np.log10(max(peak / noise * self.snr_k, 1e-6))
        self.level = max(now, self.level - LEVEL_DECAY_DB_S * self.hop / FS)
        if 10 * np.log10(peak / noise) < self.squelch_db:
            self.run_hz, self.run_n = None, 0
            self.quiet += 1
            if self.quiet == QUIET_SYMBOLS * LOOKS:
                self.last_hz = None       # transmission over: the next tone starts afresh
                self.sym_t, self.run_from, self.run_score = [], None, 0.0
                return self._char(self.vdec.flush())
            return []
        self.quiet = 0
        # finer peak position (parabola through the top three bins)
        if 0 < k < len(band) - 1:
            a, b, c = band[k - 1], band[k], band[k + 1]
            d = a - 2 * b + c
            k = k + (0.5 * (a - c) / d if d else 0.0)
        hz = (self.lo + k) * self.bin_hz
        snr = 10 * np.log10(max(peak / noise * self.snr_k, 1e-6))
        if self.run_hz is not None and abs(hz - self.run_hz) < SPACING / 3:
            self.run_n += 1
            self.run_snr.append(snr)
        else:
            self.run_hz, self.run_n, self.run_snr = hz, 1, [snr]
        if self.run_n != HITS:
            return []
        if self.last_hz is None:
            self.last_hz = hz             # first tone heard: nothing to step from yet
            return []
        step = int(round((hz - self.last_hz) / SPACING)) % NTONES
        if step == 0:
            return []                     # same tone as before (a wobble, not a new symbol)
        self.last_hz = hz
        # where the signal started: symbols at this speed's pace count for the run, others against it.
        # Noise never gets a run going, and one misread symbol doesn't cost a message its beginning.
        if self.sym_t and 0.8 < (self.t - self.sym_t[-1]) / self.symlen < 1.25:
            self.run_score += 1
        else:
            self.run_score = max(0.0, self.run_score - RUN_MISS)
            if not self.run_score:
                self.run_from = self.t
        self.sym_t = (self.sym_t + [self.t])[-12:]
        self.sym_snr.append(max(self.run_snr))
        return self._char(self.vdec.push(step - 1), hz)

    def _char(self, ch, hz=None):
        if not ch:
            return []
        snr = round(float(np.mean(self.sym_snr))) if self.sym_snr else None
        self.sym_snr = []
        return [{"t": (self.t + self.winlen) / FS, "ch": ch, "snr": snr,
                 "hz": round(hz) if hz is not None else None, "baud": self.baud, "lvl": round(self.level, 1)}]

    def pace(self):
        """How the time between the last symbols compares with this receiver's
        symbol length (1.0 = a signal at this speed), or None if too few yet."""
        if len(self.sym_t) < PACE_SYMBOLS:
            return None
        return float(np.median(np.diff(self.sym_t[-9:]))) / self.symlen


class MultiDemod:
    """FSQ at every speed at once, like fldigi: one receiver per speed, and
    the characters of the one whose symbols come at its own pace.

    A receiver for a slower speed misses symbols of a faster signal, and one
    for a faster speed sees a slower signal's symbols come too seldom, so
    only the right one finds its symbols evenly at its own symbol length. (A
    slow receiver can sometimes catch every 4th symbol of a fast signal at
    its own pace - so of the receivers that fit, the fastest wins.)

    Characters of a receiver wait until it's picked; then the ones since its
    symbols started coming at an even pace come out, so a message's first
    characters aren't lost (and noise heard before it isn't shown).

    feed(samples) -> [{"t", "ch", "snr", "hz", "baud"}, ...]
    """

    def __init__(self, center=CENTER, squelch_db=SQUELCH_DB):
        self.center = center
        self.demods = [Demod(b, center, squelch_db) for b in sorted(SYMLEN, key=lambda b: SYMLEN[b])]
        self.waiting = {d.baud: [] for d in self.demods}   # characters not given out
        self.picked = None
        self.last_t = -1.0               # time of the last character given out

    @property
    def level(self):
        """Signal level for the squelch meter (the 3 baud receiver's: FSQCall's window)."""
        return next(d.level for d in self.demods if d.baud == "3")

    @property
    def quiet(self):
        """Looks in a row without any signal (in the fastest receiver's looks)."""
        return min(d.quiet * d.hop for d in self.demods) // self.demods[0].hop

    def reset(self):
        self.__init__(self.center, self.demods[0].squelch_db)

    def feed(self, x):
        for d in self.demods:
            w = self.waiting[d.baud]
            w += d.feed(x)
            del w[:-200]
        fits = lambda d: d is not None and d.pace() is not None and abs(d.pace() - 1) < PACE_TOL   # noqa: E731
        p = self.picked
        if p is not None and p.pace() is not None and abs(p.pace() - 1) >= LOSE_TOL:
            # its symbols no longer come at its pace: what it hears now is noise
            # or something else, not FSQ - give out nothing more from it
            self.waiting[p.baud].clear()
            self.picked = None
        if not fits(self.picked):
            best = next((d for d in self.demods if fits(d)), None)
            if best is not None:
                self.picked = best
                start = (best.run_from + best.winlen) / FS
                self.last_t = max(self.last_t, start)   # nothing from before its run
        out = []
        if self.picked is not None:
            w = self.waiting[self.picked.baud]
            out = [c for c in w if c["t"] > self.last_t]
            w.clear()
            if self.picked.last_hz is None:
                self.picked = None       # its signal ended
        for d in self.demods:
            if d is not self.picked and d.last_hz is None and d.quiet:
                self.waiting[d.baud].clear()   # its signal ended (or was noise) without being picked
        if out:
            self.last_t = out[-1]["t"]
        return out

    def flush(self):
        if self.picked is None:
            return []
        return [c for c in self.waiting[self.picked.baud] + self.picked.flush() if c["t"] >= self.last_t]
