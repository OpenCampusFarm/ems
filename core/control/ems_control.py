"""
Campus Farm EMS — real-time control loop.

Decision logic (every POLL_INTERVAL seconds):
  1. Read SolArk inverter: PV watts, grid watts
  2. Read WattTime grid MOER (lbs CO2/MWh)
  3. "Clean" if PV is producing (>= PV_MIN_WATTS) OR grid MOER < CO2_CLEAN_THRESHOLD
  4. In CoolBot Auto, apply the matching target from system.db (defaults 45°F/50°F).
  5. Use the selected EV policy to set current from estimated surplus solar, or
     apply the saved manual current when the operator selects Manual.
  EV charging is controlled on the OpenEVSE charger via an EVSE claim (soft control),
  so the charger's LCD manual override still wins.
"""

import logging
import os
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from sqlalchemy.exc import SQLAlchemyError

from core.telemetry.ems_telemetry import publish
from core.database.system_settings import coolbot_control_lock, ev_control_lock, read_state
from core.database.telemetry_store import numeric, record_solark_workdata

from core.devices.coolbot_client import change_setpoint, get_coolbot_temp, get_room_temp
from core.devices.evse_client import get_status as get_ev_status
from core.devices.evse_client import clear_manual_override, release_claim, set_charging
from core.devices.egauge_client import EGaugeClient
from core.control.ev_charge import choose_ev_amps, excess_pv_watts, solar_current_limit
from core.control.ev_predictive_charge import PredictiveCharging
from core.devices.solark_client import fetch_plant_data, fetch_workdata

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── WattTime ──────────────────────────────────────────────────────────────────
WT_USERNAME = os.getenv("WT_USERNAME")
WT_PASSWORD = os.getenv("WT_PASSWORD")
WT_REGION = os.getenv("WT_REGION", "MISO_DETROIT")
WT_BASE = "https://api.watttime.org"

CO2_CLEAN_THRESHOLD = 1400.0
PV_MIN_WATTS = 500.0

_wt_token: str | None = None
_wt_token_ts: float = 0.0
_WT_TOKEN_TTL = 25 * 60

# ── Polling ───────────────────────────────────────────────────────────────────
POLL_INTERVAL = 300  # seconds


# ── Generic retry helper ──────────────────────────────────────────────────────


def _retry(fn, retries: int = 3, label: str = ""):
    name = label or fn.__name__
    for attempt in range(1, retries + 1):
        try:
            result = fn()
            if result is not None:
                return result
        except Exception as exc:
            log.warning("[%s] attempt %d/%d failed: %s", name, attempt, retries, exc)
        if attempt < retries:
            time.sleep(2)
    log.error("[%s] unavailable after %d attempts", name, retries)
    return None


# ── WattTime client ───────────────────────────────────────────────────────────


def _get_wt_token() -> str | None:
    global _wt_token, _wt_token_ts
    if _wt_token and (time.time() - _wt_token_ts) < _WT_TOKEN_TTL:
        return _wt_token
    try:
        resp = requests.get(
            f"{WT_BASE}/login",
            auth=(WT_USERNAME, WT_PASSWORD),
            timeout=15,
        )
        resp.raise_for_status()
        _wt_token = resp.json()["token"]
        _wt_token_ts = time.time()
        log.info("[WattTime] Token refreshed")
        return _wt_token
    except Exception as exc:
        log.error("[WattTime] Login failed: %s", exc)
        return None


def get_grid_moer() -> float | None:
    global _wt_token
    token = _get_wt_token()
    if not token:
        return None
    try:
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=10)
        resp = requests.get(
            f"{WT_BASE}/v3/historical",
            headers={"Authorization": f"Bearer {token}"},
            params={
                "region": WT_REGION,
                "signal_type": "co2_moer",
                "start": start.strftime("%Y-%m-%dT%H:%MZ"),
                "end": now.strftime("%Y-%m-%dT%H:%MZ"),
            },
            timeout=15,
        )
        if resp.status_code == 401:
            _wt_token = None
            return None
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if data:
            moer = float(data[-1]["value"])
            log.info("[WattTime] MOER = %.1f lbs CO2/MWh", moer)
            return moer
    except Exception as exc:
        log.error("[WattTime] MOER fetch failed: %s", exc)
    return None


# ── SolArk inverter ───────────────────────────────────────────────────────────


def get_power_data() -> dict | None:
    return fetch_plant_data(preserve_missing=True)


# ── eGauge meter (measurement only) ───────────────────────────────────────────

_egauge: EGaugeClient | None = None


def get_egauge_data() -> dict | None:
    global _egauge
    if _egauge is None:
        _egauge = EGaugeClient()
    registers = _retry(_egauge.get_all_values, retries=2, label="eGauge registers")
    channels = _retry(_egauge.get_channel_values, retries=1, label="eGauge channels")
    return {**(registers or {}), **(channels or {})} or None


# ── EMS decision ─────────────────────────────────────────────────────────────

def apply_coolbot_target(energy_clean: bool, reported_setpoint: float | None) -> None:
    try:
        with coolbot_control_lock():
            state = read_state()
            if _stop.is_set() or state["coolbot"] == "off":
                return
            target = state["coolbot_clean_f"] if energy_clean else state["coolbot_other_f"]
            # Retry each cycle until CoolBot reports the requested target.
            if target != reported_setpoint:
                change_setpoint(target)
    except (OSError, ValueError, SQLAlchemyError):
        log.exception("[CoolBot] Unable to apply target settings")


def run_ems_cycle(policy: str, predictive: PredictiveCharging | None = None) -> None:
    power = get_power_data() or {}

    moer = get_grid_moer()
    room_temp = _retry(get_room_temp, retries=2, label="CoolBot room temp")
    ev_data = _retry(get_ev_status, retries=2, label="OpenEVSE status")
    egauge = _retry(get_egauge_data, retries=1, label="eGauge")

    pv_w = power.get("pv")
    grid_w = power.get("grid")
    load_w = power.get("load")

    log.info(
        "[EMS] %s | PV=%s W  Grid=%s W  Load=%s W  MOER=%s  Room=%s",
        datetime.now().strftime("%H:%M:%S"),
        pv_w,
        grid_w,
        load_w,
        f"{moer:.0f}" if moer is not None else "N/A",
        f"{room_temp:.1f}°F" if room_temp is not None else "N/A",
    )
    if egauge is not None:
        log.info(
            "[eGauge] Grid=%s W (neg=export)  Cooler CT=%s W  EV CT=%s W",
            egauge.get("grid_power"),
            egauge.get("cooler_power"),
            egauge.get("evcharger_power"),
        )
    else:
        log.warning("[eGauge] unavailable — measurement skipped")
    if ev_data is not None:
        log.info(
            "[EV] state=%s connected=%s power=%.0fW",
            ev_data["state"],
            ev_data["connected"],
            ev_data["power_w"],
        )

    reported_setpoint = get_coolbot_temp()
    publish(power, egauge, ev_data, room_temp, moer, policy,
            coolbot_setpoint_f=reported_setpoint)

    pv_producing = numeric(pv_w) and pv_w >= PV_MIN_WATTS
    grid_clean = moer is not None and moer < CO2_CLEAN_THRESHOLD
    energy_clean = pv_producing or grid_clean

    if moer is None:
        log.warning("[EMS] WattTime unavailable — using PV-only signal")

    log.info(
        "[EMS] PV producing=%s  Grid clean=%s  → energy_clean=%s",
        pv_producing,
        grid_clean,
        energy_clean,
    )

    if _stop.is_set():
        return

    apply_coolbot_target(energy_clean, reported_setpoint)

    if _stop.is_set():
        return

    surplus_w = (
        excess_pv_watts(pv_w, load_w, ev_data["power_w"])
        if ev_data is not None and numeric(pv_w) and numeric(load_w) and numeric(ev_data["power_w"]) else None
    )
    try:
        with ev_control_lock():
            state = read_state()
            if _stop.is_set():
                return
            manual = state["ev_manual_amps"]
            if ev_data is None and manual is None:
                if predictive is not None:
                    predictive.decide(policy, None, 0, moer, time.monotonic())
                    predictive.previous = 0
                log.info("[EV] OpenEVSE status unavailable — skipping automatic charging decision")
                return
            if manual is not None:
                amps = manual
                if policy == "pid" and predictive is not None:
                    predictive.pid(None, 0, time.monotonic())
            elif predictive is not None:
                max_amps = solar_current_limit(pv_w, surplus_w, ev_data.get("voltage_v"))
                amps = predictive.decide(policy, surplus_w, ev_data["power_w"], moer, time.monotonic(),
                                         max_amps=max_amps)
            else:
                amps = choose_ev_amps(surplus_w if surplus_w is not None else 0, policy)
            set_charging(amps > 0, amps)
            if predictive is not None:
                predictive.previous = amps
            try:
                if clear_manual_override(preserve_pause=True):
                    log.info("[EV] Cleared OpenEVSE Manual override")
            except requests.RequestException as exc:
                log.warning("[EV] Requested %d A but could not confirm override release: %s", amps, exc)
        log.info("[EV] %s requested %d A (estimated surplus solar %s)",
                 policy if manual is None else "manual", amps,
                 f"{surplus_w:.0f} W" if surplus_w is not None else "unavailable")
    except Exception as exc:
        log.error("[EV] Charging current request failed: %s", exc)


# ── Entry point ───────────────────────────────────────────────────────────────


_stop = threading.Event()


def _handle_signal(signum, _frame) -> None:
    if _stop.is_set():
        raise KeyboardInterrupt  # second signal: stop waiting for the current cycle
    log.info(
        "[EMS] %s received — finishing in-flight work, then shutting down "
        "(signal again to force)",
        signal.Signals(signum).name,
    )
    _stop.set()


def _sleep_interruptible(seconds: float) -> None:
    # Wait in short slices: on Windows a long Event.wait() isn't interrupted by
    # Ctrl-C until it times out.
    deadline = time.monotonic() + seconds
    while not _stop.is_set() and (remaining := deadline - time.monotonic()) > 0:
        _stop.wait(min(1.0, remaining))


def shutdown() -> None:
    """Hand EV control back to the charger so a stopped EMS never leaves it blocked."""
    try:
        with ev_control_lock():
            release_claim()
        log.info("[EV] Claim released")
    except (requests.ConnectionError, requests.Timeout):
        log.info("[EV] OpenEVSE not reachable — nothing to release")
    except Exception as exc:
        log.warning("[EV] Failed to release claim: %s", exc)


def main() -> None:
    state = read_state()
    # SIGBREAK only exists on Windows (Ctrl-Break / console close).
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, _handle_signal)
    log.info("[EMS] Starting up...")
    policy = state["charging_policy"]
    predictive = PredictiveCharging(POLL_INTERVAL) if policy in ("pid", "lqr_chronos", "mpc") else None
    log.info("Campus Farm EMS starting — %s charging, poll every %ds", policy, POLL_INTERVAL)
    try:
        while not _stop.is_set():
            try:
                run_ems_cycle(policy, predictive)
                if not _stop.is_set() and (workdata := fetch_workdata()) is not None:
                    record_solark_workdata(*workdata)
            except KeyboardInterrupt:
                break
            except Exception as exc:
                log.error("Unexpected error: %s", exc, exc_info=True)
            _sleep_interruptible(POLL_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        log.info("[EMS] Shutting down...")
        shutdown()
        log.info("[EMS] Stopped")
