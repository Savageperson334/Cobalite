"""Deterministic MMIO dispatch, access ledger and traps.

Peripheral models register an address window. Any access no model claims raises Trap, which stops the
run with the exact address, width, value and PC. There is no catch-all peripheral RAM and no default
"ready" value.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass


class Trap(Exception):
    """Execution stopped on an access or event the emulator does not model."""

    def __init__(self, reason: str, pc: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.pc = pc


@dataclass
class Access:
    pc: int
    op: str          # 'read' | 'write'
    address: int
    size: int
    value: int
    model: str

    def as_dict(self):
        return {'pc': f'{self.pc:#x}', 'op': self.op, 'address': f'{self.address:#010x}', 'size': self.size,
                'value': f'{self.value:#x}', 'model': self.model}


class Peripheral:
    """Base class. Subclasses set NAME, BASE and SIZE, and implement read/write for offsets they model.
    Returning None from read() or False from write() means 'not modeled' and traps."""
    NAME = 'peripheral'
    BASE = 0
    SIZE = 0
    EVIDENCE = ''

    def __init__(self, machine=None):
        self.machine = machine

    def read(self, offset: int, size: int):
        return None

    def write(self, offset: int, size: int, value: int) -> bool:
        return False

    def describe(self) -> dict:
        return {'name': self.NAME, 'base': f'{self.BASE:#010x}', 'size': self.SIZE, 'evidence': self.EVIDENCE}


class Bus:
    def __init__(self, keep: int = 4000):
        self.peripherals: list[Peripheral] = []
        self.ledger: list[Access] = []
        self.keep = keep
        self.counts: Counter = Counter()
        self.pc_state = None  # NativeCPU's shared hook state, when the per-instruction hook runs in C
        self._pc = 0         # updated by the CPU backend before each instruction

    @property
    def pc(self):
        """Address of the instruction being executed (for ledger entries and trap reports)."""
        st = self.pc_state
        return self._pc if st is None else st.bus_pc

    @pc.setter
    def pc(self, value):
        if self.pc_state is None:
            self._pc = value
        else:
            self.pc_state.bus_pc = value

    def attach(self, p: Peripheral):
        for q in self.peripherals:
            if p.BASE < q.BASE + q.SIZE and q.BASE < p.BASE + p.SIZE:
                raise ValueError(f'{p.NAME} overlaps {q.NAME}')
        self.peripherals.append(p)
        return p

    def find(self, address: int):
        for p in self.peripherals:
            if p.BASE <= address < p.BASE + p.SIZE:
                return p
        return None

    def _log(self, op, address, size, value, model):
        self.counts[(op, address, model)] += 1
        if len(self.ledger) < self.keep:
            self.ledger.append(Access(self.pc, op, address, size, value, model))

    def read(self, address: int, size: int) -> int:
        p = self.find(address)
        value = p.read(address - p.BASE, size) if p else None
        if value is None:
            self._log('read', address, size, 0, 'unmodeled')
            raise Trap(f'unmodeled read at {address:#010x} ({size} bytes)', self.pc)
        value &= (1 << (8 * size)) - 1
        self._log('read', address, size, value, p.NAME)
        return value

    def write(self, address: int, size: int, value: int):
        value &= (1 << (8 * size)) - 1
        p = self.find(address)
        if not p or not p.write(address - p.BASE, size, value):
            self._log('write', address, size, value, 'unmodeled')
            raise Trap(f'unmodeled write at {address:#010x} ({size} bytes, value {value:#x})', self.pc)
        self._log('write', address, size, value, p.NAME)

    def summary(self) -> list[dict]:
        return [{'op': op, 'address': f'{a:#010x}', 'model': m, 'count': n}
                for (op, a, m), n in sorted(self.counts.items(), key=lambda kv: (kv[0][1], kv[0][0]))]
