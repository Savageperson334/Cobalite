# Stock firmware emulator (H3)

Runs the original Cobalt8 2.1 panel, master and slave application images offline in [Unicorn 2](https://www.unicorn-engine.org/), with register-level peripheral models that each document their evidence and limits. Status and findings: [research/H3-progress.md](../research/H3-progress.md). Plan: [docs/CLAUDE_EMULATOR_PLAN.md](../docs/CLAUDE_EMULATOR_PLAN.md).

It never opens MIDI, never contacts a device and never writes flash. Firmware files stay in the ignored `stock/` folder, and reports go to the ignored `cobalt_work/` folder.

## Setup

    python -m pip install -r emulator/requirements.txt

Put your own official update files in `stock/` (names in [docs/EMULATOR_H2.md](../docs/EMULATOR_H2.md)). They must match the pinned hashes in `research/cobalt8-2.1-startup.json`, or the emulator refuses to run them.

## Commands (from the repository root)

    python -m emulator verify stock                      # hashes + six differential startup traces
    python -m emulator status stock                      # where each processor stops with all models
    python -m emulator run stock --role panel            # JSON report in cobalt_work/panel-h3.json
    python -m emulator run stock --role master --mode strict --limit 1000000
    python -m emulator status stock --board assumed      # labelled assumptions for board inputs
    python -m emulator display stock                     # panel OLED frames drawn by the stock firmware (PNG)
    python -m emulator display stock --signature research/fixtures/synthetic-cobalt8m-signature.json
    python -m emulator system stock --ms 100 --signature research/fixtures/synthetic-cobalt8m-signature.json
                                                         # all four processors linked; master console in the output
    python -m emulator system stock --ms 470 --signature research/fixtures/synthetic-cobalt8m-signature.json
                                                         # through the master-slave SPI handshake ("DSP ready")
    python tools/h3_pio_edge_experiment.py               # LABELLED EXPERIMENT: synthetic PD10/PA1 edges on the slaves
    python tools/h3_midi_note_experiment.py --program 20 # LABELLED EXPERIMENT: MIDI note into the panel, codec output to WAV
    python tools/h3_fork_server.py --dir /tmp/fs &       # boot once, then run probe scripts in forked snapshots
    python tools/cobalite_patch.py verify oled-incorrect-firmware   # H4: version-gated text patch, emulator-verified
    python -m unittest discover -s emulator/tests -t .  # tests (also run by npm test)

Modes: `strict` has no peripheral models, `scb` stores only VTOR and CPACR (both match the original interpreter's pinned runs), and `h3` uses every model implemented so far. `--signature fixture.json` supplies a user-signature fixture, which must be marked `"synthetic": true`. The default is the erased state.

`--board strict` (default) stops whenever firmware reads an input whose level depends on the circuit board; `--board assumed` applies the labelled assumptions in `emulator/board.py` and lists every pin it assumed. `--slave-instance A|B` selects the slave index strap.

`system --no-spi-links` leaves the master↔slave SPI links (`SPI_LINK_MAP`, a labelled assumption) unconnected; `--no-gpio-links` leaves master PD10 unconnected to the slaves (`GPIO_PD10`, assumed board only).

The assumed board also places devices the firmware talks to, each a labelled assumption with its evidence in `board.py`: an SGTL5000 codec on master TWIHS0 0x0A, clocked from PCK2, whose I2S clocks drive the master SSC; and a blank 1-Mbit EEPROM at 0x50/0x51, so the master runs its own factory-init path. The strict board has none of them and stops at the first transfer.

`system --nvm cobalt_work/nvm` loads the master's EEPROM and data-flash state from that folder (if saved from the same image) and saves it at the end, so a factory init done once can be reused by later runs.

Busy-wait delays are charged at ASF's calibrated cost (5.932 cycles per loop iteration on the SAM E70 roles, 14 on the SAM4E), so `delay_ms(N)` in the firmware lasts N ms of virtual time; reported "instruction" counts are virtual CPU cycles. `tools/h3_fork_server.py --nvm '' --until 'Init Globals'` boots the first-boot path instead and stops at another console marker.

The CPU loop does not install memory-write hooks: in Unicorn 2.1.4 such a hook corrupts execution after conditional stores in Thumb IT blocks (`tests/test_cpu_it.py`).

**Speed.** The per-instruction bookkeeping (count, stop at the next event, delay calibration, last-PC trace) runs in C when a C compiler is available: `emulator/native/fasthook.c` is built on first use against the Unicorn library the Python binding ships, into `~/.cache/cobalite` (`COBALITE_CACHE`), never into the repository. It is the same logic as the Python hook in `cpu.py`, which stays as the reference and the fallback; `tests/test_native.py` runs both and requires identical counts, registers, stops, delay accounting and traces, on synthetic programs, on each stock image and on the linked system. `COBALITE_NATIVE=0` forces the Python hook; reports name the one in use (`instruction_hook`). Measured on a 2-core host: the first 500 ms of a normal boot of all four processors takes 26 s instead of 241 s (about 0.9 instead of 8 host minutes per virtual second), so a boot to "WholeSynthIsReady" takes about 3 minutes instead of 25.

`status --record` rewrites `research/cobalt8-2.1-h3-stops.json` (or `-assumed.json`). Do that deliberately when a new model moves a stop; the tests fail if a stop changes otherwise. `COBALITE_STOCK_TESTS=full` adds the slower real-image tests; `COBALITE_STOCK_TESTS=system` runs the four-processor SPI handshake test (about 4 minutes).

## Layout

- `image.py`: pinned image loading (reuses `tools/cobalt_fetch_probe.decode`), per-role memory descriptors
- `cpu.py`: Unicorn backend, memory map, traps, exact instruction counting, event queue, boundary stops
- `native/`: the per-instruction hook in C, built on first use (see Speed above)
- `panel_controls.py`: the panel's encoders, buttons, pedal switch and analogue inputs as labelled experiment inputs; pins and bit maps are read from the stock firmware's RAM (`research/H3-panel-controls.md`, `tools/h3_panel_controls.py`)
- `exceptions.py`: ARMv7-M exception entry/return, priorities, masking, nesting, FP frames
- `bus.py`: MMIO dispatch and access ledger; unclaimed accesses trap
- `board.py`: strict and assumed board-input profiles
- `display.py`: SSD1306-family OLED decoder and dependency-free PNG writer
- `system.py`: panel, master and two slaves on one virtual clock with serial and SPI links
- `peripherals/`: SCS (VTOR, CPACR, SHCSR, ICSR, AIRCR, MPU, M7 caches, SysTick, NVIC), EEFC, flash window and boot memory, PMC, WDT, PIO (with input change interrupts), UART/USART, AFEC, PWM, TC, SPI/QSPI (`spi.py`: timed full-duplex master and slave mode, PDC), TWIHS (I2C master), SSC, XDMAC (request-paced for SPI and SSC), MATRIX, SDRAMC; `i2c_devices.py` (assumed SGTL5000 codec and 24CM01 EEPROM)
- `machine.py`: composes one processor for a mode
- `differential.py`: comparison against `tools/cobalt_reset_trace.py`
- `tests/`: synthetic fixtures (tiny assembler and container encoder) plus real-image checks that skip when `stock/` is empty

H4 patches: [research/H4-patching.md](../research/H4-patching.md). Patched files are written to `cobalt_work/h4/` and are for the emulator only.

The original interpreter (`tools/cobalt_reset_trace.py`) and `tools/verify-stock-startup.py` are unchanged and remain the narrow reference.
