"""Restart the Portal when its local HTTP server stops responding."""

import http.client
import logging
import time
import xmlrpc.client

from portal.services.ems_supervisor import restart_program, service_info

CHECK_INTERVAL = 20
PROBE_TIMEOUT = 3
FAILURE_LIMIT = 3
RESTART_COOLDOWN = 120

log = logging.getLogger(__name__)


def portal_healthy():
    connection = http.client.HTTPConnection("127.0.0.1", 8080, timeout=PROBE_TIMEOUT)
    try:
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        return response.status == 204 and response.getheader("X-EMS-Health") == "portal"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def watch_portal():
    failures = 0
    watched_pid = None
    retry_at = 0.0
    log.info("Watching the Portal's local HTTP endpoint")
    while True:
        status, pid = service_info("portal")
        if status != "Running" or not pid:
            # Supervisor handles exits and startup. Leave intentionally stopped services alone.
            watched_pid = None
            failures = 0
        else:
            if pid != watched_pid:
                watched_pid = pid
                failures = 0
            if portal_healthy():
                if failures:
                    log.info("Portal HTTP check recovered (PID %s)", pid)
                failures = 0
            else:
                failures = min(failures + 1, FAILURE_LIMIT)
                if failures < FAILURE_LIMIT:
                    log.warning("Portal HTTP check failed (%s/%s, PID %s)", failures, FAILURE_LIMIT, pid)
                elif time.monotonic() >= retry_at and service_info("portal") == ("Running", pid):
                    log.warning("Portal HTTP check repeatedly failed; restarting PID %s", pid)
                    try:
                        restart_program("portal")
                    except (OSError, http.client.HTTPException, xmlrpc.client.Error):
                        log.exception("Could not restart the Portal")
                    retry_at = time.monotonic() + RESTART_COOLDOWN
                    failures = 0
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    watch_portal()
