"""Exception entry/return tests on synthetic Thumb programs (ARMv7-M B1.5 behaviour)."""
from __future__ import annotations

import pathlib
import struct
import tempfile
import unittest

from emulator.tests.test_emulator import HAVE_UNICORN
from emulator.tests.synthetic import BASE, Asm

if HAVE_UNICORN:
    from unicorn import arm_const as A
    from emulator.image import load
    from emulator.machine import Machine
    from emulator.tests.test_emulator import build

OFF = 0x100                      # code after a 64-entry vector table
CODE = BASE + OFF
COUNTER = 0x20000200
CPSID_I, CPSIE_I, BX_LR, SVC0 = 0xB672, 0xB662, 0x4770, 0xDF00


def set_vtor(a):
    a.ldr_const(6, 0xE000ED08); a.ldr_const(7, BASE); a.str(7, 6)


def bump_counter(a, reg=1):
    a.ldr_const(reg, COUNTER); a.ldr(reg + 1, reg); a.raw(0x3001 | (reg + 1) << 8); a.str(reg + 1, reg)   # adds rN,#1


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class ExceptionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def machine(self, a, vectors, role='panel'):
        path, manifest, _ = build(role, a, self.tmp, vectors=vectors, code_offset=OFF)
        return Machine(load(path, manifest), 'h3')

    def counter(self, m):
        return struct.unpack('<I', bytes(m.cpu.uc.mem_read(COUNTER, 4)))[0]

    def test_systick_handler_runs_on_time_and_restores_state(self):
        a = Asm(CODE)
        set_vtor(a)
        a.ldr_const(1, COUNTER); a.movs(2, 0); a.str(2, 1)
        a.ldr_const(0, 0xE000E010)
        a.movs(1, 99); a.str(1, 0, 4); a.movs(1, 0); a.str(1, 0, 8); a.movs(1, 7); a.str(1, 0, 0)
        a.movs(0, 0); a.movs(3, 0)
        a.label('loop'); a.raw(0x3001); a.b('loop')                       # adds r0,#1
        a.label('systick'); a.movs(0, 0xEE); a.movs(3, 0x77); bump_counter(a); a.raw(BX_LR)
        m = self.machine(a, {15: 'systick'})
        sp0 = m.image.sp
        m.run(2000)
        log = [e for e in m.exceptions.log if e[0] == 'enter']
        enabled_at = 3 + 3 + 1 + 6      # VTOR (3), counter clear (3), SysTick base (1) and set-up (6) up to the CSR write
        self.assertEqual(log[0][2], enabled_at + 100, 'first SysTick RVR+1 instructions after enabling')
        self.assertGreaterEqual(m.exceptions.taken[15], 2)
        self.assertEqual(self.counter(m), m.exceptions.taken[15])
        regs = m.cpu.registers()
        if not m.exceptions.active:
            self.assertNotEqual(regs['r0'], 0xEE, 'r0 restored from the stacked frame')
            self.assertEqual(regs['r3'], 0, 'r3 restored')
            self.assertEqual(regs['sp'], sp0, 'stack pointer restored')

    def test_nvic_irq_is_taken_when_enabled_and_pending(self):
        a = Asm(CODE)
        set_vtor(a)
        a.ldr_const(1, COUNTER); a.movs(2, 0); a.str(2, 1)
        a.ldr_const(0, 0xE000E100); a.movs(1, 1 << 3); a.str(1, 0)          # ISER0: IRQ3
        a.ldr_const(0, 0xE000E200); a.str(1, 0)                            # ISPR0: pend IRQ3
        a.movs(5, 1)                                                        # runs after the handler returns
        a.label('x'); a.b('x')
        a.label('irq3'); bump_counter(a); a.raw(BX_LR)
        m = self.machine(a, {16 + 3: 'irq3'})
        m.run(100)
        self.assertEqual(self.counter(m), 1)
        self.assertEqual(m.cpu.registers()['r5'], 1)
        self.assertEqual(m.exceptions.pending, set())
        self.assertEqual(m.scs.irq_pending[0], 0)

    def test_primask_defers_delivery_until_cpsie(self):
        a = Asm(CODE)
        set_vtor(a)
        a.raw(CPSID_I)
        a.ldr_const(0, 0xE000E100); a.movs(1, 1); a.str(1, 0)
        a.ldr_const(0, 0xE000E200); a.str(1, 0)                            # pend IRQ0 while masked
        for _ in range(20):
            a.raw(0xBF00)                                                   # nop
        a.ldr_const(2, COUNTER); a.ldr(3, 2)                                # counter still 0 here
        a.raw(CPSIE_I)
        for _ in range(12):
            a.raw(0xBF00)
        a.label('x'); a.b('x')
        a.label('irq0'); bump_counter(a, reg=4); a.raw(BX_LR)
        m = self.machine(a, {16: 'irq0'})
        m.run(200)
        self.assertEqual(m.cpu.registers()['r3'], 0xA5A5A5A5, 'not delivered while PRIMASK is set')
        self.assertEqual(m.exceptions.taken[16], 1)
        enter = next(e for e in m.exceptions.log if e[0] == 'enter')
        self.assertLessEqual(enter[3] - (CODE + 2 * 0), 2 * (60 + 12))

    def test_svc_enters_handler_and_returns_after_the_svc(self):
        a = Asm(CODE)
        set_vtor(a)
        a.ldr_const(1, COUNTER); a.movs(2, 0); a.str(2, 1)
        a.movs(5, 0); a.raw(SVC0); a.movs(5, 9)
        a.label('x'); a.b('x')
        a.label('svc'); bump_counter(a); a.raw(BX_LR)
        m = self.machine(a, {11: 'svc'})
        m.run(100)
        self.assertEqual((self.counter(m), m.cpu.registers()['r5']), (1, 9))

    def test_pendsv_from_icsr_and_nesting_by_priority(self):
        # SysTick (priority 0x00) preempts a running PendSV handler (priority 0xF0).
        a = Asm(CODE)
        set_vtor(a)
        a.ldr_const(0, 0xE000ED20); a.ldr_const(1, 0x00F00000); a.str(1, 0)   # SHPR3: PendSV 0xF0, SysTick 0
        a.ldr_const(0, 0xE000E010); a.movs(1, 30); a.str(1, 0, 4); a.movs(1, 0); a.str(1, 0, 8)
        a.ldr_const(0, 0xE000ED04); a.ldr_const(1, 1 << 28)
        a.ldr_const(2, 0xE000E010); a.movs(3, 7); a.str(3, 2, 0)              # start SysTick
        a.str(1, 0)                                                           # ICSR.PENDSVSET
        a.label('x'); a.b('x')
        a.label('pendsv'); a.movs(5, 0)
        a.label('spin'); a.raw(0x3501); a.cmp(5, 80); a.bne('spin'); a.raw(BX_LR)   # adds r5,#1
        a.label('systick'); a.ldr_const(6, 0xE000ED04); a.ldr(7, 6); a.ldr_const(6, 0x20000300); a.str(7, 6)
        a.ldr_const(6, 0xE000E010); a.movs(7, 0); a.str(7, 6, 0); a.raw(BX_LR)      # stop SysTick
        m = self.machine(a, {14: 'pendsv', 15: 'systick'})
        m.run(1000)
        order = [(k, e) for k, e, *_ in m.exceptions.log]
        self.assertEqual(order[:4], [('enter', 14), ('enter', 15), ('exit', 15), ('exit', 14)])
        icsr = struct.unpack('<I', bytes(m.cpu.uc.mem_read(0x20000300, 4)))[0]
        self.assertEqual(icsr & 0x1FF, 15, 'ICSR.VECTACTIVE inside the nested handler')
        self.assertEqual(icsr >> 11 & 1, 0, 'RETTOBASE clear with two active exceptions')
        self.assertEqual(m.exceptions.active, [])

    def test_fp_context_uses_extended_frame(self):
        a = Asm(CODE)
        set_vtor(a)
        a.ldr_const(1, 0x3F800000); a.raw(0xEE00); a.raw(0x1A10)            # vmov s0, r1  (sets FPCA)
        a.ldr_const(0, 0xE000E100); a.movs(1, 1); a.str(1, 0); a.ldr_const(0, 0xE000E200); a.str(1, 0)
        a.raw(0xEE10); a.raw(0x5A10)                                         # vmov r5, s0 after the handler
        a.label('x'); a.b('x')
        a.label('irq0'); a.ldr_const(2, 0x40490FDB); a.raw(0xEE00); a.raw(0x2A10)   # vmov s0, r2 (clobber)
        a.raw(0x4674)                                                        # mov r4, lr
        a.raw(BX_LR)
        m = self.machine(a, {16: 'irq0'})
        m.run(100)
        regs = m.cpu.registers()
        self.assertEqual(regs['r4'], 0xFFFFFFE9, 'EXC_RETURN for thread/MSP with FP context')
        self.assertEqual(regs['r5'], 0x3F800000, 'S0 restored from the extended frame')
        self.assertEqual(regs['sp'], m.image.sp)

    def test_aircr_needs_vectkey_and_reset_request_stops(self):
        a = Asm(CODE)
        a.ldr_const(0, 0xE000ED0C); a.ldr_const(1, 0x00000300); a.str(1, 0)  # no key: ignored
        a.ldr(2, 0)
        a.ldr_const(1, 0x05FA0300); a.str(1, 0); a.ldr(3, 0)                 # PRIGROUP 3
        a.ldr_const(1, 0x05FA0004); a.str(1, 0)                              # SYSRESETREQ
        a.label('x'); a.b('x')
        m = self.machine(a, {})
        r = m.run(50)
        regs = m.cpu.registers()
        self.assertEqual(regs['r2'], 0xFA050000)
        self.assertEqual(regs['r3'], 0xFA050300)
        self.assertIn('SYSRESETREQ', r['reason'])

    def test_priority_low_bits_are_not_implemented(self):
        a = Asm(CODE)
        a.ldr_const(0, 0xE000E400); a.movs(1, 0xFF); a.raw(0x7001); a.raw(0x7802)   # strb r1,[r0]; ldrb r2,[r0]
        a.label('x'); a.b('x')
        self.assertEqual(self._r2(a, 'panel'), 0xF0, 'SAM4E: 4 priority bits')
        self.assertEqual(self._r2(a, 'master'), 0xE0, 'SAM E70: 3 priority bits')

    def _r2(self, a, role):
        m = self.machine(a, {}, role=role)
        m.run(20)
        return m.cpu.registers()['r2']

    def test_return_in_thread_mode_traps(self):
        a = Asm(CODE); a.ldr_const(0, 0xFFFFFFF9); a.raw(0x4700)            # bx r0
        m = self.machine(a, {})
        self.assertIn('exception return 0xfffffff9 in thread mode', m.run(20)['reason'])


if __name__ == '__main__':
    unittest.main()
