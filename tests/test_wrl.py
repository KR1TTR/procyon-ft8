"""Uploading to World Radio League, against a pretend WRL on this computer."""

import asyncio

from aiohttp.test_utils import TestServer
from fake_wrl import KEY, FakeWrl

from _common import scratch_dir

from procyon import uploads, wrl
from procyon.engine import Engine
from procyon.geo import Logbook

wrl.POLL_SEC = wrl.PACE_SEC = 0.001


def qso(call="W9XYZ", **more):
    return {"call": call, "qso_date": "20261220", "time_on": "014152", "band": "20m", "freq": "14.075500",
            "mode": "FT8", "rst_sent": "-02", "rst_rcvd": "+05", "station_callsign": "K1ABC", **more}


def run(job, fake=None):
    fake = fake or FakeWrl()

    async def go():
        async with TestServer(fake.app()) as srv:
            old, wrl.WRL_URL = wrl.WRL_URL, str(srv.make_url("")).rstrip("/")
            try:
                return await job(fake)
            finally:
                wrl.WRL_URL = old
    return asyncio.run(go())


def upload(qsos, fake, key=KEY):
    return run(lambda f: wrl.upload(key, qsos, Logbook._record, Logbook.HEADER), fake)


def test_contact_uses_wrl_s_names():
    c = wrl.contact(qso(mode="MFSK", submode="FT4", gridsquare="EN37", my_gridsquare="bad", tx_pwr="10",
                        my_sig="POTA", my_sig_info="US-1234,US-5678", email="x@example.com"))
    assert c["mode"] == "FT4" and c["freq"] == 14.0755 and c["gridsquare"] == "EN37"
    assert c["timestamp"] == {"qsoDate": "20261220", "timeOn": "014152"}
    assert [a["ref"] for a in c["myActivities"]] == ["US-1234", "US-5678"]
    assert "myGridsquare" not in c and "email" not in c


def test_few_qsos_go_singly_and_a_bad_one_doesn_t_block_the_rest():
    fake = FakeWrl()
    fake.have, fake.refuse, fake.slow_down = {"N0DEF"}, {"B4D"}, 1
    done, problem, dups = upload([qso("W9XYZ"), qso("B4D"), qso("N0DEF"), qso("K2NOF", freq=""), qso("K2GHI")], fake)
    assert done == [0, 2, 4] and dups == 1
    assert "B4D: Bad callsign (and 1 more)" in problem, problem
    assert [c["call"] for c in fake.contacts] == ["W9XYZ", "K2GHI"] and not fake.files


def test_a_whole_logbook_goes_as_one_file_without_private_details():
    fake = FakeWrl()
    fake.have = {"K1AA"}
    qsos = [qso("K1AA", email="op@example.com", app_qrzlog_logid="7", app_procyon_exported="20261220")]
    qsos += [qso(f"K{i}BB") for i in range(30)]
    done, problem, dups = upload(qsos, fake)
    assert (len(done), problem, dups) == (31, "", 1)
    assert len(fake.files) == 1 and not fake.contacts and fake.put_auth is None
    assert "op@example.com" not in fake.files[0] and "app_" not in fake.files[0]


def test_file_with_refused_qsos_finds_out_which():
    fake = FakeWrl()
    fake.refuse = {"K7BB"}
    done, problem, _ = upload([qso(f"K{i}BB") for i in range(30)], fake)
    assert len(done) == 29 and 7 not in done and "K7BB" in problem


def test_failed_import_marks_nothing():
    fake = FakeWrl()
    fake.end, fake.error = "failed", "QUOTA_EXCEEDED"
    done, problem, _ = upload([qso(f"K{i}BB") for i in range(30)], fake)
    assert done == [] and "allowance" in problem


def test_key_check():
    assert '"Home"' in run(lambda f: wrl.check(KEY))
    fake = FakeWrl()
    fake.book = {"logbookId": None, "resolution": "ambiguous"}
    for key, f, words in (("wrong", None, "didn't accept"), (KEY, fake, "default logbook")):
        try:
            run(lambda _: wrl.check(key), f)
            raise AssertionError("should have complained")
        except uploads.UploadError as e:
            assert words in str(e), e


def test_no_internet():
    old, wrl.WRL_URL = wrl.WRL_URL, "http://127.0.0.1:9"
    try:
        done, problem, _ = asyncio.run(wrl.upload(KEY, [qso()], Logbook._record))
    finally:
        wrl.WRL_URL = old
    assert done == [] and "internet" in problem


def test_engine_keeps_the_key_private_and_remembers_what_was_sent():
    folder = scratch_dir("wrl")

    async def job(fake):
        e = Engine(folder)
        e.s["demo"] = False
        e._logbook_settings({"wrl_key_new": KEY})
        e.logbook.add(qso("W9XYZ", qrzcom_qso_upload_status="Y"))
        assert KEY not in str(e.state()) and e.state()["wrl_key_set"]
        assert e._upload_status()["wrl"]["pending"] == 1
        await e._upload("wrl")
        assert e._upload_status()["wrl"]["pending"] == 0 and len(fake.contacts) == 1
        again = Logbook(e.logbook.path).qsos[0]
        assert uploads.is_sent(again, "wrl") and uploads.is_sent(again, "qrz")
        assert not any("wrl" in k for k in uploads.for_upload(again))
        e.s["demo"] = True
        assert not e._upload_ready("wrl")
    run(job)
