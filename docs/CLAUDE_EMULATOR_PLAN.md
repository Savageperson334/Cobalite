# Claude handoff — Cobalite H3: execute stock Cobalt8M firmware in a virtual instrument

## Mission

Make the original Cobalt8 2.1 firmware progressively runnable offline, then make the existing H1 virtual front panel operate that firmware. Establish an evidence-driven environment for developing Cobalite as actual alternate firmware. Do not replace this task with another browser synthesis sketch. The immediate deliverable is a **stock panel boot/display milestone**, not a complete four-processor synth or a flashable release.

Work in small coherent changes; prioritize implementing the next useful slice and test its actual behavior. Preserve the current 0.9 audition engine and H1 interface as the independently playable Cobalite reference. Do not repeatedly redesign their features while working on emulation.

## Read first

- [H2 startup research](EMULATOR_H2.md), [pinned results](../research/cobalt8-2.1-startup.json), [H1 panel architecture](FRONT_PANEL_H1.md), [H0 hardware gates](HARDWARE_H0.md).
- `tools/cobalt_fetch_probe.py`: validated Cobalt SysEx discovery, candidate official downloads, optional bounded Unicorn probe.
- `tools/cobalt_reset_trace.py`: deliberately limited Thumb startup interpreter; useful regression oracle, NOT a general ARM implementation.
- `tools/verify-stock-startup.py`: pinned input hashes and six startup trace comparisons.
- `prototype/front-controller.js`, `prototype/front-panel.js`, `prototype/front-panel.html`: logical panel events and existing browser front end.
- `firmware/panel/panel_input.h/.c`: portable input event model; these are logical IDs, not real scan codes.
- External references: [all8 platform](https://github.com/victorvillena/all8/blob/main/notes/platform.md), [panel knobs](https://github.com/victorvillena/all8/blob/main/notes/panel-knobs.md), [multi/master](https://github.com/victorvillena/all8/blob/main/notes/multi.md), [slave CPU](https://github.com/victorvillena/all8/blob/main/notes/slave-cpu.md), [crossflash-8](https://github.com/cliffordmanasseh/crossflash-8). Use as leads, check version and license, do not import proprietary code or assume Carbon/Argon addresses apply to Cobalt.

## Known starting point

The owner supplied all three original 2.1 SysEx containers. SHA-256 values match the pinned manifest; container checksums and reset-vector plausibility passed. They are application images at 0x00410000, not full flash dumps or bootloaders.

| Role | Decoded bytes | Initial SP | Reset vector | Strict completed instructions | SCB-model completed | First unmapped peripheral write |
|---|---:|---|---|---:|---:|---|
| Panel | 245376 | 0x20010688 | 0x004151E9 | 45371 | 45469 | 0x400E0A00 = 0x04000500 |
| Master | 419200 | 0x2044E490 | 0x004102F5 | 236637 | 236716 | 0x400E0C00 = 0x04000600 |
| Slave | 293632 | 0x2040FB70 | 0x004101CD | 42966 | 43044 | 0x400E0C00 = 0x04000600 |

Strict runs stop on VTOR (0xE000ED08); the second run models storage for VTOR and CPACR (0xE000ED88) and stops at the flash controller. The panel stop PC is 0x004153BE; master 0x004104AE; slave 0x0041035A. Prior data-copy/BSS checks passed; see baseline. 325229 is the aggregate number of completed instructions in the SCB-model runs, NOT execution cycles. No reference CPU validation, normal instrument main loop, boot screen, stock audio, actual hardware pin map or physical compatibility has been demonstrated.

Public research suggests a SAM4 Cortex-M4 panel and SAM E70/S70 Cortex-M7 master/two slaves; exact part numbers/revisions need confirmation. The master coordinates and processes FX, and each slave renders four voices. Panel factory signature gating and interprocessor IDs are documented externally, but actual Cobalt accesses must be traced. A related model's measured DSP budget is not Cobalt's budget.

## Non-negotiable constraints

- Keep original `.syx`, decoded `.bin`, `.elf`, installer, proprietary resources, factory signature dumps, preset blobs and any patched firmware out of Git (including history, fixtures, logs, releases and CI artifacts). Store locally under ignored `stock/` and generated outputs under an ignored working directory. No uploads to external services. Review vendor terms; do not redistribute protected material. Keep hashes, addresses, independently authored tools and minimal diagnostic metadata only.
- Work offline with the images the owner already obtained. Do not download from guessed mirrors or needlessly repeat acquisition.
- No physical MIDI output, flash, updater commands or bootloader changes. Do not attempt to read protected device memory. Emulated flash writes must affect only a disposable local model, not the stock inputs.
- No hardcoded successful replies or fabricated boot screens. Every peripheral stub must have provenance, documented semantics, limits and a test. Unsupported accesses trap; if an exploratory assumption is necessary, label it explicitly and keep it outside strict mode.
- Stock mode must never secretly substitute the Cobalite JS synthesis engine. An unsupported stock function should report an unsupported state, not produce plausible fake output.
- Keep the H1 browser mock and existing npm tests working. Make native tools independently runnable on Windows; avoid assuming Linux-only paths.

## H3.0 — Reproduce and pin inputs (first task)

On the owner's Windows machine, from the Cobalite root, put the three original files into `stock/`:

    python tools/verify-stock-startup.py stock

Expected names: `Cobalt8_panel_2-1.syx`, `Cobalt8_master_2-1.syx`, `Cobalt8_slave_2-1.syx`. Do not commit them. If missing, implement and exercise synthetic tests anyway and report exactly which real-image tests could not run. Do not silently change the baseline.

Deliver a local CLI that selects a role, loads the pinned image, runs a bounded number of instructions, and writes JSON stop reason, PC, instruction count, register snapshot, MMIO accesses and memory initialization checks. Verify input SHA-256 before execution. Preserve the existing verifier. Test malformed/wrong-hash input, instruction limits, invalid memory access, deterministic repeated execution, and unchanged input files. Keep raw byte dumps out of tracked artifacts.

Exit gate: six pinned traces reproducible with the existing interpreter; every run terminates on a known stop or configured budget.

## H3.1 — Reference CPU engine and differential startup

Prefer a real ARM engine over expanding the handwritten interpreter opcode by opcode. Evaluate Unicorn 2 first for bounded routine execution and tracing; evaluate Renode if a suitable Cortex-M/SAM target model can actually be used. Check exact Thumb-2, M-profile, exception/interrupt, FPU and system-control support; a library with ARM instructions is not necessarily a correct Cortex-M model. Pin dependencies and report supported versus missing features.

Proposed source structure (adapt if the repository has evolved):

    emulator/
      image.py          # pinned local image load, vectors, role memory descriptors
      cpu.py            # common backend interface: reset, step/run, snapshot, trap
      bus.py            # deterministic memory and MMIO dispatch
      peripherals/      # register-level models by verified MCU family
      machine.py        # role composition
      scheduler.py      # deterministic time / IRQ / interprocessor events
      bridge.py         # local browser-facing adapter, later
      tests/            # original synthetic fixtures and deterministic tests
    research/           # sanitized version-specific maps and trace metadata

Reuse the existing decoder instead of creating a third parser. Start with panel SRAM and application flash mapping, reset SP/PC from the vector table, Thumb state, zero/known initialization assumptions, and explicit SCB registers. Compare startup copy/zero contents, PC checkpoints and first MMIO access to the baseline; differences must be investigated rather than forcing a match. Add a tiny synthetic Thumb program to validate the backend, including branches, flags, memory writes and exception/stop behavior where supported. Keep the old interpreter as a narrow reference.

Exit gate: independent engine executes the panel's original reset path and reaches the observed EFC access, with an honest differential report. If Unicorn cannot supply required M-profile behavior, document the gap and choose another backend; never claim an independently validated boot without one.

## H3.2 — Panel startup peripheral modeling

Proceed from the first unresolved access, not a guessed whole-board platform. Establish the exact SAM4 variant if possible using public documentation, board markings or reliable evidence. Consult vendor register definitions and the actual Cobalt 2.1 instruction trace before implementing each model.

Priorities:
1. Flash controller mode/status handling at 0x400E0A00; identify actual writes and poll loops. Provide only behavior justified by documentation and observation.
2. Power/clock controller, reset/watchdog and other observed startup registers. Separate register storage, side effects and scheduled status transitions.
3. SCB, SysTick, interrupt controller and exception delivery when encountered. Maintain deterministic virtual time; instruction count is not a hardware cycle count.
4. Factory-signature reads if reached. Public all8 notes report Cobalt product byte 0x19 and 8M variant 2; verify against this image's control flow. Use an explicitly named synthetic Cobalt8M signature fixture for offline research, never impersonate a physical unit or modify a real factory signature.
5. Map any memory-mapped display, GPIO or serial accesses encountered. Unverified ports remain unresolved.

Keep a register ledger: role, address, width, R/W, PC, observed value, model behavior, evidence reference, confidence, test and unresolved assumptions. Implement at most the necessary next group at a time; run a trace until the next unknown. Bound polling and interrupt dispatch. No catch-all peripheral RAM or endless ready flags.

Exit gate: panel progresses beyond EFC/clock initialization with repeatable traces, no unexplained accesses silently accepted. If blocked, preserve the exact stop PC, register address and next investigation.

## H3.3 — Real stock OLED output (primary visible milestone)

Find display initialization and writes by following the actual Cobalt panel binary's calls and MMIO. Determine controller type, resolution, addressing, bit order, orientation, bus and command/data signaling from evidence. Do not assume the H1 four-line text mock represents the real OLED.

Implement a virtual display endpoint driven by emulated firmware writes. Start with a trace of actual command/data traffic, then reconstruct a monochrome framebuffer. Export an image or local browser canvas from that buffer only. A display with no writes should remain blank and show diagnostics outside the screen.

If startup is waiting on master responses, trace the request and establish the smallest justified link behavior; a labeled fixture response is acceptable for isolated panel testing, not proof of a whole-system boot. Prefer using the actual master when feasible.

Exit gate: either an original boot screen rendered from stock-generated bytes, or a documented narrower partial milestone (e.g. verified display init transactions and first glyph/frame). Record the provenance of the pixels, dependencies, reproducible command and unresolved hardware requirements. Do not type COBALT8M into an HTML canvas and call it stock execution.

## H3.4 — Input, navigation, and panel-only interaction

Map stock scan/encoder paths from the exact panel firmware, and compare with H1's candidate 26 encoders/13 switched positions/nine buttons. Establish logical-to-physical mapping table with evidence for each control. Simulate input at the peripheral/event boundary, not by directly altering stock parameter RAM as a substitute for normal interaction. Model detents, switch transitions, joystick ADC input, debounce/time, and LEDs; verify press/turn/release order and cancellation.

Wire the H1 view to a stock adapter via a local-only, versioned transport. Keep its Cobalite adapter unchanged. Explicit mode selector: Cobalite (existing browser DSP) vs Stock (firmware emulator). Stock screen should render the real framebuffer, and LEDs should reflect firmware output. Preserve raw input semantics, not Cobalite-specific remapping. Use the existing mock geometry but correct discrepancies from evidence. No stock audio until it actually exists.

Exit gate: one real encoder or button drives an observable original UI transition without synthetic substitution. Then expand to several representative controls and document their traces.

## H3.5 — Master and dual-slave execution

Bring up master and slave separately using their pinned images. Discover exact startup, SRAM/TCM, SDRAM, clock, interrupt, DMA and interprocessor paths from Cobalt rather than borrowing Carbon addresses. Use independent instances of the slave image. Shared data movement must be represented explicitly. The master has external SDRAM in related hardware research; actual mapping, use and capacity must be checked.

Implement deterministic virtual scheduling for panel/master/slave A/slave B, message framing and link delivery. Verify actual handshake/request/reply bytes and queue timing. Do not bypass normal initialization by pretending all devices are ready. Distinguish isolated routine tests, partial boot and full-system boot in logs. Replay a small known message sequence using original processors before attempting the entire state machine.

Exit gate: reproducible stock startup handshake between at least two actual emulated processors, followed by all four, and one parameter update delivered end-to-end. If blocked, isolate the smallest unresolved communication or interrupt issue.

## H3.6 — Audio research, then playable stock mode

Separate the audio task from full board boot when useful. Use the all8 DSP emulation reports as leads, but verify exact Cobalt oscillator/render functions, buffers, state initialization and block scheduling. Start with a single note and a bounded original DSP routine in a harness; record which setup is synthesized versus obtained through normal boot. Extract original audio samples to a local WAV (not a committed vendor resource). Check finite samples, silence on note-off, pitch against note frequency, stereo routing, deterministic blocks and envelope progression. Only then add all voices, master mixing/FX, MIDI note path and a browser audio stream.

Measure actual block sizes and sample rate from this binary. Do not assume 48 kHz or 128 samples simply because a related model or browser build uses them. Offline rendering is a legitimate milestone. Real-time audio requires measured throughput and a bounded scheduling/ring-buffer strategy; CPU instruction counts are not cycle budgets. Add underrun/overrun counters.

Exit gate: a reproducible sound generated by original machine code; later, notes played via virtual panel/MIDI generate original stock stereo audio with no JS oscillator substitution. Compare against a recording from the owner's real unit when available, without altering its firmware.

## H4 — Build the actual alternate firmware (only after emulator evidence)

Start with a small, version-gated panel-only experiment preserving original master/slave behavior. A separate patch backend should require the exact input hashes, expected bytes at verified hooks, nonoverlapping bounded writes and round-trip container validation. Keep outputs local and non-flashable by default; no hardware flashing in this work package. First target: a harmless UI/display change observable in the emulator, not a complete firmware rewrite.

Port the Cobalite controller gradually to fixed-capacity native state; use the H1 logical input layer and test shared gesture traces. Map parameters to real dispatch/transport, never equate browser IDs to hardware IDs. Decide what existing stock DSP/FX to retain and what needs a new implementation. Measure SRAM/flash/CPU headroom and link bandwidth before adding features. Prefer one original oscillator, then one signature interaction (Roam or a constrained modulation enhancement), then broader Living Circuits, Terrain, Phrase Ecology and Afterimage. The user's priorities are immediate playing, musical timbres, expressive modulation and no menu-heavy sequencer.

Hardware compatibility, recovery, preset backup, actual target build and physical trials are separate later gates requiring the owner's explicit involvement. Do not publish or flash an image on the basis of emulator success alone.

## What to deliver in the first Claude pass

- A reproducible emulator CLI/backend scaffold and tests (synthetic fixtures run without private firmware).
- A version-pinned panel startup differential report if the owner's local inputs and reference CPU engine are available.
- At least one documented peripheral model based on the first actual unresolved access, or a clear technical blocker and actionable reproduction.
- A short `research/H3-progress.md` recording completed gates, exact commands/results, stop PC/address, assumptions, unimplemented items and next single concrete task.
- Keep H1/0.9 functioning; run relevant tests and report failures honestly. Update docs/README links as needed. Do not mark the full emulator complete just because a synthetic fixture or reset trace passes.

Suggested order: H3.0 -> H3.1 -> H3.2 -> H3.3. Defer broad UI/DSP optimization until the original firmware can produce observable panel output. Continue across gates if evidence supports it; avoid sprawling speculative device models.
