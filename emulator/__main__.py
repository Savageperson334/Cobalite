"""Cobalite stock-firmware emulator CLI. Offline only: never opens MIDI or touches a device.

    python -m emulator verify stock                 # pinned hashes + six differential startup checks
    python -m emulator run stock --role panel       # bounded run, JSON report in cobalt_work/
    python -m emulator status stock                 # where each role currently stops (h3 models)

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


def _run(path, role, mode, limit, signature):
    before = sha256_file(path)
    image = load(path, role=role)
    m = Machine(image, mode, signature)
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
    rep = _run(path, a.role, a.mode, a.limit, _signature(a))
    out = pathlib.Path(a.out) if a.out else WORK / f'{a.role}-{a.mode}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2), encoding='utf-8')
    print(f'{a.role} {a.mode}: {rep["instructions_completed"]:,} instructions in {rep["host_seconds"]} s; '
          f'stop {rep["stop_pc"]}: {rep["reason"]}')
    print(f'report: {out}')
    return 0 if rep['input_unchanged'] else 1


STOPS = ROOT / 'research' / 'cobalt8-2.1-h3-stops.json'


def cmd_status(a):
    manifest = load_manifest()
    roles = {}
    for role, entry in manifest.items():
        rep = _run(pathlib.Path(a.folder) / entry['file'], role, 'h3', a.limit, _signature(a))
        print(f'{role:6} {rep["instructions_completed"]:>10,} instructions  stop {rep["stop_pc"]:>10}  {rep["reason"]}')
        roles[role] = {'image_sha256': rep['image_sha256'], 'instructions_completed': rep['instructions_completed'],
                       'stop_pc': rep['stop_pc'], 'reason': rep['reason'],
                       'models': [m['name'] for m in rep['models']]}
    if a.record:
        doc = {'format': 'cobalite-h3-stops-v1', 'mode': 'h3', 'instruction_limit': a.limit,
               'signature_fixture': _signature(a).label, 'backend': rep['backend'].split(' (')[0],
               'note': 'Where each role stops with the h3 models. Re-record deliberately when a model is added; '
                       'tests fail if a stop changes unexpectedly. Metadata only, no firmware bytes.',
               'roles': roles}
        STOPS.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
        print(f'recorded {STOPS.relative_to(ROOT)}')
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
    s = sub.add_parser('status', help='where each role currently stops with the h3 models')
    s.add_argument('folder', nargs='?', default='stock')
    s.add_argument('--limit', type=_limit, default=5_000_000)
    s.add_argument('--signature')
    s.add_argument('--record', action='store_true', help='write the stops to research/cobalt8-2.1-h3-stops.json')
    a = p.parse_args(argv)
    try:
        return {'verify': cmd_verify, 'run': cmd_run, 'status': cmd_status}[a.cmd](a)
    except (ImageError, FileNotFoundError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
