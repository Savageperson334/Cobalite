"""Optional native per-instruction hook (fasthook.c), built on demand with the system C compiler.

The emulator's time base is one count per executed instruction, kept by a Unicorn code hook. In Python that
hook costs about 0.7 us per instruction; the C version does the same bookkeeping (count, stop at the next
event, delay-loop calibration, last-PC trace) in a few nanoseconds. Semantics are identical; the Python
hook remains the reference and the fallback when no compiler is available or COBALITE_NATIVE=0 is set.
The shared object goes to a cache folder outside the repository (COBALITE_CACHE, default ~/.cache/cobalite).
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import pathlib
import shutil
import subprocess

TRACE_MAX, LOOPS_MAX = 64, 8
_HERE = pathlib.Path(__file__).resolve().parent


class HookState(ctypes.Structure):
    _fields_ = [('count', ctypes.c_uint64), ('halt_at', ctypes.c_uint64), ('delay_skipped', ctypes.c_uint64),
                ('delay_extra', ctypes.c_int64), ('delay_cycles', ctypes.c_double), ('delay_frac', ctypes.c_double),
                ('pc', ctypes.c_uint32), ('bus_pc', ctypes.c_uint32),
                ('stop_requested_at', ctypes.c_uint32), ('last_hooked', ctypes.c_uint32),
                ('sram_base', ctypes.c_uint32), ('seen_addr', ctypes.c_uint32), ('seen_n', ctypes.c_uint32),
                ('trace', ctypes.c_uint32 * TRACE_MAX),
                ('trace_len', ctypes.c_uint32), ('trace_pos', ctypes.c_uint32), ('trace_used', ctypes.c_uint32),
                ('loops', ctypes.c_uint32 * LOOPS_MAX), ('loop_count', ctypes.c_uint32),
                ('has_halt', ctypes.c_uint8), ('stop_requested', ctypes.c_uint8), ('has_last', ctypes.c_uint8),
                ('halt_hit', ctypes.c_uint8), ('delay_in_ram', ctypes.c_uint8), ('seen_valid', ctypes.c_uint8)]


_lib = None
_error = None


def unavailable_reason():
    return _error


def load():
    """Return the loaded library, building it if needed, or None (see unavailable_reason())."""
    global _lib, _error
    if _lib is not None or _error is not None:
        return _lib
    if os.environ.get('COBALITE_NATIVE', '1') == '0':
        _error = 'disabled by COBALITE_NATIVE=0'
        return None
    try:
        import unicorn
        udir = pathlib.Path(unicorn.__file__).resolve().parent
        libs = sorted((udir / 'lib').glob('libunicorn.so*')) + sorted((udir / 'lib').glob('libunicorn*.dylib'))
        include = udir / 'include'
        cc = shutil.which(os.environ.get('CC', 'cc')) or shutil.which('gcc') or shutil.which('clang')
        if not cc or not libs or not (include / 'unicorn' / 'unicorn.h').is_file():
            _error = 'no C compiler or no Unicorn headers/library next to the Python binding'
            return None
        source = (_HERE / 'fasthook.c').read_bytes()
        tag = hashlib.sha256(source + str(libs[0]).encode() + unicorn.__version__.encode()).hexdigest()[:16]
        cache = pathlib.Path(os.environ.get('COBALITE_CACHE', pathlib.Path.home() / '.cache' / 'cobalite'))
        cache.mkdir(parents=True, exist_ok=True)
        so = cache / f'fasthook-{tag}.so'
        if not so.is_file():
            tmp = cache / f'fasthook-{tag}.{os.getpid()}.tmp'
            subprocess.run([cc, '-O2', '-shared', '-fPIC', f'-I{include}', str(_HERE / 'fasthook.c'), str(libs[0]),
                            '-lm', '-o', str(tmp)], check=True, capture_output=True, timeout=120)
            os.replace(tmp, so)
        lib = ctypes.CDLL(str(so))
        lib.fasthook_install.argtypes = [ctypes.c_void_p, ctypes.POINTER(HookState)]
        lib.fasthook_install.restype = ctypes.c_int
        lib.fasthook_state_size.restype = ctypes.c_uint
        if lib.fasthook_state_size() != ctypes.sizeof(HookState):
            _error = 'native hook state layout mismatch'
            return None
        _lib = lib
    except Exception as exc:                      # compiler failure, unsupported platform, ...
        _error = f'{type(exc).__name__}: {exc}'[:300]
        return None
    return _lib
