"""SQLAlchemy engine configuration for the EMS's local SQLite stores."""

import sqlite3
import time
from functools import lru_cache

from sqlalchemy import URL, create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool


@lru_cache(maxsize=16)
def sqlite_engine(path, *, read_only=False, timeout=5):
    if path is None:
        url = URL.create("sqlite", database=":memory:")
    elif read_only:
        url = URL.create("sqlite", database=path.resolve().as_uri(), query={"uri": "true", "mode": "ro"})
    else:
        url = URL.create("sqlite", database=str(path.resolve()))

    connect_args = {"timeout": timeout}
    # The stores open their own BEGIN/BEGIN IMMEDIATE transactions as needed.
    if hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"):
        connect_args["autocommit"] = sqlite3.LEGACY_TRANSACTION_CONTROL
    # Close each physical connection so reads never hold an idle SQLite file open.
    return create_engine(url, connect_args=connect_args, poolclass=NullPool, hide_parameters=True)


def enable_sqlite_wal(connection, timeout):
    # Changing the journal mode can hit a competing initializer before SQLite's
    # busy handler runs. Retry the pragma before opening the write transaction.
    deadline = time.monotonic() + timeout
    while True:
        try:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one()
            return
        except OperationalError as error:
            if str(error.orig) != "database is locked" or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
