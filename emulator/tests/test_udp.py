"""USB device port with no host (USB_NO_HOST)."""
from __future__ import annotations

import unittest

from emulator.tests.test_emulator import HAVE_UNICORN

if HAVE_UNICORN:
    from emulator.peripherals.udp import UDP
    from emulator import board as boards


class _M:
    def __init__(self):
        self.board = boards.make('assumed', 'panel')

        class B:
            pc = 0
        self.bus = B()


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class UDPTests(unittest.TestCase):
    def test_no_host_no_events(self):
        u = UDP(_M())
        u.write(0x74, 4, 0x200)                  # pull-up on
        u.write(0x10, 4, 0x1F00)                 # enable bus interrupts
        self.assertEqual(u.read(0x1C, 4), 0)
        self.assertEqual(u.read(0x18, 4), 0x1F00)
        u.write(0x30, 4, 0x8000 | 0x47)          # EPEDS + status bits written
        self.assertEqual(u.read(0x30, 4) & 0x4F, 0)
        with self.assertRaises(Exception):
            u.read(0x50, 4)
        self.assertTrue(u.describe()['pull_up_on'])


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class UARTTimingTests(unittest.TestCase):
    def test_transmitter_paces_characters(self):
        import pathlib, tempfile
        from emulator.image import load
        from emulator.machine import Machine
        from emulator.tests.synthetic import BASE, Asm
        from emulator.tests.test_emulator import build
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.label('x'); a.b('x')
            path, manifest, _ = build('panel', a, pathlib.Path(tmp), code_offset=0x100)
            m = Machine(load(path, manifest), 'h3')
            U = 0x40060600                                       # panel UART1
            w = lambda off, v: m.bus.write(U + off, 4, v)
            sr = lambda: m.bus.read(U + 0x14, 4)
            w(0x04, 0x800)                                       # MR: no parity -> 10 bits per character
            w(0x20, 1)                                           # BRGR CD 1: baud = MCK / 16
            w(0x00, 0x40)                                        # TXEN
            char = m.uarts['UART1']._char_cycles()
            self.assertEqual(char, 160, '10 bits x 16 MCK periods (core clock = MCK on the SAM4E)')
            w(0x1C, 0x41)
            self.assertTrue(sr() & 2 and not sr() & 0x200, 'shift register busy, THR free')
            w(0x1C, 0x42)
            self.assertFalse(sr() & 2, 'THR full')
            m.run(char - 2)
            self.assertEqual(bytes(m.uarts['UART1'].tx), b'')
            m.run(4)
            self.assertEqual(bytes(m.uarts['UART1'].tx), b'A')
            self.assertTrue(sr() & 2)
            m.run(char)
            self.assertEqual(bytes(m.uarts['UART1'].tx), b'AB')
            self.assertTrue(sr() & 0x200, 'TXEMPTY')
