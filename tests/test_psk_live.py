"""PSK31 sent as it's typed: words leave the box one at a time, what's still in
it can be changed, and the radio goes back to receive when the typing stops.
No radio, no sound card: stand-ins write down what they're asked."""

import asyncio

import numpy as np

import _common  # noqa: F401
from test_js8_send import Station
from test_psk_send import news, read

from procyon import audio
from procyon.psk import live, pskenc, tx


def drain(x, sec=None):
    """The signal, all of it or the next `sec` seconds."""
    out, n = [], 0
    while (sec is None or n < sec * 12000) and len(b := x.read(1200)):
        out.append(b)
        n += len(b)
    return np.concatenate(out) if out else np.zeros(0)


def make(text="", **k):
    x = live.Live(1200, text, tx.plain, **k)
    x.gone = []
    x.on_word = lambda k, raw: x.gone.append(raw)
    return x


def test_same_signal_as_send():
    t = "W7XYZ de K1ABC\nname is Sam kn"
    x = make()
    assert x.typed(0, t, True)
    a = drain(x.open(12000))
    assert np.array_equal(a, pskenc.synth(tx.on_air(t), 1200)) and x.text() == t


def test_typing_ahead_changing_and_a_pause():
    x = make("hello theer ")
    x.open(12000)
    a = [drain(x, 1.6)]
    assert x.gone == ["hello "] and x.rest == "theer "
    assert x.typed(1, "there ", False), "still in the box: can be changed"
    assert not x.typed(0, "hello again ", False), "out of date: the word has gone"
    a.append(drain(x, 4))                # runs dry: idles, no letters
    assert x.gone == ["hello ", "there "] and x.idle > 30 and not x.ended
    assert x.typed(2, "frie", False)
    a.append(drain(x, 1))
    assert x.rest == "frie", "a word without a space may not be finished"
    assert x.typed(2, "friend ", False)
    a.append(drain(x, 0.2))
    assert x.typed(3, "73", True) and not x.typed(3, "73 more", True), "finished is finished"
    a.append(drain(x))
    a = np.concatenate(a)
    assert x.text() == "hello there friend 73" and "hello there friend 73" in read(a), read(a)
    assert abs(a).max() <= 1.0001 and abs(np.diff(a)).max() < 0.7, "no clicks between blocks"


def test_last_word_goes_when_left_alone():
    x = make("hi")
    x.open(12000)
    drain(x, 1.5)
    assert x.gone == []
    x.typed_at -= live.HOLD_SEC
    drain(x, 0.5)
    assert x.gone == ["hi"]


def test_ends_by_itself():
    x = make("hello ")
    a = drain(x.open(12000))
    assert x.why == "idle" and live.IDLE_SEC < len(a) / 12000 < live.IDLE_SEC + 6 and x.text() == "hello"
    x = make("word " * 400, max_sec=20)
    a = drain(x.open(12000))
    assert x.why == "limit" and len(a) / 12000 < 24 and x.rest, "the rest stays in the box"


def test_blocks_for_the_sound_card():
    x = make("hi there", max_sec=30)
    x.done = True
    got = np.concatenate(list(audio._blocks(x.open(12000), 0.25, 12000)))
    want = pskenc.synth(tx.on_air("hi there"), 1200)
    assert np.array_equal(got, audio._align(want, 0.25, 12000))
    for lead in (0.25, 0, -0.25):
        got = np.concatenate(list(audio._blocks(want, lead, 12000)))
        assert np.array_equal(got, audio._align(want, lead, 12000)), lead


async def _on(mid=None):
    """A station whose sound card takes the signal block by block; mid(station, block number) runs in between."""
    st = Station()
    st.audio = []

    async def play(device, make_wave, target, halt, gain):
        assert st.ptt[-1:] == [True]
        x, n = make_wave(12000), 0
        while not halt.is_set() and len(b := x.read(1200)):
            st.audio.append(b)
            n += 1
            if mid:
                await mid(st, n)
            await asyncio.sleep(0)
        st.playing.set()
    st.e.audio.play = play
    await st.e._psk_on()
    return st


def start(st, text="", delay=0, **k):
    return st.e.command({"type": "psk_tx", "id": "a", "text": text, "hz": 1200, "live": True, "delay": delay, **k})


def typed(st, k, text, done=False):
    return st.e.command({"type": "psk_typed", "id": "a", "k": k, "text": text, "done": done})


def test_typed_while_it_goes_out():
    async def run():
        async def mid(st, n):
            if n == 42:
                assert [m["k"] for m in news(st, "txword")] == [1, 2] and st.e.tx_info["live"]
                await typed(st, 2, "K1ABC kn", True)
        st = await _on(mid)
        await start(st, "W7XYZ de ")
        await asyncio.wait_for(st.e.tx_task, 10)
        await asyncio.sleep(0.02)
        view = st.e.psk.welcome()["history"]
        assert st.ptt[:2] == [True, False] and not st.ptt[-1], st.ptt
        assert "W7XYZ de K1ABC kn" in read(np.concatenate(st.audio))
        assert [(b["text"], b["mine"], b["live"]) for b in view[0]["bubbles"]] == [("W7XYZ de K1ABC kn", True, False)], view
        assert [m["raw"] for m in news(st, "txword")] == ["W7XYZ ", "de ", "K1ABC ", "kn"]
        assert [(m["error"], m["stopped"]) for m in news(st, "txdone")] == [(None, False)]
        assert st.e.tx_info is None and st.e.tx_task is None and not st.e.psktx.typing
        await st.e._psk_off()
    asyncio.run(run())


def test_head_start_then_keys():
    async def run():
        st = await _on()
        await start(st, "", 0.3)
        await typed(st, 0, "hello ")
        await asyncio.sleep(0.15)
        assert not st.ptt and st.e.tx_task, "not before the head start is over"
        await asyncio.wait_for(st.playing.wait(), 5)
        assert st.ptt[0] is True
        await st.e._psk_off()
    asyncio.run(run())


def test_nothing_typed_never_keys():
    async def run():
        old, live.IDLE_SEC = live.IDLE_SEC, 0.2
        try:
            st = await _on()
            await typed(st, 0, "typing alone does nothing ", True)
            assert not st.ptt and st.e.tx_task is None
            for done in (False, True):       # left alone, or finished with an empty box
                await start(st, "  \n")
                if done:
                    await typed(st, 0, " ", True)
                await asyncio.wait_for(st.e.tx_task, 5)
            assert True not in st.ptt and not st.audio and len(news(st, "txdone")) == 3
            await st.e._psk_off()
        finally:
            live.IDLE_SEC = old
    asyncio.run(run())


def _stops_with(how, counting):
    async def run():
        fired = []

        async def mid(st, n):
            if n == 30:
                fired.append(asyncio.ensure_future(how(st.e)))
                await asyncio.sleep(0.02)
        st = await _on(mid)
        await start(st, "hello there my friend ", 20 if counting else 0)
        task = st.e.tx_task
        if counting:
            await asyncio.sleep(0.1)
            await asyncio.wait_for(how(st.e), 5)
        await asyncio.wait_for(task, 5)
        await asyncio.gather(*fired)
        await asyncio.sleep(0.02)
        if counting:
            assert True not in st.ptt and not st.audio
        else:
            assert st.ptt[:2] == [True, False] and True not in st.ptt[1:] and len(st.audio) == 30
        assert news(st, "txdone")[-1]["stopped"] and st.e.tx_info is None
        await st.e._psk_off()
    asyncio.run(run())


def test_every_stop_works_counting_down_and_sending():
    for how in (lambda e: e.command({"type": "halt"}), lambda e: e._psk_off(), lambda e: e._new_band("20m"),
                lambda e: e.command({"type": "settings", "settings": {"mycall": "K1XYZ"}}), lambda e: e.shutdown()):
        for counting in (True, False):
            _stops_with(how, counting)
