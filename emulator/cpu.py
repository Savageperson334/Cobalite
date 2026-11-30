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

import ctypes
import heapq
import re
from collections import deque

from unicorn import (UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_INTR, UC_HOOK_MEM_INVALID,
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
        self.fill = fill
        self.mmio = {}
        for base, size in mmio_windows:
            self.map_mmio(base, size)
        self._install_code_hook()
        uc.hook_add(UC_HOOK_MEM_INVALID, self._invalid)
        uc.hook_add(UC_HOOK_INTR, self._intr)
        # No UC_HOOK_MEM_WRITE: in Unicorn 2.1.4 a memory-write hook on a conditional store inside a Thumb IT
        # block leaves stale IT state behind, and the next translation block executes as if it were inside
        # the IT block (an unconditional compare was skipped in the stock panel). See tests/test_cpu_it.py.
        uc.reg_write(arm_const.UC_ARM_REG_SP, image.sp)
        uc.reg_write(arm_const.UC_ARM_REG_LR, 0xFFFFFFFF)
        self.pc = image.reset & ~1
        self.count = 0
        self.pending = None           # Trap recorded by a callback
        self.mid_instruction = False  # whether that trap happened inside a counted instruction
        self.stop = None              # (kind, value) requested by a hook
        self.stop_requested_at = None  # address of the instruction at which the code hook asked to stop
        self.deferred_stops = 0       # stops Unicorn deferred past an IT block (see _code)
        # The firmware's busy-wait routine (ASF portable_delay_cycles, a RAM function in all three images):
        # `dmb sy; subs r0, #1; bne .-6`. Two things happen at its loop head:
        #  * Time. ASF calibrates one iteration as `delay_cycles` CPU cycles, not as 3 instructions: the images
        #    call it with ASF's own constants (master: 0x4D2B25 = delay_ms(100) = ceil(100 ms x 300 MHz / 5932),
        #    0x7B784 = 10 ms, 0x3DBC2 = 5 ms, 0x18B1B = 2 ms; panel: 0x82CA25 = delay_ms(1000) = ceil(1000 ms x
        #    120 MHz / 14000)). Each iteration therefore advances virtual time by delay_cycles (5.932 on the
        #    Cortex-M7 roles, 14 on the panel), so delay_ms(N) lasts N ms. With delay_cycles = 3 time is the
        #    plain instruction count.
        #  * Speed. Whole iterations are skipped, never past the next scheduled event or the limit; the state
        #    afterwards is what executing them would give (flags are recomputed by the next `subs`).
        # The loop is recognised by its bytes at explicitly listed addresses, or anywhere in SRAM when
        # delay_in_ram is set (the routine is copied to RAM by each image's start-up code).
        self.delay_loops = set()
        self.delay_in_ram = False
        self.delay_cycles = 3.0
        self.delay_skipped = 0        # instructions not executed thanks to skipping
        self.delay_extra = 0          # cycles charged beyond 3 per iteration (calibration)
        self._delay_frac = 0.0
        self._delay_seen = None
        self._last_hooked = None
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
    hook_kind = 'python'

    def _install_code_hook(self):
        self.uc.hook_add(UC_HOOK_CODE, self._code)

    def _after_emu(self):
        pass

    def _code(self, uc, address, size, _):
        if self.stop_requested_at is not None:
            # Unicorn ignores emu_stop() inside a Thumb IT block: the instruction at which the stop was asked
            # for executes, and so does the rest of the block. Keep asking; the first request outside the
            # block takes effect before that instruction. Count provisionally; _resume_point() corrects.
            self.count += 1
            self.bus.pc = self._last_hooked = address
            self.trace.append(address)
            uc.emu_stop()
            return
        if address >= self.sram_base and self.delay_in_ram or address in self.delay_loops:
            self._skip_delay(uc, address)
        if self.halt_at is not None and self.count >= self.halt_at:
            self.pc = self.bus.pc = address
            limit = self.limit_at is not None and self.count >= self.limit_at
            self.stop = ('limit', None) if limit and not (self.next_at is not None and self.count >= self.next_at) else ('boundary', None)
            self.stop_requested_at = address
            uc.emu_stop()
            return
        self.count += 1
        self.pc = self.bus.pc = address
        self.trace.append(address)

    DELAY_LOOP = bytes.fromhex('bff35f8f0138fbd1')        # dmb sy; subs r0, #1; bne .-6

    def _skip_delay(self, uc, address):
        if bytes(uc.mem_read(address, 8)) != self.DELAY_LOOP:
            return
        n = uc.reg_read(arm_const.UC_ARM_REG_R0)
        if n < 1 or self._delay_seen == (address, n):
            return                          # n == 0 wraps to 2^32 iterations; or this iteration is already charged
        c = self.delay_cycles
        room = n - 1                        # iterations after the one about to execute
        if self.halt_at is not None:
            room = max(0, min(room, int((self.halt_at - self.count - 1 - c) // c)))
        self._delay_frac += (c - 3) + room * c
        whole = int(self._delay_frac)
        self._delay_frac -= whole
        if room:
            uc.reg_write(arm_const.UC_ARM_REG_R0, n - room)
        self.count += whole
        self.delay_skipped += 3 * room
        self.delay_extra += whole - 3 * room
        self._delay_seen = (address, n - room)

    def _resume_point(self):
        """After a requested stop, continue from where Unicorn actually stopped. If that is not the instruction
        at which the stop was requested, the stop was deferred (IT block) and that instruction executed too."""
        requested, self.stop_requested_at = self.stop_requested_at, None
        if requested is None:
            return
        last, self._last_hooked = self._last_hooked, None
        real = self.uc.reg_read(arm_const.UC_ARM_REG_PC)
        if real != requested:
            self.count += 1                 # the instruction at which the stop was requested executed
            self.deferred_stops += 1
            if real == last:
                self.count -= 1             # the stop took effect here: this one did not execute
        self.pc = self.bus.pc = real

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
            self._after_emu()
            if self.pending is not None:
                self.stop_requested_at = None
                break
            self._resume_point()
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

    @property
    def sram_written(self) -> bytearray:
        """1 for each SRAM byte that differs from the fill byte. A write of the fill value itself is not seen
        (a write hook would be exact, but see the note in __init__)."""
        fill = self.fill
        return bytearray(0 if b == fill else 1 for b in self.sram())

    def written_ranges(self, min_len: int = 1) -> list[tuple[int, int]]:
        return [(self.sram_base + m.start(), m.end() - m.start())
                for m in re.finditer(rb'\x01+', bytes(self.sram_written)) if m.end() - m.start() >= min_len]


class _LoopSet(set):
    """delay_loops for NativeCPU: a set whose contents are mirrored into the native hook's state."""
    def __init__(self, state):
        super().__init__()
        self._state = state

    def _sync(self):
        from .native import LOOPS_MAX
        if len(self) > LOOPS_MAX:
            raise ValueError(f'at most {LOOPS_MAX} explicit delay-loop addresses')
        for i, a in enumerate(sorted(self)):
            self._state.loops[i] = a
        self._state.loop_count = len(self)

    def add(self, a):
        super().add(a)
        self._sync()

    def discard(self, a):
        super().discard(a)
        self._sync()

    def clear(self):
        super().clear()
        self._sync()


def _field(name, cast=int):
    return property(lambda self: cast(getattr(self._st, name)), lambda self, v: setattr(self._st, name, v))


def _optional(name, flag):
    def get(self):
        return getattr(self._st, name) if getattr(self._st, flag) else None

    def put(self, v):
        setattr(self._st, flag, 0 if v is None else 1)
        if v is not None:
            setattr(self._st, name, v)
    return property(get, put)


class NativeCPU(UnicornCPU):
    """UnicornCPU whose per-instruction hook runs in C (emulator/native/fasthook.c). The counters the hook
    maintains live in a shared structure; the properties below make them look like the plain attributes the
    Python hook uses, so every other method is inherited unchanged. tests/test_native.py checks that both
    produce identical counts, registers, stops and traces."""
    hook_kind = 'native'

    def __init__(self, image, bus, mmio_windows, fill: int = 0xA5, trace_len: int = 16):
        from . import native
        self._native = native.load()
        if self._native is None:
            raise RuntimeError(native.unavailable_reason())
        self._st = native.HookState()
        self._loops = _LoopSet(self._st)
        bus.pc_state = self._st
        super().__init__(image, bus, mmio_windows, fill, trace_len)

    def _install_code_hook(self):
        self._st.sram_base = self.sram_base
        err = self._native.fasthook_install(self.uc._uch, ctypes.byref(self._st))
        if err:
            raise RuntimeError(f'native hook install failed (Unicorn error {err})')

    def _after_emu(self):
        if self._st.halt_hit:
            self._st.halt_hit = 0
            limit = self.limit_at is not None and self.count >= self.limit_at
            due = self.next_at is not None and self.count >= self.next_at
            self.stop = ('limit', None) if limit and not due else ('boundary', None)

    count = _field('count')
    pc = _field('pc')
    delay_skipped = _field('delay_skipped')
    delay_extra = _field('delay_extra')
    delay_cycles = _field('delay_cycles', float)
    _delay_frac = _field('delay_frac', float)
    delay_in_ram = _field('delay_in_ram', bool)
    halt_at = _optional('halt_at', 'has_halt')
    stop_requested_at = _optional('stop_requested_at', 'stop_requested')
    _last_hooked = _optional('last_hooked', 'has_last')

    @property
    def _delay_seen(self):
        return (self._st.seen_addr, self._st.seen_n) if self._st.seen_valid else None

    @_delay_seen.setter
    def _delay_seen(self, v):
        self._st.seen_valid = 0 if v is None else 1
        if v is not None:
            self._st.seen_addr, self._st.seen_n = v

    @property
    def delay_loops(self):
        return self._loops

    @delay_loops.setter
    def delay_loops(self, v):
        self._loops.clear()
        for a in v:
            self._loops.add(a)

    @property
    def trace(self):
        st = self._st
        n, length = st.trace_used, st.trace_len
        return [st.trace[(st.trace_pos - n + i) % length] for i in range(n)] if length else []

    @trace.setter
    def trace(self, v):
        from .native import TRACE_MAX
        self._st.trace_len = min(getattr(v, 'maxlen', None) or 16, TRACE_MAX)
        self._st.trace_pos = self._st.trace_used = 0


HOOK = 'auto'          # 'auto': native when it can be built; 'python' or 'native' force one (tests)


def make_cpu(image, bus, mmio_windows, fill: int = 0xA5, trace_len: int = 16):
    """NativeCPU when the native hook can be built and loaded, otherwise the Python-hook UnicornCPU."""
    from . import native
    if HOOK == 'native':
        return NativeCPU(image, bus, mmio_windows, fill, trace_len)
    if HOOK == 'auto' and native.load() is not None:
        return NativeCPU(image, bus, mmio_windows, fill, trace_len)
    return UnicornCPU(image, bus, mmio_windows, fill, trace_len)
