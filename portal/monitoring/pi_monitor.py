"""Read the Raspberry Pi's operating metrics without external commands."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from threading import Lock
from typing import NamedTuple

GIB = 1024 ** 3
MIN_SAMPLE_SECONDS = 5


class UsageReading(NamedTuple):
    percent: int
    detail: str = ""


class PiReading(NamedTuple):
    uptime: str | None
    cpu: UsageReading | None
    ram: UsageReading | None
    temperature: str | None
    disk: UsageReading | None


def _uptime(path):
    try:
        seconds = int(float(path.read_text().split()[0]))
    except (OSError, IndexError, OverflowError, ValueError):
        return None
    if seconds < 0:
        return None
    days, minutes = divmod(seconds // 60, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _cpu_times(path):
    try:
        with path.open() as stat:
            label, *fields = stat.readline().split()
        # Guest time is already included in the user and nice counters.
        ticks = [int(field) for field in fields[:8]]
        if label == "cpu" and len(ticks) >= 5 and min(ticks) >= 0:
            return sum(ticks), ticks[3] + ticks[4]
    except (OSError, ValueError):
        pass
    return None


def _ram(path):
    try:
        memory = {}
        for line in path.read_text().splitlines():
            key, _, value = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                memory[key] = int(value.split()[0]) * 1024
        total, available = memory["MemTotal"], memory["MemAvailable"]
    except (OSError, IndexError, KeyError, ValueError):
        return None
    if total <= 0 or not 0 <= available <= total:
        return None
    used = total - available
    return UsageReading(round(100 * used / total), f"{used / GIB:.1f} / {total / GIB:.1f} GiB")


def _temperature(path):
    try:
        celsius = int(path.read_text()) / 1000
    except (OSError, ValueError):
        return None
    return f"{celsius * 9 / 5 + 32:.1f} °F"


def _disk(path):
    try:
        total, _, free = shutil.disk_usage(path)
    except OSError:
        return None
    if total <= 0 or not 0 <= free <= total:
        return None
    capacity = f"{free / GIB:.1f} GiB" if free >= GIB else f"{free / 1024 ** 2:.0f} MiB"
    return UsageReading(round(100 * (total - free) / total), f"{capacity} free")


class PiMonitor:
    def __init__(self, disk_path, *, proc=Path("/proc"),
                 thermal=Path("/sys/class/thermal/thermal_zone0/temp")):
        self._disk_path = disk_path
        self._proc = proc
        self._thermal = thermal
        self._lock = Lock()
        self._previous_cpu = _cpu_times(proc / "stat")
        self._sampled_at = float("-inf")
        self._reading = None

    def read(self):
        with self._lock:
            now = time.monotonic()
            if now - self._sampled_at < MIN_SAMPLE_SECONDS:
                return self._reading

            ticks = _cpu_times(self._proc / "stat")
            cpu = None
            if ticks and self._previous_cpu:
                elapsed = ticks[0] - self._previous_cpu[0]
                idle = ticks[1] - self._previous_cpu[1]
                if elapsed > 0:
                    used = max(0, min(elapsed, elapsed - idle))
                    cpu = UsageReading(round(100 * used / elapsed))
            self._previous_cpu = ticks
            self._reading = PiReading(
                _uptime(self._proc / "uptime"), cpu, _ram(self._proc / "meminfo"),
                _temperature(self._thermal), _disk(self._disk_path),
            )
            self._sampled_at = now
            return self._reading
