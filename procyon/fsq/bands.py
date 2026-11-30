"""FSQ calling frequencies, by IARU region.

FSQ is meant for fixed, channelised use ("not a tune-around mode"). These
are the calling frequencies in the designers' FSQCALL Operating Rules
(ZL1BPU, March 2015: qsl.net/zl1bpu/MFSK/Rules.pdf), which also appear on
fsqcall.org (November 2026). Procyon takes them as "waterfall"
frequencies, as fsqcall.org and the North American operators do: the
radio's dial (USB) plus the 1500 Hz audio where FSQ sits.

One deliberate change: in Region 2 the 30 m frequency is 10143 kHz (dial
10141.5), where North American activity (KD8WCK's round-the-clock station
and the Wednesday night net) moved in 2025; the rules say 10144.
"""
from .fsqenc import CENTER

# region -> band -> waterfall frequency (Hz)
WATERFALL = {
    1: {"80m": 3_588_000, "40m": 7_044_000, "30m": 10_144_000},
    2: {"80m": 3_594_000, "40m": 7_104_000, "30m": 10_143_000},
    3: {"80m": 3_580_000, "40m": 7_105_000, "30m": 10_149_000},
}

# ITU zones of Asia that are in IARU Region 1: Asiatic Russia and the former
# Soviet republics, Mongolia, and the Middle East west of Iran
_ASIA_REGION1 = {20, 21, 22, 23, 24, 25, 26, 29, 30, 31, 32, 34, 35, 39, 75}


def region(entity):
    """IARU region (1, 2 or 3) for a cty.dat entry ({"cont", "itu", "country"}),
    or None if it can't tell."""
    if not entity:
        return None
    cont = entity.get("cont", "")
    try:
        itu = int(entity.get("itu", 0))
    except (TypeError, ValueError):
        itu = 0
    if cont in ("NA", "SA") or entity.get("country") == "Hawaii":
        return 2
    if cont in ("EU", "AF"):
        return 1
    if cont == "AS":
        return 1 if itu in _ASIA_REGION1 else 3
    if cont == "OC":
        return 3
    return None


def dials(reg):
    """band -> dial frequency (Hz) for FSQ at 1500 Hz audio, for a region."""
    return {band: hz - CENTER for band, hz in WATERFALL.get(reg, {}).items()}
