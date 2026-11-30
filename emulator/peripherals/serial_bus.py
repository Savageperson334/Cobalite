"""PWM and TWIHS (I2C) controllers.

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


SPI, SPI with PDC and QSPI live in spi.py (timed, full-duplex, master and slave mode).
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
    """SAM E70 TWIHS in master mode (datasheet TWIHS chapter: CR START 0, STOP 1, MSEN 2, MSDIS 3, SWRST 7;
    MMR IADRSZ 9:8, MREAD 12, DADR 22:16; SR TXCOMP 0, RXRDY 1, TXRDY 2, NACK 8).

    Transfers complete at once (no bus timing). A write transfer starts when THR is written: the device sees
    a start, its address, the IADRSZ internal-address bytes (IADR, most significant first), then each THR
    byte; CR.STOP ends it. A read transfer starts with CR.START and MREAD set: the internal-address bytes go
    out as a write phase, then the device supplies bytes through RHR; a STOP requested before the last byte
    is read ends the transfer when that byte is read. TXCOMP is clear while a transfer is open. The devices
    on a bus are board knowledge (Board.i2c): a transfer to an address with no modelled device stops the run
    (the real controller would see NACK only if nothing is there, which is unknown)."""
    NAME = 'TWIHS'
    SIZE = 0x100
    EVIDENCE = 'SAM E70 datasheet TWIHS chapter; Cobalt 2.1 master initialises TWIHS0.'
    STORED = {0x04: 'MMR', 0x08: 'SMR', 0x0C: 'IADR', 0x10: 'CWGR', 0x44: 'FILTR', 0x4C: 'SWMR', 0xE4: 'WPMR'}

    def __init__(self, machine, name, base, irq):
        super().__init__(machine)
        self.NAME, self.BASE, self.irq = name, base, irq
        self.devices = getattr(self, 'devices', {})
        self.reg = {off: 0 for off in self.STORED}
        self.imr = 0
        self.master = False
        self.transfers = getattr(self, 'transfers', [])
        self.open = None                  # (device, read) while a transfer is open
        self.rhr, self.rxrdy, self.stop_pending, self.nack = 0, False, False, False

    def attach(self, address, device):
        self.devices[address] = device

    def _mmr(self):
        mmr = self.reg[0x04]
        return (mmr >> 16) & 0x7F, bool(mmr >> 12 & 1), (mmr >> 8) & 3

    def _begin(self, read):
        dadr, _, iadrsz = self._mmr()
        dev = self.devices.get(dadr)
        rec = {'device': f'{dadr:#04x}', 'read': read,
               'internal_address': f'{self.reg[0x0C]:#x}' if iadrsz else None, 'bytes': []}
        if len(self.transfers) < 256:
            self.transfers.append(rec)
        if dev is None:
            raise Trap(f'{self.NAME} I2C {"read from" if read else "write to"} device {dadr:#04x}'
                       f'{f" (internal address {self.reg[0x0C]:#x})" if iadrsz else ""}: the device on this bus is not modelled',
                       _pc(self.machine))
        dev.start(False, address=dadr)
        for k in range(iadrsz - 1, -1, -1):
            dev.write_byte((self.reg[0x0C] >> (8 * k)) & 0xFF)
        if read:
            dev.start(True, address=dadr)
        self.open, self._rec = (dev, read), rec

    def _end(self):
        if self.open:
            self.open[0].stop()
        self.open, self.rxrdy, self.stop_pending = None, False, False

    def _fetch(self):
        self.rhr = self.open[0].read_byte()
        self._rec['bytes'].append(self.rhr)
        self.rxrdy = True

    def status(self, peek=False):
        sr = int(self.open is None) | int(self.rxrdy) << 1 | int(self.master and not (self.open and self.open[1])) << 2
        sr |= int(self.nack) << 8
        if not peek:
            self.nack = False
        return sr

    def _irq(self):
        exc = getattr(self.machine, 'exceptions', None)
        if exc is not None:
            exc.set_line(self.irq, bool(self.status(peek=True) & self.imr))

    def read(self, offset, size):
        if size != 4:
            return None
        if offset in self.reg:
            return self.reg[offset]
        if offset == 0x20:
            v = self.status()
            self._irq()
            return v
        if offset == 0x2C:
            return self.imr
        if offset == 0x30:
            v = self.rhr
            if self.open and self.open[1] and self.rxrdy:
                if self.stop_pending:
                    self._end()
                else:
                    self._fetch()
            else:
                self.rxrdy = False
            self._irq()
            return v
        return None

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
            if self.master and value & 0x1:
                _, mread, _ = self._mmr()
                if self.open:
                    self._end()                    # repeated start closes the previous transfer
                if mread:
                    self._begin(True)
                    self._fetch()
            if self.master and value & 0x2:
                if self.open and self.open[1]:
                    self.stop_pending = True
                else:
                    self._end()
            self._irq()
            return True
        if offset in self.reg:
            self.reg[offset] = value
            return True
        if offset == 0x24:
            self.imr |= value
            self._irq()
            return True
        if offset == 0x28:
            self.imr &= ~value
            self._irq()
            return True
        if offset == 0x34:
            if not self.master:
                return True              # THR loaded with master mode off: no transfer starts
            if self.open is None:
                self._begin(False)
            self.open[0].write_byte(value & 0xFF)
            self._rec['bytes'].append(value & 0xFF)
            self._irq()
            return True
        return False

    def describe(self):
        d = super().describe()
        cwgr = self.reg[0x10]
        d.update(base=f'{self.BASE:#010x}', master_enabled=self.master, cwgr=f'{cwgr:#x}',
                 devices={f'{a:#04x}': type(x).__name__ for a, x in self.devices.items()},
                 transfer_count=len(self.transfers),
                 transfers=[dict(t, bytes=bytes(t['bytes']).hex()) for t in self.transfers[:24]])
        for x in {id(x): x for x in self.devices.values()}.values():
            if hasattr(x, 'describe'):
                d[f'device_{type(x).__name__}'] = x.describe()
        return d
