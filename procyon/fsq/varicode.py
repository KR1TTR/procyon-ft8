"""FSQ Varicode: characters <-> 5-bit symbols (0..31).

Most-used characters (space, a-z, '.', newline) take one symbol, 0..28.
Everything else takes two: a first symbol 0..28 and a second one 29..31.
So a symbol 0..28 is only known to be a whole character once the next
symbol arrives: if that one is 29..31 the two belong together.

The table is FSQ's as fldigi sends it (fldigi src/fsq/fsq_varicode.cxx),
so Procyon reads what fldigi and FSQCall send.
"""

# one symbol: symbol -> character
SINGLE = " abcdefghijklmnopqrstuvwxyz.\n"          # symbols 0..28

# two symbols: character -> (first, second)
_DOUBLE = {
    "\b": (27, 31), ",": (27, 29), "?": (28, 29), "@": (0, 29), "~": (0, 30), "=": (0, 31),
    "!": (11, 30), '"': (12, 30), "#": (13, 30), "$": (14, 30), "%": (15, 30), "&": (16, 30),
    "'": (17, 30), "(": (18, 30), ")": (19, 30), "*": (20, 30), "+": (21, 30), "-": (22, 30),
    "/": (23, 30), "0": (10, 30), ":": (24, 30), ";": (25, 30), "<": (26, 30), ">": (27, 30),
    "[": (1, 31), "\\": (2, 31), "]": (3, 31), "^": (4, 31), "_": (5, 31), "`": (9, 31),
    "{": (6, 31), "|": (7, 31), "}": (8, 31), "\x7f": (28, 31),
    "£": (14, 31), "°": (12, 31), "±": (10, 31), "×": (13, 31), "÷": (11, 31),
}
for _i in range(1, 10):                             # digits 1-9: (n, 30)
    _DOUBLE[str(_i)] = (_i, 30)
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ", 1):   # capitals: (n, 29)
    _DOUBLE[_c] = (_i, 29)

ENCODE = {c: (i,) for i, c in enumerate(SINGLE)}
ENCODE.update(_DOUBLE)
DOUBLE = {v: c for c, v in _DOUBLE.items()}         # (first, second) -> character

IDLE = (28, 30)                                     # what a transmitter sends between characters when it has none


def encode(text):
    """Text -> symbols. Characters FSQ can't send are left out."""
    out = []
    for c in text:
        out += ENCODE.get(c, ())
    return out


class Decoder:
    """Symbols -> characters, one symbol at a time."""

    def __init__(self):
        self.pending = None                         # a symbol 0..28 waiting to see what comes next

    def push(self, sym):
        """-> the character this symbol completes ('' if none)."""
        if sym >= 29:
            first, self.pending = self.pending, None
            if first is None:
                return ""                           # we missed the first half
            return DOUBLE.get((first, sym), "")     # (28, 30) = idle -> nothing
        first, self.pending = self.pending, sym
        return "" if first is None else SINGLE[first]

    def flush(self):
        """The signal ended: a symbol still waiting was a whole character."""
        first, self.pending = self.pending, None
        return "" if first is None else SINGLE[first]
