"""UART with its Peripheral DMA Controller (PDC) channel, as on SAM4E (UART0 0x400E0600, UART1 0x40060600).

Evidence: SAM4E datasheet UART and PDC chapters. Observed in Cobalt 2.1: the panel enables peripheral clock
45 (UART1 on SAM4E) and then writes UART1 UART_CR = 0xAC (RSTRX | RSTTX | RXDIS | TXDIS).

Registers: CR (+0x00: RSTRX 2, RSTTX 3, RXEN 4, RXDIS 5, TXEN 6, TXDIS 7, RSTSTA 8), MR (+0x04), IER/IDR/IMR
(+0x08/+0x0C/+0x10), SR (+0x14: RXRDY 0, TXRDY 1, ENDRX 3, ENDTX 4, OVRE 5, FRAME 6, PARE 7, TXEMPTY 9,
TXBUFE 11, RXBUFF 12), RHR (+0x18), THR (+0x1C), BRGR (+0x20, CD), and PDC RPR/RCR/TPR/TCR/RNPR/RNCR/TNPR/TNCR
(+0x100..+0x11C), PTCR (+0x120), PTSR (+0x124).

Semantics and limits:
  * Transmission is timed (datasheet "Transmitter" section): a THR write moves to the shift register when it
    is idle (TXRDY stays set) or waits in THR (TXRDY clear); each character takes start + 8 data + parity (if
    any) + stop bits at the configured baud, converted to core cycles. A character joins `tx` (what a link
    carries) when its stop bit ends; TXEMPTY is set when THR and the shift register are both empty. If the
    baud rate cannot be computed yet, characters go out at once (as before). The PDC and XDMAC feed THR one
    character per TXRDY.
  * The PDC reads transmit data from emulated memory and follows the documented next-pointer chaining.
  * Received bytes come only from `feed()` (a test or a later inter-processor/MIDI model). With nothing
    queued RXRDY stays clear; a PDC receive buffer stays armed.
  * The interrupt line is (SR & IMR) != 0, level-sensitive, delivered through the exception model.
  * Baud rate is reported as MCK / (16 * CD) using the master clock the firmware configured (120 MHz on the
    panel, inferred from PMC settings and a 12 MHz crystal).
"""
from __future__ import annotations

from collections import deque

from ..bus import Peripheral, Trap

RXRDY, TXRDY, ENDRX, ENDTX, OVRE, TXEMPTY, TXBUFE, RXBUFF = 1, 2, 8, 16, 32, 512, 2048, 4096
RPR, RCR, TPR, TCR, RNPR, RNCR, TNPR, TNCR, PTCR, PTSR = range(0x100, 0x128, 4)


class UART(Peripheral):
    NAME = 'UART'
    SIZE = 0x200
    EVIDENCE = 'SAM4E datasheet UART/PDC chapters; Cobalt 2.1 panel enables PID 45 and resets UART1.'

    has_pdc = True
    BRGR_MASK = 0xFFFF

    def __init__(self, machine, name, base, irq, mck_hz=None):
        super().__init__(machine)
        self.NAME, self.BASE, self.irq, self.mck_hz = name, base, irq, mck_hz
        self.mr = self.imr = self.brgr = 0
        self.rx_on = self.tx_on = False
        self.errors = 0
        self.rhr = 0
        self.rx_ready = False
        self.rxq = deque()
        self.tx = bytearray()
        self.pdc = {r: 0 for r in (RPR, RCR, TPR, TCR, RNPR, RNCR, TNPR, TNCR)}
        self.pdc_rx = self.pdc_tx = False
        self.tx_at = []        # virtual time of each transmitted byte
        self.thr_full, self.thr_val, self.shifting, self.shift_val = False, 0, False, 0
        self.thr_overwrites = 0

    # Status and interrupt line ---------------------------------------------------------------------
    def sr(self):
        s = self.errors
        if self.tx_on:
            if not self.thr_full:
                s |= TXRDY
                if not self.shifting:
                    s |= TXEMPTY
        if self.rx_ready:
            s |= RXRDY
        if not self.has_pdc:
            return s
        if self.pdc[TCR] == 0:
            s |= ENDTX
            if self.pdc[TNCR] == 0:
                s |= TXBUFE
        if self.pdc[RCR] == 0:
            s |= ENDRX
            if self.pdc[RNCR] == 0:
                s |= RXBUFF
        return s

    def update_irq(self):
        exc = self.machine.exceptions if self.machine else None
        if exc is not None:
            exc.set_line(self.irq, bool(self.sr() & self.imr))

    # Data movement ---------------------------------------------------------------------------------
    def _send(self, data: bytes):
        now = self.machine.cpu.count if self.machine else 0
        self.tx += data
        self.tx_at += [now] * len(data)

    # Transmitter timing ------------------------------------------------------------------------------
    def _char_cycles(self):
        baud = self.baud()
        pmc = getattr(self.machine, 'pmc', None) if self.machine else None
        mck = pmc.mck_hz() if pmc else None
        if not baud or not mck:
            return None
        core = mck * (2 if pmc.has_pcr and (pmc.reg[0x30] >> 8) & 3 == 1 else 1)
        bits = 10 + (0 if (self.mr >> 9) & 7 == 4 else 1)
        return max(1, round(bits * core / baud))

    def _thr_write(self, b):
        if self.thr_full:
            self.thr_overwrites += 1             # written while TXRDY was clear: the waiting byte is replaced
            self.thr_val = b
        elif self.shifting:
            self.thr_full, self.thr_val = True, b
        else:
            self._start_char(b)

    def _start_char(self, b):
        cycles = self._char_cycles()
        if cycles is None:
            self._send(bytes([b]))
            return
        self.shifting, self.shift_val = True, b
        cpu = self.machine.cpu
        cpu.at(cpu.count + cycles, self._char_done)

    def _char_done(self):
        self.shifting = False
        self._send(bytes([self.shift_val]))
        if self.thr_full and self.tx_on:
            self.thr_full = False
            self._start_char(self.thr_val)
        self._pdc_tx()
        self._tx_request()
        self.update_irq()

    def _tx_request(self):
        xd = getattr(self.machine, 'xdmac', None) if self.machine else None
        if xd is not None and self.dma_tx_id is not None and self.tx_on and not self.thr_full:
            xd.request(self.dma_tx_id)

    def _pdc_tx(self):
        if not (self.has_pdc and self.pdc_tx and self.tx_on):
            return
        uc = self.machine.cpu.uc
        while self.pdc[TCR] and not self.thr_full:
            addr = self.pdc[TPR]
            try:
                b = bytes(uc.mem_read(addr, 1))[0]
            except Exception:
                raise Trap(f'{self.NAME} PDC transmit from unmapped memory {addr:#010x}', self.machine.bus.pc)
            self.pdc[TPR], self.pdc[TCR] = addr + 1, self.pdc[TCR] - 1
            if self.pdc[TCR] == 0 and self.pdc[TNCR]:
                self.pdc[TPR], self.pdc[TCR] = self.pdc[TNPR], self.pdc[TNCR]
                self.pdc[TNCR] = 0
            self._thr_write(b)

    def _pdc_rx(self):
        """Move queued received bytes into the PDC buffer (if armed) or the receive holding register."""
        if not self.rx_on:
            return
        uc = self.machine.cpu.uc
        while self.has_pdc and self.pdc_rx and self.rxq and self.pdc[RCR]:
            uc.mem_write(self.pdc[RPR], bytes([self.rxq.popleft()]))
            self.pdc[RPR] += 1
            self.pdc[RCR] -= 1
            if self.pdc[RCR] == 0 and self.pdc[RNCR]:
                self.pdc[RPR], self.pdc[RCR], self.pdc[RNCR] = self.pdc[RNPR], self.pdc[RNCR], 0
        if self.rxq and not self.rx_ready and not (self.pdc_rx and self.pdc[RCR]):
            self.rhr, self.rx_ready = self.rxq.popleft(), True

    def feed(self, data: bytes):
        """Queue bytes arriving on RXD (tests, or a link/MIDI model)."""
        self.rxq.extend(data)
        self._pdc_rx()
        xd = getattr(self.machine, 'xdmac', None) if self.machine else None
        if xd is not None and self.dma_rx_id is not None:
            xd.request(self.dma_rx_id)
        self.update_irq()

    # XDMAC hooks (SAM E70 ports) -------------------------------------------------------------------
    dma_tx_id = dma_rx_id = None

    def dma_ready(self, perid):
        if perid == self.dma_tx_id:
            return self.tx_on and not self.thr_full
        return self.rx_on and self.rx_ready

    def dma_put(self, perid, value):
        if not self.tx_on:
            raise Trap(f'{self.NAME}: DMA transmit while the transmitter is disabled', self.machine.bus.pc)
        self._thr_write(value & 0xFF)
        self.update_irq()

    def dma_get(self, perid):
        value, self.rx_ready = self.rhr, False
        self._pdc_rx()
        self.update_irq()
        return value

    # Registers -------------------------------------------------------------------------------------
    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x04:
            return self.mr
        if offset == 0x10:
            return self.imr
        if offset == 0x14:
            return self.sr()
        if offset == 0x18:
            value, self.rx_ready = self.rhr, False
            self._pdc_rx()
            self.update_irq()
            return value
        if offset == 0x20:
            return self.brgr
        if offset in self.pdc and self.has_pdc:
            return self.pdc[offset]
        if offset == PTSR and self.has_pdc:
            return int(self.pdc_rx) | int(self.pdc_tx) << 8
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            if value & 0x4:
                self.rx_on, self.rx_ready = False, False
                self.rxq.clear()
            if value & 0x8:
                self.tx_on = False
                self.thr_full = False
            if value & 0x10:
                self.rx_on = True
            if value & 0x20:
                self.rx_on = False
            if value & 0x40:
                self.tx_on = True
            if value & 0x80:
                self.tx_on = False
            if value & 0x100:
                self.errors = 0
        elif offset == 0x04:
            self.mr = value
        elif offset == 0x08:
            self.imr |= value
        elif offset == 0x0C:
            self.imr &= ~value
        elif offset == 0x1C:
            if not self.tx_on:
                raise Trap(f'{self.NAME} THR written while the transmitter is disabled', self.machine.bus.pc)
            self._thr_write(value & 0xFF)
        elif offset == 0x20:
            self.brgr = value & self.BRGR_MASK
        elif not self._write_extra(offset, value):
            if not (self.has_pdc and (offset in self.pdc or offset == PTCR)):
                return False
        if offset in self.pdc and self.has_pdc:
            self.pdc[offset] = value & (0xFFFF if offset in (RCR, TCR, RNCR, TNCR) else 0xFFFFFFFF)
        if offset == PTCR and self.has_pdc:
            if value & 0x1:
                self.pdc_rx = True
            if value & 0x2:
                self.pdc_rx = False
            if value & 0x100:
                self.pdc_tx = True
            if value & 0x200:
                self.pdc_tx = False
        self._pdc_tx()
        self._pdc_rx()
        self.update_irq()
        return True

    def _write_extra(self, offset, value):
        return False

    def baud(self):
        mck = self.machine.pmc.mck_hz() if self.machine and getattr(self.machine, 'pmc', None) else self.mck_hz
        return round(mck / (16 * self.brgr)) if self.brgr and mck else None

    def describe(self):
        d = super().describe()
        d.update(base=f'{self.BASE:#010x}', irq=self.irq, rx_enabled=self.rx_on, tx_enabled=self.tx_on,
                 interrupt_mask=f'{self.imr:#x}', mode=f'{self.mr:#x}', brgr_cd=self.brgr, baud=self.baud(),
                 pdc_rx_armed=self.pdc_rx and bool(self.pdc[RCR]), tx_bytes=len(self.tx),
                 tx_preview=self.tx[:64].hex())
        return d


class USART(UART):
    """USART in asynchronous mode, as on SAM E70 (USART0 0x40024000 PID 13, USART1 0x40028000 PID 14,
    USART2 0x4002C000 PID 15). Evidence: SAM E70 datasheet USART chapter. Observed in Cobalt 2.1: the master
    unlocks USART0 write protection (US_WPMR = 0x55534100, key "USA").

    Same status bits and interrupt line as the UART model; no PDC (SAM E70 peripherals use XDMAC, which is not
    modelled yet). US_WPMR (+0xE4) needs WPKEY 0x555341; while WPEN is set, writes to MR, BRGR, RTOR and TTGR
    are ignored, as documented. RTOR (+0x24) and TTGR (+0x28) are stored. Baud = MCK / (8 * (2 - OVER) *
    (CD + FP / 8)) with MCK as configured (150 MHz on the M7 roles if the crystal is 12 MHz). Synchronous,
    LIN, IrDA, RS485 and hardware handshaking modes are not modelled; selecting them traps.
    """
    has_pdc = False
    BRGR_MASK = 0x7FFFF
    EVIDENCE = 'SAM E70 datasheet USART chapter; Cobalt 2.1 master unlocks USART0 write protection.'

    def __init__(self, machine, name, base, irq, mck_hz=None):
        super().__init__(machine, name, base, irq, mck_hz)
        self.wpmr = self.rtor = self.ttgr = 0

    def read(self, offset, size):
        if size == 4 and offset == 0xE4:
            return self.wpmr
        if size == 4 and offset == 0xE8:
            return 0
        if size == 4 and offset == 0x24:
            return self.rtor
        if size == 4 and offset == 0x28:
            return self.ttgr
        return super().read(offset, size)

    def write(self, offset, size, value):
        if size == 4 and offset == 0xE4:
            if value >> 8 == 0x555341:
                self.wpmr = value & 1
            return True
        if size == 4 and self.wpmr & 1 and offset in (0x04, 0x20, 0x24, 0x28):
            return True                                   # write-protected: ignored
        if size == 4 and offset == 0x04 and value & 0xF:
            raise Trap(f'{self.NAME} US_MR USART_MODE {value & 0xF:#x}: only normal asynchronous mode is modelled',
                       self.machine.bus.pc if self.machine else None)
        return super().write(offset, size, value)

    def _write_extra(self, offset, value):
        if offset == 0x24:
            self.rtor = value
            return True
        if offset == 0x28:
            self.ttgr = value
            return True
        return False

    def baud(self):
        mck = self.machine.pmc.mck_hz() if self.machine and getattr(self.machine, 'pmc', None) else self.mck_hz
        cd, fp, over = self.brgr & 0xFFFF, (self.brgr >> 16) & 7, (self.mr >> 19) & 1
        if not (cd and mck) or (self.mr >> 4) & 3:
            return None
        return round(mck / (8 * (2 - over) * (cd + fp / 8)))


class E70UART(UART):
    """SAM E70 UART (UART0 0x400E0800 PID 7, UART1 0x400E0A00 PID 8, UART2 0x400E1A00 PID 44,
    UART3 0x400E1C00 PID 45, UART4 0x400E1E00 PID 46): the same registers as the SAM4E UART but without a
    PDC channel (SAM E70 datasheet UART chapter)."""
    has_pdc = False
    EVIDENCE = 'SAM E70 datasheet UART chapter.'
