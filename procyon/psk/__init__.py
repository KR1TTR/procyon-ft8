"""PSK31 for Procyon (ProcyonEX).

    pskenc.synth(text, hz)          text -> audio
    pskdec.Band().feed(audio)       audio -> characters of every PSK31 signal in the passband
    rx.PskRx                        the live receiver behind the PSK31 screen
    tx.PskTx                        sends what's typed there, through the engine's PTT + audio path
"""
