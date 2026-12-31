"""PSK31 for Procyon (ProcyonEX), listen only so far.

    pskenc.synth(text, hz)          text -> audio (test signals)
    pskdec.Band().feed(audio)       audio -> characters of every PSK31 signal in the passband
    rx.PskRx                        the live receiver behind the PSK31 screen
"""
