"""Cobalite stock-firmware emulator CLI. Offline only: never opens MIDI or touches a device.

    python -m emulator verify stock                 # pinned hashes + six differential startup checks
    python -m emulator run stock --role panel       # bounded run, JSON report in cobalt_work/
    python -m emulator status stock                 # where each role currently stops (h3 models)
    python -m emulator display stock --board assumed --signature research/fixtures/synthetic-cobalt8m-signature.json
                                                    # panel OLED frames drawn by the stock firmware
    python -m emulator system stock --ms 120        # panel, master and two slaves linked on one clock

`stock` is a folder holding your own official update files (see docs/EMULATOR_H2.md). Reports are written
to the ignored cobalt_work/ folder and contain addresses, register values and MMIO metadata only - never
firmware bytes.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

from .image import ROOT, ImageError, load, load_folder, load_manifest, sha256_file
from .machine import MODES, Machine
from .peripherals import ERASED_SIGNATURE, Fixture

MAX_LIMIT = 200_000_000
WORK = ROOT / 'cobalt_work'


def _limit(text):
    n = int(text.replace('_', ''))
    if not 1 <= n <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f'limit must be between 1 and {MAX_LIMIT}')
    return n


def cmd_verify(a):
    from .differential import compare
    folder = pathlib.Path(a.folder)
    manifest = load_manifest()
    before = {r: sha256_file(folder / e['file']) for r, e in manifest.items()}
    images = load_folder(folder, manifest)
    ok = True
    for role, image in images.items():
        for mode in ('strict', 'scb'):
            r = compare(image, mode)
            ok &= r['match']
            u, ref = r['unicorn'], r['reference']
            note = f' ({ref["it_condition_failed"]} condition-failed IT instructions)' if ref['it_condition_failed'] else ''
            print(f'{role:6} {mode:6} {"MATCH" if r["match"] else "DIFF "} {u["completed"]:>7} instructions{note}; '
                  f'{u["stop_pc"]}; {u["reason"]}')
            for d in r['differences']:
                print('    ' + d)
    after = {r: sha256_file(folder / e['file']) for r, e in manifest.items()}
    if before != after:
        print('Input files changed during verification!')
        ok = False
    print('All six startup traces match the pinned interpreter: stop PC, reason, normalised instruction count, '
          'core registers, flags and SRAM.' if ok else 'Differences found; see above.')
    return 0 if ok else 1


def _signature(a):
    return Fixture.load(a.signature) if a.signature else ERASED_SIGNATURE


def _run(path, role, mode, limit, signature, board='strict', slave_instance='A'):
    before = sha256_file(path)
    image = load(path, role=role)
    m = Machine(image, mode, signature, board=board, slave_instance=slave_instance)
    t = time.perf_counter()
    result = m.run(limit)
    seconds = time.perf_counter() - t
    rep = m.report(result, limit)
    rep['host_seconds'] = round(seconds, 2)
    rep['input_unchanged'] = sha256_file(path) == before
    return rep


def cmd_run(a):
    entry = load_manifest()[a.role]
    path = pathlib.Path(a.folder) / entry['file']
    rep = _run(path, a.role, a.mode, a.limit, _signature(a), a.board, a.slave_instance)
    suffix = '' if a.board == 'strict' else f'-{a.board}' + (f'-{a.slave_instance}' if a.role == 'slave' else '')
    out = pathlib.Path(a.out) if a.out else WORK / f'{a.role}-{a.mode}{suffix}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2), encoding='utf-8')
    print(f'{a.role} {a.mode}: {rep["instructions_completed"]:,} instructions in {rep["host_seconds"]} s; '
          f'stop {rep["stop_pc"]}: {rep["reason"]}')
    print(f'report: {out}')
    return 0 if rep['input_unchanged'] else 1


STOPS = ROOT / 'research' / 'cobalt8-2.1-h3-stops.json'


def cmd_system(a):
    from .system import System
    s = System(a.folder, board=a.board, signature=_signature(a), quantum_us=a.quantum_us, spi_links=not a.no_spi_links,
               gpio_links=False if a.no_gpio_links else None)
    if a.nvm and (pathlib.Path(a.nvm) / 'nvm.json').is_file():
        meta = s.load_nvm(a.nvm)
        print(f'loaded master EEPROM/data flash from {a.nvm} (saved at {meta["virtual_time_ms"]} ms of an earlier run)')
    t = time.perf_counter()
    step = max(1.0, a.ms / 10)
    done = 0.0
    while done < a.ms and s.stopped is None:
        s.run(min(step, a.ms - done))
        done += step
        d = s.describe()
        print(f'{d["virtual_time_ms"]:8.1f} ms virtual ({time.perf_counter() - t:5.0f} s host)  ' +
              '  '.join(f'{k} {v["instructions"]:,}' for k, v in d['processors'].items()))
    d = s.describe()
    if d['stopped']:
        print(f'stopped: {d["stopped"]["processor"]} at {d["stopped"]["pc"]}: {d["stopped"]["reason"]}')
    for link in d['links']:
        print(f'{link["link"]}: ' + (', '.join(f'{t["t_us"] / 1000:.2f} ms {t["from"]}: {t["bytes"]}' for t in link['transfers'])
                                    or 'no traffic'))
    for link in d['gpio_links']:
        print(f'{link["link"]}: {link["edges"]} edges')
    for link in d['spi_links']:
        print(f'{link["link"]}: {link["frames"]} frames ' +
              ', '.join(f'{f["mosi"]}->{f["miso"]}' for f in link['first_frames'][:8]))
    print('master console:\n  ' + d['master_console'].strip().replace('\n', '\n  '))
    if a.nvm:
        s.save_nvm(a.nvm)
        print(f'saved master EEPROM/data flash to {a.nvm}')
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / 'system.json').write_text(json.dumps(d, indent=2), encoding='utf-8')
    print(f'report: {(WORK / "system.json").relative_to(ROOT)}')
    return 0


def cmd_display(a):
    from .display import OLED, png
    entry = load_manifest()['panel']
    path = pathlib.Path(a.folder) / entry['file']
    before = sha256_file(path)
    m = Machine(load(path, role='panel'), 'h3', _signature(a), board=a.board)
    t = time.perf_counter()
    r = m.run(a.limit)
    oled = OLED().feed(m.spi.tx)
    WORK.mkdir(parents=True, exist_ok=True)
    frames = oled.distinct_frames()
    print(f'panel: {m.cpu.completed:,} instructions in {time.perf_counter() - t:.0f} s; stop: {r["reason"]}')
    print(f'board: {m.board.name}; signature: {m.eefc.signature.label}')
    print(f'display: {len(oled.frames)} frames sent, {len(frames)} distinct; init: {oled.describe()["init_commands"]}')
    for i, f in frames[-a.keep:]:
        out = WORK / f'panel-oled-{i:04d}.png'
        out.write_bytes(png(f))
        lit = sum(map(sum, f))
        print(f'  frame {i:4}: {lit:5} lit pixels -> {out.relative_to(ROOT)}')
    for u in m.uarts.values():
        if u.tx:
            print(f'{u.NAME} ({u.baud()} baud) sent {len(u.tx)} bytes: {u.tx[:32].hex(" ")}')
    if sha256_file(path) != before:
        print('Input file changed!')
        return 1
    return 0


def cmd_status(a):
    manifest = load_manifest()
    roles = {}
    print(f'board profile: {a.board}')
    targets = [(r, 'A') for r in manifest] + ([('slave', 'B')] if a.board == 'assumed' else [])
    for role, inst in targets:
        entry = manifest[role]
        rep = _run(pathlib.Path(a.folder) / entry['file'], role, 'h3', a.limit, _signature(a), a.board, inst)
        label = f'{role} {inst}' if role == 'slave' and a.board == 'assumed' else role
        print(f'{label:8} {rep["instructions_completed"]:>11,} instructions  stop {rep["stop_pc"]:>10}  {rep["reason"]}')
        used = rep['board']['assumptions_used']
        if used:
            print('         assumptions used: ' + ', '.join(f'{k} x{n}' for k, n in used.items()))
        roles[label] = {'image_sha256': rep['image_sha256'], 'instructions_completed': rep['instructions_completed'],
                       'stop_pc': rep['stop_pc'], 'reason': rep['reason'],
                       'models': [m['name'] for m in rep['models']]}
    if a.record:
        doc = {'format': 'cobalite-h3-stops-v1', 'mode': 'h3', 'instruction_limit': a.limit, 'board': a.board,
               'signature_fixture': _signature(a).label, 'backend': rep['backend'].split(' (')[0],
               'note': 'Where each role stops with the h3 models. Re-record deliberately when a model is added; '
                       'tests fail if a stop changes unexpectedly. Metadata only, no firmware bytes.',
               'roles': roles}
        path = STOPS if a.board == 'strict' else STOPS.with_name(STOPS.stem + '-assumed.json')
        path.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
        print(f'recorded {path.relative_to(ROOT)}')
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='python -m emulator', description=__doc__.split('\n')[0])
    sub = p.add_subparsers(dest='cmd', required=True)
    v = sub.add_parser('verify', help='check pinned hashes and the six differential startup traces')
    v.add_argument('folder', nargs='?', default='stock')
    r = sub.add_parser('run', help='bounded run of one role, JSON report')
    r.add_argument('folder', nargs='?', default='stock')
    r.add_argument('--role', choices=('panel', 'master', 'slave'), required=True)
    r.add_argument('--mode', choices=MODES, default='h3')
    r.add_argument('--limit', type=_limit, default=5_000_000)
    r.add_argument('--signature', help='JSON user-signature fixture marked "synthetic": true (default: erased)')
    r.add_argument('--out', help='report path (default cobalt_work/<role>-<mode>.json)')
    r.add_argument('--board', choices=('strict', 'assumed'), default='strict',
                   help='board inputs: strict traps on unknown pins/ADC; assumed applies labelled assumptions')
    r.add_argument('--slave-instance', choices=('A', 'B'), default='A')
    s = sub.add_parser('status', help='where each role currently stops with the h3 models')
    s.add_argument('folder', nargs='?', default='stock')
    s.add_argument('--limit', type=_limit, default=5_000_000)
    s.add_argument('--signature')
    s.add_argument('--board', choices=('strict', 'assumed'), default='strict')
    s.add_argument('--record', action='store_true', help='write the stops to research/cobalt8-2.1-h3-stops.json')
    d = sub.add_parser('display', help='render the panel OLED frames the stock firmware draws')
    d.add_argument('folder', nargs='?', default='stock')
    d.add_argument('--limit', type=_limit, default=60_000_000)
    d.add_argument('--signature')
    d.add_argument('--board', choices=('strict', 'assumed'), default='assumed')
    d.add_argument('--keep', type=int, default=4, help='how many of the last distinct frames to save')
    y = sub.add_parser('system', help='run panel, master and both slaves together with serial links')
    y.add_argument('folder', nargs='?', default='stock')
    y.add_argument('--ms', type=float, default=120.0, help='virtual milliseconds to run')
    y.add_argument('--signature', help='user-signature fixture for the panel (default: erased)')
    y.add_argument('--board', choices=('strict', 'assumed'), default='assumed')
    y.add_argument('--quantum-us', type=float, default=10.0)
    y.add_argument('--no-spi-links', action='store_true', help='leave the master-slave SPI links unconnected')
    y.add_argument('--nvm', help='folder for the master EEPROM/data-flash state: loaded at start if present, saved at the end '
                                 '(keep it under cobalt_work/)')
    y.add_argument('--no-gpio-links', action='store_true', help='leave master PD10 unconnected to the slaves (GPIO_PD10)')
    a = p.parse_args(argv)
    try:
        return {'verify': cmd_verify, 'run': cmd_run, 'status': cmd_status, 'display': cmd_display,
                'system': cmd_system}[a.cmd](a)
    except (ImageError, FileNotFoundError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
