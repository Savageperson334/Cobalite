"""Parallel I/O controllers PIOA-PIOE (0x400E0E00 + 0x200 * n) on SAM4E and SAM E70 parts.

Evidence: SAM4E / SAM E70 datasheet PIO chapter. Register offsets used here are common to both families.
Observed in Cobalt 2.1: the panel enables PIOA-PIOE peripheral clocks and then configures pins (first access
PIOE PIO_ODR = 0x10).

Semantics: enable/disable/status register triplets (PER/PDR/PSR, OER/ODR/OSR, pull-up, pull-down, filters,
multi-drive, output-write, additional interrupt modes, Schmitt) are bit-set/bit-clear storage. SODR/CODR and
ODSR (when OWSR allows) drive the output latch. ABCDSR1/2 store the peripheral function per pin.
PIO_PDSR returns the output latch for pins configured as PIO outputs. The level of any other pin depends on
board wiring: it comes from set_input() or the board profile (emulator/board.py); if neither knows it, reading
PDSR traps, naming the pins. No edges are generated, so ISR reads as 0.
Reset values for PSR/PUSR are pin-dependent in the datasheet; all pins are taken as PIO-controlled with
pull-ups enabled, which matches the documented default for most lines.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap

TRIPLETS = {  # enable, disable, status, name
    0x00: (0x00, 0x04, 0x08, 'PSR'), 0x10: (0x10, 0x14, 0x18, 'OSR'), 0x20: (0x20, 0x24, 0x28, 'IFSR'),
    0x40: (0x40, 0x44, 0x48, 'IMR'), 0x50: (0x50, 0x54, 0x58, 'MDSR'), 0x80: (0x84, 0x80, 0x88, 'IFSCSR'),
    0x90: (0x94, 0x90, 0x98, 'PPDSR'), 0xA0: (0xA0, 0xA4, 0xA8, 'OWSR'), 0xB0: (0xB0, 0xB4, 0xB8, 'AIMMR'),
}
PUDR, PUER, PUSR = 0x60, 0x64, 0x68       # note: PUSR bit = 0 means pull-up enabled
SODR, CODR, ODSR, PDSR, ISR = 0x30, 0x34, 0x38, 0x3C, 0x4C
ABCDSR1, ABCDSR2, SCDR, SCHMITT, WPMR = 0x70, 0x74, 0x8C, 0x100, 0xE4
LEVEL_MODES = {0xC0: 'ESR', 0xC4: 'LSR', 0xD0: 'FELLSR', 0xD4: 'REHLSR'}


class PIO(Peripheral):
    NAME = 'PIO'
    SIZE = 0x200
    EVIDENCE = 'SAM4E / SAM E70 datasheet PIO chapter; Cobalt 2.1 panel pin configuration.'

    def __init__(self, machine, index: int):
        super().__init__(machine)
        self.index = index
        self.NAME = 'PIO' + 'ABCDE'[index]
        self.BASE = 0x400E0E00 + 0x200 * index
        self.status = {'PSR': 0xFFFFFFFF, 'OSR': 0, 'IFSR': 0, 'IMR': 0, 'MDSR': 0, 'IFSCSR': 0, 'PPDSR': 0,
                       'OWSR': 0, 'AIMMR': 0}
        self.pusr = 0                       # 0 = pull-up enabled
        self.odsr = 0
        self.plain = {ABCDSR1: 0, ABCDSR2: 0, SCDR: 0, SCHMITT: 0, WPMR: 0}
        self.levels = {}                    # external pin levels supplied by a board model: pin -> 0/1
        self.sampled_unknown = set()

    def set_input(self, pin: int, level: int):
        self.levels[pin] = 1 if level else 0

    def pin_levels(self) -> int:
        driven = self.status['PSR'] & self.status['OSR']
        value = self.odsr & driven
        unknown = []
        board = getattr(self.machine, 'board', None) if self.machine else None
        for pin in range(32):
            if driven >> pin & 1:
                continue
            if pin in self.levels:
                value |= self.levels[pin] << pin
                continue
            level = board.pin('ABCDE'[self.index], pin, not self.pusr >> pin & 1) if board else None
            if level is None:
                unknown.append(pin)
            else:
                value |= level << pin
        if unknown:
            names = ', '.join(f'P{"ABCDE"[self.index]}{p}' for p in unknown[:8]) + (' ...' if len(unknown) > 8 else '')
            raise Trap(f'{self.NAME} PIO_PDSR read: level of undriven pins depends on unmodelled board wiring ({names})',
                       self.machine.bus.pc if self.machine else None)
        return value

    def read(self, offset, size):
        if size != 4:
            return None
        for en, dis, st, name in TRIPLETS.values():
            if offset == st:
                return self.status[name]
        if offset == PUSR:
            return self.pusr
        if offset == ODSR:
            return self.odsr
        if offset == PDSR:
            return self.pin_levels()
        if offset == ISR:
            return 0
        if offset in self.plain:
            return self.plain[offset]
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        for en, dis, st, name in TRIPLETS.values():
            if offset == en:
                self.status[name] |= value
                return True
            if offset == dis:
                self.status[name] &= ~value
                return True
        if offset == PUER:
            self.pusr &= ~value
            return True
        if offset == PUDR:
            self.pusr |= value
            return True
        if offset == SODR:
            self.odsr |= value
            return True
        if offset == CODR:
            self.odsr &= ~value
            return True
        if offset == ODSR:
            ow = self.status['OWSR']
            self.odsr = (self.odsr & ~ow) | (value & ow)
            return True
        if offset in self.plain:
            self.plain[offset] = value
            return True
        if offset in LEVEL_MODES:
            return True                     # edge/level selection for additional interrupt modes; no edges generated
        return False

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', pio_controlled=f'{self.status["PSR"]:#010x}', outputs=f'{self.status["OSR"]:#010x}',
                 output_latch=f'{self.odsr:#010x}', abcdsr1=f'{self.plain[ABCDSR1]:#010x}', abcdsr2=f'{self.plain[ABCDSR2]:#010x}',
                 pullups_disabled=f'{self.pusr:#010x}', supplied_levels=len(self.levels))
        return d
