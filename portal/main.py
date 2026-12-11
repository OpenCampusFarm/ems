"""Start the production or demo farm portal."""

import logging
import os
import sqlite3
import sys
from pathlib import Path
from threading import Event, Thread

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from portal.monitoring.coolbot_monitor import CoolBotMonitor
from portal.monitoring.evse_monitor import EVSEMonitor
from portal.monitoring.outdoor_monitor import OutdoorMonitor
from portal.services.portal_runtime import PortalRuntime
from portal.web.portal_app import create_app

RUNTIME_PATH = "EMS_PORTAL_RUNTIME_PATH"
log = logging.getLogger(__name__)


def create_worker_app():
    runtime = PortalRuntime(Path(os.environ[RUNTIME_PATH]))
    return create_app(read_coolbot=runtime.read_coolbot, read_outdoor=runtime.read_outdoor,
                      read_evse=runtime.read_evse,
                      record_login_attempt=runtime.record_login_attempt)


def publish_readings(runtime, monitor, outdoor_monitor, evse_monitor, stop):
    previous = (None, None, None)
    while not stop.is_set():
        readings = (monitor.read(), outdoor_monitor.read(), evse_monitor.read())
        if readings != previous:
            try:
                runtime.publish(*readings)
            except sqlite3.Error:
                log.exception("[Portal] Could not share monitoring readings")
            else:
                previous = readings
        stop.wait(1)

if __name__ == "__main__":
    from tempfile import TemporaryDirectory
    from uvicorn import run

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if sys.argv[1:] == ["--demo"]:
        from portal.web.portal_demo import write_samples

        with TemporaryDirectory(prefix="campus-portal-") as directory:
            data = Path(directory)
            telemetry = data / "telemetry.db"
            write_samples(telemetry)
            run(create_app(data / "system.db", telemetry, demo=True), host="127.0.0.1", port=8080)
    elif not sys.argv[1:]:
        with TemporaryDirectory(prefix="campus-portal-runtime-") as directory:
            runtime = PortalRuntime(Path(directory) / "runtime.db")
            runtime.initialize()
            os.environ[RUNTIME_PATH] = str(runtime.path)
            monitor = CoolBotMonitor()
            outdoor_monitor = OutdoorMonitor()
            evse_monitor = EVSEMonitor()
            monitor.start()
            outdoor_monitor.start()
            evse_monitor.start()
            stop = Event()
            publisher = Thread(target=publish_readings, args=(runtime, monitor, outdoor_monitor, evse_monitor, stop),
                               name="monitor-sharing", daemon=True)
            publisher.start()
            try:
                run("portal.main:create_worker_app", factory=True, workers=2,
                    host="127.0.0.1", port=8080, access_log=False, timeout_graceful_shutdown=10)
            finally:
                stop.set()
                publisher.join()
    else:
        sys.exit("Usage: python main.py [--demo]")
