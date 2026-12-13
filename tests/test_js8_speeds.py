"""JS8 at every speed (user, 2026-12-13): Procyon listens at all four speeds
at once (a 10-minute 40 m recording had the band's strongest stations on
Fast, never shown while Procyon listened at Normal), and anything sent
straight to a station goes out at the speed that station used - a JS8Call
station only hears its own speed. CQs, @groups and heartbeats go at the
speed buttons' choice."""

import asyncio

import numpy as np

from test_js8_send import Station
from procyon.js8 import js8msg, rx as rxmod, tx
from procyon.js8.rx import Js8Rx


def _slot_audio(speed, frames, freq=1200, seed=7):
    per = {"slow": 30, "normal": 15, "fast": 10, "turbo": 6}[speed]
    start = {"slow": 0.5, "normal": 0.5, "fast": 0.2, "turbo": 0.1}[speed]
    x = np.random.default_rng(seed).normal(0, 300, per * 12000)
    i = int(start * 12000)
    for frame in frames:
        sig = tx.frame_audio(*frame, freq, speed) * 3000
        x[i:i + len(sig)] += sig
    return x.astype("<i2")


def test_every_speed_is_decoded_whatever_the_buttons_say():
    async def run():
        out = []

        async def send(o):
            out.append(o["m"])
        frames = js8msg.build_frames("W9XYZ", "EN52", "@HB HEARTBEAT EN52", speed="fast")
        assert len(frames) == 1
        audio = _slot_audio("fast", frames)
        r = Js8Rx(lambda a, b: audio, lambda n: None, lambda: 6000.0 + 7.0,
                  lambda: 0.0, lambda: ("radio", None), send)
        assert r.speed == "Normal"                     # the buttons say Normal ...
        await r._one_slot("Fast")                      # ... the Fast listener still hears it
        msgs = [m for m in out if m["type"] == "msg"]
        assert len(msgs) == 1 and msgs[0]["from"] == "W9XYZ" and msgs[0]["speed"] == "Fast", msgs
        assert r.speed_for("W9XYZ") == "Fast" and r.speed_for("W9XYZ/P") == "Fast"
        assert r.speed_for("N0XX") == "Normal", "a station never heard: the buttons' speed"
        later = rxmod.SPEED_MEMORY_SEC + 60
        assert r.speed_for("W9XYZ", now=msgs[0]["t"] / 1000 + later) == "Normal", "old news is forgotten"
        r.new_band()
        assert r.speed_for("W9XYZ") == "Normal", "a new band starts fresh"
    asyncio.run(run())


def test_the_listeners_keep_their_frames_apart():
    """A Fast message half heard isn't joined to a Normal frame on the same spot."""
    r = Js8Rx(lambda a, b: None, lambda n: None, lambda: 0.0, lambda: 0.0, lambda: ("radio", None), None)
    assert set(r.asm) == {"Slow", "Normal", "Fast", "Turbo"}
    assert len({id(a) for a in r.asm.values()}) == 4


def test_answers_and_replies_go_at_the_other_stations_speed():
    async def run():
        st = Station()
        e = st.e
        e.clients.add(object())
        await st.js8_on()
        await e.js8.set_speed("Normal")
        queued = []
        e.js8tx.submit = lambda rid, frames, freq, speed, text="": queued.append((rid, speed, text)) or None
        try:
            # heard at Fast: W7XYZ asks for a report -> the automatic answer goes at Fast
            e.js8.heard_speed["W7XYZ"] = ("Fast", __import__("time").time())
            await e.js8.on_msg({"type": "msg", "from": "W7XYZ", "text": "K1ABC SNR?", "snr": -9,
                                "freq": 1700, "speed": "Fast"})
            # typed replies
            for i, text in enumerate(["W7XYZ HW CPY?", "w7xyz/p: GM", "DE K1ABC W7XYZ TU",
                                      "CQ CQ CQ", "@HB HEARTBEAT FN42", "N0XX HELLO"]):
                await e.command({"type": "js8_tx", "id": i, "text": text, "freq": 1400})
            r = await e.command({"type": "js8_count", "id": 9, "text": "W7XYZ 73"})
        finally:
            e.js8tx.submit = lambda *a, **k: None
            await e._js8_off()
        speeds = [(text, speed) for _, speed, text in queued]
        assert speeds == [("W7XYZ SNR -09", "fast"), ("W7XYZ HW CPY?", "fast"), ("W7XYZ/P: GM", "fast"),
                          ("DE K1ABC W7XYZ TU", "fast"), ("CQ CQ CQ", "normal"),
                          ("@HB HEARTBEAT FN42", "normal"), ("N0XX HELLO", "normal")], speeds
        said = [m["m"] for m in st.sent if m.get("type") == "js8" and m["m"]["type"] == "txspeed"]
        assert [m["speed"] for m in said] == ["Fast", "Fast", "Fast", "Normal", "Normal", "Normal"], said
        assert r["m"]["speed"] == "Fast", r
    asyncio.run(run())


def test_heartbeats_heard_in_turbo_still_get_no_answer():
    async def run():
        st = Station()
        e = st.e
        e.clients.add(object())
        await st.js8_on()
        await e.js8.set_speed("Normal")                  # the buttons say Normal, the heartbeat came in Turbo
        try:
            await e.command({"type": "js8_auto", "hb": True})
            await e.js8.on_msg({"type": "msg", "from": "N0XX", "text": "@HB HEARTBEAT EM10", "snr": -3,
                                "freq": 700, "speed": "Turbo"})
            assert e.tx_task is None
        finally:
            await e._js8_off()
    asyncio.run(run())
