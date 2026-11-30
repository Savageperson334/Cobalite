#!/usr/bin/env python3
"""Labelled experiment: play one MIDI note into the stock firmware and record what reaches the codec.

NOT part of the normal boot path. The four processors boot normally (assumed board) from a saved post-
factory-init state (`--nvm`, written by `python -m emulator system ... --nvm`). After the master reports
"WholeSynthIsReady", this script feeds MIDI bytes into the panel's UART0 receive line (31,250 baud, one byte
per 320 us), as a keyboard on MIDI IN would. These bytes are labelled SYNTHETIC MIDI INPUT; nothing in the
modelled board produces them.

Recorded:
  * every 32-bit word the master's SSC sends to the codec (DAC input), written as a stereo 32-bit WAV at the
    codec's actual sample rate (48,003.8 Hz, header rounded to 48,000);
  * every 16-bit word each slave sends the master over SPI (raw little-endian .bin);
  * the panel <-> master packets after the note, decoded.
Outputs go to cobalt_work/audio/ (ignored: they are the stock firmware's sound). Never opens MIDI or a device.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import struct
import sys
import wave

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from emulator.peripherals import Fixture  # noqa: E402
from emulator.system import System  # noqa: E402

LABEL = 'SYNTHETIC MIDI INPUT'
MIDI_BYTE_MS = 10 / 31250 * 1000            # 0.32 ms per byte on a MIDI line


def cobs_packets(data: bytes):
    out = []
    for frame in data.split(b'\x00')[:-1]:
        dec, i = bytearray(), 0
        while i < len(frame):
            c = frame[i]
            dec += frame[i + 1:i + c]
            i += c
            if c < 0xFF and i < len(frame):
                dec.append(0)
        out.append(bytes(dec))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--stock', default=str(ROOT / 'stock'))
    ap.add_argument('--nvm', default=str(ROOT / 'cobalt_work' / 'nvm-factory'))
    ap.add_argument('--program', type=int, help='send a MIDI Program Change (0-127) before the note')
    ap.add_argument('--note', type=int, default=60)
    ap.add_argument('--velocity', type=int, default=100)
    ap.add_argument('--channel', type=int, default=1, help='MIDI channel 1-16')
    ap.add_argument('--settle-ms', type=float, default=150, help='wait after WholeSynthIsReady before the note')
    ap.add_argument('--hold-ms', type=float, default=600)
    ap.add_argument('--tail-ms', type=float, default=400)
    ap.add_argument('--max-boot-ms', type=float, default=4000)
    a = ap.parse_args(argv)

    sig = Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json')
    s = System(a.stock, signature=sig)
    s.load_nvm(a.nvm)
    master, panel = s.m['master'], s.m['panel']
    words, word_t = [], []
    master.ssc.external['sink'] = lambda w: (words.append(w), word_t.append(master.cpu.count))
    for link in s.spi_links:
        link.capture = []

    def console():
        return bytes(master.uarts['USART0'].tx).decode('latin-1')

    while 'WholeSynthIsReady' not in console() and s.time_us < a.max_boot_ms * 1000 and s.stopped is None:
        s.run(25)
        print(f'{s.time_us / 1000:7.1f} ms booting', flush=True)
    if s.stopped is not None:
        print('stopped during boot:', s.describe()['stopped'])
        return 1
    s.run(a.settle_ms)
    events = []
    midi_in = panel.uarts['UART0']

    def send(msg, what):
        t0 = s.time_us / 1000
        for b in msg:
            midi_in.feed(bytes([b]))
            s.run(MIDI_BYTE_MS)
        events.append({'label': LABEL, 'event': what, 'bytes': msg.hex(' '), 't_ms': round(t0, 3),
                       'ssc_word_index': len(words)})
        print(f'{t0:9.3f} ms  {LABEL}: {what} ({msg.hex(" ")})', flush=True)

    panel_rx_before = sum(len(d) for _, src, d in s.links[0].log if src == 'panel')
    ch = (a.channel - 1) & 0xF
    if a.program is not None:
        send(bytes([0xC0 | ch, a.program & 0x7F]), f'Program Change {a.program} ch {a.channel}')
        s.run(60)
    send(bytes([0x90 | ch, a.note & 0x7F, a.velocity & 0x7F]), f'Note On {a.note} vel {a.velocity} ch {a.channel}')
    s.run(a.hold_ms)
    send(bytes([0x80 | ch, a.note & 0x7F, 0x40]), f'Note Off {a.note} ch {a.channel}')
    s.run(a.tail_ms)

    out = ROOT / 'cobalt_work' / 'audio'
    out.mkdir(parents=True, exist_ok=True)
    stem = f'note{a.note}' + (f'-prog{a.program}' if a.program is not None else '')
    # SSC: one word per half-frame; I2S left first. 32-bit signed samples.
    n = len(words) // 2 * 2
    with wave.open(str(out / f'{stem}-master-ssc-to-codec.wav'), 'wb') as w:
        w.setnchannels(2); w.setsampwidth(4); w.setframerate(48000)
        w.writeframes(struct.pack(f'<{n}I', *words[:n]))
    for link in s.spi_links:
        tag = 'slaveA' if 'slave A' in link.name else 'slaveB'
        (out / f'{stem}-{tag}-spi.bin').write_bytes(struct.pack(f'<{len(link.capture)}H', *link.capture))
    # Summaries ------------------------------------------------------------------------------------
    def signed(v):
        return v - (1 << 32) if v & 0x80000000 else v
    blocks = []
    for i in range(0, n, 256):                       # one XDMAC block = 256 words = 128 frames
        seg = [signed(v) for v in words[i:i + 256]]
        peak = max((abs(x) for x in seg), default=0)
        blocks.append({'first_word': i, 't_ms': round(word_t[i] / 300e3, 2), 'peak': peak,
                       'nonzero': sum(1 for x in seg if x)})
    panel_bytes = b''.join(d for _, src, d in s.links[0].log if src == 'panel')[panel_rx_before:]
    master_bytes = b''.join(d for _, src, d in s.links[0].log if src == 'master')
    spi = {}
    for link in s.spi_links:
        nz = sum(1 for v in link.capture if v)
        spi[link.name] = {'words': len(link.capture), 'nonzero': nz,
                          'distinct_values': len(set(link.capture[-20000:]))}
    report = {'label': LABEL, 'events': events, 'stopped': s.describe()['stopped'],
              'virtual_ms': round(s.time_us / 1000, 2), 'ssc_words': len(words),
              'blocks_with_signal': sum(1 for b in blocks if b['peak']), 'blocks': blocks,
              'panel_to_master_after_note': [p.hex(' ') for p in cobs_packets(panel_bytes)][:40],
              'master_to_panel_packets_total': len(cobs_packets(master_bytes)),
              'spi': spi, 'master_console_tail': console()[-600:]}
    (out / f'{stem}-report.json').write_text(json.dumps(report, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k != 'blocks'}, indent=1)[:4000])
    return 0


if __name__ == '__main__':
    sys.exit(main())
