"""What "Log QSO" on the PSK31 screen fills in: read from the conversation.

PSK31 is free typing, so these are guesses for the operator to check. Anything
not found in the text stays empty: a report nobody sent is never made up.
"""
import re

from .rx import CQ_RE, calls

GAP_SEC = 1800                           # a silence this long between the two of you = an earlier QSO

_RST = r"([1-5][1-9N][1-9N]?)"           # 59, 599, 5NN
KEYED_RST = re.compile(r"\b(?:RST|RSQ|REPORT|RPRT|RPT|UR|YOU ARE|YOU'RE)\b"
                       r"(?:\s+(?:RST|RSQ|REPORT|RPRT|RPT|IS|ARE|HERE|HR|SIGNAL|SIG|SIGS))*[\s:=.,-]{1,4}" + _RST + r"\b(?!\.\d)")
PLAIN_RST = re.compile(r"(?<![\w.,/-])(5[1-9N][9N])(?!\w|[.,]\d)")
THANKS = re.compile(r"\b(?:FOR|FER|TNX|TKS|THANKS|COPIED|COPY)\s+(?:THE\s+|MY\s+|UR\s+|YOUR\s+|FOR\s+|FER\s+)*$")
GRID = r"([A-R]{2}\d{2}(?:[A-X]{2})?)\b"
KEYED_GRID = re.compile(r"\b(?:GRID|LOC|LOCATOR|QRA)\b[A-Z\s:=.,]{0,16}?\b" + GRID)
PLAIN_GRID = re.compile(r"(?<![\w/])" + GRID + r"(?!/)")
NAME = re.compile(r"(?<!UR )(?<!YOUR )\b(?:NAME|OP|OPERATOR)\b(?:\s+(?:HERE|HR|IS))*[\s:=.,-]{1,4}([A-Z][A-Z'-]{1,14})\b")
NOT_NAMES = {"IS", "HERE", "HR", "QTH", "IN", "ES", "AND", "THE", "FOR", "FER", "OF", "DE", "RST", "UR", "GRID", "LOC", "AGE"}


def _up(text):
    return " ".join(text.upper().split())


def report(text):
    """The first signal report in a turn, or "". Not one it only thanks for."""
    t = _up(text)
    for rx in (KEYED_RST, PLAIN_RST):
        for m in rx.finditer(t):
            if not THANKS.search(t[:m.start()]):
                return m.group(1).replace("N", "9")
    return ""


def grid(text):
    t = _up(text)
    m = KEYED_GRID.search(t)
    if m:
        return m.group(1)
    return next((m.group(1) for m in PLAIN_GRID.finditer(t) if not m.group(1).endswith("73")), "")


def name(text):
    return next((m.group(1) for m in NAME.finditer(_up(text)) if m.group(1) not in NOT_NAMES), "")


def names_call(text, call):
    return bool(call) and bool(re.search(rf"(?<![A-Z0-9]){re.escape(call)}(?![A-Z0-9])", text.upper()))


def fill(lines, line_id, call, mycall):
    """`lines` = rx.Lines, `line_id`/`call` = the signal picked on the screen and the
    callsign shown for it ("" if none was read).
    -> {"call", "grid", "rst_sent", "rst_rcvd", "name", "time_on" (ms) or None, "hz"}"""
    turns = []                           # (bubble, its line)
    for line in lines.lines.values():
        for b in line.bubbles(lines.known):
            if b.get("mine"):            # ours: to them, or on their line and to nobody else
                other = calls(f"{b['text']} ", lines.known)[1]
                ok = names_call(b["text"], call) or (line.id == line_id and (not other or not call))
            else:                        # theirs, or too garbled to say whose
                ok = b["from"] == call or (line.id == line_id and not b["from"])
            if ok:
                turns.append((b, line))
    turns.sort(key=lambda x: x[0]["t"])
    for i in range(len(turns) - 1, 0, -1):
        if turns[i][0]["t"] - turns[i - 1][0]["t"] > GAP_SEC * 1000:
            turns = turns[i:]
            break
    theirs = [b["text"] for b, _ in turns if not b.get("mine")]
    # the QSO starts when one of you first calls the other, not at a CQ
    first = next((i for i, (b, _) in enumerate(turns)
                  if (names_call(b["text"], call) if b.get("mine") else names_call(b["text"], mycall))), None)
    if first is None:
        first = next((i for i, (b, _) in enumerate(turns) if b.get("mine") and not CQ_RE.search(b["text"].upper())), None)
    qso = turns[first:] if first is not None else []
    mine = [(b, line) for b, line in turns if b.get("mine")]
    at = mine[-1][1] if mine else lines.lines.get(line_id)

    def find(read, texts):
        return next((r for r in map(read, texts) if r), "")
    return {"call": call, "grid": find(grid, theirs), "name": find(name, theirs),
            "rst_sent": find(report, [b["text"] for b, _ in qso if b.get("mine")]),
            "rst_rcvd": find(report, [b["text"] for b, _ in qso if not b.get("mine")]),
            "time_on": qso[0][0]["t"] if qso else None, "hz": round(at.hz) if at else None}
