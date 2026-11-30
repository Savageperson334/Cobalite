#!/usr/bin/env python3
"""Work every front-panel control of the emulated stock panel once and record what the firmware does.

Boots the four-processor system to the home screen (assumed board, synthetic Cobalt8M signature, master
EEPROM/flash state from --nvm), then, for each control the firmware itself scans, forks a copy of the whole
emulator, moves that one control and records:

  * the packets the panel sends the master (COBS-framed 4-byte USB-MIDI-style packets on UART1),
  * the display the firmware draws afterwards (decoded from its own SPI traffic) as a PNG,
  * for buttons, also the display while the button is held.

Encoder pins and the button bit map are read from the firmware's RAM (emulator/panel_controls.py), not typed
in. Every input is a labelled experiment input. Results go to --out (keep it under cobalt_work/, which is
ignored): one JSON and PNG per control, controls.json, and contact sheets if Pillow is installed.
Linux only (os.fork). Never opens MIDI or a device.

    python tools/h3_panel_controls.py --nvm cobalt_work/nvm-factory
    python tools/h3_panel_controls.py --only enc00,btn04,expression
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from emulator.display import OLED, png  # noqa: E402
from emulator.panel_controls import ANALOG, NAMES, PanelControls  # noqa: E402
from emulator.peripherals import Fixture  # noqa: E402
from emulator.system import System  # noqa: E402


def cobs_packets(data: bytes):
    out = []
    for frame in data.split(b'\x00'):
        if not frame:
            continue
        dec, i = bytearray(), 0
        while i < len(frame):
            c = frame[i]
            dec += frame[i + 1:i + c]
            i += c
            if c < 0xFF and i < len(frame):
                dec.append(0)
        out += [bytes(dec[k:k + 4]) for k in range(0, len(dec), 4)]
    return out


def describe_packet(p: bytes) -> str:
    if len(p) == 4 and p[1] & 0xF0 == 0xB0:
        return f'control {p[2]:#04x} = {p[3]}'
    if len(p) == 4 and p[1] & 0xF0 == 0xC0:
        return f'program change {p[2]}'
    if len(p) >= 2 and p[1] >= 0xF8:
        return {0xFA: 'MIDI Start', 0xFB: 'MIDI Continue', 0xFC: 'MIDI Stop'}.get(p[1], f'real-time {p[1]:#04x}')
    return p.hex(' ')


def screen(panel):
    return OLED().feed(panel.spi.tx).pixels()


def act(s, c: PanelControls, name: str) -> dict:
    """Move one control in this (forked) copy; returns extra screens keyed by suffix."""
    held = {}
    if name.startswith('enc'):
        c.turn(int(name[3:]), 4)
    elif name.startswith('btn'):
        c.hold(int(name[3:]), True)
        s.run(60)
        held['held'] = screen(c.panel)
        c.hold(int(name[3:]), False)
    elif name == 'pedal_switch':
        c.pedal_switch(True)
        s.run(60)
        c.pedal_switch(False)
    else:
        for value in (0x900, 0xA00, 0xC00, 0xFFF, 0x800, 0x400, 0x000, 0x800):
            c.analog(name, value)
            s.run(40)
    s.run(60)
    return held


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--stock', default=str(ROOT / 'stock'))
    ap.add_argument('--nvm', default=str(ROOT / 'cobalt_work' / 'nvm-factory'))
    ap.add_argument('--out', default=str(ROOT / 'cobalt_work' / 'controls'))
    ap.add_argument('--only', default='', help='comma-separated control names (enc00, btn04, pedal_switch, expression, ...)')
    ap.add_argument('--jobs', type=int, default=os.cpu_count() or 1)
    a = ap.parse_args(argv)
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    s = System(a.stock, signature=Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'))
    if a.nvm and (pathlib.Path(a.nvm) / 'nvm.json').is_file():
        s.load_nvm(a.nvm)
    console = lambda: bytes(s.m['master'].uarts['USART0'].tx).decode('latin-1')
    while 'WholeSynthIsReady' not in console() and s.stopped is None:
        s.run(25)
        if int(s.time_us / 1000) % 250 == 0:
            print(f'{s.time_us / 1000:.0f} ms booting', flush=True)
    s.run(150)
    if s.stopped is not None:
        print('boot stopped:', s.stopped)
        return 1
    c = PanelControls(s)
    layout = c.describe()
    (out / 'home.png').write_bytes(png(screen(c.panel), scale=4))
    names = list(layout['encoders']) + list(layout['buttons']) + ['pedal_switch'] + list(ANALOG)
    if a.only:
        wanted = [n.strip() for n in a.only.split(',') if n.strip()]
        unknown = [n for n in wanted if n not in names]
        if unknown:
            print('unknown controls:', ', '.join(unknown), '\nknown:', ' '.join(names))
            return 2
        names = wanted
    link = s.links[0]
    running = set()
    for name in names:
        while len(running) >= max(1, a.jobs):
            running.discard(os.wait()[0])
        pid = os.fork()
        if pid:
            running.add(pid)
            continue
        start = len(link.log)
        held = act(s, c, name)
        sent = b''.join(d for _, src, d in link.log[start:] if src == 'panel')
        packets = cobs_packets(sent)
        (out / f'{name}.png').write_bytes(png(screen(c.panel), scale=4))
        for suffix, px in held.items():
            (out / f'{name}-{suffix}.png').write_bytes(png(px, scale=4))
        (out / f'{name}.json').write_text(json.dumps({
            'control': name, 'input': layout['encoders'].get(name) or layout['buttons'].get(name) or name,
            'packets_to_master': [p.hex(' ') for p in packets[:64]], 'packet_count': len(packets),
            'decoded': [describe_packet(p) for p in packets[:64]], 'stopped': s.stopped,
            'observed_name': NAMES.get(name)}, indent=1))
        os._exit(0)
    while running:
        running.discard(os.wait()[0])

    results = {n: json.loads((out / f'{n}.json').read_text()) for n in names if (out / f'{n}.json').is_file()}
    (out / 'controls.json').write_text(json.dumps({
        'label': 'EXPERIMENT: assumed board, synthetic Cobalt8M signature, emulated inputs; not a hardware measurement',
        'layout': layout, 'results': results}, indent=1))
    for n in names:
        r = results.get(n)
        if r is None:
            print(f'{n:13} no result')
            continue
        first = '; '.join(dict.fromkeys(d.split(' = ')[0] for d in r['decoded'])) or '(nothing sent)'
        print(f'{n:13} {str(r["input"].get("pins") or r["input"].get("input") if isinstance(r["input"], dict) else r["input"]):28} '
              f'{r["packet_count"]:3} packets: {first[:60]:60} {r["observed_name"] or ""}')
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print('Pillow not installed: no contact sheets')
        return 0
    shots = sorted(p for p in out.glob('*.png') if not p.name.startswith('sheet'))
    cols, cell_w, cell_h = 4, 276, 160
    for k in range(0, len(shots), 24):
        group = shots[k:k + 24]
        sheet = Image.new('RGB', (cols * cell_w, -(-len(group) // cols) * cell_h), (40, 40, 40))
        draw = ImageDraw.Draw(sheet)
        for i, path in enumerate(group):
            x, y = (i % cols) * cell_w + 6, (i // cols) * cell_h + 6
            draw.text((x, y), path.stem, fill=(255, 220, 0))
            sheet.paste(Image.open(path).convert('RGB').resize((264, 136)), (x, y + 16))
        sheet.save(out / f'sheet-{k // 24}.png')
    print(f'results in {out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
