#!/usr/bin/env python3
"""Offline Cobalt SysEx discovery, fetch and bounded ARM reset probe. Never opens MIDI."""
import argparse
import hashlib
import json
import pathlib
import struct
import sys

BASE = 0x410000
PREFIX = b'\xf0\x00\x21\x07\x19\x00'
ROLES = ('panel', 'master', 'slave')
MAX_FILE = 256 * 1024 * 1024

def decode(data, offset=0):
    head = data[offset:offset+11]
    if len(head) != 11 or head[:6] != PREFIX or head[6] > 2 or head[7] != 127 or head[10] != 247 or any(x > 127 for x in head[1:10]):
        raise ValueError('invalid start')
    role = head[6]
    count = head[8] | head[9] << 7
    if not 1 <= count <= 8192:
        raise ValueError('invalid count')
    end = offset + 11 + 167 * count + 9
    if end > len(data):
        raise ValueError('truncated image')
    image = bytearray()
    for i in range(count):
        p = offset + 11 + i * 167
        m = data[p:p+167]
        if m[:7] != head[:7] or m[7] != 0 or m[8] | m[9] << 7 != i or m[-1] != 247 or any(x > 127 for x in m[1:-1]):
            raise ValueError('invalid frame ' + str(i))
        raw = bytes(m[10+g*8+j] | (((m[17+g*8] >> (6-j)) & 1) << 7) for g in range(19) for j in range(7))
        s = sum(raw[:128])
        if any(raw[128:]) or m[162:166] != bytes([(s>>8)&15,(s>>12)&15,s&15,(s>>4)&15]):
            raise ValueError('checksum/padding mismatch ' + str(i))
        image.extend(raw[:128])
    if data[end-9:end] != head[:7] + b'\x7e\xf7':
        raise ValueError('invalid end')
    sp, reset = struct.unpack_from('<II', image)
    lo, hi = (0x20000000,0x20020000) if role == 0 else (0x20400000,0x20460000)
    report = dict(role=ROLES[role], offset=offset, container_bytes=end-offset, image_bytes=len(image), container_sha256=hashlib.sha256(data[offset:end]).hexdigest(), image_sha256=hashlib.sha256(image).hexdigest(), sp=hex(sp), reset=hex(reset), vectors_plausible=lo <= sp <= hi and bool(reset&1) and BASE <= reset-1 < BASE+len(image))
    return report, bytes(image)

def candidates(data):
    pos = 0
    while True:
        pos = data.find(PREFIX, pos)
        if pos < 0:
            return
        try:
            report, _ = decode(data, pos)
            yield report
            pos += report['container_bytes']
        except ValueError:
            pos += 1

def scan(paths):
    seen = set()
    result = []
    checked = skipped = errors = 0
    for name in paths:
        root = pathlib.Path(name).expanduser()
        if not root.exists():
            print('Not found: '+str(root), file=sys.stderr)
            errors += 1
            continue
        files = root.rglob('*') if root.is_dir() else [root]
        for path in files:
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                if root.is_dir() and path.suffix.lower() not in {'.syx','.exe','.dll','.bin','.dat','.pak','.res','.zip','.msi','.cache','.tmp','.vst3',''}:
                    continue
                path = path.resolve()
                if path in seen:
                    continue
                seen.add(path)
                if path.stat().st_size > MAX_FILE:
                    skipped += 1
                    continue
                checked += 1
                for report in candidates(path.read_bytes()):
                    result.append(dict(file=str(path), **report))
            except OSError as exc:
                errors += 1
                print(str(exc), file=sys.stderr)
    return dict(files_checked=checked, skipped_large=skipped, errors=errors, matches=result, caveat='Only contiguous uncompressed containers are recognized; no match does not rule out compressed resources or remote downloads. Checksums do not prove authenticity or firmware version.')

def probe(path, offset, limit):
    from unicorn import Uc, UcError, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_HOOK_CODE, UC_HOOK_MEM_INVALID, UC_PROT_READ, UC_PROT_EXEC, UC_PROT_ALL
    from unicorn.arm_const import UC_ARM_REG_SP, UC_ARM_REG_PC, UC_ARM_REG_LR
    report, image = decode(pathlib.Path(path).read_bytes(), offset)
    if not report['vectors_plausible']:
        raise ValueError('implausible reset vector/stack')
    uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    size = (len(image)+4095)&~4095
    uc.mem_map(BASE, size, UC_PROT_ALL)
    uc.mem_write(BASE, image)
    uc.mem_protect(BASE, size, UC_PROT_READ | UC_PROT_EXEC)
    lo, sz = (0x20000000,0x20000) if report['role']=='panel' else (0x20400000,0x60000)
    uc.mem_map(lo, sz)
    uc.reg_write(UC_ARM_REG_SP, int(report['sp'],16))
    uc.reg_write(UC_ARM_REG_LR, 0xffffffff)
    trace=[]
    count=0
    stop={}
    def instruction(uc, addr, size, user):
        nonlocal count
        count += 1
        trace.append(hex(addr))
        if len(trace)>16: del trace[0]
    def fault(uc, access, address, size, value, user):
        stop.update(reason='unmapped/protected memory', address=hex(address), access=access, size=size, pc=hex(uc.reg_read(UC_ARM_REG_PC)))
        return False
    uc.hook_add(UC_HOOK_CODE, instruction)
    uc.hook_add(UC_HOOK_MEM_INVALID, fault)
    try:
        uc.emu_start(int(report['reset'],16), BASE+size, timeout=3_000_000, count=limit)
    except UcError as exc:
        stop.setdefault('reason',str(exc))
    stop.setdefault('reason','instruction/time/end bound reached')
    return dict(**report, instructions_observed=count, last_pcs=trace, stop=stop, caveat='CPU-only reset probe; not a boot or audio test. No peripherals, factory signature, interrupts or interprocessor link emulated; memory/CPU model approximate.')

def fetch(out):
    from urllib.request import Request, urlopen
    from urllib.error import URLError
    bases = ('https://www.modalelectronics.com/update-server', 'https://mod.modulusmusic.net')
    prefixes = ('release', 'Release', 'RELEASE', '')
    destination = pathlib.Path(out).expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    for base in bases:
        for channel in prefixes:
            folder = base + '/Cobalt_8' + ('/' + channel if channel else '')
            found = []
            for role in ROLES:
                name = f'Cobalt8_{role}_2-1.syx'
                url = folder + '/' + name
                print('Trying ' + url, file=sys.stderr)
                try:
                    with urlopen(Request(url, headers={'User-Agent':'Cobalite-offline-inspection/1.0'}), timeout=10) as response:
                        raw = response.read(8*1024*1024 + 1)
                    if len(raw) > 8*1024*1024:
                        raise ValueError('response too large')
                    report, image = decode(raw)
                    if report['role'] != role or report['container_bytes'] != len(raw) or not report['vectors_plausible']:
                        raise ValueError('not the expected complete image')
                    found.append((name,raw,dict(report,url=url)))
                except (OSError, ValueError, URLError) as exc:
                    print('  ' + str(exc), file=sys.stderr)
                    break
            if len(found)==3:
                for name,raw,report in found:
                    target=destination/name
                    if target.exists() and target.read_bytes()!=raw:
                        raise ValueError('Refusing to overwrite different file: '+str(target))
                for name,raw,report in found:
                    (destination/name).write_bytes(raw)
                return dict(status='three format-validated images saved', folder=str(destination.resolve()), images=[x[2] for x in found], caveat='Version inferred from requested filename; checksums and vectors are not proof of authenticity or safe flash compatibility. No hardware accessed.')
    return dict(status='no complete firmware set retrieved', caveat='Candidate paths may be wrong or servers unavailable; no firmware files written.')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    s=p.add_subparsers(dest='cmd',required=True)
    q=s.add_parser('scan');q.add_argument('paths',nargs='+')
    q=s.add_parser('probe');q.add_argument('file');q.add_argument('--offset',type=int,default=0);q.add_argument('--instructions',type=int,default=100000)
    q=s.add_parser('fetch');q.add_argument('--out',default='stock')
    a=p.parse_args()
    try:
        result=fetch(a.out) if a.cmd=='fetch' else scan(a.paths) if a.cmd=='scan' else probe(a.file,a.offset,max(1,min(a.instructions,1000000)))
        print(json.dumps(result,indent=2))
    except ImportError:
        sys.exit('Probe requires Unicorn 2: python -m pip install unicorn')
    except (ValueError,OSError) as exc:
        sys.exit(str(exc))

if __name__=='__main__': main()
