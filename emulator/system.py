"""Several processors on one virtual clock, joined by serial links.

The Cobalt has a panel processor (SAM4E), a master and two slaves (SAM E70 family). Each runs its own stock
image in its own Machine. The system advances all of them in fixed quanta of virtual time, converting time to
instructions with each core's clock as the firmware configures it (120 MHz panel, 300 MHz master/slaves,
from a 12 MHz crystal, inferred), and after every quantum moves the bytes each serial port has sent to the
port it is wired to.

Wiring (evidence and assumptions):
  * panel UART1 <-> master UART4: the panel's only other configured serial port besides MIDI runs at
    500,000 baud (CD 15 at 120 MHz) and carries its start-up handshake; master UART4 is its only free port
    near that rate (CD 18 at 150 MHz = 520,833 baud, 4.2 % apart). The pairing is an inference.
  * master UART1 and UART3 <-> each slave's UART4: all three run at 625,000 baud (CD 15 at 150 MHz). Which
    master port reaches which slave is unknown; LINK_SLAVE_MAP assumes UART1 <-> slave A, UART3 <-> slave B.
  * master SPI0 (chip select 0) <-> slave A SPI0 and master QSPI <-> slave B SPI0 (SPI_LINK_MAP). Evidence:
    the master's SPI0 receive handler reports "Slave 0 responded DSP ready" and its QSPI handler "Slave 1";
    each slave configures SPI0 in slave mode and answers 0x5555 with 0xFFF1. Which physical slave sits on
    which master port is unknown; the pairing with slave A/B follows LINK_SLAVE_MAP and is an assumption.
    Frames are exchanged when the master's frame ends; the slave's registers change at once and its CPU
    sees them from its next instruction (it is paused at a boundary while another processor runs).
Timing: every processor's time is its instruction count over its core clock. The System advances each one to
the end of each quantum; SPI and GPIO links first call sync() to bring the receiving processor up to the
sender's current time (possibly from inside the sender's run), so a slave sees a PD10 edge or an SPI frame at
the right moment, not up to a quantum late.
Limits: bytes cross only at quantum boundaries (up to one quantum of extra latency); line timing, baud
mismatch effects, parity/framing errors and receiver overrun are not modelled (the receive queue never
overflows). The run stops when any processor stops.
"""
from __future__ import annotations

from .image import load_folder
from .machine import Machine
from .peripherals import ERASED_SIGNATURE, SPILink

CORE_HZ = {'panel': 120_000_000, 'master': 300_000_000, 'slave': 300_000_000}
LINK_SLAVE_MAP = {'UART1': 'A', 'UART3': 'B'}
SPI_LINK_MAP = {'SPI0': 'A', 'QSPI': 'B'}
# Assumption GPIO_PD10 (assumed board only): master PD10 drives PD10 on both slaves. Evidence: the master's
# XDMAC handler drives its own PD10 (a PIO output) to the opposite level once per audio block (0x42A664), and
# each slave takes an any-edge interrupt on PD10 (handler 0x4111F9) that starts its next SPI0 transmit block.
GPIO_LINKS = [('master', 3, 10, 'slave A', 3, 10), ('master', 3, 10, 'slave B', 3, 10)]


class Link:
    def __init__(self, name, a, b):
        self.name, self.a, self.b = name, a, b      # (machine label, port)
        self.sent = {a[0]: 0, b[0]: 0}
        self.log = []                               # (time_us, from, bytes)

    def pump(self, time_us):
        for (src, port), (dst, peer) in ((self.a, self.b), (self.b, self.a)):
            new = bytes(port.tx[self.sent[src]:])
            if new:
                self.sent[src] = len(port.tx)
                peer.feed(new)
                self.log.append((time_us, src, new))

    def describe(self, limit=12):
        return {'link': self.name, 'transfers': [{'t_us': round(t, 1), 'from': src, 'bytes': data[:48].hex(' '),
                                                  'n': len(data)} for t, src, data in self.log[:limit]],
                'total_bytes': {k: sum(len(d) for _, s, d in self.log if s == k) for k in self.sent}}


class System:
    def __init__(self, folder, board='assumed', signature=ERASED_SIGNATURE, quantum_us=10.0, spi_links=True,
                 gpio_links=None):
        images = load_folder(folder)
        self.quantum_us = quantum_us
        self.m = {'panel': Machine(images['panel'], 'h3', signature, board=board),
                  'master': Machine(images['master'], 'h3', board=board),
                  'slave A': Machine(images['slave'], 'h3', board=board, slave_instance='A'),
                  'slave B': Machine(images['slave'], 'h3', board=board, slave_instance='B')}
        mp, mm = self.m['panel'], self.m['master']
        self.links = [Link('panel UART1 <-> master UART4', ('panel', mp.uarts['UART1']), ('master', mm.uarts['UART4']))]
        for port, inst in LINK_SLAVE_MAP.items():
            s = self.m[f'slave {inst}']
            self.links.append(Link(f'master {port} <-> slave {inst} UART4', ('master', mm.uarts[port]),
                                   (f'slave {inst}', s.uarts['UART4'])))
        self._active = set()          # processors currently inside run() (never synced re-entrantly)
        self.syncs = 0
        self.spi_links = []
        if spi_links:
            for port, inst in SPI_LINK_MAP.items():
                link = SPILink(f'master {port} <-> slave {inst} SPI0', mm.spis[port], self.m[f'slave {inst}'].spis['SPI0'])
                link.before_exchange = (lambda dst=f'slave {inst}': self.sync(dst, self.now_us('master')))
                self.spi_links.append(link)
        self.gpio_links = []
        if gpio_links if gpio_links is not None else board == 'assumed':
            for src, sport, spin, dst, dport, dpin in GPIO_LINKS:
                self._gpio_link(src, sport, spin, dst, dport, dpin)
        self.time_us = 0.0
        self.stopped = None

    def _gpio_link(self, src, sport, spin, dst, dport, dpin):
        out, inp = self.m[src].pio[sport], self.m[dst].pio[dport]
        name = f'{src} P{"ABCDE"[sport]}{spin} -> {dst} P{"ABCDE"[dport]}{dpin} (assumed GPIO_PD10)'
        rec = {'link': name, 'edges': 0, 'first': []}

        def follow(pin, level):
            if pin != spin:
                return
            self.sync(dst, self.now_us(src))          # the slave reaches the moment of the edge first
            inp.set_input(dpin, level)
            self.m[dst].board.used['GPIO_PD10'] += 1
            rec['edges'] += 1
            if len(rec['first']) < 16:
                rec['first'].append({'t_us': round(self.time_us, 1), 'level': level})
        out.output_listeners.append(follow)
        self.gpio_links.append(rec)

    # Non-volatile state ------------------------------------------------------------------------------
    NVM_FORMAT = 'cobalite-nvm-v1'

    def save_nvm(self, folder):
        """Write the master's EEPROM and data-flash contents (what the stock firmware itself stored, e.g. by
        its factory init) to `folder` (keep it under the ignored cobalt_work/: it holds Modal's default patches
        and sequences). Returns the metadata written."""
        import hashlib, json, pathlib
        mm = self.m['master']
        folder = pathlib.Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        meta = {'format': self.NVM_FORMAT, 'produced_by': 'stock master firmware running in the Cobalite emulator',
                'virtual_time_ms': round(self.time_us / 1000, 3),
                'master_image_sha256': hashlib.sha256(mm.image.data).hexdigest(), 'files': {}}
        for name, blob in (('eeprom.bin', getattr(mm, 'eeprom', None)), ('flash_data.bin', getattr(mm, 'flash_data', None))):
            if blob is not None:
                (folder / name).write_bytes(bytes(blob.mem))
                meta['files'][name] = hashlib.sha256(bytes(blob.mem)).hexdigest()
        (folder / 'nvm.json').write_text(json.dumps(meta, indent=2), encoding='utf-8')
        return meta

    def load_nvm(self, folder):
        """Start the master with EEPROM and data-flash contents saved by save_nvm() from the same image
        (assumption NVM_FROM_EMULATION replaces EEPROM_BLANK / FLASH_DATA_BLANK for those contents)."""
        import hashlib, json, pathlib
        mm = self.m['master']
        folder = pathlib.Path(folder)
        meta = json.loads((folder / 'nvm.json').read_text(encoding='utf-8'))
        if meta.get('format') != self.NVM_FORMAT or meta['master_image_sha256'] != hashlib.sha256(mm.image.data).hexdigest():
            raise ValueError(f'{folder}: not saved from this master image')
        for name, blob in (('eeprom.bin', getattr(mm, 'eeprom', None)), ('flash_data.bin', getattr(mm, 'flash_data', None))):
            if blob is None or name not in meta['files']:
                continue
            data = (folder / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != meta['files'][name] or len(data) != len(blob.mem):
                raise ValueError(f'{folder / name}: contents do not match nvm.json')
            blob.mem[:] = data
            blob.ASSUMPTION = 'NVM_FROM_EMULATION'
        mm.board.used['NVM_FROM_EMULATION'] += 1
        return meta

    # Time ------------------------------------------------------------------------------------------
    # Each processor's virtual time is its instruction count / its core clock. The System advances every
    # processor to the end of each quantum in turn; a link that carries something from one processor to
    # another first calls sync() so that the receiver has reached the sender's current time. That keeps
    # cross-processor cause and effect within one instruction instead of one quantum (without it, a slave
    # armed its SPI transmit DMA a quantum after the master had started clocking the block, and lost blocks).
    def now_us(self, label):
        return self.m[label].cpu.count * 1e6 / CORE_HZ[label.split()[0]]

    def _target(self, label, t_us):
        return int(CORE_HZ[label.split()[0]] * t_us / 1e6)

    def _advance(self, label, t_us):
        m = self.m[label]
        n = self._target(label, t_us) - m.cpu.count
        if n <= 0 or self.stopped is not None or label in self._active:
            return
        self._active.add(label)
        try:
            r = m.run(n)
        finally:
            self._active.discard(label)
        if r['trapped'] and self.stopped is None:
            self.stopped = (label, r)

    def sync(self, label, t_us):
        """Bring `label` up to virtual time t_us now (called by links; may run inside another processor)."""
        if label not in self._active:
            self.syncs += 1
            self._advance(label, t_us)

    def run(self, ms: float):
        end = self.time_us + ms * 1000
        while self.time_us < end and self.stopped is None:
            t = self.time_us + self.quantum_us
            for label in self.m:
                self._advance(label, t)
                if self.stopped is not None:
                    break
            self.time_us = t
            for link in self.links:
                link.pump(self.time_us)
        return self.stopped

    def describe(self):
        out = {'virtual_time_ms': round(self.time_us / 1000, 3), 'quantum_us': self.quantum_us,
               'stopped': None if self.stopped is None else {'processor': self.stopped[0], 'reason': self.stopped[1]['reason'],
                                                            'pc': f'{self.stopped[1]["stop_pc"]:#x}'},
               'processors': {k: {'instructions': m.cpu.completed, 'interrupts': m.exceptions.describe()['taken']}
                              for k, m in self.m.items()},
               'links': [l.describe() for l in self.links],
               'spi_links': [l.describe() for l in self.spi_links],
               'gpio_links': self.gpio_links, 'syncs': self.syncs}
        console = self.m['master'].uarts['USART0'].tx
        out['master_console'] = console.decode('latin1')
        return out
