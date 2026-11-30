# H4: first stock-firmware patch (panel OLED text)

Against [the H3/H4 plan](../docs/CLAUDE_EMULATOR_PLAN.md). The tool is `tools/cobalite_patch.py`. It never opens MIDI, never contacts a device and never writes flash. It reads the owner's stock file and writes a new file to the ignored `cobalt_work/h4/` folder. No firmware bytes, patched files or rendered screens are in this repository.

## What the tool guarantees

| Check | How |
|---|---|
| Version gate | The input container must match the pinned 2.1 SHA-256 in `research/cobalt8-2.1-startup.json`, and the decoded image must match its pinned SHA-256. Any other file is refused. |
| Original bytes | Every edit names an address, the exact original bytes and the replacement. A mismatch is refused. |
| Same layout | Replacements keep the length and keep the string's NUL terminator. Code is not touched. |
| Container format | The encoder (167-byte SysEx frames: 7-bit groups, a 16-bit nibble checksum per 128-byte packet, start and end frames) is checked first by re-encoding the unmodified stock image and comparing it byte for byte with the input file. The patched container is then decoded again and compared with the patched image. |
| Output | A `.syx` file plus a JSON manifest (base hashes, edits, output hashes, `"flashed": false`, a warning) in `cobalt_work/h4/`. The emulator only loads the patched file through that manifest. |

## Patches

| Name | Edit | Where it shows |
|---|---|---|
| `oled-version-banner` | `"COBALT8 %d.%0d"` → `"Cobalite %d.%d"` at 0x446780 (12 bytes). There is one reference, from the literal pool at 0x41E01C. The same two integer conversions are kept (`%0d` with no width prints like `%d`). | Not on either screen the emulator reaches so far (erased signature, or the synthetic signature with the master link not yet complete). The verify run confirms it changes nothing else. It becomes visible once the panel gets further through start-up. |
| `oled-incorrect-firmware` | `"Incorrect Firmware"` → `"Wrong product ID"` at 0x445864 (16 characters, padded with NULs to the same 19 bytes). | The erased-signature error screen. It is the quickest to check visually. |

## Verification in the emulator

`python tools/cobalite_patch.py verify <patch>` runs the stock and patched panel images side by side (12 M instructions each) with an erased signature and with the synthetic Cobalt8M signature. It compares:

- the stop reason and instruction count;
- the OLED command bytes (data/command line low);
- every UART's output, the final PIO output latches and the interrupt counts;
- each distinct display frame, pixel by pixel, reporting the bounding box of any difference.

Results for `oled-incorrect-firmware`:

| Signature | Frames | Differences | Everything else |
|---|---|---|---|
| erased | 2 | Frame 2 only: rows 21–30, columns 22–106 (the text line; the firmware centres the shorter string itself) | identical |
| synthetic Cobalt8M | 2 | none (the string is not drawn) | identical |

For `oled-version-banner`, both signatures give no pixel differences and identical behaviour. The banner is not drawn on these paths.

## Unknown, and why nothing is flashed

- **Bootloader checks.** The panel bootloader (0x400000–0x40FFFF) is not in the update file. Whether it verifies anything beyond the per-packet checksums, such as a whole-image CRC, a length or a signature, is unknown. If it does, a patched file would be rejected or, worse, partly written.
- **Updater behaviour.** How MODALapp sends the file (pacing, acknowledgements, recovery after an interrupted update) has not been examined.
- **Display font.** Text is drawn with Modal's own font. The verify renders show that every character used has a glyph (the font covers printable ASCII).

Until the bootloader's checks are known, a patched file is for the emulator only.

## Before anything is ever flashed

`research/update-protocol.md` records what the vendor updater sends and which errors the bootloader can report. A patched file passes every transport check by construction; two bootloader checks ("Bad firmware", "Incorrect sub model") are not understood, and whether the bootloader survives a bad application image is not confirmed. Nothing is flashed.
