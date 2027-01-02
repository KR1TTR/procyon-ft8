"""PSK31 inside Procyon, the listening side: turns, callsigns, the live receiver and the mode switch."""

import asyncio
import base64

import numpy as np

import _common  # noqa: F401
from test_fsq import _engine

from procyon.psk import pskenc
from procyon.psk.rx import HIGH, LOW, WF_BINS, Lines, PskRx, calls, clean, dials


def test_typed_text_is_tidied():
    assert clean("helo\blo\r\nname\tis  Sam\r\r\n\n\nk\x05 ") == "hello\nname is  Sam\n\nk"
    assert clean("\b\bab\b") == "a"


def test_who_is_sending_to_whom():
    assert calls("CQ CQ de K1ABC K1ABC pse k") == ("K1ABC", "")
    assert calls("kd8mst de kc3fl  kc3fl solid copy") == ("KC3FL", "KD8MST")
    assert calls("W7XYZ de VE3/K1ABC/P hi") == ("VE3/K1ABC/P", "W7XYZ")
    assert calls("cq de K1ABX K1ABC K1ABC k") == ("K1ABC", "")            # its first call came in wrong
    assert calls("W7XYZ de K1A") == ("", "W7XYZ")                       # still coming in, or faded out
    assert calls("W7XYZ de K1ABC", heard={"K1ABC"}) == ("K1ABC", "W7XYZ")
    assert calls("nice rig de luxe here 599 5W k") == ("", "")
    assert calls("de QQ1ABC QQ1ABC k", known=lambda c: not c.startswith("QQ")) == ("", "")


def test_contest_stations_without_de():
    """As heard in the PSKFest of 2027-01-02, garbled letters and all."""
    assert calls("CQ CQ WW5L WW5L PSKFest Test") == ("WW5L", "")
    assert calls("e e \nCQ CQ WW5L WL PlKle et Tey") == ("WW5L", "")
    assert calls("o CQ PSKFEST CQ PSKFESE KM7AXG KM7AXG  Ka") == ("KM7AXG", "")
    assert calls("KE8JVX KE8JVX", over=True) == ("KE8JVX", "")
    assert calls("XB N6XB N6XB K", over=True) == ("N6XB", "")
    assert calls("KE8JVX KE8JVX") == ("", "")                            # "de ..." may still follow
    assert calls("WF4RC 599 LA NR 3028 LA NR 3028  WW5L", heard={"WW5L"}, over=True) == ("WW5L", "WF4RC")
    assert calls("i\nWF4RC 599 LA NR 3028  WW5L", heard={"WW5L"}, over=True) == ("WW5L", "WF4RC")
    assert calls("M7AXG KM7AXG PSE K-", over=True) == ("KM7AXG", "")
    assert calls("CQ CQ de8XYM XYM\nCQ CQ ie N8XYM G mXYM\nPSE", over=True) == ("N8XYM", "")
    # nobody to name: the call in it is the one being called, or may be cut short
    assert calls("W4BZM UR STATE? UR STATE?", heard={"WW5L"}, over=True) == ("", "")
    assert calls("N6XB N6XB AGN? AGN?", over=True) == ("", "")
    assert calls("W9YV de  AXG TNX 73 gl", over=True) == ("", "W9YV")
    assert calls("WF4RC 599 LA NR 3028 WW5L", over=True) == ("", "")
    assert calls("CQ CQ KM7AX") == ("", "")
    assert calls("tnx for the cq W1AW good to see you", over=True) == ("", "")
    assert calls("btu W1AW pse k", over=True) == ("", "")
    assert calls("K1ABC K1ABC de W1AW W1AW", over=True) == ("W1AW", "K1ABC")


def test_an_answer_is_named_when_it_ends():
    x = Lines()
    a = _say(x, 1, 900.0, "CQ CQ WW5L WW5L Test", 10)
    x.ended(set())
    _say(x, 2, 900.0, "KE8JVX KE8JVX", 20)
    assert [b["from"] for b in x.view(a, 21)["bubbles"]] == ["WW5L", ""]
    x.ended(set())
    _say(x, 3, 900.0, "KE8JVX 599 LA LA WW5L k", 40)
    x.ended(set())
    assert [b["from"] for b in x.view(a, 43)["bubbles"]] == ["WW5L", "KE8JVX", "WW5L"]


def _say(lines, n, hz, text, now, sec=2):
    for i, c in enumerate(text):
        line = lines.add({"id": n, "hz": hz, "ch": c, "snr": -5}, now + sec * i / len(text))
    return line


def test_turns_on_one_frequency():
    x = Lines()
    a = _say(x, 1, 1100.0, "W7XYZ de K1ABC K1ABC my name is", 100)
    assert x.view(a, 101)["busy"] and x.view(a, 101)["bubbles"][0]["live"]
    x.ended(set())
    assert _say(x, 2, 1101.0, "Sam and I live here. btu W7XYZ de K1ABC kn", 106) is a      # back after a fade: the same turn
    x.ended(set())
    b = x.view(a, 108)["bubbles"]
    assert len(b) == 1 and "my name is Sam" in b[0]["text"] and not b[0]["live"], b
    _say(x, 3, 1100.5, "hi Sam", 110)                                    # after "kn": the other station's turn
    x.ended(set())
    v = x.view(a, 111)
    assert len(v["bubbles"]) == 2 and v["bubbles"][1]["from"] == "" and v["call"] == "K1ABC", v
    other = _say(x, 4, 1150.0, "CQ CQ de N0XX N0XX", 112)
    assert other is not a and x.view(other, 113)["cq"]
    assert _say(x, 5, 1102.0, "someone much later", 2000) is not a


def test_a_quick_answer_is_its_own_bubble():
    """No "k" heard at the end, but the text says it's another station."""
    x = Lines()
    a = _say(x, 1, 900.0, "CQ CQ CQ de K1ABC K1ABC", 10)
    x.ended(set())
    _say(x, 2, 900.0, "K1ABC de W7XYZ W7XYZ good morn", 14)
    assert [b["from"] for b in x.view(a, 16)["bubbles"]] == ["K1ABC", "W7XYZ"]


def test_a_signal_found_again_at_once_keeps_its_line():
    """KM7AXG in the PSKFest recording: fading made several lines on one frequency."""
    x = Lines()
    for c in "CQ de KM7AXG ":
        x.add({"id": 1, "hz": 876.0, "ch": c, "snr": 5}, 100.0)
    for c in "KM7AXG PSE K":             # the receiver let go of signal 1 in this same step
        x.add({"id": 2, "hz": 876.4, "ch": c, "snr": 5}, 100.0)
    x.ended({2})
    assert len(x.lines) == 1
    v = x.view(next(iter(x.lines.values())), 100.0)
    assert v["call"] == "KM7AXG" and len(v["bubbles"]) == 1, v


def test_unknown_cq_is_not_given_the_last_call():
    x = Lines()
    a = _say(x, 1, 900.0, "W7XYZ de K1ABC K1ABC 73 sk", 10)
    x.ended(set())
    _say(x, 2, 900.0, "CQ CQ CQ d", 40)
    assert x.view(a, 41)["call"] == "" and x.view(a, 41)["cq"]


def test_scraps_and_old_lines_are_not_shown():
    x = Lines()
    assert x.view(_say(x, 1, 900.0, "e t", 10), 11) is None
    a = _say(x, 2, 1200.0, "hello all", 10)
    assert x.view(a, 11)
    x.ended(set())
    assert x.old(20) == [] and x.old(5000) == [a.id] and not x.lines


def _listen(audio, dial=lambda n: 14_070_000):
    """Run audio through PskRx as the engine would -> (the receiver, messages to the page)."""
    audio = audio.astype(np.int16)
    sent, fed = [], {"n": 0}

    async def send(obj):
        sent.append(obj["m"])

    async def run():
        rx = PskRx(lambda i: (audio[i:fed["n"]], fed["n"]), lambda: fed["n"], lambda: ("test", None), send,
                   info=lambda call: {"country": f"of {call}"}, dial=lambda: dial(fed["n"]))
        rx.pos = 0
        while fed["n"] < len(audio):
            fed["n"] = min(len(audio), fed["n"] + 3000)
            await rx._step(now=1000 + fed["n"] / 12000)
        return rx
    return asyncio.run(run()), sent


def _two_signals():
    a, b = "CQ CQ de K1ABC K1ABC K1ABC pse k", "W1AW de N0XX N0XX  good morning to you"
    x, y = pskenc.synth(a, 1000), pskenc.synth(b, 1700)
    out = np.random.default_rng(1).normal(0, 100, max(len(x), len(y)) + 48000)
    out[12000:12000 + len(x)] += 3000 * x
    out[12000:12000 + len(y)] += 2000 * y
    return a, b, out


def test_live_receiver_end_to_end():
    a, b, audio = _two_signals()
    rx, sent = _listen(audio)
    got = {}
    for m in sent:
        if m["type"] == "line":
            got[m["line"]["id"]] = m["line"]
    one, two = sorted(got.values(), key=lambda v: v["hz"])
    assert abs(one["hz"] - 1000) <= 2 and abs(two["hz"] - 1700) <= 2
    assert one["bubbles"][0]["text"].endswith(a) and two["bubbles"][0]["text"].endswith(b), (one, two)   # (a click at switch-on can read as a letter)
    assert one["call"] == "K1ABC" and one["cq"] and one["info"]["country"] == "of K1ABC"
    assert two["bubbles"][0]["from"] == "N0XX" and not two["bubbles"][0]["live"] and not two["busy"]
    w = rx.welcome()                                                    # a page opened later gets the same
    assert w["m"]["low"] == LOW and w["m"]["high"] == HIGH and len(w["history"]) == 2


def test_lines_follow_the_dial():
    _, _, audio = _two_signals()
    end = len(audio)
    rx, _ = _listen(audio, dial=lambda n: 14_070_000 if n < end else 14_070_200)
    assert sorted(round(x.hz, -1) for x in rx.lines.lines.values()) == [800, 1500]


def test_waterfall_row():
    x = np.zeros(60000) + np.random.default_rng(2).normal(0, 100, 60000) + 3000 * np.sin(2 * np.pi * 1500 * np.arange(60000) / 12000)
    sent = []

    async def send(obj):
        sent.append(obj["m"])

    async def run():
        rx = PskRx(lambda i: (x[i:].astype(np.int16), len(x)), lambda: len(x), lambda: ("test", None), send)
        rx.start()
        await asyncio.sleep(0.4)
        await rx.stop()
    asyncio.run(run())
    row = base64.b64decode(next(m["v"] for m in sent if m["type"] == "wf"))
    assert len(row) == WF_BINS
    assert abs(LOW + (row.index(max(row)) + 0.5) * (HIGH - LOW) / WF_BINS - 1500) < 8


def test_region_1_uses_7040():
    assert dials()["40m"] == 7_070_000 and dials(2)["20m"] == 14_070_000 and dials(1)["40m"] == 7_040_000


def test_engine_listens_without_transmitting_and_goes_back():
    e = _engine()

    async def run():
        await e.command({"type": "psk", "on": True})
        try:
            assert e.psk is not None and e.s["dial_hz"] == 7_070_000 and e.state()["psk"]
            await e.command({"type": "cq"})
            await e.command({"type": "tx_enable", "on": True})
            assert not e.qso.tx_enabled and any("PSK31" in t for t in e.toasts), e.toasts
            await e.tune(True)
            assert e.tune_task is None
            assert (await e.command({"type": "psk", "on": True}))["m"]["type"] == "hello"      # a screen (re)opening
        finally:
            await e.command({"type": "psk", "on": False})
        assert e.psk is None and e.s["dial_hz"] == 7_074_000
    asyncio.run(run())


def test_engine_one_of_these_modes_at_a_time():
    e = _engine()

    async def run():
        for on, name in ((e._psk_on, "PSK31"), (e._js8_on, "JS8"), (e._psk_on, "PSK31"), (e._fsq_on, "FSQ"), (e._psk_on, "PSK31")):
            await on()
            assert e.other_mode == name and [e.js8, e.fsq, e.psk].count(None) == 2
        await e._psk_off()
        assert e.other_mode is None
    asyncio.run(run())


def test_engine_psk_not_on_the_demo_band():
    e = _engine(demo=True)

    async def run():
        await e._psk_on()
        assert e.psk is None and e.sent[-1]["m"].get("demo")
    asyncio.run(run())
