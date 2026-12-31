"""PSK31 sending: Send goes out through Procyon's own PTT + audio path, and every
way of stopping it cuts it at once with the radio back on receive. Nothing sends
by itself. No radio, no sound card: stand-ins write down what they're asked."""

import asyncio

import numpy as np

import _common  # noqa: F401
from test_js8_send import Station

from procyon.psk import pskdec, tx


def read(audio):
    """Our own receiver on what was played."""
    band, text = pskdec.Band(), ""
    x = np.concatenate([np.zeros(6000), audio, np.zeros(12000)]) * 3000
    x = x + np.random.default_rng(1).normal(0, 30, len(x))
    for i in range(0, len(x), 4800):
        text += "".join(c["ch"] for c in band.feed(x[i:i + 4800]))
    return text


def news(st, kind):
    return [m["m"] for m in st.sent if m.get("type") == "psk" and m["m"]["type"] == kind]


async def _on(**k):
    st = Station(**k)
    await st.e._psk_on()
    return st


def test_text_is_made_sendable():
    assert tx.sendable(" José “hi”\r\nok…\x07 \u2764 ") == 'Jose "hi"\nok...'
    t = "name\nis Sam"
    assert tx.sent_part(t, 0) == "" and tx.sent_part(t, tx.seconds(t)) == t
    assert t.startswith(tx.sent_part(t, 2.2)) and 0 < len(tx.sent_part(t, 2.2)) < len(t)


def test_send_keys_the_radio_and_is_readable():
    async def run():
        st = await _on()
        try:
            await st.e.command({"type": "psk_tx", "id": "a", "text": "W7XYZ de K1ABC\nname is Sam kn", "hz": 1200})
            await st.e.command({"type": "psk_tx", "id": "b", "text": "and 73 de K1ABC", "hz": 1200})
            await asyncio.wait_for(st.e.tx_task, 10)
            assert st.e.psk.keyed(), "the receiver stays shut just after"
            view = st.e.psk.welcome()["history"]
        finally:
            await st.e._psk_off()
        assert st.ptt[:4] == [True, False, True, False] and not st.ptt[-1], st.ptt
        assert len(st.played) == 2 and all(keyed for _, _, keyed in st.played)
        assert "W7XYZ de K1ABC\r\nname is Sam kn" in read(st.played[0][1])
        assert [(m["id"], m["error"], m["stopped"]) for m in news(st, "txdone")] == [("a", None, False), ("b", None, False)]
        assert [(b["text"], b["mine"], b["live"]) for b in view[0]["bubbles"]] == [
            ("W7XYZ de K1ABC\nname is Sam kn", True, False), ("and 73 de K1ABC", True, False)], view
        assert st.e.tx_info is None and st.e.tx_task is None
    asyncio.run(run())


def _stops_with(how):
    async def run():
        st = await _on(hold=True)
        await st.e.command({"type": "psk_tx", "id": "a", "text": "CQ CQ de K1ABC", "hz": 1200})
        await st.e.command({"type": "psk_tx", "id": "b", "text": "more", "hz": 1200})
        await asyncio.wait_for(st.playing.wait(), 5)
        assert st.ptt == [True] and st.e.tx_info["psk"]
        await asyncio.wait_for(how(st.e), 5)
        if st.e.tx_task:
            await asyncio.wait_for(st.e.tx_task, 2)
        await asyncio.sleep(0.01)
        assert len(st.played) == 1 and st.ptt[1] is False and True not in st.ptt[1:], st.ptt
        assert sorted((m["id"], m["stopped"]) for m in news(st, "txdone")) == [("a", True), ("b", True)]
        assert st.e.tx_info is None
        await st.e._psk_off()
    asyncio.run(run())


def test_halt_stops_it():
    _stops_with(lambda e: e.command({"type": "halt"}))


def test_leaving_psk_stops_it():
    _stops_with(lambda e: e._psk_off())


def test_band_change_stops_it():
    _stops_with(lambda e: e._new_band("20m"))


def test_changed_radio_settings_stop_it():
    _stops_with(lambda e: e.command({"type": "settings", "settings": {"mycall": "K1XYZ"}}))


def test_quit_stops_it():
    _stops_with(lambda e: e.shutdown())


def test_what_is_refused():
    async def run():
        for kw, change, msg, why in (
                ({"mycall": ""}, {}, {}, "callsign"), ({}, {"demo": True}, {}, "demo"), ({}, {}, {"text": " \x07"}, "nothing"),
                ({}, {}, {"hz": 100}, "edge"), ({}, {}, {"hz": None}, "frequency"), ({}, {}, {"text": "W" * 2000}, "minutes")):
            st = await _on(**kw)
            st.e.s.update(change)
            await st.e.command({"type": "psk_tx", "id": 1, "text": "hello", "hz": 1200, **msg})
            assert why in news(st, "txdone")[0]["error"] and not st.ptt and not st.played, (why, news(st, "txdone"))
            await st.e._psk_off()
    asyncio.run(run())


def test_radio_that_does_not_key():
    async def run():
        st = await _on()

        async def refuse(on):
            st.ptt.append(on)
            return False
        st.e.rig.ptt = refuse
        await st.e.command({"type": "psk_tx", "id": 1, "text": "hello", "hz": 1200})
        await asyncio.wait_for(st.e.tx_task, 5)
        assert not st.played and st.ptt[-1] is False and "didn't confirm" in news(st, "txdone")[0]["error"]
        assert news(st, "gone"), "a message that never went out leaves no bubble"
        await st.e._psk_off()
    asyncio.run(run())


def test_nothing_sends_by_itself():
    async def run():
        st = await _on()
        line = None
        for i, c in enumerate("CQ CQ de W7XYZ W7XYZ pse k  K1ABC de W7XYZ kn"):
            line = st.e.psk.lines.add({"id": 1, "hz": 900.0, "ch": c, "snr": 5}, 1000 + i * .1)
        st.e.psk.lines.ended(set())
        await st.e.command({"type": "cq"})
        await asyncio.sleep(0.05)
        assert line and not st.ptt and not st.played and st.e.tx_task is None
        await st.e._psk_off()
    asyncio.run(run())


def test_send_just_after_halt_is_not_kept_for_later():
    async def run():
        st = await _on(hold=True)
        await st.e.command({"type": "psk_tx", "id": "a", "text": "first", "hz": 1200})
        await asyncio.wait_for(st.playing.wait(), 5)
        await st.e.halt()
        await st.e.command({"type": "psk_tx", "id": "b", "text": "second", "hz": 1200})
        await asyncio.wait_for(st.e.tx_task, 5)
        await asyncio.sleep(0.01)
        assert len(st.played) == 1 and not st.e.psktx.queue
        assert ("b", True) in [(m["id"], m["stopped"]) for m in news(st, "txdone")], "and the screen gets it back"
        await st.e._psk_off()
    asyncio.run(run())
