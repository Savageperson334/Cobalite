"""Watchdog Timer (WDT) at 0x400E1850 on both SAM4E and SAM E70 parts.

Evidence: SAM4E / SAM E70 datasheet WDT chapter. Registers: WDT_CR (+0x0, write-only, KEY 0xA5 in bits
31:24, WDRSTT bit 0 restarts the counter), WDT_MR (+0x4; WDDIS bit 15), WDT_SR (+0x8, read-only). The
datasheet states WDT_MR can be written only once after reset; later writes have no effect. Observed in
Cobalt 2.1: all three images write WDT_MR = 0x00008000 (WDDIS) during board initialisation.

Semantics: WDT_MR is write-once storage. If the watchdog is left enabled the emulator does not count it
down, so a WDT_MR write that does not set WDDIS traps rather than silently running without a watchdog.
Restarts are accepted and counted.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap

WDDIS = 1 << 15


class WDT(Peripheral):
    NAME = 'WDT'
    BASE = 0x400E1850
    SIZE = 0x10
    EVIDENCE = 'SAM4E / SAM E70 datasheet WDT chapter; Cobalt 2.1 board init writes WDT_MR = WDDIS.'

    def __init__(self, machine):
        super().__init__(machine)
        self.mr = None          # not yet written; reset value enables the watchdog
        self.ignored_mr_writes = 0
        self.restarts = 0

    def read(self, offset, size):
        if size == 4 and offset == 0x4:
            return 0x3FFF2FFF if self.mr is None else self.mr   # documented reset value
        if size == 4 and offset == 0x8:
            return 0
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x0:
            if value >> 24 == 0xA5 and value & 1:
                self.restarts += 1
            return True
        if offset == 0x4:
            if self.mr is not None:
                self.ignored_mr_writes += 1
                return True
            if not value & WDDIS:
                raise Trap(f'watchdog enabled (WDT_MR {value:#x}) but watchdog countdown is not modelled',
                           self.machine.bus.pc)
            self.mr = value
            return True
        return False

    def describe(self):
        d = super().describe()
        d.update(wdt_mr=None if self.mr is None else f'{self.mr:#x}', disabled=bool(self.mr and self.mr & WDDIS),
                 restarts=self.restarts, ignored_mr_writes=self.ignored_mr_writes)
        return d
