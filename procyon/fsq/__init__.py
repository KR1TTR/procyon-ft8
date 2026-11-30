"""Procyon's own FSQ modem (ProcyonEX), receive only for now.

    varicode.encode(text) / varicode.Decoder   text <-> 5-bit symbols
    fsqenc.synth(text, baud)                   text -> audio (test signals)
    fsqdec.Demod(baud, center).feed(audio)     audio -> characters, as they arrive

FSQ ("Fast Simple QSO", ZL1BPU and G4UCJ) is 33-tone IFK+ at 1.5 to 6 baud on
a fixed audio frequency, usually 1500 Hz. The parameters and Varicode table
follow fldigi's FSQ (src/fsq, GPLv3).
"""
