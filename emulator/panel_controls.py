"""Front-panel inputs of the stock 2.1 panel firmware, driven as labelled experiment inputs.

Nothing here comes from a schematic. Everything was read out of the running stock firmware in this emulator
(research/H3-panel-controls.md has the evidence and the full table):

  * Encoders. The firmware keeps a table of 29 encoder records (36 bytes each) at 0x2000CEF8. Each record
    holds two pin numbers in ASF ioport form (port * 32 + pin; 0xFF = no encoder) at +0x0A and +0x0C. Records
    0-26 are polled 400 times a second (two PIO_PDSR reads per record at 0x436506 and 0x43652A, quadrature
    decoded through the 16-entry table at 0x4428CC); records 27 and 28 are the two interrupt-driven encoders.
    This module reads that table from the firmware's RAM rather than carrying its own copy.
  * Buttons. 24 bits are clocked in from a parallel-in shift register chain 400 times a second (0x4344A4):
    PA24 high starts a read, PA21 is the data input, PA23 is pulsed once per bit, bit 0 first. A 24-byte map
    at 0x2000503C turns bit numbers into button numbers (0xFF = unused bit). Two more buttons are read directly
    from PA17 and PA18 (button numbers 24 and 25). A button is down when its bit reads 0; the firmware acts
    after six equal samples.
  * PB14 is a debounced switch input that sends CC 64 (a sustain pedal).
  * Analogue: AFEC0 channel 14 sends CC 11 (an expression pedal); AFEC1 channels 4 and 5 are the joystick.

Those addresses belong to the pinned 2.1 panel image and are refused for any other image. All inputs are
supplied through PIO.set_input() with a label, so they are listed in reports as experiment inputs; nothing is
written into firmware memory. Which printed legend sits next to which control on the real unit is not known
from this: the names in NAMES are what the firmware itself draws on its display when the control is used.
"""
from __future__ import annotations

import struct

PANEL_IMAGE_SHA256_PREFIX = '2bf96abfc7114188'
ENCODER_TABLE, ENCODER_RECORD, ENCODER_SLOTS = 0x2000CEF8, 36, 29
POLLED_ENCODERS = 27
BUTTON_MAP, BUTTON_BITS = 0x2000503C, 24
SR_LATCH, SR_CLOCK, SR_DATA = 24, 23, 21           # PIOA pins
DIRECT_BUTTONS = {24: 'PA17', 25: 'PA18'}
PEDAL_SWITCH = 'PB14'
ANALOG = {'expression': ('AFEC0', 14), 'joystick_x': ('AFEC1', 4), 'joystick_y': ('AFEC1', 5)}
LABEL = 'PANEL CONTROL EXPERIMENT'

# What the stock firmware shows or sends when the control is used (default patch, emulator observation).
NAMES = {
    'enc00': 'LFO Rate', 'enc01': 'LFO Depth', 'enc02': 'Osc 1 algorithm parameter A', 'enc03': 'Osc 1 Algorithm',
    'enc05': 'Osc 2 algorithm parameter A', 'enc06': 'filter (curve display, CC 0x22)', 'enc07': 'FX Level',
    'enc08': 'FX parameter A', 'enc09': 'FX parameter B', 'enc10': 'FX parameter C', 'enc11': 'Main Volume',
    'enc14': 'Osc 1 algorithm parameter B', 'enc15': 'Osc 1/2 mix (display)', 'enc16': 'Osc 2 algorithm parameter B',
    'enc17': 'filter (curve display, CC 0x23)', 'enc18': 'filter (curve display, CC 0x21)',
    'enc19': 'envelope (display, CC 0x16)', 'enc20': 'envelope (display, CC 0x17)',
    'enc21': 'envelope (display, CC 0x18)', 'enc22': 'envelope (display, CC 0x19)', 'enc23': 'FEG Amount',
    'enc24': 'Osc Drift', 'enc25': 'Arp Division', 'enc26': 'Clock Tempo',
    'enc27': 'parameter select (interrupt encoder)', 'enc28': 'patch select (interrupt encoder)',
    'btn04': 'LFO select', 'btn05': 'filter envelope select', 'btn06': 'amp envelope select',
    'btn07': 'mod envelope select', 'btn12': 'Voice Mode', 'btn13': 'oscillator select',
    'btn20': 'sends CC 0xB3 127/0 then CC 0x3A 127', 'btn21': 'sends MIDI Start (0xFA)',
    'btn24': 'push switch on PA17', 'btn25': 'push switch on PA18 (loads the selected patch)',
}


class ControlError(Exception):
    pass


def pin_name(ident: int) -> str:
    return f'P{"ABCDE"[ident >> 5]}{ident & 31}'


class PanelControls:
    def __init__(self, system):
        self.system = system
        self.panel = system.m['panel']
        digest = self.panel.image.report.get('image_sha256', '')
        if not digest.startswith(PANEL_IMAGE_SHA256_PREFIX):
            raise ControlError('panel control addresses are known only for the pinned Cobalt8 2.1 panel image')
        self.pio = {per.NAME[-1]: per for per in self.panel.bus.peripherals if per.NAME.startswith('PIO')}
        self.encoders = self._read_encoders()
        self.button_bits = self._read_buttons()
        self.word, self.position = (1 << BUTTON_BITS) - 1, 0
        self.pio['A'].output_listeners.append(self._shift_register)

    # Tables read from the firmware's own RAM -----------------------------------------------------
    def _read_encoders(self) -> dict:
        raw = bytes(self.panel.cpu.uc.mem_read(ENCODER_TABLE, ENCODER_RECORD * ENCODER_SLOTS))
        found, used = {}, set()
        for i in range(ENCODER_SLOTS):
            index, a, b = struct.unpack_from('<HHH', raw, i * ENCODER_RECORD + 8)
            if index != i:
                raise ControlError(f'encoder record {i} is not initialised (run the panel to its home screen first)')
            if a == 0xFF or b == 0xFF:
                continue
            if a >= 160 or b >= 160 or a in used or b in used or a == b:
                raise ControlError(f'encoder record {i} holds implausible pins {a:#x}/{b:#x}')
            used.update((a, b))
            found[i] = (pin_name(a), pin_name(b))
        return found

    def _read_buttons(self) -> dict:
        raw = bytes(self.panel.cpu.uc.mem_read(BUTTON_MAP, BUTTON_BITS))
        bits = {button: bit for bit, button in enumerate(raw) if button != 0xFF}
        if not bits or max(bits) > 31 or len(bits) != sum(1 for b in raw if b != 0xFF):
            raise ControlError('button map is not initialised or holds duplicate button numbers')
        return bits

    # Inputs --------------------------------------------------------------------------------------
    def _set(self, name: str, level: int, what: str):
        self.pio[name[1]].set_input(int(name[2:]), level, f'{LABEL}: {what}')

    def _shift_register(self, pin, level):
        if pin == SR_LATCH and level == 1:
            self.position = 0
        elif pin == SR_CLOCK and level == 0:
            self.position += 1
        else:
            return
        bit = self.word >> self.position & 1 if self.position < BUTTON_BITS else 1
        self.pio['A'].set_input(SR_DATA, bit)        # unlabelled: thousands of bit times, not one event each

    def turn(self, encoder: int, steps: int, step_ms: float = 5.0):
        """Quadrature on the encoder's two pins: `steps` full cycles (four pin changes each), A leading for
        positive steps. Both pins rest high. Which direction is clockwise on the real unit is not known."""
        if encoder not in self.encoders:
            raise ControlError(f'no encoder in record {encoder}')
        a, b = self.encoders[encoder]
        first, second = (a, b) if steps > 0 else (b, a)
        for _ in range(abs(steps)):
            for name, level in ((first, 0), (second, 0), (first, 1), (second, 1)):
                self._set(name, level, f'encoder {encoder}')
                self.system.run(step_ms)

    def hold(self, button: int, down: bool):
        """Press (down=True) or release a button by number."""
        if button in DIRECT_BUTTONS:
            self._set(DIRECT_BUTTONS[button], 0 if down else 1, f'button {button}')
        elif button in self.button_bits:
            bit = 1 << self.button_bits[button]
            self.word = self.word & ~bit if down else self.word | bit
            self.pio['A'].events.append((self.panel.cpu.count, SR_DATA, 0 if down else 1,
                                         f'{LABEL}: button {button} (shift-register bit {self.button_bits[button]})', True))
        else:
            raise ControlError(f'no button {button}')

    def press(self, button: int, hold_ms: float = 60.0):
        self.hold(button, True)
        self.system.run(hold_ms)
        self.hold(button, False)

    def pedal_switch(self, down: bool):
        self._set(PEDAL_SWITCH, 0 if down else 1, 'pedal switch')

    def analog(self, name: str, value: int):
        """Set a 12-bit converter input by name (see ANALOG). Mid-scale 0x800 is the assumed board's rest value."""
        self.panel.board.analog[ANALOG[name]] = value & 0xFFF

    def describe(self) -> dict:
        return {'encoders': {f'enc{i:02d}': {'pins': list(pins), 'polled': i < POLLED_ENCODERS, 'observed': NAMES.get(f'enc{i:02d}')}
                             for i, pins in sorted(self.encoders.items())},
                'buttons': {f'btn{b:02d}': {'input': DIRECT_BUTTONS.get(b) or f'shift-register bit {self.button_bits[b]}',
                                            'observed': NAMES.get(f'btn{b:02d}')}
                            for b in sorted(set(self.button_bits) | set(DIRECT_BUTTONS))},
                'shift_register': {'latch': f'PA{SR_LATCH}', 'clock': f'PA{SR_CLOCK}', 'data': f'PA{SR_DATA}'},
                'pedal_switch': PEDAL_SWITCH, 'analog': {k: list(v) for k, v in ANALOG.items()}, 'label': LABEL}
