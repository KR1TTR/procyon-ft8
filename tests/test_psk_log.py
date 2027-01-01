"""Log QSO on the PSK31 screen: what's read from the conversation, and what
lands in the logbook. Nothing here may key the radio."""

import asyncio
import time

import _common  # noqa: F401
from test_js8_send import Station

from procyon.psk import logfill
from procyon.psk.rx import Lines

ME = "K1ABC"


def talk(*turns, hz=1000.0):
    """turns: (minute, "me"/"them"[, hz], text) -> Lines"""
    x, sig = Lines(), 0
    for t, who, text, *at in turns:
        f = at[0] if at else hz
        if who == "me":
            _, piece = x.say(text, f, t * 60)
            piece.live = False
        else:
            sig += 1
            for ch in text:
                x.add({"id": sig, "hz": f, "ch": ch, "snr": 5}, t * 60)
            x.ended(set())
    return x


def fill(x, call="W7XYZ", line=None):
    return logfill.fill(x, line or next(iter(x.lines)), call, ME)


def test_reads_a_whole_qso():
    x = talk((0, "them", "CQ CQ CQ de W7XYZ W7XYZ W7XYZ pse k"),
             (1, "me", "W7XYZ W7XYZ de K1ABC K1ABC kn"),
             (2, "them", "K1ABC de W7XYZ tnx for call. ur rst 579 579 name is Sam Sam qth Boise grid DN13 btu K1ABC de W7XYZ kn"),
             (4, "me", "W7XYZ de K1ABC ur 599 599 name is Pat. btu W7XYZ de K1ABC kn"),
             (6, "them", "K1ABC de W7XYZ tnx for ur 599 rpt 73 sk"))
    assert fill(x) == {"call": "W7XYZ", "grid": "DN13", "rst_sent": "599", "rst_rcvd": "579", "name": "SAM",
                       "time_on": 60_000, "hz": 1000}


def test_nothing_is_made_up():
    x = talk((0, "me", "CQ CQ de K1ABC K1ABC pse k"), (1, "them", "K1ABC de W7XYZ W7XYZ kn"), (2, "me", "W7XYZ de K1ABC hello kn"))
    f = fill(x)
    assert (f["rst_sent"], f["rst_rcvd"], f["grid"], f["name"]) == ("", "", "", "") and f["time_on"] == 60_000, f


def test_reports_grids_and_names_in_free_text():
    for text, want in (("ur rst is 589", "589"), ("UR 5NN 5NN TU", "599"), ("rst: 59 here", "59"), ("599 599 ok", "599"),
                       ("tnx for 599, ur 579", "579"), ("tnx for ur 599 report", ""), ("on 14.070 with 100 watts", ""),
                       ("rig is FT-991A, 559.", "559"), ("rig IC7300, 145.599 mhz", ""), ("your report 449", "449")):
        assert logfill.report(text) == want, (text, logfill.report(text))
    for text, want in (("qth Boise loc DN13sm", "DN13SM"), ("grid is en80", "EN80"), ("73 es dn13 here", "DN13"),
                       ("RR73 tu", ""), ("de KD80ABC", "")):
        assert logfill.grid(text) == want, (text, logfill.grid(text))
    for text, want in (("name is Sam", "SAM"), ("op: Jean-Paul", "JEAN-PAUL"), ("Name here is Al es qth Erie", "AL"),
                       ("ur name? qth Ohio", ""), ("my name Kim", "KIM")):
        assert logfill.name(text) == want, (text, logfill.name(text))


def test_other_stations_on_the_frequency_are_left_out():
    x = talk((0, "them", "N0AAA de K9BBB ur rst 339 name is Zed grid EM12 kn"),
             (1, "me", "K9BBB de K1ABC ur 449 kn"),
             (3, "them", "K1ABC de W7XYZ ur 569 name Sam kn"),
             (4, "me", "W7XYZ de K1ABC ur 589 kn"))
    f = fill(x)
    assert (f["rst_sent"], f["rst_rcvd"], f["name"], f["grid"], f["time_on"]) == ("589", "569", "SAM", "", 180_000), f


def test_they_answer_a_little_way_off():
    x = talk((0, "me", "W7XYZ de K1ABC ur 589 kn", 1000.0), (1, "them", "K1ABC de W7XYZ ur 569 kn", 1030.0))
    f = fill(x, line=max(x.lines))
    assert (f["rst_sent"], f["rst_rcvd"], f["time_on"], f["hz"]) == ("589", "569", 0, 1000), f


def test_an_earlier_qso_and_an_unread_call():
    x = talk((0, "me", "W7XYZ de K1ABC ur 339 kn"), (50, "me", "W7XYZ de K1ABC again kn"), (51, "them", "K1ABC de W7XYZ ur 559 kn"))
    x.lines[1].last = 0
    f = fill(x)
    assert f["time_on"] == 3_000_000 and f["rst_sent"] == "" and f["rst_rcvd"] == "559", f
    x = talk((0, "me", "hello there ur 579 kn"), (1, "them", "gd ur 569 my name is Ann kn"))
    f = fill(x, call="")
    assert (f["call"], f["rst_sent"], f["rst_rcvd"], f["name"], f["time_on"]) == ("", "579", "569", "ANN", 0), f
    assert logfill.fill(x, 999, "", ME)["time_on"] is None, "a line that has gone"


def test_it_lands_in_the_logbook():
    async def run():
        st = Station()
        e = st.e
        assert await e.command({"type": "psk_logfill", "line": 1, "call": "W7XYZ"}) is None, "PSK31 isn't on"
        await e._psk_on()
        try:
            e.grids["W7XYZ"] = "DN13"
            line, _ = await e.psk.say("W7XYZ de K1ABC ur 599 kn", 1240)
            r = (await e.command({"type": "psk_logfill", "line": line.id, "call": "W7XYZ"}))["m"]
            assert (r["type"], r["grid"], r["rst_sent"], r["hz"]) == ("logfill", "DN13", "599", 1240), r
            r = await e.command({"type": "psk_log", "call": "w7xyz", "grid": "dn13", "rst_sent": "599", "rst_rcvd": "579",
                                 "name": "Sam", "comment": "first PSK31 QSO", "time_on": (time.time() - 300) * 1000, "freq": 1240})
            assert r == {"type": "psk", "m": {"type": "logged", "call": "W7XYZ"}}, r
            q = e.logbook.qsos[-1]
            assert (q["call"], q["gridsquare"], q["mode"], q["submode"], q["band"]) == ("W7XYZ", "DN13", "PSK", "PSK31", "40m"), q
            assert (q["rst_sent"], q["rst_rcvd"], q["name"], q["freq"]) == ("599", "579", "SAM", "7.071240"), q
            assert q["time_on"] != q["time_off"] and q["comment"] == "first PSK31 QSO", q
            n = len(e.logbook.qsos)
            r = await e.command({"type": "psk_log", "call": "hello"})
            assert r["m"]["error"] and len(e.logbook.qsos) == n
            e.s["log_reports_in_comment"] = True
            await e.command({"type": "psk_log", "call": "K9AAA", "rst_sent": "loud", "rst_rcvd": "-07"})
            q = e.logbook.qsos[-1]
            assert not q.get("rst_sent") and not q.get("rst_rcvd") and q["comment"] == "PSK31 Sent: ? Rcvd: ?", q
            assert st.played == [] and st.ptt == []
        finally:
            await e._psk_off()
    asyncio.run(run())
