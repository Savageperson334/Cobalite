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
  LOCKU   (bit 6)  SAM E70 only: set when the UTMI PLL is enabled (CKGR_UCKR.UPLLEN, bit 16)
  PCKRDYx (bits 8-15) set while programmable clock x is enabled in PMC_SCSR (bit 8 + x); switching delays
                   are not modelled
PMC_SCER/PMC_SCDR (+0x00/+0x04) are write-only. The master's programmable-clock routine (0x411A80) reads
PMC_SCER anyway and waits for PCKRDY only if the read is non-zero. The datasheet gives no read value; 0 is
returned and each such read is counted (write_only_reads). Either value leads to the same state here, because
PCKRDYx follows the enable in PMC_SCSR.
PMC_PCKx (+0x40 + 4x; SAM E70 PCK0-7: CSS 2:0, PRES 11:4; SAM4E PCK0-2: CSS 2:0, PRES 6:4): stored; the
output frequency implied by CSS/PRES is reported, since a programmable clock on a pin is a candidate source
for clocks another processor sees (which pin and where it goes is board wiring, not assumed here).
CKGR_UCKR (+0x1C, SAM E70 only): UPLLEN 16, UPLLCOUNT 23:20; stored. The master enables the UTMI (USB) PLL.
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
UCKR, MOR, MCFR, PLLAR, MCKR = 0x1C, 0x20, 0x24, 0x28, 0x30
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
        self.reg = {MOR: MOSCRCEN, PLLAR: 0x00003F00, MCKR: 0x00000001, SCSR: 0, PCSR0: 0, PCSR1: 0, WPMR: 0, UCKR: 0}
        self.ignored_writes = 0
        self.pck = {}
        self.usb = 0
        self.fast_startup = {0x70: 0, 0x74: 0}
        self.write_only_reads = 0

    def status(self) -> int:
        mor, pllar = self.reg[MOR], self.reg[PLLAR]
        sr = (1 << 3) | (1 << 7) | (1 << 16)
        if mor & (MOSCXTEN | MOSCXTBY):
            sr |= 1 << 0
        if (pllar >> 16) & 0x7FF:
            sr |= 1 << 1
        if mor & MOSCRCEN:
            sr |= 1 << 17
        if self.has_pcr and self.reg[UCKR] & (1 << 16):
            sr |= 1 << 6
        sr |= self.reg[SCSR] & (0xFF00 if self.has_pcr else 0x700)
        return sr

    def pck_count(self):
        return 8 if self.has_pcr else 3

    def pck_hz(self, x):
        v = self.pck.get(x, 0)
        css = v & 7
        pres = (v >> 4) & (0xFF if self.has_pcr else 7)
        div = pres + 1 if self.has_pcr else 1 << pres
        mck = self.mck_hz()
        src = {0: 32768, 1: (12e6 if self.reg[MOR] & (1 << 24) else None), 4: mck}.get(css)
        if css == 2 and mck:
            mula, diva = (self.reg[PLLAR] >> 16) & 0x7FF, self.reg[PLLAR] & 0xFF
            src = 12e6 * (mula + 1) / diva if diva else None
        if css == 3 and self.has_pcr and self.reg[UCKR] & (1 << 16):
            src = 480e6
        return src / div if src else None

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == SR:
            return self.status()
        if offset in (SCER, SCDR):
            self.write_only_reads += 1
            return 0
        if offset == PCR and self.has_pcr:
            pid = self.pcr_pid
            st = self.reg[PCSR0] if pid < 32 else self.reg[PCSR1]
            return pid | self.gclk.get(pid, 0) | ((st >> (pid % 32) & 1) << 28)
        if offset in (MOR, PLLAR, MCKR, SCSR, PCSR0, PCSR1, WPMR) or (offset == UCKR and self.has_pcr):
            return self.reg[offset]
        if 0x40 <= offset < 0x40 + 4 * self.pck_count():
            return self.pck.get((offset - 0x40) // 4, 0)
        if offset == 0x38:
            return self.usb
        if offset in (0x70, 0x74):
            return self.fast_startup[offset]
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
        if offset in (PLLAR, MCKR, WPMR) or (offset == UCKR and self.has_pcr):
            self.reg[offset] = value
            return True
        if 0x40 <= offset < 0x40 + 4 * self.pck_count():
            self.pck[(offset - 0x40) // 4] = value
            return True
        if offset == 0x38:
            self.usb = value                # PMC_USB: USBS bit 0, USBDIV 11:8 (stored; the USB clock is reported)
            return True
        if offset in (0x70, 0x74):
            self.fast_startup[offset] = value   # PMC_FSMR / PMC_FSPR: wake-up sources from wait mode (stored)
            return True
        if offset == 0x78:
            return True                     # PMC_FOCR: clears the oscillator-fault flag, which never sets here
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
                 ignored_mor_writes=self.ignored_writes, write_only_reads=self.write_only_reads,
                 programmable_clocks={f'PCK{x}': {'register': f'{v:#x}', 'enabled': bool(self.reg[SCSR] >> (8 + x) & 1),
                                                  'hz_if_12mhz_crystal': self.pck_hz(x)} for x, v in sorted(self.pck.items())})
        return d
