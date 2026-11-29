#!/usr/bin/env python3
"""Labelled diagnostic experiment: synthetic edges on the slaves' PD10 and PA1 inputs, applied separately.

NOT part of the normal boot path. The four processors boot together as usual (python -m emulator system);
at --at-ms of virtual time this script drives external pin levels that no modelled processor produces, each
recorded in the PIO model's event log with the label 'SYNTHETIC EXPERIMENT', and traces what the stock slave
firmware does in response. Slave A receives PD10 edges only; slave B receives PA1 edges only, so the two
inputs are tested independently. Where these pins are wired on the real board is unknown and nothing here
assumes it.

Traced (addresses from the slave image's pin handlers, see research/H3-progress.md):
  PD10 handler 0x4111F9 (PIOD, mask 0x400): flag 0x2040176E, buffer parity 0x2040176D, double buffer
    0x2045F000 / +0x800, XDMAC channel 0 (SPI0 TX) source address, enable and interrupt enable.
  PA1 handler 0x410EF5 (PIOA, mask 0x2): microsecond timestamp table 0x20402800 + 8 * index (index byte
    0x20402980), latest timestamp 0x2040BBF8, byte 0x204027F5 cleared.
The system runs to --at-ms (or until a processor stops, e.g. the master at an unmodelled I2C device); then
each slave is advanced on its own with the other processors paused, which is enough to see its reaction.
Writes cobalt_work/h3-pio-edge-experiment.json. Never opens MIDI or a device.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import struct
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from emulator.peripherals import Fixture  # noqa: E402
from emulator.system import System  # noqa: E402

LABEL = 'SYNTHETIC EXPERIMENT'


def mem(m, addr, n):
    return bytes(m.cpu.uc.mem_read(addr, n))


def snapshot(m):
    u8 = lambda a: mem(m, a, 1)[0]
    u32 = lambda a: struct.unpack('<I', mem(m, a, 4))[0]
    u64 = lambda a: struct.unpack('<Q', mem(m, a, 8))[0]
    x = m.xdmac.ch[0]
    spi = m.spis['SPI0']
    return {
        'pd10_flag_0x2040176e': u8(0x2040176E), 'buffer_parity_0x2040176d': u8(0x2040176D),
        'buffer_ptr_0x20400080': f'{u32(0x20400080):#x}',
        'xdmac_ch0': {'enabled': x.enabled, 'csa': f'{x.csa:#x}', 'cda': f'{x.cda:#x}', 'perid': x.perid,
                      'bytes_moved': x.bytes, 'blocks': x.blocks, 'waiting_for': x.waiting, 'cim': f'{x.cim:#x}'},
        'spi0': {'frames': spi.frames, 'shift_register': f'{spi.shift:#x}', 'loaded': spi.shift_loaded,
                 'tdr_full': spi.tdr_full, 'imr': f'{spi.imr:#x}'},
        'pa1_index_0x20402980': u8(0x20402980), 'pa1_latest_us_0x2040bbf8': u64(0x2040BBF8),
        'pa1_table': [u64(0x20402800 + 8 * i) for i in range(4)],
        'interrupts_taken': {k: v for k, v in m.exceptions.describe()['taken'].items()},
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--stock', default=str(ROOT / 'stock'))
    ap.add_argument('--at-ms', type=float, default=450.0, help='virtual time at which the experiment starts')
    ap.add_argument('--edges', type=int, default=4, help='rising edges per pin')
    ap.add_argument('--period-us', type=float, default=1000.0, help='time between rising edges')
    a = ap.parse_args(argv)
    sig = Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json')
    s = System(a.stock, board='assumed', signature=sig)
    s.run(a.at_ms)
    out = {'label': LABEL, 'note': 'Diagnostic only: pin levels driven by this script, not by any modelled processor.',
           'booted_to_ms': round(s.time_us / 1000, 3), 'stopped_before_experiment': s.describe()['stopped'],
           'master_console': s.describe()['master_console'], 'runs': {}}
    if s.stopped:
        print('system stopped before the experiment:', s.describe()['stopped'])
    for inst, port, pin in (('A', 3, 10), ('B', 0, 1)):
        m = s.m[f'slave {inst}']
        pio = m.pio[port]
        name = f'P{"ABCDE"[port]}{pin}'
        trace = {'pin': name, 'slave': inst, 'pio_config': {k: pio.describe()[k] for k in
                 ('pio_controlled', 'outputs', 'interrupt_mask', 'additional_modes', 'level_select', 'rise_high_select')},
                 'before': snapshot(m), 'steps': []}
        advance = lambda us: m.run(int(300e6 * us / 1e6))       # this slave alone; others paused
        pio.set_input(pin, 0, f'{LABEL}: {name} low (initial level)')
        advance(50)
        for k in range(a.edges):
            pio.set_input(pin, 1, f'{LABEL}: {name} rising edge {k + 1}')
            r1 = advance(a.period_us / 2)
            pio.set_input(pin, 0, f'{LABEL}: {name} falling edge {k + 1}')
            r2 = advance(a.period_us / 2)
            trace['steps'].append({'after_edge_pair': k + 1, 'slave_instructions': m.cpu.completed, **snapshot(m)})
            if r1['trapped'] or r2['trapped']:
                trace['stopped'] = r1 if r1['trapped'] else r2
                break
        trace['pio_events'] = pio.describe()['supplied_events']
        out['runs'][name] = trace
    out['stopped'] = s.describe()['stopped']
    out['spi_links'] = s.describe()['spi_links']
    work = ROOT / 'cobalt_work'
    work.mkdir(exist_ok=True)
    (work / 'h3-pio-edge-experiment.json').write_text(json.dumps(out, indent=2, default=str), encoding='utf-8')
    print(json.dumps(out, indent=1, default=str)[:6000])
    return 0


if __name__ == '__main__':
    sys.exit(main())
