"""Upload QSOs to World Radio League (WRL) with the user's own API key.

Written from WRL's published API description (api.worldradioleague.com/v1/
openapi.json, version 1.1.0). A few QSOs go one at a time; a long list (the
first upload of a whole logbook) goes as one ADIF file, because WRL takes at
most 60 single QSOs a minute. WRL skips QSOs it already has either way."""

import asyncio
import os
import re

import aiohttp
from yarl import URL

from .uploads import USER_AGENT, UploadError, for_upload

WRL_URL = os.environ.get("PROCYON_WRL_URL", "https://api.worldradioleague.com")
PROGRAM = "Procyon"
ONE_BY_ONE = 20          # more QSOs than this go as one ADIF file
PACE_SEC = 1.05          # between single QSOs, once there are many (60 a minute allowed)
POLL_SEC = 4             # how often to ask how a file import is getting on
IMPORT_WAIT_SEC = 1800
MAX_FILE = 10_000_000
RETRY_MAX_SEC = 90       # "too many requests": wait this long at most, else tell the user
GRID_RE = re.compile(r"[A-R]{2}(\d{2}([A-X]{2}(\d{2})?)?)?", re.I)
# Other operators' contact details (they come with QSOs imported from QRZ)
# and other programs' bookkeeping: WRL has no need for them.
PRIVATE = {"email", "address", "web"}


class Refused(Exception):
    """WRL answered, but said no."""

    def __init__(self, status, code, message):
        super().__init__(message or code or f"HTTP {status}")
        self.status, self.code = status, code


class NoKey(UploadError):
    """The key itself is the problem."""


def contact(q: dict) -> dict:
    """One logbook entry in WRL's own field names. Raises ValueError if it
    lacks something WRL insists on."""
    for field, name in (("call", "callsign"), ("qso_date", "date"), ("time_on", "time"),
                        ("freq", "frequency"), ("band", "band"), ("mode", "mode")):
        if not q.get(field):
            raise ValueError(f"the log entry has no {name}")
    try:
        freq = float(q["freq"])
    except ValueError:
        raise ValueError("the frequency in the log entry isn't a number") from None
    c = {"programId": PROGRAM, "call": q["call"].upper(), "freq": freq, "band": q["band"].lower(),
         "timestamp": {"qsoDate": q["qso_date"], "timeOn": q["time_on"]},
         "mode": (q.get("submode") or q["mode"]).upper()}      # WRL keeps one mode: FT4, not MFSK
    for ours, theirs, longest in (("rst_sent", "rstSent", 10), ("rst_rcvd", "rstRcvd", 10),
                                  ("tx_pwr", "txPwr", 20), ("comment", "notes", 2000),
                                  ("station_callsign", "stationCallsign", 100), ("name", "name", 255),
                                  ("operator", "operator", 100), ("qth", "qth", 100), ("state", "state", 50)):
        if q.get(ours):
            c[theirs] = q[ours][:longest]
    for ours, theirs in (("gridsquare", "gridsquare"), ("my_gridsquare", "myGridsquare")):
        if GRID_RE.fullmatch(q.get(ours, "")):
            c[theirs] = q[ours]
    for sig, info, theirs in (("my_sig", "my_sig_info", "myActivities"), ("sig", "sig_info", "theirActivities")):
        parks = [p.strip().upper() for p in q.get(info, "").split(",") if p.strip()]
        if q.get(sig, "").upper() == "POTA" and parks:
            c[theirs] = [{"type": "POTA", "ref": p} for p in parks[:7]]
    return c


def for_file(q: dict) -> dict:
    return {k: v for k, v in for_upload(q).items() if k not in PRIVATE and not k.startswith("app_")}


async def _ask(session, key: str, method: str, path: str, body=None) -> dict:
    """One request; returns the answer's data. Waits when WRL says to slow down."""
    for attempt in range(4):
        try:
            async with session.request(method, WRL_URL + path, json=body, allow_redirects=False,
                                       headers={"Authorization": f"Bearer {key}"},
                                       timeout=aiohttp.ClientTimeout(total=30)) as r:
                status, wait = r.status, r.headers.get("Retry-After", "")
                try:
                    rep = await r.json(content_type=None)
                except ValueError:
                    rep = None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise UploadError("Couldn't reach World Radio League - check the internet connection") from e
        rep = rep if isinstance(rep, dict) else {}
        if 200 <= status < 300 and isinstance(rep.get("data"), dict):
            return rep["data"]
        err = rep.get("error") if isinstance(rep.get("error"), dict) else {}
        code, message = str(err.get("code") or ""), str(err.get("message") or "")
        if status == 429:
            secs = int(wait) if wait.isdigit() else 60
            if secs <= RETRY_MAX_SEC and attempt < 3:
                await asyncio.sleep(secs)
                continue
            raise UploadError("World Radio League's limit for now is reached - try again later")
        if code == "MEMBERSHIP_REQUIRED":
            raise NoKey("Your World Radio League membership doesn't include uploads with an API key")
        if status in (401, 403):
            raise NoKey("World Radio League didn't accept the API key - check it in Settings → Logbook"
                        + (f" (WRL says: {message})" if message else ""))
        if status >= 500 or not code:
            raise UploadError(f"World Radio League answered with an error (HTTP {status}) - try again later")
        if code == "LOGBOOK_REQUIRED":
            raise UploadError(CHOOSE_LOGBOOK)
        raise Refused(status, code, message)


CHOOSE_LOGBOOK = ("World Radio League doesn't know which of your logbooks to use - on their website, "
                  "choose a default logbook under Integrations → Developer API")


def _session():
    return aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})


async def check(key: str) -> str:
    """Ask WRL about the key (writes nothing). Returns a line for the user."""
    try:
        async with _session() as s:
            me = await _ask(s, key, "GET", "/v1/me")
            book = me.get("defaultLogbook") or {}
            if not book.get("logbookId"):
                if book.get("resolution") == "none":
                    raise UploadError("The key works, but you have no open logbook on World Radio League - "
                                      "create one there first")
                raise UploadError("The key works, but " + CHOOSE_LOGBOOK)
            try:
                name = (await _ask(s, key, "GET", f"/v1/logbooks/{book['logbookId']}")).get("name")
            except (UploadError, Refused):
                name = None      # only a nicety
    except Refused as e:
        raise UploadError(f"World Radio League said no: {e}") from e
    return "The key works" + (f': QSOs will go into your WRL logbook "{name}"' if name else "")


async def upload(key: str, qsos: list[dict], record, header="", tell=None) -> tuple[list[int], str, int]:
    """Send QSOs. Returns the positions in `qsos` that WRL now has (new or
    already there), a problem to report, and how many WRL already had.
    `record` writes one QSO as ADIF; `tell(text)` keeps the user posted."""
    async with _session() as s:
        try:
            if len(qsos) > ONE_BY_ONE:
                if tell:
                    tell(f"Sending {len(qsos)} QSOs to World Radio League as one file - "
                         f"this can take a few minutes")
                failed, dups = await _import(s, key, header + "".join(record(for_file(q)) for q in qsos))
                if not failed:
                    return list(range(len(qsos))), "", dups
                # WRL doesn't say which ones it couldn't take: going through
                # them singly finds out (it answers "already logged" to the rest).
                if tell:
                    tell(f"World Radio League couldn't take {failed} of the QSOs - checking which ones, "
                         f"about {max(1, round(len(qsos) * PACE_SEC / 60))} min")
                done, problem, _ = await _one_by_one(s, key, qsos)
                return done, problem, dups
        except Refused as e:
            return [], f"World Radio League wouldn't take the QSOs: {e}", 0
        except UploadError as e:
            return [], str(e), 0
        return await _one_by_one(s, key, qsos)


async def _one_by_one(s, key, qsos) -> tuple[list[int], str, int]:
    done, dups, bad = [], 0, []
    for i, q in enumerate(qsos):
        if i and len(qsos) > ONE_BY_ONE:
            await asyncio.sleep(PACE_SEC)
        try:
            await _ask(s, key, "POST", "/v1/contacts", contact(q))
            done.append(i)
        except UploadError as e:
            return done, str(e), dups
        except (Refused, ValueError) as e:
            if getattr(e, "code", "") == "DUPLICATE_CONTACT":
                done.append(i)
                dups += 1
            else:              # one odd QSO mustn't hold up the others
                bad.append(f"{q.get('call', '?')}: {str(e).rstrip('.')}")
    if not bad:
        return done, "", dups
    more = f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""
    return done, f"World Radio League wouldn't take the QSO with {bad[0]}{more}", dups


IMPORT_PROBLEMS = {
    "EXCEEDS_DAILY_LIMIT": "that's more QSOs than your account may import in a day",
    "IMPORT_QUOTA_EXHAUSTED": "today's import limit is used up - try again after 00:00 UTC",
    "QUOTA_EXCEEDED": "your membership's import allowance is used up",
    "KEY_REVOKED": "the API key has been revoked - make a new one",
    "LOGBOOK_DELETED": "the logbook was deleted on their side",
}


async def _import(s, key, text: str) -> tuple[int, int]:
    """Send one ADIF file and wait for WRL to work through it. Returns how many
    QSOs it couldn't take and how many it already had."""
    data = text.encode()
    if len(data) > MAX_FILE:
        raise UploadError("The logbook is too big for one World Radio League upload (10 MB)")
    try:
        job = await _ask(s, key, "POST", "/v1/imports", {"programId": PROGRAM})
    except Refused as e:
        if e.status == 409:
            raise UploadError("World Radio League is still busy with an earlier import - "
                              "try again in a few minutes") from e
        raise
    url = str((job.get("upload") or {}).get("url") or "")
    if not job.get("id") or not url.startswith(("https://", WRL_URL + "/")):
        raise UploadError("World Radio League gave an unexpected answer - try again later")
    try:      # straight to their file storage: a signed address, no key goes with it
        async with s.put(URL(url, encoded=True), data=data, headers={"Content-Type": "text/plain"},
                         timeout=aiohttp.ClientTimeout(total=600)) as r:
            if r.status >= 300:
                raise UploadError(f"World Radio League's file storage said no (HTTP {r.status}) - try again later")
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise UploadError("The connection to World Radio League broke off while sending") from e
    clock = asyncio.get_running_loop().time
    end = clock() + IMPORT_WAIT_SEC
    while clock() < end:
        await asyncio.sleep(POLL_SEC)
        try:
            job = await _ask(s, key, "GET", f"/v1/imports/{job['id']}")
        except NoKey:
            raise
        except UploadError:
            continue           # a hiccup while waiting: the import carries on over there
        status, counts = job.get("status"), job.get("counts") or {}
        if status in ("complete", "complete_with_errors"):
            failed = counts.get("failed") or (1 if status == "complete_with_errors" else 0)
            return failed, counts.get("duplicates") or 0
        if status in ("failed", "rejected", "expired", "cancelled"):
            code = str(job.get("errorCode") or status)
            raise UploadError("World Radio League didn't import the QSOs: " + IMPORT_PROBLEMS.get(code, code))
    raise UploadError("World Radio League is still working through the file. Give it a while - "
                      "it skips what it already has")
