"""Procyon engine: audio capture, T/R timing, waterfall, decoding (WSJT-X jt9),
transmit, rig control and QSO automation."""

import asyncio
import collections
import datetime as dt
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import wave

import numpy as np

from . import ft4, ft8, pack77
from . import AUTHORS, RELEASE_DATE, __version__
from .audio import choose_backend
from .auth import PIN_RE, Auth, lan_addresses
from .demo import DemoBand
from .geo import (BANDS, DEMO_MARK, DEMO_MARKS, Cty, Logbook, band_of, distance_bearing, grid_to_latlon,
                  strip_demo_mark, utc_now)
from .qso import Qso
from . import countryfiles, logimport, newversion, pota, uploads, wrl, wsjtx_install
from .radio_detect import blocked_ports, detect_radios, test_rig
from .setup_help import hamlib_rigs, import_wsjtx
from .system import BUNDLED_CTY, NO_WINDOW, find_cty, find_tool, serial_ports, tools
from .udp import WsjtxUdp
from .js8.rx import JS8_DIALS, SPEEDS as JS8_SPEEDS, Js8Rx
from .js8 import tx as js8tx
from .js8.auto import AutoReply as Js8Auto, IDLE_SEC as JS8_IDLE_SEC, base as js8auto_base, is_call as js8auto_is_call
from .fsq.rx import FsqRx
from .fsq import bands as fsq_bands
from .psk import logfill as psk_logfill, rx as psk_rx, tx as psk_tx
from .rig import Rig

log = logging.getLogger("procyon")

FS = 12000
# The modes: each module has the timing (PERIOD, TX_START, DECODE_AT...) and
# its own encode() and synth(). Messages are packed the same way in both.
MODES = {"FT8": ft8, "FT4": ft4}
RING_SEC = 45
FFT_N = 4096
WF_HOP = 1500             # 8 waterfall rows per second
WF_BINS = int(4000 / (FS / FFT_N))   # 0 - 4000 Hz; the UI shows the range the user picks

DEFAULTS = {
    "mycall": "", "mygrid": "", "myname": "", "audio_in": "", "audio_out": "",
    "tx_level": 35, "tx_watts": "", "depth": 2, "decoder": "procyon", "demo": False, "ptt": "cat",
    "rig_enabled": False, "rig_host": "127.0.0.1", "rig_port": 4532,
    "rig_spawn": False, "rig_model": "", "rig_device": "", "rig_baud": "",
    "mode": "FT8",                   # FT8 or FT4 (the switch next to the band)
    "rig_mode": "data",              # what to put the radio in for FT8: data, usb, or none
    "wf_start": 0, "wf_end": 3000,   # waterfall range in Hz, to match the radio's filter
    "log_reports_in_comment": False,  # add "FT8 Sent: -05 Rcvd: -12" to log comments
    "team_badges": True,             # raccoon next to Procyon's developer and testers
    "units": "auto",                 # distances: "auto" (from your callsign), "km" or "mi"
    "export_new_only": False,        # Export ADIF gives only QSOs not exported before
    "auto_quit": True,               # stop Procyon a minute after its last browser tab closes
    "update_check": True,            # ask GitHub once a day whether a newer Procyon is out
    "clock_sync": "computer",        # Procyon's timing: "computer" clock as is, "auto" band sync, "manual" band sync
    "dial_hz": 14_074_000, "tx_freq": 1500, "rx_freq": 1500,
    "remote_enabled": False, "remote_pin_hash": "",
    # WSJT-X compatible UDP for GridTracker, JTAlert, loggers (WSJT-X defaults)
    "udp_enabled": True, "udp_host": "127.0.0.1", "udp_port": 2237, "udp_accept": True,
    # online logbooks, uploaded on a click (Settings → Logbook)
    "qrz_key": "", "wrl_key": "", "lotw_location": "",
    # POTA activation (QSO panel → POTA): parks, where from, when
    "pota_active": False, "pota_parks": [], "pota_grid": "", "pota_state": "",
    "pota_start": "", "pota_end": "",
    # FSQ (listen only): receive frequency, set on the FSQ screen
    "fsq_freq": 1500, "fsq_squelch": None,
}
SECRETS = ("remote_pin_hash", "qrz_key", "wrl_key")   # never sent to the browser
LOCAL_ONLY = ("remote_", "qrz_key", "wrl_key", "lotw_")  # only the computer running Procyon changes these
POTA_KEYS = ("pota_active", "pota_parks", "pota_grid", "pota_state", "pota_start", "pota_end")
OWN_COMMANDS = ("pota_", "mode", "fsq_")   # changed by their own commands, not the Settings form

# Band clock check: each decode's DT says how early/late that station arrived
# by our clock. One station's clock may be off, but the median over many is a
# good stand-in for "the band's time" - so it shows how far off ours is,
# without internet or GPS.
DECODE_LOG_SEC = 600      # how often the decode timing goes into procyon.log
AUDIO_RETRY_SEC = 5        # how often to look again for an unplugged audio input
CLOCK_WINDOW_SEC = 120     # stations heard in the last two minutes
CLOCK_MIN_STATIONS = 8     # fewer than this: not enough to judge
CLOCK_MAX_DT = 2.0         # ignore wild values (a station whose clock is way off)
CLOCK_MAX_OFFSET = 2.5     # the decoder can't see further than this anyway
CLOCK_SYNC_MODES = ("computer", "auto", "manual")

LINE_RE = re.compile(r"^\d{4,6}\s+(-?\d+)\s+(-?\d+\.\d)\s+(\d+)\s+[~+]\s+(.+?)\s*$")   # ~ FT8, + FT4

# Long/unusual callsigns (3E40CDW, P4/WE9V) are sent as short codes, shown as
# <...> unless the decoder has heard the full call. jt9 forgets between runs, so
# each run first decodes a "reminder" recording of the ones heard so far.
LONG_CALLS_MAX = 40
# Procyon's own decoder: stations heard lately are looked for again (their
# last spot and message), for KNOWN_MAX_AGE seconds; same band and mode only.
KNOWN_MAX_AGE = 180
HASHES_MAX = 5000         # callsigns kept for showing hashed <CALL>s
PRIMER_TIME = "000003"    # the reminder's time: never a cycle start (FT8 or FT4), so easy to drop


class Engine:
    def __init__(self, data_dir: str, force_demo=False):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.settings_path = os.path.join(data_dir, "settings.json")
        self.s = dict(DEFAULTS)
        if os.path.exists(self.settings_path):
            saved = json.load(open(self.settings_path))
            self.s.update(saved)
            if "miles" in saved:   # 0.9.20 had an on/off switch; "on" was a deliberate choice
                if "units" not in saved:
                    self.s["units"] = "mi" if saved["miles"] else "auto"
                self.s.pop("miles")
        # The demo band never carries over: every launch starts live, unless
        # started with --demo (e.g. the Windows "DEMO ONLY" launcher).
        self.s["demo"] = bool(force_demo)
        # A POTA activation belongs to the band it was started on: the demo
        # band's practice activation is kept apart (saved under "pota_demo")
        # and never tags real QSOs. self._pota_other holds the side not in use.
        demo_pota = self.s.pop("pota_demo", None)
        self._pota_other = {k: DEFAULTS[k] for k in POTA_KEYS}
        if isinstance(demo_pota, dict):
            self._pota_other.update({k: v for k, v in demo_pota.items() if k in POTA_KEYS})
        if self.s["demo"]:
            self._swap_pota()
        if self.s["mode"] not in MODES:
            self.s["mode"] = "FT8"
        self.auth = Auth(data_dir)
        self.port = 8073
        self.on_remote_change = None   # set by the server: start/stop listening on the network
        self.on_quit = None            # set by the server: stop Procyon (the Quit button)
        self.udp = WsjtxUdp(on_reply=self._udp_reply, on_halt=self._udp_halt)
        self.cty = Cty(find_cty(data_dir))
        self.cty_updating = False       # "Update country data" is running
        self._migrate_demo_qsos()
        self.logbook = self._open_logbook()
        self.grids_path = os.path.join(data_dir, "grids.json")
        self._load_grids()
        self.rig = Rig()
        self._installing = False
        self.uploading = set()          # services with an upload in progress
        self.importing = False          # a logbook import is running
        self.tqsl = None   # LoTW off (0.9.60): was uploads.find_tqsl()
        self.qso = Qso(self._log_qso, self.toast)
        self._set_station()
        self.demo = DemoBand(self.m)
        self.clients = set()
        self._ever_connected = False   # a tab has been open at least once
        self._alone_task = None
        self.history = collections.deque(maxlen=80)   # recent decode batches
        self._dec_times, self._dec_logged = [], time.monotonic()   # see _note_decode_time
        self.tmp = tempfile.mkdtemp(prefix="procyon-")
        self.long_calls = collections.OrderedDict()   # heard in full, newest last
        self.known = {}                 # own decoder: call -> where/what we last heard it
        self.hashes = pack77.Hashes()   # own decoder: full calls behind hashed <CALL>s
        self._jt9_missing_logged = False
        self.clock_dts = {}         # band clock check: sender -> (time heard, DT by the computer's clock)
        # Band sync: how far the computer's clock is ahead of the band's.
        # Procyon's own timing (cycles, decoding, transmit) runs on
        # computer time minus this; the computer's clock itself is never changed.
        self.clock_offset = 0.0
        self._clock_logged = None
        self._primer = ((), "", "")                     # (calls, mode, reminder .wav)
        # audio ring buffer
        self.ring = np.zeros(RING_SEC * FS, np.int16)
        self.total = 0
        self.t0 = None
        self.since_wf = 0
        self.noise_floor = None
        self.level_db = -99.0
        self._level_acc = []
        self.audio = choose_backend()
        self.rx_task = None
        self.audio_error = ""
        # timing
        self.last_decoded = 0
        self.decoding = False
        self.tx_periods = set()
        self._band = band_of(int(self.s["dial_hz"]))   # the band last seen (see _new_band)
        self.tx_task = None
        self.tx_info = None
        self.newer = None             # {"version", "url"} when a newer release is out
        self.tune_task = None
        self.poll_task = None
        self._halt = asyncio.Event()
        self._warned = ""
        # JS8 (ProcyonEX): a Js8Rx while JS8 is picked, else None. While it
        # runs, FT8/FT4 decoding pauses and FT8/FT4 can't transmit. js8tx
        # sends what the user types (only on Send), through _play - and the
        # automatic answers js8auto decides on (SNR? always; heard heartbeats
        # only when switched on - off at every start - and the user is here).
        self.js8 = None
        self.js8tx = None
        self.js8auto = Js8Auto()
        self.js8_freq = 1500              # the chat screen's TX mark (Hz): where SNR? answers go
        self._js8_auto_n = 0
        # FSQ (ProcyonEX, listen only): an FsqRx while FSQ is picked, else None.
        # Like JS8 it pauses FT8/FT4 decoding and blocks transmitting. Only one
        # of JS8 and FSQ runs at a time.
        self.fsq = None
        # PSK31 (ProcyonEX): a PskRx while PSK31 is picked, else None; the same rules.
        # psktx sends what the user types (only on Send), through _play.
        self.psk = None
        self.psktx = None

    @property
    def other_mode(self):
        """The mode listening in place of FT8/FT4, or None."""
        return "JS8" if self.js8 is not None else "FSQ" if self.fsq is not None else "PSK31" if self.psk is not None else None

    # ------------------------------------------------------------ plumbing

    async def start(self):
        self._guess_devices()
        await self.rig.configure(self.s)
        await self.restart_audio()
        await self._configure_udp()
        asyncio.create_task(self._scheduler())
        asyncio.create_task(self._watch_releases())
        if self._decoder() == "procyon":
            self.start_decoder()

    def _guess_devices(self):
        """Default to the first USB codec - usually the radio interface."""
        for key, kind in (("audio_in", "in"), ("audio_out", "out")):
            if not self.s[key]:
                try:
                    self.s[key] = self.audio.guess(kind)
                except Exception:  # noqa: BLE001 - no sound system: leave it to Settings
                    pass

    def _open_logbook(self):
        """Demo mode keeps its own logbook so simulated QSOs never mix with real ones."""
        name = "procyon_demo_log.adi" if self.s["demo"] else "procyon_log.adi"
        return Logbook(os.path.join(self.data_dir, name))

    def _migrate_demo_qsos(self):
        """Move demo QSOs logged by older versions out of the real logbook."""
        real = Logbook(os.path.join(self.data_dir, "procyon_log.adi"))
        moved = real.take(lambda q: q.get("comment", "").startswith(DEMO_MARKS))
        if moved:
            demo = Logbook(os.path.join(self.data_dir, "procyon_demo_log.adi"))
            for q in moved:
                demo.add(q)
            log.info("moved %d demo QSO(s) to the demo logbook", len(moved))

    def _swap_pota(self):
        """Switch between the real and the demo band's POTA activation."""
        mine = {k: self.s[k] for k in POTA_KEYS}
        self.s.update(self._pota_other)
        self._pota_other = mine

    def save(self):
        out = dict(self.s)
        here = {k: self.s[k] for k in POTA_KEYS}
        live, demo = (self._pota_other, here) if self.s["demo"] else (here, self._pota_other)
        out.update(live)            # the real activation keeps the old setting names
        out["pota_demo"] = demo
        with open(self.settings_path, "w") as f:
            json.dump(out, f, indent=2)

    async def broadcast(self, obj):
        msg = json.dumps(obj)
        for ws in list(self.clients):
            try:
                await ws.send_str(msg)
            except Exception:  # noqa: BLE001
                self.clients.discard(ws)

    async def broadcast_bin(self, data: bytes):
        for ws in list(self.clients):
            try:
                await ws.send_bytes(data)
            except Exception:  # noqa: BLE001
                self.clients.discard(ws)

    def toast(self, text, kind="info"):
        asyncio.get_event_loop().create_task(
            self.broadcast({"type": "toast", "text": text, "kind": kind}))

    @property
    def m(self):
        """The mode in use: the ft8 or ft4 module."""
        return MODES[self.s["mode"]]

    @property
    def dial(self):
        if self.rig.enabled and self.rig.connected and self.rig.freq:
            return self.rig.freq
        return int(self.s["dial_hz"])

    def state(self):
        dx = self.qso.dxcall
        if dx and not self.qso.dxgrid and self.grids.get(dx):
            self.qso.dxgrid = self.grids[dx]
        info = self._station_info(dx, self.qso.dxgrid) if dx else {}
        return {
            "type": "state",
            "settings": {k: v for k, v in self.s.items() if k not in SECRETS},
            "home": self._home(),
            "export": {"new_only": self.s["export_new_only"], "pending": len(self._not_exported())},
            "qrz_key_set": bool(self.s["qrz_key"]), "wrl_key_set": bool(self.s["wrl_key"]), "tqsl_found": bool(self.tqsl),
            "uploads": self._upload_status(),
            "pota": self._pota_status(),
            "remote": {"enabled": self.s["remote_enabled"], "pin_set": bool(self.s["remote_pin_hash"]),
                       "urls": [f"http://{a}:{self.port}/" for a in lan_addresses()]},
            "audio": {"running": self.rx_task is not None and not self.audio_error,
                      "error": self.audio_error, "level": round(self.level_db, 1)},
            "rig": {"enabled": self.rig.enabled, "connected": self.rig.connected, "answering": self.rig.answering,
                    "freq": self.rig.freq, "error": self.rig.error},
            "dial": self.dial, "band": band_of(self.dial),
            "bands": [{"name": b[0], "hz": self._band_dial(b)} for b in BANDS],
            "timing": {"mode": self.m.NAME, "period": self.m.PERIOD, "tx_start": self.m.TX_START,
                       "signal": self.m.SIGNAL_SEC, "decode_at": self.m.DECODE_AT, "width": self.m.WIDTH},
            "qso": {**self.qso.snapshot(), "info": info},
            "tx": self.tx_info, "tuning": self.tune_task is not None,
            "log": [{**e, **self._station_info(e["call"], e["grid"])}
                    for e in self.logbook.recent(50)],
            "qso_count": len(self.logbook.qsos),
            "tools": {k: bool(v) for k, v in tools().items()},
            "can_install_wsjtx": wsjtx_install.available(),
            "about": {"version": __version__, "date": RELEASE_DATE, "authors": AUTHORS},
            "update": self._updated_to(),
            "newer": self.newer if self.s["update_check"] else None,
            "clock": self._clock_status(),
            "js8": self.js8 is not None,
            "fsq": self.fsq is not None,
            "psk": self.psk is not None,
            "cty": {"version": self.cty.version, "found": bool(self.cty.path),
                    "source": self._cty_source(), "updating": self.cty_updating},
        }

    async def _watch_releases(self):
        """Once a day (and soon after start), ask whether a newer Procyon is out.
        Switching the setting on checks within a minute."""
        await asyncio.sleep(20)       # let start-up settle first
        last = 0.0
        while True:
            if self.s["update_check"] and time.time() - last >= newversion.CHECK_EVERY_SEC:
                last = time.time()
                rel = await newversion.latest()
                if rel:
                    newer = rel if newversion.is_newer(rel["version"]) else None
                    if newer and newer != self.newer:
                        log.info("new version check: Procyon %s is available (running %s)",
                                 newer["version"], __version__)
                    if newer != self.newer:
                        self.newer = newer
                        await self.push_state()
                else:
                    last -= newversion.CHECK_EVERY_SEC - 3600   # no answer: try again in an hour
            await asyncio.sleep(60)

    _VERSION_FILE = os.path.join(os.path.dirname(__file__), "__init__.py")
    _VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)

    def _updated_to(self):
        """The version now installed on disk, when it isn't the one running (an
        update was installed while Procyon was open) - else "". Read again only
        when the file changes."""
        try:
            mtime = os.stat(self._VERSION_FILE).st_mtime
            if mtime != getattr(self, "_disk_mtime", None):
                with open(self._VERSION_FILE, encoding="utf-8") as f:
                    m = self._VERSION_RE.search(f.read())
                self._disk_mtime, self._disk_version = mtime, m.group(1) if m else __version__
        except OSError:
            return ""
        return self._disk_version if self._disk_version != __version__ else ""

    async def push_state(self):
        await self.broadcast(self.state())
        self._udp_status()

    # ------------------------------------------- companion apps (WSJT-X UDP)

    async def _configure_udp(self):
        await self.udp.stop()
        self.udp.accept = bool(self.s["udp_accept"])
        # Paused in demo mode, so simulated stations never reach GridTracker etc.
        if self.s["udp_enabled"] and not self.s["demo"]:
            try:
                await self.udp.start(self.s["udp_host"] or "127.0.0.1", int(self.s["udp_port"] or 2237))
            except (OSError, ValueError) as e:
                self.toast(f"Couldn't start the GridTracker link: {e}", "warn")

    def _udp_status(self):
        q = self.qso
        self.udp.status({
            "dial": self.dial, "dx_call": q.dxcall,
            "report": ft8.fmt_report(q.snr) if q.dxcall else "", "mode": self.m.NAME,
            "period": int(self.m.PERIOD),
            "tx_enabled": q.tx_enabled, "transmitting": bool(self.tx_info),
            "decoding": self.decoding, "rx_df": int(self.s["rx_freq"]), "tx_df": int(self.s["tx_freq"]),
            "de_call": self.s["mycall"].upper(), "de_grid": self.s["mygrid"][:4].upper(),
            "dx_grid": q.dxgrid, "tx_message": q.msgs[q.next] if q.msgs else "",
        })

    def _udp_reply(self, r: dict):
        """A companion app asked to answer a decode (e.g. a click in GridTracker)."""
        for batch in reversed(self.history):
            for d in batch["items"]:
                if d["msg"] == r["msg"] and abs(d["freq"] - r["freq"]) <= 10:
                    if not self.s["mycall"]:
                        return
                    self.qso.reply(d)
                    self.s["rx_freq"] = d["freq"]
                    self.toast(f"Answering {d['p']['from'] or d['msg']} (requested by a companion app)", "info")
                    asyncio.get_event_loop().create_task(self.push_state())
                    return

    def _udp_halt(self):
        asyncio.get_event_loop().create_task(self.halt())
        asyncio.get_event_loop().create_task(self.push_state())

    # ---------------------------------------------------------------- audio

    async def restart_audio(self):
        if self.rx_task:
            self.rx_task.cancel()
            self.rx_task = None
        self.total, self.t0, self.audio_error = 0, None, ""
        self.demo.mycall = self.s["mycall"].upper()
        if self.s["demo"]:
            self.rx_task = asyncio.create_task(self._demo_reader())
        else:
            self.rx_task = asyncio.create_task(self._capture())

    def _device(self, kind: str) -> str | None:
        """The sound device to use for audio_in/audio_out, or None if the saved one
        isn't connected (the sound server would silently swap in another device,
        e.g. the computer's speakers or microphone)."""
        name = self.s["audio_in" if kind == "in" else "audio_out"]
        try:
            return self.audio.resolve(name, kind)
        except Exception:  # noqa: BLE001 - can't list devices: trust the name as before
            return name

    async def _capture(self):
        """Record from the audio input for as long as Procyon runs. If the input
        stops (a sound-card hiccup, RF getting into it, a USB device dropping
        out), say so and start it again a few seconds later - the waterfall
        and decoding come back by themselves."""
        while True:
            try:
                # A missing input would quietly record from another device: wait for
                # it instead (it may just be unplugged), checking every few seconds.
                while (dev := self._device("in")) is None:
                    msg = (f"The audio input “{self.s['audio_in']}” isn't connected. "
                           "Plug it in, or pick your radio's audio in Settings → Audio.")
                    if self.audio_error != msg:
                        self.audio_error = msg
                        log.warning("audio input not found: %s", self.s["audio_in"])
                        await self.push_state()
                    await asyncio.sleep(AUDIO_RETRY_SEC)
                if self.audio_error:
                    self.audio_error = ""
                    await self.push_state()
                await self.audio.capture(dev, self._on_audio)
                raise RuntimeError("audio input stopped")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                msg = f"{e} - starting it again"
                if self.audio_error != msg:
                    self.audio_error = msg
                    await self.push_state()
                log.error("audio input: %s; starting it again in %d s", e, AUDIO_RETRY_SEC)
                await asyncio.sleep(AUDIO_RETRY_SEC)
                # A USB sound card may have dropped out and come back: look again
                # (never while transmitting - that would cut the audio off).
                while self.tx_task or self.tune_task:
                    await asyncio.sleep(0.5)
                if hasattr(self.audio, "refresh"):
                    self.audio.refresh()

    async def _demo_reader(self):
        n = int(time.time() * FS)
        self.t0 = n / FS
        self.total = 0
        while True:
            await asyncio.sleep(0.1)
            n1 = int(time.time() * FS)
            chunk = self.demo.samples(n, n1)
            n = n1
            await self._on_audio(chunk, None)

    async def _on_audio(self, x: np.ndarray, t_arrival):
        n = len(x)
        if n == 0:
            return
        i = self.total % len(self.ring)
        first = min(n, len(self.ring) - i)
        self.ring[i:i + first] = x[:first]
        self.ring[:n - first] = x[first:]
        self.total += n
        if t_arrival is not None:
            cand = t_arrival - self.total / FS
            if self.t0 is None or abs(cand - self.t0) > 0.5:
                self.t0 = cand
            else:
                self.t0 += 0.02 * (cand - self.t0)
        self._level_acc.append(float(np.mean(x.astype(np.float64) ** 2)))
        self.since_wf += n
        while self.since_wf >= WF_HOP:
            self.since_wf -= WF_HOP
            await self._waterfall_row()

    def samples(self, t_start, t_end):
        n0 = int(round((t_start - self.t0) * FS))
        n1 = int(round((t_end - self.t0) * FS))
        out = np.zeros(n1 - n0, np.int16)
        lo, hi = max(n0, self.total - len(self.ring)), min(n1, self.total)
        if hi > lo:
            idx = np.arange(lo, hi) % len(self.ring)
            out[lo - n0:hi - n0] = self.ring[idx]
        return out

    async def _waterfall_row(self):
        if self.total < FFT_N:
            return
        idx = np.arange(self.total - FFT_N, self.total) % len(self.ring)
        x = self.ring[idx].astype(np.float32) * np.hanning(FFT_N).astype(np.float32)
        spec = np.abs(np.fft.rfft(x)[:WF_BINS]) ** 2
        db = 10 * np.log10(spec + 1e-3)
        floor = float(np.median(db[60:]))
        self.noise_floor = floor if self.noise_floor is None else 0.9 * self.noise_floor + 0.1 * floor
        row = np.clip((db - self.noise_floor + 4) * (255 / 34), 0, 255).astype(np.uint8)
        await self.broadcast_bin(row.tobytes())
        if self._level_acc:
            p = float(np.mean(self._level_acc))
            self._level_acc = []
            self.level_db = 10 * np.log10(p / 32768 ** 2 + 1e-12)
            await self.broadcast({"type": "level", "db": round(self.level_db, 1)})

    # -------------------------------------------------------------- timing

    async def _scheduler(self):
        last_poll = last_beat = 0
        while True:
            await asyncio.sleep(0.05)
            now = self.band_time()
            m = self.m
            p = int(now // m.PERIOD)
            pos = now - p * m.PERIOD
            try:
                if self.other_mode:
                    self.last_decoded = p   # FT8/FT4 decoding pauses while JS8, FSQ or PSK31 listens
                    if self.qso.tx_enabled:   # FT8/FT4 can't transmit meanwhile
                        self.qso.tx_enabled = False
                elif pos >= m.DECODE_AT and self.last_decoded < p and self.t0 is not None:
                    self.last_decoded = p
                    if p not in self.tx_periods:
                        asyncio.create_task(self._decode(p))
                q = self.qso
                if (q.tx_enabled and not self.other_mode and p % 2 == q.parity and p not in self.tx_periods
                        and self.tx_task is None and self.tune_task is None):
                    if self.decoding and pos < 1.0:
                        continue  # let the previous period's decode finish first
                    if pos <= m.TX_START + m.LATE_START_MAX:
                        self.tx_periods.add(p)
                        self.tx_task = asyncio.create_task(self._transmit(p))
                q.watchdog()
                if now - last_beat > 15:
                    last_beat = now
                    self.udp.heartbeat()
                    self._udp_status()
                if now - last_poll > 2:
                    last_poll = now
                    # Asked on the side: a slow radio (or one that's off) must
                    # never hold up the cycle timing, decoding or transmitting.
                    if self.rig.enabled and (self.poll_task is None or self.poll_task.done()):
                        self.poll_task = asyncio.create_task(self._poll_rig())
            except Exception:  # noqa: BLE001
                log.exception("scheduler")

    async def _poll_rig(self):
        try:
            was = (self.rig.up, self.rig.freq, self.rig.error)
            await self.rig.poll()
            if self.rig.up and not was[0]:
                await self._apply_rig_mode()   # just connected
            if was != (self.rig.up, self.rig.freq, self.rig.error):
                await self._new_band(band_of(self.dial))   # tuned on the radio itself
                await self.push_state()
        except Exception:  # noqa: BLE001
            log.exception("radio poll")

    # --------------------------------------------------------------- decode

    async def _decode(self, p):
        self.decoding = True
        mode = self.m
        try:
            t_start = p * mode.PERIOD
            off = self.clock_offset   # the cycle by the band's time, on the computer's clock
            audio = self.samples(t_start + off, t_start + off + mode.PERIOD)
            hhmmss = time.strftime("%H%M%S", time.gmtime(t_start))
            batch = {"type": "decodes", "period": p, "time": hhmmss, "items": [],
                     "band": band_of(self.dial), "dial": self.dial, "more": True}
            self.history.append(batch)   # a page opened meanwhile gets it, still open
            first_at = None

            # Each handful of decodes goes out the moment it's in, so Band
            # activity fills in and a reply to us is acted on before the next
            # cycle starts, instead of everything landing at the very end.
            async def emit(chunk):
                nonlocal first_at
                if first_at is None:
                    first_at = self.band_time() - t_start
                chunk.sort(key=lambda d: d["freq"])
                batch["items"].extend(chunk)
                await self.broadcast({**batch, "items": chunk, "more": True})
                for d in chunk:
                    self.udp.decode(p * mode.PERIOD, d["snr"], d["dt"], d["freq"], d["msg"], mode.UDP_MODE,
                                    low_confidence=bool(d.get("uncertain")))
                self.qso.on_decodes(chunk, p)
                await self.push_state()

            if self._decoder() == "jt9":
                done = await self._decode_jt9(p, mode, audio, hhmmss, emit)
            else:
                done = await self._decode_own(p, mode, audio, hhmmss, emit)
            if not done or mode is not self.m:
                return   # the mode was switched while decoding: these belong to the old one
            decodes = batch["items"]
            decodes.sort(key=lambda d: d["freq"])
            self._note_decode_time(first_at, self.band_time() - t_start, len(decodes))
            batch["more"] = False
            await self.broadcast({**batch, "items": []})
            self.qso.decodes_done(decodes, p)
            self._remember_calls(decodes)
            with_grid = {d["p"]["from"] for d in decodes if d["p"]["from"] and d["p"]["grid"]}
            if with_grid:
                self._backfill_log_grids(with_grid)
            self._save_grids()
            self._note_clock(decodes, off)
            await self.push_state()
        except Exception as e:  # noqa: BLE001
            log.exception("decode")
            self.toast(f"Decoder error: {e}", "bad")
        finally:
            self.decoding = False

    def _decoder(self):
        """Which decoder runs: Procyon's own (the default), or WSJT-X's jt9 if
        chosen in Settings and installed."""
        if self.s["decoder"] == "jt9":
            if find_tool("jt9"):
                return "jt9"
            if not self._jt9_missing_logged:
                self._jt9_missing_logged = True
                log.warning("decoder: jt9 chosen but not found - using tpdec, Procyon's own decoder")
        return "procyon"

    # ---- Procyon's own decoder

    def _decoder_mod(self, mode):
        from .decoder import ft4search, ft8search
        ft8search._cty = self.cty        # the same country data as the rest of Procyon
        return ft4search if mode is ft4 else ft8search

    def start_decoder(self):
        """Start the decoder's helper processes in the background, so the
        first cycle doesn't wait for them."""
        def warm():
            try:
                from .decoder import decpool
                pool = decpool.default()
                log.info("decoder: tpdec (Procyon's own), %d helper processes", pool.n)
            except Exception:  # noqa: BLE001
                log.exception("decoder: helper processes didn't start")
        threading.Thread(target=warm, daemon=True).start()

    def _known_for(self, p, mode):
        """The stations heard lately in this cycle's half (even/odd), for the
        decoder to look for again; older than KNOWN_MAX_AGE are dropped."""
        now = time.time()
        for c in [c for c, k in self.known.items() if now - k["t"] > KNOWN_MAX_AGE or k["mode"] != mode.NAME]:
            del self.known[c]
        return [k for k in self.known.values() if k["par"] == p % 2]

    async def _decode_own(self, p, mode, audio, hhmmss, emit):
        dec = self._decoder_mod(mode)
        from .decoder.ft8search import sender
        mycall = self.s["mycall"].upper()
        dxcall = (self.qso.dxcall or "").upper()
        for c in (mycall, dxcall):
            if c:
                self.hashes.add(c)
        if len(self.hashes.h22) > HASHES_MAX:     # days of running: start the memory afresh
            self.hashes = pack77.Hashes()
        ap = {"mycall": mycall, "dxcall": dxcall, "dxfreq": self.s["rx_freq"] if dxcall else None}
        known = self._known_for(p, mode)
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()

        def handful(items):   # in the decoder's thread: hand each batch to the event loop
            loop.call_soon_threadsafe(queue.put_nowait, list(items))

        def run():
            try:
                res, _ = dec.decode_cycle(audio, hashes=self.hashes, ap=ap, known=known, on_decodes=handful)
                return res
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        job = asyncio.ensure_future(asyncio.to_thread(run))
        while True:
            items = await queue.get()
            if items is None:
                break
            if mode is not self.m:
                continue
            chunk = []
            for r in items:
                d = self._annotate(p, hhmmss, int(r["snr"]), float(r["dt"]), int(r["freq"]),
                                   " ".join(r["text"].split()))
                if r.get("ap"):
                    d["uncertain"] = r["ap"]   # a1-a6, k1-k3: partly guessed, like jt9's tags
                chunk.append(d)
            if chunk:
                await emit(chunk)
        res = await job
        if mode is not self.m:
            return False
        now = time.time()
        for r in res:   # remember who we heard, for the next cycles (never from a guess)
            frm = sender(r["text"])
            if frm and not r.get("ap"):
                self.known[frm] = {"call": frm, "freq": r["fx"], "dt": r["dtx"], "msg": r["text"],
                                   "par": p % 2, "t": now, "mode": mode.NAME}
        return True

    # ---- WSJT-X's jt9

    async def _decode_jt9(self, p, mode, audio, hhmmss, emit):
        t_start = p * mode.PERIOD
        path = os.path.join(self.tmp, f"{time.strftime('%y%m%d', time.gmtime(t_start))}_{hhmmss}.wav")
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(FS)
            wf.writeframes(audio.tobytes())
        jt9 = find_tool("jt9")
        if not jt9:
            raise RuntimeError("WSJT-X's decoder (jt9) wasn't found - is WSJT-X installed?")
        args = [jt9, mode.JT9_MODE, "-d", str(self.s["depth"]), "-a", self.tmp, "-t", self.tmp]
        if self.s["mycall"]:
            args += ["-c", self.s["mycall"].upper()]
        if self.s["mygrid"]:
            args += ["-G", self._grid()[:4].upper()]
        if self.qso.dxcall:
            args += ["-x", self.qso.dxcall]
        self._remember_call(self.s["mycall"], ours=True)
        self._remember_call(self.qso.dxcall, ours=True)
        # jt9 prints each message the moment it finds one: the strong ones
        # within a fraction of a second, the weak ones over the next second
        # or two of deeper passes.
        # With long calls to remind jt9 of, two copies run side by side: the
        # reminder recording costs about a second before jt9 even starts on
        # this cycle, so a plain copy (own scratch folder) delivers everything
        # straight away, and the reminded copy supplies the long calls a plain
        # run can only show as "<...>".
        # The plain copy starts first: (re)making the reminder recording
        # after learning a new long call takes a moment of its own.
        async def start(run):
            return await asyncio.create_subprocess_exec(
                *run, cwd=run[run.index("-a") + 1], stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, **NO_WINDOW)

        procs = []
        if self.long_calls:
            plain = os.path.join(self.tmp, "plain")
            os.makedirs(plain, exist_ok=True)
            procs.append(await start([a if a != self.tmp else plain for a in args] + [path]))
        primer = await self._primer_wav(mode)
        procs.append(await start(args + ([primer] if primer else []) + [path]))
        reminded = len(procs) - 1        # the copy whose "<...>" are final
        seen, held, sent = set(), [], []

        queue = asyncio.Queue()
        readers = [asyncio.create_task(self._jt9_reader(pr, i, queue)) for i, pr in enumerate(procs)]
        deadline = time.monotonic() + 12
        try:
            running = len(procs)
            while running:
                lines = await self._jt9_lines(queue, deadline)
                if mode is not self.m:
                    return False
                chunk = []
                for src, raw in lines:
                    if raw is None:
                        running -= 1
                        continue
                    d = self._parse_decode(raw, p, hhmmss)
                    if not d or d["msg"] in seen:
                        continue
                    if "<...>" in d["msg"] and src != reminded:
                        held.append(d)    # the reminded copy may name this call
                        continue
                    seen.add(d["msg"])
                    chunk.append(d)
                if chunk:
                    sent.extend(chunk)
                    await emit(chunk)
            # Unresolved calls the reminded copy didn't name either.
            taken = {(d["freq"], d["dt"]) for d in sent}
            rest = [d for d in held if d["msg"] not in seen
                    and not any(abs(d["freq"] - f) <= 3 and abs(d["dt"] - t) <= 0.2 for f, t in taken)]
            rest = list({d["msg"]: d for d in rest}.values())
            if rest:
                await emit(rest)
        finally:
            for task in readers:
                task.cancel()
            for pr in procs:
                if pr.returncode is None:
                    pr.kill()
                    await pr.wait()
        if mode is not self.m:
            return False
        os.unlink(path)
        return True

    @staticmethod
    async def _jt9_reader(proc, src, queue):
        """Pass a jt9 copy's output lines on as (src, line); (src, None) at the end."""
        while True:
            line = await proc.stdout.readline()
            await queue.put((src, line or None))
            if not line:
                return

    @staticmethod
    async def _jt9_lines(queue, deadline):
        """The next handful of lines from the jt9 copies: one, plus any that
        follow within 50 ms (jt9 often prints several together)."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise asyncio.TimeoutError
        lines = [await asyncio.wait_for(queue.get(), left)]
        while True:
            try:
                lines.append(await asyncio.wait_for(queue.get(), 0.05))
            except asyncio.TimeoutError:
                return lines

    def _parse_decode(self, raw, p, hhmmss):
        """One line of jt9's output as a decode for `p`, or None (other lines,
        the reminder recording's own decodes)."""
        line = raw.decode(errors="replace").rstrip("\r\n")
        m = LINE_RE.match(line)
        if not m or line.startswith(PRIMER_TIME):
            return None
        # jt9 ends a line with "a1".."a7" when it filled part of the message
        # in by guessing (a priori decoding: "CQ ???", "MYCALL ???"...), or
        # "?" when unsure. Such guesses now and then turn noise into a
        # station calling you that doesn't exist, so keep them marked.
        tag = re.search(r"\s+(\?|a\d+)$", m.group(4))
        msg = m.group(4)[:tag.start()].strip() if tag else m.group(4).strip()
        d = self._annotate(p, hhmmss, int(m.group(1)), float(m.group(2)), int(m.group(3)), msg)
        if tag:
            d["uncertain"] = tag.group(1)
        return d

    def _note_decode_time(self, first, done, n):
        """Every 10 minutes, log how long decoding takes on this computer -
        seconds into the cycle for the first message and for the end. Past the
        cycle length, replies can miss our next transmission."""
        if first is not None:
            self._dec_times.append((first, done, n))
        if time.monotonic() - self._dec_logged < DECODE_LOG_SEC or not self._dec_times:
            return
        firsts = sorted(t[0] for t in self._dec_times)
        dones = sorted(t[1] for t in self._dec_times)
        log.info("decoding: first messages at %.1f s, finished at %.1f s (median; slowest %.1f s) "
                 "into the %g s cycle, %d cycles, up to %d stations",
                 firsts[len(firsts) // 2], dones[len(dones) // 2], dones[-1], self.m.PERIOD,
                 len(dones), max(t[2] for t in self._dec_times))
        self._dec_times, self._dec_logged = [], time.monotonic()

    def band_time(self):
        """Now, by the band's clock (the computer's, with any band sync applied)."""
        return time.time() - self.clock_offset

    def _note_clock(self, decodes, off=0.0):
        """Keep each station's latest DT for the band clock check, as measured
        by the computer's own clock (`off` = the correction in use when that
        audio was cut). Guessed ("?"/a1..) decodes, hashed calls and wild DTs
        are left out. With automatic band sync, nudges the correction."""
        now = time.time()
        for d in decodes:
            frm = d["p"].get("from") or ""
            if not frm or frm.startswith("<") or d.get("uncertain") or abs(d["dt"]) > CLOCK_MAX_DT:
                continue
            self.clock_dts[frm] = (now, d["dt"] + off)
        for k in [k for k, (t, _) in self.clock_dts.items() if t < now - CLOCK_WINDOW_SEC]:
            del self.clock_dts[k]
        band = self._band_dt()
        if band is not None and (self._clock_logged is None or abs(band - self._clock_logged) >= 0.1):
            self._clock_logged = band
            log.info("band clock: computer clock %+.2f s from the band (median of %d stations)",
                     band, len(self.clock_dts))
        if self.s["clock_sync"] == "auto" and band is not None:
            self._auto_sync(band)

    def _band_dt(self):
        """Median DT of the stations heard lately, by the computer's clock:
        how far it is ahead of the band. None if too few stations."""
        vals = sorted(v for _, v in self.clock_dts.values())
        n = len(vals)
        if n < CLOCK_MIN_STATIONS:
            return None
        mid = n // 2
        return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2

    def _auto_sync(self, band):
        """Move the correction part of the way towards the band each cycle -
        in small steps, and never while transmitting (a shift mid-transmission
        would stretch or cut it)."""
        err = band - self.clock_offset
        if abs(err) < 0.05 or self.tx_task or self.tune_task:
            return
        step = err if abs(err) < 0.1 else max(-0.5, min(0.5, err / 2))
        self._set_offset(self.clock_offset + step)

    def _set_offset(self, off):
        off = round(max(-CLOCK_MAX_OFFSET, min(CLOCK_MAX_OFFSET, off)), 2)
        if off != self.clock_offset:
            log.info("band sync: Procyon's timing %+.2f s from the computer's clock", off)
        self.clock_offset = off

    def _clock_status(self):
        band = self._band_dt()
        return {"n": len(self.clock_dts), "band": None if band is None else round(band, 2),
                "offset": self.clock_offset, "sync": self.s["clock_sync"]}

    def sync_clock_now(self):
        """The manual "Sync to the band" click."""
        band = self._band_dt()
        if band is None:
            self.toast(f"Not enough stations to sync to yet: needs {CLOCK_MIN_STATIONS} heard in the "
                       f"last 2 minutes ({len(self.clock_dts)} so far).", "warn")
        elif self.tx_task or self.tune_task:
            self.toast("Transmitting - sync again once this transmission ends.", "warn")
        else:
            self._set_offset(band)
            self.toast(f"Synced to the band: Procyon's timing is now {self.clock_offset:+.1f} s "
                       f"from the computer's clock.", "info")

    def _remember_call(self, tok: str, ours=False):
        """Note a callsign written in full if it's one FT8 sends as a code. Our
        own QSO's /P or /R calls too (`ours`): a portable station may send them
        as a code when both sides are portable."""
        c = (tok or "").upper()
        if (not c or c.startswith("<") or not ft8.is_call(c) or ft8.GRID_RE.match(c)
                or (ft8.is_std_call(c) and not (ours and "/" in c))):
            return
        self.long_calls.pop(c, None)
        self.long_calls[c] = True
        while len(self.long_calls) > LONG_CALLS_MAX:
            self.long_calls.popitem(last=False)

    def _remember_calls(self, decodes):
        for d in decodes:
            toks, p = d["msg"].split(), d["p"]
            if p["kind"] == "cq":
                for t in toks[1:3]:
                    if ft8.strip_call(t) == p["from"]:
                        self._remember_call(t)
            elif p["kind"] == "std":
                self._remember_call(toks[0])
                self._remember_call(toks[1])

    async def _primer_wav(self, m) -> str:
        """A clean recording of "CQ <call>" for every remembered long callsign,
        in mode `m`, rebuilt only when the list or the mode changes. "" when
        there are none."""
        calls = tuple(self.long_calls)
        if not calls:
            return ""
        if self._primer[:2] != (calls, m.NAME) or not os.path.exists(self._primer[2]):
            path = os.path.join(self.tmp, f"000000_{PRIMER_TIME}.wav")
            await asyncio.to_thread(self._write_primer, m, calls, path)
            self._primer = (calls, m.NAME, path)
        return self._primer[2]

    @staticmethod
    def _write_primer(m, calls, path):
        x = np.zeros(int(m.PERIOD * FS))
        amp = min(1500.0, 24000.0 / len(calls))   # all together never clip
        start = int(m.TX_START * FS)
        step = 60 if m is ft8 else 100   # FT4 signals are wider
        for i, c in enumerate(calls):
            msg = f"CQ {c}"
            tones, decoded = m.encode(msg)
            if decoded != msg:
                continue
            w = m.synth(tones, 300 + (step * i) % 3400, FS) * amp
            x[start:start + len(w)] += w[:len(x) - start]
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(FS)
            wf.writeframes(np.clip(x, -32767, 32767).astype(np.int16).tobytes())

    # Countries too big for a "middle of the country" distance to mean anything.
    BIG_COUNTRIES = {"United States", "Canada", "Alaska", "Asiatic Russia", "European Russia",
                     "Brazil", "Australia", "China", "Argentina", "India", "Kazakhstan",
                     "Mexico", "Indonesia", "Chile", "Peru", "Greenland"}

    # Countries (cty.dat names) whose operators get American spelling, and those
    # that measure distance in miles - picked from your own callsign.
    US_ENTITIES = {"United States", "Alaska", "Hawaii", "Puerto Rico", "US Virgin Islands",
                   "Guam", "Mariana Islands", "American Samoa", "Swains Island", "Navassa Island",
                   "Desecheo Island", "Baker & Howland Islands", "Johnston Island",
                   "Midway Island", "Palmyra & Jarvis Islands", "Wake Island"}
    MILES_ENTITIES = US_ENTITIES | {"England", "Scotland", "Wales", "Northern Ireland",
                                    "Isle of Man", "Jersey", "Guernsey"}

    def _home(self):
        """Where your callsign is from, and what that means for the display.
        Without a callsign (or one cty.dat doesn't know): American, km."""
        e = self.cty.lookup(self.s["mycall"]) if self.s["mycall"] else None
        country = e["country"] if e else ""
        return {"country": country, "us_spelling": not country or country in self.US_ENTITIES,
                "miles": country in self.MILES_ENTITIES}

    def _station_info(self, call, grid):
        e = self.cty.lookup(call)
        info = {"country": e["country"] if e else "", "cont": e["cont"] if e else ""}
        grid = grid or self.grids.get(call, "")
        mine = grid_to_latlon(self.s["mygrid"])
        there = grid_to_latlon(grid)
        if not there and e:
            # No grid known: estimate from the country, unless it's ours or huge.
            my_country = (self.cty.lookup(self.s["mycall"]) or {}).get("country")
            if e["country"] not in self.BIG_COUNTRIES and e["country"] != my_country:
                there = (e["lat"], e["lon"])
        db = distance_bearing(mine, there)
        if db:
            info["km"], info["az"] = db
            info["approx"] = not grid
        if grid:
            info["grid"] = grid
        return info

    # ------------------------------------------------------- grid memory

    def _load_grids(self):
        """Grids we've seen stations send, so a later message without a grid
        (or a QSO that never included one) still gets the right location."""
        self.grids: dict[str, str] = {}
        try:
            with open(self.grids_path) as f:
                self.grids.update(json.load(f))
        except (OSError, ValueError):
            pass
        for q in self.logbook.qsos:   # the logbook knows grids too
            if q.get("call") and q.get("gridsquare"):
                self.grids.setdefault(q["call"].upper(), q["gridsquare"][:4].upper())
        self._grids_dirty = False

    def _learn_grid(self, call: str, grid: str):
        grid = grid[:4].upper()
        if call and grid and self.grids.get(call) != grid:
            self.grids[call] = grid
            self._grids_dirty = True

    def _save_grids(self):
        if not self._grids_dirty:
            return
        if len(self.grids) > 50000:   # keep the file small
            self.grids = dict(list(self.grids.items())[-40000:])
        tmp = self.grids_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.grids, f)
        os.replace(tmp, self.grids_path)
        self._grids_dirty = False

    def _backfill_log_grids(self, calls):
        """A station just sent its grid: add it to recent QSOs logged without one.
        Only the last 6 hours - portable stations move, so older QSOs are left alone."""
        cutoff = (utc_now() - dt.timedelta(hours=6)).strftime("%Y%m%d%H%M%S")
        for idx, q in enumerate(self.logbook.qsos):
            call = q.get("call", "").upper()
            if call in calls and not q.get("gridsquare") and self.grids.get(call):
                if q.get("qso_date", "") + q.get("time_on", "") >= cutoff:
                    self.logbook.update(idx, {"gridsquare": self.grids[call]})
                    self.toast(f"Added grid {self.grids[call]} to your QSO with {call}", "good")

    def _annotate(self, p, hhmmss, snr, dt, freq, msg):
        parsed = ft8.parse(msg, self.s["mycall"])
        my = self.s["mycall"].upper()
        d = {"period": p, "parity": p % 2, "time": hhmmss, "snr": snr, "dt": dt,
             "freq": freq, "msg": msg, "p": parsed,
             "to_me": bool(my) and ft8.same_station(parsed["to"], my),
             "from_me": bool(my) and ft8.same_station(parsed["from"], my)}
        call = parsed["from"]
        if call:
            if parsed["grid"]:
                self._learn_grid(call, parsed["grid"])
            d.update(self._station_info(call, parsed["grid"]))
            band = band_of(self.dial)
            d["new"] = not self.logbook.worked(call)
            d["new_band"] = not d["new"] and not self.logbook.worked(call, band)
        return d

    # ------------------------------------------------------------- transmit

    async def _transmit(self, p):
        q = self.qso
        m = self.m
        idx = q.next
        text = ft8.normalize(q.msgs[idx])
        try:
            if not text:
                q.tx_enabled = False
                return
            if not self.s["mycall"]:
                q.tx_enabled = False
                self.toast("Set your callsign in Settings before transmitting", "warn")
                return
            try:
                tones, decoded = m.encode(text)
            except ValueError:
                # No FT8/FT4 message format can carry it (WSJT-X would call it a
                # "bad message"). Nothing is keyed.
                q.tx_enabled = False
                self.toast(f"Not sent: {m.NAME} has no way to send “{text}”. "
                           f"Edit the message and enable TX again.", "bad")
                return
            if len(decoded) < len(text):
                # FT8/FT4 would cut this message short (e.g. a callsign it can't
                # encode falling back to 13 characters of free text). Never put
                # a cut-off callsign on the air: don't key up at all.
                q.tx_enabled = False
                self.toast(f"Not sent: {m.NAME} can't fit “{text}” - it would go out cut short as "
                           f"“{decoded}”. Edit the message and enable TX again.", "bad")
                return
            if decoded != text and decoded != self._warned:
                self._warned = decoded
                self.toast(f"Message will be received as “{decoded}”", "warn")
            q.note_tx(p, decoded)
            target = p * m.PERIOD + m.TX_START + self.clock_offset   # on the computer's clock
            late = max(0.0, time.time() - target)
            self.tx_info = {"msg": decoded, "period": p, "idx": idx, "freq": self.s["tx_freq"],
                            "start": target, "end": target + m.SIGNAL_SEC,
                            "late": round(late, 1) if late >= 0.5 else 0}
            self._halt.clear()
            await self.push_state()
            if self.s["demo"]:
                self.demo.user_tx(p, decoded)
                try:
                    await asyncio.wait_for(self._halt.wait(), self.tx_info["end"] - time.time())
                except asyncio.TimeoutError:
                    pass
            else:
                f0 = float(self.s["tx_freq"])
                await self._play(lambda rate: m.synth(tones, f0, rate), target)
            if not self._halt.is_set():
                q.after_tx(idx)
        except Exception as e:  # noqa: BLE001
            log.exception("transmit")
            self.toast(f"Transmit failed: {e}", "bad")
            q.tx_enabled = False
        finally:
            self.tx_info = None
            self.tx_task = None
            await self.push_state()

    async def _play(self, make_wave, target: float):
        """Key the radio and play make_wave(rate) - a float waveform at the sound
        card's rate - starting at `target`. PTT is always released afterwards."""
        out = self._device("out")
        if out is None:
            # Checked before keying: never send transmit audio somewhere else.
            raise RuntimeError(f"the audio output “{self.s['audio_out']}” isn't connected, so "
                               "Procyon didn't transmit. Plug it in, or pick your radio's "
                               "audio in Settings → Audio.")
        if self.s["ptt"] != "vox":
            # Never play audio into a radio that isn't actually transmitting.
            if not self.rig.enabled:
                raise RuntimeError("PTT is set to use radio control, but radio control is off, so "
                                   "Procyon can't key your radio. Turn on radio control in Settings, "
                                   "or set PTT to VOX.")
            if not await self.rig.ptt(True):
                await self.rig.ptt(False)
                raise RuntimeError("The radio didn't confirm it was transmitting (PTT). "
                                   f"{(self.rig.error or 'It refused the command').rstrip('.')}. "
                                   "Check radio control and PTT in Settings.")
        try:
            # Audio drive is read live, so moving the slider mid-transmission (e.g.
            # while watching ALC during Tune) takes effect straight away.
            await self.audio.play(out, make_wave, target, self._halt,
                                  lambda: 32767 * (self.s["tx_level"] / 100.0) ** 2)
        finally:
            if self.s["ptt"] != "vox":
                await self.rig.ptt(False)

    async def _radio_job(self, fn, *args):
        """Run blocking serial-port work. Procyon's own rigctld holds the port,
        so it is stopped for the duration and restarted after."""
        await self.halt()
        await self.rig.close()
        try:
            return await asyncio.get_running_loop().run_in_executor(None, fn, *args)
        finally:
            await self.rig.configure(self.s)
            await self.rig.poll()
            await self.push_state()

    async def _rig_test(self, m: dict):
        """Try the radio settings on screen (saved or not) without keying it."""
        if not m.get("spawn"):       # an external rigctld: just ask it
            await self.rig.poll()
            ok = self.rig.connected and self.rig.freq
            return {"type": "rig_test", "ok": bool(ok), "freq": self.rig.freq,
                    "error": "" if ok else (self.rig.error or "No answer from rigctld")}
        res = await self._radio_job(test_rig, str(m.get("model") or ""),
                                    str(m.get("device") or ""), str(m.get("baud") or ""))
        return {"type": "rig_test", **res}

    def _install_wsjtx(self):
        """Download and install WSJT-X in the background, reporting progress to the browser."""
        if self._installing:
            return
        self._installing = True
        loop = asyncio.get_running_loop()

        def progress(text, frac=None):     # called from the installer's thread
            loop.call_soon_threadsafe(
                lambda: loop.create_task(self.broadcast({"type": "install", "text": text, "frac": frac})))

        async def run():
            try:
                await loop.run_in_executor(None, wsjtx_install.install, progress)
                hamlib_rigs.cache_clear()      # the radio list needs WSJT-X's Hamlib
                await self.rig.configure(self.s)
                await self.broadcast({"type": "install", "done": True,
                                      "text": "WSJT-X is installed in your Applications folder."})
                self.toast("WSJT-X installed - Procyon is ready", "good")
            except wsjtx_install.InstallError as e:
                await self.broadcast({"type": "install", "error": str(e)})
            finally:
                self._installing = False
                await self.push_state()

        loop.create_task(run())

    # ------------------------------------------------ when every tab is closed

    TX_ALONE_SEC = 10     # long enough for a page reload to reconnect
    QUIT_ALONE_SEC = 60

    def client_joined(self):
        self._ever_connected = True
        if self._alone_task:
            self._alone_task.cancel()
            self._alone_task = None

    def client_left(self):
        if not self.clients and self._ever_connected and not self._alone_task:
            self._alone_task = asyncio.get_event_loop().create_task(self._alone())

    async def _alone(self):
        """No Procyon tab is open anywhere: never keep transmitting with nobody
        watching, and (unless switched off) stop Procyon itself after a minute, so
        it doesn't sit in the background holding the radio and sound card."""
        try:
            await asyncio.sleep(self.TX_ALONE_SEC)
            if self.clients:
                return
            if self.qso.tx_enabled or self.tx_task or self.tune_task:
                log.info("no Procyon tab open - transmitting stopped")
                await self.halt()
                await self.push_state()
            if not self.s["auto_quit"]:
                return
            await asyncio.sleep(self.QUIT_ALONE_SEC - self.TX_ALONE_SEC)
            if self.clients:
                return
            log.info("no Procyon tab open for a minute - stopping")
            if self.on_quit:
                self.on_quit()
        except asyncio.CancelledError:
            pass
        finally:
            if self._alone_task is asyncio.current_task():
                self._alone_task = None

    async def halt(self):
        self.qso.tx_enabled = False
        self._halt.set()
        if self.js8tx is not None:
            self.js8tx.stop()            # drop queued JS8 messages; _halt cuts the one playing
        if self.psktx is not None:
            self.psktx.stop()
        if self.tune_task:
            self.tune_task.cancel()

    async def shutdown(self):
        """Before Procyon exits (Quit or Ctrl-C): end any transmission and make
        sure the radio is back on receive BEFORE the radio connection closes."""
        await self.halt()
        if self.js8 is not None:
            await self.js8.stop()
        if self.fsq is not None:
            await self.fsq.stop()
        if self.psk is not None:
            await self.psk.stop()
        busy = [t for t in (self.tune_task, self.tx_task) if t]
        if busy:
            await asyncio.wait(busy, timeout=3)   # their own cleanup unkeys the radio
        if self.rig.enabled and self.s["ptt"] != "vox":
            try:
                if not await self.rig.ptt(False):   # once more, to be certain
                    log.warning("shutdown: the radio didn't confirm receive")
            except Exception:  # noqa: BLE001
                log.exception("shutdown: couldn't set the radio to receive")
        from .decoder import decpool
        if decpool._default is not None:   # the decoder's helper processes
            decpool._default.close()

    async def tune(self, on: bool):
        if not on:
            if self.tune_task:
                self.tune_task.cancel()
            return
        if self.tune_task or self.tx_task or self.s["demo"] or self.other_mode:
            if self.s["demo"]:
                self.toast("Tune is not available in demo mode", "warn")
            elif self.other_mode:
                self.toast(f"Tune is off while {self.other_mode} is picked - pick FT8 or FT4 to tune", "warn")
            return

        async def run():
            try:
                f0 = float(self.s["tx_freq"])

                def tone(rate):
                    return np.sin(2 * np.pi * f0 * np.arange(int(30 * rate)) / rate)
                self._halt.clear()
                self.tx_info = {"msg": "TUNE", "freq": self.s["tx_freq"], "tune": True,
                                "start": time.time(), "end": time.time() + 30}
                await self.push_state()
                await self._play(tone, time.time())
            except asyncio.CancelledError:
                pass   # Tune switched off: _play has already stopped the audio and PTT
            except Exception as e:  # noqa: BLE001
                log.exception("tune")
                self.toast(f"Tune failed: {e}", "bad")
            finally:
                self.tune_task = None
                self.tx_info = None
                await self.push_state()

        self.tune_task = asyncio.create_task(run())

    # ----------------------------------------------------------------- log

    def _log_qso(self, q: Qso):
        if not q.dxgrid:   # they never sent it in this QSO, but we may have seen it
            q.dxgrid = self.grids.get(q.dxcall, "")
        now = utc_now()
        start = q.started or now
        dial = self.dial
        rec = {
            "call": q.dxcall, "gridsquare": q.dxgrid, **self.m.ADIF,
            "rst_sent": q.sent_report(), "rst_rcvd": q.report_rcvd,
            "qso_date": start.strftime("%Y%m%d"), "time_on": start.strftime("%H%M%S"),
            "qso_date_off": now.strftime("%Y%m%d"), "time_off": now.strftime("%H%M%S"),
            "band": band_of(dial), "freq": f"{(dial + int(self.s['tx_freq'])) / 1e6:.6f}",
        }
        q.log_idx = self._add_to_log(rec, self._qso_comment(q), start, now)

    def _add_to_log(self, rec: dict, note: str, start, now) -> int:
        """The parts every logged QSO shares (FT8, FT4, JS8 and PSK31): our station,
        POTA, power, the note; then the logbook, park files and companion apps."""
        rec.update(station_callsign=self.s["mycall"].upper(), my_gridsquare=self._grid().upper())
        if self.s["pota_active"] and self.s["pota_parks"]:
            parks = ",".join(self.s["pota_parks"])
            rec.update(my_sig="POTA", my_sig_info=parks, my_pota_ref=parks)
            if self.s["pota_state"]:
                rec["my_state"] = self.s["pota_state"]
        if str(self.s["tx_watts"]).strip():
            rec["tx_pwr"] = str(self.s["tx_watts"]).strip()
        rec["comment"] = self._comment(note)
        self.logbook.add(rec)
        if self.s["pota_active"]:
            self._pota_save()
        if not self.s["demo"]:   # never put simulated QSOs into companion apps' logs
            adif = (f"<adif_ver:5>3.1.4 <programid:7>Procyon <programversion:{len(__version__)}>"
                    f"{__version__} <EOH>\n" + Logbook._record(rec))
            self.udp.qso_logged(rec, start, now, adif)
        self.toast(f"Logged QSO with {rec['call']}", "good")
        return len(self.logbook.qsos) - 1

    JS8_CALL_RE = re.compile(r"^[A-Z0-9]{1,4}(/[A-Z0-9]{1,4})?[0-9][A-Z0-9]*(/[A-Z0-9]{1,4})?$")
    JS8_REPORT_RE = re.compile(r"^[+-]?\d{1,2}$")

    RST_RE = re.compile(r"^[1-5][1-9]{1,2}$")
    CHAT_MODES = {"js8": ("JS8", {"mode": "MFSK", "submode": "JS8"}), "psk": ("PSK31", {"mode": "PSK", "submode": "PSK31"})}

    def _chat_log(self, m: dict, kind: str) -> dict:
        """Log a contact the user chose to log on the JS8 or PSK31 screen ("Log QSO").
        These modes have no fixed QSO sequence, so this is always by hand."""
        mode, adif_mode = self.CHAT_MODES[kind]
        call = str(m.get("call", "")).strip().upper()
        if not self.JS8_CALL_RE.match(call) or len(call) > 13:
            return {"type": kind, "m": {"type": "logged", "call": call, "error": f"'{call}' doesn't look like a callsign"}}
        grid = str(m.get("grid", "")).strip().upper()
        if grid and not re.fullmatch(r"[A-R]{2}[0-9]{2}([A-X]{2})?", grid):
            grid = ""
        reps = {}
        for k in ("rst_sent", "rst_rcvd"):
            v = str(m.get(k, "")).strip()
            if kind == "psk":
                if self.RST_RE.match(v):
                    reps[k] = v
            elif v and self.JS8_REPORT_RE.match(v):
                n = int(v)
                reps[k] = f"{n:+03d}"
        now = utc_now()
        start = now
        try:
            t = float(m.get("time_on")) / 1000.0
            if now.timestamp() - 86400 <= t <= now.timestamp():   # within the last day
                start = dt.datetime.fromtimestamp(t, dt.timezone.utc)
        except (TypeError, ValueError):
            pass
        dial = self.dial
        try:
            off = max(0, min(5000, int(m.get("freq", 1500))))
        except (TypeError, ValueError):
            off = 1500
        rec = {
            "call": call, "gridsquare": grid, **adif_mode, **reps,
            "qso_date": start.strftime("%Y%m%d"), "time_on": start.strftime("%H%M%S"),
            "qso_date_off": now.strftime("%Y%m%d"), "time_off": now.strftime("%H%M%S"),
            "band": band_of(dial), "freq": f"{(dial + off) / 1e6:.6f}",
        }
        name = re.sub(r"[^A-Z0-9 .'-]", "", str(m.get("name", "")).upper()).strip()[:30]
        if name:
            rec["name"] = name
        note = str(m.get("comment", "")).replace("\n", " ").strip()[:200]
        if self.s.get("log_reports_in_comment"):
            note = " · ".join(x for x in (note, f"{mode} Sent: {reps.get('rst_sent', '?')} Rcvd: {reps.get('rst_rcvd', '?')}") if x)
        if grid:
            self.grids[call] = grid
        self._add_to_log(rec, note, start, now)
        asyncio.get_event_loop().create_task(self.push_state())
        return {"type": kind, "m": {"type": "logged", "call": call}}

    def _remote_settings(self, new: dict):
        pin = str(new.get("remote_pin", "")).strip()
        if pin:
            if PIN_RE.match(pin):
                self.s["remote_pin_hash"] = self.auth.hash_pin(pin)
            else:
                self.toast("The PIN must be 4 to 8 digits - it was not changed", "warn")
        want = bool(new.get("remote_enabled", self.s["remote_enabled"]))
        if want and not self.s["remote_pin_hash"]:
            self.toast("Set a PIN before allowing other devices", "warn")
            want = False
        self.s["remote_enabled"] = want
        self.save()

    async def _kick_remote_clients(self):
        """After a PIN change, signed-in network devices must sign in again."""
        for ws in list(self.clients):
            if not getattr(ws, "procyon_local", True):
                await ws.close(code=4001, message=b"PIN changed")

    RIG_MODES = {"data": ("PKTUSB", "DATA"), "usb": ("USB", "USB")}

    async def _apply_rig_mode(self):
        """Put the radio in the mode chosen for FT8, as WSJT-X does whenever it
        connects or changes band."""
        want = self.RIG_MODES.get(self.s.get("rig_mode"))
        if not want or not self.rig.enabled:
            return
        if not await self.rig.set_mode(want[0]) and self.rig.connected:
            self.toast(f"Couldn't switch the radio to {want[1]} mode - please set it on the radio", "warn")

    def _band_dial(self, band) -> int:
        """The band's usual dial frequency for the mode in use."""
        if self.js8 is not None and band[0] in JS8_DIALS:
            return JS8_DIALS[band[0]]
        if self.fsq is not None:
            fsq = self._fsq_dials()
            if band[0] in fsq:
                return fsq[band[0]]
        if self.psk is not None:
            psk = psk_rx.dials(self._region())
            if band[0] in psk:
                return psk[band[0]]
        return band[4] if self.m is ft4 and band[4] else band[3]

    async def _new_band(self, band: str):
        """On a band change (Procyon's band menu or the radio's own dial),
        transmitting stops and the QSO is cleared: a station on the old band
        can't hear us on the new one."""
        if band == self._band:
            return
        old, self._band = self._band, band
        q = self.qso
        busy = q.tx_enabled or self.tx_task or self.tune_task or q.dxcall
        await self.halt()
        tasks = [t for t in (self.tx_task, self.tune_task) if t]
        if tasks:
            await asyncio.wait(tasks, timeout=3)
        q.reset()
        q.regen()
        q.next = 5
        self.known.clear()   # those stations were on the old band
        if self.js8 is not None:
            self.js8.new_band()
        if self.fsq is not None:
            await self.fsq.new_band()
        if self.psk is not None:
            await self.psk.new_band()
        log.info("band changed %s -> %s: transmit off, QSO cleared", old or "?", band or "?")
        if busy:
            self.toast(f"Band changed to {band or 'outside the ham bands'}: transmit off, QSO cleared", "warn")

    async def _set_mode(self, mode: str):
        """Switch between FT8 and FT4. Transmitting stops, the QSO and Band
        activity start fresh (their cycle numbers belong to the old mode), and
        the radio moves to the new mode's usual frequency on the same band."""
        if mode not in MODES or mode == self.s["mode"]:
            return
        await self.halt()
        busy = [t for t in (self.tx_task, self.tune_task) if t]
        if busy:
            await asyncio.wait(busy, timeout=3)
        self.s["mode"] = mode
        self.last_decoded = 0
        self.tx_periods.clear()
        self.qso.reset()
        self.qso.regen()
        self.qso.next = 5
        self.history.clear()
        self.clock_dts.clear()
        self.known.clear()
        await self.broadcast({"type": "history", "batches": []})
        self.udp.clear()
        self.demo = DemoBand(self.m)
        self.demo.mycall = self.s["mycall"].upper()
        self._clean_wf_range()   # FT4 is wider: keep the TX/RX markers inside the range
        self._to_mode_dial()
        self.save()
        log.info("mode switched to %s", mode)

    def _to_mode_dial(self):
        """Move to the usual frequency of the mode now in use (FT8, FT4 or
        JS8) on the band the radio is on. The band comes from the radio's own
        dial (tuned by hand counts), and it's the same band whether or not the
        radio has finished an earlier move - so a quick JS8 -> FT4 switch
        still lands on FT4's frequency. Outside the ham bands nothing moves."""
        band = next((b for b in BANDS if b[0] == band_of(self.dial)), None)
        if not band:
            return
        hz = self._band_dial(band)
        if hz == self.dial and hz == int(self.s["dial_hz"]):
            return
        self.s["dial_hz"] = hz
        if self.rig.enabled:
            # The radio may be slow to answer (or not answering at all), so
            # the switch shows at once and the radio follows in the background.
            asyncio.get_event_loop().create_task(self._retune())

    async def _retune(self):
        # Always the NEWEST target: when switches come quickly one after the
        # other, the radio ends up where the last one asked.
        await self.rig.set_freq(int(self.s["dial_hz"]))
        await self.push_state()

    def _latest(self, n):
        """The newest n samples of radio audio, or None."""
        if self.total < n:
            return None
        return self.ring[np.arange(self.total - n, self.total) % len(self.ring)]

    async def _js8_on(self):
        """JS8 picked (listen only): FT8/FT4 transmitting stops, decoding
        pauses, and the radio moves to the band's JS8 frequency. On the demo
        band nothing changes - the chat screen keeps its own pretend band."""
        if self.js8 is not None or self.s["demo"]:
            return
        await self._fsq_off()            # one of these modes at a time
        await self._psk_off()
        await self.halt()
        busy = [t for t in (self.tx_task, self.tune_task) if t]
        if busy:
            await asyncio.wait(busy, timeout=3)
        self.js8 = Js8Rx(self.samples, self._latest, self.band_time, lambda: self.clock_offset,
                         lambda: (self.s["audio_in"], self.audio_error), self.broadcast)
        self.js8.start()
        self.js8tx = js8tx.Js8Tx(self._play, self.band_time, lambda: self.clock_offset, self._halt,
                                 self._js8_report, self._js8_on_air)
        self.js8.tx = self._js8_tx_note()
        self.js8.me = self._js8_me()
        self.js8.keyed = lambda a, b: self.js8tx is not None and self.js8tx.overlaps(a, b)
        self.js8.on_msg = self._js8_heard
        self.js8.auto = self._js8_auto_info
        self._to_mode_dial()
        log.info("JS8 on, dial %d", self.s["dial_hz"])
        await self.broadcast(self.js8.welcome())

    async def _js8_off(self):
        """Back to FT8/FT4: the radio moves to that mode's usual frequency on
        the same band."""
        if self.js8 is None:
            return
        await self.halt()
        if self.js8tx is not None and self.js8tx.task:
            await asyncio.wait([self.js8tx.task], timeout=3)   # its _play unkeys the radio
        self.js8tx = None
        rx, self.js8 = self.js8, None
        await rx.stop()
        self.last_decoded = int(self.band_time() // self.m.PERIOD)   # don't decode a half-JS8 cycle
        self._to_mode_dial()
        self.save()
        log.info("JS8 off, back to %s", self.m.NAME)

    def _audio_since(self, i):
        """Radio audio from sample number i (counted since audio started) up to
        now, and the next sample number. What has already left the ring is skipped."""
        total = self.total
        i = max(int(i), total - len(self.ring))
        if i >= total:
            return np.zeros(0, np.int16), total
        return self.ring[np.arange(i, total) % len(self.ring)], total

    def _region(self):
        """Your IARU region, from your callsign (None when cty.dat doesn't know it)."""
        return fsq_bands.region(self.cty.lookup(self.s["mycall"]) if self.s["mycall"] else None)

    def _fsq_dials(self):
        """band -> FSQ dial frequency for your IARU region (from your callsign;
        none when cty.dat doesn't know it)."""
        return fsq_bands.dials(self._region())

    async def _fsq_on(self):
        """FSQ picked (listen only): FT8/FT4 transmitting stops and decoding
        pauses, and the radio moves to the band's FSQ calling frequency for
        your region (80, 40 and 30 m; on other bands it stays put). Not on
        the demo band."""
        if self.fsq is not None:
            return
        if self.s["demo"]:
            await self.broadcast({"type": "fsq", "m": {"type": "hello", "demo": True}})
            return
        await self._js8_off()            # one of these modes at a time
        await self._psk_off()
        await self.halt()
        busy = [t for t in (self.tx_task, self.tune_task) if t]
        if busy:
            await asyncio.wait(busy, timeout=3)
        self.fsq = FsqRx(self._audio_since, lambda: self.total,
                         lambda: (self.s["audio_in"], self.audio_error), self.broadcast,
                         center=self.s["fsq_freq"], squelch=self.s["fsq_squelch"])
        self.fsq.me = self._js8_me()
        self.fsq.dial = lambda: self.s["dial_hz"]
        if os.environ.get("PROCYON_FSQ_RECORD"):     # recordings for tuning the receiver
            self.fsq.record_dir = os.path.join(self.data_dir, "fsq-recordings")
        self._to_mode_dial()
        self.fsq.start()
        log.info("FSQ on, dial %d", self.s["dial_hz"])
        await self.broadcast(self.fsq.welcome())

    async def _fsq_off(self):
        """Back to FT8/FT4 (or over to JS8)."""
        if self.fsq is None:
            return
        rx, self.fsq = self.fsq, None
        await rx.stop()
        self.last_decoded = int(self.band_time() // self.m.PERIOD)   # don't decode a half-FSQ cycle
        self._to_mode_dial()
        self.save()
        log.info("FSQ off")

    async def _psk_on(self):
        """PSK31 picked: FT8/FT4 transmitting stops and decoding
        pauses, and the radio moves to the band's PSK31 frequency. Not on the
        demo band."""
        if self.psk is not None:
            return
        if self.s["demo"]:
            await self.broadcast({"type": "psk", "m": {"type": "hello", "demo": True}})
            return
        await self._js8_off()            # one of these modes at a time
        await self._fsq_off()
        await self.halt()
        busy = [t for t in (self.tx_task, self.tune_task) if t]
        if busy:
            await asyncio.wait(busy, timeout=3)
        self.psk = psk_rx.PskRx(self._audio_since, lambda: self.total,
                                lambda: (self.s["audio_in"], self.audio_error), self.broadcast,
                                info=lambda call: self._station_info(call, ""),
                                known=lambda call: self.cty.lookup(call) is not None or not self.cty.path,
                                dial=lambda: self.dial)
        self.psk.me = self._js8_me()
        self.psk.tx = self._js8_tx_note()
        self.psktx = psk_tx.PskTx(self._play, self._halt, self._psk_started, self._psk_finished)
        self.psk.keyed = lambda: self.psktx is not None and self.psktx.keyed
        self._to_mode_dial()
        self.psk.start()
        log.info("PSK31 on, dial %d", self.s["dial_hz"])
        await self.broadcast(self.psk.welcome())

    async def _psk_off(self):
        """Back to FT8/FT4 (or over to another mode)."""
        if self.psk is None:
            return
        await self.halt()
        if self.psktx is not None and self.psktx.task:
            await asyncio.wait([self.psktx.task], timeout=3)   # its _play unkeys the radio
        self.psktx = None
        rx, self.psk = self.psk, None
        await rx.stop()
        self.last_decoded = int(self.band_time() // self.m.PERIOD)   # don't decode a half-heard cycle
        self._to_mode_dial()
        self.save()
        log.info("PSK31 off")

    async def _psk_report(self, obj):
        await self.broadcast({"type": "psk", "m": obj})

    async def _psk_send(self, m):
        """Send pressed on the PSK31 screen: queue the message."""
        rid = m.get("id")

        async def refuse(why):
            await self._psk_report({"type": "txdone", "id": rid, "error": why})
        if self.psk is None or self.psktx is None:
            return await refuse("PSK31 isn't on")
        if self.s["demo"]:
            return await refuse("the demo band doesn't transmit")
        if not self.s["mycall"]:
            return await refuse("set your callsign in Settings first")
        live = bool(m.get("live"))       # send as it's typed: the text may still be empty
        text = str(m.get("text", ""))[:4000] if live else psk_tx.sendable(m.get("text", ""))
        if not text and not live:
            return await refuse("there's nothing to send")
        sec = 0 if live else psk_tx.seconds(text)
        if sec > psk_tx.MAX_SEC:
            return await refuse(f"that would take {sec / 60:.0f} minutes on the air - {psk_tx.MAX_SEC // 60} is the most, so send it in parts")
        try:
            hz = float(m.get("hz"))
        except (TypeError, ValueError):
            return await refuse("no frequency picked")
        if not psk_tx.TX_LOW <= hz <= psk_tx.TX_HIGH:
            return await refuse(f"{hz:.0f} Hz is too close to the edge of the radio's audio ({psk_tx.TX_LOW}-{psk_tx.TX_HIGH} Hz)")
        req = {"id": rid, "text": text, "hz": hz}
        if live:
            try:
                delay = max(0.0, min(30.0, float(m.get("delay", 5))))
            except (TypeError, ValueError):
                delay = 5.0
            task = self.psktx.submit_live(req, delay)
            self._psk_follow(req)
        else:
            task = self.psktx.submit(req)
        if self.tx_task is not task:
            self.tx_task = task          # shutdown / band change / no-tab guards wait for it

            def done(t):
                if self.tx_task is t:
                    self.tx_task = None
            task.add_done_callback(done)

    def _psk_follow(self, req):
        """Sent as it's typed: tell the screen about each word that goes (from the audio's thread, maybe)."""
        loop, x, turn = asyncio.get_running_loop(), req["live"], asyncio.Lock()

        async def word(k, raw, text):
            async with turn:             # one after another, in order
                if "piece" in req and self.psk is not None:
                    await self.psk.more(req["line"], req["piece"], text)
                await self._psk_report({"type": "txword", "id": req["id"], "k": k, "raw": raw})

        async def idle():
            async with turn:
                await self._psk_report({"type": "txidle", "id": req["id"]})
        x.on_word = lambda k, raw: loop.call_soon_threadsafe(lambda t=x.text(): loop.create_task(word(k, raw, t)))
        x.on_idle = lambda: loop.call_soon_threadsafe(lambda: loop.create_task(idle()))

    async def _psk_started(self, req, start, end):
        live = "live" in req
        if live:
            req["text"] = psk_tx.sendable(req["live"].rest[:20].lstrip().split(" ")[0]) or "..."
        req["line"], req["piece"] = await self.psk.say(req["text"], req["hz"])
        await self._psk_report({"type": "txstart", "id": req["id"], "line": req["line"].id, "bubble": req["piece"].n,
                                "hz": round(req["hz"]), "wait": int((start - time.time()) * 1000), "ms": int((end - start) * 1000), "live": live})
        self.tx_info = {"msg": req["text"], "freq": round(req["hz"]), "start": start, "end": end, "psk": True, "live": live}
        await self.push_state()

    async def _psk_finished(self, req, error, stopped):
        if "piece" in req:
            self.tx_info = None
            if self.psk is not None:
                text = "" if error else req["text"]
                if "live" in req:
                    text = req["live"].text(req["end"] - req["start"] if stopped or error else None)
                elif stopped and not error:
                    text = psk_tx.sent_part(text, req["end"] - req["start"])
                await self.psk.said(req["line"], req["piece"], text)
            await self.push_state()
        await self._psk_report({"type": "txdone", "id": req["id"], "error": error, "stopped": stopped and not error,
                                "why": req["live"].why if "live" in req else None, "bubble": req["piece"].n if "piece" in req else None})

    def _js8_me(self):
        """For the chat screen: your call, grid and name (Settings → Station)."""
        return {"call": self.s["mycall"], "grid": self.s["mygrid"][:4], "name": self.s["myname"]}

    def _js8_tx_note(self):
        """For the chat screen: what Send goes out through (None = can't send)."""
        if not self.s["mycall"]:
            return None
        test = js8tx.test_device(self.s["audio_out"])
        how = "VOX" if self.s["ptt"] == "vox" else "radio control (CAT)"
        return {"to": self.s["audio_out"] or "the system's sound output", "ptt": how, "test": test}

    async def _js8_report(self, obj):
        await self.broadcast({"type": "js8", "m": obj})

    def _js8_auto_info(self):
        a = self.js8auto
        return {"snr": True, "hb": a.hb_on, "idle_sec": JS8_IDLE_SEC,
                "active": int(a.active * 1000) if a.active else None}

    async def _js8_heard(self, msg):
        """A complete JS8 message was heard: answer it automatically if the rules say so."""
        a, now = self.js8auto, time.time()
        busy = self.js8tx is None or self.js8tx.busy
        heard_at = msg.get("speed") or (self.js8.speed if self.js8 else "Normal")
        r = a.decide(msg, self.s["mycall"], now, speed=heard_at, busy=busy)
        a.note_heard(msg, now)
        if r is None:
            return
        if self.js8 is None or self.js8tx is None or not self.js8.tx or self.s["demo"] or not self.clients:
            log.info("JS8 automatic %s answer to %s not sent (can't transmit now)", r["kind"], r["to"])
            return
        speed = JS8_SPEEDS[heard_at]      # answer at the speed they sent at (JS8Call stations listen at one)
        try:
            frames = js8tx.frames_for(self.s["mycall"], self.s["mygrid"], r["text"], speed=speed)
        except ValueError as e:
            log.info("JS8 automatic answer not sent: %s", e)
            return
        width = {"slow": 25, "normal": 50, "fast": 80, "turbo": 160}[speed]
        freq = self.js8_freq if r["kind"] == "snr" else a.hb_freq(self.js8_freq, width, now)
        self._js8_auto_n += 1
        rid = f"auto-{self._js8_auto_n}"
        to, body = r["text"].split(" ", 1)
        log.info("JS8 automatic %s answer to %s at %d Hz, %s", r["kind"], r["to"], freq, heard_at)
        await self._js8_report({"type": "autotx", "id": rid, "kind": r["kind"], "to": to, "body": body,
                                "text": r["text"], "freq": freq, "speed": heard_at})
        self._js8_queue(rid, frames, freq, speed, r["text"])

    async def _js8_on_air(self, info):
        self.tx_info = info
        await self.push_state()

    async def _js8_send(self, m):
        """Send pressed in the chat screen: queue the message."""
        rid = m.get("id")

        async def refuse(why):
            await self._js8_report({"type": "txdone", "id": rid, "error": why})
        if self.js8 is None or self.js8tx is None:
            return await refuse("JS8 isn't on")
        if self.s["demo"]:
            return await refuse("the demo band doesn't transmit")
        if not self.s["mycall"]:
            return await refuse("set your callsign in Settings first")
        name = self._js8_speed_for(str(m.get("text", "")))
        speed = JS8_SPEEDS[name]
        try:
            frames = js8tx.frames_for(self.s["mycall"], self.s["mygrid"], str(m.get("text", "")), speed=speed)
        except ValueError as e:
            return await refuse(str(e))
        try:
            freq = int(float(m.get("freq", 1500)))
        except (TypeError, ValueError):
            freq = 1500
        freq = max(300, min(2950, freq))
        self.js8auto.own_sent = self.js8auto.active = time.time()
        await self._js8_report({"type": "txspeed", "id": rid, "speed": name})
        self._js8_queue(rid, frames, freq, speed, " ".join(str(m.get("text", "")).upper().split()))

    def _js8_speed_for(self, text):
        """The speed a typed message goes out at: a message straight to a
        station we heard lately goes at THEIR speed (a JS8Call station only
        listens at its own); CQs, @groups and heartbeats at the speed buttons'."""
        words = [w.rstrip(":,") for w in " ".join(text.upper().split()).split(" ")]
        if words[0] == "DE" or words[0] == self.s["mycall"].upper():
            words = words[2:] if len(words) > 2 and words[0] == "DE" else words[1:]
        to = words[0].rstrip(":,") if words else ""
        if to and not to.startswith("@") and js8auto_is_call(js8auto_base(to)):
            return self.js8.speed_for(to)
        return self.js8.speed

    def _js8_queue(self, rid, frames, freq, speed, text):
        task = self.js8tx.submit(rid, frames, freq, speed, text)
        if self.tx_task is not task:
            self.tx_task = task          # shutdown / band change / no-tab guards wait for it

            def done(t):
                if self.tx_task is t:
                    self.tx_task = None
            task.add_done_callback(done)

    def _audio_range(self):
        """Where a signal (50 Hz wide in FT8, 83 in FT4) can sit inside the chosen waterfall range."""
        return max(100, int(self.s["wf_start"])), min(4000 - self.m.WIDTH, int(self.s["wf_end"]) - self.m.WIDTH)

    def _clean_wf_range(self):
        try:
            start = int(float(self.s["wf_start"]))
            end = int(float(self.s["wf_end"]))
        except (TypeError, ValueError):
            start, end = 0, 3000
        start = max(0, min(3500, start))
        end = max(start + 500, min(4000, end))
        self.s["wf_start"], self.s["wf_end"] = start, end
        lo, hi = self._audio_range()
        for key in ("tx_freq", "rx_freq"):   # keep the markers inside the new range
            self.s[key] = int(max(lo, min(hi, self.s[key])))

    def _qso_comment(self, q: Qso) -> str:
        """The user's note, plus the signal reports if they asked for them."""
        parts = [q.note.strip()]
        if self.s.get("log_reports_in_comment"):
            parts.append(f"{self.m.NAME} Sent: {q.sent_report()} Rcvd: {q.report_rcvd or '?'}")
        return " · ".join(p for p in parts if p)

    def _comment(self, note: str) -> str:
        """Demo QSOs keep a marker in front of the note, so they're never
        mistaken for real contacts."""
        note = note.strip()
        if self.s["demo"]:
            return f"{DEMO_MARK} - {note}" if note else DEMO_MARK
        return note

    def _log_delete(self, m: dict) -> None:
        """Delete one QSO from the log by hand - e.g. a second entry made when a
        station missed our 73, sent RR73 again later and we answered it."""
        i = int(m.get("idx", -1))
        qsos = self.logbook.qsos
        # the index must still point at the QSO the user saw (a QSO logged
        # in the meantime would not move it, but an import could)
        if not (0 <= i < len(qsos)) or qsos[i].get("call", "") != m.get("call") \
                or qsos[i].get("qso_date", "") + qsos[i].get("time_on", "") != m.get("when"):
            self.toast("That log entry has changed - nothing was deleted", "warn")
            return
        if self.uploading:
            self.toast("An upload is running - try again when it has finished", "warn")
            return
        q = self.logbook.remove(i)
        cur = self.qso.log_idx
        if cur is not None:   # keep the QSO in progress pointing at its own entry
            self.qso.log_idx = None if cur == i else cur - 1 if cur > i else cur
        if q.get("my_sig", "").upper() == "POTA":
            self._pota_save(drop=[q])
        log.info("log entry deleted by hand: %s %s %s %s", q.get("call"),
                 q.get("qso_date"), q.get("time_on"), q.get("band"))
        on = " and ".join(name for svc, (name, _, _) in uploads.SERVICES.items() if uploads.is_sent(q, svc))
        self.toast(f"Deleted the QSO with {q.get('call', '')}"
                   + (f" - it's still on {on}; delete it there too" if on else ""),
                   "warn" if on else "good")

    def _logged_entry(self, q: Qso):
        """Index of this QSO's log entry, if it's still in the open logbook."""
        i = q.log_idx
        if i is not None and i < len(self.logbook.qsos) and self.logbook.qsos[i].get("call") == q.dxcall:
            return i
        return None

    # ------------------------------------------------------ POTA activation

    def _grid(self) -> str:
        """Where we're operating from: the park's grid during an activation."""
        if self.s["pota_active"] and self.s["pota_grid"]:
            return self.s["pota_grid"]
        return self.s["mygrid"]

    def _set_station(self):
        self.qso.cq_tag = "POTA" if self.s["pota_active"] else ""
        self.qso.set_station(self.s["mycall"], self._grid())

    async def _pota_start(self, m: dict) -> dict:
        """Start an activation, or change the parks/grid of the one that's on.
        Answered inside the POTA window (notices would be hidden behind it)."""
        parks, bad = pota.parse_parks(str(m.get("parks", "")))
        grid = str(m.get("grid", "")).strip()
        state = re.sub(r"[^A-Z0-9]", "", str(m.get("state", "")).upper())[:6]
        if bad:
            return {"type": "pota", "ok": False,
                    "text": f"{', '.join(bad)} doesn't look like a park reference (e.g. US-1234)."}
        if not parks:
            return {"type": "pota", "ok": False, "text": "Enter at least one park, e.g. US-1234."}
        if grid and not re.match(r"^[A-Ra-r]{2}\d{2}([A-Xa-x]{2})?$", grid):
            return {"type": "pota", "ok": False, "text": f"{grid} isn't a grid square (e.g. EN80 or EN80ma)."}
        if not self.s["mycall"]:
            return {"type": "pota", "ok": False, "text": "Enter your callsign in Settings first."}
        was_on = self.s["pota_active"]
        self.s.update(pota_parks=parks, pota_state=state,
                      pota_grid=grid[:4].upper() + grid[4:].lower() if grid else "")
        if not was_on:
            self.s.update(pota_active=True, pota_end="", pota_start=utc_now().strftime("%Y%m%d%H%M%S"))
        self.save()
        self._set_station()
        await self.push_state()
        where = ", ".join(parks)
        if not was_on and not self.qso.msgs[5].startswith("CQ POTA"):
            return {"type": "pota", "ok": True, "text": f"Activation started at {where}. Note: {self.m.NAME} can't "
                    f"send \"CQ POTA\" with {self.s['mycall']}, so your CQ goes out as a plain CQ."}
        return {"type": "pota", "ok": True,
                "text": f"Activation {'updated' if was_on else 'started'}: {where}. Good luck!"}

    def _pota_end(self):
        if not self.s["pota_active"]:
            return
        self.s.update(pota_active=False, pota_end=utc_now().strftime("%Y%m%d%H%M%S"))
        self.save()
        self._set_station()
        self._pota_save()
        n = self._pota_status()["total"]
        self.toast(f"Activation ended with {n} QSO{'s' if n != 1 else ''}"
                   + (" - the park logs are in the POTA window" if n else ""), "good")

    def _pota_qsos(self, park: str) -> list[dict]:
        return pota.activation_qsos(self.logbook.qsos, park, self.s["pota_start"], self.s["pota_end"])

    def _pota_status(self) -> dict:
        parks, start = self.s["pota_parks"], self.s["pota_start"]
        out = {"active": self.s["pota_active"], "parks": parks, "grid": self.s["pota_grid"],
               "state": self.s["pota_state"], "start": start, "needed": pota.NEEDED,
               "today": 0, "total": 0, "files": []}
        if not (parks and start):
            return out
        qsos = self._pota_qsos(parks[0])     # the same QSOs count for every park
        out["today"] = pota.count_on(qsos, utc_now().strftime("%Y%m%d"))
        out["total"] = len(qsos)
        out["folder"] = self._pota_dir()
        if self.s["demo"]:   # practice park logs: plain text only, never ADIF
            out["files"] = [{"park": p, "name": self._pota_practice_name(p),
                             "count": len(self._pota_qsos(p))} for p in parks]
            return out
        out["files"] = [{"park": p, "name": os.path.basename(self._pota_path(p)),
                         "count": len(Logbook(self._pota_path(p)).qsos)
                         if os.path.exists(self._pota_path(p)) else 0} for p in parks]
        return out

    def _pota_practice_name(self, park: str) -> str:
        return os.path.splitext(os.path.basename(self._pota_path(park)))[0] + "-DEMO-practice.txt"

    def _pota_dir(self) -> str:
        """Park logs live next to the main log; demo QSOs get their own folder."""
        return os.path.join(self.data_dir, "pota-demo" if self.s["demo"] else "pota")

    def _pota_path(self, park: str) -> str:
        return os.path.join(self._pota_dir(), pota.filename(self.s["mycall"], park, self.s["pota_start"][:8]))

    def _pota_save(self, drop=()):
        """Keep each park's own log file up to date (after every QSO or edit).
        The QSOs stay in the main log too - that's what QRZ/LoTW uploads use.
        `drop`: QSOs just deleted from the main log, taken out of the park files too."""
        parks, start = self.s["pota_parks"], self.s["pota_start"]
        if not (parks and start and self.s["mycall"]) or self.s["demo"]:
            return   # demo park logs are never written as ADIF (see pota_export)
        for park in parks:
            current = [uploads.for_upload(q) for q in self._pota_qsos(park)]
            path = self._pota_path(park)
            saved = Logbook(path).qsos if os.path.exists(path) else []
            if not current and not saved:
                continue
            qsos = pota.merge(saved, current, drop)
            os.makedirs(self._pota_dir(), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(pota.export(qsos, park, Logbook._record, Logbook.HEADER))
            os.replace(tmp, path)

    def pota_export(self, park: str):
        """(file name, ADIF text) of one park's saved log, or None."""
        park = park.upper()
        if park not in self.s["pota_parks"] or not self.s["pota_start"]:
            return None
        if self.s["demo"]:
            return self._pota_practice_name(park), self.practice_log_text(
                self._pota_qsos(park), f"POTA park {park}")
        self._pota_save()
        path = self._pota_path(park)
        if not os.path.exists(path):
            return None
        return os.path.basename(path), open(path, encoding="utf-8").read()

    def practice_log_text(self, qsos=None, what="logbook") -> str:
        """The demo log as plain text, never ADIF: no logbook program or site can
        import it, so simulated QSOs can't end up on QRZ, LoTW or POTA by mistake."""
        qsos = self.logbook.qsos if qsos is None else qsos
        n = len(qsos)
        lines = [
            "DEMO PRACTICE LOG - SIMULATED STATIONS, NOT REAL QSOs",
            "Made with Procyon's demo band: nothing was transmitted or received.",
            "Do not upload or copy these into QRZ, LoTW, POTA or any other logbook.",
            "",
            f"{what.capitalize() if what == 'logbook' else what} - {self.s['mycall'] or 'no callsign'} - "
            f"{n} simulated QSO{'' if n == 1 else 's'} - exported {utc_now():%Y-%m-%d %H:%M} UTC",
            "",
            f"{'Date':10}  {'UTC':5}  {'Call':12} {'Grid':6} {'Band':5} {'Sent':>4}  {'Rcvd':>4}  Note",
        ]
        for q in qsos:
            d, t = q.get("qso_date", ""), q.get("time_on", "")
            lines.append(f"{d[:4]}-{d[4:6]}-{d[6:8]}  {t[:2]}:{t[2:4]}  {q.get('call', ''):12} "
                         f"{q.get('gridsquare', ''):6} {q.get('band', ''):5} {q.get('rst_sent', ''):>4}  "
                         f"{q.get('rst_rcvd', ''):>4}  {strip_demo_mark(q.get('comment', ''))}".rstrip())
        if not qsos:
            lines.append("(no QSOs yet)")
        lines += ["", "DEMO PRACTICE LOG - not real QSOs. Switch the demo band off to log real contacts."]
        return "\r\n".join(lines) + "\r\n"   # Windows line endings: opens cleanly in Notepad too

    # ------------------------------------------------- export new QSOs only

    def _not_exported(self) -> list[int]:
        return [i for i, q in enumerate(self.logbook.qsos) if not q.get(uploads.EXPORTED_FIELD)]

    def export_new(self):
        """(file name, ADIF text, count) of the QSOs not exported before, marked as
        exported now - for importing into another logging program (e.g. N3FJP)
        without bringing in the same QSOs twice."""
        idxs = self._not_exported()
        now = utc_now()
        qsos = [uploads.for_upload(self.logbook.qsos[i]) for i in idxs]
        text = Logbook.HEADER + "".join(Logbook._record(q) for q in qsos)
        self.logbook.mark(idxs, {uploads.EXPORTED_FIELD: now.strftime("%Y%m%d")})
        return f"procyon-new-qsos-{now:%Y%m%d-%H%M}.adi", text, len(idxs)

    def _export_mark_all(self) -> dict:
        """For switching the option on when the other program already has them all."""
        idxs = self._not_exported()
        self.logbook.mark(idxs, {uploads.EXPORTED_FIELD: utc_now().strftime("%Y%m%d")})
        n = len(idxs)
        return {"type": "export_marked", "text": (
            f"✓ {n} QSO{'' if n == 1 else 's'} marked as exported - the next export starts after them."
            if n else "✓ Every QSO was already marked as exported.")}

    # ---------------------------------------------------- online logbooks

    def _logbook_settings(self, new: dict):
        for name in ("qrz_key", "wrl_key"):
            key = str(new.get(name + "_new", "")).strip()
            if key:
                self.s[name] = key
            if new.get(name + "_forget"):
                self.s[name] = ""
        # LoTW off (0.9.60):
        # if "lotw_location" in new:
        #     self.s["lotw_location"] = str(new["lotw_location"]).strip()
        # self.tqsl = uploads.find_tqsl()   # they may have just installed it
        self.save()

    def _upload_ready(self, service: str) -> bool:
        """Set up, and not the demo log (simulated QSOs never leave Procyon)."""
        if self.s["demo"]:
            return False
        if service in ("qrz", "wrl"):
            return bool(self.s[service + "_key"])
        return bool(self.s["lotw_location"] and self.tqsl)

    def _upload_status(self) -> dict:
        out = {}
        for svc, (name, _, _) in uploads.SERVICES.items():
            ready = self._upload_ready(svc)
            out[svc] = {"name": name, "ready": ready, "busy": svc in self.uploading,
                        "pending": sum(not uploads.is_sent(q, svc) for q in self.logbook.qsos) if ready else 0}
        return out

    def _start_upload(self, service: str):
        if service not in uploads.SERVICES or service in self.uploading:
            return
        if self.importing:   # the import re-sorts the log under the upload's feet
            self.toast("Wait for the logbook import to finish, then upload", "warn")
            return
        if not self._upload_ready(service):
            self.toast(f"Set up {uploads.SERVICES[service][0]} in Settings → Logbook first", "warn")
            return
        self.uploading.add(service)
        asyncio.get_event_loop().create_task(self._upload(service))

    async def _upload(self, service: str):
        name, sent_field, date_field = uploads.SERVICES[service]
        book = self.logbook    # stays the same even if demo mode is switched mid-upload
        idxs = [i for i, q in enumerate(book.qsos) if not uploads.is_sent(q, service)]
        qsos = [book.qsos[i] for i in idxs]
        done, problem, note = [], "", ""
        try:
            if not qsos:
                self.toast(f"Everything is already on {name}", "good")
                return
            await self.push_state()   # show the button as busy
            if service in ("qrz", "wrl"):
                if service == "qrz":
                    pos, problem, dups = await uploads.qrz_upload(self.s["qrz_key"], qsos, Logbook._record)
                else:
                    pos, problem, dups = await wrl.upload(self.s["wrl_key"], qsos, Logbook._record,
                                                          Logbook.HEADER, self.toast)
                done = [idxs[p] for p in pos]
                if dups:
                    note = f"{name} already had all of them" if dups == len(done) else f"{name} already had {dups}"
            else:   # LoTW - not reachable while LoTW is off (0.9.60)
                text = Logbook.HEADER + "".join(Logbook._record(uploads.for_upload(q)) for q in qsos)
                try:
                    note = await uploads.lotw_upload(self.tqsl, self.s["lotw_location"], text)
                    done = idxs
                except uploads.UploadError as e:
                    problem = str(e)
            book.mark(done, {sent_field: "Y", date_field: utc_now().strftime("%Y%m%d")})
            n = len(done)
            log.info("upload to %s: %d of %d done%s", name, n, len(qsos), f" - {problem}" if problem else "")
            sent = f"{n} QSO{'s' if n != 1 else ''}" if n else ""
            if problem:
                left = len(qsos) - n
                self.toast((f"Sent {sent} to {name}. " if sent else "")
                           + f"{problem}. {left} QSO{'s' if left != 1 else ''} still waiting - "
                           f"press the button again to retry.", "bad")
            else:
                if note.endswith("all of them"):
                    self.toast(f"{name} already had all {sent} - they're marked as uploaded now", "good")
                else:
                    self.toast(f"Uploaded {sent} to {name}" + (f" ({note})" if note else ""), "good")
        except Exception:  # noqa: BLE001 - never leave the button stuck
            log.exception("upload to %s", name)
            self.toast(f"Upload to {name} failed unexpectedly - your QSOs are still waiting", "bad")
        finally:
            self.uploading.discard(service)
            await self.push_state()

    async def _key_check(self, service: str, key: str) -> dict:
        """Answered inside Settings (notices would be hidden behind it)."""
        reply = {"type": "key_check", "service": service, "ok": False}
        key = key or self.s[service + "_key"]
        if not key:
            what = {"qrz": "QRZ Logbook", "wrl": "World Radio League"}[service]
            return {**reply, "text": f"Paste your {what} API key first."}
        try:
            text = await (uploads.qrz_check if service == "qrz" else wrl.check)(key)
            return {**reply, "ok": True, "text": text}
        except uploads.UploadError as e:
            return {**reply, "text": str(e)}

    # ---------------------------------------------------- importing QSOs

    def import_qsos(self, qsos: list[dict], source: str, on_qrz=False) -> dict:
        """Merge QSOs from another logbook into Procyon's (skipping the ones it
        already has), after a dated backup of the log. `on_qrz`: they came from
        QRZ, so the Upload button mustn't send them back."""
        def say(text, ok=True):
            return {"type": "log_import", "ok": ok, "text": text}
        if self.s["demo"]:
            return say("Not in demo mode - switch the demo band off first.", False)
        if self.uploading:
            return say("An upload is running - try again when it has finished.", False)
        incoming = [logimport.clean(q) for q in qsos if q.get("call")]
        if not incoming:
            return say(f"No QSOs found in {source}.", False)
        new = logimport.new_qsos(self.logbook.qsos, incoming)
        had = len(incoming) - len(new)
        if not new:
            return say(f"✓ Nothing to add: all {len(incoming)} QSOs from {source} are already in your log.")
        now = utc_now()
        backup = ""
        if os.path.exists(self.logbook.path):
            backup = f"procyon_log-before-import-{now:%Y%m%d-%H%M%S}.adi"
            shutil.copy2(self.logbook.path, os.path.join(self.data_dir, backup))
        today = now.strftime("%Y%m%d")
        not_on_qrz = 0
        for q in new:
            # From QRZ (or a file exported from QRZ): QRZ has them already.
            if on_qrz or q.get("app_qrzlog_logid"):
                q.update(qrzcom_qso_upload_status="Y", qrzcom_qso_upload_date=today)
            elif not uploads.is_sent(q, "qrz"):
                not_on_qrz += 1
            q[uploads.EXPORTED_FIELD] = today    # they came from another program
        self.logbook.add_many(new, logimport.sort_key)
        for q in new:
            if q.get("gridsquare"):
                self.grids.setdefault(q["call"], q["gridsquare"][:4].upper())
                self._grids_dirty = True
        self._save_grids()
        log.info("imported %d QSOs from %s (%d already in the log), backup %s", len(new), source, had, backup)
        text = (f"✓ Added {len(new)} QSO{'s' if len(new) != 1 else ''} from {source}"
                + (f" ({had} {'was' if had == 1 else 'were'} already in your log)" if had else "") + ".")
        if not_on_qrz and self.s["qrz_key"]:
            text += (f" {not_on_qrz} of them aren't marked as on QRZ, so the Upload to QRZ button now counts "
                     f"them (QRZ skips any it already has).")
        if backup:
            text += f" Your log as it was before is saved as {backup}."
        return say(text)

    def _start_qrz_import(self) -> dict:
        if not self.s["qrz_key"]:
            return {"type": "log_import", "ok": False,
                    "text": "Set up QRZ first: paste your Logbook API key in Settings → Logbook."}
        if self.importing:
            return {"type": "log_import", "busy": True, "text": "The import is already running…"}
        if self.s["demo"]:
            return {"type": "log_import", "ok": False, "text": "Not in demo mode - switch the demo band off first."}
        self.importing = True
        asyncio.get_event_loop().create_task(self._qrz_import())
        return {"type": "log_import", "busy": True, "text": "Asking QRZ for your logbook…"}

    async def _qrz_import(self):
        def whole(total):
            # QRZ's COUNT turned out to be the batch size (250), not the whole
            # logbook as its documentation says - only trust a bigger number.
            return total if total and total > uploads.FETCH_PAGE else None

        def progress(n, total):   # n None: the whole logbook in one go
            total = whole(total)
            if n is None:
                text = f"Downloading {f'all {total}' if total else 'all your'} QSOs from QRZ in one go…"
            elif total and total >= n:
                text = f"Downloading from QRZ: {n} of {total} QSOs…"
            else:
                text = f"Downloading from QRZ: {n} QSOs so far…"
            asyncio.get_event_loop().create_task(self.broadcast({"type": "log_import", "busy": True, "text": text}))
        try:
            qsos, total = await uploads.qrz_fetch(self.s["qrz_key"], logimport.parse_adif, progress)
            log.info("QRZ import: QRZ reports %s QSOs, received %d", total, len(qsos))
            if qsos:
                reply = self.import_qsos(qsos, "QRZ", on_qrz=True)
                if whole(total) and len(qsos) < total and reply.get("ok"):
                    reply["text"] += (f" Note: QRZ says your logbook holds {total} QSOs, but only {len(qsos)} "
                                      f"came through - press Import again to fetch the rest.")
            elif total:   # QRZ said there were QSOs, but none could be read
                reply = {"type": "log_import", "ok": False,
                         "text": f"QRZ says your logbook holds {total} QSOs, but Procyon couldn't read them. "
                                 f"Your log wasn't changed - please report this."}
            else:
                reply = {"type": "log_import", "ok": True, "text": "Your QRZ logbook is empty - nothing to import."}
        except uploads.UploadError as e:
            reply = {"type": "log_import", "ok": False, "text": str(e)}
        except Exception:  # noqa: BLE001 - never leave the button stuck
            log.exception("QRZ import")
            reply = {"type": "log_import", "ok": False, "text": "The import failed unexpectedly - your log wasn't changed."}
        finally:
            self.importing = False
        await self.broadcast(reply)
        await self.push_state()

    def _cty_source(self) -> str:
        """Where the country file in use came from: "own" (downloaded with the
        button), "bundled" (shipped with Procyon) or "other" (WSJT-X's etc.)."""
        p = os.path.normcase(os.path.normpath(self.cty.path)) if self.cty.path else ""
        if not p:
            return ""
        if os.path.dirname(p) == os.path.normcase(os.path.normpath(self.data_dir)):
            return "own"
        if p == os.path.normcase(os.path.normpath(BUNDLED_CTY)):
            return "bundled"
        return "other"

    def _start_cty_update(self) -> dict:
        if self.cty_updating:
            return {"type": "cty_update", "busy": True, "text": "Already downloading…"}
        self.cty_updating = True
        asyncio.get_event_loop().create_task(self._cty_update())
        return {"type": "cty_update", "busy": True, "text": "Asking country-files.com for the latest Big CTY…"}

    async def _cty_update(self):
        try:
            r = await countryfiles.update(self.data_dir, self.cty.version)
            if r["changed"]:
                self.cty = Cty(find_cty(self.data_dir))
                reply = {"type": "cty_update", "ok": True,
                         "text": "Updated - the newest Big CTY is now in use."}
            else:
                reply = {"type": "cty_update", "ok": True,
                         "text": "Already up to date - you have the newest Big CTY."}
        except countryfiles.CtyError as e:
            reply = {"type": "cty_update", "ok": False, "text": str(e)}
        except Exception:  # noqa: BLE001 - never leave the button stuck
            log.exception("country data update")
            reply = {"type": "cty_update", "ok": False,
                     "text": "The update failed unexpectedly - your country data wasn't changed."}
        finally:
            self.cty_updating = False
        await self.broadcast(reply)
        await self.push_state()

    # ------------------------------------------------------------- commands

    async def command(self, m: dict, local: bool = True):
        t = m.get("type")
        q = self.qso
        if t == "settings":
            old = dict(self.s)
            for k in DEFAULTS:
                if k in m["settings"] and not k.startswith(LOCAL_ONLY + OWN_COMMANDS):
                    self.s[k] = m["settings"][k]
            self.s["demo"] = bool(self.s["demo"])
            if old["demo"] != self.s["demo"]:
                self._swap_pota()   # the demo band has its own (practice) activation
                if self.s["demo"] and self.js8 is not None:
                    await self._js8_off()   # the chat screen goes back to its pretend band
                if self.s["demo"] and self.fsq is not None:
                    await self._fsq_off()   # FSQ listens to the radio only
                if self.s["demo"]:
                    await self._psk_off()   # so does PSK31
            if local:   # only the computer running Procyon may change remote access and logbook keys
                self._remote_settings(m["settings"])
                self._logbook_settings(m["settings"])
            self.s["mycall"] = self.s["mycall"].upper().strip()
            self.s["mygrid"] = self.s["mygrid"].strip()[:6]
            self.s["mygrid"] = self.s["mygrid"][:4].upper() + self.s["mygrid"][4:].lower()
            self.s["myname"] = " ".join(str(self.s["myname"]).upper().split())[:20]
            if self.s["units"] not in ("auto", "km", "mi"):
                self.s["units"] = "auto"
            if self.s["decoder"] not in ("procyon", "jt9"):
                self.s["decoder"] = "procyon"
            if self.s["clock_sync"] not in CLOCK_SYNC_MODES:
                self.s["clock_sync"] = "computer"
            if self.s["clock_sync"] == "computer":
                self._set_offset(0.0)
            self._clean_wf_range()
            self.save()
            self._set_station()
            if self.s["mycall"] and old["mycall"] != self.s["mycall"]:
                if not ft8.is_std_call(self.s["mycall"]):
                    self.toast(f"{self.s['mycall']} is longer than FT8's standard callsign format: "
                               f"it's sent in full when you call CQ (without your grid) and as "
                               f"<{self.s['mycall']}> during QSOs, as WSJT-X does", "warn")
            if old["remote_enabled"] != self.s["remote_enabled"] and self.on_remote_change:
                await self.on_remote_change(self.s["remote_enabled"])
            if (old["remote_pin_hash"] != self.s["remote_pin_hash"]
                    or (old["remote_enabled"] and not self.s["remote_enabled"])):
                await self._kick_remote_clients()
            if any(old[k] != self.s[k] for k in ("audio_in", "demo", "mycall")):
                if old["demo"] != self.s["demo"]:
                    self.logbook = self._open_logbook()
                    await self.halt()
                await self.restart_audio()
            if any(old[k] != self.s[k] for k in DEFAULTS if k.startswith("udp_") or k == "demo"):
                await self._configure_udp()
            if any(old[k] != self.s[k] for k in DEFAULTS if k.startswith("rig_") or k == "ptt"):
                if all(old[k] == self.s[k] for k in DEFAULTS
                       if (k.startswith("rig_") or k == "ptt") and k != "rig_mode"):
                    await self._apply_rig_mode()          # only the mode changed
                else:
                    await self.rig.configure(self.s)      # reconnects; mode is set on connect
                    await self.rig.poll()
                    if self.rig.connected:
                        await self._apply_rig_mode()
            if self.js8 is not None:
                if self.js8tx is not None and self.js8tx.busy and any(
                        old[k] != self.s[k] for k in ("audio_out", "ptt", "mycall", "rig_enabled")):
                    await self.halt()             # never keep sending through changed settings
                self.js8.tx = self._js8_tx_note()
                self.js8.me = self._js8_me()
                await self._js8_report(self.js8.hello())
            if self.fsq is not None:
                self.fsq.me = self._js8_me()
                await self.broadcast({"type": "fsq", "m": self.fsq.hello()})
            if self.psk is not None:
                if self.psktx is not None and self.psktx.task and any(
                        old[k] != self.s[k] for k in ("audio_out", "ptt", "mycall", "rig_enabled")):
                    await self.halt()             # never keep sending through changed settings
                self.psk.tx = self._js8_tx_note()
                self.psk.me = self._js8_me()
                await self.broadcast({"type": "psk", "m": self.psk.hello()})
        elif t in ("cq", "reply", "tx_enable") and self.js8 is not None and (t != "tx_enable" or m.get("on")):
            self.toast("JS8 is picked - send from the JS8 chat screen, or pick FT8 or FT4", "warn")
        elif t in ("cq", "reply", "tx_enable") and self.psk is not None and (t != "tx_enable" or m.get("on")):
            self.toast("PSK31 is picked - send from the PSK31 screen, or pick FT8 or FT4", "warn")
        elif t in ("cq", "reply", "tx_enable") and self.other_mode and (t != "tx_enable" or m.get("on")):
            self.toast(f"{self.other_mode} is picked (listen only) - pick FT8 or FT4 to transmit", "warn")
        elif t == "reply":
            d = m["decode"]
            d["p"] = ft8.parse(d["msg"], self.s["mycall"])
            q.reply(d)
            self.s["rx_freq"] = d["freq"]
        elif t == "cq":
            q.call_cq()
        elif t == "tx_enable":
            q.tx_enabled = bool(m["on"])
            q.auto_disabled = False
            if q.tx_enabled:
                q.last_progress = time.time()
        elif t == "halt":
            await self.halt()
        elif t == "clock_sync":
            self.sync_clock_now()
        elif t == "select_msg":
            q.next = int(m["n"])
        elif t == "edit_msg":
            q.msgs[int(m["n"])] = ft8.normalize(m["text"])
        elif t == "set_dx":
            q.set_dx(m.get("call", ""), m.get("grid", ""))
            q.next = 0 if q.dxcall else 5
        elif t == "clear_activity":
            self.history.clear()
            self.udp.clear()   # companion apps (GridTracker) clear their lists too
            await self.broadcast({"type": "history", "batches": []})
        elif t == "clear_exchange":
            q.thread.clear()
        elif t == "clear_dx":
            q.reset()
            q.regen()
            q.next = 5
        elif t == "parity":
            q.parity = int(m["p"]) % 2
        elif t == "freq":
            key = "tx_freq" if m.get("which") == "tx" else "rx_freq"
            lo, hi = self._audio_range()
            self.s[key] = int(max(lo, min(hi, m["hz"])))
            self.save()
        elif t == "mode":
            await self._set_mode(str(m.get("mode", "")).upper())
        elif t == "js8":
            if m.get("on"):
                if self.js8 is not None:
                    return self.js8.welcome()   # a chat screen (re)opened: catch it up
                await self._js8_on()
            else:
                await self._js8_off()
        elif t == "js8_tx":
            await self._js8_send(m)
            return None
        elif t == "js8_txstop":
            await self.halt()
            await self.push_state()
            return None
        elif t == "js8_log":
            return self._chat_log(m, "js8")
        elif t == "js8_count":
            # the chat screen's "how long on the air" line: the exact number of
            # frames Send would make of this text (nothing is sent)
            n = speed = None
            if self.js8 is not None:
                speed = self._js8_speed_for(str(m.get("text", "")))
                try:
                    n = len(js8tx.frames_for(self.s["mycall"] or "K1ABC", self.s["mygrid"], str(m.get("text", ""))[:500],
                                             speed=JS8_SPEEDS[speed]))
                except Exception:  # noqa: BLE001 - the page falls back to its own estimate
                    n = None
            return {"type": "js8", "m": {"type": "count", "id": m.get("id"), "text": m.get("text"), "n": n, "speed": speed}}
        elif t == "js8_active":
            # a click or key press on Procyon's page: the operator is at the station
            was_idle = self.js8auto.idle(time.time())
            self.js8auto.active = time.time()
            if was_idle and self.js8 is not None:
                await self._js8_report(self.js8.hello())
            return None
        elif t == "js8_auto":
            # the "Answer heartbeats" switch (SNR? answers are always on)
            self.js8auto.hb_on = bool(m.get("hb"))
            self.js8auto.active = time.time()
            log.info("JS8 heartbeat answers %s", "on" if self.js8auto.hb_on else "off")
            if self.js8 is not None:
                await self._js8_report(self.js8.hello())
            return None
        elif t == "js8_txfreq":
            try:
                self.js8_freq = int(max(300, min(2950, float(m.get("hz", 1500)))))
            except (TypeError, ValueError):
                pass
            return None
        elif t == "js8_speed":
            if self.js8 is not None:
                await self.js8.set_speed(str(m.get("speed", "")))
            return None
        elif t == "fsq":
            if m.get("on"):
                if self.fsq is not None:
                    return self.fsq.welcome()   # an FSQ screen (re)opened: catch it up
                await self._fsq_on()
            else:
                await self._fsq_off()
        elif t == "psk":
            if m.get("on"):
                if self.psk is not None:
                    return self.psk.welcome()   # a PSK31 screen (re)opened: catch it up
                await self._psk_on()
            else:
                await self._psk_off()
        elif t == "psk_tx":
            await self._psk_send(m)
            return None
        elif t == "psk_logfill":         # Log QSO pressed: what the conversation says, to check before it's logged
            if self.psk is None:
                return None
            call = str(m.get("call", "")).strip().upper()[:13]
            f = psk_logfill.fill(self.psk.lines, m.get("line"), call, self.s["mycall"].upper())
            f["grid"] = f["grid"] or self.grids.get(call, "")
            return {"type": "psk", "m": {"type": "logfill", "line": m.get("line"), **f}}
        elif t == "psk_log":
            return self._chat_log(m, "psk")
        elif t == "psk_typed":           # more text for the message going out as it's typed
            if self.psktx is not None:
                self.psktx.typed(m.get("id"), m.get("k"), str(m.get("text", ""))[:4000], m.get("done"))
            if self.psktx is None or m.get("id") not in self.psktx.typing:    # over already (or Procyon was restarted)
                await self._psk_report({"type": "txdone", "id": m.get("id"), "error": None, "stopped": True})
            return None
        elif t == "fsq_squelch":
            v = m.get("db")
            try:
                v = None if v is None else float(v)
            except (TypeError, ValueError):
                return None
            if self.fsq is not None:
                await self.fsq.set_squelch(v)
                self.s["fsq_squelch"] = self.fsq.squelch
            else:
                self.s["fsq_squelch"] = v
            self.save()
            return None
        elif t == "fsq_freq":
            try:
                hz = float(m.get("hz", 1500))
            except (TypeError, ValueError):
                return None
            if self.fsq is not None:
                await self.fsq.set_center(hz)
                self.s["fsq_freq"] = self.fsq.center
                self.save()
            return None
        elif t == "band":
            await self._new_band(band_of(int(m["hz"])))   # before retuning: never mid-transmission
            self.s["dial_hz"] = int(m["hz"])
            self.save()
            if self.rig.enabled:
                await self.rig.set_freq(int(m["hz"]))
                await self._apply_rig_mode()
        elif t == "qso_note":
            q.note = str(m.get("text", ""))[:200]
            i = self._logged_entry(q)
            if i is not None:   # already logged: update the entry too
                self.logbook.update(i, {"comment": self._comment(self._qso_comment(q))})
                self._pota_save()
        elif t == "tx_watts":
            w = str(m.get("w", "")).strip()
            self.s["tx_watts"] = w if w.replace(".", "", 1).isdigit() else ""
            self.save()
        elif t == "log_edit":
            i = int(m["idx"])
            if 0 <= i < len(self.logbook.qsos):
                w = str(m.get("tx_pwr", "")).strip()
                self.logbook.update(i, {
                    "comment": self._comment(str(m.get("comment", ""))[:200]),
                    "tx_pwr": w if w.replace(".", "", 1).isdigit() else "",
                })
                self._pota_save()
                self.toast("Log entry updated", "good")
        elif t == "log_delete":
            self._log_delete(m)
        elif t == "pota_start":
            return await self._pota_start(m)
        elif t == "pota_end":
            self._pota_end()
        elif t == "upload":
            self._start_upload(str(m.get("service", "")))
        elif t == "qrz_import":
            if not local:
                return {"type": "log_import", "ok": False,
                        "text": "That can only be done on the computer running Procyon."}
            return self._start_qrz_import()
        elif t == "cty_update":
            if not local:
                return {"type": "cty_update", "ok": False,
                        "text": "That can only be done on the computer running Procyon."}
            return self._start_cty_update()
        elif t == "key_check" and m.get("service") in ("qrz", "wrl"):
            if not local:
                self.toast("That can only be done on the computer running Procyon", "warn")
                return None
            return await self._key_check(m["service"], str(m.get("key", "")).strip())
        elif t == "export_mark_all":
            if self.s["demo"]:
                return {"type": "export_marked", "text": "Not in demo mode - switch the demo band off first."}
            out = self._export_mark_all()
            await self.push_state()
            return out
        elif t == "tx_level":
            self.s["tx_level"] = max(0, min(100, int(m["v"])))
            self.save()
            return None   # no full status update needed while the slider is being dragged
        elif t == "tune":
            await self.tune(bool(m["on"]))
        elif t == "log_now":
            if q.dxcall:
                q.logged = False
                q._log()
        elif t == "devices":
            return {"type": "devices", "inputs": self.audio.inputs(),
                    "outputs": self.audio.outputs(), "serial": serial_ports(),
                    "rigs": hamlib_rigs()}
        elif t == "wsjtx_import":
            found, notes = import_wsjtx()
            return {"type": "wsjtx_import", "settings": found, "notes": notes}
        elif t in ("detect_radio", "rig_test", "install_wsjtx", "quit") and not local:
            self.toast("That can only be done on the computer running Procyon", "warn")
            return None
        elif t == "quit":
            # Same careful shutdown as Ctrl-C: transmitting stops, the radio is
            # released, GridTracker is told. Every open tab is told first.
            await self.broadcast({"type": "stopped"})
            if self.on_quit:
                self.on_quit()
            return None
        elif t == "detect_radio":
            found = await self._radio_job(detect_radios)
            if found is None:   # no way to probe serial ports here
                return {"type": "detect_radio", "found": [], "unsupported": True}
            return {"type": "detect_radio", "found": found, "help": "" if found else blocked_ports()}
        elif t == "rig_test":
            return await self._rig_test(m)
        elif t == "install_wsjtx":
            self._install_wsjtx()
            return None
        await self.push_state()
        return None
