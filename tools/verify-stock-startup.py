#!/usr/bin/env python3
"""Reproduce pinned startup traces using local copies of the stock files."""
import argparse
import json
from pathlib import Path
from cobalt_fetch_probe import decode
from cobalt_reset_trace import CPU

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', nargs='?', default='stock')
    a = p.parse_args()
    baseline = json.loads((Path(__file__).resolve().parent.parent / 'research/cobalt8-2.1-startup.json').read_text())
    images = []
    for expected in baseline['images']:
        raw = (Path(a.folder) / expected['file']).read_bytes()
        info, image = decode(raw)
        for key in ('role','container_bytes','image_bytes','container_sha256','image_sha256','sp','reset'):
            if info[key] != expected[key]:
                raise SystemExit(f"{expected['role']}: {key} mismatch; refusing to run unknown image")
        if not info['vectors_plausible'] or len(raw) != info['container_bytes']:
            raise SystemExit('Invalid complete firmware container')
        images.append((expected, info, image))
    for expected, info, image in images:
        for mode in ('strict','scb'):
            result = CPU(info, image, mode == 'scb').run(1000000)
            for key in ('instructions_completed','stop_pc','reason'):
                if result[key] != expected[mode][key]:
                    raise SystemExit(f"{info['role']} {mode}: {key} mismatch: {result[key]}")
            print(f"{info['role']} {mode}: {result['instructions_completed']} instructions; {result['stop_pc']}; {result['reason']}")
    print('All six startup traces match the pinned baseline. This is not a full boot or an audio test.')
if __name__ == '__main__':
    main()
