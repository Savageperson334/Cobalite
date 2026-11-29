"""Cortex-M System Control Space (0xE000E000-0xE000EFFF), modelled register by register.

Evidence: ARMv7-M Architecture Reference Manual (B3.2 System Control Block, B3.5 Protected Memory System
Architecture). Plain registers are 32-bit storage with the architectural write mask. Storing VTOR does not
yet relocate exception entry, and storing CPACR does not change Unicorn's internal FPU enable state; the
emulator has no exception delivery yet.

Cortex-M7 cache control (h3 mode, master/slave): CCR, CSSELR and the read-only CLIDR/CTR/CCSIDR identify
16 KB instruction and data caches (SAM E70 datasheet) with the Cortex-M7 TRM geometry: data cache 4-way,
instruction cache 2-way, 32-byte lines. CCSIDR attribute bits [31:28] are not verified. Cache maintenance
operations (0xE000EF50-0xE000EF78) are accepted and counted as no-ops: the emulator has no caches, so memory
is always coherent, which hides any cache-maintenance bug in the firmware.

SysTick (h3 mode): SYST_CSR/RVR/CVR/CALIB. Virtual time is one processor cycle per emulated instruction, an
approximation, not a cycle-accurate count. Each count-to-zero with TICKINT set pends the SysTick exception
in emulator/exceptions.py.

Interrupt control (h3 mode): ICSR (VECTACTIVE, VECTPENDING, ISRPENDING, PendSV/SysTick set/clear), AIRCR
(VECTKEY-protected; PRIGROUP stored; SYSRESETREQ and VECTCLRACTIVE trap), SCR and CCR are served from the
exception model's state.

Priorities and NVIC (h3 mode): SHPR1-3 (0xE000ED18-0xE000ED23) and NVIC_IPR (0xE000E400-0xE000E4EF) are
byte-addressable; unimplemented low priority bits read as zero. NVIC_ISER/ICER keep enables; ISPR/ICPR set
and clear pending state in the exception model, which delivers interrupts.

The MPU (h3 mode) stores its configuration (TYPE/CTRL/RNR/RBAR/RASR) per region, including the RBAR
VALID/REGION shortcut, but does not enforce protection: Unicorn does not model the MPU. Region counts come
from the MCU datasheets: 8 regions on SAM4E (Cortex-M4), 16 on SAM E70 (Cortex-M7).
Anything else in the SCS traps.
"""
from __future__ import annotations

from ..bus import Peripheral

# offset: (name, reset value, writable mask)
VTOR = (0xD08, ('VTOR', 0x00000000, 0xFFFFFF80))
CPACR = (0xD88, ('CPACR', 0x00000000, 0x00F00000))
SHCSR = (0xD24, ('SHCSR', 0x00000000, 0x0007FD8B))   # fault handler enables and active/pending state
MPU_TYPE, MPU_CTRL, MPU_RNR, MPU_RBAR, MPU_RASR = 0xD90, 0xD94, 0xD98, 0xD9C, 0xDA0
CCR = (0xD14, ('CCR', 0x00000200, 0x0007031B))     # reset: STKALIGN; IC/DC/BP enables at bits 17/16/18
CLIDR, CTR, CCSIDR, CSSELR = 0xD78, 0xD7C, 0xD80, 0xD84
M7_CACHE_ID = {'clidr': 0x09000003, 'ctr': 0x8303C003,
               'ccsidr_data': 0xF0000000 | (127 << 13) | (3 << 3) | 1,          # 16 KB, 4-way, 32 B lines
               'ccsidr_instruction': 0xF0000000 | (255 << 13) | (1 << 3) | 1}   # 16 KB, 2-way, 32 B lines
CACHE_OPS = {0xF50: 'ICIALLU', 0xF58: 'ICIMVAU', 0xF5C: 'DCIMVAC', 0xF60: 'DCISW', 0xF64: 'DCCMVAU',
             0xF68: 'DCCMVAC', 0xF6C: 'DCCSW', 0xF70: 'DCCIMVAC', 0xF74: 'DCCISW', 0xF78: 'BPIALL'}
SYST_CSR, SYST_RVR, SYST_CVR, SYST_CALIB = 0x010, 0x014, 0x018, 0x01C
SHPR_START, SHPR_END = 0xD18, 0xD24
IPR_START, IPR_END = 0x400, 0x4F0
ISER, ICER, ISPR, ICPR = 0x100, 0x180, 0x200, 0x280
ICSR, AIRCR = 0xD04, 0xD0C
SCR = (0xD10, ('SCR', 0x00000000, 0x00000016))


class SystemControl(Peripheral):
    NAME = 'SCS'
    BASE = 0xE000E000
    SIZE = 0x1000
    EVIDENCE = 'ARMv7-M ARM B3.2/B3.5; registers limited to those observed in Cobalt 2.1 startup traces.'

    def __init__(self, machine=None, registers=(VTOR, CPACR), mpu_regions: int = 0, m7_caches: bool = False,
                 systick: bool = False, prio_bits: int = 8):
        super().__init__(machine)
        registers = tuple(registers) + ((CCR, SCR) if systick else ())
        self.prio_mask = (0xFF << (8 - prio_bits)) & 0xFF
        self.exc = None                         # ExceptionModel, attached by the machine in h3 mode
        self._syst_cb = None
        self.m7_caches, self.cache_ops, self.csselr = m7_caches, {}, 0
        self.systick = systick
        self.syst_csr, self.syst_rvr, self.syst_start, self.syst_cvr_base, self.syst_last_read = 0, 0, 0, 0, 0
        self.defs = dict(registers)
        self.values = {off: d[1] for off, d in self.defs.items()}
        self.nvic = systick                     # NVIC/priority storage is enabled together with SysTick (h3)
        self.priority = bytearray(SHPR_END)     # indexed by SCS offset: IPR bytes at 0x400.., SHPR at 0xD18..
        self.irq_enabled = [0] * 8
        self.irq_pending = [0] * 8
        self.mpu_regions = mpu_regions
        self.mpu_ctrl, self.mpu_rnr = 0, 0
        self.rbar = [0] * mpu_regions
        self.rasr = [0] * mpu_regions

    # SysTick -----------------------------------------------------------------------------------------
    def _now(self):
        return self.machine.cpu.count if self.machine else 0

    # ARMv7-M B3.3: enabled with CVR = 0, the counter loads RVR on the first tick without a count-to-zero
    # event; otherwise it counts down from CVR. Each time it reaches 0 COUNTFLAG sets (and the exception
    # pends if TICKINT); it reloads RVR on the following tick.
    def _syst_first(self):
        return self.syst_cvr_base if self.syst_cvr_base else self.syst_rvr + 1

    def syst_current(self):
        if not self.syst_csr & 1 or self.syst_rvr == 0:
            return self.syst_cvr_base
        elapsed, first = self._now() - self.syst_start, self._syst_first()
        if elapsed < first:
            return self.syst_cvr_base - elapsed if self.syst_cvr_base else (self.syst_rvr - elapsed + 1 if elapsed else 0)
        k = (elapsed - first) % (self.syst_rvr + 1)
        return 0 if k == 0 else self.syst_rvr - (k - 1)

    def syst_reloads(self, t):
        """How many times the counter has reached 0 by virtual time t."""
        if not self.syst_csr & 1 or self.syst_rvr == 0:
            return 0
        elapsed, first = t - self.syst_start, self._syst_first()
        return 0 if elapsed < first else 1 + (elapsed - first) // (self.syst_rvr + 1)

    @property
    def ccr(self):
        return self.values.get(0xD14, 0x200)

    def _syst_schedule(self):
        cpu = self.machine.cpu if self.machine else None
        if cpu is None:
            return
        if self._syst_cb is not None:
            cpu.cancel(self._syst_cb)
            self._syst_cb = None
        if self.syst_csr & 0b11 == 0b11 and self.syst_rvr:
            def wrap():
                if self.exc is None:
                    from ..bus import Trap
                    raise Trap('SysTick exception due; exceptions are not modelled in this mode', cpu.pc)
                self.exc.pend(15)
                cpu.at(cpu.count + self.syst_rvr + 1, wrap)
            self._syst_cb = wrap
            cpu.at(self.syst_start + self._syst_first(), wrap)

    def _bytes(self, offset, size):
        return (SHPR_START <= offset and offset + size <= SHPR_END) or (IPR_START <= offset and offset + size <= IPR_END)

    def _icsr(self):
        exc = self.exc
        active = exc.active[-1] if exc and exc.active else 0
        best = exc.best_pending() if exc else None
        value = active | ((best or 0) << 12)
        if exc:
            value |= (len(exc.active) <= 1) << 11
            value |= bool(any(e >= 16 for e in exc.pending)) << 22
            value |= (15 in exc.pending) << 26
            value |= (14 in exc.pending) << 28
        return value

    def read(self, offset, size):
        if self.nvic and size == 4 and offset == ICSR:
            return self._icsr()
        if self.nvic and size == 4 and offset == AIRCR:
            return 0xFA050000 | ((self.exc.prigroup if self.exc else 0) << 8)
        if self.nvic and self._bytes(offset, size):
            return int.from_bytes(self.priority[offset:offset + size], 'little')
        if self.nvic and size == 4 and ISER <= offset < ICPR + 0x20:
            bank = (offset & 0x7F) // 4
            if bank < 8:
                return (self.irq_enabled if offset < ISPR else self.irq_pending)[bank]
        if size != 4:
            return None
        if offset in self.defs:
            return self.values[offset]
        if self.systick:
            if offset == SYST_CSR:               # COUNTFLAG (bit 16): counter reached 0 since the last read
                now = self._now()
                flag = self.syst_reloads(now) > self.syst_reloads(self.syst_last_read)
                self.syst_last_read = now
                return self.syst_csr | (flag << 16)
            if offset == SYST_RVR:
                return self.syst_rvr
            if offset == SYST_CVR:
                return self.syst_current()
            if offset == SYST_CALIB:
                return 0x80000000            # NOREF: no reference clock; TENMS unknown (0)
        if self.m7_caches:
            if offset == CLIDR:
                return M7_CACHE_ID['clidr']
            if offset == CTR:
                return M7_CACHE_ID['ctr']
            if offset == CSSELR:
                return self.csselr
            if offset == CCSIDR:
                return M7_CACHE_ID['ccsidr_instruction' if self.csselr & 1 else 'ccsidr_data']
        if self.mpu_regions:
            if offset == MPU_TYPE:
                return self.mpu_regions << 8
            if offset == MPU_CTRL:
                return self.mpu_ctrl
            if offset == MPU_RNR:
                return self.mpu_rnr
            if offset == MPU_RBAR:
                return self.rbar[self.mpu_rnr] | self.mpu_rnr
            if offset == MPU_RASR:
                return self.rasr[self.mpu_rnr]
        return None

    def write(self, offset, size, value):
        from ..bus import Trap
        if self.nvic and size == 4 and offset == ICSR:
            if value & (1 << 31):
                raise Trap('NMIPENDSET written; NMI is not modelled', self.machine.bus.pc)
            for setbit, clrbit, exc in ((28, 27, 14), (26, 25, 15)):
                if value & (1 << setbit):
                    self.exc.pend(exc)
                if value & (1 << clrbit):
                    self.exc.unpend(exc)
            return True
        if self.nvic and size == 4 and offset == AIRCR:
            if value >> 16 != 0x05FA:
                return True                      # writes without VECTKEY are ignored (ARMv7-M B3.2.6)
            if value & 0x4:
                raise Trap('SYSRESETREQ: firmware requested a system reset', self.machine.bus.pc)
            if value & 0x3:
                raise Trap('VECTRESET/VECTCLRACTIVE written; not modelled', self.machine.bus.pc)
            self.exc.prigroup = (value >> 8) & 7
            return True
        if self.nvic and self._bytes(offset, size):
            masked = bytes(b & self.prio_mask for b in value.to_bytes(size, 'little'))
            self.priority[offset:offset + size] = masked
            if self.exc:
                self.machine.cpu.boundary_soon()
            return True
        if self.nvic and size == 4 and ISER <= offset < ICPR + 0x20:
            bank = (offset & 0x7F) // 4
            if bank >= 8:
                return False
            if offset < ICER:
                self.irq_enabled[bank] |= value
                self.machine.cpu.boundary_soon()
            elif offset < ISPR:
                self.irq_enabled[bank] &= ~value
            else:
                for bit in range(32):
                    if value >> bit & 1:
                        (self.exc.pend if offset < ICPR else self.exc.unpend)(16 + bank * 32 + bit)
            return True
        if size != 4:
            return False
        if offset in self.defs:
            self.values[offset] = value & self.defs[offset][2]
            return True
        if self.systick:
            if offset == SYST_CSR:
                if value & 0b101 == 0b001:
                    return False                 # enabling with the external reference clock: not modelled
                if value & 1 and not self.syst_csr & 1:
                    self.syst_start = self.syst_last_read = self._now()
                self.syst_csr = value & 0b111
                self._syst_schedule()
                return True
            if offset == SYST_RVR:
                self.syst_rvr = value & 0xFFFFFF
                self._syst_schedule()
                return True
            if offset == SYST_CVR:               # any write clears the counter
                self.syst_cvr_base, self.syst_start = 0, self._now()
                self._syst_schedule()
                return True
        if self.m7_caches:
            if offset == CSSELR:
                self.csselr = value & 0xF
                return True
            if offset in CACHE_OPS:
                name = CACHE_OPS[offset]
                self.cache_ops[name] = self.cache_ops.get(name, 0) + 1
                return True
        if self.mpu_regions:
            if offset == MPU_CTRL:
                self.mpu_ctrl = value & 0x7
                return True
            if offset == MPU_RNR:
                if value >= self.mpu_regions:
                    return False
                self.mpu_rnr = value
                return True
            if offset == MPU_RBAR:
                if value & 0x10:                       # VALID: REGION field selects the region
                    region = value & 0xF
                    if region >= self.mpu_regions:
                        return False
                    self.mpu_rnr = region
                self.rbar[self.mpu_rnr] = value & 0xFFFFFFE0
                return True
            if offset == MPU_RASR:
                self.rasr[self.mpu_rnr] = value
                return True
        return False

    def mpu_map(self) -> list[dict]:
        out = []
        for i in range(self.mpu_regions):
            if self.rasr[i] & 1:
                size = 2 ** (((self.rasr[i] >> 1) & 0x1F) + 1)
                out.append({'region': i, 'base': f'{self.rbar[i]:#010x}', 'bytes': size, 'rasr': f'{self.rasr[i]:#010x}'})
        return out

    def describe(self):
        d = super().describe()
        d['registers'] = {f'{self.BASE + off:#010x}': name for off, (name, *_rest) in self.defs.items()}
        if self.m7_caches:
            d['cache_maintenance_ops'] = dict(self.cache_ops)
        if self.nvic:
            d['nvic'] = {'enabled_irqs': [b * 32 + i for b in range(8) for i in range(32) if self.irq_enabled[b] >> i & 1],
                         'pending_irqs': [b * 32 + i for b in range(8) for i in range(32) if self.irq_pending[b] >> i & 1],
                         'system_handler_priorities': self.priority[SHPR_START:SHPR_END].hex()}
        if self.systick:
            d['systick'] = {'csr': f'{self.syst_csr:#x}', 'reload': self.syst_rvr}
        if self.mpu_regions:
            d['mpu'] = {'regions': self.mpu_regions, 'ctrl': f'{self.mpu_ctrl:#x}', 'enabled_regions': self.mpu_map(),
                        'enforced': False}
        return d
