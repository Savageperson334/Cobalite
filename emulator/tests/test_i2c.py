"""Synthetic tests for the TWIHS master model and the assumed SGTL5000 codec model."""
from __future__ import annotations

import pathlib
import tempfile
import unittest

from emulator.tests.test_emulator import HAVE_UNICORN
from emulator.tests.synthetic import BASE, Asm

if HAVE_UNICORN:
    from emulator.image import load
    from emulator.machine import Machine
    from emulator.tests.test_emulator import build

TW = 0x40018000
CR, MMR, IADR, SR, RHR, THR = 0x00, 0x04, 0x0C, 0x20, 0x30, 0x34
TXCOMP, RXRDY, TXRDY = 1, 2, 4


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class TWIHSCodecTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        a = Asm(BASE + 0x100)
        a.label('x'); a.b('x')
        self.path, self.manifest, _ = build('master', a, pathlib.Path(self._tmp.name), code_offset=0x100)

    def tearDown(self):
        self._tmp.cleanup()

    def machine(self, board):
        m = Machine(load(self.path, self.manifest), 'h3', board=board)
        m.bus.write(TW + CR, 4, 0x4)                       # MSEN
        return m

    def w(self, m, off, v):
        m.bus.write(TW + off, 4, v)

    def r(self, m, off):
        return m.bus.read(TW + off, 4)

    def codec_write(self, m, reg, value):
        """The firmware's sequence (0x411050 via ASF twihs_master_write)."""
        self.w(m, MMR, 0x0A << 16 | 2 << 8)
        self.w(m, IADR, reg)
        for b in (value >> 8, value & 0xFF):
            self.assertTrue(self.r(m, SR) & TXRDY)
            self.w(m, THR, b)
        self.w(m, CR, 2)                                   # STOP
        self.assertTrue(self.r(m, SR) & TXCOMP)

    def codec_read(self, m, reg):
        self.w(m, MMR, 0x0A << 16 | 1 << 12 | 2 << 8)
        self.w(m, IADR, reg)
        self.w(m, CR, 1)                                   # START
        out = []
        for left in (2, 1):
            if left == 1:
                self.w(m, CR, 2)                           # STOP before the last byte
            self.assertTrue(self.r(m, SR) & RXRDY)
            out.append(self.r(m, RHR))
        self.assertTrue(self.r(m, SR) & TXCOMP)
        return out[0] << 8 | out[1]

    def test_strict_board_has_no_devices(self):
        m = self.machine('strict')
        self.w(m, MMR, 0x0A << 16 | 2 << 8)
        with self.assertRaises(Exception):
            self.w(m, THR, 0)

    def test_codec_id_reset_values_and_write_back(self):
        m = self.machine('assumed')
        self.assertEqual(self.codec_read(m, 0x0000) >> 8, 0xA0, 'PARTID')
        self.assertEqual(self.codec_read(m, 0x0034), 0x0000, 'CLK_TOP_CTRL reset value')
        self.codec_write(m, 0x0034, 0x0008)
        self.assertEqual(self.codec_read(m, 0x0034), 0x0008)
        self.assertEqual(self.codec_read(m, 0x0036) & 0x10, 0, 'PLL not powered: not locked')
        self.codec_write(m, 0x0030, 0x47FF)                # ANA_POWER as the firmware writes it
        self.assertEqual(self.codec_read(m, 0x0036) & 0x10, 0x10)
        self.assertEqual(m.board.used['CODEC_SGTL5000'], 5)

    def test_unsourced_register_read_stops(self):
        m = self.machine('assumed')
        with self.assertRaises(Exception):
            self.codec_read(m, 0x0026)                     # LINREG_CTRL: no documented reset value
        m = self.machine('assumed')
        self.codec_write(m, 0x0026, 0x006C)
        self.assertEqual(self.codec_read(m, 0x0026), 0x006C)

    def test_codec_clocks_from_firmware_values(self):
        m = self.machine('assumed')
        for reg, v in ((0x0032, 0x865C), (0x0004, 0x000B), (0x0006, 0x0083)):
            self.codec_write(m, reg, v)
        m.codec.mclk_source = lambda: 480e6 / 41           # master PCK2 as configured by the firmware
        c = m.codec.clocks()
        self.assertTrue(c['i2s_master'])
        self.assertEqual(c['sclk_per_frame'], 64)
        self.assertAlmostEqual(c['pll_output_hz'] / 1e6, 196.623, places=2)
        self.assertAlmostEqual(c['fs_actual_hz'], 48004, delta=1)


    # EEPROM (assumed blank 24CM01 type) ---------------------------------------------------------------
    def ee_write(self, m, addr, data):
        self.w(m, MMR, (0x50 | addr >> 16 & 1) << 16 | 2 << 8)
        self.w(m, IADR, addr & 0xFFFF)
        for b in data:
            self.w(m, THR, b)
        self.w(m, CR, 2)

    def ee_read(self, m, addr, n):
        self.w(m, MMR, (0x50 | addr >> 16 & 1) << 16 | 1 << 12 | 2 << 8)
        self.w(m, IADR, addr & 0xFFFF)
        self.w(m, CR, 1 | (2 if n == 1 else 0))
        out = []
        for k in range(n):
            if k == n - 1 and n > 1:
                self.w(m, CR, 2)
            out.append(self.r(m, RHR))
        self.assertTrue(self.r(m, SR) & TXCOMP)
        return bytes(out)

    def test_eeprom_blank_flag_page_write_and_wrap(self):
        m = self.machine('assumed')
        self.assertEqual(self.ee_read(m, 0x1FFFF, 1), b'\xff', 'blank: the first-boot flag is not set')
        self.ee_write(m, 0x1FFFF, b'\x01')
        self.assertEqual(self.ee_read(m, 0x1FFFF, 1), b'\x01')
        self.ee_write(m, 0x00FE, b'abcd')                  # crosses the 256-byte page end: wraps to 0x0000
        self.assertEqual(self.ee_read(m, 0x00FE, 2), b'ab')
        self.assertEqual(self.ee_read(m, 0x0000, 2), b'cd')
        self.assertEqual(self.ee_read(m, 0x1FFFF, 2), b'\x01c', 'sequential read wraps at the end of the array')
        self.assertEqual(m.eeprom.describe()['flag_0x1ffff'], 1)


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class FlashDataTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        a = Asm(BASE + 0x100)
        a.label('x'); a.b('x')
        self.path, self.manifest, _ = build('master', a, pathlib.Path(self._tmp.name), code_offset=0x100)

    def tearDown(self):
        self._tmp.cleanup()

    def fcr(self, m, cmd, arg):
        m.bus.write(0x400E0C04, 4, 0x5A << 24 | arg << 8 | cmd)

    def test_erase_program_and_image_protection(self):
        m = Machine(load(self.path, self.manifest), 'h3', board='assumed')
        page = (0x49C000 - 0x400000) // 512                       # 1248, as the master's factory init uses
        uc = m.cpu.uc
        self.assertEqual(bytes(uc.mem_read(0x49C000, 4)), b'\xff' * 4, 'starts erased (FLASH_DATA_BLANK)')
        uc.mem_write(0x49C000, b'\x12\x34\x56\x78')                # fills the page latch, not flash
        self.assertEqual(bytes(uc.mem_read(0x49C000, 4)), b'\xff' * 4)
        self.fcr(m, 0x01, page)                                   # WP
        self.assertEqual(bytes(uc.mem_read(0x49C000, 4)), b'\x12\x34\x56\x78')
        uc.mem_write(0x49C000, b'\xff\x00\xff\xff')
        self.fcr(m, 0x01, page)                                   # WP again: bits only clear
        self.assertEqual(bytes(uc.mem_read(0x49C000, 4)), b'\x12\x00\x56\x78')
        self.fcr(m, 0x07, page | 2)                               # EPA: 16 pages
        self.assertEqual(bytes(uc.mem_read(0x49C000, 4)), b'\xff' * 4)
        self.assertTrue(m.bus.read(0x400E0C08, 4) & 1, 'FRDY')
        with self.assertRaises(Exception):
            self.fcr(m, 0x07, (0x410000 - 0x400000) // 512 | 2)    # would erase the firmware image

    def test_strict_board_traps_programming(self):
        m = Machine(load(self.path, self.manifest), 'h3')
        with self.assertRaises(Exception):
            m.bus.write(0x400E0C04, 4, 0x5A << 24 | 1248 << 8 | 0x01)

    def test_bootloader_reads_stop_unless_an_experiment_supplies_bytes(self):
        for board in ('strict', 'assumed'):
            m = Machine(load(self.path, self.manifest), 'h3', board=board)
            with self.assertRaises(Exception):
                m.bus.read(0xC8, 2)                               # the absent bootloader's vector table
            self.assertIsNone(m.boot.experiment_bytes, 'no board profile supplies bootloader bytes')
        m.boot.experiment_bytes = bytes(range(256))               # labelled experiment only
        self.assertEqual(m.bus.read(0xC8, 2), 0xC9C8)
        self.assertEqual(m.boot.experiment_reads, 1)
        self.assertEqual(m.boot.describe()['SYNTHETIC_bootloader_reads'], 1)
        with self.assertRaises(Exception):
            m.bus.read(0x200, 2)                                  # beyond the supplied bytes: still unknown
