"""Share monitor readings and login throttling across Portal workers."""

import json
import sqlite3
import time
from contextlib import closing

from portal.monitoring.coolbot_monitor import CoolBotReading
from portal.monitoring.evse_monitor import EVSEReading
from portal.monitoring.outdoor_monitor import OutdoorReading

LOGIN_WINDOW = 60
LOGIN_LIMIT = 8


class PortalRuntime:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE readings (id INTEGER PRIMARY KEY, snapshot TEXT NOT NULL);
                CREATE TABLE login_failures (attempted_at REAL NOT NULL);
            """)

    def publish(self, coolbot, outdoor, evse):
        snapshot = json.dumps([coolbot, outdoor, evse])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO readings VALUES (1, ?)", (snapshot,))

    def _read(self, index, reading_type):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT snapshot FROM readings WHERE id = 1").fetchone()
        payload = json.loads(row[0])[index] if row else None
        return reading_type(*payload) if payload is not None else None

    def read_coolbot(self):
        return self._read(0, CoolBotReading)

    def read_outdoor(self):
        return self._read(1, OutdoorReading)

    def read_evse(self):
        return self._read(2, EVSEReading)

    def record_login_attempt(self, valid):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.monotonic()
            db.execute("DELETE FROM login_failures WHERE attempted_at <= ?", (now - LOGIN_WINDOW,))
            if db.execute("SELECT count(*) FROM login_failures").fetchone()[0] >= LOGIN_LIMIT:
                return False
            if valid:
                db.execute("DELETE FROM login_failures")
            else:
                db.execute("INSERT INTO login_failures VALUES (?)", (now,))
            return True
