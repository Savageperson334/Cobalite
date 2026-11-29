"""Power Management Controller (PMC): clock source, PLL, master clock and peripheral clock enables.

Evidence: Microchip SAM4E and SAM E70/S70/V70/V71 datasheets, PMC chapter. Base 0x400E0400 (SAM4E, panel)
or 0x400E0600 (SAM E70 family, master/slave). Observed in Cobalt 2.1: each image's first PMC access is the
Atmel Software Framework (ASF) pmc_switch_mainck_to_xtal() sequence - read CKGR_MOR, write it with KEY 0x37
and MOSCXTEN, poll PMC_SR.MOSCXTS, then set MOSCSEL.

Semantics: registers are storage with their documented write rules. PMC_SR is derived from that
configuration instead of being a stored "ready" value:
  MOSCXTS (bit 0)  set when the crystal oscillator is enabled (MOSCXTEN) or bypassed (MOSCXTBY)
  LOCKA   (bit 1)  set when PLLA is enabled (MULA != 0)
  MCKRDY  (bit 3)  master clock ready
  OSCSELS (bit 7)  slow-clock selection complete
  MOSCSELS(bit 16) main-clock source selection complete
  MOSCRCS (bit 17) set when the internal RC oscillator is enabled (MOSCRCEN)
PMC_PCR (+0x10C, SAM E70 only): writing with CMD=0 selects a peripheral ID for reading; CMD=1 writes its
configuration. EN (bit 28) is the same peripheral clock enable as PMC_PCER/PCDR, so it is kept in PCSR0/1;
the generic clock fields (GCLKCSS, GCLKDIV, GCLKEN) are stored per peripheral.
Limits: oscillator start-up, PLL lock and clock-switch delays are not modelled; status follows the
configuration immediately. No clock frequencies are derived and nothing is timed from them yet. A CKGR_MOR
write with the wrong KEY is ignored, as documented. Unlisted registers trap.
"""
from __future__ import annotations

from ..bus import Peripheral

SCER, SCDR, SCSR = 0x00, 0x04, 0x08
PCER0, PCDR0, PCSR0 = 0x10, 0x14, 0x18
MOR, MCFR, PLLAR, MCKR = 0x20, 0x24, 0x28, 0x30
SR = 0x68
WPMR = 0xE4
PCER1, PCDR1, PCSR1 = 0x100, 0x104, 0x108
PCR = 0x10C

MOSCXTEN, MOSCXTBY, MOSCRCEN = 1 << 0, 1 << 1, 1 << 3
MOR_KEY = 0x37


class PMC(Peripheral):
    NAME = 'PMC'
    SIZE = 0x200
    EVIDENCE = 'SAM4E / SAM E70 datasheet PMC chapter; Cobalt 2.1 ASF pmc_switch_mainck_to_xtal() sequence.'

    def __init__(self, machine, base, has_pcr: bool = False):
        super().__init__(machine)
        self.BASE = base
        self.has_pcr, self.pcr_pid, self.gclk = has_pcr, 0, {}
        # Reset values from the datasheet register summaries (MOR: internal RC enabled; MCKR: main clock).
        self.reg = {MOR: MOSCRCEN, PLLAR: 0x00003F00, MCKR: 0x00000001, SCSR: 0, PCSR0: 0, PCSR1: 0, WPMR: 0}
        self.ignored_writes = 0

    def status(self) -> int:
        mor, pllar = self.reg[MOR], self.reg[PLLAR]
        sr = (1 << 3) | (1 << 7) | (1 << 16)
        if mor & (MOSCXTEN | MOSCXTBY):
            sr |= 1 << 0
        if (pllar >> 16) & 0x7FF:
            sr |= 1 << 1
        if mor & MOSCRCEN:
            sr |= 1 << 17
        return sr

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == SR:
            return self.status()
        if offset == PCR and self.has_pcr:
            pid = self.pcr_pid
            st = self.reg[PCSR0] if pid < 32 else self.reg[PCSR1]
            return pid | self.gclk.get(pid, 0) | ((st >> (pid % 32) & 1) << 28)
        if offset in (MOR, PLLAR, MCKR, SCSR, PCSR0, PCSR1, WPMR):
            return self.reg[offset]
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == MOR:
            if (value >> 16) & 0xFF != MOR_KEY:
                self.ignored_writes += 1        # documented: wrong KEY aborts the write
            else:
                self.reg[MOR] = value & ~(0xFF << 16)
            return True
        if offset == PCR and self.has_pcr:
            pid = value & 0x7F
            if pid > 63:
                return False
            self.pcr_pid = pid
            if value & (1 << 12):                   # CMD: write configuration
                self.gclk[pid] = value & 0x2FF00700
                bank, bit = (PCSR0, pid) if pid < 32 else (PCSR1, pid - 32)
                if value & (1 << 28):
                    self.reg[bank] |= 1 << bit
                else:
                    self.reg[bank] &= ~(1 << bit)
            return True
        if offset in (PLLAR, MCKR, WPMR):
            self.reg[offset] = value
            return True
        for en, dis, st in ((SCER, SCDR, SCSR), (PCER0, PCDR0, PCSR0), (PCER1, PCDR1, PCSR1)):
            if offset == en:
                self.reg[st] |= value
                return True
            if offset == dis:
                self.reg[st] &= ~value
                return True
        return False

    def mck_hz(self, crystal_hz=12_000_000):
        """Master clock implied by the configuration, assuming the crystal frequency (12 MHz is inferred)."""
        mckr, pllar = self.reg[MCKR], self.reg[PLLAR]
        css = mckr & 3
        if css == 1:      # main clock: crystal if MOSCSEL, else the RC oscillator selected by MOSCRCF
            src = crystal_hz if self.reg[MOR] & (1 << 24) else {0: 4e6, 1: 8e6, 2: 12e6}.get((self.reg[MOR] >> 4) & 7)
            if src is None:
                return None
        elif css == 2:
            mula, diva = (pllar >> 16) & 0x7FF, pllar & 0xFF
            if not (mula and diva):
                return None
            src = crystal_hz * (mula + 1) / diva
        else:
            return None
        pres = (mckr >> 4) & 7
        div = 3 if pres == 7 else 1 << pres
        mdiv = {0: 1, 1: 2, 2: 4, 3: 3}[(mckr >> 8) & 3] if self.has_pcr else 1
        return src / div / mdiv

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', ckgr_mor=f'{self.reg[MOR]:#x}', ckgr_pllar=f'{self.reg[PLLAR]:#x}',
                 pmc_mckr=f'{self.reg[MCKR]:#x}', mck_hz_if_12mhz_crystal=self.mck_hz(), pcsr0=f'{self.reg[PCSR0]:#x}', pcsr1=f'{self.reg[PCSR1]:#x}',
                 ignored_mor_writes=self.ignored_writes)
        return d
