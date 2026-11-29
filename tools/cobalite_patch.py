#!/usr/bin/env python3
"""H4: version-gated, byte-verified patches of the stock Cobalt 2.1 update files. Never opens MIDI and never
flashes anything; it only reads a stock file and writes a new file under cobalt_work/h4/.

Every patch names the exact stock container and image it applies to (SHA-256, from
research/cobalt8-2.1-startup.json), the image address, the original bytes and the replacement. The tool
refuses any other input, any mismatch in the original bytes, and any replacement that would change the
image length or overrun a string's NUL terminator. The patched image is re-encoded with the same container
format the stock file uses (167-byte SysEx frames: 7-bit groups and a 16-bit nibble checksum per 128-byte
packet); the encoder is first checked by re-encoding the unmodified stock image and comparing it byte for
byte with the input file.

Unknowns (documented, not solved): the panel bootloader at 0x400000-0x40FFFF is not in the update file, so
whether it checks anything beyond the per-packet checksums (a whole-image CRC or signature) is unknown. A
patched file is for the emulator only until that is established. See research/H4-patching.md.

    python tools/cobalite_patch.py list
    python tools/cobalite_patch.py apply oled-version-banner [--stock stock]
    python tools/cobalite_patch.py verify oled-version-banner [--stock stock]   # emulator comparison
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
from cobalt_fetch_probe import BASE, PREFIX, ROLES, decode  # noqa: E402

MANIFEST = ROOT / 'research' / 'cobalt8-2.1-startup.json'
OUT = ROOT / 'cobalt_work' / 'h4'


class PatchError(Exception):
    pass


PATCHES = {
    'oled-version-banner': {
        'role': 'panel',
        'description': 'Change the panel firmware version format string "COBALT8 %d.%0d" (one reference, from '
                       'the literal pool at 0x41e01c) to "Cobalite %d.%d": same length, same two integer '
                       'conversions (%0d with no width prints like %d), NUL terminator kept. Only the text the '
                       'panel draws changes.',
        'edits': [{'address': 0x446780, 'original': b'COBALT8 %d.%0d\x00', 'replacement': b'Cobalite %d.%d\x00'}],
        'expect_text_change': ('COBALT8', 'Cobalite'),
    },
    'oled-incorrect-firmware': {
        'role': 'panel',
        'description': 'Change "Incorrect Firmware" (shown when the user signature does not identify a Cobalt) '
                       'to "Wrong product ID" (same length). The text still says what is wrong; it is visible in '
                       'the emulator with an erased signature, so it is the easiest patch to check.',
        'edits': [{'address': 0x445864, 'original': b'Incorrect Firmware\x00', 'replacement': b'Wrong product ID\x00\x00\x00'}],
        'expect_text_change': ('Incorrect Firmware', 'Wrong product ID'),
    },
}


# Container ---------------------------------------------------------------------------------------------
def encode(role: str, image: bytes) -> bytes:
    """Inverse of cobalt_fetch_probe.decode() for a whole number of 128-byte packets."""
    if len(image) % 128:
        raise PatchError('image length must be a whole number of 128-byte packets')
    r = ROLES.index(role)
    count = len(image) // 128
    head = PREFIX + bytes([r])
    out = bytearray(head + bytes([0x7F, count & 127, count >> 7, 0xF7]))
    for i in range(count):
        u = image[i * 128:(i + 1) * 128] + bytes(5)                # 133 bytes = 19 groups of 7; tail must be 0
        body = bytearray()
        for g in range(19):
            bits = 0
            for j in range(7):
                b = u[g * 7 + j]
                body.append(b & 127)
                bits |= (b >> 7) << (6 - j)
            body.append(bits)
        s = sum(u[:128])
        out += head + bytes([0, i & 127, i >> 7]) + body + bytes([(s >> 8) & 15, (s >> 12) & 15, s & 15, (s >> 4) & 15, 0xF7])
    out += head + b'\x7e\xf7'
    return bytes(out)


def pinned(role: str) -> dict:
    doc = json.loads(MANIFEST.read_text(encoding='utf-8'))
    for entry in doc['images']:
        if entry['role'] == role:
            return entry
    raise PatchError(f'no pinned entry for {role}')


def load_stock(folder, role):
    entry = pinned(role)
    path = pathlib.Path(folder) / entry['file']
    if not path.is_file():
        raise PatchError(f'{path}: stock file not found')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry['container_sha256']:
        raise PatchError(f'{path}: not the pinned 2.1 {role} file (container SHA-256 differs); refusing to patch')
    report, image = decode(raw)
    if report['image_sha256'] != entry['image_sha256'] or report['container_bytes'] != len(raw):
        raise PatchError(f'{path}: decoded image does not match the pinned manifest')
    if encode(role, image) != raw:
        raise PatchError('container encoder does not reproduce the stock file; refusing to write anything')
    return entry, raw, image


def apply(name, folder):
    if name not in PATCHES:
        raise PatchError(f'unknown patch {name!r}; choose from {", ".join(PATCHES)}')
    p = PATCHES[name]
    entry, raw, image = load_stock(folder, p['role'])
    out = bytearray(image)
    for e in p['edits']:
        off, old, new = e['address'] - BASE, e['original'], e['replacement']
        if len(new) != len(old):
            raise PatchError(f'{name}: replacement at {e["address"]:#x} changes length ({len(old)} -> {len(new)})')
        if old.endswith(b'\x00') and not new.endswith(b'\x00'):
            raise PatchError(f'{name}: replacement at {e["address"]:#x} drops the NUL terminator')
        if bytes(out[off:off + len(old)]) != old:
            raise PatchError(f'{name}: bytes at {e["address"]:#x} are {bytes(out[off:off + len(old)])!r}, expected {old!r}')
        out[off:off + len(new)] = new
    out = bytes(out)
    container = encode(p['role'], out)
    report, check = decode(container)
    if check != out or not report['vectors_plausible']:
        raise PatchError('re-encoded container does not decode to the patched image')
    OUT.mkdir(parents=True, exist_ok=True)
    file = f'Cobalt8_{p["role"]}_2-1+{name}.syx'
    (OUT / file).write_bytes(container)
    changed = sum(a != b for a, b in zip(image, out))
    manifest = {'format': 'cobalite-h4-patched-v1', 'patch': name, 'description': p['description'],
                'base': {'file': entry['file'], 'container_sha256': entry['container_sha256'], 'image_sha256': entry['image_sha256']},
                'edits': [{'address': hex(e['address']), 'original': e['original'].hex(), 'replacement': e['replacement'].hex()} for e in p['edits']],
                'bytes_changed': changed, 'flashed': False,
                'warning': 'Emulator use only. Bootloader integrity checks are unknown; do not send to a device.',
                'images': [{'role': p['role'], 'file': file, 'container_bytes': len(container), 'image_bytes': len(out),
                            'container_sha256': hashlib.sha256(container).hexdigest(),
                            'image_sha256': hashlib.sha256(out).hexdigest(), 'sp': report['sp'], 'reset': report['reset']}]}
    (OUT / f'{name}.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    return manifest


# Emulator verification ---------------------------------------------------------------------------------
def _run(image, signature, limit):
    from emulator.display import OLED
    from emulator.machine import Machine
    m = Machine(image, 'h3', signature, board='assumed')
    r = m.run(limit)
    oled = OLED().feed(m.spi.tx)
    return m, r, oled


def verify(name, folder, limit=12_000_000):
    """Run stock and patched panel images side by side (same signature, same instruction budget) and compare
    everything except the pixels of the changed text."""
    sys.path.insert(0, str(ROOT))
    from emulator.image import load, load_manifest
    from emulator.peripherals import ERASED_SIGNATURE, Fixture
    manifest = apply(name, folder)
    p = PATCHES[name]
    stock = load(pathlib.Path(folder) / pinned(p['role'])['file'])
    patched = load(OUT / manifest['images'][0]['file'], {e['role']: e for e in manifest['images']})
    sigs = [('erased', ERASED_SIGNATURE),
            ('synthetic Cobalt8M', Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'))]
    results = []
    for label, sig in sigs:
        ms, rs, os_ = _run(stock, sig, limit)
        mp, rp, op = _run(patched, sig, limit)
        fs, fp = os_.distinct_frames(), op.distinct_frames()
        cmd = lambda tx: [v for c, v, l in tx if not l[3] >> 31 & 1]          # PD31 low: OLED command bytes
        diffs = []
        for (_, a), (_, b) in zip(fs, fp):
            cells = [(y, x) for y in range(64) for x in range(128) if a[y][x] != b[y][x]]
            diffs.append(None if not cells else {'rows': [min(c[0] for c in cells), max(c[0] for c in cells)],
                                                  'columns': [min(c[1] for c in cells), max(c[1] for c in cells)],
                                                  'pixels': len(cells)})
        results.append({
            'signature': label,
            'stop': {'stock': rs['reason'], 'patched': rp['reason']},
            'trapped': rs['trapped'] or rp['trapped'],
            'frames': {'stock': len(fs), 'patched': len(fp)},
            'frame_differences': diffs,
            'oled_command_bytes_identical': cmd(ms.spi.tx) == cmd(mp.spi.tx),
            'uart_output_identical': all(bytes(ms.uarts[k].tx) == bytes(mp.uarts[k].tx) for k in ms.uarts),
            'pio_latches_identical': [x.odsr for x in ms.pio] == [x.odsr for x in mp.pio],
            'exceptions_identical': ms.exceptions.taken == mp.exceptions.taken,
            'instructions': {'stock': ms.cpu.completed, 'patched': mp.cpu.completed},
            'stock_frame_lit': [sum(map(sum, f)) for _, f in fs], 'patched_frame_lit': [sum(map(sum, f)) for _, f in fp],
        })
        if label == 'erased' or name == 'oled-version-banner':
            from emulator.display import png
            for tag, frames in (('stock', fs), ('patched', fp)):
                for i, (_, px) in enumerate(frames):
                    (OUT / f'{name}-{label.split()[0]}-{tag}-{i:02d}.png').write_bytes(png(px))
    report = {'patch': name, 'manifest': manifest, 'results': results}
    (OUT / f'{name}-verify.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list')
    for c in ('apply', 'verify'):
        s = sub.add_parser(c)
        s.add_argument('patch')
        s.add_argument('--stock', default=str(ROOT / 'stock'))
        if c == 'verify':
            s.add_argument('--limit', type=int, default=12_000_000)
    a = ap.parse_args(argv)
    try:
        if a.cmd == 'list':
            for k, p in PATCHES.items():
                print(f'{k}: {p["description"]}')
        elif a.cmd == 'apply':
            m = apply(a.patch, a.stock)
            print(f'wrote {OUT / m["images"][0]["file"]} ({m["bytes_changed"]} image bytes changed; not flashed)')
        else:
            r = verify(a.patch, a.stock, a.limit)
            print(json.dumps(r['results'], indent=1))
    except PatchError as exc:
        print(f'refused: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
