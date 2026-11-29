"""Register-level peripheral models. Each model documents its evidence, semantics and limits, and traps on
any register or behaviour it does not implement."""
from .scs import SystemControl
from .eefc import EEFC, BootMemory, FlashWindow, Fixture, ERASED_SIGNATURE
from .pmc import PMC
from .wdt import WDT
from .pio import PIO
from .uart import UART, USART, E70UART
from .afec import AFEC
from .serial_bus import PWM, TWIHS
from .spi import QSPI, SPI, SPICore, SPILink, SPIWithPDC
from .tc import TC
from .xdmac import XDMAC
from .sdram import Matrix, SDRAMC, SDRAMWindow

__all__ = ['SystemControl', 'EEFC', 'BootMemory', 'FlashWindow', 'Fixture', 'ERASED_SIGNATURE', 'PMC', 'WDT', 'PIO', 'UART', 'USART', 'E70UART', 'AFEC', 'PWM', 'QSPI', 'SPI', 'SPICore', 'SPILink', 'SPIWithPDC', 'TWIHS', 'TC', 'XDMAC', 'Matrix', 'SDRAMC', 'SDRAMWindow']
