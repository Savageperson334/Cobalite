"""Timer Counter (TC) blocks: three channels each.

Evidence: SAM4E and SAM E70 datasheets, TC chapter. Bases and peripheral IDs (= NVIC IRQ numbers):
  SAM4E  TC0 0x40090000 (PID 21-23), TC1 0x40094000 (24-26), TC2 0x40098000 (27-29)
  SAM E70 TC0 0x4000C000 (PID 23-25), TC1 0x40010000 (26-28), TC2 0x40014000 (47-49), TC3 0x40054000 (50-52)
Observed in Cobalt 2.1 (assumed board profile): the panel writes TC0 channel 1 TC_CCR = CLKDIS; the master
writes TC0 channel 0 TC_CCR = CLKDIS.

Per channel (stride 0x40): CCR (+0x00: CLKEN 0, CLKDIS 1, SWTRG 2), CMR (+0x04), SMMR (+0x08), RAB (+0x0C),
CV (+0x10), RA/RB/RC (+0x14/+0x18/+0x1C), SR (+0x20: COVFS 0, LOVRS 1, CPAS 2, CPBS 3, CPCS 4, LDRAS 5,
LDRBS 6, ETRGS 7, CLKSTA 16), IER/IDR/IMR (+0x24/+0x28/+0x2C), EMR (+0x30). Block: BCR (+0xC0, SYNC), BMR
(+0xC4), QIER..QISR (+0xC8..+0xD4), FMR (+0xD8), WPMR (+0xE4).

Semantics: the counter advances on virtual time. The emulator's clock is the core clock (one instruction =
one cycle); the selected TC clock is MCK / 2, 8, 32 or 128 (TCCLKS 0-3; on SAM E70 TCCLKS 0 is PCK6, which
traps until it is modelled), and MCK / core is taken from the PMC configuration. The counter counts up from 0
after a software trigger and, with RC compare reset (capture CPCTRG, or waveform WAVSEL = UP_RC), wraps at RC;
otherwise it wraps at 0xFFFF (16-bit counters). Compare events set CPAS/CPBS/CPCS; overflow sets COVFS; SR
read clears them. When an enabled interrupt can fire, the next event is scheduled so the level interrupt line
rises on time. External clocks, triggers, captures, waveform outputs, up-down mode and the quadrature
decoder are not modelled; selecting them traps.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap

COVFS, CPAS, CPBS, CPCS, CLKSTA = 1 << 0, 1 << 2, 1 << 3, 1 << 4, 1 << 16
DIVIDERS = {0: 2, 1: 8, 2: 32, 3: 128}


class Channel:
    def __init__(self, tc, index, irq):
        self.tc, self.index, self.irq = tc, index, irq
        self.cmr = self.ra = self.rb = self.rc = self.imr = self.emr = self.smmr = 0
        self.enabled = False
        self.running = False
        self.start = 0          # virtual time of the last trigger
        self.flags = 0
        self.last_seen = 0      # virtual time up to which events were folded into flags
        self._cb = None

    # Timing ----------------------------------------------------------------------------------------
    def cycles_per_tick(self):
        tcclks = self.cmr & 7
        m = self.tc.machine
        if tcclks not in DIVIDERS or (tcclks == 0 and self.tc.e70):
            raise Trap(f'{self.tc.NAME} channel {self.index}: clock source TCCLKS={tcclks} is not modelled', m.bus.pc)
        core = self.tc.core_hz()
        mck = m.pmc.mck_hz() if getattr(m, 'pmc', None) else None
        if not (core and mck):
            raise Trap(f'{self.tc.NAME}: master clock not configured', m.bus.pc)
        return DIVIDERS[tcclks] * core / mck

    def top(self):
        wave = bool(self.cmr >> 15 & 1)
        if wave:
            wavsel = (self.cmr >> 13) & 3
            if wavsel == 2:
                return self.rc
            if wavsel != 0:
                raise Trap(f'{self.tc.NAME} channel {self.index}: up-down waveform mode is not modelled', self.tc.machine.bus.pc)
            return 0xFFFF
        return self.rc if self.cmr >> 14 & 1 else 0xFFFF

    def ticks(self, t):
        return int((t - self.start) / self.cycles_per_tick()) if self.running else 0

    def cv(self, t=None):
        if not self.running:
            return 0
        t = self.tc.now() if t is None else t
        return self.ticks(t) % (self.top() + 1)

    def events_between(self, t0, t1):
        """Flags raised by counter values passed in (t0, t1]."""
        if not self.running or t1 <= t0:
            return 0
        top, a, b = self.top(), self.ticks(t0), self.ticks(t1)
        if b == a:
            return 0
        period = top + 1
        flags = 0
        for value, flag in ((self.ra, CPAS), (self.rb, CPBS), (self.rc, CPCS)):
            if value <= top and (b - value) // period > (a - value) // period:
                flags |= flag
        if b // period > a // period and top == 0xFFFF:
            flags |= COVFS
        return flags

    def fold(self):
        now = self.tc.now()
        self.flags |= self.events_between(self.last_seen, now)
        self.last_seen = now

    def schedule(self):
        cpu = self.tc.machine.cpu
        if self._cb is not None:
            cpu.cancel(self._cb)
            self._cb = None
        mask = self.imr & (COVFS | CPAS | CPBS | CPCS)
        if not (self.running and mask):
            return
        cpt, top, now = self.cycles_per_tick(), self.top(), self.tc.now()
        a = self.ticks(now)
        period = top + 1
        candidates = []
        for value, flag in ((self.ra, CPAS), (self.rb, CPBS), (self.rc, CPCS)):
            if mask & flag and value <= top:
                k = (a - value) // period + 1
                candidates.append(value + k * period)
        if mask & COVFS and top == 0xFFFF:
            candidates.append((a // period + 1) * period)
        if not candidates:
            return
        tick = min(candidates)
        when = self.start + int(tick * cpt) + (0 if (tick * cpt).is_integer() else 1)

        def fire():
            self._cb = None
            self.fold()
            self.update_irq()
            self.schedule()
        self._cb = fire
        cpu.at(when, fire)

    def update_irq(self):
        exc = getattr(self.tc.machine, 'exceptions', None)
        if exc is not None:
            exc.set_line(self.irq, bool(self.flags & self.imr))

    # Registers -------------------------------------------------------------------------------------
    def read(self, off):
        if off == 0x04:
            return self.cmr
        if off == 0x08:
            return self.smmr
        if off == 0x10:
            return self.cv()
        if off == 0x14:
            return self.ra
        if off == 0x18:
            return self.rb
        if off == 0x1C:
            return self.rc
        if off == 0x20:
            self.fold()
            value = self.flags | (CLKSTA if self.enabled else 0)
            self.flags = 0
            self.update_irq()
            return value
        if off == 0x2C:
            return self.imr
        if off == 0x30:
            return self.emr
        return None

    def write(self, off, value):
        if off == 0x00:
            self.fold()
            if value & 1 and not value & 2:
                self.enabled = True
            if value & 2:
                self.enabled = self.running = False
            if value & 4 and self.enabled:
                self.running, self.start = True, self.tc.now()
                self.last_seen = self.start
        elif off == 0x04:
            if not value >> 15 & 1 and value & (0x7 << 8):       # capture mode with an external trigger edge
                pass                                              # stored; external triggers never occur
            self.cmr = value
        elif off == 0x08:
            self.smmr = value
            if value & 1:
                raise Trap(f'{self.tc.NAME} channel {self.index}: gray-code waveform (SMMR.GCEN) is not modelled', self.tc.machine.bus.pc)
        elif off == 0x14:
            self.ra = value & 0xFFFF
        elif off == 0x18:
            self.rb = value & 0xFFFF
        elif off == 0x1C:
            self.rc = value & 0xFFFF
        elif off == 0x24:
            self.imr |= value
        elif off == 0x28:
            self.imr &= ~value
        elif off == 0x30:
            self.emr = value
        else:
            return False
        self.schedule()
        self.update_irq()
        return True

    def describe(self):
        d = {'enabled': self.enabled, 'running': self.running, 'cmr': f'{self.cmr:#x}', 'rc': self.rc,
             'interrupt_mask': f'{self.imr:#x}', 'irq': self.irq}
        try:
            if self.running:
                hz = self.tc.core_hz() / self.cycles_per_tick()
                d['tick_hz'] = round(hz)
                d['period_hz_if_rc_reset'] = round(hz / (self.top() + 1), 3)
        except Trap:
            pass
        return d


class TC(Peripheral):
    NAME = 'TC'
    SIZE = 0x100
    EVIDENCE = 'SAM4E / SAM E70 datasheet TC chapter; Cobalt 2.1 panel and master configure TC0.'

    def __init__(self, machine, name, base, irqs, e70: bool):
        super().__init__(machine)
        self.NAME, self.BASE, self.e70 = name, base, e70
        self.channels = [Channel(self, i, irq) for i, irq in enumerate(irqs)]
        self.bmr = self.wpmr = self.fmr = 0

    def now(self):
        return self.machine.cpu.count

    def core_hz(self):
        pmc = self.machine.pmc
        mck = pmc.mck_hz()
        if mck is None:
            return None
        return mck * (2 if self.e70 and (pmc.reg[0x30] >> 8) & 3 == 1 else 1)    # E70: core = MCK * MDIV

    def read(self, offset, size):
        if size != 4:
            return None
        if offset < 0xC0:
            return self.channels[offset // 0x40].read(offset % 0x40)
        if offset == 0xC4:
            return self.bmr
        if offset == 0xD8:
            return self.fmr
        if offset == 0xE4:
            return self.wpmr
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset < 0xC0:
            return self.channels[offset // 0x40].write(offset % 0x40, value)
        if offset == 0xC0:
            if value & 1:                                      # SYNC: software trigger on all channels
                for ch in self.channels:
                    ch.write(0x00, 0x4)
            return True
        if offset == 0xC4:
            self.bmr = value
            if value & 0x300:
                raise Trap(f'{self.NAME}: quadrature decoder (BMR.QDEN/POSEN) is not modelled', self.machine.bus.pc)
            return True
        if offset == 0xD8:
            self.fmr = value
            return True
        if offset == 0xE4:
            if value >> 8 == 0x54494D:                        # "TIM"
                self.wpmr = value & 1
            return True
        return False

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', channels=[c.describe() for c in self.channels])
        return d
