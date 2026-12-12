"""Temporarily restore missing stationary-battery power from Sol-Ark history."""

from bisect import bisect_left
from datetime import date, datetime, time, timedelta

import requests

from core.database.sqlite_engine import sqlite_engine
from core.database.telemetry_store import SQLITE_TIMEOUT, TELEMETRY_DB, numeric
from core.devices.solark_client import (
    DEVICE_SN, FARM_TIME, WORKDATA_URL, get_access_token, parse_workdata_record,
)

FIRST_DAY = date(2026, 11, 25)
BATTERY_REGISTER = "BatteryPower(W)/190"
PAGE_SIZE = 500
MATCH_SECONDS = 150  # Half the usual five-minute sample interval.
GAP_SECONDS = 12 * 60  # Raw charts already break their lines across gaps this long.


def download_history(end):
    token = get_access_token()
    if not token or not DEVICE_SN:
        raise RuntimeError("Sol-Ark credentials or inverter serial unavailable")
    headers = {
        "Authorization": f"Bearer {token}",
        "Origin": "https://www.solarkcloud.com",
        "Referer": "https://www.solarkcloud.com/",
    }
    params = {
        "sn": DEVICE_SN, "dateRange": f"{FIRST_DAY},{end.date() + timedelta(days=1)}",
        "limit": PAGE_SIZE, "type": 1, "lan": "en", "sgip": "false",
    }
    start = datetime.combine(FIRST_DAY, time.min, FARM_TIME).timestamp()
    finish = end.timestamp()
    readings = {}
    page = 1
    oldest = float("inf")
    with requests.Session() as session:
        while True:
            response = session.get(WORKDATA_URL, headers=headers, params={**params, "page": page}, timeout=20)
            response.raise_for_status()
            body = response.json()
            if body.get("code") != 0:
                raise RuntimeError(f"Sol-Ark history request failed on page {page}")
            records = body["data"]["record"]
            if not records:
                break
            stamps = []
            for record in records:
                stamp, fields = parse_workdata_record(record)
                stamps.append(stamp)
                watts = fields.get(BATTERY_REGISTER)
                if start <= stamp <= finish and numeric(watts):
                    readings[stamp] = watts
            if min(stamps) >= oldest:
                raise RuntimeError(f"Sol-Ark history did not advance on page {page}")
            oldest = min(stamps)
            if len(records) < PAGE_SIZE or oldest <= start:
                break
            page += 1
    if not readings or datetime.fromtimestamp(min(readings), FARM_TIME).date() != FIRST_DAY:
        raise RuntimeError(f"Sol-Ark battery history does not reach {FIRST_DAY}")
    return readings


def backfill(path, readings, start, end):
    if not path.is_file():
        raise FileNotFoundError("EMS telemetry database has not been initialized")
    with sqlite_engine(path, timeout=SQLITE_TIMEOUT).begin() as db:
        db.exec_driver_sql("BEGIN IMMEDIATE")
        rows = db.exec_driver_sql(
            "SELECT ts, battery_w FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts",
            (start, end),
        ).all()
        stamps = [stamp for stamp, _ in rows]
        updates = {}
        inserts = []
        for stamp, watts in readings.items():
            if not start <= stamp <= end or not numeric(watts):
                continue
            index = bisect_left(stamps, stamp)
            nearby = rows[max(0, index - 1):index + 1]
            if nearby:
                match, existing = min(nearby, key=lambda row: abs(row[0] - stamp))
                gap = abs(match - stamp)
                if gap <= MATCH_SECONDS:
                    if existing is None and (match not in updates or gap < updates[match][0]):
                        updates[match] = (gap, watts)
                    continue
            # Standalone records must not interrupt other series or become the
            # latest dashboard sample while the live collector is running.
            if index == 0 or (index < len(stamps) and stamps[index] - stamps[index - 1] > GAP_SECONDS):
                inserts.append((stamp, watts))

        if updates:
            db.exec_driver_sql(
                "UPDATE samples SET battery_w = ? WHERE ts = ? AND battery_w IS NULL",
                [(watts, stamp) for stamp, (_, watts) in updates.items()],
            )
        if inserts:
            db.exec_driver_sql("INSERT INTO samples (ts, battery_w) VALUES (?, ?)", inserts)
    return len(updates), len(inserts)


def main():
    marker = TELEMETRY_DB.with_name(f"{TELEMETRY_DB.name}-battery-power-backfilled-{FIRST_DAY}")
    if marker.exists():
        return
    end = datetime.now(FARM_TIME)
    readings = download_history(end)
    start = datetime.combine(FIRST_DAY, time.min, FARM_TIME).timestamp()
    filled, inserted = backfill(TELEMETRY_DB, readings, start, end.timestamp())
    print(f"Sol-Ark battery history since {FIRST_DAY}: {filled} samples filled, {inserted} added")
    marker.touch()


if __name__ == "__main__":
    main()
