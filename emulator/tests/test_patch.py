"""Tests for the H4 patch tool (tools/cobalite_patch.py). Stock-file checks skip when stock/ is empty."""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import cobalite_patch as cp  # noqa: E402
from cobalt_fetch_probe import decode  # noqa: E402

STOCK = ROOT / 'stock'
HAVE_STOCK = (STOCK / cp.pinned('panel')['file']).is_file()


class PatchToolTests(unittest.TestCase):
    def test_encoder_round_trips_a_synthetic_image(self):
        img = bytes([0x00, 0x10, 0x01, 0x20, 0x01, 0x00, 0x41, 0x00]) + bytes(range(256)) * 2 + bytes(120)
        img = img[:640]
        raw = cp.encode('panel', img)
        report, back = decode(raw)
        self.assertEqual(back, img)
        self.assertEqual(report['container_bytes'], len(raw))

    def test_refuses_unpinned_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / cp.pinned('panel')['file']).write_bytes(b'\xf0\x00\x21\x07\x19\x00' + bytes(20))
            with self.assertRaises(cp.PatchError):
                cp.apply('oled-incorrect-firmware', tmp)
            with self.assertRaises(cp.PatchError):
                cp.apply('no-such-patch', tmp)

    def test_patches_keep_length_and_terminator(self):
        for name, p in cp.PATCHES.items():
            for e in p['edits']:
                self.assertEqual(len(e['original']), len(e['replacement']), name)
                self.assertTrue(e['replacement'].endswith(b'\x00'), name)

    @unittest.skipUnless(HAVE_STOCK, 'stock panel file not present')
    def test_stock_round_trip_and_patch(self):
        entry, raw, image = cp.load_stock(STOCK, 'panel')          # includes the byte-exact re-encode check
        m = cp.apply('oled-incorrect-firmware', STOCK)
        out = (cp.OUT / m['images'][0]['file']).read_bytes()
        _, patched = decode(out)
        diff = [i for i, (a, b) in enumerate(zip(image, patched)) if a != b]
        self.assertEqual(len(diff), m['bytes_changed'])
        self.assertTrue(all(0x445864 - 0x410000 <= i < 0x445864 - 0x410000 + 19 for i in diff))
        self.assertFalse(m['flashed'])


if __name__ == '__main__':
    unittest.main()
