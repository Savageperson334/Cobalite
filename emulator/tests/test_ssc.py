"""Synthetic tests for the SSC model, its XDMAC requests and the assumed codec clock link."""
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

SSC, XDMAC, PMC = 0x40004000, 0x40078000, 0x400E0600


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class SSCTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        a = Asm(BASE + 0x100)
        a.label('x'); a.b('x')
        self.path, self.manifest, _ = build('master', a, pathlib.Path(self._tmp.name), code_offset=0x100)

    def tearDown(self):
        self._tmp.cleanup()

    def w(self, m, a, v):
        m.bus.write(a, 4, v)

    def machine(self, board):
        m = Machine(load(self.path, self.manifest), 'h3', board=board)
        self.w(m, PMC + 0x1C, 1 << 16)                     # UTMI PLL on
        self.w(m, PMC + 0x48, 0x283)                       # PCK2 = UPLL / 41, as the master firmware sets it
        self.w(m, PMC + 0x00, 1 << 10)                     # PCK2 enable
        if m.codec is not None:                            # the master's codec values (written over I2C in the firmware)
            m.codec.reg.update({0x0030: 0x47FF, 0x0032: 0x865C, 0x0004: 0x000B, 0x0006: 0x0083})
        self.w(m, SSC + 0x10, 0x1F000722)                  # RCMR: RK pin, start on any RF edge
        self.w(m, SSC + 0x14, 0x9F)                        # RFMR: 32-bit, MSB first
        self.w(m, SSC + 0x18, 0x1F000101)                  # TCMR: receive clock, receive start
        self.w(m, SSC + 0x1C, 0x9F)                        # TFMR
        return m

    def dma_tx(self, m, words):
        src = 0x20401000
        m.cpu.uc.mem_write(src, struct.pack(f'<{len(words)}I', *words))
        ch = XDMAC + 0x50
        self.w(m, ch + 0x10, src); self.w(m, ch + 0x14, SSC + 0x24); self.w(m, ch + 0x20, len(words))
        self.w(m, ch + 0x28, 1 | 1 << 4 | 2 << 11 | 1 << 14 | 1 << 16 | 32 << 24)   # word, SAM incr, SSC TX
        self.w(m, XDMAC + 0x1C, 1)
        return m.xdmac.ch[0]

    def test_no_board_link_no_clock(self):
        m = self.machine('strict')
        c = self.dma_tx(m, [1, 2, 3, 4])
        self.w(m, SSC, 0x101)                              # RXEN | TXEN
        m.run(100_000)
        self.assertEqual(m.ssc.tx_count, 0)
        self.assertEqual(c.bytes, 4, 'THR loaded once; the shift register never runs')
        self.assertIn('no bit clock', m.ssc.describe()['waiting'])

    def test_codec_clocked_words_and_dma_pacing(self):
        m = self.machine('assumed')
        wps = m.ssc.words_per_second()
        self.assertAlmostEqual(wps, 2 * 48003.8, delta=2, msg='two 32-bit words per LRCLK period')
        period = m.ssc._core_hz() / wps
        c = self.dma_tx(m, [0x11, 0x22, 0x33, 0x44])
        self.w(m, SSC, 0x101)
        m.run(int(period * 2.5))
        self.assertEqual(m.ssc.tx_count, 2)
        self.assertTrue(c.enabled)
        m.run(int(period * 3))
        self.assertEqual(m.ssc.tx_log[:4], [0x11, 0x22, 0x33, 0x44])
        self.assertFalse(c.enabled)
        self.assertTrue(c.cis & 1, 'end of block')
        self.assertEqual(m.ssc.rx_count, m.ssc.tx_count)
        self.assertTrue(m.board.used['CODEC_I2S_SSC'])

    def test_receive_overrun_and_unmodelled_clock_source(self):
        m = self.machine('assumed')
        self.w(m, SSC, 0x1)
        m.run(int(m.ssc._core_hz() / m.ssc.words_per_second() * 2.5))
        sr = m.bus.read(SSC + 0x40, 4)
        self.assertTrue(sr & 0x10 and sr & 0x20, 'RXRDY and OVRUN')
        self.assertFalse(m.bus.read(SSC + 0x40, 4) & 0x20, 'OVRUN clears on SR read')
        m.bus.write(SSC + 0x10, 4, 0x1F000720)             # CKS = divided MCK
        with self.assertRaises(Exception):
            self.w(m, SSC, 0x1)


if __name__ == '__main__':
    unittest.main()
