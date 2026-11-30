"""ARMv7-M exception entry and return around Unicorn.

Evidence: ARMv7-M Architecture Reference Manual B1.5 (exception model): B1.5.4 priorities and priority
grouping, B1.5.6 exception entry (stacking, 8-byte alignment via CCR.STKALIGN, EXC_RETURN), B1.5.7 extended
FP frames, B1.5.8 exception return. Implemented priority bits: 4 on SAM4E, 3 on SAM E70 (Microchip CMSIS
device headers, __NVIC_PRIO_BITS).

What is modelled
  * pending/active state for SVCall (11), PendSV (14), SysTick (15) and external IRQs (16+n); level
    interrupt lines from peripheral models re-pend while asserted;
  * preemption by group priority (AIRCR.PRIGROUP), ties broken by exception number, masking by PRIMASK,
    BASEPRI and FAULTMASK, nesting and tail-chaining;
  * stacking on MSP or PSP per CONTROL.SPSEL, the 8-word basic frame or, when CONTROL.FPCA is set, the
    26-word extended frame (S0-S15, FPSCR) - stored eagerly, which is observably the same as lazy stacking
    except for when the FP registers are written to memory;
  * EXC_RETURN 0xFFFFFFF1/F9/FD/E1/E9/ED: unstacking, stack realignment, CONTROL.SPSEL/FPCA restore.

Limits
  * Unicorn's own IPSR stays 0 (it has no exception state). Firmware reading IPSR with MRS sees thread mode;
    SCB ICSR.VECTACTIVE, which this model serves, is correct.
  * A pending exception that is masked is re-checked every MASK_POLL instructions, so delivery after CPSIE
    or a BASEPRI change can be up to that many instructions late. Unmasked delivery is exact.
  * No fault escalation: a fault (undefined instruction, bad memory) stops the run instead of entering
    HardFault/MemManage/BusFault/UsageFault handlers. No NMI.
"""
from __future__ import annotations

import struct
from collections import Counter, deque

from unicorn import arm_const as A

from .bus import Trap

SVCALL, PENDSV, SYSTICK = 11, 14, 15
NAMES = {SVCALL: 'SVCall', PENDSV: 'PendSV', SYSTICK: 'SysTick'}
VALID_EXC_RETURN = {0xFFFFFFF1, 0xFFFFFFF9, 0xFFFFFFFD, 0xFFFFFFE1, 0xFFFFFFE9, 0xFFFFFFED}
MASK_POLL = 8
BASIC = [A.UC_ARM_REG_R0, A.UC_ARM_REG_R1, A.UC_ARM_REG_R2, A.UC_ARM_REG_R3, A.UC_ARM_REG_R12, A.UC_ARM_REG_LR]
FP_REGS = [getattr(A, 'UC_ARM_REG_S%d' % i) for i in range(16)]


IT_BITS = 0x0600FC00        # xPSR ICI/IT fields


def name(exc):
    return NAMES.get(exc, f'IRQ {exc - 16}' if exc >= 16 else f'exception {exc}')


class ExceptionModel:
    def __init__(self, machine, prio_bits: int):
        self.m = machine
        self.prio_mask = (0xFF << (8 - prio_bits)) & 0xFF
        self.pending: set[int] = set()
        self.active: list[int] = []
        self.lines: dict[int, bool] = {}        # level-sensitive IRQ inputs from peripheral models
        self.prigroup = 0
        self.taken = Counter()
        self.log = deque(maxlen=64)
        self._polling = False

    # Priorities ------------------------------------------------------------------------------------
    @property
    def scs(self):
        return self.m.scs

    def priority(self, exc) -> int:
        if exc >= 16:
            return self.scs.priority[0x400 + exc - 16] & self.prio_mask
        if 4 <= exc < 16:
            return self.scs.priority[0xD18 + exc - 4] & self.prio_mask
        raise Trap(f'priority of {name(exc)} is not modelled')

    def group(self, prio) -> int:
        return prio & ((0xFF << (self.prigroup + 1)) & 0xFF)

    def execution_priority(self) -> int:
        uc = self.m.cpu.uc
        if uc.reg_read(A.UC_ARM_REG_FAULTMASK) & 1:
            return -1
        level = min([self.group(self.priority(e)) for e in self.active], default=256)
        if uc.reg_read(A.UC_ARM_REG_PRIMASK) & 1:
            level = min(level, 0)
        basepri = uc.reg_read(A.UC_ARM_REG_BASEPRI) & self.prio_mask
        if basepri:
            level = min(level, self.group(basepri))
        return level

    def enabled(self, exc) -> bool:
        if exc >= 16:
            irq = exc - 16
            return bool(self.scs.irq_enabled[irq // 32] >> (irq % 32) & 1)
        return True

    def best_pending(self):
        live = [e for e in self.pending if self.enabled(e)]
        return min(live, key=lambda e: (self.group(self.priority(e)), self.priority(e), e)) if live else None

    # State changes ---------------------------------------------------------------------------------
    def pend(self, exc):
        self.pending.add(exc)
        if exc >= 16:
            irq = exc - 16
            self.scs.irq_pending[irq // 32] |= 1 << (irq % 32)
        self.m.cpu.boundary_soon()

    def unpend(self, exc):
        self.pending.discard(exc)
        if exc >= 16:
            irq = exc - 16
            self.scs.irq_pending[irq // 32] &= ~(1 << (irq % 32))

    def set_line(self, irq: int, level: bool):
        """Level-sensitive interrupt input from a peripheral model."""
        self.lines[irq] = bool(level)
        if level and (16 + irq) not in self.active:
            self.pend(16 + irq)

    # Delivery --------------------------------------------------------------------------------------
    def service(self):
        """Called at instruction boundaries: take the best pending exception if it can preempt."""
        exc = self.best_pending()
        if exc is None:
            return
        if self.group(self.priority(exc)) < self.execution_priority():
            # No IT-block check: boundaries are never inside an IT block (cpu._code), and Unicorn's XPSR IT
            # bits can be stale, which would postpone the interrupt for no reason.
            self.enter(exc)
        elif not self._polling:
            self._polling = True

            def poll():
                self._polling = False
            self.m.cpu.at(self.m.cpu.count + MASK_POLL, poll)

    def _push(self, sp, words):
        self.m.cpu.uc.mem_write(sp, struct.pack('<%dI' % len(words), *[w & 0xFFFFFFFF for w in words]))

    def enter(self, exc, return_address=None):
        cpu, uc = self.m.cpu, self.m.cpu.uc
        control = uc.reg_read(A.UC_ARM_REG_CONTROL)
        thread = not self.active
        use_psp = thread and bool(control & 2)
        fpca = bool(control & 4)
        sp = uc.reg_read(A.UC_ARM_REG_PSP if use_psp else A.UC_ARM_REG_MSP)
        frame = 0x68 if fpca else 0x20
        realign = (sp - frame) & 4 and bool(self.scs.ccr & 0x200)
        new_sp = (sp - frame) & ~7 if realign else sp - frame
        ret = cpu.pc if return_address is None else return_address
        # IT/ICI bits (26:25, 15:10) are stacked as 0: exceptions are only taken at instruction boundaries
        # outside IT blocks (Unicorn will not stop inside one, see cpu._code), so any IT bits read here are
        # stale translator state, and restoring them on return would start a phantom IT block.
        xpsr = uc.reg_read(A.UC_ARM_REG_XPSR) & ~IT_BITS
        stacked_xpsr = (xpsr & ~0x3FF) | (self.active[-1] if self.active else 0) | (0x200 if realign else 0)
        words = [uc.reg_read(r) for r in BASIC] + [ret, stacked_xpsr]
        if fpca:
            words += [uc.reg_read(r) for r in FP_REGS] + [uc.reg_read(A.UC_ARM_REG_FPSCR), 0]
        if not self.m.cpu_ram_ok(new_sp, frame):
            raise Trap(f'{name(exc)} entry: stack frame at {new_sp:#010x} is outside RAM', cpu.pc)
        self._push(new_sp, words)
        exc_return = 0xFFFFFFE1 if fpca else 0xFFFFFFF1
        if thread:
            exc_return |= 0x8 | (0x4 if use_psp else 0)
        # Handler mode always uses MSP; FPCA clears on entry.
        uc.reg_write(A.UC_ARM_REG_CONTROL, control & ~0x6)
        uc.reg_write(A.UC_ARM_REG_MSP if not use_psp else A.UC_ARM_REG_PSP, new_sp)
        if use_psp:
            uc.reg_write(A.UC_ARM_REG_SP, uc.reg_read(A.UC_ARM_REG_MSP))
        table = self.scs.values[0xD08]
        try:
            vector = struct.unpack('<I', bytes(uc.mem_read(table + 4 * exc, 4)))[0]
        except Exception:
            raise Trap(f'{name(exc)} vector fetch at {table + 4 * exc:#010x} (VTOR {table:#x}) is not in mapped memory', cpu.pc)
        if not vector & 1:
            raise Trap(f'{name(exc)} vector {vector:#x} is not a Thumb address', cpu.pc)
        uc.reg_write(A.UC_ARM_REG_LR, exc_return)
        uc.reg_write(A.UC_ARM_REG_XPSR, (xpsr & 0xF8000000) | 0x01000000)
        self.unpend(exc)
        self.active.append(exc)
        self.taken[exc] += 1
        self.log.append(('enter', exc, cpu.count, ret))
        cpu.pc = vector & ~1

    def exit(self, exc_return):
        cpu, uc = self.m.cpu, self.m.cpu.uc
        if not self.active:
            raise Trap(f'exception return {exc_return:#x} in thread mode', cpu.pc)
        if exc_return not in VALID_EXC_RETURN:
            raise Trap(f'invalid EXC_RETURN {exc_return:#x}', cpu.pc)
        exc = self.active.pop()
        to_thread = bool(exc_return & 0x8)
        if to_thread != (not self.active):
            raise Trap(f'EXC_RETURN {exc_return:#x} does not match the active exception stack', cpu.pc)
        use_psp = bool(exc_return & 0x4)
        fp = not exc_return & 0x10
        sp = uc.reg_read(A.UC_ARM_REG_PSP if use_psp else A.UC_ARM_REG_MSP)
        frame = 0x68 if fp else 0x20
        if not self.m.cpu_ram_ok(sp, frame):
            raise Trap(f'exception return: frame at {sp:#010x} is outside RAM', cpu.pc)
        words = struct.unpack('<%dI' % (frame // 4), bytes(uc.mem_read(sp, frame)))
        control = uc.reg_read(A.UC_ARM_REG_CONTROL) & ~0x6
        if to_thread and use_psp:
            control |= 0x2
        if fp:
            control |= 0x4
        uc.reg_write(A.UC_ARM_REG_CONTROL, control)
        for reg, value in zip(BASIC, words[:6]):
            uc.reg_write(reg, value)
        if fp:
            for reg, value in zip(FP_REGS, words[8:24]):
                uc.reg_write(reg, value)
            uc.reg_write(A.UC_ARM_REG_FPSCR, words[24])
        xpsr = words[7]
        new_sp = sp + frame + (4 if xpsr & 0x200 else 0)
        uc.reg_write(A.UC_ARM_REG_PSP if use_psp else A.UC_ARM_REG_MSP, new_sp)
        if xpsr & IT_BITS:
            raise Trap(f'exception return with IT state {xpsr:#x} in the stacked xPSR: resuming inside an IT block '
                       'is not modelled', cpu.pc)
        uc.reg_write(A.UC_ARM_REG_XPSR, (xpsr & ~0x3FF) | 0x01000000)
        self.log.append(('exit', exc, cpu.count, words[6]))
        cpu.pc = words[6] & ~1
        if exc >= 16 and self.lines.get(exc - 16):
            self.pend(exc)                        # level interrupt still asserted
        cpu.boundary_soon()

    def svc(self):
        """SVC executed: SVCall is synchronous and must be taken now (escalation is not modelled)."""
        self.pend(SVCALL)
        if self.group(self.priority(SVCALL)) >= self.execution_priority():
            raise Trap('SVC executed while SVCall cannot preempt (escalation to HardFault not modelled)', self.m.cpu.pc)
        self.enter(SVCALL, return_address=self.m.cpu.pc)

    def describe(self) -> dict:
        return {'name': 'exceptions', 'evidence': 'ARMv7-M ARM B1.5', 'priority_mask': f'{self.prio_mask:#04x}',
                'prigroup': self.prigroup, 'taken': {name(e): n for e, n in sorted(self.taken.items())},
                'active': [name(e) for e in self.active], 'pending': [name(e) for e in sorted(self.pending)]}
