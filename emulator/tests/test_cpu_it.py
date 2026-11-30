"""Regressions for Thumb IT blocks under Unicorn.

1. A boundary stop requested inside an IT block: Unicorn ignores emu_stop() there, so the requested
   instruction and the rest of the block execute; the CPU loop must count them and resume at Unicorn's PC.
2. Unicorn 2.1.4 with a UC_HOOK_MEM_WRITE hook: a conditional store inside an IT block leaves stale IT state,
   and the next translation block runs as if inside the IT block. The stock panel's SysEx copy loop (an ITTE
   GT block with conditional byte stores to SRAM) then skipped its `cmp` and sent F0 00 00 instead of
   F0 00 21, so the master never saw a complete SysEx. The emulator no longer installs a write hook.
"""
from __future__ import annotations

import pathlib
import tempfile
import unittest

from emulator.tests.test_emulator import HAVE_UNICORN
from emulator.tests.synthetic import BASE, Asm

if HAVE_UNICORN:
    from unicorn.arm_const import UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R4, UC_ARM_REG_R5
    from emulator.image import load
    from emulator.machine import Machine
    from emulator.tests.test_emulator import build


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class ITBlockStopTests(unittest.TestCase):
    def test_boundary_inside_it_block(self):
        for stop_at in range(1, 9):
            with self.subTest(stop_at=stop_at), tempfile.TemporaryDirectory() as tmp:
                a = Asm(BASE + 0x100)
                a.movs(1, 1)
                a.raw(0x2900)                       # cmp r1, #0  (GT true)
                a.raw(0xBFC6)                       # itte gt
                a.raw(0x2205)                       # movgt r2, #5
                a.raw(0x2306)                       # movgt r3, #6
                a.raw(0x2407)                       # movle r4, #7  (must not execute)
                a.raw(0x2509)                       # movs r5, #9
                a.label('x'); a.b('x')
                path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100)
                m = Machine(load(path, manifest), 'h3', slave_instance='A')
                m.cpu.at(stop_at, lambda: None)
                m.run(30)
                regs = [m.cpu.uc.reg_read(r) for r in (UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R4, UC_ARM_REG_R5)]
                self.assertEqual(regs, [5, 6, 0, 9])
                self.assertEqual(m.cpu.count, 30)


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class StaleITStateTests(unittest.TestCase):
    def test_interrupt_after_an_it_block_does_not_restore_stale_it_bits(self):
        """An IT block, then an interrupt taken later in the same straight-line code, then a compare and a
        conditional sequence: the conditional result must follow the compare, not stale IT bits."""
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.movs(1, 1)
            a.raw(0x2900)                           # cmp r1, #0
            a.raw(0xBFC4)                           # itt gt
            a.raw(0x2205)                           # movgt r2, #5
            a.raw(0x2306)                           # movgt r3, #6
            for _ in range(6):
                a.raw(0xBF00)                       # nop (an interrupt lands here)
            a.raw(0x2903)                           # cmp r1, #3   (LT)
            a.raw(0xBFD4)                           # ite le
            a.raw(0x2407)                           # movle r4, #7  (must execute)
            a.raw(0x2508)                           # movgt r5, #8  (must not)
            a.label('x'); a.b('x')
            a.label('handler'); a.raw(0x4770)       # bx lr
            path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100, vectors={15: 'handler'})
            m = Machine(load(path, manifest), 'h3', slave_instance='A')
            m.bus.write(0xE000ED08, 4, BASE)          # VTOR: the synthetic image's vector table
            m.cpu.at(7, lambda: m.exceptions.pend(15))   # SysTick taken among the nops
            r = m.run(40)
            self.assertFalse(r['trapped'], r)
            self.assertEqual(m.exceptions.taken[15], 1)
            self.assertEqual(m.cpu.uc.reg_read(UC_ARM_REG_R4), 7)
            self.assertEqual(m.cpu.uc.reg_read(UC_ARM_REG_R5), 0)


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class ConditionalStoreLoopTests(unittest.TestCase):
    def test_copy_loop_with_conditional_stores(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.movs(1, 8); a.movs(3, 0); a.movs(5, 0)
            a.ldr_const(6, BASE + 0x400)            # source: the bytes 41 42 43 in flash
            a.ldr_const(7, 0x20401000)              # destination in SRAM
            a.label('loop')
            a.raw(0x4299)                           # cmp r1, r3
            a.raw(0xBFC6)                           # itte gt
            a.raw(0x5CF0)                           # ldrbgt r0, [r6, r3]
            a.raw(0x54F8)                           # strbgt r0, [r7, r3]
            a.raw(0x54FD)                           # strble r5, [r7, r3]
            a.raw(0x3301)                           # adds r3, #1
            a.cmp(3, 3)
            a.bne('loop')
            a.label('x'); a.b('x')
            path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100)
            m = Machine(load(path, manifest), 'h3', slave_instance='A')
            m.cpu.uc.mem_write(BASE + 0x400, b'ABC')
            m.run(60)
            self.assertEqual(bytes(m.cpu.uc.mem_read(0x20401000, 3)), b'ABC')


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class DelayLoopTests(unittest.TestCase):
    N = 1000

    def run_delay(self, mode, event_at=1500, cycles=3.0):
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.ldr_const(0, self.N)
            a.label('loop')
            a.raw(0xF3BF); a.raw(0x8F5F)            # dmb sy
            a.raw(0x3801)                           # subs r0, #1
            a.bne('loop')
            a.movs(2, 7)
            a.label('x'); a.b('x')
            path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100)
            m = Machine(load(path, manifest), 'h3', slave_instance='A')
            m.cpu.delay_in_ram = False
            m.cpu.delay_loops.clear()
            m.cpu.delay_cycles = cycles
            if mode == 'fast':
                m.cpu.delay_loops.add(a.labels['loop'])
            from unicorn.arm_const import UC_ARM_REG_R0
            fired = []
            m.cpu.at(event_at, lambda: fired.append((m.cpu.count, m.cpu.uc.reg_read(UC_ARM_REG_R0))))
            m.run(8000)
            return m.cpu.count, fired, m.cpu.uc.reg_read(UC_ARM_REG_R0), m.cpu.uc.reg_read(UC_ARM_REG_R2), m.cpu

    def test_fast_forward_is_exact_at_three_cycles(self):
        plain = self.run_delay('plain')
        fast = self.run_delay('fast')
        self.assertEqual(plain[:4], fast[:4])
        self.assertEqual(plain[3], 7)
        self.assertGreater(fast[4].delay_skipped, 2000)
        self.assertEqual(fast[4].delay_extra, 0)

    def test_calibrated_iteration_cost(self):
        """ASF calibrates one iteration at 5.932 cycles: N iterations take N x 5.932 cycles of virtual time."""
        count, fired, r0, r2, cpu = self.run_delay('fast', event_at=1500, cycles=5.932)
        self.assertEqual(r2, 7, 'loop finished')
        self.assertAlmostEqual(cpu.delay_extra, self.N * 2.932, delta=1)
        t, left = fired[0]
        self.assertLess(abs(t - 1500), 7, 'the event still fires on time')
        self.assertAlmostEqual(self.N - left, (t - 2) / 5.932, delta=2, msg='iterations done by then')

    def test_machines_use_asf_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.label('x'); a.b('x')
            for role, cycles in (('panel', 14.0), ('master', 5.932), ('slave', 5.932)):
                d = pathlib.Path(tmp) / role
                d.mkdir()
                path, manifest, _ = build(role, a, d, code_offset=0x100)
                m = Machine(load(path, manifest), 'h3')
                self.assertEqual(m.cpu.delay_cycles, cycles)
                self.assertTrue(m.cpu.delay_in_ram)
