"""Fill missing cold-room circuit readings from the eGauge energy register."""

from bisect import bisect_left
from datetime import datetime
from itertools import pairwise
from zoneinfo import ZoneInfo

import requests

from core.database.sqlite_engine import sqlite_engine
from core.database.telemetry_store import SQLITE_TIMEOUT, TELEMETRY_DB, numeric
from core.devices.egauge_client import EGaugeClient, TIMEOUT

START = int(datetime(2026, 11, 25, tzinfo=ZoneInfo("America/Detroit")).timestamp())
INTERVAL = 300
HISTORICAL_GAP_SECONDS = 12 * 60  # The charts already break lines across such gaps.


def download_history(client, end):
    register = next(row for row in client._get_register_rows() if row["name"] == "Cooler" and row["type"] == "P")
    finish = end // INTERVAL * INTERVAL
    response = requests.get(
        f"{client.uri}/api/register", headers=client._get_headers(),
        params={"reg": register["idx"], "time": f"{START}:{INTERVAL}:{finish}"},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    readings = {}
    for span in response.json()["ranges"]:
        stamp, step = float(span["ts"]), float(span["delta"])
        if step != INTERVAL:
            raise ValueError(f"Unexpected eGauge history step: {step}")
        # The API returns cumulative watt-seconds, newest first.
        for index, (newer, older) in enumerate(pairwise(span["rows"])):
            if newer[0] is None or older[0] is None:
                continue
            midpoint = stamp - (index + 0.5) * step
            if START <= midpoint <= finish:
                readings[midpoint] = abs(int(newer[0]) - int(older[0])) / step
    if not readings or min(readings) != START + INTERVAL / 2:
        raise RuntimeError("eGauge Cooler history does not reach November 25")
    return readings


def backfill(path, readings, end):
    if not path.is_file():
        raise FileNotFoundError("EMS telemetry database has not been initialized")
    with sqlite_engine(path, timeout=SQLITE_TIMEOUT).begin() as db:
        db.exec_driver_sql("BEGIN IMMEDIATE")
        rows = db.exec_driver_sql(
            "SELECT ts, cooler_w FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts",
            (START, end),
        ).all()
        stamps = [stamp for stamp, _ in rows]
        updates = {}
        inserts = []
        for stamp, watts in readings.items():
            if not START <= stamp <= end or not numeric(watts):
                continue
            index = bisect_left(stamps, stamp)
            nearby = rows[max(0, index - 1):index + 1]
            if nearby:
                match, existing = min(nearby, key=lambda row: abs(row[0] - stamp))
                distance = abs(match - stamp)
                if distance <= INTERVAL / 2:
                    if existing is None and (match not in updates or distance < updates[match][0]):
                        updates[match] = (distance, watts)
                    continue
            # Keep standalone history out of live samples and continuous lines.
            if index == 0 or (index < len(stamps) and stamps[index] - stamps[index - 1] > HISTORICAL_GAP_SECONDS):
                inserts.append((stamp, watts))

        if updates:
            db.exec_driver_sql(
                "UPDATE samples SET cooler_w = ? WHERE ts = ? AND cooler_w IS NULL",
                [(watts, stamp) for stamp, (_, watts) in updates.items()],
            )
        if inserts:
            db.exec_driver_sql("INSERT INTO samples (ts, cooler_w) VALUES (?, ?)", inserts)
    return len(updates), len(inserts)


def main():
    marker = TELEMETRY_DB.with_name(f"{TELEMETRY_DB.name}-cooler-power-backfilled-20261125")
    if marker.exists():
        return
    end = int(datetime.now().timestamp())
    readings = download_history(EGaugeClient(), end)
    filled, inserted = backfill(TELEMETRY_DB, readings, end)
    marker.touch()
    print(f"eGauge Cooler history since 2026-11-25: {filled} samples filled, {inserted} added")


if __name__ == "__main__":
    main()
