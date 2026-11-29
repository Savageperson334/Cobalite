"""Panel OLED reconstruction from the firmware's own SPI traffic.

Evidence (Cobalt 2.1 panel, this emulator): all display traffic goes to SPI chip select 0. The panel sends
one full frame while PD0 is low, raises PD0, sends another frame and then the initialisation sequence, so PD0
behaves as the display's active-low reset (an inference); traffic sent while it is low is ignored, as a
held-in-reset controller would. PD31 separates 3-byte page-address commands (low) from 128-byte pixel rows (high), so PD31 is the
data/command select. The initialisation sequence (AE, D5 A0, 40, 20 02, A1, C8, DA 12, 81 6F, D9 D3, DB 20,
2E, A4, A6, AF, 81 FF) is the SSD1306 command set without the charge-pump command 8D, consistent with an
SSD1309-class 128x64 monochrome controller. The exact part is not identified.

Decoding: page addressing (B0-B7 page, 00-0F / 10-1F column nibbles), data bytes are 8 vertical pixels,
LSB at the top, column auto-increment. Segment remap (A0/A1) and COM scan direction (C0/C8) are applied as
programmed. Display on/off, inverse (A6/A7) and contrast are tracked. Scrolling, other addressing modes and
start-line offsets other than 0 are not decoded; they are reported if seen. Pixels are only ever produced
from bytes the firmware sent; if nothing was sent the screen is blank.
"""
from __future__ import annotations

import struct
import zlib

WIDTH, HEIGHT, PAGES = 128, 64, 8
ARG_BYTES = {0x81: 1, 0xD5: 1, 0xD9: 1, 0xDA: 1, 0xDB: 1, 0x20: 1, 0xA8: 1, 0xD3: 1, 0x8D: 1, 0x21: 2, 0x22: 2}


class OLED:
    def __init__(self, dc_pin=('D', 31), reset_pin=('D', 0)):
        self.dc_pin, self.reset_pin = dc_pin, reset_pin
        self.ram = [bytearray(WIDTH) for _ in range(PAGES)]
        self.page = self.col = 0
        self.seg_remap = self.com_reverse = False
        self.on = False
        self.inverse = False
        self.contrast = None
        self.frames = []          # snapshots taken after each page-7 row completes
        self.commands = []        # decoded command bytes (first 200)
        self.unsupported = set()
        self._pending = []        # command waiting for argument bytes
        self.ignored_in_reset = 0

    @staticmethod
    def _bit(latches, pin):
        port, n = pin
        return latches['ABCDE'.index(port)] >> n & 1

    def feed(self, frames):
        """frames: iterable of (chip_select, value, latches) from the SPI model."""
        for cs, value, latches in frames:
            if cs != 0:
                continue
            if not self._bit(latches, self.reset_pin):
                self.ignored_in_reset += 1
                continue
            if self._bit(latches, self.dc_pin):
                self._data(value & 0xFF)
            else:
                self._command(value & 0xFF)
        return self

    def _command(self, c):
        if len(self.commands) < 200:
            self.commands.append(c)
        if self._pending:
            self._pending[1] -= 1
            if self._pending[0] == 0x81:
                self.contrast = c
            if self._pending[0] == 0x20 and c != 0x02:
                self.unsupported.add(f'addressing mode {c:#04x}')
            if self._pending[1] == 0:
                self._pending = []
            return
        if c in ARG_BYTES:
            self._pending = [c, ARG_BYTES[c]]
        elif 0xB0 <= c <= 0xB7:
            self.page = c & 7
        elif c <= 0x0F:
            self.col = (self.col & 0xF0) | c
        elif 0x10 <= c <= 0x1F:
            self.col = (self.col & 0x0F) | ((c & 0xF) << 4)
        elif c in (0xA0, 0xA1):
            self.seg_remap = c == 0xA1
        elif c in (0xC0, 0xC8):
            self.com_reverse = c == 0xC8
        elif c in (0xAE, 0xAF):
            self.on = c == 0xAF
        elif c in (0xA6, 0xA7):
            self.inverse = c == 0xA7
        elif c in (0xA4, 0x2E):
            pass
        elif 0x40 <= c <= 0x7F:
            if c != 0x40:
                self.unsupported.add(f'start line {c - 0x40}')
        else:
            self.unsupported.add(f'command {c:#04x}')

    def _data(self, v):
        if self.col < WIDTH:
            self.ram[self.page][self.col] = v
        self.col += 1
        if self.page == PAGES - 1 and self.col == WIDTH:
            self.frames.append(self.pixels())

    def pixels(self):
        """Visible image as rows of 0/1, after segment remap and COM direction."""
        img = [[0] * WIDTH for _ in range(HEIGHT)]
        if not self.on:
            return img
        for p in range(PAGES):
            for x in range(WIDTH):
                v = self.ram[p][x]
                for b in range(8):
                    if v >> b & 1:
                        X = WIDTH - 1 - x if self.seg_remap else x
                        y = p * 8 + b
                        Y = HEIGHT - 1 - y if self.com_reverse else y
                        img[Y][X] = 1
        if self.inverse:
            img = [[1 - px for px in row] for row in img]
        return img

    def distinct_frames(self):
        out = []
        for i, f in enumerate(self.frames):
            if not out or f != out[-1][1]:
                out.append((i, f))
        return out

    def describe(self):
        return {'controller': 'SSD1306-family (SSD1309-class) 128x64, page addressing', 'display_on': self.on,
                'contrast': self.contrast, 'segment_remap': self.seg_remap, 'com_reverse': self.com_reverse,
                'frames_completed': len(self.frames), 'distinct_frames': len(self.distinct_frames()),
                'bytes_ignored_in_reset': self.ignored_in_reset, 'unsupported_seen': sorted(self.unsupported),
                'init_commands': ' '.join(f'{c:02x}' for c in self.commands[:40])}


def png(pixels, scale=4, border=4) -> bytes:
    """Greyscale PNG of a 0/1 image (no third-party dependency)."""
    h, w = len(pixels), len(pixels[0])
    W, H = w * scale + 2 * border, h * scale + 2 * border
    rows = []
    for Y in range(H):
        y = (Y - border) // scale
        row = bytearray([0])
        for X in range(W):
            x = (X - border) // scale
            inside = 0 <= y < h and 0 <= x < w and border <= X < W - border and border <= Y < H - border
            row.append((235 if pixels[y][x] else 0) if inside else 40)
        rows.append(bytes(row))
    raw = zlib.compress(b''.join(rows), 9)

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', W, H, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', raw) + chunk(b'IEND', b''))


def ascii_art(pixels, on='#', off='.'):
    return '\n'.join(''.join(on if p else off for p in row) for row in pixels)
