# H3: the panel's controls

Status: **experiment** (assumed board, synthetic Cobalt8M signature, emulated inputs). Nothing here was measured on a real unit and no schematic was used. Every pin and table below was read out of the running stock 2.1 panel firmware in the emulator; the names are what that firmware draws on its own display when the control is moved.

Reproduce with `python tools/h3_panel_controls.py --nvm cobalt_work/nvm-factory` (about 10 minutes). It boots to the home screen, then moves each control once in a forked copy of the emulator and writes the packets and the display to `cobalt_work/controls/`. The reusable part is `emulator/panel_controls.py`.

## What the panel scans

Once the home screen is up, the panel firmware reads its inputs 400 times a second (40 scans in 100 ms of virtual time). Per scan:

| Reads | Code | What it is |
| --- | --- | --- |
| 24 × `PIOA_PDSR`, with PA23 pulsed between reads | 0x4344A4 | 24 bits clocked in from a parallel-in shift register chain |
| 48 × `PIO_PDSR` on ports A, C, D | 0x436506, 0x43652A | two pins for each of 24 polled encoders |
| 2 × `PIOA_PDSR` | 0x43457C, 0x434592 | PA17 and PA18, two more buttons |
| 1 × `PIOB_PDSR` | 0x436FCE | PB14, a debounced switch |
| AFEC0 channel 14, AFEC1 channels 4 and 5 | 0x425FCA, 0x4369F2, 0x436CAA | three analogue inputs |

Pin-change interrupts are enabled on PA4, PC8, PD14, PD16 (the two interrupt-driven encoders) and PE0 (pulsing PE0 low for 60 ms did nothing visible; its role is unknown).

Outputs: PA23 and PA24 (shift register clock and load), PD0 and PD31 (display reset and data/command, already known), PB1, PB2, PB3 and PB13 (about 17,000 writes during start-up and none while idle; not decoded yet, an LED chain is the likely use) and PE3 (unknown).

## Encoders

The firmware keeps 29 records of 36 bytes at 0x2000CEF8. Each holds its own index at +0x08 and two pin numbers at +0x0A and +0x0C in ASF ioport form (port × 32 + pin, 0xFF for an empty record). Records 0 to 26 are polled; 27 and 28 are interrupt driven. Three records are empty (4, 12, 13), so there are 26 encoders. Quadrature is decoded through the 16-entry table at 0x4428CC (`00 FF 01 00 01 00 00 FF FF 00 00 01 00 01 FF 00`), one count per pin change.

"Sends" is the packet type the panel sent the master on UART1 while the encoder turned. "Shows" is the text the firmware drew. Tested with the default patch at the home screen.

| Record | Pins A / B | Sends | Shows |
| --- | --- | --- | --- |
| 0 | PA25 / PC5 | control 0x24 | LFO1, Rate |
| 1 | PA26 / PD22 | control 0x25 | LFO1, Depth |
| 2 | PA16 / PD27 | control 0xC0 = 1, then control 0x10 | 1A - RM Coarse (oscillator 1 waveform) |
| 3 | PC3 / PC4 | control 0xC0 = 1, then control 0x3E | 1 - Alg, RM Tri Sqr |
| 5 | PC15 / PC13 | control 0xC0 = 2, then control 0x11 | 2A - Sync (oscillator 2 waveform) |
| 6 | PA29 / PC24 | control 0x22 | filter response curve, no text |
| 7 | PC23 / PD3 | control 0x49 | FX, Level |
| 8 | PD5 / PD4 | control 0x81 | FX-1 - Chorus, A - Dry:Wet Mix |
| 9 | PC20 / PD6 | control 0x82 | FX-1 - Chorus, B - Mod Depth |
| 10 | PA31 / PD7 | control 0x83 | FX-1 - Chorus, C - Mod Rate |
| 11 | PA30 / PC19 | control 0x07 | Audio, Main Volume |
| 14 | PD20 / PD21 | control 0xC0 = 1, then control 0x13 | 1B - RM Fine |
| 15 | PD18 / PD19 | control 0x12 | oscillator 1 / 2 balance diagram |
| 16 | PD28 / PA27 | control 0xC0 = 2, then control 0x14 | 2B - Carrier |
| 17 | PC18 / PD9 | control 0x23 | filter response curve, no text |
| 18 | PD29 / PD15 | control 0x21 | filter response curve, no text |
| 19 | PC17 / PA0 | control 0x16 | envelope shape, marked F |
| 20 | PC16 / PD10 | control 0x17 | envelope shape, marked F |
| 21 | PD11 / PA1 | control 0x18 | envelope shape, marked F |
| 22 | PC11 / PC14 | control 0x19 | envelope shape, marked F |
| 23 | PD12 / PA2 | control 0x20 | FEG, Amount |
| 24 | PC28 / PD17 | control 0x97 | Osc, Drift |
| 25 | PD13 / PC9 | control 0x3D | Arp, Division |
| 26 | PA3 / PC10 | controls 0x4C and 0x4D | Clock, Tempo (BPM) |
| 27 | PD16 / PA4 (interrupts) | control 0xC0 | steps through parameters (reached "Osc2, Alg") |
| 28 | PD14 / PC8 (interrupts) | nothing | steps through patches under "Load Patch" |

Notes:

- Records 19 to 22 are four envelope controls in a row (0x16 to 0x19), which fits attack, decay, sustain, release in that order; the display shows only the shape, so the order is an inference. Which envelope they edit follows the envelope select buttons below.
- Records 6, 17 and 18 all redraw the filter curve (controls 0x22, 0x23, 0x21). Which is cutoff, resonance or morph is not shown as text.
- Control 0xC0 is not a parameter: the panel sends it with 1 or 2 when the oscillator being edited changes.
- Which direction is clockwise on the real unit is unknown. With A leading, values went up.

## Buttons

24 bits arrive through the shift register: the firmware raises PA24, then 24 times reads PA21 and pulses PA23. Bit 0 comes first. A 24-byte map at 0x2000503C turns bit numbers into button numbers; bits 8, 9, 19 and 23 are unused, leaving 20 buttons. PA17 and PA18 are buttons 24 and 25. The firmware wants six equal samples before it accepts a change, and it acts when the button is released, not when it goes down. A bit reading 0 was taken as "pressed" (all bits read 1 at rest on the assumed board, and a 1→0→1 pulse triggered the actions below); the real polarity depends on the board.

| Button | Input | Sends on a short press | Display afterwards |
| --- | --- | --- | --- |
| 4 | bit 6 | nothing | "Panel entered LFO2 edit mode" (LFO select) |
| 5 | bit 18 | nothing | envelope shape marked F (filter envelope select) |
| 6 | bit 17 | nothing | envelope shape marked A (amp envelope select) |
| 7 | bit 16 | nothing | envelope shape marked M (mod envelope select) |
| 12 | bit 4 | control 0x09 = 32 | Keyboard, Voice Mode, Unison-2 |
| 13 | bit 7 | control 0xC0 = 2 | 2 - Alg, Metal Sqr (oscillator select) |
| 20 | bit 13 | control 0xB3 = 127, 0xB3 = 0, 0x3A = 127 | unchanged |
| 21 | bit 14 | MIDI Start (0xFA) | unchanged |
| 25 | PA18 | bank select 0, program change 0, control 0x0B = 70, channel pressure 0, pitch bend centre, control 0x01 = 0 | unchanged (loads the patch under "Load Patch") |
| 0, 1, 2, 3, 8, 9, 10, 11, 16, 17, 18, 19 | bits 5, 22, 21, 20, 3, 2, 1, 0, 15, 10, 11, 12 | nothing | unchanged |
| 24 | PA17 | nothing | unchanged |

Twelve shift-register buttons and PA17 did nothing visible from a 60 ms press at the home screen. They may be modifiers (Shift), need a longer hold, or only change LEDs, which are not decoded yet. PA17 and PA18 are probably the push switches of the two interrupt encoders; PA18 behaving as "load the selected patch" supports that for record 28.

## Other inputs

| Input | Sends | Reading |
| --- | --- | --- |
| PB14 low, then high | control 0x40 = 127, then 0 | sustain pedal switch |
| AFEC0 channel 14 | control 0x0B, following the level | expression pedal |
| AFEC1 channel 4 above mid-scale | control 0x75, 0 to 127 | joystick, one axis, one direction |
| AFEC1 channel 4 below mid-scale | control 0x74, 0 to 127 | same axis, other direction |
| AFEC1 channel 5 above mid-scale | control 0x76, 0 to 127 | joystick, other axis, one direction |
| AFEC1 channel 5 below mid-scale | control 0x01, 0 to 127 | same axis, other direction (mod wheel) |

Which physical direction is "above mid-scale" is unknown.

## What the panel sends the master

Every message is a 4-byte USB-MIDI-style packet, COBS framed and ended with a zero byte, the same framing as the start-up handshake. A control change is `0B B0 <number> <value>` on channel 1. The number is not limited to MIDI's 0 to 127: FX parameters use 0x81 to 0x83, drift uses 0x97, oscillator select uses 0xC0 and one button uses 0xB3. So this is the firmware's internal parameter space carried in control-change packets, and only part of it can coincide with the published MIDI controller list. The master answers with a steady stream to the panel (about 2.2 kB per 120 ms at rest), which is not decoded yet.

## Limits

- Assumed board: undriven inputs with pull-ups read 1, analogue inputs rest at mid-scale. Real resting levels may differ.
- The names come from the display, at the home screen, with the default patch. The algorithm parameters (records 2, 5, 14, 16) change name with the selected algorithm.
- Printed panel legends were not used. Matching these records to the physical knobs needs a photo of the panel or a session on the unit.
- LEDs are not decoded. The master-to-panel stream is not decoded.
