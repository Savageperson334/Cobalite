"""The native per-instruction hook (emulator/native/fasthook.c) must behave exactly like the Python hook it
replaces: same instruction counts, same registers, same stops, same delay accounting, same last-PC trace.
Each test runs the same program under both and compares everything observable."""
from __future__ import annotations

import contextlib
import os
import pathlib
import tempfile
import unittest

from emulator.tests.test_emulator import HAVE_UNICORN, ROOT, STOCK
from emulator.tests.synthetic import BASE, Asm

NATIVE = False
if HAVE_UNICORN:
    from unicorn import arm_const
    from emulator import cpu as cpu_module, native
    from emulator.image import load, load_folder, load_manifest
    from emulator.machine import Machine
    from emulator.tests.test_emulator import build
    NATIVE = native.load() is not None
    REGS = [getattr(arm_const, f'UC_ARM_REG_R{i}') for i in range(13)] + [
        arm_const.UC_ARM_REG_SP, arm_const.UC_ARM_REG_LR, arm_const.UC_ARM_REG_PC, arm_const.UC_ARM_REG_XPSR]


@contextlib.contextmanager
def hook(kind):
    old, cpu_module.HOOK = cpu_module.HOOK, kind
    try:
        yield
    finally:
        cpu_module.HOOK = old


def state(m, result=None):
    c = m.cpu
    return {'count': c.count, 'pc': c.pc, 'bus_pc': m.bus.pc, 'regs': [c.uc.reg_read(r) for r in REGS],
            'trace': list(c.trace), 'skipped': c.delay_skipped, 'extra': c.delay_extra,
            'frac': c._delay_frac, 'seen': c._delay_seen, 'deferred': c.deferred_stops,
            'result': result, 'ledger': len(m.bus.ledger)}


@unittest.skipUnless(HAVE_UNICORN and NATIVE, 'Unicorn 2 and a C compiler are needed for the native hook')
class NativeHookTests(unittest.TestCase):
    def both(self, make, drive):
        """make() -> Machine; drive(machine) -> list of observations. Returns the native observations."""
        seen = {}
        for kind in ('python', 'native'):
            with hook(kind):
                m = make()
                self.assertEqual(m.cpu.hook_kind, kind)
                seen[kind] = drive(m)
        self.assertEqual(len(seen['python']), len(seen['native']))
        for i, (p, n) in enumerate(zip(seen['python'], seen['native'])):
            self.assertEqual(p, n, f'observation {i} differs')
        return seen['native']

    def test_it_block_stops_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.movs(1, 1)
            a.raw(0x2900)                       # cmp r1, #0
            a.raw(0xBFC6)                       # itte gt
            a.raw(0x2205); a.raw(0x2306); a.raw(0x2407)
            a.raw(0x2509)
            a.label('x'); a.b('x')
            path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100)
            image = load(path, manifest)
            for stop_at in range(1, 10):
                def drive(m, stop_at=stop_at):
                    m.cpu.at(stop_at, lambda: None)
                    out = [state(m, m.run(5))]
                    out.append(state(m, m.run(25)))
                    return out
                with self.subTest(stop_at=stop_at):
                    out = self.both(lambda: Machine(image, 'h3', slave_instance='A'), drive)
                    self.assertEqual(out[-1]['count'], 30)

    def delay_program(self, tmp, iterations):
        """Copies the ASF delay loop to RAM and calls it, as the stock images do."""
        a = Asm(BASE + 0x100)
        a.ldr_const(4, 0x20400100)              # RAM destination
        a.ldr_const(5, 0x8F5FF3BF); a.str(5, 4, 0)      # dmb sy
        a.ldr_const(5, 0xD1FB3801); a.str(5, 4, 4)      # subs r0, #1; bne .-6
        a.ldr_const(5, 0x00004770); a.str(5, 4, 8)      # bx lr
        a.ldr_const(0, iterations)
        a.ldr_const(6, 0x20400101)
        a.raw(0x47B0)                           # blx r6
        a.movs(7, 42)
        a.label('x'); a.b('x')
        path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100)
        return load(path, manifest)

    def test_delay_loop_accounting_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            for iterations in (1, 2, 7, 1000, 123457):
                finish = int(iterations * 14.0) + 200
                image = self.delay_program(pathlib.Path(tmp), iterations)
                for cycles in (5.932, 14.0, 3.0):
                    for events in ((), (40,), (50, 51, 52, 977), (11, 5000, 5003, 700000)):
                        def make():
                            m = Machine(image, 'h3', slave_instance='A')
                            m.cpu.delay_in_ram, m.cpu.delay_cycles = True, cycles
                            return m

                        def drive(m, events=events, finish=finish):
                            for t in events:
                                m.cpu.at(t, lambda: None)
                            out = []
                            for chunk in (3, 30, 1, 999, 20000, finish):
                                out.append(state(m, m.run(chunk)))
                            return out
                        with self.subTest(iterations=iterations, cycles=cycles, events=events):
                            out = self.both(make, drive)
                            self.assertEqual(out[-1]['regs'][7], 42)

    def test_explicit_delay_loop_addresses_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = self.delay_program(pathlib.Path(tmp), 5000)

            def make():
                m = Machine(image, 'h3', slave_instance='A')
                m.cpu.delay_in_ram, m.cpu.delay_cycles = False, 5.932
                m.cpu.delay_loops.add(0x20400100)
                return m
            out = self.both(make, lambda m: [state(m, m.run(n)) for n in (100, 10000, 40000)])
            self.assertGreater(out[-1]['skipped'], 0)

    def test_traps_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Asm(BASE + 0x100)
            a.movs(1, 1)
            a.ldr_const(4, 0x60000000)          # nothing there
            a.ldr(5, 4, 0)
            a.label('x'); a.b('x')
            path, manifest, _ = build('slave', a, pathlib.Path(tmp), code_offset=0x100)
            image = load(path, manifest)
            out = self.both(lambda: Machine(image, 'h3', slave_instance='A'), lambda m: [state(m, m.run(50))])
            self.assertTrue(out[0]['result']['trapped'])


@unittest.skipUnless(HAVE_UNICORN and NATIVE, 'Unicorn 2 and a C compiler are needed for the native hook')
class NativeHookStockTests(unittest.TestCase):
    def setUp(self):
        missing = [e['file'] for e in load_manifest().values() if not (STOCK / e['file']).exists()]
        if missing:
            self.skipTest('stock firmware not present (never committed): ' + ', '.join(missing))

    def test_stock_images_run_identically(self):
        """Each stock image, both boards, in uneven chunks: identical state after every chunk."""
        images = load_folder(STOCK)
        chunks = (1, 999, 50000, 7, 300000, 1500000)
        for role, image in images.items():
            for board in ('strict', 'assumed'):
                seen = {}
                for kind in ('python', 'native'):
                    with hook(kind):
                        m = Machine(image, 'h3', board=board)
                        seen[kind] = [state(m, m.run(n)) for n in chunks]
                with self.subTest(role=role, board=board):
                    for i, (p, n) in enumerate(zip(seen['python'], seen['native'])):
                        self.assertEqual(p, n, f'{role}/{board}: chunk {i} differs')

    @unittest.skipUnless(os.environ.get('COBALITE_STOCK_TESTS') in ('full', 'system'),
                         'set COBALITE_STOCK_TESTS=full (about two minutes)')
    def test_linked_system_runs_identically(self):
        """All four processors linked, 15 ms of virtual time: every counter and every byte on every link."""
        from emulator.peripherals import Fixture
        from emulator.system import System
        signature = Fixture.load(ROOT / 'research' / 'fixtures' / 'synthetic-cobalt8m-signature.json')
        seen = {}
        for kind in ('python', 'native'):
            with hook(kind):
                s = System(STOCK, signature=signature)
                s.run(15)
                seen[kind] = ({name: state(m) for name, m in s.m.items()},
                              [list(link.log) for link in s.links],
                              [len(link.log) for link in s.spi_links])
        self.assertEqual(seen['python'], seen['native'])


if __name__ == '__main__':
    unittest.main()
