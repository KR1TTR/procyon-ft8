"""PSK31 test signals. One symbol is 32 ms: the phase turns over for a 0 and
stays for a 1, and the level dips to zero (a cosine shape) at every turn."""
import numpy as np

from . import varicode

FS = 12000
SYMLEN = 384                             # samples: 31.25 baud
BAUD = FS / SYMLEN
LEAD = 32                                # symbols of turning over before the text, and steady after it


def synth(text, hz=1000.0, fs=FS, lead=LEAD, tail=LEAD, pause=0):
    """Audio, peak level 1. pause: symbols of turning over after each character (slow typing)."""
    n = fs * SYMLEN // FS
    bits = "0" * lead + "".join(varicode.encode(ch) + "0" * pause for ch in text) + "0" * 2 + "1" * tail
    level = np.concatenate([[1.0], np.cumprod([1.0 if b == "1" else -1.0 for b in bits])])
    mix = 0.5 - 0.5 * np.cos(np.pi * (np.arange(n) + 0.5) / n)          # from one symbol's level to the next
    env = (level[:-1, None] * (1 - mix) + level[1:, None] * mix).ravel()
    env = np.concatenate([(mix * level[0]), env, level[-1] * mix[::-1]])
    return env * np.cos(2 * np.pi * hz * np.arange(len(env)) / fs)
