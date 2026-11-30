"""Parallel I/O controllers PIOA-PIOE (0x400E0E00 + 0x200 * n) on SAM4E and SAM E70 parts.

Evidence: SAM4E / SAM E70 datasheet PIO chapter. Register offsets used here are common to both families.
Observed in Cobalt 2.1: the panel enables PIOA-PIOE peripheral clocks and then configures pins (first access
PIOE PIO_ODR = 0x10).

Semantics: enable/disable/status register triplets (PER/PDR/PSR, OER/ODR/OSR, pull-up, pull-down, filters,
multi-drive, output-write, additional interrupt modes, Schmitt) are bit-set/bit-clear storage. SODR/CODR and
ODSR (when OWSR allows) drive the output latch. ABCDSR1/2 store the peripheral function per pin.
PIO_PDSR returns the output latch for pins configured as PIO outputs. The level of any other pin depends on
board wiring: it comes from set_input() or the board profile (emulator/board.py); if neither knows it, reading
PDSR traps, naming the pins.

Input change interrupts (datasheet "Input Edge/Level Interrupt"): the controller watches every pad, whether
the line is a PIO input, a PIO output or assigned to a peripheral, while the PIO peripheral clock is enabled
in the PMC (SAM E70 PIDs: PIOA 10, PIOB 11, PIOC 12, PIOD 16, PIOE 17; SAM4E: 9-13). With AIMMR clear the
line flags any edge; with AIMMR set, ELSR selects edge (0) or level (1) and FRLHSR falling/low (0) or
rising/high (1) (ESR/LSR at +0xC0/+0xC4, ELSR at +0xC8, FELLSR/REHLSR at +0xD0/+0xD4, FRLHSR at +0xD8). A
detected event sets the ISR bit; the PIO interrupt line (IRQ = PID) is asserted while ISR & IMR is non-zero.
Reading ISR returns and clears all bits; a level that is still present sets its bit again at once.
Pad levels change only when an output latch changes on a driven pin or when set_input() supplies an external
level (tests and labelled experiments); pins whose level comes from a static board assumption never toggle.
The input glitch/debounce filters (IFER/IFSCER) are stored but not modelled: changes are seen immediately.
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
ESR, LSR, ELSR, FELLSR, REHLSR, FRLHSR = 0xC0, 0xC4, 0xC8, 0xD0, 0xD4, 0xD8
PIDS = {'e70': (10, 11, 12, 16, 17), 'sam4e': (9, 10, 11, 12, 13)}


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
        self.elsr = self.frlhsr = 0
        self.isr = 0
        self.pad = {}                       # last known pad level per pin (for edge detection)
        self.events = []                    # (time, pin, level, label, detected) for supplied input changes
        self.output_listeners = []          # callables(pin, level) for driven pad changes (board links)
        role = getattr(getattr(machine, 'image', None), 'role', None) if machine else None
        self.pid = PIDS['sam4e' if role == 'panel' else 'e70'][index]

    # Input change detection ------------------------------------------------------------------------
    def _clock_on(self):
        pmc = getattr(self.machine, 'pmc', None) if self.machine else None
        if pmc is None:
            return True
        reg = pmc.reg[0x18] if self.pid < 32 else pmc.reg[0x108]
        return bool(reg >> (self.pid % 32) & 1)

    def _known_pad(self, pin):
        if (self.status['PSR'] & self.status['OSR']) >> pin & 1:
            return self.odsr >> pin & 1
        return self.levels.get(pin)

    def _detect(self, pins):
        """Re-sample the given pins; flag edges and active levels."""
        clock = self._clock_on()
        hits = 0
        for pin in pins:
            new, old = self._known_pad(pin), self.pad.get(pin)
            if new is not None:
                self.pad[pin] = new
                if new != old and self.output_listeners and (self.status['PSR'] & self.status['OSR']) >> pin & 1:
                    for listener in self.output_listeners:
                        listener(pin, new)
            if not clock or new is None:
                continue
            bit = 1 << pin
            if self.status['AIMMR'] & bit:
                high = bool(self.frlhsr & bit)
                if self.elsr & bit:
                    hit = new == high
                else:
                    hit = old is not None and old != new and new == high
            else:
                hit = old is not None and old != new
            if hit:
                self.isr |= bit
                hits |= bit
        self._update_irq()
        return hits

    def _update_irq(self):
        exc = getattr(self.machine, 'exceptions', None) if self.machine else None
        if exc is not None:
            exc.set_line(self.pid, bool(self.isr & self.status['IMR']))

    def set_input(self, pin: int, level: int, label: str | None = None):
        """Drive an external pin level (a board model, or a labelled synthetic experiment)."""
        self.levels[pin] = 1 if level else 0
        hits = self._detect([pin])
        if label is not None:
            now = self.machine.cpu.count if self.machine else 0
            self.events.append((now, pin, self.levels[pin], label, bool(hits)))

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
            v, self.isr = self.isr, 0
            self._detect([p for p in range(32) if (self.status['AIMMR'] & self.elsr) >> p & 1])   # levels persist
            self._update_irq()
            return v
        if offset == ELSR:
            return self.elsr
        if offset == FRLHSR:
            return self.frlhsr
        if offset in self.plain:
            return self.plain[offset]
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        for en, dis, st, name in TRIPLETS.values():
            if offset in (en, dis):
                before = self.status[name]
                self.status[name] = before | value if offset == en else before & ~value
                if name in ('PSR', 'OSR'):
                    self._detect(range(32))       # a pin that starts or stops driving may change level
                elif name == 'IMR':
                    self._update_irq()
                elif name == 'AIMMR':
                    self._detect([p for p in range(32) if value >> p & 1])
                return True
        if offset == PUER:
            self.pusr &= ~value
            return True
        if offset == PUDR:
            self.pusr |= value
            return True
        if offset in (SODR, CODR, ODSR):
            before = self.odsr
            if offset == SODR:
                self.odsr |= value
            elif offset == CODR:
                self.odsr &= ~value
            else:
                ow = self.status['OWSR']
                self.odsr = (self.odsr & ~ow) | (value & ow)
            changed = (before ^ self.odsr) & self.status['PSR'] & self.status['OSR']
            if changed:
                self._detect([p for p in range(32) if changed >> p & 1])
            return True
        if offset in self.plain:
            self.plain[offset] = value
            return True
        if offset in (ESR, LSR, FELLSR, REHLSR):
            if offset == ESR:
                self.elsr &= ~value
            elif offset == LSR:
                self.elsr |= value
            elif offset == FELLSR:
                self.frlhsr &= ~value
            else:
                self.frlhsr |= value
            self._detect([p for p in range(32) if value >> p & 1])
            return True
        return False

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', pio_controlled=f'{self.status["PSR"]:#010x}', outputs=f'{self.status["OSR"]:#010x}',
                 output_latch=f'{self.odsr:#010x}', abcdsr1=f'{self.plain[ABCDSR1]:#010x}', abcdsr2=f'{self.plain[ABCDSR2]:#010x}',
                 pullups_disabled=f'{self.pusr:#010x}', supplied_levels=len(self.levels),
                 interrupt_mask=f'{self.status["IMR"]:#010x}', additional_modes=f'{self.status["AIMMR"]:#010x}',
                 level_select=f'{self.elsr:#010x}', rise_high_select=f'{self.frlhsr:#010x}', isr_pending=f'{self.isr:#010x}',
                 supplied_events=[{'t': t, 'pin': f'P{"ABCDE"[self.index]}{p}', 'level': l, 'label': lab, 'detected': d}
                                  for t, p, l, lab, d in self.events[:32]])
        return d
