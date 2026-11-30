"""Emulator tests. Synthetic fixtures run anywhere; the real-image differential runs only when the owner's
stock files are present in stock/ and is skipped (with a message) otherwise.

    python -m unittest discover -s emulator/tests -t .
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import tempfile
import unittest

try:
    import unicorn  # noqa: F401
    HAVE_UNICORN = True
except ImportError:
    HAVE_UNICORN = False

from emulator.image import ROOT, ImageError, load, load_manifest
from emulator.tests.synthetic import BASE, Asm, container, image, manifest_for

if HAVE_UNICORN:
    from emulator.machine import Machine
    from emulator.peripherals import Fixture

CODE = BASE + 0x40
STOCK = ROOT / 'stock'


def build(role, asm: Asm, tmp: pathlib.Path, vectors=None, code_offset=0x40, **kw):
    code = asm.assemble()
    img = image(role, code, vectors={k: asm.labels[v] for k, v in (vectors or {}).items()}, code_offset=code_offset)
    raw = container(role, img, **kw)
    path = tmp / f'{role}.syx'
    path.write_bytes(raw)
    return path, manifest_for(role, raw, img), img


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed: pip install -r emulator/requirements.txt')
class EmulatorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def machine(self, asm, role='panel', mode='h3', vectors=None, code_offset=0x40, **kw):
        path, manifest, _ = build(role, asm, self.tmp, vectors=vectors, code_offset=code_offset)
        return Machine(load(path, manifest), mode, **kw)

    # Image loading ---------------------------------------------------------------------------------
    def test_load_requires_manifest_match(self):
        a = Asm(CODE); a.label('x'); a.b('x')
        path, manifest, img = build('panel', a, self.tmp)
        im = load(path, manifest)
        self.assertEqual(im.data, img)
        self.assertEqual(im.reset, CODE | 1)
        bad = json.loads(json.dumps(manifest))
        bad['panel']['image_sha256'] = '0' * 64
        with self.assertRaisesRegex(ImageError, 'image_sha256 does not match'):
            load(path, bad)
        with self.assertRaisesRegex(ImageError, 'no pinned manifest entry'):
            load(path, {})
        with self.assertRaisesRegex(ImageError, 'expected master'):
            load(path, manifest, role='master')

    def test_load_rejects_malformed_input(self):
        a = Asm(CODE); a.label('x'); a.b('x')
        path, manifest, _ = build('panel', a, self.tmp)
        raw = path.read_bytes()
        cases = {'truncated': raw[:-20], 'trailing': raw + b'\x00', 'checksum': raw[:100] + bytes([raw[100] ^ 1]) + raw[101:]}
        for name, data in cases.items():
            p = self.tmp / f'{name}.syx'
            p.write_bytes(data)
            with self.assertRaises(ImageError, msg=name):
                load(p, manifest)
        p = self.tmp / 'padding.syx'
        p.write_bytes(container('panel', image('panel', a.assemble()), padding=1))
        with self.assertRaises(ImageError):
            load(p, manifest)

    def test_pinned_manifest_is_the_default(self):
        self.assertEqual(set(load_manifest()), {'panel', 'master', 'slave'})
        a = Asm(CODE); a.label('x'); a.b('x')
        path, _, _ = build('panel', a, self.tmp)
        with self.assertRaisesRegex(ImageError, 'refusing to run an unknown image'):
            load(path)

    # CPU backend -----------------------------------------------------------------------------------
    def program(self):
        a = Asm(CODE)
        a.movs(0, 5); a.movs(1, 3); a.subs(2, 0, 1)
        a.ldr_const(3, 0x20000100); a.str(2, 3); a.ldr(4, 3)
        a.cmp(4, 2); a.bne('fail'); a.movs(5, 1)
        a.label('loop'); a.b('loop')
        a.label('fail'); a.movs(5, 0xEE); a.b('fail')
        return a

    def test_executes_branches_flags_and_memory(self):
        m = self.machine(self.program())
        r = m.run(50)
        self.assertEqual(r['reason'], 'instruction limit')
        self.assertEqual(m.cpu.count, 50)
        regs = m.cpu.registers()
        self.assertEqual((regs['r2'], regs['r4'], regs['r5']), (2, 2, 1))
        self.assertEqual(m.cpu.sram()[0x100:0x104], (2).to_bytes(4, 'little'))
        f = m.cpu.flags()   # CMP 2,2 sets Z and C; the following MOVS #1 clears Z and leaves C
        self.assertEqual(f, {'n': False, 'z': False, 'c': True, 'v': False})
        self.assertEqual(m.cpu.sram()[0x200], 0xA5, 'untouched SRAM keeps the fill byte')

    def test_runs_are_deterministic(self):
        reports = []
        for _ in range(2):
            m = self.machine(self.program())
            reports.append(m.report(m.run(40), 40))
        self.assertEqual(reports[0], reports[1])

    def test_resume_continues_where_it_stopped(self):
        m = self.machine(self.program())
        m.run(4)
        m.run(46)
        whole = self.machine(self.program())
        whole.run(50)
        self.assertEqual(m.cpu.registers(), whole.cpu.registers())

    def test_unmapped_access_traps_at_the_instruction(self):
        a = Asm(CODE); a.ldr_const(0, 0x30000000); a.movs(1, 7); a.label('st'); a.str(1, 0); a.b('st')
        m = self.machine(a)
        r = m.run(100)
        self.assertTrue(r['trapped'])
        self.assertEqual(r['reason'], 'unmapped write at 0x30000000 (4 bytes, value 0x7)')
        self.assertEqual(r['stop_pc'], CODE + 4)
        self.assertEqual(m.report(r, 100)['instructions_completed'], 2)

    def test_unmodeled_peripheral_traps(self):
        a = Asm(CODE); a.ldr_const(0, 0x40001000); a.ldr(1, 0); a.label('x'); a.b('x')
        m = self.machine(a, mode='strict')
        r = m.run(10)
        self.assertEqual(r['reason'], 'unmodeled read at 0x40001000 (4 bytes)')
        self.assertEqual(m.bus.ledger[-1].model, 'unmodeled')

    def test_flash_is_not_writable(self):
        a = Asm(CODE); a.ldr_const(0, BASE + 0x100); a.str(0, 0); a.label('x'); a.b('x')
        r = self.machine(a).run(10)
        self.assertTrue(r['reason'].startswith('protected write at 0x00410100'))

    def test_input_file_is_unchanged(self):
        path, manifest, _ = build('panel', self.program(), self.tmp)
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        Machine(load(path, manifest), 'h3').run(50)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    # Peripheral models -----------------------------------------------------------------------------
    def test_eefc_user_signature_read(self):
        a = Asm(CODE)
        a.ldr_const(0, 0x400E0A00); a.ldr_const(1, 0x5A000014); a.str(1, 0, 4)   # STUS
        a.ldr(2, 0, 8)                                                             # FSR: FRDY low
        a.ldr_const(3, 0x00400000); a.ldr(4, 3, 4)                                 # signature word 1
        a.ldr_const(5, 0x5A000015); a.str(5, 0, 4); a.ldr(6, 0, 8)                 # SPUS, FSR: FRDY high
        a.label('x'); a.b('x')
        fixture = self.tmp / 'sig.json'
        fixture.write_text(json.dumps({'label': 'test', 'synthetic': True, 'hex': '00000000efbeadde'}))
        m = self.machine(a, signature=Fixture.load(fixture))
        m.run(30)
        regs = m.cpu.registers()
        self.assertEqual(regs['r4'], 0xDEADBEEF)
        self.assertEqual(regs['r2'] & 1, 0)
        self.assertEqual(regs['r6'] & 1, 1)
        self.assertIsNone(m.eefc.mode)

    def test_eefc_rejects_unsafe_or_unknown_commands(self):
        a = Asm(CODE); a.ldr_const(0, 0x400E0A00); a.ldr_const(1, 0x12000014); a.str(1, 0, 4)
        a.ldr(2, 0, 8); a.ldr(3, 0, 8); a.ldr_const(1, 0x5A000005); a.str(1, 0, 4); a.label('x'); a.b('x')
        m = self.machine(a)
        r = m.run(30)
        regs = m.cpu.registers()
        self.assertEqual(regs['r2'] & 2, 2, 'wrong key sets FCMDE')
        self.assertEqual(regs['r3'] & 2, 0, 'FCMDE clears on read')
        self.assertIn('unmodeled EEFC command 0x05', r['reason'])

    def test_bootloader_region_traps_outside_read_modes(self):
        a = Asm(CODE); a.ldr_const(0, 0x00400000); a.ldr(1, 0); a.label('x'); a.b('x')
        self.assertIn('absent bootloader region', self.machine(a).run(10)['reason'])

    def test_signature_fixture_must_be_synthetic(self):
        p = self.tmp / 'real.json'
        p.write_text(json.dumps({'label': 'x', 'hex': '00'}))
        with self.assertRaisesRegex(ValueError, 'synthetic'):
            Fixture.load(p)

    def test_pmc_status_follows_configuration(self):
        a = Asm(CODE); a.ldr_const(0, 0x400E0400)
        a.ldr(1, 0, 0x68)                                          # SR before
        a.ldr_const(2, 0x00120001); a.str(2, 0, 0x20)              # wrong key: ignored
        a.ldr(3, 0, 0x68)
        a.ldr_const(2, 0x00370009); a.str(2, 0, 0x20)              # KEY | MOSCRCEN | MOSCXTEN
        a.ldr(4, 0, 0x68); a.label('x'); a.b('x')
        m = self.machine(a)
        m.run(30)
        regs = m.cpu.registers()
        self.assertEqual(regs['r1'] & 1, 0)
        self.assertEqual(regs['r3'] & 1, 0, 'MOR write without KEY 0x37 is ignored')
        self.assertEqual(regs['r4'] & 1, 1, 'MOSCXTS follows MOSCXTEN')

    def test_watchdog_must_be_disabled(self):
        a = Asm(CODE); a.ldr_const(0, 0x400E1850); a.ldr_const(1, 0x1000); a.str(1, 0, 4); a.label('x'); a.b('x')
        self.assertIn('watchdog enabled', self.machine(a).run(10)['reason'])
        a = Asm(CODE); a.ldr_const(0, 0x400E1850); a.ldr_const(1, 0x8000); a.str(1, 0, 4)
        a.ldr_const(1, 0x1000); a.str(1, 0, 4); a.label('x'); a.b('x')
        m = self.machine(a)
        self.assertEqual(m.run(20)['reason'], 'instruction limit')
        wdt = next(x for x in m.models if x.NAME == 'WDT')
        self.assertEqual((wdt.mr, wdt.ignored_mr_writes), (0x8000, 1), 'WDT_MR is write-once')

    def test_systick_countflag_without_interrupt(self):
        a = Asm(CODE); a.ldr_const(0, 0xE000E010)
        a.movs(1, 9); a.str(1, 0, 4); a.movs(1, 0); a.str(1, 0, 8); a.movs(1, 5); a.str(1, 0, 0)
        a.label('poll'); a.ldr(2, 0, 0); a.ldr_const(3, 0x10000); a.raw(0x4213)  # TST r3, r2
        a.beq('poll'); a.movs(4, 1); a.label('x'); a.b('x')
        m = self.machine(a)
        self.assertEqual(m.run(200)['reason'], 'instruction limit')
        self.assertEqual(m.cpu.registers()['r4'], 1)

    def test_pio_inputs_need_board_levels(self):
        a = Asm(CODE); a.ldr_const(0, 0x400E0E00); a.ldr(1, 0, 0x3C); a.label('x'); a.b('x')
        self.assertIn('unmodelled board wiring (PA0, PA1', self.machine(a).run(10)['reason'])
        a = Asm(CODE); a.ldr_const(0, 0x400E0E00); a.ldr_const(1, 0xFFFFFFFF); a.str(1, 0, 0x10)  # all outputs
        a.movs(2, 0x0C); a.str(2, 0, 0x30); a.ldr(3, 0, 0x3C); a.label('x'); a.b('x')
        m = self.machine(a)
        m.run(20)
        self.assertEqual(m.cpu.registers()['r3'], 0x0C)

    def test_mpu_rbar_valid_selects_region(self):
        a = Asm(CODE); a.ldr_const(0, 0xE000ED9C); a.ldr_const(1, 0x70000012); a.str(1, 0)
        a.ldr_const(1, 0x03270037); a.str(1, 0, 4); a.label('x'); a.b('x')
        m = self.machine(a, role='master')
        m.run(20)
        self.assertEqual(m.scs.mpu_map(), [{'region': 2, 'base': '0x70000000', 'bytes': 2 ** 28, 'rasr': '0x03270037'}])


@unittest.skipUnless(HAVE_UNICORN, 'Unicorn 2 not installed')
class StockImageTests(unittest.TestCase):
    """Runs against the owner's pinned stock files when present; never commits or prints firmware bytes."""

    def setUp(self):
        missing = [e['file'] for e in load_manifest().values() if not (STOCK / e['file']).exists()]
        if missing:
            self.skipTest('stock files not present in stock/: ' + ', '.join(missing))

    def test_six_startup_traces_match_reference_interpreter(self):
        from emulator.differential import compare
        from emulator.image import load_folder
        for role, img in load_folder(STOCK).items():
            for mode in ('strict', 'scb'):
                with self.subTest(role=role, mode=mode):
                    r = compare(img, mode)
                    self.assertTrue(r['match'], r['differences'])

    def _check_stops(self, filename, board):
        from emulator.image import load_folder
        doc = json.loads((ROOT / 'research' / filename).read_text(encoding='utf-8'))
        images = load_folder(STOCK)
        for label, want in doc['roles'].items():
            role, _, inst = label.partition(' ')
            with self.subTest(role=label):
                m = Machine(images[role], 'h3', board=board, slave_instance=inst or 'A')
                r = m.run(doc['instruction_limit'])
                rep = m.report(r, doc['instruction_limit'])
                self.assertEqual((rep['instructions_completed'], rep['stop_pc'], rep['reason']),
                                 (want['instructions_completed'], want['stop_pc'], want['reason']))

    def test_h3_models_reach_recorded_stops(self):
        self._check_stops('cobalt8-2.1-h3-stops.json', 'strict')

    @unittest.skipUnless(os.environ.get('COBALITE_STOCK_TESTS') == 'full', 'set COBALITE_STOCK_TESTS=full (about a minute)')
    def test_h3_assumed_board_reaches_recorded_stops(self):
        self._check_stops('cobalt8-2.1-h3-stops-assumed.json', 'assumed')

    @unittest.skipUnless(os.environ.get('COBALITE_STOCK_TESTS') == 'full', 'set COBALITE_STOCK_TESTS=full (about 40 s)')
    def test_linked_system_delivers_panel_handshake_to_master(self):
        from emulator.system import System
        s = System(STOCK, signature=Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'))
        panel_link = s.links[0]
        sent_bytes = lambda: sum(len(data) for _, src, data in panel_link.log if src == 'panel')
        while s.time_us < 600_000 and sent_bytes() < 18 and s.stopped is None:
            s.run(25)    # the panel's display start-up uses calibrated delays; its SysEx leaves at about 310 ms
        s.run(1)
        self.assertIsNone(s.stopped)
        # Three COBS-framed USB-MIDI packets carrying the SysEx F0 00 21 07 19 7B 02 F7 (Modal 00 21 07, Cobalt 0x19).
        sent = b''.join(data for _, src, data in panel_link.log if src == 'panel')
        self.assertEqual(sent, bytes.fromhex('0304f0022100050407197b00040602f70100'))
        self.assertEqual(s.m['master'].exceptions.taken[16 + 46], 18, 'master UART4 took one interrupt per byte')
        self.assertTrue(s.m['master'].uarts['USART0'].tx.startswith(b'[COBALT8] DSP MASTER is initialising...'))
        self.assertNotIn(b'failed', bytes(s.m['master'].uarts['USART0'].tx))

    @unittest.skipUnless(os.environ.get('COBALITE_STOCK_TESTS') == 'system', 'set COBALITE_STOCK_TESTS=system (about 5 minutes)')
    def test_master_slave_spi_handshake_from_peripheral_semantics(self):
        """No injected words: the first 0x5555 meets an empty slave shift register (0x0000, UNDES); the slave ISR
        loads 0xFFF1; the master's next timed-out 0x5555 (201 ms later) clocks it out."""
        from emulator.system import System
        s = System(STOCK, signature=Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'))
        while s.time_us < 2_000_000 and not all(len(l.log) >= 2 for l in s.spi_links):
            s.run(20)                    # the second frame comes one 201 ms timeout after the first
        for link in s.spi_links:
            self.assertEqual([(a, b) for _, a, b in link.log], [(0x5555, 0x0000), (0x5555, 0xFFF1)], link.name)
        console = bytes(s.m['master'].uarts['USART0'].tx)
        self.assertIn(b'Slave 0 responded DSP ready', console)
        self.assertIn(b'Slave 1 responded DSP ready', console)

    def test_nvm_save_and_load(self):
        """EEPROM/data-flash state written by the firmware in one run can start a later run."""
        from emulator.system import System
        with tempfile.TemporaryDirectory() as tmp:
            s = System(STOCK)
            s.m['master'].eeprom.mem[0x1FFFF] = 1
            s.m['master'].flash_data.mem[0x100] = 0x42
            meta = s.save_nvm(tmp)
            self.assertEqual(set(meta['files']), {'eeprom.bin', 'flash_data.bin'})
            t = System(STOCK)
            t.load_nvm(tmp)
            self.assertEqual(t.m['master'].eeprom.mem[0x1FFFF], 1)
            self.assertEqual(t.m['master'].flash_data.mem[0x100], 0x42)
            self.assertEqual(t.m['master'].board.used['NVM_FROM_EMULATION'], 1)
            (pathlib.Path(tmp) / 'eeprom.bin').write_bytes(b'\0' * (1 << 17))
            with self.assertRaises(ValueError):
                System(STOCK).load_nvm(tmp)

    def test_panel_draws_its_own_screens(self):
        """The stock panel firmware's OLED output, decoded from its SPI traffic, compared by pixel hash."""
        from emulator.display import OLED
        from emulator.image import load_folder
        from emulator.peripherals import ERASED_SIGNATURE
        cases = [(ERASED_SIGNATURE, 551, '714d984302a1be01', b'')]     # "ERROR: Incorrect Firmware ..."
        if os.environ.get('COBALITE_STOCK_TESTS') == 'full':           # start-up splash "COBALT8M v2.1" + progress bar
            cases.append((Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json'), 670,
                          '467ed10ae825ac35', bytes.fromhex('0304f0022100050407197b00040602f70100')))
        panel = load_folder(STOCK)['panel']
        for sig, lit, digest, uart1 in cases:
            with self.subTest(signature=sig.label):
                m = Machine(panel, 'h3', sig, board='assumed')
                m.run(60_000_000)                              # includes the display start-up delays (calibrated)
                frames = OLED().feed(m.spi.tx).distinct_frames()
                px = frames[-1][1]
                self.assertEqual(sum(map(sum, px)), lit)
                self.assertEqual(hashlib.sha256(bytes(p for row in px for p in row)).hexdigest()[:16], digest)
                self.assertEqual(bytes(m.uarts['UART1'].tx), uart1)


if __name__ == '__main__':
    unittest.main()
