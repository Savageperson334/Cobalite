# H3 progress: stock Cobalt8 2.1 firmware emulation

First pass against [the H3/H4 plan](../docs/CLAUDE_EMULATOR_PLAN.md), 2026-11-28. Inputs: the owner's three 2.1 update files, matching the pinned SHA-256 values in [cobalt8-2.1-startup.json](cobalt8-2.1-startup.json). No firmware bytes are in this repository.

## Gates

| Gate | Status |
|---|---|
| H3.0 reproduce and pin inputs | **Done.** `python -m emulator verify stock` checks hashes and reproduces the six pinned traces; `run` writes a JSON report (stop reason, PC, instruction count, registers, flags, MMIO ledger, SRAM write ranges, models) to ignored `cobalt_work/`, after verifying the input hash, and confirms the input file is unchanged. |
| H3.1 reference CPU engine and differential startup | **Done for startup.** Unicorn 2.1.4 runs the original reset path of all three images to the observed flash-controller access. The differential against the pinned interpreter matches on stop PC, stop reason, instruction count, all core registers, N/Z/C/V and every SRAM byte, for all six traces (see below). |
| H3.2 panel startup peripheral modelling | **In progress.** Clock, flash controller, watchdog, GPIO, MPU, caches, SysTick and interrupt-priority storage are modelled from datasheets and the traces. The panel now stops at UART1 initialisation; master and slaves at the bus-matrix SDRAM enable. |
| H3.3 stock OLED output | Not started. |
| H3.4 onwards | Not started. |

## Commands and results

    python -m pip install -r emulator/requirements.txt       # unicorn==2.1.4
    python -m emulator verify stock
    python -m emulator status stock
    python -m emulator run stock --role panel --limit 5000000
    python -m unittest discover -s emulator/tests -t .       # also part of npm test

`verify` (2026-11-28):

| Role | Mode | Unicorn instructions | Reference | Stop PC | Reason |
|---|---|---:|---:|---|---|
| panel | strict | 45371 | 45371 | 0x415238 | unmodeled write at 0xe000ed08 (VTOR) |
| panel | scb | 45467 | 45469 − 2 | 0x4153be | unmodeled write at 0x400e0a00 (EEFC_FMR) |
| master | strict | 236637 | 236637 | 0x410346 | VTOR |
| master | scb | 236714 | 236716 − 2 | 0x4104ae | 0x400e0c00 (EEFC_FMR) |
| slave | strict | 42966 | 42966 | 0x41021c | VTOR |
| slave | scb | 43042 | 43044 − 2 | 0x41035a | 0x400e0c00 (EEFC_FMR) |

The only count difference is a counting convention: Unicorn's code hook does not fire for condition-failed instructions inside an IT block (they execute as NOPs), while the interpreter steps them. Each SCB run passes two such instructions, e.g. the panel's `movne r4, #0` at 0x439e20 and `movls.w r2, #0x4000400` at 0x4153ba. The differential subtracts the interpreter's count of them and then requires an exact match.

`status` with all current models (recorded in [cobalt8-2.1-h3-stops.json](cobalt8-2.1-h3-stops.json), checked by the tests):

| Role | Instructions | Stop PC | Next unmodelled access |
|---|---:|---|---|
| panel | 47,607 | 0x415004 | write 0x40060600 = 0xAC: UART1 UART_CR (reset/disable receiver and transmitter) |
| master | 244,327 | 0x410af8 | write 0x40088124 = 0x10: MATRIX CCFG_SMCNFCS, SDRAMEN |
| slave | 49,889 | 0x410e88 | write 0x40088124 = 0x10: same |

## Register ledger (summary)

Full per-access detail is in each `cobalt_work/<role>-h3.json` report (`mmio_first_accesses`, `mmio_summary`). Confidence: **D** = datasheet semantics confirmed by the trace's own access pattern; **T** = inferred from the trace only.

| Block | Roles | Observed | Model behaviour | Conf. |
|---|---|---|---|---|
| SCB VTOR 0xE000ED08 | all | write 0x00410000 | storage; exception entry does not use it yet | D |
| SCB CPACR 0xE000ED88 | panel | read 0, write 0x00F00000 (FPU on) | storage only; Unicorn's FPU state is separate | D |
| EEFC_FMR | all | panel 0x04000500 then 0x04000600/0x04010600; M7 0x04000600 | storage | D |
| EEFC_FCR/FSR, flash window 0x400000 | panel | STUS (0x14) → poll FRDY low → read 128 words → SPUS (0x15) → FRDY high; done three times, from a routine copied to SRAM at 0x20000000 | user-signature mode serves the fixture; default erased (all 0xFF) | D |
| PMC CKGR_MOR | all | key 0x37, crystal enable, start-up 0x3E, then MOSCSEL (final 0x01003E09) | storage with key check; MOSCXTS/MOSCSELS derived | D |
| PMC CKGR_PLLAR / PMC_MCKR | all | panel 0x20133F01 / 0x12; M7 0x20183F01 / 0x102 | storage; LOCKA, MCKRDY derived | D |
| PMC PCER0/1, PCSR0/1 | all | panel enables PIOA-E (PID 9-13) and PID 45; M7 enables PID 10-12, 16, 17 | bitmask storage | D |
| PMC_PCR | M7 | CMD=0 reads, CMD=1 writes (e.g. 0x1000100A) | per-PID config, EN tied to PCSR | D |
| WDT_MR | all | 0x00008000 (WDDIS) | write-once; enabling would trap | D |
| PIOA-PIOE | all | pull-ups, multi-drive, peripheral function (ABCDSR), outputs | storage; undriven input reads trap | D |
| SCB SHCSR | M7 | 0x00070000 (MemManage, BusFault, UsageFault enabled) | storage | D |
| MPU | M7 | regions over flash, SRAM, peripherals, 0x60000000 and 0x70000000 (256 MB each), and one small non-cacheable SRAM region | stored, not enforced | D |
| Caches | M7 | ICIALLU once, DCISW ×512, then CCR IC/DC set (0x00030200) | geometry from datasheet/TRM; maintenance no-ops | D |
| SysTick | panel | RVR 119,999, CVR 0, CSR 7 | counts emulated instructions; exception due → trap | D |
| SHPR3 byte 0xE000ED23 | panel | 0xF0 (SysTick priority) | byte storage | D |

### What the traces say about the hardware

- **Clocks.** The panel's PLL multiplies by 20 and its master clock divides by 2: 120 MHz from a 12 MHz crystal, the SAM4E maximum. The SysTick reload of 119,999 (a 1 ms tick at 120 MHz) independently agrees. The master and slaves use ×25 and divide by 2: a 300 MHz core and 150 MHz bus, the SAM E70 maximum. The 12 MHz crystal is an inference; the firmware never states it.
- **External memory.** Both M7 images map 256 MB MPU regions at 0x60000000 and 0x70000000 and set SDRAMEN in the bus matrix. That's consistent with all8's note of SDRAM on the master. The slave image also does it, although all8 reports empty slave SDRAM footprints on an Argon8 board, so the slave code may be shared board init.
- **Audio buffer.** The slave's last MPU region starts at 0x2045F7E0 with a 4 KB size, which hardware aligns down to 0x2045F000: the slave audio DMA buffer address all8 reports. The master has a similar small region at 0x2045C400 (32 KB, effective 0x20458000).
- **Factory signature.** The panel reads its 512-byte user signature three times. With the erased fixture it carries on; whether that is the "product gate" all8 describes, and what it decides, is not yet traced.

## Assumptions and limits

- Part numbers (SAM4E panel; SAM E70/S70/V70 Q20 master/slaves) are inferred from public research and register bases, not board markings.
- One emulated instruction counts as one cycle for SysTick. Not cycle-accurate.
- Status bits settle immediately (no oscillator start-up, PLL lock or flash-command delays).
- The user signature is the erased state by default. Any other fixture must be a JSON file marked `"synthetic": true`; real units' signatures are never used.
- PIO reset values (PIO-controlled, pull-ups enabled) are the documented default for most pins, not per-pin.
- Unicorn has no NVIC, exception entry or exception return of its own. Interrupt delivery is the main missing piece; an interrupt that becomes due stops the run.
- The last partial page of each image is padded with 0xFF, so reads just past the image end do not trap.

## Not implemented

UART/USART, SPI/TWI (display bus), SMC/SDRAMC and the bus matrix, XDMAC, timers (TC), ADC (joystick), SSC/I2S (audio), exception delivery and return, inter-processor links, the user-signature "product gate" decision, and anything that writes flash.

## Next single concrete task

Model **exception entry and return** (stacking, EXC_RETURN, VTOR-relative vector fetch, priorities from SHPR/IPR), test it on a synthetic SysTick handler, and let the panel take its first SysTick interrupt. The panel's SysTick is due about 120,000 instructions after it was enabled, so it will be the next stop after UART1, and every later milestone (display refresh, input scanning, inter-processor messages) depends on interrupts. UART1 and the bus matrix are small register models to add alongside it.
