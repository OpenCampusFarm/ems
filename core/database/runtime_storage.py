"""Prepare shared SQLite files before starting the root EMS process."""

from core.database.system_settings import DATABASE
from core.database.telemetry_store import TELEMETRY_DB, record_samples


def main():
    # Run as pi so SQLite and the Portal can both open the primary database.
    # SQLite copies the database mode to new WAL and shared-memory files.
    TELEMETRY_DB.touch(exist_ok=True)
    TELEMETRY_DB.chmod(0o660)
    for suffix in ("ev", "coolbot"):
        lock = DATABASE.with_name(f"{DATABASE.name}-{suffix}.lock")
        lock.touch(exist_ok=True)
        lock.chmod(0o660)
    record_samples(())


if __name__ == "__main__":
    main()
