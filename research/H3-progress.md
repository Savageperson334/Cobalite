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
| H3.5 master and slaves | Start-up through clocks, SDRAM, timers, I2C, QSPI; all three now wait on the XDMAC DMA controller. No inter-processor link yet. |
| H3.6 audio | Not started. |

## Headline: the panel draws its own screens

`python -m emulator display stock` runs the original panel image, decodes the bytes it sends to the display, and writes each distinct frame as a PNG in `cobalt_work/`.

- **Erased user signature (default):** the panel shows **"ERROR: / Incorrect Firmware / Please contact support"** (551 lit pixels) and sends nothing to the master. This is the product gate the all8 project describes: the panel checks the factory user signature and refuses to start without a valid product byte.
- **Synthetic Cobalt8M signature** (`research/fixtures/synthetic-cobalt8m-signature.json`: only byte 0x0C = 0x19 "Cobalt" and byte 0x04 = 0x02 "8M" set, everything else erased; field meanings from all8's public notes): the gate passes. The panel sends **`03 04 F0 01 01 00` to the master on UART1** (its start-up handshake), waits, and then shows **"BOOT ERROR! / Please reboot..."** (337 lit pixels). That is the correct behaviour of a panel with no master attached. The next step is the inter-processor link.

Both screens are produced entirely by stock code: the firmware's font and layout, its SPI driver and DMA, its display initialisation. The emulator only decodes the controller protocol. Both are regression tests (pixel hashes; the second runs with `COBALITE_STOCK_TESTS=full`).

### Display hardware, as the firmware drives it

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
| master | 16,476,078 | XDMAC channel 2 interrupt status read (0x400780DC) |
| slave A / B | 15,742,377 | XDMAC channel 0 interrupt status read (0x4007805C) |

## Board profiles

The circuit board is not documented, so input levels are board knowledge. `strict` (default) stops on any input it cannot know. `assumed` applies a short list of labelled assumptions, counted per use and listed per pin in reports (`board.pins_assumed`):

- `PULLUP_HIGH`: an input with its internal pull-up enabled reads 1.
- `FLOAT_LOW`: an input with no pull-up reads 0.
- `ANALOG_MIDSCALE`: ADC channels read 0x800.
- `MISO_IDLE_HIGH`: SPI receive data reads 0xFF.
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
| SPI with PDC; SPI | panel; master/slave | TX log with GPIO latch snapshots; MISO from board profile |
| TWIHS (I2C) | master/slave | a real transfer stops the run, naming the device address |
| QSPI | master/slave | the first instruction frame stops the run, naming the instruction |
| MATRIX, SDRAMC | master/slave | JEDEC init commands logged; RAM sized from the firmware's own geometry mapped at 0x70000000 |
| Boot memory | master/slave | application mirror at 0x00010000+, flash write-buffer writes recorded |
| Board profiles | all | strict/assumed as above |
| OLED decoder (`emulator/display.py`) | panel | SSD1306-family protocol to PNG, no Pillow needed |

## Not implemented

XDMAC (the next blocker on all three M7 instances), the inter-processor links, I2C/QSPI devices, SSC/I2S audio, real UART line timing, fault handlers, and anything that writes flash.

## Next concrete tasks

1. **XDMAC** (SAM E70 DMA): channel registers, linked-list descriptors and memory-to-memory transfers first. The master and both slaves stop on it.
2. **Panel ↔ master link**: connect panel UART1 (500 kbaud) to the master's matching serial port, so the panel's `03 04 F0 01 01 00` reaches stock master code. Find which master UART/USART is configured at 500 kbaud, then run the two processors on one virtual clock.
3. **Panel inputs (H3.4)**: map the GPIO pins and ADC channels read in the main loop to physical controls. The assumed board already lists every pin read (`pins_assumed`), which is the starting point.
