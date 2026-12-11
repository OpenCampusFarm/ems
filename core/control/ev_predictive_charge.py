"""Five-minute charging policies with a live solar ceiling."""

import json
import logging
import math
import os
import subprocess
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core.control.ev_charge import EV_CHARGER_VOLTS, EV_STAGED_AMPS, MIN_CURRENT_AMPS, choose_ev_amps

log = logging.getLogger(__name__)
CONTEXT = 32
HORIZON = 6
MAX_AMPS = EV_STAGED_AMPS[-1]
WORKER = Path(__file__).with_name("chronos_forecast.py")


def plan_mpc(surplus, previous, moer, *, max_amps=MAX_AMPS):
    """Optimize 30 minutes with persistent surplus and marginal emissions."""
    ceiling = min(max_amps, math.floor(max(surplus, 0) / EV_CHARGER_VOLTS))
    actions = (0, *range(MIN_CURRENT_AMPS, ceiling + 1))
    carbon_weight = min(max(moer, 0) / 1400, 2) if moer is not None and math.isfinite(moer) else 1
    switching_weight = 0.4 + 0.2 * carbon_weight

    def options(start):
        limit = min(MAX_AMPS, start + MIN_CURRENT_AMPS)
        return (end for end in actions if end <= limit)

    def cost(start, end):
        return -end + switching_weight * abs(end - start)

    value = dict.fromkeys(actions, 0.0)
    for _ in range(HORIZON - 1):
        value = {start: min(value[end] + cost(start, end) for end in options(start))
                 for start in actions}
    return min(options(previous), key=lambda end: value[end] + cost(previous, end))


def forecast(context, python, model):
    result = subprocess.run([python, str(WORKER), model], input=json.dumps(context),
                            text=True, capture_output=True, check=True, timeout=90)
    predicted = float(result.stdout)
    if not math.isfinite(predicted):
        raise ValueError("Chronos returned a nonfinite estimate")
    return predicted


class PredictiveCharging:
    def __init__(self, interval):
        self.interval = interval
        self.previous = 0
        self.pid_integral = 0.0
        self.pid_error = None
        self.pid_at = None
        self.context = deque(maxlen=CONTEXT)
        self.observed_at = None
        self.pending = None
        self.executor = None
        self.python = os.getenv("EMS_CHRONOS_PYTHON")
        self.model = os.getenv("EMS_CHRONOS_MODEL")

    def pid(self, surplus, actual_w, now, *, max_amps=MAX_AMPS):
        target = min(max_amps * EV_CHARGER_VOLTS, max(0, surplus)) if surplus is not None else 0
        ceiling = math.floor(target / EV_CHARGER_VOLTS)
        if ceiling < MIN_CURRENT_AMPS or not math.isfinite(actual_w):
            self.pid_integral = 0.0
            self.pid_error = self.pid_at = None
            return 0

        error = (target - actual_w) / EV_CHARGER_VOLTS
        elapsed = (now - self.pid_at) / self.interval if self.pid_at is not None else 0
        if 0.5 <= elapsed <= 1.5:
            integral = self.pid_integral + 0.1 * error * elapsed
            derivative = (error - self.pid_error) / elapsed
        else:
            integral = derivative = 0.0

        upper = min(ceiling, self.previous + MIN_CURRENT_AMPS)
        raw = actual_w / EV_CHARGER_VOLTS + 0.3 * error + integral + 0.15 * derivative
        limited = max(MIN_CURRENT_AMPS, min(upper, raw))
        # Stop the integral from accumulating past the solar and ramp limits.
        self.pid_integral = max(-6.0, min(6.0, integral + limited - raw))
        self.pid_error, self.pid_at = error, now
        return math.floor(limited)

    def decide(self, policy, surplus, actual_w, moer, now, *, max_amps=MAX_AMPS):
        if policy == "pid":
            return self.pid(surplus, actual_w, now, max_amps=max_amps)
        if policy == "mpc":
            if surplus is None:
                return 0
            return plan_mpc(surplus, self.previous, moer, max_amps=max_amps)

        if surplus is None or (self.observed_at is not None and
                               now - self.observed_at > 1.5 * self.interval):
            self.context.clear()
        prediction = None
        if self.pending is not None and self.pending.done():
            origin, job = self.pending_origin, self.pending
            self.pending = None
            try:
                predicted = job.result()
                if self.context and origin == self.observed_at and now - origin <= 1.5 * self.interval:
                    prediction = predicted
            except (OSError, subprocess.SubprocessError, ValueError):
                log.warning("[EV] Chronos forecast failed; using Staged", exc_info=True)
        if surplus is None:
            return 0
        self.context.append(surplus)
        self.observed_at = now
        if self.python and self.model and len(self.context) == CONTEXT and self.pending is None:
            if self.executor is None:
                self.executor = ThreadPoolExecutor(max_workers=1)
            self.pending_origin = now
            self.pending = self.executor.submit(forecast, tuple(self.context), self.python, self.model)
        if prediction is None or not math.isfinite(actual_w):
            log.info("[EV] Chronos forecast unavailable; using Staged")
            return choose_ev_amps(min(surplus, max_amps * EV_CHARGER_VOLTS))

        # Replay feedback gain for measured EV power and the last command.
        # Use the forecast only to lower the reference against measured surplus.
        ceiling = min(max_amps, math.floor(max(surplus, 0) / EV_CHARGER_VOLTS))
        target = min(ceiling * EV_CHARGER_VOLTS, prediction)
        if target < MIN_CURRENT_AMPS * EV_CHARGER_VOLTS:
            return 0
        raw = target - 0.14479692 * (actual_w - target) - 0.24880191 * (self.previous * EV_CHARGER_VOLTS - target)
        upper = min(ceiling, self.previous + MIN_CURRENT_AMPS)
        return max(MIN_CURRENT_AMPS, min(upper, math.floor(raw / EV_CHARGER_VOLTS)))
