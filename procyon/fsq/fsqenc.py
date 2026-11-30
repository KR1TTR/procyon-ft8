"""FSQ signal generator: text -> audio, the way fldigi sends it.

33 tones 8.79 Hz apart (3 bins of a 4096-point FFT at 12 kHz). Each symbol
moves the tone up by symbol + 1 places, wrapping around after 33 (IFK+):
the receiver only needs the step between two tones, so it doesn't matter
exactly where the signal sits, or if it drifts a little.

Procyon receives FSQ only for now; this makes test signals.
"""
import math

import numpy as np

from . import varicode

FS = 12000
NTONES = 33
SPACING = 3 * FS / 4096                  # 8.789 Hz
WIDTH = NTONES * SPACING                 # 290 Hz
CENTER = 1500                            # FSQ's usual audio frequency (fldigi's default)

# FSQ's speeds as everyone names them -> samples per symbol (fldigi's figures;
# the real rates are a little under the names: 1.46, 1.95, 2.93, 3.91, 5.86 baud)
SYMLEN = {"1.5": 8192, "2": 6144, "3": 4096, "4.5": 3072, "6": 2048}
BAUDS = list(SYMLEN)

BOL = " \n"                              # starts a message (after a space)
EOL = "\n "                              # ends a plain message
EOT = "  \b  "                           # ends a directed one


def base_hz(center=CENTER):
    """Frequency of tone 0 for a signal centred near `center` (fldigi's rule)."""
    b = math.ceil((center - WIDTH / 2) * 4096 / FS)
    return (b - b % 3) * FS / 4096


def tones(symbols, start=0):
    """Symbols -> tone numbers 0..32 (IFK+)."""
    out, t = [], start
    for s in symbols:
        t = (t + s + 1) % NTONES
        out.append(t)
    return out


def crc8(text):
    """FSQ's check on a sender's call: CRC-8, polynomial 0x07, start 0 (as
    fldigi and FSQCall send it, e.g. "w4zsc" -> "15"), as 2 hex digits."""
    c = 0
    for b in text.encode():
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return f"{c:02x}"


def message(mycall, text, directed=True):
    """What a station sends for `text`, like fldigi: start, its call (and in
    directed mode the call's CRC), the text and the end."""
    return " " + BOL + mycall + ":" + (crc8(mycall) if directed else "") + text + (EOT if directed else EOL)


def synth(text, baud="3", center=CENTER, amp=0.5, idle=2):
    """Text -> float audio at 12 kHz (phase-continuous), with `idle` idle
    characters before and after, like a transmitter keying up and down."""
    syms = list(varicode.IDLE) * idle + varicode.encode(text) + list(varicode.IDLE) * idle
    n = SYMLEN[baud]
    f0 = base_hz(center)
    freqs = np.repeat([f0 + t * SPACING for t in tones(syms)], n)
    phase = 2 * np.pi * np.cumsum(freqs) / FS
    return amp * np.sin(phase)
