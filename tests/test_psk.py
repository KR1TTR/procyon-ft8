"""PSK31 receive (ProcyonEX, offline so far): the alphabet, weak and drifting
signals, a full band read all at once, and nothing made up from noise."""
import difflib

import numpy as np

import _common  # noqa: F401 - puts Procyon on the path

from procyon.psk import pskdec, pskenc, varicode

FS = pskenc.FS
MSG = "CQ CQ de K1ABC K1ABC pse k. Quick brown fox, 0123456789 times!"


def _noise(n, snr_db, seed):
    """White noise that makes a full-level signal this strong in 2500 Hz."""
    return np.random.default_rng(seed).normal(0, np.sqrt(0.375 / 10 ** (snr_db / 10) * (FS / 2) / 2500), n)


def _read(x, chunk=3000):
    """-> {signal number: [Hz, text, dB]}"""
    band, got = pskdec.Band(), {}
    for i in range(0, len(x), chunk):
        for c in band.feed(x[i:i + chunk]):
            g = got.setdefault(c["id"], [0, "", 0])
            g[0], g[1], g[2] = c["hz"], g[1] + c["ch"], c["snr"]
    return got


def _padded(x, sec=2.0):
    p = np.zeros(int(sec * FS))
    return np.concatenate([p, x, p])


def test_alphabet_round_trip():
    text = "".join(map(chr, range(128)))
    assert len(varicode.DECODE) == 128 and not any("00" in c for c in varicode.DECODE)
    dec = varicode.Decoder()
    assert "".join(dec.push(b == "1") for b in varicode.encode(text)) == text
    # known codes: the common letters are the short ones
    assert [varicode.ENCODE[c] for c in " etE0"] == ["1", "11", "101", "1110111", "10110111"]


def test_reads_a_signal_from_strong_to_weak():
    for snr in (20, 0, -8):
        x = _padded(pskenc.synth(MSG, 1003.3))
        got = _read(x + _noise(len(x), snr, 1))
        assert [g[1].strip() for g in got.values()] == [MSG], (snr, got)
        hz, _, db = next(iter(got.values()))
        assert abs(hz - 1003.3) < 1.5 and abs(db - snr) <= 3, (snr, hz, db)


def test_finds_a_weak_cq():
    # real ones like this (K6WMD, ON4VT, 2026-12-31) were missed: found too late or not at all
    text, right = "CQ CQ CQ de K1ABC K1ABC K1ABC pse k", 0
    for seed in range(6):
        x = _padded(pskenc.synth(text, 1000 + 61 * seed, lead=16))
        got = "".join(g[1] for g in _read(x + _noise(len(x), -12, seed)).values())
        same = difflib.SequenceMatcher(None, text, got, autojunk=False).get_matching_blocks()
        right += sum(m.size for m in same if m.size > 1)
    assert right >= 0.7 * 6 * len(text), right


def test_follows_drift_and_a_sound_card_that_runs_a_little_off():
    t = np.arange(len(pskenc.synth(MSG * 2, 0))) / FS
    x = pskenc.synth(MSG * 2, 1200.0)
    from numpy.fft import fft, ifft
    X = fft(x)
    X[len(x) // 2:] = 0
    x = np.real(2 * ifft(X) * np.exp(1j * np.pi * 0.3 * t * t))             # 0.3 Hz per second
    x = np.interp(np.arange(0, len(x) - 1, 1.0002), np.arange(len(x)), x)    # 200 ppm
    x = _padded(x)
    got = _read(x + _noise(len(x), 3, 2))
    assert any(MSG * 2 in g[1] for g in got.values()), got


def test_reads_every_signal_at_once():
    want = {600: "one de k1abc hello there", 700: "two de w7xyz good evening", 1500.5: "three de n0xx nice signal",
            2411: "four de ve3zz cold tonight"}
    x = np.zeros(FS * 13)
    for j, (hz, text) in enumerate(want.items()):
        s = pskenc.synth(text, hz) * (1, 0.3, 0.5, 2)[j]
        x[6000 * (j + 1):][:len(s)] += s
    got = _read(x + _noise(len(x), 5, 3))
    assert len(got) == 4, got
    for hz, text in want.items():
        assert any(abs(g[0] - hz) < 3 and text in g[1] for g in got.values()), (hz, got)


def test_nothing_from_noise_a_steady_tone_or_morse():
    n = FS * 40
    t = np.arange(n) / FS
    keyed = np.repeat(np.random.default_rng(4).integers(0, 2, n // 720 + 1), 720)[:n]
    for x in (np.zeros(n), np.cos(2 * np.pi * 900 * t), keyed * np.cos(2 * np.pi * 900 * t)):
        got = _read(x + _noise(n, 5, 5))
        assert sum(len(g[1]) for g in got.values()) <= 3, got


def test_a_very_strong_signal_gives_no_ghosts():
    x = _padded(pskenc.synth(MSG, 1500))
    got = _read(x + _noise(len(x), 45, 6))
    assert [g[1].strip() for g in got.values()] == [MSG], got


def test_no_junk_from_olivia_or_psk63():
    # hopping among 8 tones, like Olivia 8/250
    rng, n = np.random.default_rng(7), 1000
    shape, x = np.hanning(769)[:-1], np.zeros((n + 2) * 384)
    for i in range(n):
        hz = 1000 + (rng.integers(8) - 3.5) * 31.25
        x[i * 384:i * 384 + 768] += shape * np.cos(2 * np.pi * hz * np.arange(768) / FS + rng.uniform(0, 6.28))
    # PSK63: PSK31 played at twice the speed
    fast = pskenc.synth("CQ CQ CQ de K1ABC K1ABC\rthe rig here runs 30 watts, name Bob, qth Ohio ok?\r" * 4, 550, fs=FS // 2)
    for sig in (x, fast):
        sig = _padded(sig)
        got = _read(sig + _noise(len(sig), 15, 8))
        assert not "".join(g[1] for g in got.values()), got


def test_no_junk_from_a_weak_wobbly_carrier():
    # no text on it, but noise turns its phase now and then: short characters far apart
    n = FS * 40
    for seed in (1, 2, 3):
        steps = np.random.default_rng(seed).normal(0, 0.25, n // 1200 + 1)
        wobble = np.interp(np.arange(n), np.arange(len(steps)) * 1200, np.cumsum(steps))
        got = _read(np.cos(2 * np.pi * 1200 * np.arange(n) / FS + wobble) + _noise(n, -9, seed + 20))
        assert not "".join(g[1] for g in got.values()), got


def test_slow_typing_is_all_read():
    # over a second of turning over after every letter: idling, not a bare carrier
    text = "name is bob"
    x = _padded(pskenc.synth(text, 1300, pause=40))
    got = _read(x + _noise(len(x), 0, 11))
    assert text in "".join(g[1] for g in got.values()), got
