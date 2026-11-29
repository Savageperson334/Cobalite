"""Analog Front-End Controller (AFEC) on SAM4E (AFEC0 0x400B0000, PID 30; AFEC1 0x400B4000, PID 31).

Evidence: SAM4E datasheet AFEC chapter. Observed in Cobalt 2.1: the panel polls AFEC0 AFEC_ISR (+0x30)
during start-up, consistent with reading analogue controls (joystick and/or potentiometers; not identified).

Registers: CR (+0x00: SWRST 0, START 1), MR (+0x04: FREERUN bit 7), EMR (+0x08), SEQ1R/SEQ2R (+0x0C/+0x10),
CHER/CHDR/CHSR (+0x14/+0x18/+0x1C), LCDR (+0x20), IER/IDR/IMR (+0x24/+0x28/+0x2C), ISR (+0x30: EOCx bits
0-15, DRDY 24), OVER (+0x4C), CWR (+0x50), CGR (+0x54), DIFFR (+0x60), CSELR (+0x64), CDR (+0x68),
COCR (+0x6C), TEMPMR/TEMPCWR (+0x70/+0x74), ACR (+0x94), WPMR (+0xE4).

Semantics and limits: a START (or FREERUN mode) converts every enabled channel at once; there is no
conversion time. Results come from the board profile: in the strict profile an unknown channel traps, in the
assumed profile it is mid-scale. Reading CDR (channel CSELR) clears that channel's EOC; reading LCDR clears
DRDY and returns the last converted channel. Gain/offset/differential settings are stored, not applied.
The interrupt line is (ISR & IMR) != 0.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap

STORED = {0x04: 'MR', 0x08: 'EMR', 0x0C: 'SEQ1R', 0x10: 'SEQ2R', 0x50: 'CWR', 0x54: 'CGR', 0x60: 'DIFFR',
          0x64: 'CSELR', 0x6C: 'COCR', 0x70: 'TEMPMR', 0x74: 'TEMPCWR', 0x94: 'ACR', 0xE4: 'WPMR'}
DRDY = 1 << 24


class AFEC(Peripheral):
    NAME = 'AFEC'
    SIZE = 0x100
    EVIDENCE = 'SAM4E datasheet AFEC chapter; Cobalt 2.1 panel polls AFEC0_ISR.'

    def __init__(self, machine, name, base, irq, channels=16):
        super().__init__(machine)
        self.NAME, self.BASE, self.irq, self.channels = name, base, irq, channels
        self.reg = {off: 0 for off in STORED}
        self.chsr = self.imr = self.isr = 0
        self.data = [0] * channels
        self.last = 0
        self.conversions = 0

    def _convert(self):
        board = getattr(self.machine, 'board', None)
        for ch in range(self.channels):
            if not self.chsr >> ch & 1:
                continue
            value = board.adc(self.NAME, ch) if board else None
            if value is None:
                raise Trap(f'{self.NAME} channel {ch} converted: analogue input level depends on unmodelled board '
                           f'circuitry', self.machine.bus.pc if self.machine else None)
            self.data[ch] = value & 0xFFF
            self.isr |= 1 << ch
            self.last = ch
        if self.chsr:
            self.isr |= DRDY
            self.conversions += 1
        self._irq()

    def _irq(self):
        exc = getattr(self.machine, 'exceptions', None)
        if exc is not None:
            exc.set_line(self.irq, bool(self.isr & self.imr))

    def read(self, offset, size):
        if size != 4:
            return None
        if offset in self.reg:
            return self.reg[offset]
        if offset == 0x1C:
            return self.chsr
        if offset == 0x2C:
            return self.imr
        if offset == 0x30:
            if self.reg[0x04] & 0x80 and self.chsr:      # FREERUN: results are always fresh
                self._convert()
            return self.isr
        if offset == 0x20:
            self.isr &= ~DRDY
            self._irq()
            return self.data[self.last] | (self.last << 24 if self.reg[0x08] & (1 << 24) else 0)
        if offset == 0x68:
            ch = self.reg[0x64] & 0xF
            self.isr &= ~(1 << ch)
            self._irq()
            return self.data[ch]
        if offset == 0x4C:
            return 0
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 1:
                self.__init__(self.machine, self.NAME, self.BASE, self.irq, self.channels)
            if value & 2:
                self._convert()
            return True
        if offset in self.reg:
            self.reg[offset] = value
            return True
        if offset == 0x14:
            self.chsr |= value & ((1 << self.channels) - 1)
            return True
        if offset == 0x18:
            self.chsr &= ~value
            return True
        if offset == 0x24:
            self.imr |= value
            self._irq()
            return True
        if offset == 0x28:
            self.imr &= ~value
            self._irq()
            return True
        return False

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', irq=self.irq, enabled_channels=[c for c in range(self.channels) if self.chsr >> c & 1],
                 mode=f'{self.reg[0x04]:#x}', conversions=self.conversions, interrupt_mask=f'{self.imr:#x}')
        return d
