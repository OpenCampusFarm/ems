"""Poll the CoolBot WebSocket independently of EMS automation."""

import asyncio
import logging
import time
from math import isfinite
from threading import Thread
from typing import NamedTuple

log = logging.getLogger(__name__)
POLL_SECONDS = 30
STALE_SECONDS = 60


class CoolBotReading(NamedTuple):
    room_f: float | None
    setpoint_f: float | None
    ts: float | None
    hw_online: bool | None = None
    status_ts: float | None = None
    room_ts: float | None = None


class CoolBotMonitor:
    def __init__(self):
        self._reading = None

    def read(self):
        return self._reading

    def start(self):
        from core.devices.coolbot_client import EMAIL, PASSWORD, CoolBotClient

        if not EMAIL or not PASSWORD:
            log.warning("[CoolBot] Configure SIT_EMAIL and SIT_PASSWORD in core/.env")
            return
        Thread(target=lambda: asyncio.run(self._poll(CoolBotClient)),
               name="coolbot-monitor", daemon=True).start()

    async def _poll(self, client_factory):
        while True:
            client = client_factory()
            try:
                await asyncio.wait_for(client.__aenter__(), timeout=15)
                now = time.time()
                room_f = client.room_temp
                room_ts = None
                if client.hw_online is True and room_f is not None and isfinite(room_f):
                    room_ts = now
                elif self._reading and self._reading.room_ts is not None:
                    # Offline app sync can return cached values with no measurement time.
                    room_f = self._reading.room_f
                    room_ts = self._reading.room_ts
                self._reading = CoolBotReading(
                    room_f, client.set_temp_f, now, hw_online=client.hw_online,
                    status_ts=now, room_ts=room_ts,
                )
            except Exception as error:
                log.warning("[CoolBot] Telemetry read failed: %s", error)
                # The device status arrives before the temperature values.
                if client.hw_online is not None:
                    previous = self._reading or CoolBotReading(None, None, None)
                    self._reading = previous._replace(hw_online=client.hw_online, status_ts=time.time())
            finally:
                await client.__aexit__()
            await asyncio.sleep(POLL_SECONDS)
