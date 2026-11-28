"""JS8 automatic answers (ProcyonEX, for 1.1).

The user's rules (2026-11-28), checked against JS8Call's guide and FCC
Part 97 (notes in js8-chat/JS8-PLAN.md):

* Heartbeats are only ever sent by hand - Procyon never sends one by itself.
* "SNR?" sent straight to us is answered automatically ("W7XYZ SNR -12").
  A person typed that question, so the answer falls under 97.221(c)(1)
  (answering a station under local or remote control, under 500 Hz wide).
* Heartbeats we hear may be answered ("W7XYZ HEARTBEAT SNR -12", JS8Call's
  heartbeat acknowledgement) only when the user switched that on (OFF every
  time Procyon starts) AND has used Procyon in the last IDLE_SEC - i.e. the
  operator is at the station (local control). A heartbeat may come from a
  timer, so with nobody here we don't answer it.

This module only DECIDES. The engine sends what it returns through the same
Js8Tx path as Send (PTT, Halt, quit and no-tab guards all apply).
"""
import random
import re

IDLE_SEC = 600                 # heartbeat answers stop after 10 minutes without a click or key press
SNR_AGAIN_SEC = 60             # answer one station's SNR? at most once a minute (no ping-pong)
HB_AGAIN_SEC = 600             # answer one station's heartbeat at most once in 10 minutes
CHAT_QUIET_SEC = 30            # no heartbeat answers right after a QSO message was heard...
OWN_QUIET_SEC = 120            # ...or right after you sent something yourself (you're in a QSO)
HB_LO, HB_HI = 500, 1000       # heartbeats (and their answers) stay here, like JS8Call
GUARD = 10                     # Hz kept clear on each side of our signal
BUSY_SEC = 60                  # a station heard this recently still holds its spot

_CALL = re.compile(r"^([A-Z0-9]{1,4}/)?[A-Z0-9]{0,3}[0-9][A-Z0-9]{0,3}[A-Z](/[A-Z0-9]{1,4})?$")
_HB = re.compile(r"^HEARTBEAT( [A-R]{2}[0-9]{2}([A-X]{2})?)?$")


def base(call):
    """K1ABC/P -> K1ABC, VE3/K1ABC -> K1ABC."""
    parts = [p for p in str(call).upper().split("/") if p]
    return max(parts, key=len) if parts else ""


def fmt_snr(snr):
    n = max(-30, min(31, int(round(snr))))
    return f"{'+' if n >= 0 else '-'}{abs(n):02d}"


def is_call(w):
    return bool(_CALL.match(w)) and sum(c.isalpha() for c in w) >= 2


class AutoReply:
    def __init__(self):
        self.hb_on = False             # the user's switch: off at every start
        self.active = 0.0              # band time of the user's last click / key press
        self.own_sent = 0.0            # band time the user last pressed Send
        self.chat_heard = 0.0          # band time a non-heartbeat message was last heard
        self.answered = {}             # (kind, base call) -> band time we last answered
        self.heard = []                # (band time, freq) of recent stations, for a clear spot

    def idle(self, now):
        return now - self.active > IDLE_SEC

    def note_heard(self, msg, now):
        """Every complete message heard (call this BEFORE decide)."""
        if msg.get("freq") is not None:
            self.heard.append((now, float(msg["freq"])))
            self.heard = [h for h in self.heard if now - h[0] < BUSY_SEC]
        if not self._is_heartbeat(msg.get("text", "")) and " HEARTBEAT SNR " not in " " + msg.get("text", "") + " ":
            self.chat_heard = now

    @staticmethod
    def _is_heartbeat(text):
        words = text.split(" ", 1)
        return len(words) == 2 and words[0] in ("@HB", "@ALLCALL") and bool(_HB.match(words[1]))

    def decide(self, msg, mycall, now, speed="Normal", busy=False):
        """A complete message heard -> None, or {"kind", "to", "text"} to send now.
        busy: something is already going out (or queued)."""
        frm, text = str(msg.get("from") or "").upper(), " ".join(str(msg.get("text") or "").upper().split())
        snr = msg.get("snr")
        if not frm or not mycall or snr is None or not is_call(base(frm)) or base(frm) == base(mycall):
            return None
        words = text.split(" ", 1)
        if len(words) == 2 and base(words[0]) == base(mycall) and words[0] in (mycall.upper(), base(mycall)) \
                and words[1] == "SNR?":
            return self._answer("snr", frm, f"{frm} SNR {fmt_snr(snr)}", now, SNR_AGAIN_SEC)
        if self._is_heartbeat(text):
            if not self.hb_on or self.idle(now) or busy or speed == "Turbo":
                return None            # JS8Call keeps heartbeats off Turbo too
            if now - self.chat_heard < CHAT_QUIET_SEC or now - self.own_sent < OWN_QUIET_SEC:
                return None            # a QSO is going on: don't step on it
            return self._answer("hb", frm, f"{frm} HEARTBEAT SNR {fmt_snr(snr)}", now, HB_AGAIN_SEC)
        return None

    def _answer(self, kind, frm, text, now, again):
        key = (kind, base(frm))
        if now - self.answered.get(key, -1e9) < again:
            return None
        self.answered[key] = now
        if len(self.answered) > 500:
            self.answered = {k: t for k, t in self.answered.items() if now - t < max(SNR_AGAIN_SEC, HB_AGAIN_SEC)}
        return {"kind": kind, "to": frm, "text": text}

    def hb_freq(self, my_freq, width, now, rng=random):
        """Where a heartbeat answer goes: your own spot if it's in 500-1000 Hz
        (as JS8Call keeps it), else a random spot there nobody used lately."""
        if HB_LO <= my_freq <= HB_HI:
            return int(my_freq)
        busy = [f for t, f in self.heard if now - t < BUSY_SEC]
        spots = range(HB_LO, HB_HI - width + 1, 10)
        free = [f for f in spots if all(b + width <= f - GUARD or b >= f + width + GUARD for b in busy)]
        return rng.choice(free or list(spots))
