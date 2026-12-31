"""FSQ receive (ProcyonEX, listen only): Varicode both ways, the receiver
reads every speed (all at once, like fldigi), copes with noise, drift and an
off-centre signal, characters group into messages with the sender's call,
and the radio goes to the FSQ calling frequency for your region."""

import asyncio

import numpy as np

import _common  # noqa: F401 - puts Procyon on the path

from procyon.fsq import bands, fsqdec, fsqenc, varicode
from procyon.fsq.rx import Assembler, FsqRx, crc8, split_message

TEXT = "w1aw hello from Ohio, rig 50W. 73 & gud dx?"
MSG = fsqenc.message("kr1ttr", TEXT)


def _decode(audio, baud="3", center=fsqenc.CENTER, chunk=1500):
    d = fsqdec.Demod(baud, center)
    out = []
    for i in range(0, len(audio), chunk):
        out += d.feed(audio[i:i + chunk])
    return out + d.flush()


def _text(chars):
    return "".join(c["ch"] for c in chars)


def _noisy(x, snr_db, seed=0, pad=2.0):
    """x with white noise for this SNR (in 2500 Hz, as FT8/JS8 report it)."""
    rng = np.random.default_rng(seed)
    sigma = np.sqrt(np.mean(x ** 2) / 10 ** (snr_db / 10) / 2500 * FS_HALF)
    y = np.concatenate([np.zeros(int(pad * fsqenc.FS)), x, np.zeros(int(pad * fsqenc.FS))])
    return y + rng.normal(0, sigma, len(y))


FS_HALF = fsqenc.FS / 2


def _shift(x, hz=0.0, drift=0.0):
    """Move a signal by hz, plus a slow drift (Hz per second)."""
    n = len(x)
    X = np.fft.fft(x)
    X[n // 2:] = 0
    X[1:n // 2] *= 2
    t = np.arange(n) / fsqenc.FS
    return np.real(np.fft.ifft(X) * np.exp(2j * np.pi * (hz * t + 0.5 * drift * t * t)))


def _errors(want, got):
    import difflib
    return 1 - difflib.SequenceMatcher(None, want, got).ratio()


def test_varicode_round_trip():
    text = "".join(sorted(varicode.ENCODE))
    dec, got = varicode.Decoder(), ""
    for s in varicode.encode(text):
        got += dec.push(s)
    got += dec.flush()
    assert got == text, repr(got)
    # idle between characters adds nothing
    dec, got = varicode.Decoder(), ""
    for s in list(varicode.IDLE) + varicode.encode("cq") + list(varicode.IDLE) * 3 + varicode.encode("de"):
        got += dec.push(s)
    assert got + dec.flush() == "cqde", got


def test_varicode_matches_fldigi_for_common_characters():
    assert varicode.encode(" e") == [0, 5]
    assert varicode.encode("E?,") == [5, 29, 28, 29, 27, 29]
    assert varicode.encode("1:") == [1, 30, 24, 30]
    assert varicode.encode("\n.\b") == [28, 27, 27, 31]


def test_ifk_steps_up_symbol_plus_one():
    assert fsqenc.tones([0, 31, 5]) == [1, 0, 6]
    assert abs(fsqenc.base_hz() - 462 * 12000 / 4096) < 1e-9     # fldigi's tone 0 for 1500 Hz


def test_every_speed_reads_a_clean_signal():
    for baud in fsqenc.BAUDS:
        got = _text(_decode(fsqenc.synth(MSG, baud), baud))
        assert MSG in got or got.strip() == MSG.strip(), (baud, got)


def test_weak_signals():
    for baud, snr in (("3", -14), ("1.5", -16), ("6", -10)):
        got = _text(_decode(_noisy(fsqenc.synth(MSG, baud), snr, seed=3), baud))
        assert _errors(MSG, got) < 0.05, (baud, snr, got)


def test_drift_and_off_centre():
    x = fsqenc.synth(MSG, "3")
    for hz, drift in ((-80, 0), (70, 0), (0, 1.0), (30, -0.5)):
        got = _text(_decode(_noisy(_shift(x, hz, drift), -6, seed=5)))
        assert _errors(MSG, got) < 0.05, (hz, drift, got)


def test_a_signal_away_from_the_receive_frequency_is_found_by_moving_it():
    x = _shift(fsqenc.synth(MSG, "3"), 400)                       # centred on 1900 Hz
    assert _errors(MSG, _text(_decode(x))) > 0.5                  # not heard at 1500 Hz...
    assert _errors(MSG, _text(_decode(x, center=1900))) < 0.02     # ...but at 1900 Hz


def test_noise_alone_gives_almost_nothing():
    rng = np.random.default_rng(7)
    for baud in ("3", "6"):
        assert len(_text(_decode(rng.normal(0, 2000, fsqenc.FS * 120), baud))) <= 6


def test_snr_estimate_is_close():
    for snr in (0, -8):
        chars = _decode(_noisy(fsqenc.synth(MSG, "3"), snr, seed=2))
        est = np.median([c["snr"] for c in chars if c["snr"] is not None])
        assert abs(est - snr) <= 3, (snr, est)


def test_split_message():
    # real FSQCall headers (W4ZSC's 2015 screenshots): the call's CRC-8, then the text at once
    assert [crc8(c) for c in ("w4zsc", "wa8wqu", "wb8skp")] == ["15", "51", "92"]
    assert split_message("w4zsc:15cqcqcq de w4zsc") == ("W4ZSC", "CQCQCQ", "cqcqcq de w4zsc")
    assert split_message("wa8wqu:51w4zsc sounds like 25lb") == ("WA8WQU", "W4ZSC", "w4zsc sounds like 25lb")
    assert split_message("wb8skp:92") == ("WB8SKP", "", "")                 # a sounding
    assert split_message("kr1ttr:" + crc8("kr1ttr") + " w1aw hello  \b  ") == ("KR1TTR", "W1AW", "w1aw hello")
    assert split_message("kr1ttr: ab1cd hi") == ("KR1TTR", "AB1CD", "ab1cd hi")  # chat mode: no check
    assert split_message("kr1ttr: allcall# test") == ("KR1TTR", "ALLCALL", "allcall# test")
    assert split_message("hello there") == ("", "", "hello there")
    assert split_message("zl1bpu:cqcqcq") == ("ZL1BPU", "CQCQCQ", "cqcqcq")


def _feed(asm, text, snr=-5, hz=1500):
    out = []
    for ch in text:
        out += asm.add({"ch": ch, "snr": snr, "hz": hz, "t": 0})
    return out


def test_characters_group_into_messages():
    asm = Assembler()
    out = _feed(asm, fsqenc.message("kr1ttr", "w1aw hello") + fsqenc.message("w1aw", "kr1ttr fb", directed=False))
    msgs = [m for k, m in out if k == "msg"]
    assert [(m["from"], m["to"], m["text"]) for m in msgs] == [("KR1TTR", "W1AW", "w1aw hello"),
                                                               ("W1AW", "KR1TTR", "kr1ttr fb")], msgs
    parts = [m for k, m in out if k == "part"]
    assert parts and parts[0]["id"] == msgs[0]["id"]               # the arriving message updates in place
    # a short scrap of noise with no caller is dropped
    asm = Assembler()
    assert [k for k, _ in _feed(asm, "xq")][-1] == "part"
    assert asm.close()[0][0] == "drop"


def _decode_all(audio, chunk=3000):
    d = fsqdec.MultiDemod()
    out = []
    for i in range(0, len(audio), chunk):
        out += d.feed(audio[i:i + chunk])
    return out + d.flush()


def test_all_speeds_at_once_picks_the_right_one():
    for baud in fsqenc.BAUDS:
        snr = -5 if baud in ("4.5", "6") else -8   # the fast speeds need a stronger signal
        chars = _decode_all(_noisy(fsqenc.synth(MSG, baud), snr, seed=11))
        assert _errors(MSG, _text(chars)) < 0.03, (baud, _text(chars))
        assert {c["baud"] for c in chars} == {baud}, (baud, {c["baud"] for c in chars})


def _perfect(baud, snr, count):
    """How many of `count` short messages come out whole, call and all, from every-speed receive."""
    good = 0
    for seed in range(count):
        call = ("w7xyz", "k5abc", "ve3zz", "kd8abc")[seed % 4]
        msg = fsqenc.message(call, "w1aw cold here tonight")
        got = _text(_decode_all(_noisy(fsqenc.synth(msg, baud), snr, seed=100 + seed)))
        good += msg.strip(" \n\b") in got
    return good


def test_fast_speeds_read_whole_messages_like_fldigi():
    """6 baud used to misread letters and lose the start of calls ("w7xyz" -> "xyz"):
    its spectra were too short, and one bad symbol threw away what came before it."""
    assert _perfect("6", -10, 12) >= 10           # (6 before)
    assert _perfect("4.5", -12, 12) >= 11


def test_one_misread_symbol_does_not_cost_the_start_of_a_message():
    d = fsqdec.Demod("6")
    step = d.symlen
    d.t, spot = 0, 0

    def heard(gap):
        """A symbol `gap` symbol lengths after the last one, as _look sees it."""
        nonlocal spot
        d.t += int(gap * step)
        spot = (spot + 5) % fsqenc.NTONES
        k = 40 + round(spot * fsqenc.SPACING / d.bin_hz)
        d.run_hz, d.run_n = (d.lo + k) * d.bin_hz, fsqdec.HITS - 1
        band = np.full(fsqdec.NFFT // 2 + 1, 1.0)
        band[d.lo + k] = 1e6
        d.recent = []
        real, np.fft.rfft = np.fft.rfft, lambda x, n: np.sqrt(band)
        try:
            d._look(np.zeros(d.winlen))
        finally:
            np.fft.rfft = real

    heard(1)                                      # first tone: nothing to step from
    heard(1)
    start = d.run_from
    for gap in (1, 1, 1, 2, 1, 1):                # one symbol missed on the way
        heard(gap)
    assert d.run_from == start
    for gap in (0.3, 0.6, 1.7, 0.4, 2.3, 0.5, 0.4):   # noise: off the beat again and again
        heard(gap)
    assert d.run_from > start


def test_snr_estimate_is_close_at_the_fast_speeds():
    for baud in ("4.5", "6"):
        chars = _decode(_noisy(fsqenc.synth(MSG, baud), -5, seed=2), baud)
        est = np.median([c["snr"] for c in chars if c["snr"] is not None])
        assert abs(est + 5) <= 1.5, (baud, est)


def test_all_speeds_back_to_back_messages_at_different_speeds():
    x = np.concatenate([_noisy(fsqenc.synth(MSG, "6"), -5, seed=1), _noisy(fsqenc.synth(MSG, "1.5"), -5, seed=2)])
    chars = _decode_all(x)
    # both complete (a stray character after a message's end mark does no harm)
    assert _text(chars).count(MSG.strip()) == 2, _text(chars)
    assert len(_text(chars)) <= 2 * len(MSG) + 4, _text(chars)
    bauds = [c["baud"] for c in chars]
    assert bauds[0] == "6" and bauds[-1] == "1.5" and bauds == sorted(bauds, key=lambda b: b != "6"), bauds


def test_all_speeds_noise_alone_gives_nothing():
    rng = np.random.default_rng(8)
    assert _text(_decode_all(rng.normal(0, 2000, fsqenc.FS * 120))) == ""


def test_regions_and_dials():
    assert bands.region({"cont": "NA", "itu": "8", "country": "United States"}) == 2
    assert bands.region({"cont": "OC", "itu": "61", "country": "Hawaii"}) == 2
    assert bands.region({"cont": "EU", "itu": "27", "country": "England"}) == 1
    assert bands.region({"cont": "AS", "itu": "39", "country": "Israel"}) == 1
    assert bands.region({"cont": "AS", "itu": "45", "country": "Japan"}) == 3
    assert bands.region({"cont": "OC", "itu": "59", "country": "Australia"}) == 3
    assert bands.region(None) is None
    assert bands.dials(2) == {"80m": 3_592_500, "40m": 7_102_500, "30m": 10_141_500}
    assert bands.dials(1)["40m"] == 7_042_500 and bands.dials(3)["80m"] == 3_578_500
    assert bands.dials(3)["30m"] == 10_147_500 and bands.dials(1)["30m"] == 10_142_500
    assert bands.dials(None) == {}


def test_live_receiver_end_to_end():
    """FsqRx reading the engine's recording, a chunk at a time."""
    audio = (_noisy(fsqenc.synth(MSG, "3"), -5, seed=9, pad=1.0) * 3000).astype(np.int16)
    sent, fed = [], {"n": 0}

    def since(i):
        return audio[i:fed["n"]], fed["n"]

    async def send(obj):
        sent.append(obj["m"])

    async def run():
        rx = FsqRx(since, lambda: fed["n"], lambda: ("test", None), send)
        rx.pos = 0
        while fed["n"] < len(audio):
            fed["n"] = min(len(audio), fed["n"] + 3000)
            await rx._step()
        await rx._emit(rx.asm.close())
        return rx

    rx = asyncio.run(run())
    msgs = [m for m in sent if m["type"] == "msg"]
    assert len(msgs) == 1 and msgs[0]["from"] == "KR1TTR" and msgs[0]["to"] == "W1AW", msgs
    assert msgs[0]["baud"] == "3"
    assert _errors(TEXT, msgs[0]["text"]) < 0.05, msgs[0]
    assert list(rx.history) == msgs


def _engine(demo=False):
    import json
    import os
    from _common import scratch_dir
    from procyon.engine import Engine

    async def noop(*a, **k):
        return None

    folder = scratch_dir("fsq")
    with open(os.path.join(folder, "settings.json"), "w") as f:
        json.dump({"mycall": "K1ABC", "mygrid": "FN42", "rig_enabled": False, "dial_hz": 7_104_000}, f)
    e = Engine(folder, force_demo=demo)
    for name in ("restart_audio", "_configure_udp", "push_state", "_kick_remote_clients"):
        setattr(e, name, noop)
    e.sent = []

    async def broadcast(obj):
        e.sent.append(obj)
    e.broadcast = broadcast
    e.toasts = []
    e.toast = lambda text, kind="info": e.toasts.append(text)
    return e


def test_engine_fsq_listens_on_the_calling_frequency_without_transmitting():
    e = _engine()

    async def run():
        await e._fsq_on()
        try:
            assert e.fsq is not None and e.s["dial_hz"] == 7_102_500      # 7104 kHz FSQ for Region 2 (K1ABC)
            assert next(b for b in e.state()["bands"] if b["name"] == "30m")["hz"] == 10_141_500
            await e.command({"type": "cq"})
            await e.command({"type": "tx_enable", "on": True})
            assert not e.qso.tx_enabled and any("FSQ" in t for t in e.toasts), e.toasts
            await e.tune(True)
            assert e.tune_task is None
            await e.command({"type": "fsq_freq", "hz": 1650})
            assert e.fsq.center == 1650 and e.s["fsq_freq"] == 1650       # remembered for next time
            welcome = await e.command({"type": "fsq", "on": True})        # a screen (re)opening
            assert welcome["m"]["type"] == "hello" and welcome["m"]["center"] == 1650
        finally:
            await e.command({"type": "fsq", "on": False})
        assert e.fsq is None and e.s["dial_hz"] == 7_074_000              # back on FT8's frequency
    asyncio.run(run())


def test_engine_one_of_js8_and_fsq_at_a_time():
    e = _engine()

    async def run():
        await e._fsq_on()
        await e._js8_on()
        assert e.js8 is not None and e.fsq is None
        await e._fsq_on()
        assert e.fsq is not None and e.js8 is None
        await e._fsq_off()
    asyncio.run(run())


def test_engine_fsq_not_on_the_demo_band():
    e = _engine(demo=True)

    async def run():
        await e._fsq_on()
        assert e.fsq is None and e.sent[-1]["m"].get("demo"), e.sent
    asyncio.run(run())


def test_all_speeds_no_noise_shown_before_a_slow_message():
    """Noise before a signal mustn't come out with it when its speed is picked."""
    for seed in range(3):
        for baud in ("1.5", "2"):
            got = _text(_decode_all(_noisy(fsqenc.synth(MSG, baud), -3, seed=seed, pad=8.0)))
            assert got.lstrip(" \n").startswith("kr1ttr:"), (seed, baud, got[:30])


def test_recording_what_fsq_hears():
    import os
    import wave
    from _common import scratch_dir
    folder = os.path.join(scratch_dir("fsqrec"), "fsq-recordings")
    audio = (np.random.default_rng(0).normal(0, 1000, fsqenc.FS * 3)).astype(np.int16)

    async def send(obj):
        pass

    async def run():
        rx = FsqRx(lambda i: (audio[i:], len(audio)), lambda: len(audio), lambda: ("test", None), send)
        rx.record_dir, rx.dial = folder, (lambda: 10_141_500)
        rx.pos = 0
        await rx._step()
        await rx.stop()

    asyncio.run(run())
    files = os.listdir(folder)
    assert len(files) == 1 and files[0].endswith("-10141.5kHz.wav"), files
    with wave.open(os.path.join(folder, files[0])) as w:
        assert (w.getframerate(), w.getnframes()) == (fsqenc.FS, len(audio))


def _rx_messages(audio, squelch=None):
    """Run audio through FsqRx (as the engine would) -> (messages, level updates)."""
    audio = (audio * 3000).astype(np.int16)
    sent, fed = [], {"n": 0}

    async def send(obj):
        sent.append(obj["m"])

    async def run():
        rx = FsqRx(lambda i: (audio[i:fed["n"]], fed["n"]), lambda: fed["n"], lambda: ("test", None), send,
                   squelch=squelch)
        rx.pos = 0
        while fed["n"] < len(audio):
            fed["n"] = min(len(audio), fed["n"] + 3000)
            await rx._step()
        await rx._emit(rx.asm.close())

    asyncio.run(run())
    return [m for m in sent if m["type"] == "msg"], [m["snr"] for m in sent if m["type"] == "level"]


def test_squelch_hides_signals_below_it_and_the_meter_follows():
    weak = _noisy(fsqenc.synth(MSG, "3"), -10, seed=21, pad=1.0)
    strong = _noisy(fsqenc.synth(MSG, "3"), 0, seed=22, pad=1.0)
    assert len(_rx_messages(weak)[0]) == 1                       # squelch off: heard
    assert _rx_messages(weak, squelch=-5)[0] == []               # under the squelch: nothing shown
    msgs, levels = _rx_messages(strong, squelch=-5)
    assert len(msgs) == 1 and msgs[0]["from"] == "KR1TTR", msgs  # over it: shown
    assert min(levels) < -12 and max(levels) > -3, (min(levels), max(levels))   # noise, then the signal


def test_engine_squelch_setting_is_remembered():
    e = _engine()

    async def run():
        await e._fsq_on()
        try:
            await e.command({"type": "fsq_squelch", "db": -9})
            assert e.fsq.squelch == -9 and e.s["fsq_squelch"] == -9
            assert e.fsq.hello()["squelch"] == -9
            await e.command({"type": "fsq_squelch", "db": None})
            assert e.fsq.squelch is None and e.s["fsq_squelch"] is None
        finally:
            await e._fsq_off()
    asyncio.run(run())


def test_a_damaged_call_is_repaired_with_its_check():
    from procyon.fsq.rx import repair_call
    # heard on 30 m: W1UVX's sounding with its start lost ("w" missing, or read as "j")
    for raw in ("1uvx:1c   \b  ", "j1uvx:1c   \b  ", "e j1uvx:1c   \b  "):
        info = {}
        assert split_message(raw, (), info) == ("W1UVX", "", ""), raw
        assert info == {"repaired": True}
    assert split_message("uvx:1c   \b  ", {"w1uvx"})[0] == "W1UVX"   # more lost: only with a call heard before
    assert repair_call("uvx", "1c") is None
    # chat mode (no "\b" end): text after the call that looks like a check is left alone
    assert split_message("k1abc:de w1aw hi\n ") == ("K1ABC", "", "de w1aw hi")


def test_soundings_are_marked():
    asm = Assembler()
    msgs = [m for k, m in _feed(asm, fsqenc.message("wa1yzn", "")) if k == "msg"]
    assert len(msgs) == 1 and msgs[0]["from"] == "WA1YZN" and msgs[0]["sounding"], msgs
