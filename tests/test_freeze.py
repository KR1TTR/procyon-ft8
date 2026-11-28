"""1.0.3 (Jim KE8EON, Windows): the waterfall froze for good, often around
transmitting or changing band, until Procyon was restarted.

- When the audio input stopped, Procyon never started it again.
- On Windows/Mac the input was declared dead when Procyon itself was held up
  for 5 seconds, even though the sound card kept delivering audio.
- A slow radio held up the cycle timing while Procyon waited for its answer.
"""

import asyncio
import threading
import time

import numpy as np

import _common  # noqa: F401 - sets up the path and a no-sound engine

from procyon import audio, engine
from test_engine import _engine


class FlakySound:
    """An input that stops once, then works."""
    name = "fake"

    def __init__(self):
        self.starts = 0
        self.refreshed = 0

    def resolve(self, name, kind):
        return name

    def refresh(self):
        self.refreshed += 1

    async def capture(self, device, on_audio):
        self.starts += 1
        if self.starts == 1:
            raise RuntimeError("no audio arriving from Line In")
        while True:
            await on_audio(np.zeros(600, np.int16), time.time())
            await asyncio.sleep(0.05)


def test_a_stopped_audio_input_starts_again_by_itself():
    e, _ = _engine()
    e.audio = FlakySound()
    old = engine.AUDIO_RETRY_SEC
    engine.AUDIO_RETRY_SEC = 0.2

    async def run():
        task = asyncio.create_task(e._capture())
        await asyncio.sleep(0.1)
        assert "starting it again" in e.audio_error     # said so on screen
        await asyncio.sleep(0.5)
        task.cancel()

    try:
        asyncio.run(run())
    finally:
        engine.AUDIO_RETRY_SEC = old
    assert e.audio.starts == 2 and e.audio.refreshed == 1
    assert e.audio_error == "" and e.total > 0           # audio flowing again


def test_no_restart_in_the_middle_of_a_transmission():
    """Re-reading the sound devices closes every stream: wait for TX to end."""
    e, _ = _engine()
    e.audio = FlakySound()
    old = engine.AUDIO_RETRY_SEC
    engine.AUDIO_RETRY_SEC = 0.1

    async def run():
        e.tx_task = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(e._capture())
        await asyncio.sleep(0.6)
        assert e.audio.refreshed == 0 and e.audio.starts == 1
        e.tx_task = None
        await asyncio.sleep(0.6)
        task.cancel()

    try:
        asyncio.run(run())
    finally:
        engine.AUDIO_RETRY_SEC = old
    assert e.audio.refreshed == 1 and e.audio.starts == 2


class FakeSd:
    """Enough of the sounddevice module for PortAudio.capture: a sound card
    that delivers 50 ms blocks from its own thread (or nothing, if silent)."""

    def __init__(self, silent=False):
        self.silent = silent

    def query_devices(self, dev=None, kind=None):
        info = {"name": "Line In", "default_samplerate": 12000, "hostapi": 0,
                "max_input_channels": 1, "max_output_channels": 0}
        return info if kind else [info]

    def query_hostapis(self, i=None):
        api = {"name": "MME"}
        return api if i is not None else [api]

    @property
    def default(self):
        class D:
            hostapi = 0
        return D()

    def InputStream(self, callback=None, blocksize=600, **k):   # noqa: N802 - sounddevice's name
        sd = self

        class Stream:
            def __enter__(self):
                self.on = True

                def run():
                    while self.on:
                        if not sd.silent:
                            callback(np.zeros((blocksize, 1), np.float32), blocksize, None, None)
                        time.sleep(0.05)
                threading.Thread(target=run, daemon=True).start()
                return self

            def __exit__(self, *a):
                self.on = False

        return Stream()


def _portaudio(silent):
    a = object.__new__(audio.PortAudio)
    a.sd = FakeSd(silent)
    return a


def test_procyon_being_held_up_doesnt_kill_the_audio_input():
    """Procyon busy for 5.5 s (past the 5 s limit) while the sound card keeps
    delivering: the input must carry on. 1.0.2 gave up here, for good."""
    got = []

    async def on_audio(x, t):
        got.append(len(x))

    async def run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.3, time.sleep, audio.AUDIO_SILENT_SEC + 0.5)
        task = asyncio.create_task(_portaudio(False).capture("Line In", on_audio))
        await asyncio.sleep(audio.AUDIO_SILENT_SEC + 1.5)
        assert not task.done(), task.exception()   # still recording
        task.cancel()

    asyncio.run(run())
    assert got


def test_a_silent_sound_card_is_still_noticed():
    old = audio.AUDIO_SILENT_SEC
    audio.AUDIO_SILENT_SEC = 0.5

    async def on_audio(x, t):
        pass

    async def run():
        await asyncio.wait_for(_portaudio(True).capture("Line In", on_audio), 5)

    try:
        asyncio.run(run())
        raise AssertionError("should have stopped")
    except RuntimeError as err:
        assert "no audio arriving" in str(err)
    finally:
        audio.AUDIO_SILENT_SEC = old


class SlowRig:
    """A radio that takes 3 s to answer (slow CAT, or switched off)."""
    enabled = True
    up = True
    freq = 14_074_000
    error = ""
    connected = True

    async def poll(self):
        await asyncio.sleep(3)


def test_a_slow_radio_doesnt_hold_up_the_timing():
    e, _ = _engine()
    e.rig = SlowRig()
    ticks = []
    e.qso.watchdog = lambda: ticks.append(time.monotonic())

    async def run():
        task = asyncio.create_task(e._scheduler())
        await asyncio.sleep(1.0)
        task.cancel()
        if getattr(e, "poll_task", None):
            e.poll_task.cancel()

    asyncio.run(run())
    assert len(ticks) > 10, f"timing loop ran only {len(ticks)} times in 1 s"


def test_only_procyon_s_own_leftover_rigctld_is_stopped():
    """A rigctld left from a force-closed Procyon holds the COM port and locks
    the files an update replaces. Only one started from Procyon's own Hamlib
    folder may be stopped - never WSJT-X's or another program's."""
    from _common import scratch_dir
    from procyon import system
    folder = scratch_dir("hamlib")
    assert system.leftover_rigctld_command(folder) is None or system.IS_WINDOWS   # Windows only
    old = system.IS_WINDOWS
    system.IS_WINDOWS = True
    try:
        cmd = system.leftover_rigctld_command(folder)
        assert system.leftover_rigctld_command(folder + "-missing") is None
    finally:
        system.IS_WINDOWS = old
    script = cmd[-1]
    assert cmd[0] == "powershell" and "Get-Process rigctld" in script
    assert f"-like '{folder}/*'" in script.replace("\\", "/") and "Stop-Process" in script
