"""Differential startup check: pinned limited interpreter (tools/cobalt_reset_trace.py) vs the Unicorn backend.

For each role and for the strict and SCB modes, both engines run from reset to their first unmodelled
access. The check then compares:
  * stop PC and reason, exactly;
  * instruction counts, after one documented normalisation: Unicorn's code hook does not fire for
    condition-failed instructions inside an IT block (they execute as NOPs), while the interpreter steps
    them. The interpreter's count of such instructions is subtracted before comparing;
  * core registers r0-r12, SP, LR, the N/Z/C/V flags and the entire SRAM contents at the instruction
    before the stop, using the same 0xA5 fill byte.
Any other difference is reported, never forced to match.
"""
from __future__ import annotations

import sys

from .image import ROOT
from .machine import Machine

if str(ROOT / 'tools') not in sys.path:
    sys.path.insert(0, str(ROOT / 'tools'))
from cobalt_reset_trace import CPU, Stop  # noqa: E402

REGS = ['r%d' % i for i in range(13)] + ['sp', 'lr']


def run_reference(image, scb: bool, limit: int):
    cpu = CPU(image.report, image.data, scb)
    skipped, reason = 0, 'instruction limit'
    try:
        for _ in range(limit):
            if cpu.it and cpu.it[0] is False:
                skipped += 1
            cpu.step()
    except Stop as exc:
        reason = str(exc)
    completed = cpu.count - (reason != 'instruction limit')
    return cpu, {'completed': completed, 'it_skipped': skipped, 'stop_pc': cpu.pc, 'reason': reason}


def compare(image, mode: str, limit: int = 1_000_000) -> dict:
    ref_cpu, ref = run_reference(image, mode == 'scb', limit)
    full = Machine(image, mode)
    res = full.run(limit)
    new_completed = full.cpu.count - (1 if res['trapped'] else 0)
    out = {'role': image.role, 'mode': mode,
           'reference': {'completed': ref['completed'], 'it_condition_failed': ref['it_skipped'],
                         'stop_pc': f'{ref["stop_pc"]:#x}', 'reason': ref['reason']},
           'unicorn': {'completed': new_completed, 'stop_pc': f'{res["stop_pc"]:#x}', 'reason': res['reason']},
           'differences': []}
    d = out['differences']
    if res['stop_pc'] != ref['stop_pc']:
        d.append('stop PC differs')
    if res['reason'] != ref['reason']:
        d.append('stop reason differs')
    if new_completed != ref['completed'] - ref['it_skipped']:
        d.append(f'normalised instruction count differs ({new_completed} vs {ref["completed"] - ref["it_skipped"]})')
    # State just before the stopping instruction.
    state = Machine(image, mode)
    state.run(new_completed)
    regs = state.cpu.registers()
    for i, name in enumerate(REGS):
        want = ref_cpu.r[i] & 0xFFFFFFFF
        if regs[name] != want:
            d.append(f'{name}: unicorn {regs[name]:#010x}, reference {want:#010x}')
    flags = state.cpu.flags()
    for k in 'nzcv':
        if flags[k] != bool(getattr(ref_cpu, k)):
            d.append(f'flag {k.upper()}: unicorn {int(flags[k])}, reference {int(getattr(ref_cpu, k))}')
    ram, ref_ram = state.cpu.sram(), bytes(ref_cpu.ram)
    diff_bytes = sum(1 for a, b in zip(ram, ref_ram) if a != b) if ram != ref_ram else 0
    if len(ram) != len(ref_ram):
        d.append(f'SRAM size differs ({len(ram)} vs {len(ref_ram)})')
    elif diff_bytes:
        d.append(f'SRAM differs in {diff_bytes} bytes')
    out['compared'] = {'registers': len(REGS), 'flags': 4, 'sram_bytes': len(ram)}
    out['match'] = not d
    return out
