"""Synthetic fixtures: a tiny Thumb assembler and a Cobalt update-container encoder. Original test code; no
vendor firmware or bytes are used."""
from __future__ import annotations

import hashlib
import struct

BASE = 0x410000
HEAD = bytes([0xF0, 0x00, 0x21, 0x07, 0x19, 0x00])
SRAM = {'panel': 0x20000000, 'master': 0x20400000, 'slave': 0x20400000}


class Asm:
    """Two-pass assembler for the handful of 16-bit Thumb encodings the tests need."""

    def __init__(self, base):
        self.base, self.items, self.labels, self.pool = base, [], {}, []

    def label(self, name):
        self.items.append(('label', name))

    def _op(self, fn):
        self.items.append(('op', fn))

    def raw(self, half):
        self._op(lambda a, L: half)

    def movs(self, rd, imm):
        self.raw(0x2000 | rd << 8 | imm)

    def subs(self, rd, rn, rm):
        self.raw(0x1A00 | rm << 6 | rn << 3 | rd)

    def tst(self, rn, rm):
        self.raw(0x4200 | rm << 3 | rn)

    def cmp(self, rn, imm):
        self.raw(0x2800 | rn << 8 | imm)

    @staticmethod
    def _imm(off):
        if off % 4 or not 0 <= off <= 124:
            raise ValueError(f'16-bit LDR/STR immediate offset {off:#x} out of range (0-124, multiple of 4)')
        return off // 4

    def str(self, rt, rn, off=0):
        self.raw(0x6000 | self._imm(off) << 6 | rn << 3 | rt)

    def ldr(self, rt, rn, off=0):
        self.raw(0x6800 | self._imm(off) << 6 | rn << 3 | rt)

    def ldr_const(self, rd, value):
        idx = len(self.pool)
        self.pool.append(value)
        self._op(lambda a, L, i=idx: 0x4800 | rd << 8 | ((L['__pool'] + 4 * i - ((a + 4) & ~3)) // 4))

    def b(self, name):
        self._op(lambda a, L: 0xE000 | ((L[name] - (a + 4)) >> 1) & 0x7FF)

    def bne(self, name):
        self._op(lambda a, L: 0xD100 | ((L[name] - (a + 4)) >> 1) & 0xFF)

    def beq(self, name):
        self._op(lambda a, L: 0xD000 | ((L[name] - (a + 4)) >> 1) & 0xFF)

    def assemble(self) -> bytes:
        addr, L = self.base, {}
        for kind, v in self.items:
            if kind == 'label':
                L[v] = addr
            else:
                addr += 2
        L['__pool'] = (addr + 3) & ~3
        self.labels = L
        out, addr = bytearray(), self.base
        for kind, v in self.items:
            if kind == 'op':
                out += struct.pack('<H', v(addr, L) & 0xFFFF)
                addr += 2
        out += b'\x00' * (L['__pool'] - addr)
        for value in self.pool:
            out += struct.pack('<I', value & 0xFFFFFFFF)
        return bytes(out)


def image(role, code: bytes, packets: int | None = None, vectors: dict | None = None, code_offset: int = 0x40) -> bytes:
    """Vector table (SP, reset -> code at +code_offset, optional {exception number: address}) followed by
    code, padded to whole 128-byte packets."""
    table = [SRAM[role] + 0x1000, (BASE + code_offset) | 1] + [0] * (code_offset // 4 - 2)
    for exc, address in (vectors or {}).items():
        table[exc] = address | 1
    body = struct.pack('<%dI' % len(table), *table) + code
    n = packets or -(-len(body) // 128)
    return body + b'\x00' * (n * 128 - len(body))


def container(role, img: bytes, padding: int = 0) -> bytes:
    r = ('panel', 'master', 'slave').index(role)
    count = len(img) // 128
    out = bytearray(HEAD + bytes([r, 0x7F, count & 127, count >> 7, 0xF7]))
    for i in range(count):
        u = bytearray(133)
        u[:128] = img[i * 128:(i + 1) * 128]
        u[130] = padding
        body = bytearray()
        for g in range(19):
            bits = 0
            for j in range(7):
                b = u[g * 7 + j]
                body.append(b & 127)
                bits |= (b >> 7) << (6 - j)
            body.append(bits)
        s = sum(u[:128])
        out += HEAD + bytes([r, 0, i & 127, i >> 7]) + body + bytes([(s >> 8) & 15, (s >> 12) & 15, s & 15, (s >> 4) & 15, 0xF7])
    out += HEAD + bytes([r, 0x7E, 0xF7])
    return bytes(out)


def manifest_for(role, raw: bytes, img: bytes, file='synthetic.syx') -> dict:
    sp, reset = struct.unpack_from('<II', img)
    return {role: {'role': role, 'file': file, 'container_bytes': len(raw), 'image_bytes': len(img),
                   'container_sha256': hashlib.sha256(raw).hexdigest(), 'image_sha256': hashlib.sha256(img).hexdigest(),
                   'sp': hex(sp), 'reset': hex(reset)}}
