"""AriaLinux package - terminal (TUI/CLI) wrapper for aria2 with LAN chunked transfers.

Wire-compatible with AriaWin and AriaDroid:
- HTTP/1.1 range + chunk-upload server on port 53318
- UDP LAN discovery on port 53319
- ``ariashare://pair?...`` QR pairing URIs (protocol version 1)
"""

__version__ = "1.0.0"
PROTOCOL_VERSION = 1
PLATFORM = "linux"
DEFAULT_HTTP_PORT = 53318
DEFAULT_DISCOVERY_PORT = 53319
DEFAULT_RPC_PORT = 6800
