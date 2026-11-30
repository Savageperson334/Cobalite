"""Board-level inputs: pin levels, analogue inputs and strap pins that the MCU datasheets cannot supply.

Nothing about the Cobalt8M circuit board is verified. Two profiles exist:

  strict   (default) no board knowledge. Reading an input whose level depends on the board stops the run.
  assumed  a short, explicit list of labelled assumptions, each counted when used and listed in reports:
           * PULLUP_HIGH: an input pin with its internal pull-up enabled and no known external driver reads 1.
             Electrically true for an unconnected pin; wrong if the board drives it low.
           * FLOAT_LOW: an input pin with no pull-up and no known driver reads 0 (pins assigned to another
             peripheral, such as a memory bus, usually fall in this group). A weak guess; listed per pin.
           * ANALOG_MIDSCALE: every enabled ADC channel converts to mid-scale (0x800 of 12 bits), as if
             potentiometers and the joystick were centred. Unknown which channels are which control.
           * I2C_PULLUP: on the M7 roles, PA3/PA4 (TWD0/TWCK0, SAM E70 pin multiplexing) read 1 when not
             driven low. An I2C bus needs external pull-up resistors to work at all; the master's "I2C Sync Test"
             (a bus-recovery routine that pulses PA4 and reads PA3) depends on it.
           * MISO_IDLE_HIGH: SPI receive data reads 0xFF, as from a released data line.
           * SLAVE_STRAP: the slave firmware reads PC11 once at start-up (inverted, stored at 0x20400D4C), which
             is very likely its slave index. Slave instance A is given PC11 = 1 (pull-up default, index 0) and
             instance B PC11 = 0 (index 1). Which physical slave is which is unknown.
           * CODEC_SGTL5000: master TWIHS0 address 0x0A is an NXP SGTL5000 codec (evidence and register model in
             peripherals/i2c_devices.py: the master writes the SGTL5000 power-up sequence to that address).
           * CODEC_MCLK_PCK2: the codec's SYS_MCLK is the master's PCK2 output (PB3, peripheral B). Evidence: the
             master enables PCK2 (480 MHz / 41 = 11.707 MHz) just before the codec set-up, and the PLL_CTRL value
             it writes (0x865C: 16 + 1628/2048) turns exactly that input into 196.62 MHz, the SGTL5000's
             48 kHz-family PLL target of 196.608 MHz. Used only to report and time the codec's audio clocks.
           * CODEC_I2S_SSC: the codec's I2S bit clock and LRCLK drive the master SSC's RK and RF pins, and its data
             output (silence: every received word is 0) drives RD. Evidence: the master muxes PA22 to RK and PA10
             to RD, sets its SSC receiver to take the clock from RK and start a 32-bit word on each RF edge, and
             sets the codec to I2S master with 64 bit clocks per frame and 32-bit slots (I2S_CTRL 0x0083).
           * EEPROM_BLANK: master TWIHS0 addresses 0x50/0x51 are a 1-Mbit 24CM01-type EEPROM that starts blank
             (0xFF), as on a newly built board. The firmware then takes its own first-boot path ("UNUSED FLAG
             FOUND! DOING FACTORY INIT..."). Model: peripherals/i2c_devices.py.
           * FLASH_DATA_BLANK: on the M7 roles the on-chip flash after the firmware image, up to 0x500000, starts
             erased (0xFF) and the EEFC page commands the firmware uses (erase pages, write page) change it. On a
             real unit it holds the owner's sequences. Model: peripherals/eefc.py FlashData.
           * USB_NO_HOST: the panel's USB device port (UDP) has no host attached, so it never sees a bus reset
             or any endpoint traffic (peripherals/udp.py).
           * GPIO_PD10 (a System link): master PD10 drives PD10 on both slaves (evidence in system.py).
Results obtained with `assumed` are exploratory and are never recorded as stock behaviour without that label.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

ASSUMPTIONS = {
    'PULLUP_HIGH': 'input with internal pull-up enabled and no known driver reads 1',
    'FLOAT_LOW': 'input with no pull-up and no known driver reads 0',
    'I2C_PULLUP': 'TWIHS0 bus lines PA3/PA4 have the external pull-ups an I2C bus requires',
    'MISO_IDLE_HIGH': 'SPI receive data reads 0xFF (no device driving MISO)',
    'ANALOG_MIDSCALE': 'ADC channels convert to mid-scale 0x800 (controls centred)',
    'SLAVE_STRAP': 'slave index strap PC11: instance A = 1, instance B = 0',
    'CODEC_SGTL5000': 'master TWIHS0 device 0x0A is an NXP SGTL5000 codec (register model)',
    'CODEC_MCLK_PCK2': "codec SYS_MCLK is the master's PCK2 output (PB3)",
    'CODEC_I2S_SSC': 'codec I2S clocks drive master SSC RK/RF; its data output is silence',
    'NVM_FROM_EMULATION': 'master EEPROM and data flash hold what the stock firmware wrote in an earlier emulated run',
    'USB_NO_HOST': 'panel USB device port: no host on the cable, so no bus events',
    'GPIO_PD10': 'master PD10 (toggled once per audio block) drives PD10 on both slaves',
    'EEPROM_BLANK': 'master TWIHS0 0x50/0x51 is a 1-Mbit 24CM01-type EEPROM, blank (all 0xFF)',
    'FLASH_DATA_BLANK': 'on-chip flash after the firmware image (to 0x500000) starts erased; EEFC page erase/program modelled',
}


@dataclass
class Board:
    name: str
    pullup_high: bool = False
    analog_default: int | None = None
    pins: dict = field(default_factory=dict)        # {(port letter, pin): level}
    analog: dict = field(default_factory=dict)      # {(adc name, channel): 12-bit value}
    float_low: bool = False
    used: Counter = field(default_factory=Counter)
    pins_assumed: dict = field(default_factory=dict)  # {'PC11': assumption}
    i2c: dict = field(default_factory=dict)           # {(bus name, 7-bit address): assumption}
    links: set = field(default_factory=set)           # board-level signal links in force (assumption names)

    def pin(self, port: str, pin: int, pullup_enabled: bool):
        """Level of an undriven input pin, or None if unknown."""
        key = (port, pin)
        if key in self.pins:
            level, why = self.pins[key]
            self.used[why] += 1
            return level
        if self.pullup_high and pullup_enabled:
            self.used['PULLUP_HIGH'] += 1
            self.pins_assumed[f'P{port}{pin}'] = 'PULLUP_HIGH'
            return 1
        if self.float_low and not pullup_enabled:
            self.used['FLOAT_LOW'] += 1
            self.pins_assumed[f'P{port}{pin}'] = 'FLOAT_LOW'
            return 0
        return None

    def adc(self, adc: str, channel: int):
        if (adc, channel) in self.analog:
            return self.analog[(adc, channel)]
        if self.analog_default is not None:
            self.used['ANALOG_MIDSCALE'] += 1
            return self.analog_default
        return None

    def describe(self) -> dict:
        return {'profile': self.name, 'assumptions_used': {k: n for k, n in sorted(self.used.items())},
                'pins_assumed': dict(sorted(self.pins_assumed.items())),
                'assumption_text': {k: ASSUMPTIONS[k] for k in sorted(self.used)}}


def make(profile: str, role: str, slave_instance: str = 'A') -> Board:
    if profile == 'strict':
        return Board('strict')
    if profile != 'assumed':
        raise ValueError(f'unknown board profile {profile!r} (strict or assumed)')
    b = Board(f'assumed (slave instance {slave_instance})' if role == 'slave' else 'assumed',
              pullup_high=True, analog_default=0x800, float_low=True)
    if role == 'panel':
        b.links.add('USB_NO_HOST')
    if role == 'slave':
        b.pins[('C', 11)] = (1 if slave_instance == 'A' else 0, 'SLAVE_STRAP')
    if role == 'master':
        b.i2c[('TWIHS0', 0x0A)] = 'CODEC_SGTL5000'
        b.i2c[('TWIHS0', 0x50)] = b.i2c[('TWIHS0', 0x51)] = 'EEPROM_BLANK'
        b.links.add('CODEC_I2S_SSC')
    if role in ('master', 'slave'):
        b.links.add('FLASH_DATA_BLANK')
    if role in ('master', 'slave'):
        b.pins[('A', 3)] = (1, 'I2C_PULLUP')
        b.pins[('A', 4)] = (1, 'I2C_PULLUP')
    return b
