"""Pinned stock image loading and per-role memory descriptors.

Reuses tools/cobalt_fetch_probe.decode() rather than adding another SysEx parser. An image only loads
when its container and decoded image match a manifest entry (by default the pinned 2.1 baseline), so the
emulator never runs unknown code by accident. Nothing here writes to the input file.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
from dataclasses import dataclass, field

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT / 'tools') not in sys.path:
    sys.path.insert(0, str(ROOT / 'tools'))
from cobalt_fetch_probe import decode  # noqa: E402

BASELINE = ROOT / 'research' / 'cobalt8-2.1-startup.json'
APP_BASE = 0x00410000
PINNED_KEYS = ('role', 'container_bytes', 'image_bytes', 'container_sha256', 'image_sha256', 'sp', 'reset')


class ImageError(Exception):
    """The input is malformed, incomplete or does not match the pinned manifest."""


@dataclass(frozen=True)
class RoleMemory:
    """Memory layout used for one processor role. Part numbers are inferred from public research and the
    flash-controller base each image writes; they are not confirmed from board markings."""
    role: str
    mcu: str
    cpu_model: str            # Unicorn CPU model name
    sram_base: int
    sram_size: int
    eefc_base: int
    pmc_base: int
    mpu_regions: int
    prio_bits: int
    notes: str = ''


MEMORY = {
    'panel': RoleMemory('panel', 'SAM4E (inferred; SAM4E8 or SAM4E16)', 'CORTEX_M4', 0x20000000, 0x20000, 0x400E0A00, 0x400E0400, 8, 4,
                        'Application linked at 0x410000; bootloader region 0x400000-0x40FFFF is not in the update file.'),
    'master': RoleMemory('master', 'SAM E70/S70/V70 Q20 family (inferred)', 'CORTEX_M7', 0x20400000, 0x60000, 0x400E0C00, 0x400E0600, 16, 3,
                         'TCM configuration (GPNVM) and external SDRAM are unverified.'),
    'slave': RoleMemory('slave', 'SAM E70/S70/V70 Q20 family (inferred)', 'CORTEX_M7', 0x20400000, 0x60000, 0x400E0C00, 0x400E0600, 16, 3,
                        'The same image runs on two slave processors.'),
}


@dataclass
class Image:
    role: str
    data: bytes
    sp: int
    reset: int
    report: dict
    source: str
    memory: RoleMemory = field(init=False)

    def __post_init__(self):
        self.memory = MEMORY[self.role]


def sha256_file(path) -> str:
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def load_manifest(path=BASELINE) -> dict:
    """Return {role: pinned entry} from a baseline JSON file."""
    doc = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    return {entry['role']: entry for entry in doc['images']}


def load(path, manifest: dict | None = None, role: str | None = None) -> Image:
    """Decode one update file and require an exact manifest match before returning it."""
    raw = pathlib.Path(path).read_bytes()
    try:
        report, image = decode(raw)
    except ValueError as exc:
        raise ImageError(f'{path}: not a valid Cobalt update container ({exc})') from exc
    if report['container_bytes'] != len(raw):
        raise ImageError(f'{path}: file has {len(raw) - report["container_bytes"]} bytes outside the container')
    if not report['vectors_plausible']:
        raise ImageError(f'{path}: implausible reset vectors')
    if role and report['role'] != role:
        raise ImageError(f'{path}: contains the {report["role"]} image, expected {role}')
    manifest = load_manifest() if manifest is None else manifest
    expected = manifest.get(report['role'])
    if expected is None:
        raise ImageError(f'{path}: no pinned manifest entry for role {report["role"]}')
    for key in PINNED_KEYS:
        if report[key] != expected[key]:
            raise ImageError(f'{path}: {key} does not match the pinned manifest; refusing to run an unknown image')
    return Image(report['role'], image, int(report['sp'], 16), int(report['reset'], 16), report, str(path))


def load_folder(folder, manifest: dict | None = None) -> dict:
    """Load every role named in the manifest from a folder of stock files, keyed by role."""
    manifest = load_manifest() if manifest is None else manifest
    out = {}
    for role, entry in manifest.items():
        out[role] = load(pathlib.Path(folder) / entry['file'], manifest, role)
    return out
