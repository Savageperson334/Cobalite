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
    def __init__(self, folder, board='assumed', signature=ERASED_SIGNATURE, quantum_us=10.0, spi_links=True):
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
        self.spi_links = []
        if spi_links:
            for port, inst in SPI_LINK_MAP.items():
                self.spi_links.append(SPILink(f'master {port} <-> slave {inst} SPI0', mm.spis[port],
                                              self.m[f'slave {inst}'].spis['SPI0']))
        self.time_us = 0.0
        self.stopped = None

    def run(self, ms: float):
        end = self.time_us + ms * 1000
        while self.time_us < end and self.stopped is None:
            for label, m in self.m.items():
                n = int(CORE_HZ[label.split()[0]] * self.quantum_us / 1e6)
                r = m.run(n)
                if r['trapped']:
                    self.stopped = (label, r)
                    break
            self.time_us += self.quantum_us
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
               'spi_links': [l.describe() for l in self.spi_links]}
        console = self.m['master'].uarts['USART0'].tx
        out['master_console'] = console.decode('latin1')
        return out
