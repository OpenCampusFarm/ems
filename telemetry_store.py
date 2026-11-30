"""SQLite storage for measured power flow, separate from controller settings."""

import json
import logging
import os
import time
from contextlib import contextmanager
from itertools import pairwise
from math import isfinite
from pathlib import Path

from database import enable_sqlite_wal, sqlite_engine
from system_state import DATABASE

TELEMETRY_DB = Path(os.environ.get("EMS_TELEMETRY_DB", DATABASE.with_name("telemetry.db")))
LEGACY_TELEMETRY = Path(os.environ.get("EMS_TELEMETRY", DATABASE.with_name("ems-telemetry.json")))
RETENTION_DAYS = 3650
DAY = 86400
SQLITE_TIMEOUT = 2

log = logging.getLogger(__name__)

ELECTRICAL_FIELDS = (
    "grid_l1_w", "grid_l2_w", "cooler_w", "inverter_load_w", "battery_w", "battery_soc",
    "l1_v", "l2_v", "l3_v", "grid_l1_a", "grid_l2_a", "cooler_a", "meter_humidity",
    "meter_temp_f", "grid_hz",
)
SOURCE_FIELDS = ("grid_source", "ev_source", "ev_current_a_source")
SOLARK_POWER_FIELDS = ("solark_grid_w", "solark_generator_w", "solark_micro_w")
NUMERIC_FIELDS = ("pv", "grid", "ev", "room", "moer", "ev_current_a", "coolbot_setpoint_f",
                  *ELECTRICAL_FIELDS, *SOLARK_POWER_FIELDS)
TEXT_FIELDS = ("ev_state", "policy", *SOURCE_FIELDS, "solark_status")
POWER_CHART_FIELDS = ("pv", "grid", "ev", "grid_l1_w", "grid_l2_w", "cooler_w",
                      "inverter_load_w", "battery_w", "battery_soc", *SOLARK_POWER_FIELDS)
EXTRA_COLUMNS = [*(f"{field} REAL" for field in ELECTRICAL_FIELDS), *(f"{field} TEXT" for field in SOURCE_FIELDS)]
SOLARK_COLUMNS = [*(f"{field} REAL" for field in SOLARK_POWER_FIELDS), "solark_status TEXT"]
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS samples (
    ts REAL PRIMARY KEY,
    pv REAL,
    grid REAL,
    ev REAL,
    room REAL,
    moer REAL,
    ev_state TEXT,
    policy TEXT,
    ev_current_a REAL,
    coolbot_setpoint_f REAL,
    {", ".join(EXTRA_COLUMNS + SOLARK_COLUMNS)}
) WITHOUT ROWID
"""
WORKDATA_SCHEMA = """
CREATE TABLE IF NOT EXISTS solark_workdata (
    ts REAL PRIMARY KEY,
    readings TEXT NOT NULL
) WITHOUT ROWID
"""
EGAUGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS egauge_snapshots (
    source TEXT PRIMARY KEY CHECK (source IN ('registers', 'channels')),
    ts REAL NOT NULL,
    readings TEXT NOT NULL
) WITHOUT ROWID
"""
CARBON_SCHEMA = """
CREATE TABLE IF NOT EXISTS carbon_samples (
    ts REAL PRIMARY KEY,
    minutes INTEGER NOT NULL CHECK (minutes > 0),
    without_ems_lb REAL NOT NULL,
    actual_lb REAL NOT NULL
) WITHOUT ROWID
"""
EQUIPMENT_CARBON_SCHEMA = """
CREATE TABLE IF NOT EXISTS equipment_carbon_samples (
    ts REAL PRIMARY KEY,
    minutes INTEGER NOT NULL CHECK (minutes > 0),
    fan_avoided_lb REAL,
    ev_avoided_lb REAL,
    coolbot_avoided_lb REAL,
    battery_net_avoided_lb REAL,
    battery_import_avoided_lb REAL,
    battery_night_avoided_lb REAL
) WITHOUT ROWID
"""
SAMPLE_FIELDS = ("ts", *NUMERIC_FIELDS, *TEXT_FIELDS)
INSERT = f"""
INSERT OR REPLACE INTO samples ({", ".join(SAMPLE_FIELDS)})
VALUES ({", ".join("?" for _ in SAMPLE_FIELDS)})
"""


def numeric(value):
    return type(value) in (int, float) and isfinite(value)


def _values(samples, cutoff):
    for sample in samples:
        if not isinstance(sample, dict) or not numeric(sample.get("ts")) or sample["ts"] < cutoff:
            continue
        numbers = tuple(sample[key] if numeric(sample.get(key)) else None for key in NUMERIC_FIELDS)
        strings = tuple(sample[key] if isinstance(sample.get(key), str) else None for key in TEXT_FIELDS)
        yield (sample["ts"], *numbers, *strings)


def _legacy_samples(path):
    if path is None:
        return []
    try:
        samples = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("Could not read legacy EMS telemetry: %s", exc)
        return []
    return samples if isinstance(samples, list) else []


def _execute_many(db, sql, rows):
    batch = list(rows)
    if batch:
        db.exec_driver_sql(sql, batch)


def _schema_version(db):
    return db.exec_driver_sql("PRAGMA user_version").scalar_one()


def _begin_write(db, legacy, cutoff):
    if _schema_version(db) == 0:
        enable_sqlite_wal(db, SQLITE_TIMEOUT)
    db.exec_driver_sql("BEGIN IMMEDIATE")
    version = _schema_version(db)
    if version == 0:
        db.exec_driver_sql(SCHEMA)
        _execute_many(db, INSERT, _values(_legacy_samples(legacy), cutoff))
    if version < 2:
        db.exec_driver_sql(CARBON_SCHEMA)
    if 1 <= version < 3:
        db.exec_driver_sql("ALTER TABLE samples ADD COLUMN ev_current_a REAL")
    if 1 <= version < 4:
        db.exec_driver_sql("ALTER TABLE samples ADD COLUMN coolbot_setpoint_f REAL")
    if 1 <= version < 5:
        for column in EXTRA_COLUMNS:
            db.exec_driver_sql(f"ALTER TABLE samples ADD COLUMN {column}")
    if 1 <= version < 6:
        for column in SOLARK_COLUMNS:
            db.exec_driver_sql(f"ALTER TABLE samples ADD COLUMN {column}")
    if version < 6:
        db.exec_driver_sql(WORKDATA_SCHEMA)
    if version < 7:
        db.exec_driver_sql(EGAUGE_SCHEMA)
    if version < 8:
        db.exec_driver_sql("ALTER TABLE carbon_samples ADD COLUMN fan_avoided_lb REAL")
    if version < 9:
        db.exec_driver_sql(EQUIPMENT_CARBON_SCHEMA)
        db.exec_driver_sql(
            """INSERT INTO equipment_carbon_samples (ts, minutes, fan_avoided_lb)
               SELECT ts, minutes, fan_avoided_lb FROM carbon_samples WHERE fan_avoided_lb IS NOT NULL"""
        )
    if version == 9:
        db.exec_driver_sql("ALTER TABLE equipment_carbon_samples ADD COLUMN coolbot_avoided_lb REAL")
    if 9 <= version < 11:
        db.exec_driver_sql("ALTER TABLE equipment_carbon_samples ADD COLUMN battery_net_avoided_lb REAL")
        db.exec_driver_sql("ALTER TABLE equipment_carbon_samples ADD COLUMN battery_import_avoided_lb REAL")
    if 9 <= version < 12:
        db.exec_driver_sql("ALTER TABLE equipment_carbon_samples ADD COLUMN battery_night_avoided_lb REAL")
    if version < 12:
        db.exec_driver_sql("PRAGMA user_version=12")


def record_samples(samples, path=TELEMETRY_DB, legacy=LEGACY_TELEMETRY, *, now=None, egauge_snapshots=()):
    """Append power measurements, import legacy telemetry, and prune old rows."""
    cutoff = (time.time() if now is None else now) - RETENTION_DAYS * DAY
    with sqlite_engine(path, timeout=SQLITE_TIMEOUT).begin() as db:
        _begin_write(db, legacy, cutoff)
        _execute_many(db, INSERT, _values(samples, cutoff))
        db.exec_driver_sql("DELETE FROM samples WHERE ts < ?", (cutoff,))
        _execute_many(
            db,
            """INSERT INTO egauge_snapshots (source, ts, readings) VALUES (?, ?, ?)
               ON CONFLICT(source) DO UPDATE SET ts = excluded.ts, readings = excluded.readings
               WHERE excluded.ts >= egauge_snapshots.ts""",
            ((source, stamp, json.dumps(readings, separators=(",", ":"), allow_nan=False))
             for source, stamp, readings in egauge_snapshots if readings and numeric(stamp) and stamp >= cutoff),
        )


def read_egauge_snapshots(path):
    if not path.exists():
        return {}
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        if _schema_version(db) < 7:
            return {}
        return {source: (stamp, json.loads(readings))
                for source, stamp, readings in db.exec_driver_sql("SELECT source, ts, readings FROM egauge_snapshots")}


def _equipment_carbon_values(samples, cutoff):
    for stamp, minutes, fan_lb, ev_lb, *optional_estimates in samples:
        if numeric(stamp) and stamp >= cutoff:
            estimates = (fan_lb, ev_lb, *optional_estimates)
            estimates += (None,) * (6 - len(estimates))
            yield (stamp, minutes, *(value if numeric(value) else None for value in estimates))


def _restore_battery_night_history(db, cutoff, is_night):
    # For older samples a positive net value identifies discharge. The purchase
    # estimate excludes any power delivered as export.
    candidates = db.exec_driver_sql(
        """SELECT ts, battery_import_avoided_lb FROM equipment_carbon_samples
           WHERE ts >= ? AND battery_night_avoided_lb IS NULL
             AND battery_net_avoided_lb > 0 AND battery_import_avoided_lb >= 0
           ORDER BY ts""",
        (cutoff,),
    ).all()
    _execute_many(
        db,
        "UPDATE equipment_carbon_samples SET battery_night_avoided_lb = ? WHERE ts = ?",
        ((avoided_lb, stamp) for stamp, avoided_lb in candidates if is_night(stamp)),
    )


def restore_battery_night_history(start, end, is_night, estimate, path=TELEMETRY_DB, legacy=LEGACY_TELEMETRY):
    """Fill missing estimates for one night from the previously recorded power and MOER."""
    cutoff = time.time() - RETENTION_DAYS * DAY
    with sqlite_engine(path, timeout=SQLITE_TIMEOUT).begin() as db:
        _begin_write(db, legacy, cutoff)
        _restore_battery_night_history(db, cutoff, is_night)
        covered = db.exec_driver_sql(
            """SELECT ts - minutes * 60, ts FROM equipment_carbon_samples
               WHERE ts > ? AND ts <= ? AND battery_night_avoided_lb IS NOT NULL""",
            (start, end),
        ).all()
        readings = db.exec_driver_sql(
            """SELECT ts, battery_w, solark_grid_w, moer FROM samples
               WHERE ts BETWEEN ? AND ? ORDER BY ts""",
            (start, end),
        ).all()
        estimates = []
        for (previous, *previous_values), (stamp, *values) in pairwise(readings):
            minutes = (stamp - previous) / 60
            if not 1 <= minutes <= 12 or not all(numeric(value) for value in (*previous_values, *values)):
                continue
            if any(started < stamp and previous < ended for started, ended in covered):
                continue
            avoided = estimate(*values, minutes)
            if avoided is not None:
                estimates.append((stamp, minutes, avoided))
        if not estimates:
            return 0
        return db.exec_driver_sql(
            """INSERT INTO equipment_carbon_samples (ts, minutes, battery_night_avoided_lb)
               VALUES (?, ?, ?)
               ON CONFLICT(ts) DO UPDATE SET battery_night_avoided_lb = excluded.battery_night_avoided_lb
               WHERE equipment_carbon_samples.battery_night_avoided_lb IS NULL
                 AND equipment_carbon_samples.minutes = excluded.minutes""",
            estimates,
        ).rowcount


def record_equipment_carbon(samples, path=TELEMETRY_DB, legacy=LEGACY_TELEMETRY, *, now=None):
    """Save interval end, minutes, then fan, EV, CoolBot, and battery net, import, and night savings in lb."""
    cutoff = (time.time() if now is None else now) - RETENTION_DAYS * DAY
    with sqlite_engine(path, timeout=SQLITE_TIMEOUT).begin() as db:
        _begin_write(db, legacy, cutoff)
        _execute_many(
            db,
            """INSERT OR REPLACE INTO equipment_carbon_samples
               (ts, minutes, fan_avoided_lb, ev_avoided_lb, coolbot_avoided_lb,
                battery_net_avoided_lb, battery_import_avoided_lb, battery_night_avoided_lb)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            _equipment_carbon_values(samples, cutoff),
        )
        db.exec_driver_sql("DELETE FROM equipment_carbon_samples WHERE ts < ?", (cutoff,))


def record_solark_workdata(stamp, readings, path=TELEMETRY_DB, legacy=LEGACY_TELEMETRY, *, now=None):
    cutoff = (time.time() if now is None else now) - RETENTION_DAYS * DAY
    if not numeric(stamp) or stamp < cutoff or not readings:
        return
    with sqlite_engine(path, timeout=SQLITE_TIMEOUT).begin() as db:
        _begin_write(db, legacy, cutoff)
        db.exec_driver_sql("INSERT OR REPLACE INTO solark_workdata VALUES (?, ?)",
                           (stamp, json.dumps(readings, separators=(",", ":"), allow_nan=False)))
        db.exec_driver_sql("DELETE FROM solark_workdata WHERE ts < ?", (cutoff,))


def read_solark_workdata(path, end):
    if not path.exists():
        return None, {}
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        if _schema_version(db) < 6:
            return None, {}
        row = db.exec_driver_sql(
            "SELECT ts, readings FROM solark_workdata WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (end,)
        ).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, {})


def read_solark_history(path, metric, start, end, buckets):
    # Read one register from each record. Unitless strings and invalid values leave gaps.
    field = "$." + json.dumps(metric, ensure_ascii=False)
    value = "CASE WHEN json_type(readings, ?) IN ('integer', 'real') THEN json_extract(readings, ?) END"
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        if buckets:
            spans = ", ".join("(?, ?)" for _ in buckets)
            boundaries = [value for bucket in buckets for value in bucket]
            rows = db.exec_driver_sql(
                f"""WITH buckets(start, finish) AS (VALUES {spans})
                    SELECT (start + finish) / 2.0 AS ts, start AS bucket_start, finish AS bucket_end,
                           AVG({value}) AS reading
                    FROM buckets
                    LEFT JOIN solark_workdata ON solark_workdata.ts >= start AND solark_workdata.ts < finish
                    GROUP BY start, finish ORDER BY start""",
                (*boundaries, field, field),
            )
        else:
            rows = db.exec_driver_sql(
                f"""SELECT ts, {value} AS reading FROM solark_workdata
                    WHERE ts >= ? AND ts <= ? ORDER BY ts""", (field, field, start, end),
            )
        return [dict(row) for row in rows.mappings()]


def _power_chart_fields(db):
    available = {column[1] for column in db.exec_driver_sql("PRAGMA table_info(samples)")}
    fields = {field: f"samples.{field}" for field in POWER_CHART_FIELDS if field in available}
    # Legacy grid readings were from eGauge, and legacy EV readings were from OpenEVSE.
    meter_fields = {
        "egauge_grid_w": (
            "CASE WHEN COALESCE(samples.grid_source, 'eGauge') = 'eGauge' THEN samples.grid END"
            if "grid_source" in available else "samples.grid"
        ),
        "egauge_ev_w": (
            "CASE WHEN samples.ev_source = 'eGauge' THEN samples.ev END"
            if "ev_source" in available else "NULL"
        ),
    }
    fields.update(meter_fields)
    return fields, meter_fields


def _dashboard_rows(db, start, end, buckets):
    fields, meter_fields = _power_chart_fields(db)
    meter_columns = ", ".join(f"{expr} AS {name}" for name, expr in meter_fields.items())
    latest = db.exec_driver_sql(
        f"SELECT *, {meter_columns} FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
        (end - RETENTION_DAYS * DAY, end),
    ).mappings().one_or_none()
    if buckets:
        # The primary key allows an indexed scan over each bucket's time range.
        spans = ", ".join("(?, ?)" for _ in buckets)
        boundaries = [value for bucket in buckets for value in bucket]
        averages = ", ".join(f"AVG({expr}) AS {name}" for name, expr in fields.items())
        rows = db.exec_driver_sql(
            f"""
            WITH buckets(start, finish) AS (VALUES {spans})
            SELECT (buckets.start + buckets.finish) / 2.0 AS ts,
                   buckets.start AS bucket_start, buckets.finish AS bucket_end,
                   {averages}
            FROM buckets
            LEFT JOIN samples ON samples.ts >= buckets.start AND samples.ts < buckets.finish
            GROUP BY buckets.start, buckets.finish
            ORDER BY buckets.start
            """,
            tuple(boundaries),
        )
    else:
        columns = ", ".join(f"{expr} AS {name}" for name, expr in fields.items())
        rows = db.exec_driver_sql(
            f"SELECT ts, {columns} FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts",
            (start, end),
        )
    return dict(latest) if latest is not None else {}, [dict(row) for row in rows.mappings()]


@contextmanager
def _dashboard_connection(path, legacy, end):
    # Readers never create or change the on-disk database.
    try:
        path.stat()
    except FileNotFoundError:
        pass
    else:
        with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
            db.exec_driver_sql("BEGIN")
            if _schema_version(db) != 0:
                yield db
                return

    # The Pi may start the portal before the first successful EMS cycle.
    with sqlite_engine(None).connect() as db:
        db.exec_driver_sql(SCHEMA)
        _execute_many(db, INSERT, _values(_legacy_samples(legacy), end - RETENTION_DAYS * DAY))
        yield db


def read_dashboard(path, legacy, start, end, buckets=()):
    with _dashboard_connection(path, legacy, end) as db:
        return _dashboard_rows(db, start, end, buckets)


def read_power_history_start(path, legacy, end, series):
    """Find the first retained sample with data for any of the plotted series."""
    with _dashboard_connection(path, legacy, end) as db:
        fields, _ = _power_chart_fields(db)
        present = " OR ".join(f"({fields[key]}) IS NOT NULL" for key in series if key in fields)
        if not present:
            return None
        return db.exec_driver_sql(
            f"SELECT MIN(ts) FROM samples WHERE ts >= ? AND ts <= ? AND ({present})",
            (end - RETENTION_DAYS * DAY, end),
        ).scalar_one()


def read_coolbot_setpoint(path, start, end):
    """Read the setpoint reported in the latest EMS sample in the time window."""
    if not path.exists():
        return None
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        if _schema_version(db) < 4:
            return None
        return db.exec_driver_sql(
            "SELECT coolbot_setpoint_f FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
            (start, end),
        ).scalar_one_or_none()


def read_solark_history_start(path, metric, end):
    field = "$." + json.dumps(metric, ensure_ascii=False)
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        return db.exec_driver_sql(
            """SELECT MIN(ts) FROM solark_workdata WHERE ts >= ? AND ts <= ?
               AND json_type(readings, ?) IN ('integer', 'real')""",
            (end - RETENTION_DAYS * DAY, end, field),
        ).scalar_one()


def _carbon_chart_fields(version):
    if version >= 9:
        return "equipment_carbon_samples", {
            "fan": "fan_avoided_lb", "ev": "ev_avoided_lb",
            "coolbot": "coolbot_avoided_lb" if version >= 10 else "NULL",
            "battery_net": "battery_net_avoided_lb" if version >= 11 else "NULL",
            "battery_import": "battery_import_avoided_lb" if version >= 11 else "NULL",
            "battery_night": "battery_night_avoided_lb" if version >= 12 else "NULL",
        }
    return "carbon_samples", {
        "fan": "fan_avoided_lb", "ev": "NULL", "coolbot": "NULL",
        "battery_net": "NULL", "battery_import": "NULL", "battery_night": "NULL",
    }


def read_equipment_carbon_start(path, end):
    if not path.exists():
        return None
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        db.exec_driver_sql("BEGIN")
        version = _schema_version(db)
        if version < 8:
            return None
        source, fields = _carbon_chart_fields(version)
        present = " OR ".join(f"{field} IS NOT NULL" for field in fields.values())
        return db.exec_driver_sql(
            f"SELECT MIN(ts) FROM {source} WHERE ts >= ? AND ts <= ? AND ({present})",
            (end - RETENTION_DAYS * DAY, end),
        ).scalar_one()


def read_equipment_carbon(path, start, end, buckets=()):
    """Return equipment savings as lb/h rates and lb totals."""
    if not path.exists():
        return []
    with sqlite_engine(path, read_only=True, timeout=SQLITE_TIMEOUT).connect() as db:
        db.exec_driver_sql("BEGIN")
        version = _schema_version(db)
        if version < 8:
            return []
        source, fields = _carbon_chart_fields(version)
        if buckets:
            spans = ", ".join("(?, ?)" for _ in buckets)
            boundaries = [value for bucket in buckets for value in bucket]
            estimates = ", ".join(
                f"SUM({field}) * 60.0 / SUM(CASE WHEN {field} IS NOT NULL THEN minutes END) AS {key}_avoided, "
                f"SUM({field}) AS {key}_avoided_lb"
                for key, field in fields.items()
            )
            rows = db.exec_driver_sql(
                f"""
                WITH buckets(start, finish) AS (VALUES {spans})
                SELECT (buckets.start + buckets.finish) / 2.0 AS ts,
                       buckets.start AS bucket_start, buckets.finish AS bucket_end,
                       {estimates}
                FROM buckets
                LEFT JOIN {source} ON {source}.ts >= buckets.start AND {source}.ts < buckets.finish
                GROUP BY buckets.start, buckets.finish
                ORDER BY buckets.start
                """,
                tuple(boundaries),
            )
        else:
            estimates = ", ".join(
                f"{field} * 60.0 / minutes AS {key}_avoided, {field} AS {key}_avoided_lb"
                for key, field in fields.items()
            )
            rows = db.exec_driver_sql(
                f"""
                SELECT ts, {estimates} FROM {source} WHERE ts >= ? AND ts <= ? ORDER BY ts
                """,
                (start, end),
            )
        return [dict(row) for row in rows.mappings()]
