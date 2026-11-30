"""I2C devices that a board profile may place on a TWIHS bus. Each one is a labelled board assumption: the
MCU datasheets say nothing about what is on the bus.

SGTL5000 (NXP stereo codec), assumption CODEC_SGTL5000, master TWIHS0 address 0x0A.
  Evidence that this is the part: the master firmware's routine at 0x411174 writes, in order, LINREG_CTRL
  (0x0026), REF_CTRL (0x0028), LINE_OUT_CTRL (0x002C), SHORT_CTRL (0x003C), ANA_CTRL (0x0024), PLL_CTRL
  (0x0032), ANA_POWER (0x0030), DIG_POWER (0x0002), LINE_OUT_VOL (0x002E), CLK_TOP_CTRL (0x0034, read-modify-
  write), CLK_CTRL (0x0004), I2S_CTRL (0x0006), PAD_STRENGTH (0x0014), SSS_CTRL (0x000A), ADCDAC_CTRL (0x000E),
  DAC_VOL (0x0010), ANA_HP_CTRL (0x0022), ANA_ADC_CTRL (0x0020), MIC_CTRL (0x002A) and ANA_CTRL again, with
  16-bit addresses and 16-bit values to device 0x0A (the SGTL5000's I2C address with CTRL_ADR0_CS low). Its
  write routine (0x411050) keeps a copy of CHIP_ANA_CTRL, and it first polls CHIP_ID until it reads non-zero.
  The sequence and the CHIP_ANA_CTRL copy follow the open-source Teensy Audio Library SGTL5000 driver.
  Register map, bit fields and reset values: NXP SGTL5000 data sheet via the Linux ASoC driver
  (sound/soc/codecs/sgtl5000.[ch]: sgtl5000_reg_defaults, PARTID 0xA0, ANA_POWER default 0x7060,
  CLK_CTRL default 0x0008).
Behaviour modelled: a 16-bit register pointer set by the first two bytes of each write; 16-bit values MSB
first with auto-increment by 2; reads return the register at the pointer, MSB first. CHIP_ID reads 0xA011:
PARTID 0xA0 is documented, revision 0x11 is an assumption (the firmware only tests for non-zero). ANA_STATUS
reports PLL_LOCKED (0x0010) while ANA_POWER has PLL_POWERUP (0x0400) and VCOAMP_POWERUP (0x0100) set; no
short-circuit flags. A read of a register with no sourced reset value that the firmware has not written stops
the run. The device's audio clocks (from CLK_CTRL, PLL_CTRL, CLK_TOP_CTRL, I2S_CTRL and the master clock on
its SYS_MCLK pin) are reported by clocks(); whether they reach the MCU is a separate assumption.
"""
from __future__ import annotations

from ..bus import Trap

CHIP_ID, ANA_STATUS, ANA_POWER = 0x0000, 0x0036, 0x0030

SGTL5000_NAMES = {
    0x0000: 'CHIP_ID', 0x0002: 'CHIP_DIG_POWER', 0x0004: 'CHIP_CLK_CTRL', 0x0006: 'CHIP_I2S_CTRL',
    0x000A: 'CHIP_SSS_CTRL', 0x000E: 'CHIP_ADCDAC_CTRL', 0x0010: 'CHIP_DAC_VOL', 0x0014: 'CHIP_PAD_STRENGTH',
    0x0020: 'CHIP_ANA_ADC_CTRL', 0x0022: 'CHIP_ANA_HP_CTRL', 0x0024: 'CHIP_ANA_CTRL', 0x0026: 'CHIP_LINREG_CTRL',
    0x0028: 'CHIP_REF_CTRL', 0x002A: 'CHIP_MIC_CTRL', 0x002C: 'CHIP_LINE_OUT_CTRL', 0x002E: 'CHIP_LINE_OUT_VOL',
    0x0030: 'CHIP_ANA_POWER', 0x0032: 'CHIP_PLL_CTRL', 0x0034: 'CHIP_CLK_TOP_CTRL', 0x0036: 'CHIP_ANA_STATUS',
    0x003A: 'CHIP_ANA_TEST2', 0x003C: 'CHIP_SHORT_CTRL',
    0x0100: 'DAP_CTRL', 0x0102: 'DAP_PEQ', 0x0104: 'DAP_BASS_ENHANCE', 0x0106: 'DAP_BASS_ENHANCE_CTRL',
    0x0108: 'DAP_AUDIO_EQ', 0x010A: 'DAP_SGTL_SURROUND', 0x0116: 'DAP_EQ_BASS_BAND0', 0x0118: 'DAP_EQ_BASS_BAND1',
    0x011A: 'DAP_EQ_BASS_BAND2', 0x011C: 'DAP_EQ_BASS_BAND3', 0x011E: 'DAP_EQ_BASS_BAND4', 0x0120: 'DAP_MAIN_CHAN',
    0x0122: 'DAP_MIX_CHAN', 0x0124: 'DAP_AVC_CTRL', 0x0126: 'DAP_AVC_THRESHOLD', 0x0128: 'DAP_AVC_ATTACK',
    0x012A: 'DAP_AVC_DECAY',
}
# Power-on values (Linux sgtl5000_reg_defaults, v5.x; ANA_POWER from SGTL5000_ANA_POWER_DEFAULT).
SGTL5000_RESET = {
    0x0002: 0x0000, 0x0004: 0x0008, 0x0006: 0x0010, 0x000A: 0x0010, 0x000E: 0x020C, 0x0010: 0x3C3C,
    0x0014: 0x015F, 0x0020: 0x0000, 0x0022: 0x1818, 0x0024: 0x0111, 0x0028: 0x0000, 0x002A: 0x0000,
    0x002C: 0x0000, 0x002E: 0x0404, 0x0030: 0x7060, 0x0032: 0x5000, 0x0034: 0x0000, 0x003A: 0x0000,
    0x003C: 0x0000, 0x0100: 0x0000, 0x0102: 0x0000, 0x0104: 0x0040, 0x0106: 0x051F, 0x0108: 0x0000,
    0x010A: 0x0040, 0x0116: 0x002F, 0x0118: 0x002F, 0x011A: 0x002F, 0x011C: 0x002F, 0x011E: 0x002F,
    0x0120: 0x8000, 0x0122: 0x0000, 0x0124: 0x0510, 0x0126: 0x1473, 0x0128: 0x0028, 0x012A: 0x0050,
}


class SGTL5000:
    ASSUMPTION = 'CODEC_SGTL5000'

    def __init__(self, machine, mclk_source=None):
        self.machine = machine
        self.reg = dict(SGTL5000_RESET)
        self.ptr = 0
        self._phase = []           # bytes of the current write phase
        self._read_lsb = None
        self.log = []              # (op, register name, value)
        self.mclk_source = mclk_source   # callable returning SYS_MCLK in Hz, or None

    # I2C bus side -------------------------------------------------------------------------------------
    def start(self, read, address=0x0A):
        self._phase, self._read_lsb = [], None

    def write_byte(self, b):
        self._phase.append(b & 0xFF)
        if len(self._phase) == 2:
            self.ptr = self._phase[0] << 8 | self._phase[1]
        elif len(self._phase) >= 4 and len(self._phase) % 2 == 0:
            value = self._phase[-2] << 8 | self._phase[-1]
            self._store(self.ptr, value)
            self.ptr = (self.ptr + 2) & 0xFFFF

    def read_byte(self):
        if self._read_lsb is not None:
            b, self._read_lsb = self._read_lsb, None
            self.ptr = (self.ptr + 2) & 0xFFFF
            return b
        v = self._load(self.ptr)
        self._read_lsb = v & 0xFF
        return v >> 8

    def stop(self):
        self._phase, self._read_lsb = [], None

    # Registers ----------------------------------------------------------------------------------------
    def _name(self, r):
        return SGTL5000_NAMES.get(r, f'{r:#06x}')

    def _store(self, r, v):
        if len(self.log) < 512:
            self.log.append(('write', self._name(r), f'{v:#06x}'))
        if r in (CHIP_ID, ANA_STATUS):
            return                         # read-only
        self.reg[r] = v

    def _load(self, r):
        board = getattr(self.machine, 'board', None)
        if board is not None:
            board.used[self.ASSUMPTION] += 1
        if r == CHIP_ID:
            v = 0xA011
        elif r == ANA_STATUS:
            p = self.reg[ANA_POWER]
            v = 0x0010 if p & 0x0400 and p & 0x0100 else 0
        elif r in self.reg:
            v = self.reg[r]
        else:
            raise Trap(f'SGTL5000 read of {self._name(r)}: no documented reset value and not yet written',
                       self.machine.bus.pc if self.machine else None)
        if len(self.log) < 512:
            self.log.append(('read', self._name(r), f'{v:#06x}'))
        return v

    # Audio clocks ------------------------------------------------------------------------------------
    def clocks(self):
        """Sample rate and I2S clocks implied by the registers. None where an input is unknown."""
        clk, i2s, pll, top = self.reg[0x0004], self.reg[0x0006], self.reg[0x0032], self.reg[0x0034]
        fs = {0: 32000, 1: 44100, 2: 48000, 3: 96000}[(clk >> 2) & 3] / {0: 1, 1: 2, 2: 4, 3: 6}[(clk >> 4) & 3]
        mclk = self.mclk_source() if self.mclk_source else None
        out = {'sys_fs_hz': fs, 'mclk_mode': ['256Fs', '384Fs', '512Fs', 'PLL'][clk & 3],
               'i2s_master': bool(i2s & 0x80), 'sclk_per_frame': 32 if i2s & 0x100 else 64,
               'data_bits': {0: 32, 1: 24, 2: 20, 3: 16}[(i2s >> 4) & 3],
               'i2s_mode': ['I2S/left-justified', 'right-justified', 'PCM A/B', 'reserved'][(i2s >> 2) & 3],
               'sys_mclk_hz': mclk}
        if clk & 3 == 3 and mclk:
            fin = mclk / (2 if top & 0x0008 else 1)
            vco = fin * ((pll >> 11) + (pll & 0x7FF) / 2048)
            # The PLL output is 4096 x 48 kHz (196.608 MHz) or 4096 x 44.1 kHz (180.6336 MHz); the codec's
            # actual frame rate is the PLL output / 4096 scaled like SYS_FS (data sheet "PLL" section).
            base = vco / 4096
            out.update(pll_input_hz=fin, pll_output_hz=vco, fs_actual_hz=base * fs / (48000 if fs % 8000 == 0 else 44100))
        elif mclk:
            out['fs_actual_hz'] = mclk / {0: 256, 1: 384, 2: 512}[clk & 3]
        if out.get('fs_actual_hz'):
            out['sclk_hz'] = out['fs_actual_hz'] * out['sclk_per_frame']
        return out

    def describe(self):
        return {'device': 'SGTL5000 (assumed)', 'assumption': self.ASSUMPTION,
                'registers': {self._name(r): f'{v:#06x}' for r, v in sorted(self.reg.items())},
                'accesses': len(self.log), 'first_accesses': self.log[:40], 'clocks': self.clocks()}


class EEPROM24M01:
    """1-Mbit I2C serial EEPROM, 24CM01 type, assumption EEPROM_BLANK (master TWIHS0 addresses 0x50 and 0x51).

    Evidence: the master's EEPROM routines (0x413234 read, 0x41328C/0x4132D4 write) address device
    0x50 | address bit 16 with a two-byte internal address, i.e. a 128 KiB part with A16 in the device address
    (Microchip 24CM01 / AT24CM01 data sheets: 256-byte pages, page writes wrap within the page, sequential
    reads continue through the whole array and wrap at the end). The firmware reads byte 0x1FFFF at start-up
    and, if it is not 1, prints "UNUSED FLAG FOUND! DOING FACTORY INIT...", erases and writes defaults.
    Assumed: the array starts blank (all 0xFF), as on a newly built board; the real contents are owner data.
    Not modelled: the internal write cycle (up to 5 ms, during which the part does not acknowledge); writes
    complete at STOP.
    """
    ASSUMPTION = 'EEPROM_BLANK'
    SIZE, PAGE = 1 << 17, 256

    def __init__(self, machine):
        self.machine = machine
        self.mem = bytearray(b'\xff' * self.SIZE)
        self.ptr = 0
        self._a16 = 0
        self._phase, self._page = [], []
        self.reads = self.writes = 0
        self.written = set()                # pages written at least once

    def start(self, read, address=0x50):
        self._a16 = address & 1
        if not read:
            self._phase, self._page = [], []

    def write_byte(self, b):
        self._phase.append(b & 0xFF)
        if len(self._phase) == 2:
            self.ptr = self._a16 << 16 | self._phase[0] << 8 | self._phase[1]
            self._page_base = self.ptr
        elif len(self._phase) > 2:
            self._page.append(b & 0xFF)

    def read_byte(self):
        board = getattr(self.machine, 'board', None)
        if board is not None:
            board.used[self.ASSUMPTION] += 1
        v = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) % self.SIZE
        self.reads += 1
        return v

    def stop(self):
        if self._page:
            base = self._page_base
            page = base & ~(self.PAGE - 1)
            for i, b in enumerate(self._page[-self.PAGE:]):
                self.mem[page | ((base + i) & (self.PAGE - 1))] = b
            self.writes += len(self._page)
            self.written.add(page)
        self._phase, self._page = [], []

    def describe(self):
        return {'device': '24CM01-type EEPROM (assumed blank)', 'assumption': self.ASSUMPTION,
                'bytes_read': self.reads, 'bytes_written': self.writes, 'pages_written': len(self.written),
                'flag_0x1ffff': self.mem[0x1FFFF]}
