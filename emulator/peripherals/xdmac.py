"""Extensible DMA Controller (XDMAC), SAM E70 family: 0x40078000, PID/IRQ 58, 24 channels.

Evidence: SAM E70/S70/V70/V71 datasheet XDMAC chapter (register map, linked-list descriptor views 0-3,
peripheral hardware request table). Observed in Cobalt 2.1: master and slaves enable PID 58 and then read a
channel's XDMAC_CISx to clear it, as Atmel's driver does.

Global registers: GTYPE (+0x00, read-only), GCFG (+0x04), GWAC (+0x08), GIE/GID/GIM/GIS (+0x0C..+0x18),
GE/GD/GS (+0x1C/+0x20/+0x24), GRS/GWS/GRWS/GRWR/GSWR/GSWS/GSWF (+0x28..+0x40).
Channel n at +0x50 + 0x40 * n: CIE/CID/CIM/CIS (+0x00..+0x0C; CIS BIS 0, LIS 1, DIS 2, FIS 3, RBEIS 4, WBEIS 5,
ROIS 6, clear on read), CSA/CDA (+0x10/+0x14), CNDA/CNDC (+0x18/+0x1C), CUBC/CBC (+0x20/+0x24), CC (+0x28:
TYPE 0, DSYNC 4, SWREQ 6, MEMSET 7, DWIDTH 12:11, SAM 17:16, DAM 19:18, PERID 30:24), CDS_MSP/CSUS/CDUS.
Descriptor UBC word: UBLEN 23:0, NDE 24, NSEN 25, NDEN 26, NVIEW 28:27; views 0-3 as in the datasheet.

Semantics and limits:
  * Memory-to-memory channels run to completion as soon as they are enabled (no bus timing).
  * Peripheral-synchronised channels move data when the peripheral asks. SPI, QSPI, SSC and UART/USART channels
    move one data unit per request: a transmit request while the transmit holding register is free, a
    receive request while received data is waiting, so a block takes as long as its characters or frames on
    the line. A channel whose peripheral is not modelled stays enabled and waits, like hardware with no
    requests, and is listed as waiting; no data is invented.
  * Fixed and incrementing addressing only; stride modes (SAM/DAM 2-3), MEMSET mode, software requests
    (GSWR) and flush (GSWF) trap. Read/write suspend (GRS/GWS/GRWS/GRWR) is modelled per channel: a suspended
    channel moves no data until it is resumed; requests that arrive meanwhile are served on resume.
  * The single XDMAC interrupt line is any channel with (CIS & CIM) and its GIM bit set.
"""
from __future__ import annotations

import struct

from ..bus import Peripheral, Trap

CHANNELS = 24
ALL = (1 << CHANNELS) - 1
BIS, LIS, DIS = 1, 2, 4
WIDTH = {0: 1, 1: 2, 2: 4, 3: 8}
# SAM E70 XDMAC peripheral hardware request numbers (datasheet table "Peripheral Hardware Requests").
PERID_NAMES = {0: 'HSMCI', 1: 'SPI0 TX', 2: 'SPI0 RX', 3: 'SPI1 TX', 4: 'SPI1 RX', 5: 'QSPI TX', 6: 'QSPI RX',
               7: 'USART0 TX', 8: 'USART0 RX', 9: 'USART1 TX', 10: 'USART1 RX', 11: 'USART2 TX', 12: 'USART2 RX',
               13: 'PWM0', 14: 'TWIHS0 TX', 15: 'TWIHS0 RX', 16: 'TWIHS1 TX', 17: 'TWIHS1 RX', 18: 'TWIHS2 TX',
               19: 'TWIHS2 RX', 20: 'UART0 TX', 21: 'UART0 RX', 22: 'UART1 TX', 23: 'UART1 RX', 24: 'UART2 TX',
               25: 'UART2 RX', 26: 'UART3 TX', 27: 'UART3 RX', 28: 'UART4 TX', 29: 'UART4 RX', 30: 'DACC',
               32: 'SSC TX', 33: 'SSC RX', 34: 'PIOA', 35: 'AFEC0', 36: 'AFEC1', 37: 'AES TX', 38: 'AES RX',
               39: 'PWM1', 40: 'TC0', 41: 'TC1', 42: 'TC2', 43: 'TC3'}


class Channel:
    def __init__(self, x, n):
        self.x, self.n = x, n
        self.cim = self.cis = 0
        self.csa = self.cda = self.cnda = self.cndc = self.cubc = self.cbc = self.cc = 0
        self.cds_msp = self.csus = self.cdus = 0
        self.enabled = False
        self.blocks = self.bytes = 0
        self.waiting = None
        self.used_list = False

    # Configuration helpers -------------------------------------------------------------------------
    @property
    def width(self):
        return WIDTH[(self.cc >> 11) & 3]

    @property
    def peripheral(self):
        return bool(self.cc & 1)

    @property
    def to_peripheral(self):
        return bool(self.cc >> 4 & 1)

    @property
    def perid(self):
        return (self.cc >> 24) & 0x7F

    def _check(self):
        sam, dam = (self.cc >> 16) & 3, (self.cc >> 18) & 3
        if sam > 1 or dam > 1:
            raise Trap(f'XDMAC channel {self.n}: stride addressing (SAM {sam}, DAM {dam}) is not modelled', self.x.pc())
        if self.cc & 0x80:
            raise Trap(f'XDMAC channel {self.n}: MEMSET mode is not modelled', self.x.pc())

    def fetch(self, view):
        words = (3, 4, 5, 9)[view]
        try:
            d = struct.unpack('<%dI' % words, bytes(self.x.uc().mem_read(self.cnda & ~3, 4 * words)))
        except Exception:
            raise Trap(f'XDMAC channel {self.n}: descriptor at {self.cnda:#010x} is not in mapped memory', self.x.pc())
        nda, ubc = d[0], d[1]
        self.cubc = ubc & 0xFFFFFF
        nsen, nden = bool(ubc >> 25 & 1), bool(ubc >> 26 & 1)
        if view == 0:
            if nsen:
                self.csa = d[2]
            if nden:
                self.cda = d[2]
        else:
            if nsen:
                self.csa = d[2]
            if nden:
                self.cda = d[3]
            if view >= 2:
                self.cc = d[4]
            if view == 3:
                self.cbc, self.cds_msp, self.csus, self.cdus = d[5], d[6], d[7], d[8]
        self.cnda = nda
        self.cndc = (self.cndc & ~0x19) | (ubc >> 24 & 1) | (((ubc >> 27) & 3) << 3)

    # Execution -------------------------------------------------------------------------------------
    def enable(self):
        self.enabled, self.waiting, self._units = True, None, None
        self.used_list = bool(self.cndc & 1)
        if self.used_list:
            self.fetch((self.cndc >> 3) & 3)
        self.run()

    def _block_bytes(self):
        return self.cubc * (self.cbc + 1) * self.width

    def _finish_block(self):
        self.blocks += 1
        self.cis |= BIS
        if self.cndc & 1:
            self.fetch((self.cndc >> 3) & 3)
            return True
        if self.used_list:
            self.cis |= LIS
        self.enabled = False
        return False

    _units = None          # data units left in the current block (request-driven peripherals)
    _running = False

    def run(self, budget=4096):
        """Advance as far as data can move now. Re-entrant requests (a peripheral asking again while this
        channel is feeding it) are absorbed by the loop already running."""
        if self._running or self.x.is_suspended(self.n):
            return                          # a suspended channel moves no data (XDMAC_GRS/GWS)
        self._running = True
        try:
            self._run(budget)
        finally:
            self._running = False
        self.x.update_irq()

    def _run_units(self, target):
        """One data unit per peripheral request: transmit while the peripheral reports space (SPI TDRE),
        receive while it holds data (SPI RDRF). Returns True when the block finished and the channel goes on."""
        if self._units is None:
            self._units = self._block_bytes() // self.width
        w = self.width
        while self.enabled and self._units and target.dma_ready(self.perid):
            self._units -= 1
            if self.to_peripheral:
                v = int.from_bytes(self._read(self.csa, w), 'little')
                self._advance(w)
                target.dma_put(self.perid, v)
            else:
                v = target.dma_get(self.perid)
                self._write(self.cda, (v & ((1 << 8 * w) - 1)).to_bytes(w, 'little'))
                if (self.cc >> 18) & 3:
                    self.cda += w
                self.bytes += w
        if not self.enabled:
            return False
        if self._units:
            self.waiting = f'{PERID_NAMES.get(self.perid, self.perid)} request'
            return False
        self._units, self.waiting = None, None
        return self._finish_block()

    def _run(self, budget):
        while self.enabled and budget:
            budget -= 1
            self._check()
            if not self.peripheral:
                self._copy(self._block_bytes())
                if not self._finish_block():
                    break
                continue
            target = self.x.dma_target(self.perid)
            if target is None:
                self.waiting = PERID_NAMES.get(self.perid, f'PERID {self.perid}')
                break
            if hasattr(target, 'dma_ready'):
                if not self._run_units(target):
                    break
                continue
            if self.to_peripheral:
                n = self._block_bytes()
                data = self._read(self.csa, n)
                target.dma_tx(data, self.width)
                self._advance(n)
                if not self._finish_block():
                    break
            else:
                n = self._block_bytes()
                got = target.dma_rx(n)
                if not got:
                    self.waiting = f'{PERID_NAMES.get(self.perid)} data'
                    break
                self._write(self.cda, got)
                self.cda += len(got) if (self.cc >> 18) & 3 else 0
                self.bytes += len(got)
                if len(got) < n:
                    self.cubc -= len(got) // self.width
                    break
                if not self._finish_block():
                    break
        else:
            if self.enabled and not budget:
                raise Trap(f'XDMAC channel {self.n}: more than 4096 blocks without stopping (circular list?)', self.x.pc())

    def _read(self, addr, n):
        if not (self.cc >> 16) & 3:                         # fixed source: repeat one data unit
            unit = bytes(self.x.uc().mem_read(addr, self.width))
            return unit * (n // self.width)
        try:
            return bytes(self.x.uc().mem_read(addr, n))
        except Exception:
            raise Trap(f'XDMAC channel {self.n}: source {addr:#010x}+{n} not in mapped memory', self.x.pc())

    def _write(self, addr, data):
        try:
            if not (self.cc >> 18) & 3:
                self.x.uc().mem_write(addr, data[-self.width:])
            else:
                self.x.uc().mem_write(addr, data)
        except Exception:
            raise Trap(f'XDMAC channel {self.n}: destination {addr:#010x}+{len(data)} not in mapped memory', self.x.pc())

    def _advance(self, n):
        if (self.cc >> 16) & 3:
            self.csa += n
        self.bytes += n

    def _copy(self, n):
        self._write(self.cda, self._read(self.csa, n))
        self._advance(n)
        if (self.cc >> 18) & 3:
            self.cda += n

    def read(self, off):
        return {0x08: self.cim, 0x10: self.csa, 0x14: self.cda, 0x18: self.cnda, 0x1C: self.cndc, 0x20: self.cubc,
                0x24: self.cbc, 0x28: self.cc, 0x2C: self.cds_msp, 0x30: self.csus, 0x34: self.cdus}.get(off)

    def write(self, off, v):
        if off == 0x00:
            self.cim |= v & 0x7F
        elif off == 0x04:
            self.cim &= ~v
        elif off in (0x10, 0x14, 0x18, 0x1C, 0x20, 0x24, 0x28, 0x2C, 0x30, 0x34):
            setattr(self, {0x10: 'csa', 0x14: 'cda', 0x18: 'cnda', 0x1C: 'cndc', 0x20: 'cubc', 0x24: 'cbc',
                           0x28: 'cc', 0x2C: 'cds_msp', 0x30: 'csus', 0x34: 'cdus'}[off], v & 0xFFFFFFFF)
        else:
            return False
        self.x.update_irq()
        return True

    def describe(self):
        return {'channel': self.n, 'enabled': self.enabled, 'type': 'peripheral' if self.peripheral else 'memory',
                'peripheral': PERID_NAMES.get(self.perid) if self.peripheral else None,
                'direction': ('to peripheral' if self.to_peripheral else 'from peripheral') if self.peripheral else None,
                'width': self.width, 'blocks_done': self.blocks, 'bytes_moved': self.bytes, 'waiting_for': self.waiting,
                'interrupt_mask': f'{self.cim:#x}', 'linked_list': bool(self.cndc & 1)}


class XDMAC(Peripheral):
    NAME = 'XDMAC'
    BASE = 0x40078000
    SIZE = 0x1000
    EVIDENCE = 'SAM E70 datasheet XDMAC chapter; Cobalt 2.1 master and slaves enable PID 58 and clear channel status.'
    IRQ = 58

    def __init__(self, machine):
        super().__init__(machine)
        self.ch = [Channel(self, n) for n in range(CHANNELS)]
        self.gim = 0
        self.gcfg = self.gwac = 0
        self.rsus = self.wsus = 0          # per-channel read / write suspend (GRS/GWS/GRWS/GRWR)
        self.suspend_log = []

    def pc(self):
        return self.machine.bus.pc if self.machine else None

    def uc(self):
        return self.machine.cpu.uc

    def is_suspended(self, n):
        return bool((self.rsus | self.wsus) >> n & 1)

    def dma_target(self, perid):
        return getattr(self.machine, 'dma_targets', {}).get(perid)

    def request(self, perid):
        """A peripheral has data or space: let channels waiting on it move."""
        for c in self.ch:
            if c.enabled and c.peripheral and c.perid == perid:
                c.run()

    def update_irq(self):
        exc = getattr(self.machine, 'exceptions', None)
        if exc is not None:
            live = any(c.cis & c.cim and self.gim >> c.n & 1 for c in self.ch)
            exc.set_line(self.IRQ, live)

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x00:
            return (CHANNELS - 1) | (32 << 5) | (43 << 16)       # NB_CH, FIFO_SZ, NB_REQ - 1 (datasheet)
        if offset in (0x04, 0x08):
            return self.gcfg if offset == 0x04 else self.gwac
        if offset == 0x14:
            return self.gim
        if offset == 0x18:
            return sum(1 << c.n for c in self.ch if c.cis & c.cim)
        if offset == 0x24:
            return sum(1 << c.n for c in self.ch if c.enabled)
        if offset == 0x28:
            return self.rsus
        if offset == 0x2C:
            return self.wsus
        if 0x50 <= offset < 0x50 + 0x40 * CHANNELS:
            c = self.ch[(offset - 0x50) // 0x40]
            off = (offset - 0x50) % 0x40
            if off == 0x0C:
                v, c.cis = c.cis, 0
                self.update_irq()
                return v
            return c.read(off)
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset in (0x04, 0x08):
            setattr(self, 'gcfg' if offset == 0x04 else 'gwac', value)
            return True
        if offset == 0x0C:
            self.gim |= value
            self.update_irq()
            return True
        if offset == 0x10:
            self.gim &= ~value
            self.update_irq()
            return True
        if offset == 0x1C:
            for c in self.ch:
                if value >> c.n & 1 and not c.enabled:
                    c.enable()
            return True
        if offset == 0x20:
            for c in self.ch:
                if value >> c.n & 1 and c.enabled:
                    c.enabled = False
                    c.cis |= DIS
            self.update_irq()
            return True
        if offset in (0x28, 0x2C, 0x30, 0x34):
            # GRS / GWS: read / write suspend bits (read-write); GRWS: set both; GRWR: clear both.
            if offset == 0x28:
                self.rsus = value & ALL
            elif offset == 0x2C:
                self.wsus = value & ALL
            elif offset == 0x30:
                self.rsus |= value & ALL
                self.wsus |= value & ALL
            else:
                self.rsus &= ~value
                self.wsus &= ~value
            if len(self.suspend_log) < 64:
                self.suspend_log.append((self.machine.cpu.count if self.machine else 0, offset, value))
            for c in self.ch:
                if c.enabled and not self.is_suspended(c.n):
                    c.run()
            return True
        if offset in (0x38, 0x3C, 0x40):
            if value:
                raise Trap(f'XDMAC software request/flush register {offset:#x} = {value:#x} is not modelled', self.pc())
            return True
        if 0x50 <= offset < 0x50 + 0x40 * CHANNELS:
            return self.ch[(offset - 0x50) // 0x40].write((offset - 0x50) % 0x40, value)
        return False

    def describe(self):
        d = super().describe()
        d['channels'] = [c.describe() for c in self.ch if c.enabled or c.blocks or c.cc]
        return d
