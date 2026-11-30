#!/usr/bin/env python3
"""Boot the four-processor system once, then run probe scripts in forked copies of it.

A full boot to "WholeSynthIsReady" costs about 3 minutes on the host (25 with the Python instruction hook). This server does it once (assumed
board, synthetic Cobalt8M signature, master EEPROM/flash state from --nvm; `--nvm ''` starts blank, i.e. the
first-boot factory init; `--until TEXT` stops at another point of the master console), then waits. For each probe file
dropped into the request folder as `req-<name>.py` it forks: the child is a copy-on-write snapshot of the whole
emulator (Python models and Unicorn's native memory alike), runs the probe with `s` bound to the System, and
writes everything the probe prints to `out-<name>.txt`. Probes cannot affect each other or the server.
Linux only (os.fork). Never opens MIDI or a device.

    python tools/h3_fork_server.py --nvm cobalt_work/nvm-factory --dir /tmp/fs &
    echo "s.run(10); print(s.describe()['master_console'])" > /tmp/fs/req-hello.py
"""
from __future__ import annotations

import argparse
import contextlib
import glob
import os
import pathlib
import sys
import time
import traceback

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from emulator.peripherals import Fixture  # noqa: E402
from emulator.system import System  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--stock', default=str(ROOT / 'stock'))
    ap.add_argument('--nvm', default=str(ROOT / 'cobalt_work' / 'nvm-factory'))
    ap.add_argument('--dir', default='/tmp/cobalite-probes')
    ap.add_argument('--until', default='WholeSynthIsReady', help='boot until the master console contains this text')
    ap.add_argument('--settle-ms', type=float, default=150)
    a = ap.parse_args(argv)
    d = pathlib.Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    s = System(a.stock, signature=Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'))
    if a.nvm and (pathlib.Path(a.nvm) / 'nvm.json').is_file():
        s.load_nvm(a.nvm)
    console = lambda: bytes(s.m['master'].uarts['USART0'].tx).decode('latin-1')
    while a.until not in console() and s.stopped is None:
        s.run(25)
        print(f'{s.time_us / 1000:.0f} ms', flush=True)
    s.run(a.settle_ms)
    print('READY', s.time_us / 1000, s.stopped, flush=True)
    (d / 'READY').write_text(str(s.time_us))
    while True:
        for req in sorted(glob.glob(str(d / 'req-*.py'))):
            name = pathlib.Path(req).stem[4:]
            code = pathlib.Path(req).read_text()
            os.rename(req, req + '.taken')
            if os.fork() == 0:
                with open(d / f'out-{name}.txt', 'w', buffering=1) as out, contextlib.redirect_stdout(out):
                    try:
                        exec(code, {'s': s, '__name__': 'probe'})
                    except Exception:
                        traceback.print_exc(file=out)
                    print('PROBE DONE', flush=True)
                os._exit(0)
            print('forked', name, flush=True)
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        time.sleep(1)


if __name__ == '__main__':
    sys.exit(main())
