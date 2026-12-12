"""
OpenEVSE charger control over the local HTTP API (mDNS: http://openevse.local).

Charging is controlled with the *EVSE Claim* API (soft control). A claim made
through the HTTP API has priority 500. The charger's LCD and web UI use the
manual override at priority 1000. EMS current changes and explicit Portal
requests clear the override before applying the requested current.

  POST   /claims/<client_id>   {"state": "active" | "disabled", "auto_release": true}
                              Active claims can also specify "charge_current" in amps.
  DELETE /claims/<client_id>   release the claim
"""

from __future__ import annotations

import logging
from math import isfinite
import os
from pathlib import Path
import time

import requests
from dotenv import load_dotenv

from core.control.ev_charge import claim_body

load_dotenv(Path(__file__).parent.parent / ".env")

log = logging.getLogger(__name__)

OPENEVSE_URI = os.environ.get("OPENEVSE_URI", "http://openevse-ae68.local").rstrip("/")
OPENEVSE_USER = os.environ.get("OPENEVSE_USER")
OPENEVSE_PASSWORD = os.environ.get("OPENEVSE_PASSWORD")
# Numeric client id for our claim (the firmware parses it with toInt(); 0 is
# what a non-numeric id like "client" resolves to, so use a non-zero number).
OPENEVSE_CLAIM_ID = int(os.environ.get("OPENEVSE_CLAIM_ID", "20"))
CLAIM_PATH = f"/claims/{OPENEVSE_CLAIM_ID}"

TIMEOUT = 10  # seconds
CLAIM_TIMEOUT = 3  # seconds per HTTP request
CLAIM_ATTEMPTS = 3
CLAIM_RETRY_DELAY = 1  # second

# /status "state" codes
STATE_NOT_CONNECTED = 1
STATE_CONNECTED = 2
STATE_CHARGING = 3
STATE_SLEEPING = 254
STATE_DISABLED = 255


def _request(method: str, path: str, *, timeout=TIMEOUT, **kwargs) -> requests.Response:
    auth = (OPENEVSE_USER, OPENEVSE_PASSWORD) if OPENEVSE_USER else None
    resp = requests.request(
        method, f"{OPENEVSE_URI}{path}", auth=auth, timeout=timeout, **kwargs
    )
    resp.raise_for_status()
    return resp


def _read_claim() -> dict | None:
    try:
        claim = _request("GET", CLAIM_PATH, timeout=CLAIM_TIMEOUT).json()
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 404:
            return None
        raise
    return claim if isinstance(claim, dict) else None


def get_status(*, timeout=TIMEOUT) -> dict | None:
    """Return the charger status, or None if it can't be read."""
    try:
        raw = _request("GET", "/status", timeout=timeout).json()
        state = raw.get("state")
        voltage = raw.get("voltage")
        try:
            milliamps = float(raw["amp"])
        except (KeyError, TypeError, ValueError):
            milliamps = -1.0
        raw_power = raw.get("power")
        watts = float(raw_power or 0)
        reported_power = (
            watts if raw_power not in (None, "") and not isinstance(raw_power, bool)
            and isfinite(watts) and watts >= 0 else None
        )
        status = {
            "state": state,
            "controller_online": all(raw.get(key) not in (0, "0") for key in ("rapi_connected", "evse_connected")),
            "connected": bool(raw.get("vehicle"))
            or state in (STATE_CONNECTED, STATE_CHARGING),
            "charging": state == STATE_CHARGING,
            "current_a": milliamps / 1000 if isfinite(milliamps) and milliamps >= 0 else None,
            "voltage_v": voltage if type(voltage) in (int, float) and isfinite(voltage) and voltage > 0 else None,
            "power_w": watts,
            "reported_power_w": reported_power,
        }
        log.debug(
            "OpenEVSE state=%s connected=%s power=%.0fW",
            state,
            status["connected"],
            status["power_w"],
        )
        return status
    except (requests.ConnectionError, requests.Timeout):
        log.info("OpenEVSE not reachable at %s (not on the farm network?)", OPENEVSE_URI)
        return None
    except Exception as e:
        log.error("Error fetching OpenEVSE status: %s", e)
        return None


def set_charging(enabled: bool, amps: int | None = None) -> dict:
    """Set and confirm the EMS claim, retrying if the charger hasn't stored it."""
    body = claim_body(enabled, amps)
    for attempt in range(1, CLAIM_ATTEMPTS + 1):
        post_error = None
        try:
            _request("POST", CLAIM_PATH, timeout=CLAIM_TIMEOUT, json=body)
        except requests.RequestException as error:
            post_error = error

        # Read the EMS claim even if the HTTP acknowledgment was lost. The
        # pilot can differ when a higher-priority charger limit is in effect.
        try:
            claim = _read_claim()
            if claim is not None and all(claim.get(key) == value for key, value in body.items()):
                return claim
            last_error = post_error or requests.RequestException("OpenEVSE claim readback did not match")
        except requests.RequestException as error:
            last_error = post_error or error

        if attempt < CLAIM_ATTEMPTS:
            log.warning("[EV] Claim not confirmed (attempt %d/%d): %s", attempt, CLAIM_ATTEMPTS, last_error)
            time.sleep(CLAIM_RETRY_DELAY)
    raise last_error


def _read_manual_override() -> dict | None:
    try:
        override = _request("GET", "/override", timeout=CLAIM_TIMEOUT).json()
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 404:
            return None
        raise
    if override is None:
        return None
    if not isinstance(override, dict):
        raise requests.RequestException("Unexpected OpenEVSE manual override response")
    if override.get("state") in (None, "null") and not (override.get("charge_current") or override.get("max_current")):
        return None
    return override


def clear_manual_override(*, preserve_pause: bool = False) -> bool:
    """Release the charger's manual override and verify it is gone."""
    for attempt in range(1, CLAIM_ATTEMPTS + 1):
        try:
            override = _read_manual_override()
            if override is None or (preserve_pause and override.get("state") == "disabled"):
                return False
            try:
                _request("DELETE", "/override", timeout=CLAIM_TIMEOUT)
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code != 404:
                    raise
            if _read_manual_override() is None:
                return True
            last_error = requests.RequestException("OpenEVSE manual override is still active")
        except requests.RequestException as error:
            last_error = error
        if attempt < CLAIM_ATTEMPTS:
            log.warning("[EV] Manual override release not confirmed (attempt %d/%d): %s",
                        attempt, CLAIM_ATTEMPTS, last_error)
            time.sleep(CLAIM_RETRY_DELAY)
    raise last_error


def apply_ems_current(amps: int, *, preserve_pause_if_unchanged: bool = True) -> None:
    """Keep an EMS claim in place while clearing overrides before a change."""
    previous = _read_claim() or {}
    previous_amps = {"disabled": 0, "active": previous.get("charge_current")}.get(previous.get("state"))
    # Releasing an override must not expose the default rate or an older, higher rate.
    if type(previous_amps) is not int or (previous_amps > amps and _read_manual_override() is not None):
        set_charging(False)
    if clear_manual_override(preserve_pause=preserve_pause_if_unchanged and previous_amps == amps):
        log.info("[EV] Cleared OpenEVSE Manual override before requesting %d A", amps)
    set_charging(amps > 0, amps)


def release_claim() -> None:
    """Drop our claim so the charger falls back to its own control logic."""
    _request("DELETE", CLAIM_PATH)
