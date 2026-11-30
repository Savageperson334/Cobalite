"""Synthetic tests for SPI/QSPI transfer semantics, XDMAC request pacing and PIO input change detection.

Each test builds tiny idle images (no stock firmware) and drives registers through the bus, as firmware would.
Expected behaviour comes from the SAM E70 datasheet SPI, QSPI, XDMAC and PIO chapters (see each model's
docstring). With the reset clock configuration MCK = core clock, so one SPI frame lasts bits x SCBR
instructions of virtual time.
"""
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
    from emulator.peripherals import SPILink
    from emulator.tests.test_emulator import build

SPI0, QSPI, XDMAC, PIOD = 0x40008000, 0x4007C000, 0x40078000, 0x400E1400
CR, MR, RDR, TDR, SR, IER, IMR, CSR0 = 0x00, 0x04, 0x08, 0x0C, 0x10, 0x14, 0x1C, 0x30
RDRF, TDRE, OVRES, NSSR, TXEMPTY, UNDES = 1, 2, 8, 0x100, 0x200, 0x400


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class SPITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def idle(self, role, **kw):
        a = Asm(BASE + 0x100)
        a.label('x'); a.b('x')
        d = self.tmp / role / str(len(list(self.tmp.iterdir())))
        d.mkdir(parents=True)
        path, manifest, _ = build(role, a, d, code_offset=0x100)
        return Machine(load(path, manifest), 'h3', **kw)

    @staticmethod
    def w(m, addr, value):
        m.bus.write(addr, 4, value)

    @staticmethod
    def r(m, addr):
        return m.bus.read(addr, 4)

    def pair(self, scbr=2):
        master, slave = self.idle('master'), self.idle('slave', slave_instance='A')
        self.w(slave, SPI0 + MR, 0)                                   # slave mode
        self.w(slave, SPI0 + CSR0, 0x80)                              # 16-bit frames
        self.w(slave, SPI0 + CR, 1)
        self.w(master, SPI0 + MR, 0x11)                               # master, MODFDIS, PCS 0 selected
        self.w(master, SPI0 + CSR0, 0x80 | scbr << 8)
        self.w(master, SPI0 + CR, 1)
        link = SPILink('test', master.spis['SPI0'], slave.spis['SPI0'])
        return master, slave, link

    # Slave transmit and shift registers ------------------------------------------------------------
    def test_slave_underrun_then_loaded_word_on_next_frame(self):
        master, slave, link = self.pair()
        self.w(master, SPI0 + TDR, 0x5555)
        master.run(100)
        self.assertEqual(self.r(master, SPI0 + RDR), 0, 'slave shift register resets to 0: zeros shifted out')
        sr = self.r(slave, SPI0 + SR)
        self.assertTrue(sr & UNDES, 'frame started with nothing loaded')
        self.assertTrue(sr & NSSR)
        self.assertEqual(self.r(slave, SPI0 + RDR), 0x5555)
        self.assertFalse(self.r(slave, SPI0 + SR) & (UNDES | NSSR), 'UNDES and NSSR clear on read')

        self.w(slave, SPI0 + TDR, 0xFFF1)                             # what the slave ISR does on 0x5555
        sr = self.r(slave, SPI0 + SR)
        self.assertTrue(sr & TDRE, 'first write moves straight to the shift register')
        self.assertFalse(sr & TXEMPTY, 'but the word is still waiting to be clocked out')
        self.assertEqual(link.log[-1][2], 0, 'loading TDR transferred nothing by itself')
        self.assertEqual(len(link.log), 1)

        link.capture = []
        self.w(master, SPI0 + TDR, 0x5555)
        master.run(100)
        self.assertEqual(self.r(master, SPI0 + RDR), 0xFFF1)
        self.assertEqual(link.capture, [0xFFF1], 'capture records what the slave sent')
        self.assertFalse(self.r(slave, SPI0 + SR) & UNDES)

    def test_slave_second_write_waits_in_tdr(self):
        master, slave, _ = self.pair()
        self.w(slave, SPI0 + TDR, 0x1111)
        self.w(slave, SPI0 + TDR, 0x2222)
        self.assertFalse(self.r(slave, SPI0 + SR) & TDRE, 'shift register busy: second word waits in TDR')
        self.w(master, SPI0 + TDR, 0xA)
        master.run(100)
        self.assertEqual(self.r(master, SPI0 + RDR), 0x1111)
        self.assertTrue(self.r(slave, SPI0 + SR) & TDRE, 'TDR word moved into the shift register')
        self.w(master, SPI0 + TDR, 0xB)
        master.run(100)
        self.assertEqual(self.r(master, SPI0 + RDR), 0x2222)

    def test_unread_receive_register_overrun(self):
        master, slave, _ = self.pair()
        self.w(master, SPI0 + TDR, 1)
        master.run(100)
        self.w(master, SPI0 + TDR, 2)
        master.run(100)
        self.assertTrue(self.r(slave, SPI0 + SR) & OVRES)
        self.assertFalse(self.r(slave, SPI0 + SR) & OVRES, 'OVRES clears on SR read')
        self.assertEqual(self.r(slave, SPI0 + RDR), 2, 'newest word kept')

    def test_master_frame_timing_and_queueing(self):
        master, slave, link = self.pair(scbr=3)
        t0 = master.cpu.count
        self.w(master, SPI0 + TDR, 0x10)
        self.assertTrue(self.r(master, SPI0 + SR) & TDRE, 'idle shift register takes the word at once')
        self.w(master, SPI0 + TDR, 0x20)
        sr = self.r(master, SPI0 + SR)
        self.assertFalse(sr & TDRE)
        self.assertFalse(sr & TXEMPTY)
        master.run(16 * 3 - 2)
        self.assertEqual(len(link.log), 0, 'first frame lasts 16 bits x SCBR 3 clocks')
        master.run(4)
        self.assertEqual(len(link.log), 1)
        self.assertEqual(link.log[0][0] - t0, 48)
        master.run(60)
        self.assertEqual([f[1] for f in link.log], [0x10, 0x20])
        self.assertTrue(self.r(master, SPI0 + SR) & TXEMPTY)

    def test_master_wdrbt_holds_transfer_until_rdr_read(self):
        master, slave, link = self.pair()
        self.w(master, SPI0 + MR, 0x31)                               # + WDRBT
        self.w(master, SPI0 + TDR, 1)
        self.w(master, SPI0 + TDR, 2)
        master.run(200)
        self.assertEqual(len(link.log), 1, 'second frame waits while RDRF is set')
        self.r(master, SPI0 + RDR)
        master.run(200)
        self.assertEqual(len(link.log), 2)
        self.assertFalse(self.r(master, SPI0 + SR) & OVRES)

    def test_unlinked_master_rdr_is_board_knowledge(self):
        strict = self.idle('master')
        self.w(strict, SPI0 + MR, 0x11); self.w(strict, SPI0 + CSR0, 0x100); self.w(strict, SPI0 + CR, 1)
        self.w(strict, SPI0 + TDR, 0x42)
        strict.run(50)
        with self.assertRaises(Exception):
            self.r(strict, SPI0 + RDR)
        assumed = self.idle('master', board='assumed')
        self.w(assumed, SPI0 + MR, 0x11); self.w(assumed, SPI0 + CSR0, 0x100); self.w(assumed, SPI0 + CR, 1)
        self.w(assumed, SPI0 + TDR, 0x42)
        assumed.run(50)
        self.assertEqual(self.r(assumed, SPI0 + RDR), 0xFF)
        self.assertEqual(assumed.board.used['MISO_IDLE_HIGH'], 1)

    # QSPI in SPI mode ------------------------------------------------------------------------------
    def qspi_pair(self):
        master, slave = self.idle('master'), self.idle('slave', slave_instance='B')
        self.w(slave, SPI0 + MR, 0); self.w(slave, SPI0 + CSR0, 0x80); self.w(slave, SPI0 + CR, 1)
        self.w(master, QSPI + MR, 0x804)                              # SPI mode, WDRBT, NBBITS 8 (16-bit)
        self.w(master, QSPI + 0x20, 1 << 8)                          # SCR: SCBR 1 -> QSCK = MCK / 2
        self.w(master, QSPI + CR, 1)
        return master, slave, SPILink('qspi', master.spis['QSPI'], slave.spis['SPI0'])

    def test_qspi_spi_mode_full_duplex_and_wdrbt_ignored(self):
        master, slave, link = self.qspi_pair()
        self.assertEqual(master.spis['QSPI'].bits(), 16)
        self.w(slave, SPI0 + TDR, 0xFFF1)
        self.w(master, QSPI + TDR, 0x5555)
        self.w(master, QSPI + TDR, 0x5555)
        master.run(30)
        self.assertEqual(len(link.log), 0, '16 bits x 2 clocks = 32')
        master.run(40)
        self.assertEqual(len(link.log), 2, 'datasheet: WDRBT is ignored in SPI mode, so both frames run')
        sr = self.r(master, QSPI + SR)
        self.assertTrue(sr & 8, 'OVRES: RDR loaded twice')
        self.assertEqual(link.log[0][2], 0xFFF1)
        self.assertEqual(self.r(slave, SPI0 + RDR), 0x5555)

    def test_qspi_wdrbt_comparison_switch(self):
        master, slave, link = self.qspi_pair()
        master.spis['QSPI'].honour_qspi_wdrbt = True                  # generic register description, for comparison
        self.w(master, QSPI + TDR, 1)
        self.w(master, QSPI + TDR, 2)
        master.run(200)
        self.assertEqual(len(link.log), 1)
        self.r(master, QSPI + RDR)
        master.run(200)
        self.assertEqual(len(link.log), 2)

    # XDMAC driven by SPI requests ------------------------------------------------------------------
    def test_xdmac_spi_transmit_paced_by_tdre(self):
        master, slave, link = self.pair(scbr=1)
        src = 0x20401000
        master.cpu.uc.mem_write(src, struct.pack('<4H', 0xA1, 0xA2, 0xA3, 0xA4))
        ch = XDMAC + 0x50
        self.w(master, ch + 0x10, src)                                # CSA
        self.w(master, ch + 0x14, SPI0 + TDR)                         # CDA
        self.w(master, ch + 0x20, 4)                                  # CUBC: 4 halfwords
        self.w(master, ch + 0x28, 1 | 1 << 4 | 1 << 11 | 1 << 16 | 1 << 24)   # periph, to periph, 16-bit, SAM incr, SPI0 TX
        self.w(master, XDMAC + 0x1C, 1)                               # GE channel 0
        c = master.xdmac.ch[0]
        self.assertEqual(c.bytes, 4, 'two halfwords left memory: shift register and TDR')
        self.assertTrue(c.enabled)
        master.run(20)
        self.assertEqual([f[1] for f in link.log], [0xA1])
        master.run(60)
        self.assertEqual([f[1] for f in link.log], [0xA1, 0xA2, 0xA3, 0xA4])
        self.assertFalse(c.enabled, 'block done after the last request')
        self.assertTrue(c.cis & 1)

    def test_xdmac_suspend_and_resume(self):
        master, slave, link = self.pair(scbr=1)
        src = 0x20401000
        master.cpu.uc.mem_write(src, struct.pack('<2H', 0xC1, 0xC2))
        ch = XDMAC + 0x50
        self.w(master, XDMAC + 0x30, 1)                               # GRWS: suspend channel 0
        self.w(master, ch + 0x10, src); self.w(master, ch + 0x14, SPI0 + TDR); self.w(master, ch + 0x20, 2)
        self.w(master, ch + 0x28, 1 | 1 << 4 | 1 << 11 | 1 << 16 | 1 << 24)
        self.w(master, XDMAC + 0x1C, 1)
        master.run(200)
        self.assertEqual(master.xdmac.ch[0].bytes, 0, 'suspended: no data moves')
        self.assertEqual(self.r(master, XDMAC + 0x28) & 1, 1)
        self.w(master, XDMAC + 0x34, 1)                               # GRWR: resume
        master.run(200)
        self.assertEqual([f[1] for f in link.log], [0xC1, 0xC2])

    def test_xdmac_slave_transmit_waits_for_master_clocks(self):
        master, slave, link = self.pair(scbr=1)
        src = 0x20401000
        slave.cpu.uc.mem_write(src, struct.pack('<3H', 0xB1, 0xB2, 0xB3))
        ch = XDMAC + 0x50
        self.w(slave, ch + 0x10, src); self.w(slave, ch + 0x14, SPI0 + TDR); self.w(slave, ch + 0x20, 3)
        self.w(slave, ch + 0x28, 1 | 1 << 4 | 1 << 11 | 1 << 16 | 1 << 24)
        self.w(slave, XDMAC + 0x1C, 1)
        slave.run(1000)
        self.assertEqual(slave.xdmac.ch[0].bytes, 4, 'shift register and TDR loaded; nothing clocked yet')
        for _ in range(3):
            self.w(master, SPI0 + TDR, 0)
            master.run(40)
            self.r(master, SPI0 + RDR)
        self.assertEqual([f[2] for f in link.log], [0xB1, 0xB2, 0xB3])
        self.assertFalse(slave.xdmac.ch[0].enabled)


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class PIOEdgeTests(unittest.TestCase):
    """PIO_ISR flags and the PIO interrupt line, with explicitly labelled synthetic pin levels."""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        a = Asm(BASE + 0x100)
        a.label('x'); a.b('x')
        path, manifest, _ = build('slave', a, pathlib.Path(self._tmp.name), code_offset=0x100)
        self.m = Machine(load(path, manifest), 'h3', slave_instance='A')
        self.m.bus.write(0x400E0610, 4, 1 << 16)                      # PMC_PCER0: PIOD clock (PID 16)
        self.d = self.m.pio[3]

    def tearDown(self):
        self._tmp.cleanup()

    def w(self, off, v):
        self.m.bus.write(PIOD + off, 4, v)

    def isr(self):
        return self.m.bus.read(PIOD + 0x4C, 4)

    def test_any_edge_default_and_read_to_clear(self):
        self.d.set_input(10, 0, 'synthetic PD10 low')
        self.assertEqual(self.isr(), 0, 'first known level is not an edge')
        self.d.set_input(10, 1, 'synthetic PD10 rising')
        self.assertEqual(self.isr(), 1 << 10)
        self.assertEqual(self.isr(), 0, 'reading ISR cleared it')
        self.d.set_input(10, 0, 'synthetic PD10 falling')
        self.assertEqual(self.isr(), 1 << 10, 'any edge by default')

    def test_rising_edge_only_and_interrupt_line(self):
        self.w(0xB0, 1 << 10)                                         # AIMER
        self.w(0xC0, 1 << 10)                                         # ESR: edge
        self.w(0xD4, 1 << 10)                                         # REHLSR: rising
        self.w(0x40, 1 << 10)                                         # IER
        self.d.set_input(10, 1, 'synthetic PD10 high')
        self.d.set_input(10, 0, 'synthetic PD10 falling')
        self.assertFalse(self.m.exceptions.lines[16], 'falling edge ignored')
        self.d.set_input(10, 1, 'synthetic PD10 rising')
        self.assertTrue(self.m.exceptions.lines[16], 'PIOD line (PID 16) asserted')
        self.isr()
        self.assertFalse(self.m.exceptions.lines[16])
        self.assertTrue(self.d.events[-1][4])

    def test_level_persists_after_read(self):
        self.w(0xB0, 1 << 1); self.w(0xC4, 1 << 1); self.w(0xD0, 1 << 1)   # low level on PD1
        self.d.set_input(1, 0, 'synthetic low level')
        self.assertEqual(self.isr(), 2)
        self.assertEqual(self.isr(), 2, 'level still present: flagged again')
        self.d.set_input(1, 1, 'synthetic release')
        self.isr()
        self.assertEqual(self.isr(), 0)

    def test_output_changes_are_seen_and_clock_gates_detection(self):
        self.w(0x00, 1 << 9); self.w(0x10, 1 << 9)                    # PD9 PIO output
        self.w(0x34, 1 << 9)                                          # CODR
        self.isr()
        self.w(0x30, 1 << 9)                                          # SODR: rising pad
        self.assertEqual(self.isr(), 1 << 9)
        self.m.bus.write(0x400E0614, 4, 1 << 16)                      # PMC_PCDR0: PIOD clock off
        self.w(0x34, 1 << 9)
        self.assertEqual(self.isr(), 0, 'no change detection without the PIO clock')

    def test_driven_output_changes_reach_listeners(self):
        seen = []
        self.d.output_listeners.append(lambda pin, level: seen.append((pin, level)))
        self.w(0x00, 1 << 10); self.w(0x10, 1 << 10)                  # PD10 PIO output (as on the master)
        self.w(0x30, 1 << 10); self.w(0x30, 1 << 10); self.w(0x34, 1 << 10)
        self.assertEqual(seen, [(10, 0), (10, 1), (10, 0)], 'reset latch 0 when it starts driving, then each change once')
        self.d.set_input(11, 1)                                       # an input change is not an output
        self.assertEqual(len(seen), 3)


if __name__ == '__main__':
    unittest.main()
