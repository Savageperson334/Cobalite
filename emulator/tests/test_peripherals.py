"""Tests for interrupt-driven peripherals, board profiles and the display decoder (synthetic programs)."""
from __future__ import annotations

import pathlib
import struct
import tempfile
import unittest

from emulator.tests.test_emulator import HAVE_UNICORN
from emulator.tests.synthetic import BASE, Asm

if HAVE_UNICORN:
    from emulator.image import load
    from emulator.machine import Machine
    from emulator.tests.test_emulator import build
    from emulator.display import OLED, png

OFF = 0x100
CODE = BASE + OFF
COUNTER = 0x20000200
BX_LR = 0x4770


def set_vtor(a):
    a.ldr_const(6, 0xE000ED08); a.ldr_const(7, BASE); a.str(7, 6)


def clear_counter(a):
    a.ldr_const(1, COUNTER); a.movs(2, 0); a.str(2, 1)


def bump_counter(a, reg=1):
    a.ldr_const(reg, COUNTER); a.ldr(reg + 1, reg); a.raw(0x3001 | (reg + 1) << 8); a.str(reg + 1, reg)


def enable_irq(a, irq):
    a.ldr_const(0, 0xE000E100 + 4 * (irq // 32)); a.ldr_const(1, 1 << (irq % 32)); a.str(1, 0)


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class PeripheralTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def machine(self, a, vectors=None, role='panel', **kw):
        path, manifest, _ = build(role, a, self.tmp, vectors=vectors or {}, code_offset=OFF)
        return Machine(load(path, manifest), 'h3', **kw)

    def counter(self, m):
        return struct.unpack('<I', bytes(m.cpu.uc.mem_read(COUNTER, 4)))[0]

    # Instruction accounting ------------------------------------------------------------------------
    def test_chunked_runs_match_one_run_with_interrupts(self):
        def prog():
            a = Asm(CODE); set_vtor(a); clear_counter(a)
            a.ldr_const(0, 0xE000E010); a.movs(1, 37); a.str(1, 0, 4); a.movs(1, 0); a.str(1, 0, 8); a.movs(1, 7); a.str(1, 0)
            a.label('loop'); a.raw(0x3001); a.b('loop')
            a.label('st'); bump_counter(a); a.raw(BX_LR)
            return a
        one = self.machine(prog(), {15: 'st'})
        one.run(5000)
        many = self.machine(prog(), {15: 'st'})
        for n in (1, 7, 13, 977, 1, 4001):
            many.run(n)
        self.assertEqual(one.cpu.count, 5000)
        self.assertEqual(many.cpu.count, 5000)
        self.assertEqual(one.cpu.registers(), many.cpu.registers())
        self.assertEqual(self.counter(one), self.counter(many))

    # UART ------------------------------------------------------------------------------------------
    def test_uart_transmit_receive_interrupt_and_pdc(self):
        U = 0x40060600
        a = Asm(CODE); set_vtor(a); clear_counter(a)
        a.ldr_const(0, U); a.movs(1, 0x50); a.str(1, 0, 0)                  # CR: RXEN | TXEN
        a.movs(1, 0x41); a.str(1, 0, 0x1C)                                    # THR 'A'
        a.ldr_const(3, 0x20000300); a.ldr_const(1, 0x44434241); a.str(1, 3)   # "ABCD" in RAM
        a.ldr_const(4, U + 0x100)                                             # PDC registers
        a.str(3, 4, 0x08); a.movs(1, 4); a.str(1, 4, 0x0C)                    # TPR, TCR = 4
        a.ldr_const(1, 0x100); a.str(1, 4, 0x20)                              # PTCR TXTEN
        a.movs(1, 1); a.str(1, 0, 0x08)                                       # IER RXRDY
        enable_irq(a, 45)
        a.label('x'); a.b('x')
        a.label('isr'); a.ldr_const(4, U); a.ldr(5, 4, 0x18)                  # read RHR
        a.ldr_const(4, COUNTER); a.str(5, 4); a.raw(BX_LR)
        m = self.machine(a, {16 + 45: 'isr'})
        m.run(60)
        uart = m.uarts['UART1']
        self.assertEqual(bytes(uart.tx), b'AABCD')
        self.assertEqual(self.counter(m), 0)
        uart.feed(b'\x9c')
        m.run(60)
        self.assertEqual(self.counter(m), 0x9C, 'RX interrupt handler read the byte')
        self.assertEqual(m.exceptions.taken[16 + 45], 1)

    # Timer counter ---------------------------------------------------------------------------------
    def test_tc_rc_compare_interrupt_is_periodic(self):
        T = 0x40090000
        a = Asm(CODE); set_vtor(a); clear_counter(a)
        a.ldr_const(0, T)
        a.ldr_const(1, 0x4000); a.str(1, 0, 0x04)          # CMR: TIMER_CLOCK1 (MCK/2), CPCTRG
        a.movs(1, 49); a.str(1, 0, 0x1C)                    # RC = 49: period 50 ticks = 100 cycles
        a.movs(1, 0x10); a.str(1, 0, 0x24)                  # IER CPCS
        enable_irq(a, 21)
        a.ldr_const(0, T); a.movs(1, 5); a.str(1, 0, 0x00)  # CLKEN | SWTRG
        a.label('x'); a.b('x')
        a.label('tc'); a.ldr_const(4, T); a.ldr(5, 4, 0x20); bump_counter(a, reg=1); a.raw(BX_LR)
        m = self.machine(a, {16 + 21: 'tc'})
        m.run(10_000)
        n = self.counter(m)
        self.assertGreaterEqual(n, 95)
        self.assertLessEqual(n, 100)
        enters = [e[2] for e in m.exceptions.log if e[0] == 'enter']
        gaps = {b - a_ for a_, b in zip(enters, enters[1:])}
        self.assertEqual(gaps, {100}, 'one interrupt every RC+1 ticks of MCK/2')

    # AFEC ------------------------------------------------------------------------------------------
    def afec_program(self):
        a = Asm(CODE); a.ldr_const(0, 0x400B0000)
        a.movs(1, 1 << 5); a.str(1, 0, 0x14)                # CHER channel 5
        a.movs(1, 2); a.str(1, 0, 0x00)                     # START
        a.ldr(2, 0, 0x30)                                   # ISR
        a.movs(1, 5); a.str(1, 0, 0x64); a.ldr(3, 0, 0x68)  # CSELR 5, CDR
        a.label('x'); a.b('x')
        return a

    def test_afec_strict_traps_and_assumed_is_midscale(self):
        r = self.machine(self.afec_program()).run(30)
        self.assertIn('AFEC0 channel 5 converted', r['reason'])
        m = self.machine(self.afec_program(), board='assumed')
        m.run(30)
        regs = m.cpu.registers()
        self.assertEqual(regs['r2'] & (1 << 5 | 1 << 24), 1 << 5 | 1 << 24)
        self.assertEqual(regs['r3'], 0x800)
        self.assertEqual(m.board.describe()['assumptions_used'], {'ANALOG_MIDSCALE': 1})

    # Board profile ---------------------------------------------------------------------------------
    def test_board_profiles_for_pin_reads(self):
        a = Asm(CODE); a.ldr_const(0, 0x400E1200)
        a.ldr_const(1, 0x1); a.str(1, 0, 0x60)              # PUDR pin 0: pull-up off
        a.ldr(2, 0, 0x3C); a.label('x'); a.b('x')
        self.assertIn('PIOC PIO_PDSR read', self.machine(a, role='slave').run(20)['reason'])
        for inst, level in (('A', 1), ('B', 0)):
            m = self.machine(a, role='slave', board='assumed', slave_instance=inst)
            m.run(20)
            pdsr = m.cpu.registers()['r2']
            self.assertEqual(pdsr & 1, 0, 'FLOAT_LOW for a pin without pull-up')
            self.assertEqual(pdsr >> 11 & 1, level, f'slave {inst} strap')
            self.assertEqual(pdsr >> 2 & 1, 1, 'PULLUP_HIGH')
            self.assertEqual(m.board.pins_assumed['PC0'], 'FLOAT_LOW')

    # I2C -------------------------------------------------------------------------------------------
    def test_twihs_transfer_names_the_device(self):
        a = Asm(CODE); a.ldr_const(0, 0x40018000)
        a.movs(1, 0x80); a.str(1, 0); a.ldr(2, 0, 0x30)      # SWRST, dummy RHR read
        a.movs(1, 4); a.str(1, 0)                            # MSEN
        a.ldr_const(1, 0x001A0000); a.str(1, 0, 0x04)       # MMR: DADR 0x1A, write
        a.movs(1, 0x55); a.str(1, 0, 0x34)                   # THR: starts the transfer
        a.label('x'); a.b('x')
        r = self.machine(a, role='master').run(30)
        self.assertIn('I2C write to device 0x1a', r['reason'])

    # SDRAM and boot memory -------------------------------------------------------------------------
    def test_sdram_initialisation_maps_ram_of_programmed_size(self):
        a = Asm(CODE)
        a.ldr_const(0, 0x40088124); a.movs(1, 0x10); a.str(1, 0)          # MATRIX SDRAMEN
        a.ldr_const(0, 0x40084000); a.movs(1, 0); a.str(1, 0, 0x08)       # CR: 8 columns, 11 rows, 2 banks = 2 MB
        a.ldr_const(3, 0x70000000)
        a.movs(1, 1); a.str(1, 0); a.str(1, 3)                             # NOP command
        a.movs(1, 2); a.str(1, 0); a.str(1, 3)                             # precharge
        a.movs(1, 0); a.str(1, 0)                                          # normal mode
        a.ldr_const(4, 0x70100000); a.ldr_const(5, 0xCAFEF00D); a.str(5, 4); a.ldr(6, 4)
        a.ldr_const(4, 0x70000000 + (2 << 20)); a.str(5, 4)               # beyond 2 MB: unmapped
        a.label('x'); a.b('x')
        m = self.machine(a, role='master')
        r = m.run(60)
        self.assertEqual(m.sdramc.ram_bytes, (1 << 19) * 2 * 2)
        self.assertEqual(m.cpu.registers()['r6'], 0xCAFEF00D)
        self.assertIn('unmapped write at 0x70200000', r['reason'])
        self.assertEqual([c for c, _ in m.sdramc.commands], ['NOP', 'all-banks precharge'])

    def test_boot_memory_mirror_and_latch_writes(self):
        a = Asm(CODE); a.ldr_const(0, 0xE17C); a.ldr_const(1, 0x80000000); a.str(1, 0)
        a.ldr_const(2, 0x00010000); a.ldr(3, 2); a.label('x'); a.b('x')
        m = self.machine(a, role='master')
        m.run(20)
        self.assertEqual(m.cpu.registers()['r3'], m.image.sp, 'mirror of the application vector table')
        boot = next(x for x in m.models if x.NAME == 'boot memory')
        self.assertEqual(boot.latch_writes, [(0xE17C, 4, 0x80000000)])

    # Display ---------------------------------------------------------------------------------------
    def test_spi_pdc_and_display_decoder(self):
        a = Asm(CODE)
        a.ldr_const(0, 0x400E1400)                            # PIOD: PD0 reset, PD31 data/command
        a.ldr_const(1, 0x80000001); a.str(1, 0, 0x10); a.str(1, 0, 0x00)   # outputs
        a.ldr_const(1, 0x00000001); a.str(1, 0, 0x30)         # PD0 high (out of reset), PD31 low (command)
        a.ldr_const(0, 0x40088000); a.movs(1, 0x11); a.str(1, 0, 4)  # MR: master, MODFDIS
        a.ldr_const(1, 0x100); a.str(1, 0, 0x30)              # CSR0: SCBR 1
        a.movs(1, 1); a.str(1, 0)                             # SPIEN
        a.ldr_const(3, 0x20000300); a.ldr_const(1, 0xB0A1AF00); a.str(1, 3)  # 00 AF A1 B0: col0, on, remap, page0
        a.ldr_const(1, 0x10C8); a.str(1, 3, 4)                # C8 10: COM reverse, col high 0
        a.ldr_const(4, 0x40088100)
        a.str(3, 4, 0x08); a.movs(1, 6); a.str(1, 4, 0x0C); a.ldr_const(1, 0x100); a.str(1, 4, 0x20)
        a.ldr_const(0, 0x40088000); a.ldr_const(2, 0x200)                         # wait for TXEMPTY
        a.label('w'); a.ldr(1, 0, 0x10); a.tst(1, 2); a.beq('w')
        a.ldr_const(0, 0x400E1400); a.ldr_const(1, 0x80000000); a.str(1, 0, 0x30)   # PD31 high: data
        a.ldr_const(0, 0x40088000); a.movs(1, 0x81); a.str(1, 0, 0x0C)              # one data byte: pixels 0 and 7
        a.label('x'); a.b('x')
        m = self.machine(a)
        m.run(4000)                                           # 7 frames x 8 bits x SCBR 1 at the 4 MHz RC clock
        self.assertEqual(len(m.spi.tx), 7)
        oled = OLED().feed(m.spi.tx)
        self.assertTrue(oled.on)
        px = oled.pixels()
        self.assertEqual((px[63][127], px[56][127], sum(map(sum, px))), (1, 1, 2), 'remap and COM reverse applied')
        self.assertTrue(png(px).startswith(b'\x89PNG'))

    def test_display_ignores_traffic_in_reset(self):
        latch_reset = (0, 0, 0, 0x80000000, 0)
        oled = OLED().feed([(0, 0xAF, (0, 0, 0, 0, 0)), (0, 0xFF, latch_reset)])
        self.assertFalse(oled.on)
        self.assertEqual(oled.ignored_in_reset, 2)


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class XDMACTests(unittest.TestCase):
    X = 0x40078000
    OFF = 0x200                       # 128-entry vector table: the XDMAC is IRQ 58 (vector 74)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def machine(self, a, vectors=None):
        path, manifest, _ = build('master', a, self.tmp, vectors=vectors or {}, code_offset=self.OFF)
        return Machine(load(path, manifest), 'h3')

    def ch(self, a, n, reg):
        """Load the address of channel n register `reg` into r0."""
        a.ldr_const(0, self.X + 0x50 + 0x40 * n + reg)

    def test_memory_to_memory_block_with_interrupt(self):
        a = Asm(BASE + self.OFF)
        a.ldr_const(6, 0xE000ED08); a.ldr_const(7, BASE); a.str(7, 6)
        a.ldr_const(3, 0x20401000); a.ldr_const(1, 0x11223344); a.str(1, 3); a.ldr_const(1, 0x55667788); a.str(1, 3, 4)
        self.ch(a, 1, 0x10); a.str(3, 0)                                        # CSA
        self.ch(a, 1, 0x14); a.ldr_const(1, 0x20402000); a.str(1, 0)           # CDA
        self.ch(a, 1, 0x20); a.movs(1, 2); a.str(1, 0)                          # CUBC = 2 words
        self.ch(a, 1, 0x28); a.ldr_const(1, (2 << 11) | (1 << 16) | (1 << 18)); a.str(1, 0)   # mem2mem, word, incr
        self.ch(a, 1, 0x00); a.movs(1, 1); a.str(1, 0)                          # CIE BIS
        a.ldr_const(0, self.X + 0x0C); a.movs(1, 2); a.str(1, 0)               # GIE channel 1
        a.ldr_const(0, 0xE000E100 + 4); a.ldr_const(1, 1 << (58 - 32)); a.str(1, 0)
        a.ldr_const(0, self.X + 0x1C); a.movs(1, 2); a.str(1, 0)               # GE channel 1
        a.label('x'); a.b('x')
        a.label('isr'); self.ch(a, 1, 0x0C); a.ldr(5, 0); a.raw(BX_LR)          # read CIS
        m = self.machine(a, {16 + 58: 'isr'})
        m.run(200)
        self.assertEqual(bytes(m.cpu.uc.mem_read(0x20402000, 8)), bytes.fromhex('4433221188776655'))
        self.assertEqual(m.exceptions.taken[16 + 58], 1)
        self.assertEqual(m.cpu.registers()['r5'] & 1, 1, 'BIS seen by the handler')
        self.assertEqual(m.exceptions.lines[58], False, 'reading CIS cleared the line')

    def test_linked_list_to_uart_and_waiting_channel(self):
        a = Asm(BASE + self.OFF)
        a.ldr_const(0, 0x400E0A00); a.movs(1, 0x40); a.str(1, 0)               # UART1 TXEN
        a.ldr_const(3, 0x20401000); a.ldr_const(1, 0x6968); a.str(1, 3)         # "hi"
        a.ldr_const(4, 0x20401100)                                              # descriptor (view 1)
        a.movs(1, 0); a.str(1, 4)                                               # NDA = 0
        a.ldr_const(1, (1 << 25) | 2); a.str(1, 4, 4)                           # UBC: NSEN, 2 bytes, NDE = 0
        a.str(3, 4, 8); a.ldr_const(1, 0x400E0A1C); a.str(1, 4, 12)             # SA, DA = THR
        self.ch(a, 0, 0x18); a.str(4, 0)                                        # CNDA
        self.ch(a, 0, 0x1C); a.movs(1, 0x09); a.str(1, 0)                       # CNDC: NDE, view 1
        self.ch(a, 0, 0x28); a.ldr_const(1, 1 | (1 << 4) | (1 << 16) | (22 << 24)); a.str(1, 0)   # UART1 TX
        self.ch(a, 2, 0x20); a.movs(1, 4); a.str(1, 0)                          # CUBC 4
        self.ch(a, 2, 0x28); a.ldr_const(1, 1 | (33 << 24)); a.str(1, 0)        # SSC RX: receiver never clocked
        a.ldr_const(0, self.X + 0x1C); a.movs(1, 5); a.str(1, 0)               # GE channels 0 and 2
        a.label('x'); a.b('x')
        m = self.machine(a)
        m.run(100)
        self.assertEqual(bytes(m.uarts['UART1'].tx), b'hi')
        chans = {c['channel']: c for c in m.xdmac.describe()['channels']}
        self.assertFalse(chans[0]['enabled'])
        self.assertTrue(m.xdmac.ch[0].cis & 2, 'end of linked list')
        self.assertTrue(chans[2]['enabled'])
        self.assertEqual(chans[2]['waiting_for'], 'SSC RX request')
