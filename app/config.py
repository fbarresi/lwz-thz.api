"""Runtime settings, read from environment variables.

Connection (one of the two is required to talk to a device):
    THZ_PORT   serial device, e.g. /dev/ttyUSB1 or COM3
    THZ_TCP    ser2net endpoint as host:port
    THZ_BAUD   baudrate (default 115200)

Write access (HTTP Basic auth; the defaults are for development only):
    THZ_USERNAME  (default "admin")
    THZ_PASSWORD  (default "admin")

Polling (disabled by default; 0 = off):
    THZ_POLL_INTERVAL  seconds between background refreshes of the status blocks

Development without a device:
    THZ_MOCK   1 = talk to a built-in simulated heat pump instead
"""

from __future__ import annotations

from dataclasses import dataclass
import os


@dataclass(frozen=True, slots=True)
class Settings:
    port: str | None
    tcp: str | None
    baud: int
    username: str
    password: str
    poll_interval: int
    mock: bool = False

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            port=os.environ.get("THZ_PORT") or None,
            tcp=os.environ.get("THZ_TCP") or None,
            baud=int(os.environ.get("THZ_BAUD", "115200")),
            username=os.environ.get("THZ_USERNAME", "admin"),
            password=os.environ.get("THZ_PASSWORD", "admin"),
            poll_interval=int(os.environ.get("THZ_POLL_INTERVAL", "0")),
            mock=os.environ.get("THZ_MOCK", "").lower() in ("1", "true", "yes", "on"),
        )
