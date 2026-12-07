"""Start the production or demo farm portal."""

import logging
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from portal.monitoring.coolbot_monitor import CoolBotMonitor
from portal.monitoring.outdoor_monitor import OutdoorMonitor
from portal.web.portal_app import create_app

if __name__ == "__main__":
    from tempfile import TemporaryDirectory
    from waitress import serve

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
            serve(create_app(data / "system.db", telemetry, demo=True), host="127.0.0.1", port=8080,
                  channel_timeout=150)
    elif not sys.argv[1:]:
        monitor = CoolBotMonitor()
        outdoor_monitor = OutdoorMonitor()
        app = create_app(read_coolbot=monitor.read, read_outdoor=outdoor_monitor.read)
        monitor.start()
        outdoor_monitor.start()
        serve(app, host="127.0.0.1", port=8080, channel_timeout=150)
    else:
        sys.exit("Usage: python main.py [--demo]")
