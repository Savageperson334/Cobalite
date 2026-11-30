"""Panel controls: tables read from the stock firmware's RAM, inputs supplied as labelled experiments."""
from __future__ import annotations

import os
import pathlib
import unittest

from emulator.tests.test_emulator import HAVE_UNICORN, ROOT, STOCK

if HAVE_UNICORN:
    from emulator.image import load_manifest
    from emulator.panel_controls import ControlError, PanelControls
    from emulator.peripherals import Fixture
    from emulator.system import System

NVM = pathlib.Path(os.environ.get('COBALITE_NVM', ROOT / 'cobalt_work' / 'nvm-factory'))


def packets(link, start):
    data = b''.join(d for _, src, d in link.log[start:] if src == 'panel')
    out = []
    for frame in data.split(b'\x00'):
        dec, i = bytearray(), 0
        while i < len(frame):
            c = frame[i]
            dec += frame[i + 1:i + c]
            i += c
            if c < 0xFF and i < len(frame):
                dec.append(0)
        out += [bytes(dec[k:k + 4]) for k in range(0, len(dec), 4)]
    return out


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class PanelControlTests(unittest.TestCase):
    def setUp(self):
        missing = [e['file'] for e in load_manifest().values() if not (STOCK / e['file']).exists()]
        if missing:
            self.skipTest('stock firmware not present (never committed): ' + ', '.join(missing))

    def test_tables_are_refused_before_the_firmware_fills_them(self):
        with self.assertRaises(ControlError):
            PanelControls(System(STOCK))

    @unittest.skipUnless(os.environ.get('COBALITE_STOCK_TESTS') == 'system' and (NVM / 'nvm.json').is_file(),
                         'set COBALITE_STOCK_TESTS=system and keep a saved factory state in cobalt_work/nvm-factory '
                         '(or COBALITE_NVM); about 4 minutes')
    def test_controls_reach_the_master(self):
        s = System(STOCK, signature=Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'))
        s.load_nvm(NVM)
        console = lambda: bytes(s.m['master'].uarts['USART0'].tx)
        while b'WholeSynthIsReady' not in console() and s.stopped is None and s.time_us < 6e6:
            s.run(50)
        s.run(150)
        self.assertIsNone(s.stopped)
        c = PanelControls(s)
        self.assertEqual(len(c.encoders), 26)
        self.assertEqual(c.encoders[0], ('PA25', 'PC5'))
        self.assertEqual(c.encoders[27], ('PD16', 'PA4'))
        self.assertEqual(len(c.button_bits), 20)
        link = s.links[0]

        start = len(link.log)
        c.turn(0, 2)
        s.run(30)
        sent = packets(link, start)
        self.assertTrue(sent and all(p[:3] == bytes.fromhex('0bb024') for p in sent), sent)   # LFO rate, rising
        values = [p[3] for p in sent]
        self.assertEqual(values, sorted(values))
        self.assertGreater(values[-1], values[0])

        start = len(link.log)
        c.turn(0, -2)
        s.run(30)
        values = [p[3] for p in packets(link, start)]
        self.assertEqual(values, sorted(values, reverse=True))

        start = len(link.log)
        c.press(21)
        s.run(60)
        self.assertEqual(packets(link, start), [bytes.fromhex('0ffa0000')])                    # MIDI Start

        start = len(link.log)
        c.pedal_switch(True)
        s.run(60)
        c.pedal_switch(False)
        s.run(60)
        self.assertEqual(packets(link, start), [bytes.fromhex('0bb0407f'), bytes.fromhex('0bb04000')])
        self.assertIsNone(s.stopped)
        labels = [e[3] for e in c.pio['A'].events]
        self.assertTrue(all(l.startswith('PANEL CONTROL EXPERIMENT') for l in labels))


if __name__ == '__main__':
    unittest.main()
