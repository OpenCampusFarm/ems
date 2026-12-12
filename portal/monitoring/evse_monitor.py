"""Read charger state and measured current independently of the EMS control loop."""

import time
from threading import Thread
from typing import NamedTuple, Optional

from core.devices.evse_client import (
    STATE_CHARGING, STATE_CONNECTED, STATE_DISABLED, STATE_NOT_CONNECTED, STATE_SLEEPING, get_status,
)

POLL_SECONDS = 15
EVSE_STALE_SECONDS = 45

# OpenEVSE controller state codes returned by the local /status endpoint.
FAULT_STATES = {
    4: "Ventilation required",
    5: "Diode check failed",
    6: "Ground fault (GFCI)",
    7: "No ground",
    8: "Stuck relay",
    9: "GFCI self-test failed",
    10: "Over temperature",
    11: "Over current",
    12: "Pilot error",
    13: "Temperature sensor fault",
    14: "Relay closure fault",
    15: "Proximity pin shorted",
    16: "Proximity resistor missing",
    17: "Controller memory fault",
}
OPERATING_STATES = {
    0: ("Starting", ""),
    STATE_NOT_CONNECTED: ("Ready", "running"),
    STATE_CONNECTED: ("Vehicle connected", "running"),
    STATE_CHARGING: ("Charging", "running"),
    STATE_SLEEPING: ("Sleeping", "running"),
    STATE_DISABLED: ("Disabled", ""),
}


class EVSEReading(NamedTuple):
    current_a: Optional[float]
    ts: float
    state: Optional[int]
    controller_online: bool = True
    power_w: Optional[float] = None


def evse_badge(reading):
    if reading is None:
        return "Offline", "offline"
    if not reading.controller_online:
        return "Controller offline", "offline"
    if reading.state in FAULT_STATES:
        return f"Fault · {FAULT_STATES[reading.state]}", "offline"
    return OPERATING_STATES.get(reading.state, ("Status unavailable", ""))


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
            if status is None:
                self._reading = None
            else:
                state = status["state"]
                controller_online = status["controller_online"]
                self._reading = EVSEReading(
                    status["current_a"] if controller_online else None,
                    time.time(),
                    state if type(state) is int else None,
                    controller_online,
                    power_w=status["reported_power_w"] if controller_online else None,
                )
            time.sleep(POLL_SECONDS)
