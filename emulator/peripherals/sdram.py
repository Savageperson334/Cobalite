"""Bus matrix configuration and SDRAM controller (SAM E70 family: MATRIX 0x40088000, SDRAMC 0x40084000).

Evidence: SAM E70/S70/V70/V71 datasheet, Bus Matrix (CCFG_SMCNFCS at +0x124, SDRAMEN bit 4) and SDRAMC
chapters. Observed in Cobalt 2.1: master and slave both write CCFG_SMCNFCS = 0x10 after cache set-up, and
both map 256 MB MPU regions at 0x70000000 (the SDRAM chip-select area). Public all8 research reports an ISSI
IS42S16100H SDRAM next to the master on an Argon8 board and empty slave SDRAM footprints; whether Cobalt
slaves have SDRAM fitted is unverified.

SDRAMC registers: MR (+0x00, MODE 2:0: 0 normal, 1 NOP, 2 all-banks precharge, 3 load mode register,
4 auto-refresh, 5 extended load mode, 6 deep power-down), TR (+0x04), CR (+0x08: NC 1:0 = 8..11 columns,
NR 3:2 = 11..13 rows, NB 4 = 2/4 banks, DBW 7 = 16-bit), LPR (+0x10), IER/IDR/IMR/ISR (+0x14..+0x20),
MDR (+0x24), CFR1 (+0x28), OCMS (+0x2C), OCMS_KEY1/2 (+0x30/+0x34).

Semantics: register storage. Before the controller is in normal mode, accesses to the SDRAM area are the
JEDEC initialisation commands; they are recorded (mode and address) and have no data effect. When MR returns
to normal mode after initialisation, RAM of the size implied by CR (columns x rows x banks x 2 bytes) is
mapped at 0x70000000, filled with the marker byte. Accesses beyond that size trap. Refresh timing is stored
only; no refresh is needed in emulation.
"""
from __future__ import annotations

from ..bus import Peripheral, Trap

SDRAM_BASE = 0x70000000
SDRAM_WINDOW = 0x01000000          # command-phase window; replaced by RAM once initialised
MODES = {0: 'normal', 1: 'NOP', 2: 'all-banks precharge', 3: 'load mode register', 4: 'auto-refresh',
         5: 'extended load mode', 6: 'deep power-down'}


class Matrix(Peripheral):
    NAME = 'MATRIX'
    BASE = 0x40088000
    SIZE = 0x200
    EVIDENCE = 'SAM E70 datasheet Bus Matrix chapter; Cobalt 2.1 M7 images set CCFG_SMCNFCS.SDRAMEN.'
    REGISTERS = {0x124: 'CCFG_SMCNFCS', 0x114: 'CCFG_SYSIO', 0x1E4: 'MATRIX_WPMR'}

    def __init__(self, machine):
        super().__init__(machine)
        self.reg = {off: 0 for off in self.REGISTERS}

    @property
    def sdram_enabled(self):
        return bool(self.reg[0x124] & 0x10)

    def read(self, offset, size):
        return self.reg.get(offset) if size == 4 else None

    def write(self, offset, size, value):
        if size != 4 or offset not in self.reg:
            return False
        self.reg[offset] = value
        return True

    def describe(self):
        d = super().describe()
        d.update({name: f'{self.reg[off]:#x}' for off, name in self.REGISTERS.items()}, sdram_enabled=self.sdram_enabled)
        return d


class SDRAMC(Peripheral):
    NAME = 'SDRAMC'
    BASE = 0x40084000
    SIZE = 0x200
    EVIDENCE = 'SAM E70 datasheet SDRAMC chapter; Cobalt 2.1 M7 images enable the SDRAM chip select.'
    STORED = {0x04: 'TR', 0x08: 'CR', 0x10: 'LPR', 0x24: 'MDR', 0x28: 'CFR1', 0x2C: 'OCMS', 0x30: 'OCMS_KEY1', 0x34: 'OCMS_KEY2'}

    def __init__(self, machine, matrix: Matrix):
        super().__init__(machine)
        self.matrix = matrix
        self.mr = 0
        self.reg = {off: 0 for off in self.STORED}
        self.imr = 0
        self.commands = []         # (mode name, address) issued during initialisation
        self.initialised = False
        self.ram_bytes = 0

    def geometry(self):
        cr = self.reg[0x08]
        cols, rows, banks = 8 + (cr & 3), 11 + ((cr >> 2) & 3), 4 if cr & 0x10 else 2
        return cols, rows, banks, (1 << (cols + rows)) * banks * 2

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x00:
            return self.mr
        if offset in self.reg:
            return self.reg[offset]
        if offset == 0x1C:
            return self.imr
        if offset == 0x20:
            return 0                # ISR: no refresh error, no busy write
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            self.mr = value & 7
            if self.mr == 0 and self.commands and not self.initialised:
                self._map_ram()
            return True
        if offset in self.reg:
            self.reg[offset] = value
            return True
        if offset == 0x14:
            self.imr |= value
            return True
        if offset == 0x18:
            self.imr &= ~value
            return True
        return False

    def _map_ram(self):
        if not self.matrix.sdram_enabled:
            raise Trap('SDRAMC set to normal mode while MATRIX CCFG_SMCNFCS.SDRAMEN is clear', self.machine.bus.pc)
        cols, rows, banks, size = self.geometry()
        cpu = self.machine.cpu
        self.initialised, self.ram_bytes = True, size

        def remap():                 # at the next instruction boundary, outside Unicorn's MMIO callback
            cpu.unmap(SDRAM_BASE, SDRAM_WINDOW)
            cpu.map_ram(SDRAM_BASE, size)
            self.machine.ram_regions.append((SDRAM_BASE, size))
        cpu.at(cpu.count, remap)

    def window_access(self, op, offset, size, value=0):
        """Accesses to 0x70000000 before the SDRAM is mapped: initialisation commands."""
        if self.mr == 0:
            raise Trap(f'SDRAM {op} at {SDRAM_BASE + offset:#010x} before initialisation', self.machine.bus.pc)
        self.commands.append((MODES.get(self.mr, f'mode {self.mr}'), SDRAM_BASE + offset))
        return 0

    def describe(self):
        cols, rows, banks, size = self.geometry()
        d = super().describe()
        d.update({name: f'{self.reg[off]:#x}' for off, name in self.STORED.items()}, mode=MODES.get(self.mr),
                 geometry={'columns_bits': cols, 'row_bits': rows, 'banks': banks, 'bytes': size},
                 initialised=self.initialised, mapped_bytes=self.ram_bytes,
                 init_commands=[f'{m} @ {a:#x}' for m, a in self.commands[:24]], init_command_count=len(self.commands))
        return d


class SDRAMWindow(Peripheral):
    NAME = 'SDRAM (command phase)'
    BASE = SDRAM_BASE
    SIZE = SDRAM_WINDOW
    EVIDENCE = 'SDRAMC chapter: during initialisation, any access to the SDRAM area issues the selected command.'

    def __init__(self, machine, sdramc: SDRAMC):
        super().__init__(machine)
        self.sdramc = sdramc

    def read(self, offset, size):
        return self.sdramc.window_access('read', offset, size)

    def write(self, offset, size, value):
        self.sdramc.window_access('write', offset, size, value)
        return True
