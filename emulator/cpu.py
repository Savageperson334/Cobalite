"""Unicorn 2 CPU backend for one Cortex-M processor.

Memory map per role: the application image (read/execute, 0x410000), on-chip SRAM (read/write/execute,
filled with a marker byte so reliance on uninitialised RAM is visible), and MMIO windows dispatched to the
Bus. Everything else is unmapped and traps. Unicorn executes Thumb-2 and the M-profile system instructions
but has no NVIC, SysTick or exception entry of its own; emulator/exceptions.py supplies those.

Execution model. Virtual time is the number of instructions executed (`count`), an approximation of
processor cycles. Unicorn's code hook runs before each instruction; stopping there leaves that instruction
unexecuted, so the run loop can pause exactly at instruction boundaries to:
  * fire timed events (SysTick reloads and similar) from a deterministic event queue;
  * enter or return from exceptions;
  * handle Unicorn interrupt numbers: 2 = SVC, 8 = exception return (a branch to an EXC_RETURN value).
A trap raised inside an instruction (MMIO or invalid memory) stops the run; that instruction is not counted
as completed and any register it loaded holds 0 rather than a modelled value.

The instruction limit is enforced by the code hook itself, not by Unicorn's `count` argument: Unicorn can
call the code hook for one instruction beyond its count and then not execute it, which would count that
instruction twice (observed once in 56 million instructions on the panel image).
"""
from __future__ import annotations

import heapq
import re
from collections import deque

from unicorn import (UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_INTR, UC_HOOK_MEM_INVALID, UC_HOOK_MEM_WRITE,
                     UC_MEM_FETCH_PROT, UC_MEM_FETCH_UNMAPPED, UC_MEM_READ_PROT, UC_MEM_READ_UNMAPPED,
                     UC_MEM_WRITE_PROT, UC_MEM_WRITE_UNMAPPED, UC_MODE_MCLASS, UC_MODE_THUMB, UC_PROT_ALL,
                     UC_PROT_EXEC, UC_PROT_READ, Uc, UcError, arm_const)

from .bus import Bus, Trap

PAGE = 0x1000
CORE_REGS = [('r%d' % i, getattr(arm_const, 'UC_ARM_REG_R%d' % i)) for i in range(13)] + [
    ('sp', arm_const.UC_ARM_REG_SP), ('lr', arm_const.UC_ARM_REG_LR), ('pc', arm_const.UC_ARM_REG_PC),
    ('xpsr', arm_const.UC_ARM_REG_XPSR)]
_INVALID = {UC_MEM_READ_UNMAPPED: ('read', 'unmapped'), UC_MEM_WRITE_UNMAPPED: ('write', 'unmapped'),
            UC_MEM_FETCH_UNMAPPED: ('fetch', 'unmapped'), UC_MEM_READ_PROT: ('read', 'protected'),
            UC_MEM_WRITE_PROT: ('write', 'protected'), UC_MEM_FETCH_PROT: ('fetch', 'protected')}
# QEMU/Unicorn ARM exception numbers delivered to UC_HOOK_INTR.
INTR_NAMES = {1: 'undefined instruction', 2: 'SVC', 3: 'prefetch abort', 4: 'data abort', 7: 'BKPT',
              8: 'exception return', 17: 'coprocessor (NOCP) usage fault', 18: 'invalid state (INVSTATE)',
              19: 'stack-limit fault', 21: 'invalid PC load (INVPC)'}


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
        self.fill = fill
        self.mmio = {}
        for base, size in mmio_windows:
            self.map_mmio(base, size)
        uc.hook_add(UC_HOOK_CODE, self._code)
        uc.hook_add(UC_HOOK_MEM_INVALID, self._invalid)
        uc.hook_add(UC_HOOK_INTR, self._intr)
        uc.hook_add(UC_HOOK_MEM_WRITE, self._sram_write, begin=self.sram_base, end=self.sram_base + self.sram_size - 1)
        uc.reg_write(arm_const.UC_ARM_REG_SP, image.sp)
        uc.reg_write(arm_const.UC_ARM_REG_LR, 0xFFFFFFFF)
        self.pc = image.reset & ~1
        self.count = 0
        self.pending = None           # Trap recorded by a callback
        self.mid_instruction = False  # whether that trap happened inside a counted instruction
        self.stop = None              # (kind, value) requested by a hook
        self.events = []              # heap of (time, seq, callback)
        self._seq = 0
        self.next_at = None
        self.limit_at = None
        self.halt_at = None           # min(next_at, limit_at): the code hook stops when count reaches it
        self.on_boundary = None       # machine callback(kind, value) run between instructions
        self.trace = deque(maxlen=trace_len)

    # Memory map --------------------------------------------------------------------------------------
    def map_mmio(self, base, size):
        self.uc.mmio_map(base, size, self._mmio_read, base, self._mmio_write, base)
        self.mmio[base] = size

    def unmap(self, base, size):
        self.uc.mem_unmap(base, size)
        self.mmio.pop(base, None)

    def map_ram(self, base, size, fill=None):
        self.uc.mem_map(base, size, UC_PROT_ALL)
        self.uc.mem_write(base, bytes([self.fill if fill is None else fill]) * size)

    # Events ------------------------------------------------------------------------------------------
    def at(self, time: int, callback):
        """Run callback() at the instruction boundary when `count` reaches `time` (never in the past)."""
        self._seq += 1
        heapq.heappush(self.events, (max(time, self.count), self._seq, callback))
        self.next_at = self.events[0][0]
        self._update_halt()
        return self._seq

    def _update_halt(self):
        points = [t for t in (self.next_at, self.limit_at) if t is not None]
        self.halt_at = min(points) if points else None

    def cancel(self, callback):
        self.events = [e for e in self.events if e[2] is not callback]
        heapq.heapify(self.events)
        self.next_at = self.events[0][0] if self.events else None
        self._update_halt()

    def boundary_soon(self):
        """Ask for a boundary stop before the next instruction (e.g. an interrupt became pending)."""
        self.at(self.count, lambda: None)

    # Hooks -------------------------------------------------------------------------------------------
    def _code(self, uc, address, size, _):
        if self.halt_at is not None and self.count >= self.halt_at:
            self.pc = self.bus.pc = address
            limit = self.limit_at is not None and self.count >= self.limit_at
            self.stop = ('limit', None) if limit and not (self.next_at is not None and self.count >= self.next_at) else ('boundary', None)
            uc.emu_stop()
            return
        self.count += 1
        self.pc = self.bus.pc = address
        self.trace.append(address)

    def _intr(self, uc, intno, _):
        self.stop = ('intr', intno)
        uc.emu_stop()

    def _trap(self, exc: Trap, mid_instruction=True):
        if self.pending is None:
            self.pending, self.mid_instruction = exc, mid_instruction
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
    def _fire_due(self):
        while self.events and self.events[0][0] <= self.count:
            _, _, cb = heapq.heappop(self.events)
            cb()
        self.next_at = self.events[0][0] if self.events else None
        self._update_halt()

    def run(self, limit: int) -> dict:
        """Execute up to `limit` further instructions. Returns the stop reason; never raises Trap."""
        start, reason, trapped = self.count, 'instruction limit', False
        self.pending, self.mid_instruction = None, False
        self.limit_at = start + limit
        self._update_halt()
        while True:
            if self.count >= self.limit_at and not (self.next_at is not None and self.count >= self.next_at):
                break
            self.stop = None
            try:
                self.uc.emu_start(self.pc | 1, 0xFFFFFFFF)
            except UcError as exc:
                if self.pending is None:
                    self._trap(Trap(f'cpu error: {exc}', self.pc))
            if self.pending is not None:
                break
            if self.stop is None:
                self._trap(Trap('emulation stopped without a recorded reason', self.pc))
                break
            kind, value = self.stop
            if kind == 'limit':
                break
            if kind == 'intr':
                self.pc = self.uc.reg_read(arm_const.UC_ARM_REG_PC)
            try:
                if kind == 'boundary':
                    self._fire_due()
                if self.on_boundary is None:
                    if kind == 'intr':
                        raise Trap(f'{INTR_NAMES.get(value, "exception")} (Unicorn interrupt {value}) '
                                   'and exceptions are not modelled in this mode', self.pc)
                else:
                    self.on_boundary(kind, value)
            except Trap as exc:
                self._trap(exc, mid_instruction=False)
                break
        self.limit_at = None
        self._update_halt()
        if self.pending is not None:
            reason, trapped = self.pending.reason, True
        return {'reason': reason, 'trapped': trapped, 'executed': self.completed - start, 'stop_pc': self.pc}

    @property
    def completed(self) -> int:
        return self.count - (1 if self.pending is not None and self.mid_instruction else 0)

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
