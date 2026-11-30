"""SAM4E USB device port (UDP) with no USB host attached (assumption USB_NO_HOST, assumed board only).

Evidence: SAM4E datasheet UDP chapter. Registers: FRM_NUM 0x00, GLB_STAT 0x04, FADDR 0x08, IER 0x10, IDR 0x14,
IMR 0x18, ISR 0x1C, ICR 0x20, RST_EP 0x28, CSR0-7 0x30-0x4C, FDR0-7 0x50-0x6C, TXVC 0x74 (TXVDIS bit 8, PUON
bit 9). The Cobalt 2.1 panel enables it (ASF UDD driver, 0x412EA0-0x414118) after the master reports
"WholeSynthIsReady".

Modelled: register storage and the interrupt mask. With no host on the cable the bus never sees a reset, so
no endpoint or bus event is ever flagged: ISR, CSRx and FRM_NUM read 0 (beyond bits the firmware writes to CSR).
Reading an endpoint FIFO (FDR) stops the run: no data can have arrived. Suspend detection on an idle,
unplugged bus is not modelled (the datasheet describes it for an attached bus).
"""
from __future__ import annotations

from ..bus import Peripheral, Trap


class UDP(Peripheral):
    NAME = 'UDP'
    BASE, SIZE = 0x40084000, 0x100
    EVIDENCE = 'SAM4E datasheet UDP chapter; Cobalt 2.1 panel starts USB after the master is ready.'
    ASSUMPTION = 'USB_NO_HOST'

    def __init__(self, machine, irq=35):
        super().__init__(machine)
        self.irq = irq
        self.glb_stat = self.faddr = self.imr = self.txvc = self.rst_ep = 0
        self.csr = [0] * 8
        self.writes = 0

    def _used(self):
        board = getattr(self.machine, 'board', None)
        if board is not None:
            board.used[self.ASSUMPTION] += 1

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x00:
            return 0
        if offset == 0x04:
            return self.glb_stat
        if offset == 0x08:
            return self.faddr
        if offset == 0x18:
            return self.imr
        if offset == 0x1C:
            self._used()
            return 0                             # no bus events without a host
        if offset == 0x28:
            return self.rst_ep
        if 0x30 <= offset < 0x50:
            return self.csr[(offset - 0x30) // 4] & ~0x4F     # no RX/TX/SETUP/STALL status bits
        if 0x50 <= offset < 0x70:
            raise Trap(f'UDP endpoint {(offset - 0x50) // 4} FIFO read: no USB host is attached', self.machine.bus.pc)
        if offset == 0x74:
            return self.txvc
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        self.writes += 1
        if offset == 0x04:
            self.glb_stat = value & 0x1F
        elif offset == 0x08:
            self.faddr = value & 0x17F
        elif offset == 0x10:
            self.imr |= value
        elif offset == 0x14:
            self.imr &= ~value
        elif offset == 0x20:
            pass                                 # ICR: nothing pending to clear
        elif offset == 0x28:
            self.rst_ep = value
        elif 0x30 <= offset < 0x50:
            self.csr[(offset - 0x30) // 4] = value
        elif 0x50 <= offset < 0x70:
            raise Trap(f'UDP endpoint {(offset - 0x50) // 4} FIFO write: no USB host is attached', self.machine.bus.pc)
        elif offset == 0x74:
            self.txvc = value & 0x300
        else:
            return False
        return True

    def describe(self):
        d = super().describe()
        d.update(assumption=self.ASSUMPTION, pull_up_on=bool(self.txvc & 0x200), transceiver_disabled=bool(self.txvc & 0x100),
                 interrupt_mask=f'{self.imr:#x}', writes=self.writes)
        return d
