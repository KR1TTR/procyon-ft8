"""A pretend World Radio League for the tests and for trying the upload by hand
(python3 tests/fake_wrl.py 8096, then PROCYON_WRL_URL=http://127.0.0.1:8096)."""

import re
import sys

from aiohttp import web

KEY = "wrl_live_test"
ALLOWED = {"programId", "logbookId", "call", "timestamp", "freq", "band", "mode", "rstSent", "rstRcvd",
           "txPwr", "notes", "stationCallsign", "myGridsquare", "name", "gridsquare", "qth", "state",
           "operator", "myActivities", "theirActivities"}


class FakeWrl:
    def __init__(self):
        self.contacts, self.files, self.polls = [], [], 0
        self.have = set()           # calls already in the logbook
        self.refuse = set()         # calls it won't take
        self.book = {"logbookId": "b1", "resolution": "sole"}
        self.end, self.error = None, None    # how an import ends
        self.slow_down = 0          # answer 429 this many times
        self.put_auth = None

    def app(self):
        app = web.Application(middlewares=[self.key_needed])
        app.add_routes([web.get("/v1/me", self.me), web.get("/v1/logbooks/{id}", self.logbook),
                        web.post("/v1/contacts", self.contact), web.post("/v1/imports", self.start),
                        web.put("/files/{id}", self.put), web.get("/v1/imports/{id}", self.poll)])
        return app

    @staticmethod
    def no(status, code, message="", **headers):
        return web.json_response({"data": None, "meta": None, "error": {"code": code, "message": message}},
                                 status=status, headers=headers)

    @staticmethod
    def yes(data, status=200):
        return web.json_response({"data": data, "meta": None, "error": None}, status=status)

    @web.middleware
    async def key_needed(self, r, handler):
        if r.path.startswith("/v1/") and r.headers.get("Authorization") != f"Bearer {KEY}":
            return self.no(401, "INVALID_KEY", "Unknown key.")
        return await handler(r)

    async def me(self, r):
        return self.yes({"defaultLogbook": self.book})

    async def logbook(self, r):
        return self.yes({"id": "b1", "name": "Home"})

    async def contact(self, r):
        if self.slow_down:
            self.slow_down -= 1
            return self.no(429, "RATE_LIMITED", **{"Retry-After": "0"})
        c = await r.json()
        if set(c) - ALLOWED:
            return self.no(400, "VALIDATION_ERROR", f"unknown {set(c) - ALLOWED}")
        if c["call"] in self.refuse:
            return self.no(422, "VALIDATION_ERROR", "Bad callsign.")
        if c["call"] in self.have:
            return self.no(409, "DUPLICATE_CONTACT")
        self.have.add(c["call"])
        self.contacts.append(c)
        return self.yes({"id": "c"}, 201)

    async def start(self, r):
        # %2B must arrive untouched, as in a real signed address
        return self.yes({"id": "i1", "status": "awaiting_upload", "upload": {
            "url": f"http://{r.host}/files/i1?sig=a%2Bb%2Fc"}}, 201)

    async def put(self, r):
        self.put_auth = r.headers.get("Authorization")
        if "sig=a%2Bb%2Fc" not in r.raw_path:
            return web.Response(status=403)
        self.files.append(await r.text())
        return web.Response()

    async def poll(self, r):
        self.polls += 1
        if self.polls % 2:
            return self.yes({"id": "i1", "status": "processing", "counts": {}})
        calls = re.findall(r"<call:\d+>(\S+)", self.files[-1])
        dups, failed = sum(c in self.have for c in calls), sum(c in self.refuse for c in calls)
        if not self.end:
            self.have |= set(calls) - self.refuse
        return self.yes({"id": "i1", "status": self.end or ("complete_with_errors" if failed else "complete"),
                         "errorCode": self.error,
                         "counts": {"total": len(calls), "duplicates": dups, "failed": failed}})


if __name__ == "__main__":
    web.run_app(FakeWrl().app(), host="127.0.0.1", port=int(sys.argv[1]))
