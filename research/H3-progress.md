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
| H3.5 master and slaves | **Handshake complete.** All four processors run together on one virtual clock (`python -m emulator system stock`). The panel's start-up message reaches the master over UART4. The master finds both slaves over SPI and prints "Slave 0/1 responded DSP ready", purely from modelled SPI semantics with no injected words (see "The SPI handshake" below). The master then stops at its first I2C transfer to device 0x0A (not modelled). |
| H3.6 audio | Path identified from the slave firmware (below); no samples yet. |

## Headline: the panel draws its own screens

`python -m emulator display stock` runs the original panel image, decodes the bytes it sends to the display, and writes each distinct frame as a PNG in `cobalt_work/`.

- **Erased user signature (default):** the panel shows **"ERROR: / Incorrect Firmware / Please contact support"** (551 lit pixels) and sends nothing to the master. This is the product gate the all8 project describes: the panel checks the factory user signature and refuses to start without a valid product byte.
- **Synthetic Cobalt8M signature** (`research/fixtures/synthetic-cobalt8m-signature.json`: only byte 0x0C = 0x19 "Cobalt" and byte 0x04 = 0x02 "8M" set, everything else erased; field meanings from all8's public notes): the gate passes. The panel sends **`03 04 F0 01 01 00` to the master on UART1** (its start-up handshake), waits, and then shows **"BOOT ERROR! / Please reboot..."** (337 lit pixels). That is the correct behaviour of a panel with no master attached. The next step is the inter-processor link.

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
| panel UART1 ↔ master UART4 | panel 500,000 baud; master UART4 520,833 baud (CD 18 at 150 MHz, 4.2 % apart, the only near match) | The panel's `03 04 F0 01 01 00` arrives; master UART4 takes one receive interrupt per byte. No reply yet. |
| master UART1, UART3 ↔ slave UART4 | all three at 625,000 baud with receive interrupts on | Assumed UART1 ↔ slave A, UART3 ↔ slave B (`LINK_SLAVE_MAP`). No traffic yet. |

**The slaves are found over SPI, not UART.** The master waits in a loop (with a timeout) for a flag at 0x20402E08. Two interrupt handlers set it:
- The **SPI0** handler (IRQ 21) reads a 16-bit word; if it is `0xFFF1` it prints "Slave 0 responded DSP ready" and drives PD9 low.
- The **QSPI** handler (IRQ 43; QSPI is in plain SPI mode, MR 0x804) does the same for "Slave 1 responded DSP ready" and PC19.
- When both have answered, a routine reconfigures SPI0/QSPI interrupts and sets the flag.

The master's SPI0 and QSPI are SPI masters; each slave's SPI0 is an SPI slave (MR bit 0 clear). The master's enabled interrupts during start-up are UART1/3/4, TWIHS0, SPI0 and QSPI; no GPIO.

### The SPI handshake (traced from the firmware, reproduced in the emulator)

Every construction of `0xFFF1` and every master instruction that starts a transfer:

- **Slave.** `0xFFF1` is built in one place, 0x43F8D0, inside the slave's SPI0 receive handler (vector 0x43F895). On RDRF it reads the word. Only if the word is `0x5555` does it set the flag at 0x2040176F, call `spi_write(SPI0, 0xFFF1)` (0x4105C5: wait for TDRE, write TDR), drive PD9 low and PD7 high, and disable its SPI0 interrupt. **The slave does not prepare `0xFFF1` before it is clocked.** It answers only after receiving `0x5555`.
- **Master.** The wait loop at 0x443BD0 polls the flag at 0x20402E08 with a 201 ms timeout. On each timeout (0x443D3C) it toggles PD8. Then, for each slave still at state ≤ 2, it sends one `0x5555`: SPI0 via 0x411423 (wait TDRE, write TDR) and QSPI via 0x410DF1 (wait TDRE and TXEMPTY, write TDR, wait TDRE). These are the only transfer starts. The SPI0/QSPI receive handlers check for `0xFFF1`, print the message, set the slave's state to 3 and drive PD9 or PC19 low.

The causal chain, as the emulator now runs it:

| Virtual time | Event |
|---|---|
| 254.8 ms | First timeout. Master sends `0x5555` on SPI0 and QSPI. Each slave's shift register is still at its reset value, so the master receives `0x0000` and the slave sets UNDES. Each slave's handler sees `0x5555` and writes `0xFFF1` to TDR. It goes straight into the empty shift register (TDRE stays set) and waits there. Nothing is transmitted until the master clocks again. |
| 455.8 ms | Second timeout (201 ms later). Master sends `0x5555` again and clocks out `0xFFF1` from both slaves. The master prints "Slave 0 responded DSP ready" and "Slave 1 responded DSP ready". |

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

**The master toggles its own PD10 once per audio block.** The master's XDMAC interrupt handler (IRQ 58, vector 0x42A741) checks for channel 0's end of block. It then calls 0x42A664, which reads PD10's level and drives it to the opposite level (SODR/CODR 0x400). That routine then points XDMAC channels 3 and 5 at a double buffer at 0x2045B800/+0x800 and enables channels 2–5: SPI0/QSPI transmit and receive, to clock the slaves' blocks in. The slaves' PD10 handler reacts to **either edge** and arms its SPI0 transmit DMA from its own double buffer. A once-per-block toggle on the master matches an any-edge handler on the slaves. Master PD10 → slave PD10 is therefore the likely wiring. It is still **not assumed**: no link is modelled, and nothing here drives a slave pin from a master output. PA1's source is not found. The master never drives PA1, and none of the master's outputs found so far behaves like a timing reference.

**What starts the block clock.** Master XDMAC channel 0 must complete a block, and it is paced by the audio interface. Before that, the master configures PCK2 (11.707 MHz on PB3) and writes I2C device 0x0A register 0x0004. That is consistent with an audio codec taking PCK2 as its master clock. For example, the SGTL5000's I2C address is 0x0A and its CHIP_CLK_CTRL register is at 0x0004. This is a hypothesis; the device is not modelled.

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
| master | 16,324,187 | PIOA input read |
| slave | 15,222,209 | PIOC input read (PC11: slave index strap) |

Assumed board ([cobalt8-2.1-h3-stops-assumed.json](cobalt8-2.1-h3-stops-assumed.json)):

| Role | Instructions | Stop |
|---|---:|---|
| panel | 20,000,000 | instruction limit (main loop running) |
| master | 20,000,000 | instruction limit (waiting for the slaves' "DSP ready") |
| slave A / B | 20,000,000 | instruction limit (idle in the message loop) |

## Board profiles

The circuit board is not documented, so input levels are board knowledge. `strict` (default) stops on any input it cannot know. `assumed` applies a short list of labelled assumptions, counted per use and listed per pin in reports (`board.pins_assumed`):

- `PULLUP_HIGH`: an input with its internal pull-up enabled reads 1.
- `FLOAT_LOW`: an input with no pull-up reads 0.
- `ANALOG_MIDSCALE`: ADC channels read 0x800.
- `MISO_IDLE_HIGH`: SPI receive data reads 0xFF.
- `I2C_PULLUP`: on the M7 roles, PA3/PA4 (TWD0/TWCK0) read 1 when not driven low, as on any I2C bus.
- `SLAVE_STRAP`: PC11 is 1 on slave A and 0 on slave B.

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
| TWIHS (I2C) | master/slave | a real transfer stops the run, naming the device address |
| QSPI serial-memory mode | master/slave | the first instruction frame stops the run, naming the instruction |
| PIO input change interrupts | all | any edge / rising / falling / level per AIMMR, ELSR, FRLHSR; ISR read-to-clear; level re-assert; PIO clock gating; IRQ = PID |
| PMC additions | master/slave | CKGR_UCKR/LOCKU (UTMI PLL), PMC_PCKx with PCKRDY and frequency report |
| MATRIX, SDRAMC | master/slave | JEDEC init commands logged; RAM sized from the firmware's own geometry mapped at 0x70000000 |
| Boot memory | master/slave | application mirror at 0x00010000+, flash write-buffer writes recorded |
| Board profiles | all | strict/assumed as above |
| OLED decoder (`emulator/display.py`) | panel | SSD1306-family protocol to PNG, no Pillow needed |
| XDMAC | master/slave | 24 channels, linked-list views 0-3, memory-to-memory; SPI/QSPI channels move one unit per peripheral request (TDRE/RDRF); UART/USART transmit still per microblock; channels on unmodelled peripherals wait |
| System (`emulator/system.py`) | all four | one virtual clock, 10 µs quanta, serial links between processors |

## Not implemented

Cross-chip GPIO wiring (PD10 block clock, PA1 sync), I2C devices (the master stops at device 0x0A), QSPI serial-memory devices, SSC/I2S audio, real UART line timing, CPU cycle timing (instruction counts are not cycles), fault handlers, and anything that writes flash.

**Timing caveat found on the way.** The panel raises the OLED data/command line right after writing its third command byte to SPI_TDR, without waiting for TXEMPTY. Whether those bytes reach the display as commands depends on real CPU speed (flash wait states), which instruction-count time cannot resolve. The SPI log keeps both the latches at TDR write time (used by the decoder; it reproduces the known screens) and at frame end, and counts the frames where they differ (`latch_race_frames`).

## Next concrete tasks

1. **Identify I2C device 0x0A** from the full sequence of register writes the master makes (model it as a labelled board assumption only if the register map is unambiguous), then model SSC and the master's XDMAC channel 0 so the audio block clock comes from the firmware itself.
2. **Decide the PD10 link** once the master toggles PD10 by itself: a labelled `GPIO_LINK` assumption (master PD10 → slave PD10), kept outside strict mode, with the any-edge evidence above.
3. **Find PA1's source** (a master or panel output, or an external timing signal).
4. **Panel inputs (H3.4)**: map the GPIO pins and ADC channels the panel main loop reads to physical controls; `board.pins_assumed` lists every pin read.
