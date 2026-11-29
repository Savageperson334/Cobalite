# H2 — original Cobalt8 2.1 startup execution

## Status
The three user-supplied Cobalt8 firmware containers decoded successfully. They are linked at 0x00410000; no bootloader is included. The partial Thumb interpreter executes the original instructions through startup memory initialization and into initialization code. This is not a complete or independently CPU-validated boot, nor proof of reaching the normal instrument main loop. No OLED, sound or physical device has been operated.

## Reproduce
Obtain the official 2.1 files for your equipment from Modal. Store local copies in the ignored `stock/` directory with names `Cobalt8_panel_2-1.syx`, `Cobalt8_master_2-1.syx`, `Cobalt8_slave_2-1.syx`. See [Modal's EULA](https://modalelectronics.com/eula/) for applicable restrictions; the public repository must not distribute these binaries. The pinned SHA-256 values in [the baseline](../research/cobalt8-2.1-startup.json) identify the exact inputs previously supplied by the owner; they are not a claim of authenticity.

From the repository root, using Python 3 (standard library only for the trace):

    python tools/verify-stock-startup.py stock
    python tools/cobalt_fetch_probe.py scan stock
    python tools/cobalt_reset_trace.py --scb stock/Cobalt8_panel_2-1.syx stock/Cobalt8_master_2-1.syx stock/Cobalt8_slave_2-1.syx

The verifier checks all six combinations (strict and SCB-model runs for each role) against expected hashes, stops and instruction counts. It does not validate all ARM semantics, the prior SRAM content checks, or hardware timing. SCB mode only stores VTOR and CPACR values, not full architectural behavior. Unsupported instructions and unmapped memory stop execution. The optional Unicorn probe requires Unicorn 2 and has not been run successfully in the research environment.

## Observations
| Role | Decoded bytes | Reset vector | Strict completed | With SCB completed | First peripheral write (SCB) |
|---|---:|---|---:|---:|---|
| Panel | 245376 | 0x4151E9 | 45371 | 45469 | 0x400E0A00 = 0x04000500 |
| Master | 419200 | 0x4102F5 | 236637 | 236716 | 0x400E0C00 = 0x04000600 |
| Slave | 293632 | 0x4101CD | 42966 | 43044 | 0x400E0C00 = 0x04000600 |

Strict mode stops at the VTOR write (0xE000ED08); the second run completes 325229 instructions in aggregate and stops at each role's first observed unmodeled flash-controller write. Counts describe these particular interpreter runs, not cycle counts or real-time performance. Earlier memory checks compared initialized data against flash and checked zeroed BSS; byte counts and outcomes are recorded separately in the baseline.

## Installer research and acquisition
The supplied MODALapp 3.0 Windows installer was unpacked offline, without launching it. Its application strings/disassembly exposed update URL components including /Cobalt_8/, processor-specific filenames, /VERSION, .syx, and the hosts https://www.modalelectronics.com/update-server and https://mod.modulusmusic.net. The --localupdate string was also found; its semantics remain unverified. No contiguous validated stock image was found in the examined payload; this is not proof that compressed firmware resources are absent.

`python tools/cobalt_fetch_probe.py fetch --out stock` tries candidate vendor URL paths, validates packet structure, checksums, roles and vectors before writing a complete set, and refuses to overwrite differing local files. URL candidates are not independently verified live; the research environment could not access the hosts. Prefer official vendor distribution and comply with its terms. No installer, binary, decoded image, or extracted proprietary resource is committed.

## Next emulator gates

Gate 1 is done and gate 2 is in progress in the [H3 emulator](../emulator/README.md); see [H3 progress](../research/H3-progress.md).

1. Establish a reference ARM execution engine (Unicorn or suitable Cortex-M emulator) and compare the startup trace against the limited interpreter.
2. Model flash-controller initialization, clock/status registers and factory-signature behavior from verified device documentation. Stop on unexplained reads instead of inventing successful responses.
3. Map the panel display write path, reconstruct its framebuffer/commands, then attempt the original boot display.
4. Model timers, interrupts, input scans and panel/master messages using traceable tests and independently verified hardware IDs.
5. Execute master and both slave instances with a deterministic scheduler, verify communication and extract audio buffers. Compare output and timing to real hardware before treating it as an emulator.
6. Connect the browser's H1 panel to the stock emulator through an adapter; retain the existing Cobalite DSP as an independent mode. This connection is not implemented.

Relevant external research: [all8 platform notes](https://github.com/victorvillena/all8/blob/main/notes/platform.md), [all8 slave CPU notes](https://github.com/victorvillena/all8/blob/main/notes/slave-cpu.md), [crossflash-8](https://github.com/cliffordmanasseh/crossflash-8). No hardware flash or proprietary firmware redistribution.
