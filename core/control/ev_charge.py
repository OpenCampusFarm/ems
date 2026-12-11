"""Pure current selection and OpenEVSE claim construction; no I/O or .env.

The binary and staged rules are integrated from Charlotte commit 9ce3af9.
These policy values are not verification of the installed circuit rating.
"""

from __future__ import annotations

import math

EV_CHARGER_VOLTS = 240
EV_BINARY_AMPS = 12
EV_STAGED_AMPS = (6, 12, 18, 24, 30, 36, 42, 48)
MIN_CURRENT_AMPS = 6


def excess_pv_watts(pv_w, load_w, ev_w):
    return pv_w - max(load_w - ev_w, 0.0)


def solar_current_limit(pv_w: float | None, surplus_w: float | None, voltage_v: float | None) -> int:
    """Limit charging to below PV production and within the estimated surplus."""
    if pv_w is None or not math.isfinite(pv_w) or surplus_w is None or not math.isfinite(surplus_w):
        return 0
    volts = max(EV_CHARGER_VOLTS, voltage_v) if voltage_v is not None else EV_CHARGER_VOLTS
    return next((amps for amps in range(EV_STAGED_AMPS[-1], MIN_CURRENT_AMPS - 1, -1)
                 if amps * volts < pv_w and amps * volts <= surplus_w), 0)


def choose_ev_amps(excess_w: float, mode: str = "staged") -> int:
    if mode not in ("binary", "staged"):
        raise ValueError("mode must be binary or staged")
    if (
        isinstance(excess_w, bool)
        or not isinstance(excess_w, (int, float))
        or not math.isfinite(excess_w)
    ):
        raise ValueError("excess power must be finite")
    levels = (EV_BINARY_AMPS,) if mode == "binary" else EV_STAGED_AMPS
    return max((amps for amps in levels if amps * EV_CHARGER_VOLTS <= excess_w), default=0)


def claim_body(enabled, amps=None):
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a boolean")
    if (
        enabled
        and amps is not None
        and (
            isinstance(amps, bool)
            or not isinstance(amps, int)
            or amps < MIN_CURRENT_AMPS
        )
    ):
        raise ValueError(
            "charging current must be integer amps >= 6; use disabled to stop"
        )
    result = {"state": "active" if enabled else "disabled", "auto_release": True}
    if enabled and amps is not None:
        result["charge_current"] = amps
    return result
