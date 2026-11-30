"""SPI controllers with timed, full-duplex transfers: SAM E70 SPI0/SPI1, SAM E70 QSPI in SPI mode, and the
SAM4E SPI with its PDC channel.

Evidence: Microchip SAM E70/S70/V70/V71 datasheet, SPI chapter (Master Mode, Slave Mode, SPI_SR) and QSPI
chapter (QSPI_MR, SPI mode); SAM4E datasheet SPI/PDC chapters. Observed in Cobalt 2.1: the master's SPI0
(master mode, MR 0xE0011) and QSPI (SPI mode, MR 0x804: 16-bit) each face one slave processor whose SPI0 is
in slave mode (MR 0xE0010). The handshake is: master sends 0x5555 on a timeout; the slave's receive
interrupt sees 0x5555 and loads 0xFFF1 with spi_write(); the master's next 0x5555 clocks 0xFFF1 out.

Master mode (SPI_MR.MSTR = 1, and the QSPI):
  * Writing TDR clears TDRE. If the shift register is idle, the data moves into it at once (TDRE rises
    again) and a transfer of `bits` bits starts; it lasts bits x SCBR peripheral-clock periods (SPI: SPCK =
    MCK / SCBR; QSPI: QSCK = MCK / (SCBR + 1)) plus DLYBCT x 32 periods, converted to core cycles with the
    configured MCK.
  * At the end, the word clocked in from MISO goes to RDR and RDRF rises; if RDRF was still set, OVRES is
    set ("RDR loaded at least twice since the last read"). Then the next TDR word, if any, starts.
  * SPI_MR.WDRBT (bit 5) delays a transfer while RDRF is set. On the QSPI the SAM E70 datasheet states that
    SPI mode does not support WDRBT and the bit must be ignored, so QSPI_MR bit 2 has no effect unless
    `honour_qspi_wdrbt` is set (for comparison with the generic register description).
  * MISO comes from the link to a slave model if one is attached; otherwise it is board knowledge (strict
    profile: reading such data traps; assumed profile: 0xFFFF, MISO_IDLE_HIGH).
Slave mode (SPI_MR.MSTR = 0):
  * The internal shift register resets to 0. Writing TDR when no data is waiting in the shift register
    moves it there immediately and TDRE rises; otherwise it waits in TDR (TDRE clear) until the next transfer.
  * Loading TDR does not by itself transfer anything: data moves only when the master clocks a frame. The
    slave then shifts out the shift register; if nothing was loaded since the previous frame, UNDES is set
    and the last data received is shifted out instead (all zeros after reset). The received word goes to
    RDR (RDRF; OVRES if unread), the shift register holds it, and a waiting TDR word is loaded (TDRE rises).
  * NSSR is set at the end of each frame (the master deasserts chip select between words: CSAAT is clear).
Status bits clear on read where documented (OVRES, UNDES, NSSR, MODF); RDRF clears on RDR read. XDMAC and
PDC transfers are driven by these flags: a transmit request while TDRE is set, a receive request while RDRF
is set, one data unit per request.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap


def _pc(m):
    return m.bus.pc if m else None


class SPICore(Peripheral):
    """Shared transfer engine. Subclasses map registers and status bits."""
    NAME = 'SPI'
    SIZE = 0x200
    has_pdc = False
    qspi = False

    def __init__(self, machine, name, base, irq):
        super().__init__(machine)
        self.NAME, self.BASE, self.irq = name, base, irq
        self.reset()
        self.link = None                 # SPILink when this master faces a modelled slave
        self.dma_tx_id = self.dma_rx_id = None
        # Master: one (chip select, value, PIO output latches when the word was written to TDR) per frame, and
        # the latches when that frame ended. A device samples its select/command lines during the frame; which
        # of the two applies depends on real CPU speed (instruction counts are not cycles). The stock panel
        # changes its OLED data/command line right after writing a command byte, without waiting for
        # TXEMPTY, so frames where the two differ are counted as 'latch_race_frames'.
        self.tx = []
        self.tx_end_latches = []
        self.tdr_latches = ()
        self.rx_log = []                 # (time, value received)
        self.honour_qspi_wdrbt = False

    def reset(self):
        self.mr = self.imr = self.wpmr = 0
        self.csr = [0, 0, 0, 0]
        self.enabled = False
        self.tdr, self.tdr_full = 0, False
        self.shift, self.shift_loaded = 0, False
        self.busy, self._done_cb = False, None
        self.rdr, self.rdrf, self.rdr_known = 0, False, True
        self.ovres = self.undes = self.nssr = False
        self.rx_pending = 0
        self.frames = 0
        if self.has_pdc:
            self.pdc = {o: 0 for o in range(0x100, 0x120, 4)}
            self.pdc_rx = self.pdc_tx = False

    # Configuration ---------------------------------------------------------------------------------
    @property
    def master(self):
        return True if self.qspi else bool(self.mr & 1)

    def bits(self):
        if self.qspi:
            return 8 + ((self.mr >> 8) & 0xF)
        return 8 + ((self.csr[0] >> 4) & 0xF)

    def wdrbt(self):
        if self.qspi:
            return self.honour_qspi_wdrbt and bool(self.mr & 4)
        return bool(self.mr & 0x20)

    def frame_cycles(self):
        """Core cycles for one frame on the bus."""
        m = self.machine
        if self.qspi:
            scbr, dlybct = ((self.scr >> 8) & 0xFF) + 1, (self.mr >> 16) & 0xFF
        else:
            cs = self.csr[self._pcs(self.shift) or 0]
            scbr, dlybct = max((cs >> 8) & 0xFF, 1), (cs >> 24) & 0xFF
        mck_cycles = self.bits() * scbr + 32 * dlybct
        pmc = getattr(m, 'pmc', None)
        mck = pmc.mck_hz() if pmc else None
        if not mck:
            raise Trap(f'{self.NAME}: transfer started with the master clock not configured', _pc(m))
        core = mck * (2 if pmc.has_pcr and (pmc.reg[0x30] >> 8) & 3 == 1 else 1)
        return max(1, round(mck_cycles * core / mck))

    def _pcs(self, value):
        if self.qspi:
            return 0
        field = (value >> 16) & 0xF if self.mr & 0x2 else (self.mr >> 16) & 0xF
        for cs in range(4):
            if not field >> cs & 1:
                return cs
        return None

    def _latches(self):
        return tuple(p.odsr for p in (getattr(self.machine, 'pio', None) or []))

    # Status ----------------------------------------------------------------------------------------
    @property
    def tdre(self):
        return self.enabled and not self.tdr_full

    @property
    def txempty(self):
        if not self.enabled:
            return False
        return not self.tdr_full and not (self.busy if self.master else self.shift_loaded)

    def _notify(self):
        exc = getattr(self.machine, 'exceptions', None)
        if exc is not None:
            exc.set_line(self.irq, bool(self.status_bits(peek=True) & self.imr))
        xd = getattr(self.machine, 'xdmac', None)
        if xd is not None:
            if self.tdre and self.dma_tx_id is not None:
                xd.request(self.dma_tx_id)
            if self.rdrf and self.dma_rx_id is not None:
                xd.request(self.dma_rx_id)
        if self.has_pdc:
            self._run_pdc()

    # Master transfers ------------------------------------------------------------------------------
    def _kick(self):
        if not (self.master and self.enabled and self.tdr_full and not self.busy):
            return
        if self.wdrbt() and self.rdrf:
            return
        self.shift, self.tdr_full, self.busy = self.tdr, False, True
        cs = self._pcs(self.shift)
        self.tx.append((cs, self.shift & 0xFFFF, self.tdr_latches))
        cpu = self.machine.cpu

        def done():
            self._done_cb = None
            self._finish(cs)
        self._done_cb = done
        cpu.at(cpu.count + self.frame_cycles(), done)

    def _finish(self, cs):
        out = self.shift & ((1 << self.bits()) - 1)
        if self.tx and len(self.tx_end_latches) < len(self.tx):
            self.tx_end_latches.append(self._latches())
        if self.link is not None and cs == self.link.chip_select:
            word, known = self.link.exchange(out), True
        else:
            word, known = 0xFFFF & ((1 << self.bits()) - 1), False
        self._receive(word, known)
        self.busy = False
        self.frames += 1
        self._kick()
        self._notify()

    def _receive(self, word, known=True):
        if self.rdrf:
            self.ovres = True
        self.rdr, self.rdr_known, self.rdrf = word, known, True
        now = self.machine.cpu.count if self.machine else 0
        if len(self.rx_log) < 4096:
            self.rx_log.append((now, word))

    # Slave side ------------------------------------------------------------------------------------
    def slave_frame(self, master_word):
        """The master clocked one frame: return the word shifted out on MISO."""
        if not self.enabled or self.master:
            return 0
        if not self.shift_loaded:
            self.undes = True
        out = self.shift & ((1 << self.bits()) - 1)
        self.shift, self.shift_loaded = master_word, False
        if self.tdr_full:
            self.shift, self.shift_loaded, self.tdr_full = self.tdr, True, False
        self._receive(master_word)
        self.nssr = True
        self.frames += 1
        self._notify()
        return out

    # Data registers --------------------------------------------------------------------------------
    def write_tdr(self, value):
        if not self.enabled:
            raise Trap(f'{self.NAME} TDR written while disabled', _pc(self.machine))
        if self.master:
            self.tdr, self.tdr_full, self.tdr_latches = value, True, self._latches()
            self._kick()
        elif not self.shift_loaded:
            self.shift, self.shift_loaded = value & 0xFFFF, True
        else:
            self.tdr, self.tdr_full = value & 0xFFFF, True
        self._notify()

    def read_rdr(self):
        value, known = self.rdr, self.rdr_known
        self.rdrf = False
        if not known:
            board = getattr(self.machine, 'board', None)
            if board is not None and board.float_low:
                board.used['MISO_IDLE_HIGH'] += 1
            else:
                raise Trap(f'{self.NAME} RDR read: data from the SPI device is not modelled', _pc(self.machine))
        self._kick()
        self._notify()
        return value

    # XDMAC hooks -----------------------------------------------------------------------------------
    def dma_ready(self, perid):
        return self.tdre if perid == self.dma_tx_id else self.rdrf

    def dma_put(self, perid, value):
        self.write_tdr(value)

    def dma_get(self, perid):
        return self.read_rdr()

    # SAM4E PDC -------------------------------------------------------------------------------------
    def _run_pdc(self):
        if self._pdc_busy:
            return
        self._pdc_busy = True
        try:
            uc, p = self.machine.cpu.uc, self.pdc
            step = 2 if self.bits() > 8 else 1
            while self.pdc_rx and self.rdrf and p[0x104]:
                v = self.read_rdr()
                uc.mem_write(p[0x100], v.to_bytes(step, 'little'))
                p[0x100] += step
                p[0x104] -= 1
                if p[0x104] == 0 and p[0x114]:
                    p[0x100], p[0x104], p[0x114] = p[0x110], p[0x114], 0
            while self.pdc_tx and self.tdre and p[0x10C]:
                try:
                    v = int.from_bytes(bytes(uc.mem_read(p[0x108], step)), 'little')
                except Exception:
                    raise Trap(f'{self.NAME} PDC transmit from unmapped memory {p[0x108]:#010x}', _pc(self.machine))
                p[0x108] += step
                p[0x10C] -= 1
                if p[0x10C] == 0 and p[0x11C]:
                    p[0x108], p[0x10C], p[0x11C] = p[0x118], p[0x11C], 0
                self.write_tdr(v)
        finally:
            self._pdc_busy = False

    _pdc_busy = False

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', enabled=self.enabled, role='master' if self.master else 'slave',
                 mode=f'{self.mr:#x}', bits=self.bits(), frames=self.frames, tx_words=len(self.tx),
                 tx_preview=[f'cs{c}:{v:#x}' for c, v, _ in self.tx[:24]],
                 rx_preview=[f'{v:#x}' for _, v in self.rx_log[:24]],
                 shift_register=f'{self.shift:#x}' + (' (loaded)' if self.shift_loaded else ''),
                 linked=self.link.name if self.link else None,
                 latch_race_frames=sum(a[2] != b for a, b in zip(self.tx, self.tx_end_latches)))
        return d


class SPI(SPICore):
    """SAM E70 SPI0 (0x40008000, PID 21) / SPI1 (0x40058000, PID 42); SAM4E SPI without PDC registers."""
    EVIDENCE = 'SAM E70 datasheet SPI chapter (master and slave mode, SPI_SR).'

    def status_bits(self, peek=False):
        sr = (int(self.rdrf) | int(self.tdre) << 1 | int(self.ovres) << 3 | int(self.nssr) << 8 |
              int(self.txempty) << 9 | int(self.undes) << 10 | int(self.enabled) << 16)
        if self.has_pdc:
            p = self.pdc
            sr |= (p[0x104] == 0) << 4 | (p[0x10C] == 0) << 5
            sr |= (p[0x104] == 0 and p[0x114] == 0) << 6 | (p[0x10C] == 0 and p[0x11C] == 0) << 7
        if not peek:
            self.ovres = self.undes = self.nssr = False
        return sr

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x04:
            return self.mr
        if offset == 0x08:
            return self.read_rdr()
        if offset == 0x10:
            v = self.status_bits()
            self._notify()
            return v
        if offset == 0x1C:
            return self.imr
        if 0x30 <= offset < 0x40:
            return self.csr[(offset - 0x30) // 4]
        if offset == 0xE4:
            return self.wpmr
        if offset == 0xE8:
            return 0
        if self.has_pdc and offset in self.pdc:
            return self.pdc[offset]
        if self.has_pdc and offset == 0x124:
            return int(self.pdc_rx) | int(self.pdc_tx) << 8
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 0x80:
                link, ids, log = self.link, (self.dma_tx_id, self.dma_rx_id), self.tx
                self.reset()
                self.link, (self.dma_tx_id, self.dma_rx_id), self.tx = link, ids, log
            if value & 0x1:
                self.enabled = True
            if value & 0x2:
                self.enabled = False
                self.tdr_full = False
            self._notify()
            return True
        if offset == 0x04:
            self.mr = value
            return True
        if offset == 0x0C:
            self.write_tdr(value)
            return True
        if offset == 0x14:
            self.imr |= value
            self._notify()
            return True
        if offset == 0x18:
            self.imr &= ~value
            self._notify()
            return True
        if 0x30 <= offset < 0x40:
            self.csr[(offset - 0x30) // 4] = value
            return True
        if offset == 0xE4:
            if value >> 8 == 0x535049:              # "SPI"
                self.wpmr = value & 1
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
        return False


class SPIWithPDC(SPI):
    """SAM4E SPI (0x40088000, PID 19) with its PDC channel."""
    has_pdc = True
    EVIDENCE = 'SAM4E datasheet SPI and PDC chapters; Cobalt 2.1 panel drives its OLED through it.'


class QSPI(SPICore):
    """SAM E70 QSPI (0x4007C000, PID 43). SPI mode (MR.SMM = 0) uses the transfer engine; serial-memory mode
    stops the run at the first instruction frame, naming the instruction (no flash device is modelled).
    SR: RDRF 0, TDRE 1, TXEMPTY 2, OVRES 3, CSR 8, CSS 9, INSTRE 10, QSPIENS 24."""
    NAME = 'QSPI'
    qspi = True
    EVIDENCE = 'SAM E70 datasheet QSPI chapter; Cobalt 2.1 master uses it in SPI mode (MR 0x804) towards a slave.'

    def __init__(self, machine, name='QSPI', base=0x4007C000, irq=43):
        super().__init__(machine, name, base, irq)

    def reset(self):
        super().reset()
        self.scr = self.iar = self.icr = self.ifr = self.smr = self.skr = 0
        self.csr_flag = False

    def status_bits(self, peek=False):
        sr = (int(self.rdrf) | int(self.tdre) << 1 | int(self.txempty) << 2 | int(self.ovres) << 3 |
              int(self.csr_flag) << 8 | int(self.busy) << 9 | int(self.enabled) << 24)
        if not peek:
            self.ovres = self.csr_flag = False
        return sr

    def _finish(self, cs):
        super()._finish(cs)
        self.csr_flag = True

    def read(self, offset, size):
        if size != 4:
            return None
        regs = {0x04: self.mr, 0x1C: self.imr, 0x20: self.scr, 0x30: self.iar, 0x34: self.icr, 0x38: self.ifr,
                0x40: self.smr, 0x44: self.skr, 0xE4: self.wpmr, 0xE8: 0}
        if offset in regs:
            return regs[offset]
        if offset == 0x08:
            if self.mr & 1:
                raise Trap('QSPI RDR read in serial-memory mode: the external flash is not modelled', _pc(self.machine))
            return self.read_rdr()
        if offset == 0x10:
            v = self.status_bits()
            self._notify()
            return v
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 0x80:
                link, ids, log = self.link, (self.dma_tx_id, self.dma_rx_id), self.tx
                self.reset()
                self.link, (self.dma_tx_id, self.dma_rx_id), self.tx = link, ids, log
            if value & 0x1:
                self.enabled = True
            if value & 0x2:
                self.enabled = False
                self.tdr_full = False
            self._notify()
            return True
        if offset == 0x04:
            self.mr = value
            return True
        if offset in (0x20, 0x30, 0x34, 0x40, 0x44):
            setattr(self, {0x20: 'scr', 0x30: 'iar', 0x34: 'icr', 0x40: 'smr', 0x44: 'skr'}[offset], value)
            return True
        if offset == 0x38:
            self.ifr = value
            if self.enabled and self.mr & 1:
                raise Trap(f'QSPI instruction frame {self.icr & 0xFF:#04x} (IFR {value:#x}, IAR {self.iar:#x}): the '
                           'external serial flash is not modelled', _pc(self.machine))
            return True
        if offset == 0x0C:
            if self.mr & 1:
                raise Trap(f'QSPI TDR write {value:#x} in serial-memory mode: the external flash is not modelled',
                           _pc(self.machine))
            self.write_tdr(value & 0xFFFF)
            return True
        if offset == 0x14:
            self.imr |= value
            self._notify()
            return True
        if offset == 0x18:
            self.imr &= ~value
            self._notify()
            return True
        if offset == 0xE4:
            if value >> 8 == 0x515350:                  # "QSP"
                self.wpmr = value & 1
            return True
        return False


class SPILink:
    """A master SPI/QSPI chip select wired to a slave SPI model on another processor. Frames are exchanged at
    the end of each master transfer. Inside a System, the slave's processor is first brought up to the
    master's current time (before_exchange), so what the slave loaded beforehand is what goes out."""

    def __init__(self, name, master: SPICore, slave: SPICore, chip_select: int = 0):
        self.name, self.master, self.slave, self.chip_select = name, master, slave, chip_select
        self.log = []
        self.before_exchange = None      # System.sync hook: bring the slave's processor up to this moment
        self.capture = None              # optional list: every word the slave sends is appended (experiments)
        master.link = self

    def exchange(self, mosi_word):
        if self.before_exchange is not None:
            self.before_exchange()
        miso = self.slave.slave_frame(mosi_word)
        if self.capture is not None:
            self.capture.append(miso)
        if len(self.log) < 4096:
            self.log.append((self.master.machine.cpu.count, mosi_word, miso))
        return miso

    def describe(self, limit=16):
        return {'link': self.name, 'frames': len(self.log),
                'first_frames': [{'master_instruction': t, 'mosi': f'{a:#06x}', 'miso': f'{b:#06x}'} for t, a, b in self.log[:limit]]}
