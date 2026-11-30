# The update path: what the vendor updater sends and expects

Status: **static analysis only**. Nothing was flashed, no MIDI port or device was opened, and the installer was never run: its bytes were unpacked and read. Reproduce the unpacking and the first table below with `python tools/modalapp_static.py "CobaltStock/MODALapp V3.0 Setup.exe"`.

Why this matters: H4 produces patched firmware files. Before anyone ever considers loading one, we need to know what stands between a file and the flash. The device-side half of that is the bootloader at 0x400000 to 0x40FFFF, which is not in any update file and which we do not have. The other half is the vendor's updater, which we do have.

## Source

| Item | Value |
| --- | --- |
| Installer | `MODALapp V3.0 Setup.exe`, 16,743,488 bytes, SHA-256 `1062b6ed…9c72d4` |
| Packaging | Inno Setup 6.3.0, one LZMA chunk, one file |
| Program | `MODALapp.exe`, 35,193,152 bytes, 64-bit Windows, built with JUCE; SHA-256 `ecf03fe2…46da99` |
| Check | the unpacked file matches the SHA-1 the installer stores for it (`f09dcb3c…bd8bd2`) |

Addresses below are RVAs in that program. The updater is a class family: `MMK_Updater` (base), with `MMK_Cobalt_8_Updater` for the Cobalt8 line (vtable at 0x1169DE0).

## How an update runs

1. **The user starts the bootloader by hand.** The updater's instruction for this model reads: turn the unit on while holding Shift and Init; if the screen shows "Update | Factory Reset", press and hold the page/param dial. There is no sign in the Cobalt8 updater of a message that reboots a running synth into its bootloader. (For the Cobalt5S the buttons are Shift and Mod.)
2. **The app fetches three files** from its update server, folder `/Cobalt_8/`: `Cobalt8_panel_<version>.syx`, `Cobalt8_master_<version>.syx`, `Cobalt8_slave_<version>.syx`, plus a `VERSION` file. A `--localupdate` command-line switch exists; what it changes was not traced.
3. **The app announces itself** with the SysEx `F0 00 21 07 <model> 01 04 01 F7` (0xD9DBCA) and waits. The model byte comes from the device's identity as the app holds it; the firmware files for this line use 0x19.
4. **The device drives the rest.** The app reacts to what arrives (handler at 0xD9FA40):

| From the device | Meaning to the app | App's reaction |
| --- | --- | --- |
| control change 127 = 0x76 | handshake | replies control change 127 = 0x78 on channel 1 |
| SysEx `F0 00 21 07 <model> 7C <index> F7` | "send me file `<index>`" (0xDD55D0 returns byte 6) | streams that file as it is, throttled |
| control change 127 = 0x78 | "installing" (the app shows "Installing firmware N of M") | waits, with a per-file timeout |
| control change 127 = 0x77 | "ready for the next request"; when no file is left the update is finished | waits for the next 0x7C, or finishes |
| control change 127 = 0x7A | "error, I will ask again" | waits for a repeated 0x7C |
| SysEx `F0 00 21 07 <model> 7D <code> <state> <chip> F7` | error report | shows it; retries the whole update up to four times |

The index order is not spelled out in the code that was read. The files are listed panel, master, slave, and the files themselves carry role bytes 0, 1, 2, so that order is the likely one.

Timeouts for this model (set in 0xDA0E00 from three per-model functions): 15 s for a reboot (0xDD4580), 1 s for a request that should have come (0xDD45C0), and for installing a file 12 s, 12 s, 50 s by index (0xDD5980). The long third slot fits the slave image, which has to reach two processors.

## The bootloader's error codes

Decoded from the jump table of the function that turns a code into text (0xD9D7E0):

| Code | Text |
| --- | --- |
| 0 | Voice error |
| 1 | Bad firmware |
| 2 | Incorrect sub model |
| 3 | Received incomplete firmware packet |
| 4 | Received out of order firmware packet |
| 5 | Received corrupted firmware packet |
| 6 | Flash write failure |
| 7 | Flash erase failure |
| 8 | Received firmware packet with incorrect length |
| 9 | Bootloader timed out - 1 |
| 10 | Missed firmware start packet |
| 11 | Bootloader timed out - 2 |
| 255 | Update failed after multiple attempts (the app's own) |

The table is shared by all models, so not every code has to exist in the Cobalt8 bootloader.

## What a firmware file carries

From `tools/cobalt_fetch_probe.py` (already in the repository), checked again against the three 2.1 files:

- start packet `F0 00 21 07 19 00 <role> 7F <count low 7 bits> <count high 7 bits> F7`
- `count` data packets of 167 bytes: role, 0x00, a 14-bit packet number, 128 payload bytes packed 7-in-8, and a 16-bit sum of those 128 bytes
- end packet `F0 00 21 07 19 00 <role> 7E F7`

That is all. There is no whole-image checksum, signature, length or version field in the container. Inside the images, the reserved vector slots are zero, the tail is zero padding, and none of CRC-32, CRC-16, byte sum or word sum of the image appears anywhere in it.

## What this says about the bootloader's checks

Matching the error codes to what is in the files:

| Check | Evidence | Can a patched file pass it? |
| --- | --- | --- |
| Start packet seen first (code 10) | container | yes, the container is rebuilt the same way |
| Packet length (code 8), completeness (code 3) | container | yes |
| Packet order (code 4) | 14-bit packet number | yes |
| Packet content (code 5) | 16-bit sum per packet | yes, `tools/cobalite_patch.py` recomputes it |
| "Bad firmware" (code 1) | **unknown**: nothing in the file or the updater says what is tested | **unknown** |
| "Incorrect sub model" (code 2) | **unknown**: the files have no sub-model field; the model byte 0x19 is in every packet | **unknown** |
| Flash erase and write (codes 6, 7) | device side | not a property of the file |

So the transport checks are fully understood and a patched file satisfies them by construction. Two checks are not understood, and both live in the bootloader. The absence of any checksum or signature in the files means "Bad firmware" cannot be a comparison against a value shipped in the file; it has to be something the bootloader computes from the image alone (a plausible vector table is the usual minimum) or from what the application reports after it starts. That is an inference, not a finding.

One related fact from the emulator: the panel *application* reads the unit's user signature at start-up (model byte 0x19 at 0x0C, sub-model byte at 0x04, see `H3-progress.md`) and stops on an "Incorrect Firmware" screen if it does not fit. So "sub model" is a property of the unit, stored outside the firmware image, and the bootloader's code 2 plausibly compares it with something in the image it was sent. Where in the image is not known.

## Open questions

- What "Bad firmware" and "Incorrect sub model" test. Only the bootloader can answer; it would have to be read out of a unit (the panel's is in SAM4E flash at 0x400000), which is the owner's decision and not something this project does remotely.
- Whether the bootloader stays reachable after a bad application image. The entry is a button combination read at power-on, which suggests the bootloader runs first and decides; if so a bad image is recoverable by repeating the update. This is the single most important fact to confirm before any flashing, and it is not confirmed.
- How the panel's bootloader passes the master and slave images on. The error report has a `chip` byte and code 0 is "Voice error", so the panel relays and the other processors report back; the link used is unknown.
- The request index to file mapping, and the purpose of two more SysEx messages the app builds: `F0 00 21 07 <model> 7F F7` (0xDD49EB) and `F0 00 21 07 <model> 7E F7` (0xDB007F).

The flashing rule is unchanged: nothing gets flashed. This note narrows what would have to be known first.
