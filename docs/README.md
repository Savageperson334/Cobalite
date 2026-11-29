# Cobalite docs

Working documents, not specifications. Newer build notes supersede older ones where they disagree.

## Start here

- [CLAUDE_EMULATOR_PLAN.md](CLAUDE_EMULATOR_PLAN.md): active H3/H4 implementation handoff for stock firmware emulation, panel integration and later alternate firmware.

- [H3 progress](../research/H3-progress.md): current emulator status, differential results, register ledger and next task. Emulator usage: [emulator/README.md](../emulator/README.md).

- [EMULATOR_H2.md](EMULATOR_H2.md): original stock startup execution, pinned inputs, reproduction and next emulator gates.

- [FRONT_PANEL_H1.md](FRONT_PANEL_H1.md): latest physical panel mock, event model and native input layer.

- [INSTRUMENT.md](INSTRUMENT.md): what Cobalite should be and why; the core instrument design.
- [PERFORMANCE_09.md](PERFORMANCE_09.md): the current build (0.9). Phrase overdub, motion lanes, Euclidean arp, modulation and clock.
- [HARDWARE_H0.md](HARDWARE_H0.md): the current hardware milestone. Inventory stock firmware read-only; do not flash.

## Panel and interaction

- [PANEL.md](PANEL.md): candidate mapping of Cobalite functions onto the Cobalt8M's physical controls.
- [PANEL_08.md](PANEL_08.md): the 0.8 hardware-shaped panel study (relative encoders, dual Roam, Terrain joystick, audition bank).
- [INSTRUMENT_07.md](INSTRUMENT_07.md): the 0.7 consolidation review that merged the separate labs into one instrument.

## Engine and feature research

- [LIVING_CIRCUITS.md](LIVING_CIRCUITS.md): 0.4. Oscillator relationship field, three-LFO network, Terrain, quality gates.
- [ROAM.md](ROAM.md): 0.3. Travelling modulation journeys.
- [PHRASE_ECOLOGY.md](PHRASE_ECOLOGY.md): capture-first sequencing.
- [VOICE_SOCIETY.md](VOICE_SOCIETY.md): voice allocator contract, persistent voice identities and chord memory.
- [AFTERIMAGE_FX.md](AFTERIMAGE_FX.md): the Afterimage effects and audio-derived modulation.
- [FIRMWARE_INSPIRATION.md](FIRMWARE_INSPIRATION.md): ideas from other alternate firmwares.

## Hardware

- [HARDWARE_H0.md](HARDWARE_H0.md): H0 work packages, exit gates and the read-only audit tool.
- [HARDWARE.md](HARDWARE.md): sources, the processor layout as publicly documented, and open questions.
- [COBALT_CAPABILITY_AUDIT.md](COBALT_CAPABILITY_AUDIT.md): what the stock Cobalt8M already does, and where Cobalite differs.

The prototypes these docs describe are listed in [../prototype/README.md](../prototype/README.md).
