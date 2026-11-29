"""Compose one processor: Unicorn CPU, bus and the peripheral models enabled by a mode.

Modes
  strict  no peripheral models: the first MMIO access stops (matches the pinned interpreter's strict runs)
  scb     VTOR and CPACR storage only (matches the pinned interpreter's SCB runs)
  h3      every evidence-backed model implemented so far (see research/H3-progress.md)
"""
from __future__ import annotations

import unicorn

from .bus import Bus, Trap
from .cpu import INTR_NAMES, UnicornCPU
from .exceptions import ExceptionModel
from . import board as boards
from .peripherals import (AFEC, PWM, QSPI, SPI, TC, TWIHS, XDMAC, SPIWithPDC, E70UART, USART, EEFC, BootMemory, ERASED_SIGNATURE, PIO, PMC, SDRAMC, UART, WDT, FlashWindow, Matrix,
                          SDRAMWindow, SystemControl)
from .peripherals.scs import CPACR, SHCSR, VTOR

MODES = ('strict', 'scb', 'h3')
MMIO_WINDOWS = [(0x00400000, 0x10000),     # flash below the application (bootloader region / EEFC read modes)
                (0x40000000, 0x200000),    # SAM peripheral space, including the 0x400E0000 system controller
                (0xE000E000, 0x1000)]      # Cortex-M System Control Space


class Machine:
    def __init__(self, image, mode: str = 'h3', signature=ERASED_SIGNATURE, fill: int = 0xA5,
                 board: str = 'strict', slave_instance: str = 'A'):
        if mode not in MODES:
            raise ValueError(f'unknown mode {mode!r}; choose from {", ".join(MODES)}')
        self.image, self.mode, self.fill = image, mode, fill
        self.board = boards.make(board, image.role, slave_instance)
        self.bus = Bus()
        self.models = []
        windows = list(MMIO_WINDOWS)
        if mode == 'scb':
            self.models.append(self.bus.attach(SystemControl(self)))
        if mode == 'h3':
            self.scs = self.bus.attach(SystemControl(self, (VTOR, CPACR, SHCSR), mpu_regions=image.memory.mpu_regions,
                                                       m7_caches=image.memory.cpu_model == 'CORTEX_M7', systick=True,
                                                       prio_bits=image.memory.prio_bits))
            self.models.append(self.scs)
        if mode == 'h3':
            self.eefc = self.bus.attach(EEFC(self, image.memory.eefc_base, signature))
            self.models.append(self.eefc)
            self.models.append(self.bus.attach(FlashWindow(self, self.eefc)))
            self.pmc = self.bus.attach(PMC(self, image.memory.pmc_base, has_pcr=image.memory.cpu_model == 'CORTEX_M7'))
            self.models.append(self.pmc)
            self.models.append(self.bus.attach(WDT(self)))
            self.pio = [self.bus.attach(PIO(self, i)) for i in range(5)]
            self.models.extend(self.pio)
            self.uarts = {}
            if image.role == 'panel':        # SAM4E UART0 0x400E0600 (PID 7), UART1 0x40060600 (PID 45)
                self.uarts['UART0'] = self.bus.attach(UART(self, 'UART0', 0x400E0600, 7))
                self.uarts['UART1'] = self.bus.attach(UART(self, 'UART1', 0x40060600, 45))
                self.afec = [self.bus.attach(AFEC(self, 'AFEC0', 0x400B0000, 30)),
                             self.bus.attach(AFEC(self, 'AFEC1', 0x400B4000, 31))]
                self.models.extend(self.afec)
                self.models.append(self.bus.attach(PWM(self)))
                self.spi = self.bus.attach(SPIWithPDC(self, 'SPI', 0x40088000, 19))
                self.models.append(self.spi)
                for i, base in enumerate((0x40090000, 0x40094000, 0x40098000)):
                    self.models.append(self.bus.attach(TC(self, f'TC{i}', base, [21 + 3 * i + c for c in range(3)], e70=False)))
            else:
                for i, (base, pid) in enumerate(((0x40024000, 13), (0x40028000, 14), (0x4002C000, 15))):
                    self.uarts[f'USART{i}'] = self.bus.attach(USART(self, f'USART{i}', base, pid))
                for i, (base, pid) in enumerate(((0x400E0800, 7), (0x400E0A00, 8), (0x400E1A00, 44),
                                                 (0x400E1C00, 45), (0x400E1E00, 46))):
                    self.uarts[f'UART{i}'] = self.bus.attach(E70UART(self, f'UART{i}', base, pid))
                for name, base, pid in (('TWIHS0', 0x40018000, 19), ('TWIHS1', 0x4001C000, 20), ('TWIHS2', 0x40060000, 41)):
                    self.models.append(self.bus.attach(TWIHS(self, name, base, pid)))
                for name, base, first in (('TC0', 0x4000C000, 23), ('TC1', 0x40010000, 26), ('TC2', 0x40014000, 47),
                                          ('TC3', 0x40054000, 50)):
                    self.models.append(self.bus.attach(TC(self, name, base, [first, first + 1, first + 2], e70=True)))
                self.spis = {}
                for name, base, pid in (('SPI0', 0x40008000, 21), ('SPI1', 0x40058000, 42)):
                    self.spis[name] = self.bus.attach(SPI(self, name, base, pid))
                    self.models.append(self.spis[name])
                self.spis['QSPI'] = self.bus.attach(QSPI(self))
                self.models.append(self.spis['QSPI'])
                self.xdmac = self.bus.attach(XDMAC(self))
                self.models.append(self.xdmac)
                # XDMAC peripheral request numbers (SAM E70 datasheet): TX, RX per port.
                self.dma_targets = {}
                for name, tx in (('USART0', 7), ('USART1', 9), ('USART2', 11), ('UART0', 20), ('UART1', 22),
                                 ('UART2', 24), ('UART3', 26), ('UART4', 28)):
                    port = self.uarts[name]
                    port.dma_tx_id, port.dma_rx_id = tx, tx + 1
                    self.dma_targets[tx], self.dma_targets[tx + 1] = port, port
                for name, tx in (('SPI0', 1), ('SPI1', 3), ('QSPI', 5)):
                    spi = self.spis[name]
                    spi.dma_tx_id, spi.dma_rx_id = tx, tx + 1
                    self.dma_targets[tx], self.dma_targets[tx + 1] = spi, spi
                self.matrix = self.bus.attach(Matrix(self))
                self.sdramc = self.bus.attach(SDRAMC(self, self.matrix))
                self.bus.attach(SDRAMWindow(self, self.sdramc))
                self.models += [self.matrix, self.sdramc]
                windows.append((0x70000000, 0x01000000))
                self.models.append(self.bus.attach(BootMemory(self, image.data)))
                windows.append((0x00000000, 0x00400000))
            self.models.extend(self.uarts.values())
        self.cpu = UnicornCPU(image, self.bus, windows, fill)
        self.exceptions = None
        if mode == 'h3':
            self.exceptions = ExceptionModel(self, image.memory.prio_bits)
            self.scs.exc = self.exceptions
            self.cpu.on_boundary = self._boundary
        self.ram_regions = [(self.cpu.sram_base, self.cpu.sram_size)]

    def _display(self):
        if getattr(self, 'spi', None) is None or self.image.role != 'panel':
            return None
        from .display import OLED
        return OLED().feed(self.spi.tx).describe()

    def cpu_ram_ok(self, address, size) -> bool:
        return any(b <= address and address + size <= b + n for b, n in self.ram_regions)

    def _boundary(self, kind, value):
        if kind == 'intr':
            if value == 8:
                self.exceptions.exit(self.cpu.pc | 1)
            elif value == 2:
                self.exceptions.svc()
            else:
                raise Trap(f'{INTR_NAMES.get(value, "processor exception")} (Unicorn interrupt {value}); '
                           'fault handlers are not modelled', self.cpu.pc)
        self.exceptions.service()

    def run(self, limit: int) -> dict:
        return self.cpu.run(limit)

    def report(self, result: dict, limit: int) -> dict:
        cpu, img = self.cpu, self.image
        regs = cpu.registers()
        ranges = cpu.written_ranges(min_len=256)
        return {
            'format': 'cobalite-emulator-run-v1',
            'role': img.role,
            'image_sha256': img.report['image_sha256'],
            'mcu': img.memory.mcu,
            'backend': f'unicorn {unicorn.__version__} ({img.memory.cpu_model})',
            'mode': self.mode,
            'instruction_limit': limit,
            'instructions_completed': cpu.completed,
            'stop_pc': f'{result["stop_pc"]:#x}',
            'reason': result['reason'],
            'registers': {k: f'{v:#010x}' for k, v in regs.items()},
            'flags': cpu.flags(),
            'last_pcs': [f'{a:#x}' for a in cpu.trace],
            'mmio_first_accesses': [a.as_dict() for a in self.bus.ledger[:200]],
            'mmio_summary': self.bus.summary(),
            'sram': {'fill_byte': f'{self.fill:#04x}', 'bytes_written': sum(cpu.sram_written),
                     'written_ranges_256_plus': [{'start': f'{s:#010x}', 'bytes': n} for s, n in ranges]},
            'board': self.board.describe(),
            'display': self._display(),
            'models': [m.describe() for m in self.models] + ([self.exceptions.describe()] if self.exceptions else []),
            'caveats': 'Instruction counts are emulator steps, not cycles. No interrupts, exceptions, timers or '
                       'inter-processor links are modelled unless listed in models.',
        }

