"""JS8 automatic answers (user's rules, 2026-11-28): "SNR?" sent to us is
answered by itself; heard heartbeats are answered only when the user switched
that on (off at every start) and has clicked or typed in the last 10 minutes.
Procyon never sends a heartbeat by itself."""

import asyncio
import random

from test_js8_send import Station

from procyon.js8 import auto
from procyon.js8.auto import AutoReply

ME = "K1ABC"


def msg(frm, text, snr=-12, freq=1200):
    return {"type": "msg", "from": frm, "text": text, "snr": snr, "freq": freq}


def test_snr_question_is_answered():
    a = AutoReply()
    r = a.decide(msg("W7XYZ", "K1ABC SNR?", -7), ME, 1000.0)
    assert r == {"kind": "snr", "to": "W7XYZ", "text": "W7XYZ SNR -07"}, r
    assert a.decide(msg("W7XYZ", "K1ABC SNR?"), ME, 1030.0) is None, "once a minute per station"
    assert a.decide(msg("W7XYZ", "K1ABC SNR?"), ME, 1061.0) is not None
    # a big report is kept inside what JS8 can hold (never JS8Call's split)
    assert a.decide(msg("N0XX", "K1ABC SNR?", -45), ME, 2000.0)["text"] == "N0XX SNR -30"


def test_only_snr_questions_to_us():
    a = AutoReply()
    for frm, text in [("W7XYZ", "N0XX SNR?"),          # to someone else
                      ("W7XYZ", "@ALLCALL SNR?"),      # to a group (JS8Call doesn't answer it either)
                      ("W7XYZ", "K1ABC GRID?"),        # other questions: not automatic
                      ("W7XYZ", "K1ABC SNR? HOW COPY"),
                      ("", "K1ABC SNR?"),              # sender not caught
                      ("K1ABC", "K1ABC SNR?"),         # ourselves
                      ("K1ABC/P", "K1ABC SNR?")]:
        assert a.decide(msg(frm, text), ME, 1000.0) is None, (frm, text)


def test_heartbeats_answered_only_when_switched_on_and_not_idle():
    a = AutoReply()
    hb = msg("W7XYZ", "@HB HEARTBEAT DM43", -15, 700)
    assert a.decide(hb, ME, 1000.0) is None, "off by default"
    a.hb_on = True
    assert a.decide(hb, ME, 1000.0) is None, "never clicked: idle"
    a.active = 1000.0
    assert a.decide(hb, ME, 1000.0 + auto.IDLE_SEC + 1) is None, "idle after 10 minutes"
    r = a.decide(hb, ME, 1100.0)
    assert r == {"kind": "hb", "to": "W7XYZ", "text": "W7XYZ HEARTBEAT SNR -15"}, r
    assert a.decide(hb, ME, 1200.0) is None, "same station again within 10 minutes"
    a.active = 1250.0
    assert a.decide(msg("N0XX", "@HB HEARTBEAT"), ME, 1300.0) is not None
    assert a.decide(msg("N1XX", "@HB HEARTBEAT EM10"), ME, 1300.0, busy=True) is None, "already sending"
    assert a.decide(msg("N2XX", "@HB HEARTBEAT EM10"), ME, 1300.0, speed="Turbo") is None
    # answers to heartbeats (ACKs) are not heartbeats: never answered
    assert a.decide(msg("N3XX", "K1ABC HEARTBEAT SNR -05"), ME, 1300.0) is None
    assert a.decide(msg("N3XX", "N0XX HEARTBEAT SNR -05"), ME, 1300.0) is None


def test_no_heartbeat_answers_during_a_qso():
    a = AutoReply()
    a.hb_on, a.active = True, 1000.0
    a.note_heard(msg("N0XX", "W7XYZ GE OM HOW ARE YOU"), 1000.0)   # someone's chat
    assert a.decide(msg("W7XYZ", "@HB HEARTBEAT"), ME, 1010.0) is None
    assert a.decide(msg("W7XYZ", "@HB HEARTBEAT"), ME, 1000.0 + auto.CHAT_QUIET_SEC + 1) is not None
    a.own_sent = 2000.0                                              # you pressed Send
    assert a.decide(msg("N1XX", "@HB HEARTBEAT"), ME, 2060.0) is None
    # heartbeats and their answers don't count as a QSO going on
    b = AutoReply()
    b.hb_on, b.active = True, 1000.0
    b.note_heard(msg("N0XX", "@HB HEARTBEAT EM10"), 1000.0)
    b.note_heard(msg("N0XX", "W7XYZ HEARTBEAT SNR -10"), 1000.0)
    assert b.decide(msg("W7XYZ", "@HB HEARTBEAT"), ME, 1005.0) is not None


def test_heartbeat_answer_spot():
    a = AutoReply()
    assert a.hb_freq(800, 50, 0.0) == 800, "your own spot when it's in 500-1000 Hz"
    rng = random.Random(1)
    for k in range(40):
        a.note_heard(msg("N0XX", "@HB HEARTBEAT", freq=600 + 0 * k), 0.0)
        f = a.hb_freq(1500, 50, 1.0, rng)
        assert 500 <= f <= 950 and not (600 - 60 < f < 600 + 60), f


def test_engine_answers_snr_on_the_air_and_never_sends_heartbeats():
    async def run():
        st = Station()
        e = st.e
        e.clients.add(object())                     # a page is open
        await st.js8_on()
        try:
            await e.command({"type": "js8_txfreq", "hz": 1650})
            await e.js8.on_msg(msg("W7XYZ", "K1ABC SNR?", -9, 1700))
            assert e.tx_task is not None, "the answer is going out"
            await asyncio.wait_for(e.tx_task, 10)
            # a heard heartbeat: the switch is off at start -> nothing
            await e.js8.on_msg(msg("N0XX", "@HB HEARTBEAT EM10", -3, 700))
            await asyncio.sleep(0.2)
            assert e.tx_task is None
        finally:
            await e._js8_off()
        autos = [m["m"] for m in st.sent if m.get("type") == "js8" and m["m"]["type"] == "autotx"]
        assert autos == [{"type": "autotx", "id": "auto-1", "kind": "snr", "to": "W7XYZ", "body": "SNR -09",
                          "text": "W7XYZ SNR -09", "freq": 1650, "speed": "Turbo"}], autos
        assert st.ptt == [True, False] and len(st.played) == 1, (st.ptt, len(st.played))
        assert st.done() == [{"type": "txdone", "id": "auto-1"}], st.done()
    asyncio.run(run())


def test_engine_heartbeat_answers_follow_the_switch():
    async def run():
        st = Station()
        e = st.e
        e.clients.add(object())
        await st.js8_on()
        try:
            await e.command({"type": "js8_auto", "hb": True})     # also counts as "the user is here"
            hello = [m["m"] for m in st.sent if m.get("type") == "js8" and m["m"]["type"] == "hello"][-1]
            assert hello["auto"]["hb"] is True and hello["auto"]["snr"] is True
            await e.js8.set_speed("Normal")                        # no heartbeat answers in Turbo
            await e.js8.on_msg(msg("N0XX", "@HB HEARTBEAT EM10", -3, 700))
            assert e.tx_task is not None
            e.js8tx.stop()
            await e.halt()
            await asyncio.wait_for(e.tx_task, 10) if e.tx_task else None
            await e.command({"type": "js8_auto", "hb": False})
            await e.js8.on_msg(msg("N1XX", "@HB HEARTBEAT EM10", -3, 700))
            assert e.tx_task is None
        finally:
            await e._js8_off()
        autos = [m["m"] for m in st.sent if m.get("type") == "js8" and m["m"]["type"] == "autotx"]
        assert [a["text"] for a in autos] == ["N0XX HEARTBEAT SNR -03"], autos
        assert 500 <= autos[0]["freq"] <= 950, autos
    asyncio.run(run())


def test_no_answers_without_an_open_page_or_on_the_demo_band():
    async def run():
        st = Station()
        e = st.e                                    # no page open
        await st.js8_on()
        try:
            await e.js8.on_msg(msg("W7XYZ", "K1ABC SNR?"))
            assert e.tx_task is None
        finally:
            await e._js8_off()
        assert st.played == [] and st.ptt == []
    asyncio.run(run())


def test_switch_is_off_at_every_start():
    st = Station()
    assert st.e.js8auto.hb_on is False
