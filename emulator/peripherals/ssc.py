"""SAM E70 SSC (synchronous serial controller), word-level model with externally clocked frames.

Evidence: SAM E70 datasheet SSC chapter. Registers: CR (RXEN 0, RXDIS 1, TXEN 8, TXDIS 9, SWRST 15), CMR (DIV
11:0), RCMR/TCMR (CKS 1:0, CKO 4:2, CKI 5, CKG 7:6, START 11:8, STOP 12 (RCMR), STTDLY 23:16, PERIOD 31:24),
RFMR/TFMR (DATLEN 4:0, LOOP/DATDEF 5, MSBF 7, DATNB 11:8, FSLEN 19:16, FSOS 22:20, FSDEN 23 (TFMR),
FSEDGE 24, FSLEN_EXT 31:28), RHR 0x20, THR 0x24, RSHR 0x30, TSHR 0x34, RC0R 0x38, RC1R 0x3C, SR 0x40 (TXRDY 0,
TXEMPTY 1, RXRDY 4, OVRUN 5, CP0 8, CP1 9, TXSYN 10, RXSYN 11, TXEN 16, RXEN 17), IER/IDR/IMR 0x44/0x48/0x4C,
WPMR 0xE4. Cobalt 2.1 master: RCMR 0x1F000722 (clock from the RK pin, a frame starts on any edge of RF),
RFMR 32-bit MSB first; TCMR 0x1F000101 (transmit clock = receive clock, start = receive start), TFMR 0x9F;
XDMAC channel 0 feeds THR (PERID 32), channel 1 empties RHR (PERID 33).

What is modelled: word timing from the start condition and an external bit clock, data registers, status,
DMA requests and the interrupt line. Bit-level waveforms, clock gating (CKG), frame-sync output and the
compare registers are not; configurations that need them stop the run when the receiver or transmitter is
enabled. The external clock comes from a board link (set_external_clock): words per second, and a function
supplying received words. With no link (strict profile) the receiver never sees a clock, so nothing moves:
the SSC and any DMA channel on it wait, and describe() says so.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap

CR, CMR, RCMR, RFMR, TCMR, TFMR, RHR, THR, RSHR, TSHR, RC0R, RC1R, SR, IER, IDR, IMR, WPMR = (
    0x00, 0x04, 0x10, 0x14, 0x18, 0x1C, 0x20, 0x24, 0x30, 0x34, 0x38, 0x3C, 0x40, 0x44, 0x48, 0x4C, 0xE4)
STARTS_PER_FRAME = {4: 1, 5: 1, 6: 1, 7: 2, 8: 1, 9: 2}   # RF falling, rising, low, any edge; CMP_0, CMP_1-ish


def _pc(m):
    return m.bus.pc if m else None


class SSC(Peripheral):
    NAME = 'SSC'
    SIZE = 0x100
    EVIDENCE = 'SAM E70 datasheet SSC chapter; Cobalt 2.1 master streams audio through it with XDMAC.'

    def __init__(self, machine, base=0x40004000, irq=22):
        super().__init__(machine)
        self.BASE, self.irq = base, irq
        self.dma_tx_id, self.dma_rx_id = 32, 33
        self.external = None              # dict: words_per_second(), receive() -> int, name, sink(word)
        self.tx_log, self.rx_count, self.tx_count = [], 0, 0
        self.underruns = 0
        self.reset()

    def reset(self):
        self.reg = {CMR: 0, RCMR: 0, RFMR: 0, TCMR: 0, TFMR: 0, RC0R: 0, RC1R: 0, WPMR: 0}
        self.imr = 0
        self.rx_en = self.tx_en = False
        self.rhr, self.rxrdy, self.ovrun = 0, False, False
        self.thr, self.thr_full, self.tx_started = 0, False, False
        self.tx_shift_busy = False
        self._next = None
        self._t = None

    def set_external_clock(self, link):
        self.external = link

    # Timing ----------------------------------------------------------------------------------------
    def _check_config(self):
        rcmr, tcmr = self.reg[RCMR], self.reg[TCMR]
        if self.rx_en:
            if rcmr & 3 != 2:
                raise Trap(f'SSC receiver clock source CKS={rcmr & 3} (only the RK pin is modelled)', _pc(self.machine))
            if (rcmr >> 8) & 0xF not in STARTS_PER_FRAME:
                raise Trap(f'SSC receive start condition {(rcmr >> 8) & 0xF} is not modelled', _pc(self.machine))
        if self.tx_en:
            if tcmr & 3 != 1 or (tcmr >> 8) & 0xF != 1:
                raise Trap(f'SSC transmitter CKS={tcmr & 3} START={(tcmr >> 8) & 0xF}: only "receive clock, '
                           'receive start" is modelled', _pc(self.machine))

    def words_per_second(self):
        if self.external is None:
            return None
        frame_rate = self.external['frames_per_second']()
        if not frame_rate:
            return None
        rcmr, rfmr = self.reg[RCMR], self.reg[RFMR]
        return frame_rate * STARTS_PER_FRAME[(rcmr >> 8) & 0xF] * (((rfmr >> 8) & 0xF) + 1)

    def _core_hz(self):
        pmc = self.machine.pmc
        mck = pmc.mck_hz()
        return mck * (2 if (pmc.reg[0x30] >> 8) & 3 == 1 else 1) if mck else None

    def _schedule(self):
        if self._next is not None or not (self.rx_en or self.tx_en):
            return
        wps, core = self.words_per_second(), self._core_hz()
        if not wps or not core:
            return                          # no bit clock on RK: nothing moves
        cpu = self.machine.cpu
        period = core / wps
        self._t = (self._t if self._t is not None and self._t > cpu.count else cpu.count) + period
        self._next = lambda: self._tick()
        cpu.at(max(int(self._t), cpu.count + 1), self._next)

    def _tick(self):
        self._next = None
        if self.rx_en:
            word = self.external['receive']() if self.external else 0
            if self.rxrdy:
                self.ovrun = True
            self.rhr, self.rxrdy = word & 0xFFFFFFFF, True
            self.rx_count += 1
        if self.tx_en:
            self.tx_started = True
            if self.thr_full:
                word, self.thr_full = self.thr, False
            else:
                word = 0                    # TFMR.DATDEF = 0: the default level is shifted out
                self.underruns += 1
            self.tx_count += 1
            if self.external and self.external.get('sink'):
                self.external['sink'](word)
            if len(self.tx_log) < 64:
                self.tx_log.append(word)
        self._notify()
        self._schedule()

    # Status and DMA --------------------------------------------------------------------------------
    @property
    def txrdy(self):
        return self.tx_en and not self.thr_full

    def status(self, peek=False):
        sr = (int(self.txrdy) | int(self.tx_en and not self.thr_full and self.tx_started) << 1 |
              int(self.rxrdy) << 4 | int(self.ovrun) << 5 | int(self.tx_en) << 16 | int(self.rx_en) << 17)
        if not peek:
            self.ovrun = False
        return sr

    def _notify(self):
        exc = getattr(self.machine, 'exceptions', None)
        if exc is not None:
            exc.set_line(self.irq, bool(self.status(peek=True) & self.imr))
        xd = getattr(self.machine, 'xdmac', None)
        if xd is not None:
            if self.txrdy:
                xd.request(self.dma_tx_id)
            if self.rxrdy:
                xd.request(self.dma_rx_id)

    def dma_ready(self, perid):
        return self.txrdy if perid == self.dma_tx_id else self.rxrdy

    def dma_put(self, perid, value):
        self._write_thr(value)

    def dma_get(self, perid):
        return self._read_rhr()

    def _write_thr(self, value):
        self.thr, self.thr_full = value & 0xFFFFFFFF, True
        self._notify()

    def _read_rhr(self):
        self.rxrdy = False
        self._notify()
        return self.rhr

    # Registers -------------------------------------------------------------------------------------
    def read(self, offset, size):
        if size != 4:
            return None
        if offset in self.reg:
            return self.reg[offset]
        if offset == SR:
            v = self.status()
            self._notify()
            return v
        if offset == IMR:
            return self.imr
        if offset == RHR:
            return self._read_rhr()
        if offset in (RSHR, TSHR):
            return 0
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == CR:
            if value & 0x8000:
                if self._next is not None:
                    self.machine.cpu.cancel(self._next)
                self.reset()
                return True
            if value & 0x2:
                self.rx_en = False
            elif value & 0x1:
                self.rx_en = True
            if value & 0x200:
                self.tx_en, self.tx_started, self.thr_full = False, False, False
            elif value & 0x100:
                self.tx_en = True
            self._check_config()
            self._schedule()
            self._notify()
            return True
        if offset in self.reg:
            if offset != WPMR or value >> 8 == 0x535343:      # "SSC"
                self.reg[offset] = value
            return True
        if offset == THR:
            self._write_thr(value)
            return True
        if offset in (TSHR,):
            return True
        if offset == IER:
            self.imr |= value
            self._notify()
            return True
        if offset == IDR:
            self.imr &= ~value
            self._notify()
            return True
        return False

    def describe(self):
        d = super().describe()
        wps = self.words_per_second()
        d.update(base=f'{self.BASE:#010x}', rx_enabled=self.rx_en, tx_enabled=self.tx_en,
                 rcmr=f'{self.reg[RCMR]:#x}', rfmr=f'{self.reg[RFMR]:#x}', tcmr=f'{self.reg[TCMR]:#x}',
                 tfmr=f'{self.reg[TFMR]:#x}', external_clock=self.external['name'] if self.external else None,
                 words_per_second=wps, words_received=self.rx_count, words_sent=self.tx_count,
                 transmit_underruns=self.underruns, first_words_sent=[f'{w:#010x}' for w in self.tx_log[:16]],
                 waiting=None if wps else 'no bit clock on RK (no board link)')
        return d
