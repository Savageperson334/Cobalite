"""Unicorn 2 CPU backend for one Cortex-M processor.

Memory map per role: the application image (read/execute, 0x410000), on-chip SRAM (read/write/execute,
filled with a marker byte so reliance on uninitialised RAM is visible), and MMIO windows dispatched to the
Bus. Everything else is unmapped and traps. Unicorn's M-profile support is partial: it executes Thumb-2 and
the M-profile system instructions, but it has no NVIC, SysTick or exception entry of its own. Those must be
modelled explicitly (see research/H3-progress.md).
"""
from __future__ import annotations

import re
from collections import deque

from unicorn import (UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_MEM_INVALID, UC_HOOK_MEM_WRITE, UC_MEM_FETCH_PROT,
                     UC_MEM_FETCH_UNMAPPED, UC_MEM_READ_PROT, UC_MEM_READ_UNMAPPED, UC_MEM_WRITE_PROT,
                     UC_MEM_WRITE_UNMAPPED, UC_MODE_MCLASS, UC_MODE_THUMB, UC_PROT_EXEC, UC_PROT_READ, UC_PROT_ALL,
                     Uc, UcError, arm_const)

from .bus import Bus, Trap

PAGE = 0x1000
CORE_REGS = [('r%d' % i, getattr(arm_const, 'UC_ARM_REG_R%d' % i)) for i in range(13)] + [
    ('sp', arm_const.UC_ARM_REG_SP), ('lr', arm_const.UC_ARM_REG_LR), ('pc', arm_const.UC_ARM_REG_PC),
    ('xpsr', arm_const.UC_ARM_REG_XPSR)]
_INVALID = {UC_MEM_READ_UNMAPPED: ('read', 'unmapped'), UC_MEM_WRITE_UNMAPPED: ('write', 'unmapped'),
            UC_MEM_FETCH_UNMAPPED: ('fetch', 'unmapped'), UC_MEM_READ_PROT: ('read', 'protected'),
            UC_MEM_WRITE_PROT: ('write', 'protected'), UC_MEM_FETCH_PROT: ('fetch', 'protected')}


def _up(n):
    return (n + PAGE - 1) & ~(PAGE - 1)


class UnicornCPU:
    def __init__(self, image, bus: Bus, mmio_windows, fill: int = 0xA5, trace_len: int = 16):
        self.image, self.bus = image, bus
        mem = image.memory
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(getattr(arm_const, 'UC_CPU_ARM_' + mem.cpu_model))
        # Application flash. The last partial page is padded with 0xFF (erased flash); reads there do not trap.
        self.flash_base, self.flash_size = 0x410000, _up(len(image.data))
        uc.mem_map(self.flash_base, self.flash_size, UC_PROT_READ | UC_PROT_EXEC)
        uc.mem_write(self.flash_base, image.data + b'\xff' * (self.flash_size - len(image.data)))
        # On-chip SRAM.
        self.sram_base, self.sram_size = mem.sram_base, mem.sram_size
        uc.mem_map(self.sram_base, self.sram_size, UC_PROT_ALL)
        uc.mem_write(self.sram_base, bytes([fill]) * self.sram_size)
        self.sram_written = bytearray(self.sram_size)
        # MMIO windows (page aligned) go through the bus.
        for base, size in mmio_windows:
            uc.mmio_map(base, size, self._mmio_read, base, self._mmio_write, base)
        uc.hook_add(UC_HOOK_CODE, self._code)
        uc.hook_add(UC_HOOK_MEM_INVALID, self._invalid)
        uc.hook_add(UC_HOOK_MEM_WRITE, self._sram_write, begin=self.sram_base, end=self.sram_base + self.sram_size - 1)
        uc.reg_write(arm_const.UC_ARM_REG_SP, image.sp)
        uc.reg_write(arm_const.UC_ARM_REG_LR, 0xFFFFFFFF)
        self.pc = image.reset & ~1
        self.count = 0
        self.pending = None
        self.event_at, self.event_reason = None, None
        self.trace = deque(maxlen=trace_len)

    # Hooks -------------------------------------------------------------------------------------------
    def _code(self, uc, address, size, _):
        if self.event_at is not None and self.count >= self.event_at:
            self.pc = self.bus.pc = address
            self.count += 1                      # counted, then excluded as the stopping instruction
            self._trap(Trap(self.event_reason, address))
            return
        self.count += 1
        self.pc = self.bus.pc = address
        self.trace.append(address)

    def schedule(self, at, reason):
        """Stop before the instruction at virtual time `at` (an instruction count) with `reason`."""
        self.event_at, self.event_reason = at, reason

    # A trap inside a callback is recorded and the run is stopped; the trapping instruction is not counted
    # as completed, and any register it loaded holds 0 rather than a modelled value.
    def _trap(self, exc: Trap):
        if self.pending is None:
            self.pending = exc
        self.uc.emu_stop()

    def _mmio_read(self, uc, offset, size, base):
        try:
            return self.bus.read(base + offset, size)
        except Trap as exc:
            self._trap(exc)
            return 0

    def _mmio_write(self, uc, offset, size, value, base):
        try:
            self.bus.write(base + offset, size, value)
        except Trap as exc:
            self._trap(exc)

    def _invalid(self, uc, access, address, size, value, _):
        op, kind = _INVALID.get(access, ('access', 'invalid'))
        detail = f', value {value & ((1 << 8 * size) - 1):#x}' if op == 'write' else ''
        self._trap(Trap(f'{kind} {op} at {address:#010x} ({size} bytes{detail})', self.pc))
        return False

    def _sram_write(self, uc, access, address, size, value, _):
        off = address - self.sram_base
        self.sram_written[off:off + size] = b'\x01' * size

    # Control -----------------------------------------------------------------------------------------
    def run(self, limit: int) -> dict:
        """Execute up to `limit` further instructions. Returns the stop reason; never raises Trap."""
        start = self.count
        reason, trapped = 'instruction limit', False
        self.pending = None
        try:
            if limit > 0:
                self.uc.emu_start(self.pc | 1, 0xFFFFFFFF, count=limit)
            resume = self.uc.reg_read(arm_const.UC_ARM_REG_PC)
        except Trap as exc:
            reason, trapped, resume = exc.reason, True, self.pc
        except UcError as exc:
            reason, trapped, resume = f'cpu error: {exc}', True, self.pc
        if self.pending is not None:
            reason, trapped, resume = self.pending.reason, True, self.pc
        executed = self.count - start - (1 if trapped else 0)
        if not trapped:
            self.pc = resume
        return {'reason': reason, 'trapped': trapped, 'executed': executed, 'stop_pc': self.pc}

    def registers(self) -> dict:
        regs = {name: self.uc.reg_read(r) for name, r in CORE_REGS}
        regs['pc'] = self.pc
        return regs

    def flags(self) -> dict:
        x = self.uc.reg_read(arm_const.UC_ARM_REG_XPSR)
        return {'n': bool(x >> 31 & 1), 'z': bool(x >> 30 & 1), 'c': bool(x >> 29 & 1), 'v': bool(x >> 28 & 1)}

    def sram(self) -> bytes:
        return bytes(self.uc.mem_read(self.sram_base, self.sram_size))

    def written_ranges(self, min_len: int = 1) -> list[tuple[int, int]]:
        return [(self.sram_base + m.start(), m.end() - m.start())
                for m in re.finditer(rb'\x01+', bytes(self.sram_written)) if m.end() - m.start() >= min_len]
