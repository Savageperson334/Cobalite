"""Compose one processor: Unicorn CPU, bus and the peripheral models enabled by a mode.

Modes
  strict  no peripheral models: the first MMIO access stops (matches the pinned interpreter's strict runs)
  scb     VTOR and CPACR storage only (matches the pinned interpreter's SCB runs)
  h3      every evidence-backed model implemented so far (see research/H3-progress.md)
"""
from __future__ import annotations

import unicorn

from .bus import Bus
from .cpu import UnicornCPU
from .peripherals import EEFC, ERASED_SIGNATURE, PIO, PMC, WDT, FlashWindow, SystemControl
from .peripherals.scs import CPACR, SHCSR, VTOR

MODES = ('strict', 'scb', 'h3')
MMIO_WINDOWS = [(0x00400000, 0x10000),     # flash below the application (bootloader region / EEFC read modes)
                (0x40000000, 0x200000),    # SAM peripheral space, including the 0x400E0000 system controller
                (0xE000E000, 0x1000)]      # Cortex-M System Control Space


class Machine:
    def __init__(self, image, mode: str = 'h3', signature=ERASED_SIGNATURE, fill: int = 0xA5):
        if mode not in MODES:
            raise ValueError(f'unknown mode {mode!r}; choose from {", ".join(MODES)}')
        self.image, self.mode, self.fill = image, mode, fill
        self.bus = Bus()
        self.models = []
        if mode == 'scb':
            self.models.append(self.bus.attach(SystemControl(self)))
        if mode == 'h3':
            self.scs = self.bus.attach(SystemControl(self, (VTOR, CPACR, SHCSR), mpu_regions=image.memory.mpu_regions,
                                                       m7_caches=image.memory.cpu_model == 'CORTEX_M7', systick=True))
            self.models.append(self.scs)
        if mode == 'h3':
            self.eefc = self.bus.attach(EEFC(self, image.memory.eefc_base, signature))
            self.models.append(self.eefc)
            self.models.append(self.bus.attach(FlashWindow(self, self.eefc)))
            self.models.append(self.bus.attach(PMC(self, image.memory.pmc_base, has_pcr=image.memory.cpu_model == 'CORTEX_M7')))
            self.models.append(self.bus.attach(WDT(self)))
            self.pio = [self.bus.attach(PIO(self, i)) for i in range(5)]
            self.models.extend(self.pio)
        self.cpu = UnicornCPU(image, self.bus, MMIO_WINDOWS, fill)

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
            'instructions_completed': cpu.count - (1 if result['trapped'] else 0),
            'stop_pc': f'{result["stop_pc"]:#x}',
            'reason': result['reason'],
            'registers': {k: f'{v:#010x}' for k, v in regs.items()},
            'flags': cpu.flags(),
            'last_pcs': [f'{a:#x}' for a in cpu.trace],
            'mmio_first_accesses': [a.as_dict() for a in self.bus.ledger[:200]],
            'mmio_summary': self.bus.summary(),
            'sram': {'fill_byte': f'{self.fill:#04x}', 'bytes_written': sum(cpu.sram_written),
                     'written_ranges_256_plus': [{'start': f'{s:#010x}', 'bytes': n} for s, n in ranges]},
            'models': [m.describe() for m in self.models],
            'caveats': 'Instruction counts are emulator steps, not cycles. No interrupts, exceptions, timers or '
                       'inter-processor links are modelled unless listed in models.',
        }

