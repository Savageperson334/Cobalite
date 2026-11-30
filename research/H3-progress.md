# H3 progress: stock Cobalt8 2.1 firmware emulation

Against [the H3/H4 plan](../docs/CLAUDE_EMULATOR_PLAN.md). Inputs: the owner's three 2.1 update files, matching the pinned SHA-256 values in [cobalt8-2.1-startup.json](cobalt8-2.1-startup.json). No firmware bytes, decoded images or rendered screens are in this repository.

## Gates

| Gate | Status |
|---|---|
| H3.0 reproduce and pin inputs | **Done.** `python -m emulator verify stock`; `run`/`status`/`display` write reports to ignored `cobalt_work/` after checking input hashes, and confirm the inputs are unchanged. |
| H3.1 reference CPU engine, differential startup | **Done.** Unicorn 2.1.4 matches the pinned interpreter on all six startup traces: stop PC, reason, instruction count (normalised for condition-failed IT instructions), registers, flags and every SRAM byte. |
| H3.2 panel startup peripherals | **Done for start-up.** Clocks, flash controller and user signature, watchdog, GPIO, MPU, caches, SysTick, NVIC and **exception entry/return**, UARTs, ADC, PWM, timer/counters and SPI are modelled. The panel runs its main loop with interrupts. |
| H3.3 stock OLED output | **Reached.** The original panel firmware initialises the display and draws its own screens; the emulator decodes them from the SPI traffic the firmware generates. See below. |
| H3.4 input and navigation | Not started; GPIO/ADC input paths are identified (below). |
| H3.5 master and slaves | **First boot runs end to end, to the panel's home screen; a normal boot reaches "WholeSynthIsReady" and the running audio pipeline.** All four processors run on one virtual clock (`python -m emulator system stock`). The panel and master exchange their start-up messages, and the master finds both slaves over SPI ("Slave 0/1 responded DSP ready", from modelled SPI semantics only). With the assumed board (SGTL5000 codec, blank EEPROM, blank data flash) the master then resets the codec and runs its own first-boot factory init: EEPROM erase, default patches, sequences in on-chip flash. Meanwhile the panel shows "DO NOT POWER OFF / Factory reset in progress...". |
| H3.6 audio | **Stock firmware makes sound.** A MIDI note fed into the panel's MIDI input (labelled experiment) is played by the slaves' synth engine, mixed by the master and sent to the codec: program 20, note 60 gives a 261.6 Hz harmonic tone with a pitch glide (see "First sound"). **The block pipeline runs from stock code.** In a normal boot the codec's I2S clock paces the master's SSC. Each 256-word SSC block toggles master PD10 (assumed link to the slaves). Each slave arms one 2 KB SPI transmit block per edge, and the master clocks it in over SPI0/QSPI. In 3.5 s of virtual time that is 564 blocks on every channel, lossless and in lockstep. Sample content is not examined yet (no notes are played; the codec input is silence). |

## Headline: the panel draws its own screens

`python -m emulator display stock` runs the original panel image, decodes the bytes it sends to the display, and writes each distinct frame as a PNG in `cobalt_work/`.

- **Erased user signature (default):** the panel shows **"ERROR: / Incorrect Firmware / Please contact support"** (551 lit pixels) and sends nothing to the master. This is the product gate the all8 project describes: the panel checks the factory user signature and refuses to start without a valid product byte.
- **Synthetic Cobalt8M signature** (`research/fixtures/synthetic-cobalt8m-signature.json`: only byte 0x0C = 0x19 "Cobalt" and byte 0x04 = 0x02 "8M" set, everything else erased; field meanings from all8's public notes): the gate passes. The panel shows its start-up splash, **"COBALT8M / v2.1"** with a progress bar (670 lit pixels). It sends the master a SysEx, **`F0 00 21 07 19 7B 02 F7`** (Modal's manufacturer ID 00 21 07, product 0x19 Cobalt, command 0x7B), as three USB-MIDI-style 4-byte packets in COBS framing on UART1: `03 04 F0 02 21 00 05 04 07 19 7B 00 04 06 02 F7 01 00`.

**Correction to earlier rounds.** Earlier versions of this page said the panel sends `03 04 F0 01 01 00` and then shows "BOOT ERROR! / Please reboot...". Both were **emulator faults**, caused by a Unicorn 2.1.4 bug (see "Emulator fault found in this pass" below). The panel's SysEx copy loop dropped the byte 0x21, and the master, still waiting for the end of the SysEx, never answered.

Both screens are produced entirely by stock code: the firmware's font and layout, its SPI driver and DMA, its display initialisation. The emulator only decodes the controller protocol. Both are regression tests (pixel hashes; the second runs with `COBALITE_STOCK_TESTS=full`).

### Master and slaves

`python -m emulator system stock --ms 100 --signature research/fixtures/synthetic-cobalt8m-signature.json` runs the panel, master and both slaves for 100 ms of virtual time in 10 µs quanta (about 50 s on the host). It writes `cobalt_work/system.json`.

**Master debug console.** The master's USART0 is a text console at 115,200 baud. The stock master prints:

    [COBALT8] DSP MASTER is initialising...
    I2C Sync Test...

Under the earlier `FLOAT_LOW` guess for PA3 it then printed `I2C Sync test failed!`. The "sync test" is an I2C bus-recovery routine: it takes PA4 (TWCK0) as a GPIO output, pulses it and reads PA3 (TWD0). An I2C bus always has external pull-ups, so the assumed board now has `I2C_PULLUP` for PA3/PA4 and the test passes.

**Serial wiring.**

| Link | Evidence | Status |
|---|---|---|
| panel UART1 ↔ master UART4 | panel 500,000 baud; master UART4 520,833 baud (CD 18 at 150 MHz, 4.2 % apart, the only near match) | Both directions work (see "Panel ↔ master protocol" below). |
| master UART1, UART3 ↔ slave UART4 | all three at 625,000 baud with receive interrupts on | Assumed UART1 ↔ slave A, UART3 ↔ slave B (`LINK_SLAVE_MAP`). No traffic yet. |

**The slaves are found over SPI, not UART.** The master waits in a loop (with a timeout) for a flag at 0x20402E08. Two interrupt handlers set it:
- The **SPI0** handler (IRQ 21) reads a 16-bit word; if it is `0xFFF1` it prints "Slave 0 responded DSP ready" and drives PD9 low.
- The **QSPI** handler (IRQ 43; QSPI is in plain SPI mode, MR 0x804) does the same for "Slave 1 responded DSP ready" and PC19.
- When both have answered, a routine reconfigures SPI0/QSPI interrupts and sets the flag.

The master's SPI0 and QSPI are SPI masters; each slave's SPI0 is an SPI slave (MR bit 0 clear). The master's enabled interrupts during start-up are UART1/3/4, TWIHS0, SPI0 and QSPI; no GPIO.

### Panel ↔ master protocol

Both sides use the same framing: **USB-MIDI-style 4-byte event packets** (code index number in the low nibble of byte 0, then three MIDI bytes), each **COBS-encoded** and terminated by 0x00. Encoder and decoder: panel 0x41E724 and UART1 interrupt 0x415FBC; master UART4 interrupt 0x4291BC, which prints "[UART] Missing delimiter!" / "Premature delimiter!" on bad frames. Code index 4/5/6/7 packets carry SysEx, which the master collects until F7 (0x442522).

| Time | From | Bytes on the wire | Meaning |
|---|---|---|---|
| 71.3 ms | panel | `03 04 F0 02 21 00 05 04 07 19 7B 00 04 06 02 F7 01 00` | SysEx `F0 00 21 07 19 7B 02 F7`: Modal (00 21 07), Cobalt (0x19), command 0x7B |
| 459.1 ms | master | `05 0B B0 7F 01 00` | control change, channel 1, CC 127 = 1 |

The master waits in its start-up loop (0x44277C) until that SysEx has been handled (flag 0x204019AE). Then it continues: EEPROM check, factory init. The CC 127 = 1 reply makes the panel draw its own **"DO NOT POWER OFF / Factory reset in progress..."** screen with an animated progress mark.

**Factory init completes.** In a full first-boot run (13.7 s of virtual time with calibrated delays, about two hours on the host) the master prints:
- "Writing production seq names...", "SEQ INIT COMPLETE";
- "Init FX...", "FX init start", "FX init end";
- "Init QR...", "Init Globals...";
- "Sending patch names to panel...".

It sets the EEPROM flag at 0x1FFFF to 1 and sends the panel CC 127 = 2 followed by the names, then "Sending WholeSynthIsReady". With calibrated delays the whole first boot completes without a fault: the panel leaves the factory-reset screen, shows its splash while the names arrive, and ends on its home screen, **"000 Riser Pad ATSQ / Load Patch"**. The audio block pipeline starts, and the EEPROM and flash contents are byte-identical to the state saved from the earlier run. Earlier runs faulted in the panel's patch-name handler (0x41E360) about 135 ms into the names. The cause was the emulator's delay loop running 1.98× too fast: the master paces name messages with `delay_ms(2)`, and at double rate the panel's 1,024-byte packet ring (0x20006258) overflowed. At the real rate its peak fill is 420 bytes.

**Normal boot (second power-up).** Starting from the state saved after factory init (`--nvm`), the master skips factory init. Right after "Slave 0/1 responded DSP ready" it prints "Sending patch names to panel... Done", "Sending Seq names to panel... Done", "Sending FX names to panel... Done" and "Sending WholeSynthIsReady" (about 43 KB to the panel by 1.8 s). The panel keeps its "COBALT8M v2.1" splash with the progress bar moving. Then the firmware itself sets up the codec and starts the audio clock:
- codec: PLL mode, I2S master, 32-bit slots, 64 bit clocks per frame;
- Fs = 48,003.8 Hz;
- SSC running at 96,007.6 words per second, with XDMAC channels 0 and 1 serving it.

After "WholeSynthIsReady" the panel starts its USB device port (PMC_USB, PMC_FSMR, UDP). The assumed board models it with no host attached (`USB_NO_HOST`).

**The audio block pipeline, running** (normal boot, 3.5 s of virtual time, `GPIO_PD10` link):

| Channel | Blocks | Bytes |
|---|---:|---:|
| master XDMAC 0/1: SSC transmit/receive (codec) | 564 | 578,452 / 578,448 |
| master XDMAC 2/3: SPI0 transmit/receive (slave A) | 564 | 1,155,072 |
| master XDMAC 4/5: QSPI transmit/receive (slave B) | 564 | 1,155,072 |
| slave A XDMAC 0: SPI0 transmit (armed by each PD10 edge) | 564 | 1,155,072 |

PD10 changes level every 2.66 ms (565 edges in total, counting the initial level). The SSC moves 96,007.6 words per second with no transmit underrun.

Two emulator fixes made this exact:
1. **Processor sync.** The System now steps every processor to absolute target times. The SPI and GPIO links bring the receiving slave up to the master's current time before an edge or a frame arrives. Before this, the slave armed each block a quantum late, the master had already clocked frames, and about 35 % of blocks were lost.
2. **Timed UART transmit.** Characters take 10 bit-times at the configured baud. Before this, the master emptied its whole transmit buffer at once, and the panel received about 64 bytes per 10 µs instead of one per 19 µs. Its receive interrupt starved its main loop, its packet ring overflowed, and a corrupted name message made it write outside its RAM. (The first-boot fault needed a second fix; see "Delay calibration".)

**Saved state for later runs.** `python -m emulator system stock --ms N --nvm cobalt_work/nvm` loads the master's EEPROM and data flash from that folder if it holds a state saved from the same master image, and saves them at the end. After one complete factory init, later runs can start from what the firmware itself wrote (assumption `NVM_FROM_EMULATION`). The files contain Modal's default patches and sequences, so they stay in the ignored `cobalt_work/`.

**First boot (assumed blank EEPROM).** The master reads EEPROM byte 0x1FFFF. If it is not 1, it prints "UNUSED FLAG FOUND! DOING FACTORY INIT...", then "[EEPROM] Erasing... Done." after writing all 512 pages (about 1.5 s of virtual time), then "Init Patches..." while it writes the default patches. Those are 500 patches of 128 bytes from tables at 0x44E92C and 0x46C24C, two per 256-byte page with a 5 ms wait after each page, about 2.5 s of virtual time.

Then comes "Init Seqs...". The sequences live in the master's **own on-chip flash**. It cleans the D-cache, erases 0x49C000–0x4FFFFF with EEFC Erase Pages (16 pages of 512 bytes per command), then prints "Writing production seq data..." and "Writing init seq data..." while it programs 512-byte pages (`FLASH_DATA_BLANK` model). Next it suspends XDMAC channels 0 and 1, the SSC streams (XDMAC_GRWS, modelled), for the rest of the sequence work. The remaining stages, from the firmware's strings, are "Init FX...", "Init QR...", "Init Globals...", "Done" and "Sending Seq names to panel...".

### The SPI handshake (traced from the firmware, reproduced in the emulator)

Every construction of `0xFFF1` and every master instruction that starts a transfer:

- **Slave.** `0xFFF1` is built in one place, 0x43F8D0, inside the slave's SPI0 receive handler (vector 0x43F895). On RDRF it reads the word. Only if the word is `0x5555` does it set the flag at 0x2040176F, call `spi_write(SPI0, 0xFFF1)` (0x4105C5: wait for TDRE, write TDR), drive PD9 low and PD7 high, and disable its SPI0 interrupt. **The slave does not prepare `0xFFF1` before it is clocked.** It answers only after receiving `0x5555`.
- **Master.** The wait loop at 0x443BD0 polls the flag at 0x20402E08 with a 201 ms timeout. On each timeout (0x443D3C) it toggles PD8. Then, for each slave still at state ≤ 2, it sends one `0x5555`: SPI0 via 0x411423 (wait TDRE, write TDR) and QSPI via 0x410DF1 (wait TDRE and TXEMPTY, write TDR, wait TDRE). These are the only transfer starts. The SPI0/QSPI receive handlers check for `0xFFF1`, print the message, set the slave's state to 3 and drive PD9 or PC19 low.

The causal chain, as the emulator now runs it:

| Virtual time | Event |
|---|---|
| 308.8 ms | First timeout. Master sends `0x5555` on SPI0 and QSPI. Each slave's shift register is still at its reset value, so the master receives `0x0000` and the slave sets UNDES. Each slave's handler sees `0x5555` and writes `0xFFF1` to TDR. It goes straight into the empty shift register (TDRE stays set) and waits there. Nothing is transmitted until the master clocks again. |
| 509.8 ms | Second timeout (201 ms later). Master sends `0x5555` again and clocks out `0xFFF1` from both slaves. The master prints "Slave 0 responded DSP ready" and "Slave 1 responded DSP ready". |

So the missing piece was peripheral semantics, not board wiring. Specifically: a transmit register that only loads the shift register, full-duplex exchange driven by the master's clock, and slave underrun behaviour. The SPI links themselves are one labelled assumption (`SPI_LINK_MAP`: master SPI0 ↔ slave A, QSPI ↔ slave B). The firmware's "Slave 0"/"Slave 1" naming supports two separate links, but not which physical slave is on which. A test (`COBALITE_STOCK_TESTS=system`, about 4 minutes) checks the exact frames.

**QSPI WDRBT.** The master's QSPI_MR is 0x804: SPI mode, 16-bit, WDRBT set. The SAM E70 datasheet's QSPI chapter says SPI mode does not support WDRBT and the bit must be ignored. The register description in the same family of documents describes it as "a transfer can start only if QSPI_RDR is empty". These conflict. The model ignores WDRBT by default (`honour_qspi_wdrbt = False`) and has a switch for the other reading. **Both give the same handshake**, because the master reads RDR in its interrupt handler long before the next timeout. SPI_MR.WDRBT (bit 5) on SPI0/SPI1 is modelled as documented.

### PD10 and PA1: what drives them

Configuration seen at run time (snapshot after the handshake):

| Processor | Pin | Configuration |
|---|---|---|
| slave A/B | PD10 | PIO input, interrupt enabled, AIMMR clear: **any edge** (ASF attribute 0x20 without AIME) |
| slave A/B | PA1 | PIO input, interrupt enabled, any edge (attribute 0x40 without AIME) |
| master | PD10 | **PIO output** (OSR bit 10) |
| master | PD8, PD9, PD11, PD7, PD1, PC19 | PIO outputs. PD8 toggles on every handshake timeout; PD9/PC19 go low when slave 0/1 answers. |
| master | PB3 | peripheral B = **PCK2** (programmable clock output; datasheet pin table). PCK2 = UPLL 480 MHz / 41 = **11.707 MHz** (PMC_PCK2 0x283; the UTMI PLL is 480 MHz with a 12 or 16 MHz crystal). |
| master | PA1 | PIO input |

**The master toggles its own PD10 once per audio block.** The master's XDMAC interrupt handler (IRQ 58, vector 0x42A741) checks for channel 0's end of block. It then calls 0x42A664, which reads PD10's level and drives it to the opposite level (SODR/CODR 0x400). That routine then points XDMAC channels 3 and 5 at a double buffer at 0x2045B800/+0x800 and enables channels 2–5: SPI0/QSPI transmit and receive, to clock the slaves' blocks in. The slaves' PD10 handler reacts to **either edge** and arms its SPI0 transmit DMA from its own double buffer. A once-per-block toggle on the master matches an any-edge handler on the slaves. Master PD10 → slave PD10 is therefore the likely wiring. The strict board has no such link. The assumed board adds it as `GPIO_PD10`, and with it the whole block pipeline runs (see "The audio block pipeline, running"). PA1's source is not found. The master never drives PA1, and none of the master's outputs found so far behaves like a timing reference.

**What starts the block clock.** Master XDMAC channel 0 must complete a block, and it is paced by the audio interface. Before that, the master configures PCK2 (11.707 MHz on PB3) and writes I2C device 0x0A register 0x0004. That is consistent with an audio codec taking PCK2 as its master clock. For example, the SGTL5000's I2C address is 0x0A and its CHIP_CLK_CTRL register is at 0x0004. This is a hypothesis; the device is not modelled.

### The master's audio interface: SGTL5000 codec, PCK2 master clock, SSC

**I2C device 0x0A is an NXP SGTL5000 stereo codec.** The evidence is unambiguous:
- The master's start-up routine (0x411174) writes the SGTL5000 power-up sequence register by register. In order: LINREG_CTRL 0x006C, REF_CTRL 0x01F3, LINE_OUT_CTRL 0x0F22, SHORT_CTRL 0x4446, ANA_CTRL 0x0137, PLL_CTRL 0x865C, ANA_POWER 0x47FF, DIG_POWER 0x0073, LINE_OUT_VOL, CLK_TOP_CTRL (read-modify-write), CLK_CTRL 0x000B, I2S_CTRL, PAD_STRENGTH, SSS_CTRL, ADCDAC_CTRL, DAC_VOL, ANA_HP_CTRL, ANA_ADC_CTRL, MIC_CTRL, ANA_CTRL.
- Registers and values are 16-bit, sent to address 0x0A, which is the SGTL5000's I2C address with CTRL_ADR0_CS low.
- It first polls CHIP_ID until it reads non-zero.
- Its write routine (0x411050) keeps a copy of CHIP_ANA_CTRL. This sequence and that habit match the open-source Teensy Audio Library's SGTL5000 driver.
- Before that, a reset routine (0x4110B4) writes 23 registers from a table at 0x44CE90. They are exactly the SGTL5000 power-on defaults listed in NXP's Linux driver.

**Master clock.** Just before the codec set-up, the master sets PMC_PCK2 to 0x283: UTMI PLL (480 MHz) divided by 41 = **11.707 MHz**, output on PB3 (peripheral B = PCK2). It then programs the codec's PLL with PLL_CTRL 0x865C (16 + 1628/2048). That multiplier turns exactly 11.707 MHz into **196.62 MHz**, the SGTL5000's PLL target of 196.608 MHz for the 48 kHz family. So the actual sample rate is **≈ 48,003.8 Hz**, and PCK2 is almost certainly the codec's SYS_MCLK.

**I2S.** The master passes I2S_CTRL = 0x0083. That makes the codec I2S **master**, with 64 bit clocks per frame, 32-bit slots, I2S format, LRALIGN and LRPOL set.

**SSC** (decoded from the firmware's SSC driver calls at 0x443C2A):

| Register | Value | Meaning |
|---|---|---|
| RCMR | 0x1F000722 | clock from the RK pin; a word starts on any RF edge |
| RFMR | 0x9F | 32-bit words, MSB first |
| TCMR | 0x1F000101 | transmit clock = receive clock; transmit starts with receive |
| TFMR | 0x9F | 32-bit words, MSB first |

That is stereo I2S in 32-bit slots. The master's pin mux puts PA22 on RK and PA10 on RD.

**DMA.** XDMAC channel 0 is SSC transmit (PERID 32): 256 32-bit words per block from a double buffer at 0x2045B000/+0x400, through a circular linked list. Channel 1 is SSC receive (PERID 33). One block is 128 stereo frames, about **2.67 ms** (375 blocks per second). The XDMAC interrupt handler toggles PD10 once per channel-0 block.

Modelled under the assumed board, each a labelled assumption:

| Assumption | Model |
|---|---|
| `CODEC_SGTL5000` | register file with sourced reset values, PLL lock status, a clock report; reads of undocumented registers stop the run |
| `CODEC_MCLK_PCK2` | the codec's SYS_MCLK is PCK2 |
| `CODEC_I2S_SSC` | the codec's bit clock and LRCLK drive SSC RK/RF; received samples are silence (0) |

The SSC model (`peripherals/ssc.py`) times words from that external clock and paces XDMAC with TXRDY/RXRDY. Under the strict board there is no clock, so the SSC and its DMA wait, and say so.

### Labelled experiment: synthetic edges on slave PD10 and PA1

`python tools/h3_pio_edge_experiment.py` boots the system to the master's I2C stop (458 ms). It then drives four rising/falling pairs, 1 ms apart, on **slave A's PD10 only** and **slave B's PA1 only**, with the other processors paused. Every level is logged in the PIO model with the label `SYNTHETIC EXPERIMENT`. It is not part of the boot path, and nothing in the normal run drives these pins.

| Pin | Firmware reaction |
|---|---|
| PD10 (slave A) | 8 PIOD interrupts (both edges). Each one flips the buffer (parity byte 0x2040176D counts 2 per pair) and points XDMAC channel 0 at the other half of 0x2045F000/+0x800 (CSA 0x2045F000 ↔ 0x2045F800, DA = SPI0_TDR, PERID 1). The channel is enabled, moves **two halfwords** (shift register + TDR) and then **waits for SPI0 transmit requests**, which only come when the master clocks frames. |
| PA1 (slave B) | 8 PIOA interrupts (both edges). The handler stores a microsecond timestamp (SysTick-based: 458,734, 459,734, … µs, one per millisecond) at 0x20402800 + 8 × index and 0x2040BBF8. No DMA or SPI activity. |

This confirms the PIO edge model end to end against the stock handlers: ISR read-to-clear through ASF's `pio_handler_process`, and the IMR mask. It also confirms the slave half of the block pipeline. The slave is ready to stream as soon as the master clocks it.

**What the slaves do.** Each slave's main loop is a message queue: it waits for 4-byte messages in a ring buffer at 0x2040AFEC, filled by interrupt handlers. It also has two pin-change interrupts, registered through ASF's `pio_handler_set()`:
- **PD10, rising edge**: the audio block clock. It sets the main loop's flag, flips between two 2 KB halves of the buffer at **0x2045F000**, points XDMAC channel 0 (**SPI0 transmit**, 16-bit) at the current half and enables it. So each slave renders audio into a double buffer and streams finished blocks to the master over SPI as the SPI slave. 0x2045F000 is the non-cacheable region in the slave's MPU set-up, and all8's audio buffer address.
- **PA1, edge**: timestamps the edge against SysTick, a timing-synchronisation input.

Where PD10 and PA1 come from on the board (a master timer or audio-interface pin, presumably) is not known.

## First sound (labelled experiment)

`tools/h3_midi_note_experiment.py` boots normally from the saved post-factory-init state, then feeds MIDI bytes into the panel's UART0 at 31,250 baud. That is what a keyboard on MIDI IN would send; the bytes are labelled `SYNTHETIC MIDI INPUT`. The script records every word the master's SSC sends to the codec, plus everything each slave streams over SPI. `tools/h3_fork_server.py` boots once and runs probes in forked copy-on-write snapshots, so each further question costs minutes instead of a full boot. Recordings go to `cobalt_work/audio/`; they are the stock firmware's sound and are not committed.

**Path of a note**, traced in the emulator:
1. Panel UART0 receives `90 3C 64`. The panel's MIDI handler (0x430DA4, parser 0x429709) sends the master the packet `09 90 48 64` (Note On, note 72: the default patch transposes up an octave).
2. The master forwards the same packet to **both** slaves over UART1/UART3.
3. Slave A allocates a voice. Its voice structure (0x2040C604, 0x290 bytes per voice, four voices) gets three oscillators at 515.2, 523.25 and 524.0 Hz, with phase increments of 0.0109 per sample.
4. The slave's render routine (0x43F410) produces 128 samples per voice per block. It sends them to the master as **32-bit floats**, each split into two 16-bit SPI frames, low half first: 512 floats per 2.67 ms block, four voices one after another.
5. The master mixes them and sends the result to the codec as 32-bit I2S words.

| Patch | Result (note 60, 500 ms) |
|---|---|
| default after boot ("Riser Pad ATSQ") | a slow riser. Almost silent for the first half second (−87 dBFS at 0.25 s), then it climbs to about −25 dBFS over two seconds, at 523 Hz (the patch plays an octave up) with detuned partners at 516 and 527 Hz, more harmonics as it opens, and a rhythmic level pattern about three times a second. A 0.5 s note only catches the silent start, which is what the first capture showed. |
| program 20 | clear harmonic tone, fundamental 261.6 Hz with harmonics at 523, 785 Hz…, pitch glide into the note over ~150 ms, peak about −20 dBFS |
| program 5 | stops at a read of the bootloader (a stock-firmware quirk, see "Voices, tuning and the null velocity table"); with labelled stand-in bytes it plays a two-voice unison at 131 Hz, peak −4 dBFS |

### Voices, tuning and the null velocity table

Probes run through `tools/h3_fork_server.py` (forked snapshots after a normal boot).

**Voice allocation.** The synth has eight voices: 0–3 on slave A, 4–7 on slave B. The master sends every note packet to **both** slaves, with the voice number in the low nibble of the status byte (`09 90 30 64` is voice 0, `09 94 34 64` voice 4). Each slave plays only its own four. Successive notes alternate between the slaves: 0, 4, 1, 5, 2, 6, 3, 7. A ninth held note steals voice 0. With nine notes held on program 20, all eight voice slots carry signal in both slaves' SPI streams.

**Tuning.** For nine notes across seven octaves on the default patch, the frequency each slave stores for its oscillator (voice structure +0x48) equals twelve-tone equal temperament at A = 440 Hz to within 0.001 cent. The phase increment (+0x50) is that frequency divided by exactly 48,000. The codec actually runs at 48,003.8 Hz (PCK2 and the codec PLL), so sounding pitch is +0.14 cent sharp, far below anything audible.

**Transposition is per patch.** With the default patch, MIDI note 60 reaches the slaves as note 72. With program 20 it reaches them as note 60.

**The null velocity table (stock-firmware quirk).** The master's note-on code for voice modes other than plain poly (mode byte 0x204019AC ≠ 1; program 5 has mode 2 with two voices per note) looks up velocity in a table of 16-bit values through the pointer at 0x2043B924. **Nothing in the image ever writes that pointer.** It is loaded at 17 places and stored at none, by literal or by base-plus-offset, and it sits in zero-initialised RAM. So the code reads the 16-bit value at address 2 × velocity. On the chip, address 0 mirrors the start of flash, so the read succeeds and returns part of **Modal's bootloader vector table**. The result goes to a per-voice velocity value (0x20414E4C) and a scaled copy (0x20414E5C).

The bootloader is not in the update files, so the emulator stops at that read under both board profiles. `BootMemory.experiment_bytes` lets a labelled experiment supply stand-in bytes; no board profile sets it. With a stand-in table (handler entries 0x00400001; the high half 0x0040 follows from the bootloader living at 0x400000–0x40FFFF) and an odd velocity, so that the read lands on a high half, program 5 makes exactly two such reads. It plays one voice on each slave (voices 0 and 4) at 131 Hz.

What this means for Cobalite: in those voice modes, velocity response on a real unit depends on bootloader bytes. For odd velocities the value is very likely 0x0040; for even velocities it is the low half of a handler address.

Not done yet: comparing against a recording from real hardware.

## Delay calibration (timing fix)

All three images contain ASF's busy-wait routine `portable_delay_cycles` (`dmb sy; subs r0, #1; bne`), copied to RAM at start-up. ASF does not count that loop as three instructions. It calibrates one iteration as a fixed number of CPU cycles, and the firmware calls it with ASF's own constants:

| Image | Constant | ASF formula | Meaning |
|---|---|---|---|
| master | 0x4D2B25 | ceil(100 ms × 300 MHz / 5932) | `delay_ms(100)` |
| master | 0x7B784 | ceil(10 ms × 300 MHz / 5932) | `delay_ms(10)` |
| master | 0x3DBC2 | ceil(5 ms × 300 MHz / 5932) | `delay_ms(5)`: after each EEPROM page write (the 24CM01's write cycle) |
| master | 0x18B1B | ceil(2 ms × 300 MHz / 5932) | `delay_ms(2)`: between name messages to the panel |
| panel | 0x82CA25 | ceil(1000 ms × 120 MHz / 14000) | `delay_ms(1000)` |

Until now the emulator charged three cycles per iteration, so every `delay_ms` on the master and slaves ran 1.98× too fast, and on the panel 4.7× too fast. The CPU loop now charges 5.932 cycles per iteration on the SAM E70 roles and 14 on the SAM4E (`cpu.delay_cycles`), and still skips whole iterations up to the next event, so the fix costs no host time.

Consequences:
- The panel's display start-up delays now take their real time. Its SysEx to the master leaves at about 310 ms instead of 71 ms.
- The master's start-up delays push every later event out. The strict-board stops are at the same PCs with larger cycle counts (master 32,585,331; slave 30,050,562). The recorded files now use a 40 M limit.
- The "instruction" counts in reports are virtual CPU cycles: instructions plus the calibration (`delay_calibration_cycles`).
- Times quoted elsewhere on this page from earlier runs (the panel ↔ master table, factory-init durations) were measured before this fix and are too early.

Normal boot re-measured with calibrated delays (from the saved post-factory-init state):

| Virtual time | Event |
|---|---|
| 308.8 ms | first `0x5555` to each slave, answered `0x0000` |
| 331.9 ms | panel's SysEx starts arriving at the master |
| 509.8 ms | second `0x5555`, answered `0xFFF1`; "Slave 0/1 responded DSP ready" by 520 ms |
| 524 ms | master's first bytes to the panel; "Sending patch names to panel..." (one name every 2 ms) |
| 1.54 s | "Sending Seq names to panel..." |
| 1.74 s | "Sending FX names to panel..." |
| 3.05 s | "Sending WholeSynthIsReady"; the audio block pipeline starts and runs without loss |

## Emulator fault found in this pass: Unicorn IT-block bug

The emulator used a `UC_HOOK_MEM_WRITE` hook on SRAM to record which bytes were written. In Unicorn 2.1.4, a memory-write hook on a *conditional store inside a Thumb IT block* leaves stale IT state behind. The next translation block then executes as if it were still inside the IT block, so unconditional instructions can be skipped.

In the stock panel, the SysEx sender (0x4207A0) copies bytes with `ITTE GT; LDRBGT; STRBGT; STRBLE`. On the loop's second pass the `cmp r1, r3` at 0x4207B6 never executed. The third byte of the first packet became 0x00 instead of 0x21, and the SysEx never ended with F7.

Reproduced outside the emulator with bare Unicorn: the same code gives `F0 00 21` without the hook and `F0 00 00` with it.

Fixes:
1. The write hook is gone. The report's SRAM summary now counts bytes that differ from the 0xA5 fill.
2. The CPU loop resumes from Unicorn's real PC when a requested stop is ignored inside an IT block. Unicorn does not stop there; the remaining IT instructions execute and are now counted.
3. Exception entry stacks xPSR with the IT bits cleared.

`emulator/tests/test_cpu_it.py` reproduces the faulty loop: it gives `A\x00C` on the old code and `ABC` now. Every earlier result was re-run:
- strict stops are unchanged;
- the assumed-board panel and master stops moved by one instruction;
- the erased-signature screen is unchanged.

## Display hardware, as the firmware drives it

- SPI chip select 0 (panel SPI at 0x40088000, with PDC DMA).
- **PD31 = data/command**: 3-byte page-address commands with it low, 128-byte pixel rows with it high.
- **PD0 = display reset** (inferred): one frame is sent while it is low, then it rises.
- Initialisation `AE D5 A0 40 20 02 A1 C8 DA 12 81 6F D9 D3 DB 20 2E A4 A6 AF 81 FF`: the SSD1306 command set, page addressing, segment remap and reversed COM scan (the panel is mounted rotated 180°), contrast set to 0x6F then 0xFF. There is no charge-pump command (8D), consistent with an **SSD1309-class 128×64** controller on an external supply. The exact part is not identified.

## Commands

    python -m pip install -r emulator/requirements.txt       # unicorn==2.1.4
    python -m emulator verify stock
    python -m emulator status stock                          # strict board: stop at unknown inputs
    python -m emulator status stock --board assumed          # labelled assumptions for inputs
    python -m emulator display stock [--signature research/fixtures/synthetic-cobalt8m-signature.json]
    python -m emulator run stock --role master --board assumed --limit 20000000
    python -m unittest discover -s emulator/tests -t .       # 42 tests; COBALITE_STOCK_TESTS=full adds slower ones

## Where each processor stops (20 M instruction budget)

Strict board ([cobalt8-2.1-h3-stops.json](cobalt8-2.1-h3-stops.json)): every stop is an input whose level depends on the circuit board.

| Role | Instructions | Stop |
|---|---:|---|
| panel | 48,969 | PIOB input read |
| master | 17,754,007 | PIOA input read (more instructions since UART transmit is timed: the console waits for TXRDY) |
| slave | 15,222,209 | PIOC input read (PC11: slave index strap) |

Assumed board ([cobalt8-2.1-h3-stops-assumed.json](cobalt8-2.1-h3-stops-assumed.json)):

| Role | Instructions | Stop |
|---|---:|---|
| panel | 20,000,000 | instruction limit (main loop running) |
| master | 20,000,001 | instruction limit (waiting for the slaves' "DSP ready"; the last stop fell in an IT block, whose remaining instruction executes) |
| slave A / B | 20,000,000 | instruction limit (idle in the message loop) |

## Board profiles

The circuit board is not documented, so input levels are board knowledge. `strict` (default) stops on any input it cannot know. `assumed` applies a short list of labelled assumptions, counted per use and listed per pin in reports (`board.pins_assumed`):

- `PULLUP_HIGH`: an input with its internal pull-up enabled reads 1.
- `FLOAT_LOW`: an input with no pull-up reads 0.
- `ANALOG_MIDSCALE`: ADC channels read 0x800.
- `MISO_IDLE_HIGH`: SPI receive data reads 0xFF.
- `I2C_PULLUP`: on the M7 roles, PA3/PA4 (TWD0/TWCK0) read 1 when not driven low, as on any I2C bus.
- `SLAVE_STRAP`: PC11 is 1 on slave A and 0 on slave B.
- `CODEC_SGTL5000`, `CODEC_MCLK_PCK2`, `CODEC_I2S_SSC`: master TWIHS0 0x0A is an SGTL5000, clocked from PCK2, whose I2S clocks drive the SSC (evidence above).
- `EEPROM_BLANK`: master TWIHS0 0x50/0x51 is a blank 1-Mbit EEPROM, so the master takes its own first-boot path ("UNUSED FLAG FOUND! DOING FACTORY INIT...").
- `FLASH_DATA_BLANK`: on the M7 roles, the on-chip flash after the firmware image (to 0x500000) starts erased, and the EEFC page erase/program commands change it. The master keeps its sequences at 0x49C000–0x4FFFFF.
- `GPIO_PD10`: master PD10 drives PD10 on both slaves (a `System` link; evidence under "PD10 and PA1").

Results under `assumed` are exploratory. The panel screens above rely on PULLUP_HIGH/FLOAT_LOW for start-up pin reads; their content is decided by the user signature.

## What the traces say about the hardware

| Finding | Evidence |
|---|---|
| Panel core 120 MHz; master/slaves 300 MHz core, 150 MHz bus (12 MHz crystal inferred) | PLL/MCK settings; SysTick reloads 119,999 (panel) and 299,999 (master): 1 ms ticks |
| **Panel UART0 = MIDI** at 31,250 baud | BRGR CD = 240 at 120 MHz |
| **Panel UART1 = link to the master** at 500,000 baud | BRGR CD = 15; carries the start-up handshake |
| Panel timers: TC0 ch0 4 kHz, ch1 ~100 kHz, ch2 33 Hz | RC values and clock selections; all three interrupt |
| Panel analogue inputs: AFEC0 channel 14, AFEC1 channels 4-6 | channel enables (which control is which is unknown) |
| Panel PWM channels 0, 1, 3 at 2% duty | likely LED or display brightness |
| Master external SDRAM; 256 MB MPU regions at 0x60000000 and 0x70000000 | MPU set-up, MATRIX SDRAMEN |
| Master uses I2C (TWIHS0) and quad-SPI flash (QSPI) | register initialisation |
| Slave reads **PC11** once at start-up, inverted, stored at 0x20400D4C | most likely the slave index of the two slave chips |
| Slave audio buffer area at 0x2045F000 is non-cacheable | slave MPU region, matching all8's audio DMA buffer |
| Factory signature: byte 0x0C must be 0x19 | the panel's own behaviour with erased and synthetic signatures |

Firmware quirks found (both harmless on hardware):

- **Master `SysTick_Config()`**: the CMSIS NVIC calls for SysTick's negative IRQ number index out of range, writing 0x80000000 to 0x0000E17C, 0x0000E27C and 0x0000E0FC. On a SAM E70 booting from flash these land in the flash write buffer and do nothing; the boot-memory model records them.
- **Panel `pwm_channel_init()`** computes the SAM4E `PWM_CAEx` address with channel × 8 instead of the channel number, so channels 1-3 write reserved offsets 0x504/0x604/0x704, which hardware ignores; the PWM model records them.

## Exception model

ARMv7-M exception entry and return wrapped around Unicorn (`emulator/exceptions.py`):
- priorities with the implemented bit counts (4 bits on SAM4E, 3 on SAM E70) and PRIGROUP;
- PRIMASK, BASEPRI and FAULTMASK masking; nesting and tail-chaining;
- basic and floating-point stack frames, 8-byte realignment, MSP/PSP;
- EXC_RETURN handling; SVC, PendSV, SysTick, and level-sensitive peripheral interrupts.

Unicorn's own IPSR stays 0, so firmware reading IPSR sees thread mode; ICSR.VECTACTIVE is correct. Masked interrupts are re-checked every 8 instructions, so delivery after CPSIE can be up to 8 instructions late. Faults stop the run instead of entering fault handlers.

The panel has taken about 50,000 interrupts across SysTick, three timer channels and UART1. The master and slaves take SysTick during their start-up delays.

Instruction limits are enforced at instruction boundaries by the emulator rather than by Unicorn's `count`: Unicorn occasionally hooked one extra, unexecuted instruction, which made a 60 M run report 60,000,001. Runs split into chunks now match single runs exactly (tested).

## Peripheral models added in this pass

| Model | Roles | Notes |
|---|---|---|
| Exceptions, ICSR/AIRCR/SCR/CCR, NVIC delivery | all | see above |
| UART (with PDC), USART, SAM E70 UART | panel; master/slave | TX capture, RX feed, level IRQ, baud from configured MCK; instant transmission |
| AFEC0/1 | panel | conversion on START/FREERUN; values from the board profile |
| PWM | panel | channel storage, duty report, reserved-offset writes recorded |
| TC (3 channels per block) | all | counts on virtual time via MCK/core ratio; RC/RA/RB compare and overflow interrupts |
| SPI, QSPI (SPI mode), SPI with PDC (`peripherals/spi.py`) | all | timed full-duplex frames (bits × SCBR at the configured MCK); master and slave mode; slave shift register reset to 0, TDR→shift-register loading, UNDES, OVRES, NSSR, TXEMPTY; WDRBT; `SPILink` between processors; PDC/XDMAC paced by TDRE/RDRF; MISO from board profile when unlinked |
| TWIHS (I2C) master | master/slave | byte-level write/read transfers with internal addresses, START/STOP, TXCOMP/RXRDY/TXRDY/NACK, interrupt line; devices come from the board profile, and a transfer to any other address stops the run |
| SGTL5000 codec, 24CM01 EEPROM (`peripherals/i2c_devices.py`) | master (assumed board) | see "The master's audio interface"; EEPROM starts blank, page writes wrap, sequential reads wrap |
| SSC (`peripherals/ssc.py`) | master/slave | word timing from an external RK/RF clock (board link), start conditions RF edge / any edge, transmit clocked by the receiver, THR/RHR, TXRDY/TXEMPTY/RXRDY/OVRUN, XDMAC requests (PERID 32/33); other clock modes stop the run |
| QSPI serial-memory mode | master/slave | the first instruction frame stops the run, naming the instruction |
| PIO input change interrupts | all | any edge / rising / falling / level per AIMMR, ELSR, FRLHSR; ISR read-to-clear; level re-assert; PIO clock gating; IRQ = PID |
| PMC additions | master/slave | CKGR_UCKR/LOCKU (UTMI PLL), PMC_PCKx with PCKRDY and frequency report |
| MATRIX, SDRAMC | master/slave | JEDEC init commands logged; RAM sized from the firmware's own geometry mapped at 0x70000000 |
| Boot memory | master/slave | application mirror at 0x00010000+, flash write-buffer writes recorded |
| Board profiles | all | strict/assumed as above |
| OLED decoder (`emulator/display.py`) | panel | SSD1306-family protocol to PNG, no Pillow needed |
| XDMAC | master/slave | 24 channels, linked-list views 0-3, memory-to-memory; SPI/QSPI/SSC channels move one unit per peripheral request; UART/USART transmit still per microblock; read/write suspend (GRS/GWS/GRWS/GRWR); channels on unmodelled peripherals wait |
| System (`emulator/system.py`) | all four | one virtual clock, 10 µs quanta, serial, SPI and GPIO links between processors; each processor runs to absolute target times, and SPI/GPIO links first bring the receiving processor up to the sender's current time (`sync`), so cross-processor cause and effect is exact to the instruction |
| EEFC flash data (`FlashData`) | master/slave (assumed board) | page latch, WP/EWP/EPA on the region after the image; commands aimed at the image stop the run |
| Delay-loop fast-forward (`cpu.py`) | master/slave | the firmware's RAM busy-wait (`dmb; subs r0,#1; bne`) skips whole iterations up to the next event; instruction count, interrupt timing and final state are unchanged (tested) |

## Not implemented

PA1's source on the slaves, the content of audio samples, MIDI input, panel LEDs (panel controls exist as labelled experiment inputs, `emulator/panel_controls.py`), I2C devices other than the assumed codec and EEPROM, QSPI serial-memory devices, audio sample content (the codec's ADC delivers silence), CPU cycle timing (instruction counts are not cycles), fault handlers, and anything that writes flash.

**Timing caveat found on the way.** The panel raises the OLED data/command line right after writing its third command byte to SPI_TDR, without waiting for TXEMPTY. Whether those bytes reach the display as commands depends on real CPU speed (flash wait states), which instruction-count time cannot resolve. The SPI log keeps both the latches at TDR write time (used by the decoder; it reproduces the known screens) and at frame end, and counts the frames where they differ (`latch_race_frames`).

## Next concrete tasks

1. **Compare with real hardware.** Record the same patch and note from a real Cobalt8M and compare pitch, envelope and spectrum with the emulator's capture. Sweep notes to check tuning.
2. **Find PA1's source** on the slaves (a timestamped input; the master does not drive it).
3. **Panel inputs (H3.4)**: done as an experiment, see `research/H3-panel-controls.md` (26 encoders, 22 buttons, pedal switch, three analogue inputs, each with its pins and what the firmware sends and shows). Open: LEDs, the master-to-panel stream, the twelve buttons that show nothing on a short press, and matching records to the printed legends.
4. **Speed** (done, see below): the per-instruction hook now runs in C.

## Update path

`research/update-protocol.md`: what the vendor updater sends and expects, from a static read of the MODALapp installer (`tools/modalapp_static.py`). The transport checks are understood and a patched file passes them by construction; what the bootloader means by "Bad firmware" and "Incorrect sub model" is not known.

## Native instruction hook

Every executed instruction passes through a hook that keeps the emulator's clock. In Python that cost about 0.7 µs per instruction and was most of the run time. `emulator/native/fasthook.c` is the same hook in C (count, stop at the next event or limit, repeat the stop inside IT blocks, delay-loop calibration with CPython's float rounding, last-PC trace), built on first use with the system compiler against the Unicorn library the Python binding loaded, into a cache folder outside the repository. `NativeCPU` (in `cpu.py`) maps the hook's shared state onto the attributes the rest of the emulator already uses, so nothing else changed. Without a compiler, or with `COBALITE_NATIVE=0`, the Python hook is used as before.

Equivalence is tested, not assumed (`emulator/tests/test_native.py`): IT-block stops at every position, delay loops of 1 to 123,457 iterations with three calibrations and four event schedules, explicit delay-loop addresses, traps, each stock image on both boards in uneven chunks (1.85 M cycles each), and the four-processor system for 15 ms with every link byte compared. All recorded stops and screen hashes are unchanged.

| Run (2-core host) | Python hook | Native hook |
| --- | --- | --- |
| First 500 ms of a normal boot, four processors | 241 s | 26 s |
| Host minutes per virtual second | 8.0 | 0.9 |
| Boot to "WholeSynthIsReady" (3.05 s virtual) | about 25 min | about 3 min |

What is left is spread over Python event handling (exception entry, register access through the binding, peripheral models); no single item dominates.
