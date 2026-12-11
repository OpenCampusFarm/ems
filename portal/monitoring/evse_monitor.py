"""Read measured charger current independently of the EMS control loop."""

import time
from threading import Thread
from typing import NamedTuple, Optional

from core.devices.evse_client import get_status

POLL_SECONDS = 15
EVSE_STALE_SECONDS = 45


class EVSEReading(NamedTuple):
    current_a: float
    ts: float


class EVSEMonitor:
    def __init__(self):
        self._reading: Optional[EVSEReading] = None

    def read(self):
        return self._reading

    def start(self):
        Thread(target=self._poll, name="evse-monitor", daemon=True).start()

    def _poll(self):
        while True:
            status = get_status(timeout=3)
            current = status.get("current_a") if status is not None else None
            self._reading = EVSEReading(current, time.time()) if current is not None else None
            time.sleep(POLL_SECONDS)
