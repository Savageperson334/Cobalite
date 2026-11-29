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
    if role == 'slave':
        b.pins[('C', 11)] = (1 if slave_instance == 'A' else 0, 'SLAVE_STRAP')
    if role in ('master', 'slave'):
        b.pins[('A', 3)] = (1, 'I2C_PULLUP')
        b.pins[('A', 4)] = (1, 'I2C_PULLUP')
    return b
