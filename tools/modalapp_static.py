#!/usr/bin/env python3
"""Static look inside the MODALapp 3.0 Windows installer: what does the vendor updater say and expect?

Reads bytes only. Nothing from the installer is ever executed, loaded as code or installed, and nothing is
sent anywhere. The installer is an Inno Setup 6.3 package holding one file, MODALapp.exe; this tool

  1. checks the installer against a pinned SHA-256 (only the file that was analysed is accepted),
  2. decompresses the Inno Setup data stream, undoes its call-instruction filter and checks the result
     against the SHA-1 the installer itself stores for the file,
  3. prints the facts research/update-protocol.md relies on: the updater's error-code table (decoded from the
     jump table of the function that turns a code into text), the firmware file names, the user instruction
     for entering the bootloader and the updater's default settings.

The unpacked program is written to --out (default cobalt_work/modalapp/, which is ignored) so the addresses
quoted in the research note can be checked with any disassembler. Never commit it.

    python tools/modalapp_static.py "CobaltStock/MODALapp V3.0 Setup.exe"
"""
from __future__ import annotations

import argparse
import hashlib
import lzma
import pathlib
import re
import struct
import sys
import zlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
INSTALLER_SHA256 = '1062b6ed083fdeea6907b34cd1befe3fdd7ec3cd376ef138a6a865965b9c72d4'
LOADER_MAGIC = b'rDlPtS\xcd\xe6\xd7\x7b\x0b\x2a'
SETUP_ID = b'Inno Setup Setup Data (6.3.0)'


class Refused(Exception):
    pass


def lzma1(data: bytes) -> bytes:
    props, size = data[0], struct.unpack_from('<I', data, 1)[0]
    f = [{'id': lzma.FILTER_LZMA1, 'dict_size': size, 'lc': props % 9, 'lp': props // 9 % 5, 'pb': props // 45}]
    return lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=f).decompress(data[5:])


def header_block(d: bytes, pos: int):
    """One Inno Setup header block: CRC, stored size, compressed flag, then 4 KiB pieces each with a CRC."""
    _, size, compressed = struct.unpack_from('<IIB', d, pos)
    pos += 9
    end, raw = pos + size, b''
    while pos < end:
        n = min(4096, end - pos - 4)
        piece = d[pos + 4:pos + 4 + n]
        if zlib.crc32(piece) != struct.unpack_from('<I', d, pos)[0]:
            raise Refused('header piece fails its CRC')
        raw += piece
        pos += 4 + n
    return (lzma1(raw) if compressed else raw), end


def undo_call_filter(data: bytes) -> bytes:
    """Inno Setup stores executables with the targets of x86 CALL/JMP made absolute (5.3.9+ form)."""
    d, n, i = bytearray(data), len(data), 0
    while True:
        a, b = d.find(b'\xe8', i), d.find(b'\xe9', i)
        if a < 0 and b < 0:
            return bytes(d)
        j = min(x for x in (a, b) if x >= 0)
        if 0x10000 - j % 0x10000 > 4 and j + 4 < n:
            if d[j + 4] in (0x00, 0xFF):
                rel = (d[j + 1] | d[j + 2] << 8 | d[j + 3] << 16) - (j + 5) & 0xFFFFFF
                d[j + 1], d[j + 2], d[j + 3] = rel & 255, rel >> 8 & 255, rel >> 16
                if rel & 0x800000:
                    d[j + 4] ^= 0xFF
            i = j + 5
        else:
            i = j + 1


def unpack(installer: bytes) -> bytes:
    i = installer.find(LOADER_MAGIC)
    if i < 0:
        raise Refused('not an Inno Setup installer (no loader table)')
    _, _, _, _, _, off0, off1, _ = struct.unpack_from('<8I', installer, i + 12)
    if not installer[off0:off0 + 64].startswith(SETUP_ID):
        raise Refused('not Inno Setup 6.3.0 setup data')
    _, pos = header_block(installer, off0 + 64)
    locations, _ = header_block(installer, pos)
    if len(locations) != 75:
        raise Refused(f'expected one packed file, found a {len(locations)}-byte location table')
    size, packed = struct.unpack_from('<QQ', locations, 20)
    want = locations[36:56].hex()
    if installer[off1:off1 + 4] != b'zlb\x1a':
        raise Refused('data stream does not start with a compressed chunk')
    program = undo_call_filter(lzma1(installer[off1 + 4:off1 + 4 + packed]))
    if len(program) != size or hashlib.sha1(program).hexdigest() != want:
        raise Refused('unpacked file does not match the size and SHA-1 the installer stores for it')
    return program


class PE:
    def __init__(self, d: bytes):
        self.d = d
        pe = struct.unpack_from('<I', d, 0x3C)[0]
        count, opt = struct.unpack_from('<H', d, pe + 6)[0], struct.unpack_from('<H', d, pe + 20)[0]
        self.base = struct.unpack_from('<Q', d, pe + 48)[0]
        self.sections = [struct.unpack_from('<4I', d, pe + 24 + opt + 40 * k + 8) for k in range(count)]

    def off(self, rva):
        for vsize, va, rsize, raw in self.sections:
            if va <= rva < va + max(vsize, rsize):
                return raw + rva - va

    def rva(self, off):
        for vsize, va, rsize, raw in self.sections:
            if raw <= off < raw + rsize:
                return va + off - raw

    def text(self, rva, limit=400):
        o = self.off(rva)
        return self.d[o:self.d.find(b'\0', o, o + limit)].decode('latin-1')


def error_table(pe: PE) -> dict:
    """The updater's code -> text function: `lea rdx, [rip+..]` to each message, reached through a jump
    table indexed by the error code. Found by its first message, decoded without a disassembler."""
    d = pe.d
    target = pe.rva(d.find(b'Voice error\0'))
    lea = None
    for m in re.finditer(rb'\x48\x8d\x15', d):
        site = pe.rva(m.start())
        if site is not None and site + 7 + struct.unpack_from('<i', d, m.start() + 3)[0] == target:
            lea = m.start()
            break
    if lea is None:
        raise Refused('updater error table not found')
    jump = d.rfind(b'\x8b\x8c\xba', lea - 64, lea)             # mov ecx, [rdx + rdi*4 + table]
    table = pe.off(struct.unpack_from('<I', d, jump + 3)[0])
    count = d[d.rfind(b'\x83\xff', jump - 32, jump) + 2] + 1    # cmp edi, last
    out = {}
    for code in range(count):
        case = pe.off(struct.unpack_from('<I', d, table + 4 * code)[0])
        if d[case:case + 3] != b'\x48\x8d\x15':
            raise Refused('unexpected code in the error table')
        out[code] = pe.text(pe.rva(case) + 7 + struct.unpack_from('<i', d, case + 3)[0])
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('installer')
    ap.add_argument('--out', default=str(ROOT / 'cobalt_work' / 'modalapp'))
    a = ap.parse_args(argv)
    installer = pathlib.Path(a.installer).read_bytes()
    digest = hashlib.sha256(installer).hexdigest()
    try:
        if digest != INSTALLER_SHA256:
            raise Refused(f'installer SHA-256 {digest} is not the analysed MODALapp V3.0 Setup.exe')
        program = unpack(installer)
        pe = PE(program)
        errors = error_table(pe)
    except Refused as exc:
        print('refused:', exc)
        return 1
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'MODALapp.bin').write_bytes(program)
    print(f'unpacked MODALapp.exe: {len(program)} bytes, SHA-256 {hashlib.sha256(program).hexdigest()}')
    print(f'  (matches the SHA-1 stored in the installer; written to {out / "MODALapp.bin"}, not executable here)')
    print('\nupdater error codes (device -> app, SysEx F0 00 21 07 <model> 7D <code> <state> <chip> F7):')
    for code, text in errors.items():
        print(f'  {code:3}  {text}')
    print('\nCobalt8 firmware file names and bootloader instruction:')
    for pattern in (rb'/Cobalt_8/', rb'/Cobalt8_(panel|master|slave)_', rb'Please make sure your COBALT8 [^\0]+'):
        for m in re.finditer(pattern, program):
            print('  ' + m.group().decode('latin-1').replace('\n', ' '))
    xml = re.search(rb'<Updater\s[^>]+>', program)
    if xml:
        print('\nupdater defaults:')
        print('  ' + re.sub(r'\s+', ' ', xml.group().decode('latin-1')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
