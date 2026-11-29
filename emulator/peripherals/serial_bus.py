"""PWM, TWIHS (I2C) and SPI controllers.

PWM, SAM4E (0x40000000, PID 36). Evidence: SAM4E datasheet PWM chapter; Cobalt 2.1 panel writes PWM_DIS.
Registers: CLK (+0x00), ENA/DIS/SR (+0x04/+0x08/+0x0C), IER1/IDR1/IMR1/ISR1 (+0x10..+0x1C), SCM and the
other global registers (+0x20..+0x13C) as storage, per-channel CMR/CDTY/CDTYUPD/CPRD/CPRDUPD/CCNT/DT/DTUPD
at +0x200 + 0x20 * channel, and CMUPD / CAE (SAM4E additional edge) at +0x400 / +0x404 + 0x20 * channel.
Observed firmware quirk: the panel's pwm_channel_init() computes the CAE address as 0x404 + 0x100 * channel
(it reuses channel * 8, a bit offset), so for channels 1-3 it writes reserved offsets 0x504/0x604/0x704.
Reserved offsets in the block (0x480-0x7FF) ignore writes and read 0, as reserved registers do; such writes
are counted. No waveform is generated; the duty cycle (CDTY/CPRD) per enabled channel is
reported. ISR1 reads 0 (no counter events).

TWIHS (I2C master), SAM E70 (TWIHS0 0x40018000 PID 19, TWIHS1 0x4001C000 PID 20, TWIHS2 0x40060000 PID 41).
Evidence: SAM E70 datasheet TWIHS chapter; Cobalt 2.1 master writes TWIHS0_IDR = 0xFFFFFFFF.
Registers: CR (+0x00: START 0, STOP 1, MSEN 2, MSDIS 3, SVEN 4, SVDIS 5, SWRST 7), MMR (+0x04: DADR 22:16,
MREAD 12, IADRSZ 9:8), SMR (+0x08), IADR (+0x0C), CWGR (+0x10), SR (+0x20: TXCOMP 0, RXRDY 1, TXRDY 2,
NACK 8), IER/IDR/IMR (+0x24..+0x2C), RHR (+0x30), THR (+0x34), FILTR (+0x44), WPMR (+0xE4).
Semantics: configuration is stored. A transfer starts with CR.START (reads) or a THR write (writes) while
master mode is enabled; it is logged (device address, direction, internal address, byte) and, because what
answers on the bus is board knowledge, stops the run naming the device address. No reply is invented. Reading
RHR with no transfer in progress returns its reset value 0 (ASF's twihs_master_init() does this dummy read).

SPI master, SAM E70 (SPI0 0x40008000 PID 21, SPI1 0x40058000 PID 42). Evidence: SAM E70 datasheet SPI
chapter; Cobalt 2.1 slave writes SPI0_CR = SPIDIS. Registers: CR (+0x00: SPIEN 0, SPIDIS 1, SWRST 7,
LASTXFER 24), MR (+0x04), RDR (+0x08), TDR (+0x0C), SR (+0x10: RDRF 0, TDRE 1, TXEMPTY 9, SPIENS 16),
IER/IDR/IMR (+0x14..+0x1C), CSR0-3 (+0x30..+0x3C), WPMR (+0xE4). Semantics: TDR writes are logged with the
selected chip select and complete instantly (TDRE/TXEMPTY stay set, RDRF sets). The byte shifted in from the
device is board knowledge: reading RDR traps in the strict profile; the assumed profile returns 0xFF
(MISO_IDLE_HIGH, a released data line). DMA (XDMAC) transfers are not modelled.

SPI with PDC, SAM4E (SPI 0x40088000, PID 19). Evidence: SAM4E datasheet SPI and PDC chapters; Cobalt 2.1 panel
resets SPI after timer set-up. Same registers as above plus SR ENDRX 4, ENDTX 5, RXBUFF 6, TXBUFE 7 and the
PDC channel at +0x100. Transmit PDC transfers move the whole buffer at once (8-bit frames read bytes,
9-16-bit frames read halfwords). Each transmitted frame is logged with a snapshot of the PIOA-E output
latches, so a display's data/command select line can be recovered later. Receive PDC data is device data:
strict traps, assumed writes 0xFF (MISO_IDLE_HIGH).

QSPI, SAM E70 (0x4007C000, PID 43). Evidence: SAM E70 datasheet QSPI chapter; Cobalt 2.1 master writes
QSPI_CR = QSPIDIS. Registers: CR (+0x00), MR (+0x04: SMM bit 0 serial-memory mode), RDR/TDR (+0x08/+0x0C),
SR (+0x10), IER/IDR/IMR (+0x14..+0x1C), SCR (+0x20), IAR (+0x30), ICR (+0x34: INST 7:0, OPT 23:16), IFR
(+0x38), SMR/SKR (+0x40/+0x44), WPMR (+0xE4, key "QSP"). Configuration is stored. The external flash device is
not modelled, so the first instruction frame (serial-memory mode) or data transfer (SPI mode) stops the run
and names the instruction code; nothing is read from an imaginary flash chip.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap


def _pc(m):
    return m.bus.pc if m else None


class PWM(Peripheral):
    NAME = 'PWM'
    BASE = 0x40000000
    SIZE = 0x800
    EVIDENCE = 'SAM4E datasheet PWM chapter; Cobalt 2.1 panel writes PWM_DIS.'

    def __init__(self, machine, channels=4):
        super().__init__(machine)
        self.channels = channels
        self.enabled = 0
        self.reg = {}
        self.imr = 0
        self.reserved_writes = []

    def _storage(self, offset):
        return (offset == 0x00 or 0x20 <= offset < 0x140 or 0x200 <= offset < 0x200 + 0x20 * self.channels
                or (0x400 <= offset < 0x400 + 0x20 * self.channels and offset % 0x20 in (0, 4)))

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x0C:
            return self.enabled
        if offset == 0x18:
            return self.imr
        if offset == 0x1C:
            return 0
        if self._storage(offset):
            return self.reg.get(offset, 0)
        if 0x480 <= offset < 0x800:
            return 0
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if 0x480 <= offset < 0x800 and not self._storage(offset):
            self.reserved_writes.append((offset, value))
            return True
        mask = (1 << self.channels) - 1
        if offset == 0x04:
            self.enabled |= value & mask
        elif offset == 0x08:
            self.enabled &= ~value
        elif offset == 0x10:
            self.imr |= value
        elif offset == 0x14:
            self.imr &= ~value
        elif self._storage(offset):
            self.reg[offset] = value
        else:
            return False
        return True

    def describe(self):
        d = super().describe()
        duty = {}
        for ch in range(self.channels):
            prd = self.reg.get(0x20C + 0x20 * ch, 0)
            if prd:
                duty[ch] = round(self.reg.get(0x204 + 0x20 * ch, 0) / prd, 4)
        d.update(enabled_channels=[c for c in range(self.channels) if self.enabled >> c & 1], duty_cycle=duty,
                 reserved_writes=[f'{o:#x}={v:#x}' for o, v in self.reserved_writes[:8]])
        return d


class TWIHS(Peripheral):
    NAME = 'TWIHS'
    SIZE = 0x100
    EVIDENCE = 'SAM E70 datasheet TWIHS chapter; Cobalt 2.1 master initialises TWIHS0.'
    STORED = {0x04: 'MMR', 0x08: 'SMR', 0x0C: 'IADR', 0x10: 'CWGR', 0x44: 'FILTR', 0x4C: 'SWMR', 0xE4: 'WPMR'}

    def __init__(self, machine, name, base, irq):
        super().__init__(machine)
        self.NAME, self.BASE, self.irq = name, base, irq
        self.reg = {off: 0 for off in self.STORED}
        self.imr = 0
        self.master = False
        self.transfers = []

    def read(self, offset, size):
        if size != 4:
            return None
        if offset in self.reg:
            return self.reg[offset]
        if offset == 0x20:
            return 0x1 | 0x4 if self.master else 0x1     # idle: TXCOMP; TXRDY once master mode is on
        if offset == 0x2C:
            return self.imr
        if offset == 0x30:
            return 0
        return None

    def _transfer(self, op, data=None):
        mmr = self.reg[0x04]
        dadr, mread, iadrsz = (mmr >> 16) & 0x7F, bool(mmr >> 12 & 1), (mmr >> 8) & 3
        self.transfers.append({'device': f'{dadr:#04x}', 'read': mread, 'internal_address': f'{self.reg[0x0C]:#x}' if iadrsz else None,
                               'op': op, 'data': data})
        raise Trap(f'{self.NAME} I2C {"read from" if mread else "write to"} device {dadr:#04x}'
                   f'{f" (internal address {self.reg[0x0C]:#x})" if iadrsz else ""}: the device on this bus is not modelled',
                   _pc(self.machine))

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 0x80:
                self.__init__(self.machine, self.NAME, self.BASE, self.irq)
                return True
            if value & 0x4:
                self.master = True
            if value & 0x8:
                self.master = False
            if value & 0x1 and self.master:
                self._transfer('start')
            return True
        if offset in self.reg:
            self.reg[offset] = value
            return True
        if offset == 0x24:
            self.imr |= value
            return True
        if offset == 0x28:
            self.imr &= ~value
            return True
        if offset == 0x34:
            if not self.master:
                return True              # THR loaded with master mode off: no transfer starts
            self._transfer('write', f'{value & 0xFF:#04x}')
        return False

    def describe(self):
        d = super().describe()
        cwgr = self.reg[0x10]
        d.update(base=f'{self.BASE:#010x}', master_enabled=self.master, cwgr=f'{cwgr:#x}', transfers=self.transfers[:16])
        return d


class SPI(Peripheral):
    NAME = 'SPI'
    SIZE = 0x200
    has_pdc = False
    EVIDENCE = 'SAM E70 datasheet SPI chapter; Cobalt 2.1 slave initialises SPI0.'

    def __init__(self, machine, name, base, irq):
        super().__init__(machine)
        self.NAME, self.BASE, self.irq = name, base, irq
        self.mr = self.imr = 0
        self.csr = [0, 0, 0, 0]
        self.enabled = False
        self.wpmr = 0
        self.rdrf = False
        self.tx = []               # (chip select, value, output latches A-E)
        self.pdc = {o: 0 for o in range(0x100, 0x120, 4)}
        self.rx_pending = 0
        self.pdc_rx = self.pdc_tx = False

    def _latches(self):
        pio = getattr(self.machine, 'pio', None) or []
        return tuple(p.odsr for p in pio)

    dma_tx_id = dma_rx_id = None

    def dma_tx(self, data: bytes, width: int):
        if not self.enabled:
            raise Trap(f'{self.NAME}: DMA transmit while SPI is disabled', _pc(self.machine))
        latches = self._latches()
        for i in range(0, len(data), width):
            v = int.from_bytes(data[i:i + width], 'little')
            self.tx.append((self._pcs(v), v & 0xFFFF, latches))
        self.rx_pending += len(data) // width
        xd = getattr(self.machine, 'xdmac', None)
        if xd is not None and self.dma_rx_id is not None:
            xd.request(self.dma_rx_id)

    def dma_rx(self, n: int) -> bytes:
        k = min(n, self.rx_pending)
        self.rx_pending -= k
        return bytes(self._miso() for _ in range(k))

    def _miso(self):
        board = getattr(self.machine, 'board', None)
        if board is not None and board.float_low:
            board.used['MISO_IDLE_HIGH'] += 1
            return 0xFF
        raise Trap(f'{self.NAME}: data received from the SPI device is not modelled', _pc(self.machine))

    def _run_pdc(self):
        if not (self.has_pdc and self.enabled and self.pdc_tx):
            return
        uc, p = self.machine.cpu.uc, self.pdc
        wide = any((c >> 4) & 0xF for c in self.csr)          # BITS field: 0 = 8-bit frames
        while p[0x10C]:
            n, addr = p[0x10C], p[0x108]
            step = 2 if wide else 1
            try:
                raw = bytes(uc.mem_read(addr, n * step))
            except Exception:
                raise Trap(f'{self.NAME} PDC transmit from unmapped memory {addr:#010x}', _pc(self.machine))
            latches = self._latches()
            for i in range(n):
                v = int.from_bytes(raw[i * step:(i + 1) * step], 'little')
                self.tx.append((self._pcs(v), v, latches))
            if self.pdc_rx and p[0x104]:
                k = min(n, p[0x104])
                uc.mem_write(p[0x100], bytes([self._miso()]) * (k * step))
                p[0x100] += k * step
                p[0x104] -= k
            p[0x108], p[0x10C] = addr + n * step, 0
            if p[0x11C]:
                p[0x108], p[0x10C], p[0x11C] = p[0x118], p[0x11C], 0

    def _pcs(self, tdr):
        mr = self.mr
        field = (tdr >> 16) & 0xF if mr & 0x2 else (mr >> 16) & 0xF     # PS: variable peripheral select
        for cs in range(4):
            if not field >> cs & 1:
                return cs
        return None

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x04:
            return self.mr
        if offset == 0x10:
            sr = int(self.rdrf) | 0x2 | 0x200 | (int(self.enabled) << 16)
            if self.has_pdc:
                p = self.pdc
                sr |= (0x10 if p[0x104] == 0 else 0) | (0x20 if p[0x10C] == 0 else 0)
                sr |= (0x40 if p[0x104] == 0 and p[0x114] == 0 else 0) | (0x80 if p[0x10C] == 0 and p[0x11C] == 0 else 0)
            return sr
        if self.has_pdc and offset in self.pdc:
            return self.pdc[offset]
        if self.has_pdc and offset == 0x124:
            return int(self.pdc_rx) | int(self.pdc_tx) << 8
        if offset == 0x1C:
            return self.imr
        if 0x30 <= offset < 0x40:
            return self.csr[(offset - 0x30) // 4]
        if offset == 0xE4:
            return self.wpmr
        if offset == 0x08:
            self.rdrf = False
            return self._miso()
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 0x80:
                self.__init__(self.machine, self.NAME, self.BASE, self.irq)
            if value & 0x1:
                self.enabled = True
            if value & 0x2:
                self.enabled = False
            return True
        if offset == 0x04:
            self.mr = value
            return True
        if offset == 0x0C:
            if not self.enabled:
                raise Trap(f'{self.NAME} TDR written while SPI is disabled', _pc(self.machine))
            self.tx.append((self._pcs(value), value & 0xFFFF, self._latches()))
            self.rdrf = True
            return True
        if self.has_pdc and offset in self.pdc:
            self.pdc[offset] = value & (0xFFFF if offset in (0x104, 0x10C, 0x114, 0x11C) else 0xFFFFFFFF)
            self._run_pdc()
            return True
        if self.has_pdc and offset == 0x120:
            if value & 0x1:
                self.pdc_rx = True
            if value & 0x2:
                self.pdc_rx = False
            if value & 0x100:
                self.pdc_tx = True
            if value & 0x200:
                self.pdc_tx = False
            self._run_pdc()
            return True
        if offset == 0x14:
            self.imr |= value
            return True
        if offset == 0x18:
            self.imr &= ~value
            return True
        if 0x30 <= offset < 0x40:
            self.csr[(offset - 0x30) // 4] = value
            return True
        if offset == 0xE4:
            if value >> 8 == 0x535049:                          # "SPI"
                self.wpmr = value & 1
            return True
        return False

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', enabled=self.enabled, mode=f'{self.mr:#x}',
                 chip_selects=[f'{c:#x}' for c in self.csr], tx_words=len(self.tx),
                 tx_preview=[f'cs{c}:{v:#x}' for c, v, _ in self.tx[:24]])
        return d


class SPIWithPDC(SPI):
    has_pdc = True
    EVIDENCE = 'SAM4E datasheet SPI/PDC chapters; Cobalt 2.1 panel resets SPI.'


class QSPI(Peripheral):
    NAME = 'QSPI'
    BASE = 0x4007C000
    SIZE = 0x100
    EVIDENCE = 'SAM E70 datasheet QSPI chapter; Cobalt 2.1 master writes QSPI_CR = QSPIDIS.'
    STORED = {0x04: 'MR', 0x20: 'SCR', 0x30: 'IAR', 0x34: 'ICR', 0x40: 'SMR', 0x44: 'SKR'}

    def __init__(self, machine):
        super().__init__(machine)
        self.reg = {o: 0 for o in self.STORED}
        self.enabled = False
        self.imr = self.wpmr = self.ifr = 0

    def read(self, offset, size):
        if size != 4:
            return None
        if offset in self.reg:
            return self.reg[offset]
        if offset == 0x38:
            return self.ifr
        if offset == 0x10:
            return 0x2 | 0x4 | (int(self.enabled) << 24)     # TDRE, TXEMPTY, QSPIENS; no instruction pending
        if offset == 0x1C:
            return self.imr
        if offset == 0xE4:
            return self.wpmr
        if offset == 0x08:
            raise Trap('QSPI RDR read: the external serial flash is not modelled', _pc(self.machine))
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 0x80:
                self.__init__(self.machine)
            if value & 0x1:
                self.enabled = True
            if value & 0x2:
                self.enabled = False
            return True
        if offset in self.reg:
            self.reg[offset] = value
            return True
        if offset == 0x38:
            self.ifr = value
            if self.enabled and self.reg[0x04] & 1:
                inst = self.reg[0x34] & 0xFF
                raise Trap(f'QSPI instruction frame {inst:#04x} (IFR {value:#x}, IAR {self.reg[0x30]:#x}): the external '
                           'serial flash is not modelled', _pc(self.machine))
            return True
        if offset == 0x0C:
            raise Trap(f'QSPI SPI-mode transfer {value:#x}: the external device is not modelled', _pc(self.machine))
        if offset == 0x14:
            self.imr |= value
            return True
        if offset == 0x18:
            self.imr &= ~value
            return True
        if offset == 0xE4:
            if value >> 8 == 0x515350:                          # "QSP"
                self.wpmr = value & 1
            return True
        return False

    def describe(self):
        d = super().describe()
        d.update(enabled=self.enabled, mode=f'{self.reg[0x04]:#x}', scr=f'{self.reg[0x20]:#x}', icr=f'{self.reg[0x34]:#x}',
                 ifr=f'{self.ifr:#x}')
        return d
