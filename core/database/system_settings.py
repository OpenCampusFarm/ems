"""Shared settings for the fan, EMS, and operator portal."""

import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import column, func, or_, select, table

from core.control.ev_charge import EV_STAGED_AMPS, MIN_CURRENT_AMPS
from core.database.sqlite_engine import sqlite_engine

ROOT = Path(__file__).resolve().parents[2]
DATABASE = Path(os.environ.get("EMS_SYSTEM_DB", ROOT / "system.db"))
MODES = {"fan": ("off", "on", "auto"), "charging_policy": ("binary", "staged", "pid", "lqr_chronos", "mpc"), "coolbot": ("off", "auto")}
RESTART_MODES = ("fan", "charging_policy")
COOLBOT_MIN_F = 34
COOLBOT_MAX_F = 65
EV_MIN_A = MIN_CURRENT_AMPS
EV_MAX_A = EV_STAGED_AMPS[-1]
DEFAULTS = {
    "fan": "auto",
    "charging_policy": "mpc",
    "coolbot": "auto",
    "coolbot_clean_f": 45,
    "coolbot_other_f": 50,
    "ev_manual_amps": None,
}
ADDED_COLUMNS = {
    "charging_policy": "TEXT NOT NULL DEFAULT 'staged' CHECK (charging_policy IN ('binary', 'staged'))",
    # Keep the original policy constraint so existing SQLite files can add this column.
    "advanced_charging_policy": "TEXT CHECK (advanced_charging_policy IN ('pid', 'lqr_chronos', 'mpc'))",
    "charging_policy_pending": "INTEGER NOT NULL DEFAULT 0 CHECK (charging_policy_pending IN (0, 1))",
    "coolbot": "TEXT NOT NULL DEFAULT 'auto' CHECK (coolbot IN ('off', 'auto'))",
    "ev_manual_amps": (
        "INTEGER CHECK (ev_manual_amps IS NULL OR (typeof(ev_manual_amps) = 'integer' "
        f"AND (ev_manual_amps = 0 OR ev_manual_amps BETWEEN {EV_MIN_A} AND {EV_MAX_A})))"
    ),
}
for name in ("coolbot_clean_f", "coolbot_other_f"):
    ADDED_COLUMNS[name] = (
        f"INTEGER NOT NULL DEFAULT {DEFAULTS[name]} "
        f"CHECK (typeof({name}) = 'integer' AND {name} BETWEEN {COOLBOT_MIN_F} AND {COOLBOT_MAX_F})"
    )

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS system (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    fan TEXT NOT NULL CHECK (fan IN ('off', 'on', 'auto')),
    ems TEXT NOT NULL DEFAULT 'on' CHECK (ems IN ('off', 'on')),
    fan_pending INTEGER NOT NULL DEFAULT 0 CHECK (fan_pending IN (0, 1)),
    ems_pending INTEGER NOT NULL DEFAULT 0 CHECK (ems_pending IN (0, 1)),
    {", ".join(f"{name} {definition}" for name, definition in ADDED_COLUMNS.items())}
)
"""
SETTINGS = table("system", *(column(name) for name in ("id", "fan", "fan_pending", *ADDED_COLUMNS)))
SYSTEM_ROW = SETTINGS.c.id == 1


def read_state(path=DATABASE):
    defaults = {**DEFAULTS, **{f"{target}_pending": 0 for target in RESTART_MODES}}
    try:
        path.stat()
    except FileNotFoundError:
        return defaults
    with sqlite_engine(path, read_only=True).connect() as db:
        row = db.exec_driver_sql("SELECT * FROM system WHERE id = 1").mappings().one_or_none()
    if row is None:
        raise ValueError("system.db is missing its system settings row")
    settings = dict(row)
    # Honor the old master switch until the first write migrates CoolBot mode.
    if "coolbot" not in settings and settings.get("ems") == "off":
        defaults["coolbot"] = "off"
    if settings.get("advanced_charging_policy"):
        settings["charging_policy"] = settings["advanced_charging_policy"]
    return {**defaults, **settings}


def _initialize(path):
    try:
        path.stat()
    except FileNotFoundError:
        # Publish a complete database so a controller can read it during startup.
        with TemporaryDirectory(prefix=".system-db-", dir=path.parent) as directory:
            temporary = Path(directory) / path.name
            with sqlite_engine(temporary).begin() as db:
                db.exec_driver_sql("BEGIN IMMEDIATE")
                db.exec_driver_sql(SCHEMA)
                db.execute(SETTINGS.insert().values(id=1, fan=DEFAULTS["fan"],
                                                    advanced_charging_policy=DEFAULTS["charging_policy"]))
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass


@contextmanager
def _edit_state(path):
    _initialize(path)
    with sqlite_engine(path).begin() as db:
        db.exec_driver_sql("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.exec_driver_sql("PRAGMA table_info(system)")}
        schema = db.exec_driver_sql("SELECT sql FROM sqlite_schema WHERE name = 'system'").scalar_one()
        if "advanced_charging_policy IN ('lqr_chronos', 'mpc')" in schema:
            db.exec_driver_sql("ALTER TABLE system RENAME COLUMN advanced_charging_policy TO previous_policy")
            definition = ADDED_COLUMNS["advanced_charging_policy"]
            db.exec_driver_sql(f"ALTER TABLE system ADD COLUMN advanced_charging_policy {definition}")
            db.exec_driver_sql("UPDATE system SET advanced_charging_policy = previous_policy")
            db.exec_driver_sql("ALTER TABLE system DROP COLUMN previous_policy")
        for name, definition in ADDED_COLUMNS.items():
            if name not in columns:
                db.exec_driver_sql(f"ALTER TABLE system ADD COLUMN {name} {definition}")
        if "charging_policy" not in columns:
            db.execute(SETTINGS.update().where(SYSTEM_ROW, SETTINGS.c.advanced_charging_policy.is_(None))
                       .values(advanced_charging_policy=DEFAULTS["charging_policy"]))
        if "coolbot" not in columns:
            db.exec_driver_sql("UPDATE system SET coolbot = 'off' WHERE ems = 'off'")
        yield db


def save_mode(target, mode, path=DATABASE):
    if mode not in MODES[target]:
        raise ValueError("Invalid controller mode")
    setting = SETTINGS.c[target]
    update = SETTINGS.update().where(SYSTEM_ROW).values({target: mode})
    if target == "coolbot":
        with coolbot_control_lock(path), _edit_state(path) as db:
            return bool(db.execute(update.where(setting != mode)).rowcount)
    pending = SETTINGS.c[f"{target}_pending"]
    update = update.values({pending: 1})
    changed = setting != mode
    if target == "charging_policy":
        advanced = mode if mode in ("pid", "lqr_chronos", "mpc") else None
        update = update.values(charging_policy="staged" if advanced else mode,
                               advanced_charging_policy=advanced, ev_manual_amps=None)
        effective = func.coalesce(SETTINGS.c.advanced_charging_policy, setting)
        changed = or_(effective != mode, SETTINGS.c.ev_manual_amps.is_not(None))
    with _edit_state(path) as db:
        result = db.execute(update.where(changed))
        needs_restart = db.execute(select(pending).where(SYSTEM_ROW)).scalar_one()
    return bool(result.rowcount or needs_restart)


@contextmanager
def _control_lock(path, equipment):
    if os.name == "nt":
        yield  # The Portal runs on POSIX; the Windows core has no second writer.
        return
    import fcntl

    with path.with_name(f"{path.name}-{equipment}.lock").open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def ev_control_lock(path=DATABASE):
    """Serialize charger writes by the Portal and the EMS on the Pi."""
    return _control_lock(path, "ev")


def coolbot_control_lock(path=DATABASE):
    """Wait for any setpoint request before changing the CoolBot mode."""
    return _control_lock(path, "coolbot")


@contextmanager
def edit_ev_current(amps, path=DATABASE):
    """Commit the manual current only after the charger accepts the request."""
    if type(amps) is not int or not (amps == 0 or EV_MIN_A <= amps <= EV_MAX_A):
        raise ValueError(f"Choose 0 A to pause or {EV_MIN_A}–{EV_MAX_A} A to charge.")
    with _edit_state(path) as db:
        result = db.execute(SETTINGS.update().where(SYSTEM_ROW).values(ev_manual_amps=amps))
        if result.rowcount != 1:
            raise ValueError("system.db is missing its system settings row")
        yield


def save_coolbot_targets(clean_f, other_f, path=DATABASE):
    for value in (clean_f, other_f):
        if type(value) is not int or not COOLBOT_MIN_F <= value <= COOLBOT_MAX_F:
            raise ValueError(f"Enter temperatures from {COOLBOT_MIN_F} to {COOLBOT_MAX_F}°F in whole degrees.")
    if clean_f > other_f:
        raise ValueError("The clean-energy target must be at or below the Otherwise target.")
    with _edit_state(path) as db:
        result = db.execute(
            SETTINGS.update()
            .where(SYSTEM_ROW, SETTINGS.c.coolbot == "auto")
            .values(coolbot_clean_f=clean_f, coolbot_other_f=other_f)
        )
        if result.rowcount != 1:
            raise ValueError("Choose CoolBot Auto before saving temperature targets.")


def mark_applied(target, path=DATABASE):
    if target not in RESTART_MODES:
        raise ValueError("Invalid controller")
    with sqlite_engine(path).begin() as db:
        db.execute(SETTINGS.update().where(SYSTEM_ROW).values({SETTINGS.c[f"{target}_pending"]: 0}))
