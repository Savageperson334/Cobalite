"""Enhanced Embedded Flash Controller (EEFC) and the flash window it switches.

Evidence: Microchip SAM4E and SAM E70/S70/V70/V71 datasheets, EEFC chapter: registers EEFC_FMR (+0x00),
EEFC_FCR (+0x04, write-only, FKEY 0x5A in bits 31:24, FARG 23:8, FCMD 7:0), EEFC_FSR (+0x08, read-only:
FRDY bit 0, FCMDE bit 1, FLOCKE bit 2, FLERR bit 3; error bits clear on read) and EEFC_FRR (+0x0C).
Observed in Cobalt 2.1: all three images write EEFC_FMR first (panel 0x04000500, master/slave 0x04000600:
CLOE set, 5 or 6 wait states). The panel then runs a routine from SRAM that issues a command, waits for FRDY
to fall, copies words from the flash address space and issues a stop command (Start/Stop Read User
Signature).

Modelled commands: STUS 0x14 / SPUS 0x15 (user signature, 512 bytes at the start of the flash address
space) and STUI 0x0E / SPUI 0x0F (unique identifier, 16 bytes). FRDY falls as soon as a start command is
written and rises as soon as the stop command is written; real hardware takes some time, which is not
modelled. A wrong FKEY sets FCMDE and executes nothing. Other commands (programming, erase, GPNVM, lock bits,
GETD) trap, so nothing ever writes to a model of flash.

The user signature is per-unit factory data that this project does not have. The default fixture is the
erased state (all 0xFF), which is what a blank part returns. Any other fixture must be an explicitly
labelled synthetic file; it is never a real unit's signature.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass

from ..bus import Peripheral, Trap

STUI, SPUI, STUS, SPUS = 0x0E, 0x0F, 0x14, 0x15
FRDY, FCMDE = 0x1, 0x2
SIGNATURE_BYTES = 512
UID_BYTES = 16


@dataclass(frozen=True)
class Fixture:
    label: str
    data: bytes

    @staticmethod
    def load(path):
        doc = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
        data = bytes.fromhex(doc['hex'])
        if not doc.get('synthetic', False):
            raise ValueError('signature fixtures must be marked "synthetic": true')
        if len(data) > SIGNATURE_BYTES:
            raise ValueError('signature fixture longer than 512 bytes')
        return Fixture(doc['label'], data + b'\xff' * (SIGNATURE_BYTES - len(data)))


ERASED_SIGNATURE = Fixture('erased (all 0xFF; no product identity)', b'\xff' * SIGNATURE_BYTES)
ZERO_UID = Fixture('synthetic unique ID (all zero)', b'\x00' * UID_BYTES)


class EEFC(Peripheral):
    NAME = 'EEFC'
    SIZE = 0x200
    EVIDENCE = 'SAM4E / SAM E70 datasheet EEFC chapter; Cobalt 2.1 startup traces (FMR write, panel signature routine).'

    def __init__(self, machine, base, signature: Fixture = ERASED_SIGNATURE, uid: Fixture = ZERO_UID):
        super().__init__(machine)
        self.BASE = base
        self.fmr = 0          # reset value not verified; every image writes FMR before any read was observed
        self.fsr = FRDY
        self.frr = 0
        self.mode = None      # None | 'user_signature' | 'unique_id'
        self.signature, self.uid = signature, uid
        self.commands = []    # (pc, command, argument) for the ledger

    def read(self, offset, size):
        if size != 4:
            return None
        if offset == 0x00:
            return self.fmr
        if offset == 0x08:
            value, self.fsr = self.fsr, self.fsr & FRDY     # error flags clear on read
            return value
        if offset == 0x0C:
            return self.frr
        return None

    def write(self, offset, size, value):
        if size != 4:
            return False
        if offset == 0x00:
            self.fmr = value
            return True
        if offset != 0x04:
            return False
        key, arg, cmd = value >> 24, (value >> 8) & 0xFFFF, value & 0xFF
        self.commands.append((self.machine.bus.pc if self.machine else 0, cmd, arg))
        if key != 0x5A:
            self.fsr |= FCMDE
            return True
        if cmd in (STUS, STUI):
            if self.mode is not None:
                raise Trap(f'EEFC start command {cmd:#x} while already in {self.mode} mode', self.machine.bus.pc)
            self.mode = 'user_signature' if cmd == STUS else 'unique_id'
            self.fsr &= ~FRDY
            return True
        if cmd in (SPUS, SPUI):
            want = 'user_signature' if cmd == SPUS else 'unique_id'
            if self.mode != want:
                raise Trap(f'EEFC stop command {cmd:#x} outside {want} mode', self.machine.bus.pc)
            self.mode = None
            self.fsr |= FRDY
            return True
        raise Trap(f'unmodeled EEFC command {cmd:#04x} (argument {arg:#x}) at {self.BASE + 4:#010x}',
                   self.machine.bus.pc if self.machine else None)

    def describe(self):
        d = super().describe()
        d.update(signature_fixture=self.signature.label, commands=[{'pc': f'{p:#x}', 'command': f'{c:#04x}', 'argument': f'{a:#x}'} for p, c, a in self.commands])
        return d


class FlashWindow(Peripheral):
    """Flash address space below the application (0x400000-0x40FFFF). The bootloader that lives there is not
    part of the update files, so ordinary reads trap. While the EEFC is in user-signature or unique-ID mode,
    reads at the start of this window return the corresponding fixture, as the datasheet describes."""
    NAME = 'flash window'
    BASE = 0x00400000
    SIZE = 0x10000
    EVIDENCE = 'EEFC chapter: in STUS/STUI mode the signature/UID is read through the flash address space.'

    def __init__(self, machine, eefc: EEFC):
        super().__init__(machine)
        self.eefc = eefc

    def read(self, offset, size):
        src = {'user_signature': self.eefc.signature.data, 'unique_id': self.eefc.uid.data}.get(self.eefc.mode)
        if src is None:
            raise Trap(f'read of absent bootloader region at {self.BASE + offset:#010x} ({size} bytes)', self.machine.bus.pc)
        if offset + size > len(src):
            raise Trap(f'read beyond {self.eefc.mode} area at {self.BASE + offset:#010x}', self.machine.bus.pc)
        return int.from_bytes(src[offset:offset + size], 'little')


class BootMemory(Peripheral):
    """SAM E70 boot memory at 0x00000000-0x003FFFFF (Cortex-M7 roles).

    Evidence: SAM E70 datasheet, Product Mapping / Memories: with GPNVM1 set (boot from flash) internal flash is
    mirrored at 0x00000000; writes into the flash address space only load the EEFC latch buffer and change
    nothing until an EEFC write command, which this emulator never accepts. Observed in Cobalt 2.1: the master
    runs CMSIS SysTick_Config(), whose NVIC_DisableIRQ/ClearPendingIRQ/EnableIRQ calls for the negative
    SysTick_IRQn index out of range and write 0x80000000 to 0x0000E17C, 0x0000E27C and 0x0000E0FC.

    Limits: whether TCM is enabled (GPNVM bits 7-8, which would put ITCM at 0x00000000) is not known; no EEFC
    GPNVM command has been observed, which is consistent with the default (TCM off). Reads below 0x10000 are the
    absent bootloader and trap; reads at 0x10000 and above mirror the application image.
    """
    NAME = 'boot memory'
    BASE = 0x00000000
    SIZE = 0x00400000
    EVIDENCE = 'SAM E70 datasheet boot memory mapping; Cobalt 2.1 master SysTick_Config() stray writes.'

    def __init__(self, machine, image: bytes):
        super().__init__(machine)
        self.image = image
        self.latch_writes = []

    def read(self, offset, size):
        off = offset - 0x10000
        if off < 0 or off + size > len(self.image):
            raise Trap(f'read of boot memory {offset:#010x} outside the application mirror', self.machine.bus.pc)
        return int.from_bytes(self.image[off:off + size], 'little')

    def write(self, offset, size, value):
        self.latch_writes.append((offset, size, value))
        return True

    def describe(self):
        d = super().describe()
        d['latch_buffer_writes'] = [f'{o:#x}={v:#x}' for o, _, v in self.latch_writes[:16]]
        return d
