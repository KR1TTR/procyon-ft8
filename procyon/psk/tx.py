"""PSK31 sending (ProcyonEX).

SAFETY: like js8/tx.py this module has no radio control of its own - no PTT, no
CAT. PskTx sends through a play() it is GIVEN: the engine's own _play, the path
FT8, FT4 and JS8 use (PTT on, audio, PTT off in a finally; Halt cuts it at
once). Nothing here starts by itself: a message goes out only when submit() is
called (the user pressed Send), and each one ends by itself.
"""
import asyncio
import collections
import logging
import time
import unicodedata

from . import pskenc, varicode

LEAD_SEC = 0.6                           # from keying the radio to the start of the signal
MAX_SEC = 300                            # longest message
TX_LOW, TX_HIGH = 300, 2900              # Hz
AFTER_SEC = 0.5                          # the receiver stays shut this long after unkeying

_PLAIN = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...", "\t": " ",
                        "ß": "ss", "ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "ł": "l", "Ł": "L", "\xa0": " "})

log = logging.getLogger("procyon.psk")


def sendable(text):
    """Typed text -> what goes out: plain letters (é -> e), no control characters."""
    text = unicodedata.normalize("NFKD", str(text).replace("\r\n", "\n").translate(_PLAIN))
    return "".join(c for c in text if c == "\n" or " " <= c <= "~").strip()


def on_air(text):
    """The characters as sent: a new line is CR + LF, as other programs do."""
    return "\r\n" + text.replace("\n", "\r\n") + "\r\n"


def seconds(text):
    """How long a message takes, as pskenc.synth makes it."""
    return (len(varicode.encode(on_air(text))) + 2 * pskenc.LEAD + 3) / pskenc.BAUD


def sent_part(text, sec):
    """What had gone out `sec` seconds into the signal (after a Halt)."""
    bits = int(sec * pskenc.BAUD) - pskenc.LEAD - len(varicode.encode("\r\n"))
    n = 0
    for c in text:
        bits -= len(varicode.encode("\r\n" if c == "\n" else c))
        if bits < 0:
            break
        n += 1
    return text[:n].rstrip()


class PskTx:
    """Sends typed messages one after another.

    play(make_wave, target): keys the radio, plays make_wave(rate) starting at
        `target` and ALWAYS unkeys - the engine's _play. Returns early on `halt`.
    started(req, start, end), finished(req, error, stopped): coroutines, for the screen.
    """

    def __init__(self, play, halt, started, finished):
        self.play, self.halt, self.started, self.finished = play, halt, started, finished
        self.queue = collections.deque()
        self.task = None
        self.now = None                  # the message going out
        self.shut_until = 0.0

    @property
    def keyed(self):
        """Transmitting now, or only just stopped: the receiver hears only ourselves."""
        return self.now is not None or time.time() < self.shut_until

    def submit(self, req):
        """Queue {"id", "text", "hz"}: the user pressed Send. Returns the sending task."""
        self.queue.append(req)
        if self.task is None:
            self.halt.clear()
            self.task = asyncio.create_task(self._run())
        return self.task

    def stop(self):
        """Drop what's waiting; the caller sets `halt`, which cuts what's playing (and its PTT)."""
        dropped = list(self.queue)
        self.queue.clear()
        for req in dropped:
            asyncio.ensure_future(self.finished(req, None, True))

    async def _run(self):
        try:
            while self.queue and not self.halt.is_set():
                req = self.queue.popleft()
                error = None
                self.now = req
                try:
                    start = req["start"] = time.time() + LEAD_SEC
                    await self.started(req, start, start + seconds(req["text"]))
                    log.info("PSK31 TX %d Hz: %s", req["hz"], req["text"].replace("\n", " / "))
                    if not self.halt.is_set():
                        await self.play(lambda rate, r=req: pskenc.synth(on_air(r["text"]), r["hz"], fs=rate), start)
                except Exception as e:  # noqa: BLE001 - e.g. the radio didn't confirm PTT
                    log.exception("PSK31 transmit")
                    error = str(e)
                    self.stop()
                finally:
                    req["end"] = time.time()
                    self.now = None
                    self.shut_until = time.time() + AFTER_SEC
                await self.finished(req, error, self.halt.is_set())
                if error:
                    break
        finally:
            self.task = None
            self.stop()                  # Send pressed just as Halt took hold: never leave it for later
