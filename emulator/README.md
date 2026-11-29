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
    python -m unittest discover -s emulator/tests -t .  # tests (also run by npm test)

Modes: `strict` has no peripheral models, `scb` stores only VTOR and CPACR (both match the original interpreter's pinned runs), and `h3` uses every model implemented so far. `--signature fixture.json` supplies a user-signature fixture, which must be marked `"synthetic": true`. The default is the erased state.

`status --record` rewrites `research/cobalt8-2.1-h3-stops.json`. Do that deliberately when a new model moves a stop; the tests fail if a stop changes otherwise.

## Layout

- `image.py`: pinned image loading (reuses `tools/cobalt_fetch_probe.decode`), per-role memory descriptors
- `cpu.py`: Unicorn backend, memory map, traps, instruction counting, event scheduling
- `bus.py`: MMIO dispatch and access ledger; unclaimed accesses trap
- `peripherals/`: SCS (VTOR, CPACR, SHCSR, MPU, M7 caches, SysTick, NVIC storage), EEFC and flash window, PMC, WDT, PIO
- `machine.py`: composes one processor for a mode
- `differential.py`: comparison against `tools/cobalt_reset_trace.py`
- `tests/`: synthetic fixtures (tiny assembler and container encoder) plus real-image checks that skip when `stock/` is empty

The original interpreter (`tools/cobalt_reset_trace.py`) and `tools/verify-stock-startup.py` are unchanged and remain the narrow reference.
