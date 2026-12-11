import csv
import fcntl
import hmac
import io
import json
import logging
import os
import secrets
import sqlite3
import time
from collections import deque
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from xmlrpc.client import Error as RPCError

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException as RouteError, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.datastructures import FormData
from sqlalchemy.exc import SQLAlchemyError

from portal.monitoring.coolbot_monitor import STALE_SECONDS
from portal.monitoring.evse_monitor import EVSE_STALE_SECONDS, evse_badge
from portal.monitoring.pi_monitor import PiMonitor
from portal.services.ems_supervisor import restart_program, service_info, service_status
from portal.web.environment_settings import register_environment_settings
from portal.web.portal_http import portal_url, read_form, register_http_middleware

from core.devices.fan_status import read_auto_fan_status
from portal.monitoring.power_chart import (
    CARBON_VIEW, DEFAULT_PERIOD, EGAUGE_VIEW, FARM_TIME, GAP, OVERVIEW_VIEW, PERIODS, SOLARK_VIEWS,
    build_chart, chart_buckets, max_history_period,
)
from core.database.system_settings import (
    COOLBOT_MAX_F, COOLBOT_MIN_F, DATABASE, EV_MAX_A, EV_MIN_A, MODES, RESTART_MODES, edit_ev_current,
    ev_control_lock, mark_applied, read_state, save_coolbot_targets, save_mode,
)
from core.database.telemetry_store import (
    LEGACY_TELEMETRY, TELEMETRY_DB, numeric, read_dashboard, read_egauge_snapshots,
    read_equipment_carbon, read_equipment_carbon_start, read_power_history_start,
    read_solark_workdata,
)

log = logging.getLogger(__name__)
CONTROL_LABELS = {"fan": "Fan mode", "charging_policy": "Charging policy", "coolbot": "CoolBot mode"}


def control_mode_label(target, mode):
    if (target, mode) == ("coolbot", "off"):
        return "Manual"
    return {"pid": "PID", "lqr_chronos": "LQR + Chronos", "mpc": "MPC"}.get(mode, mode.title())


def diagnostic_field(key):
    name, _, register = key.rpartition("/")
    label, _, unit = name[:-1].rpartition("(") if name.endswith(")") else (name, "", "")
    return label, unit, register


def chart_csv(rows, period, view):
    columns = [(key, f"{label} ({view.unit})" if view.unit else label) for key, label in view.series.items()]
    if view is CARBON_VIEW:
        columns.extend((f"{key}_lb", f"{label} (lb)") for key, label in view.series.items())

    def timestamp(value):
        return datetime.fromtimestamp(value, FARM_TIME).isoformat(timespec="seconds")

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    time_columns = ["timestamp_et"]
    if period.bucket:
        time_columns.extend(("interval_start_et", "interval_end_et"))
    writer.writerow([*time_columns, *(label for _, label in columns)])
    for row in rows:
        values = [row.get(key) for key, _ in columns]
        if not any(numeric(value) for value in values):
            continue
        times = [timestamp(row["ts"])]
        if period.bucket:
            times.extend((timestamp(row["bucket_start"]), timestamp(row["bucket_end"])))
        writer.writerow([*times, *(value if numeric(value) else "" for value in values)])
    return output.getvalue()


def create_app(database=DATABASE, telemetry=TELEMETRY_DB, demo=False, *,
               legacy=LEGACY_TELEMETRY, read_coolbot=None, read_outdoor=None, read_pi=None, read_evse=None,
               record_login_attempt=None):
    portal_dir = Path(__file__).resolve().parents[1]
    load_dotenv(portal_dir / ".env")

    app = FastAPI(default_response_class=HTMLResponse, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=portal_dir / "static"), name="static")
    templates = Environment(loader=FileSystemLoader(portal_dir / "templates"),
                            autoescape=select_autoescape())

    def url_for(name, **values):
        return portal_url(app, name, **values)

    templates.globals["url_for"] = url_for

    def render_template(name, **context):
        return templates.get_template(name).render(**context)
    username = os.environ.get("PORTAL_USERNAME", "campusfarm")
    password = os.environ.get("PORTAL_PASSWORD", "")
    secret_key = os.environ.get("PORTAL_SECRET_KEY", "")
    valid_secret = len(secret_key) >= 32 and not secret_key.startswith("replace-with-")
    if demo:
        from portal.web.portal_demo import sample_coolbot, sample_evse, sample_outdoor, sample_pi

        if read_coolbot is None:
            read_coolbot = sample_coolbot
        if read_outdoor is None:
            read_outdoor = sample_outdoor
        if read_evse is None:
            read_evse = sample_evse
        if read_pi is None:
            read_pi = sample_pi
        if not password or password.startswith("replace-with-"):
            username, password = "operator", "farm-preview"
        # A configured preview stays signed in across restarts with its own signing key.
        secret_key = (
            hmac.digest(secret_key.encode(), b"farm-portal-preview", "sha256").hex()
            if valid_secret else secrets.token_hex(32)
        )
    elif not password or password.startswith("replace-with-") or not valid_secret:
        raise RuntimeError(
            "Set PORTAL_PASSWORD and a random PORTAL_SECRET_KEY of at least 32 characters in portal/.env"
        )
    if not demo:
        from core.devices.evse_client import clear_manual_override, set_charging
        if read_pi is None:
            read_pi = PiMonitor(telemetry.parent).read

    turnstile_site_key = "" if demo else os.getenv("PORTAL_TURNSTILE_SITE_KEY", "").strip()
    turnstile_secret_key = "" if demo else os.getenv("PORTAL_TURNSTILE_SECRET_KEY", "").strip()
    if bool(turnstile_site_key) != bool(turnstile_secret_key):
        raise RuntimeError("Configure both Portal Turnstile keys.")
    turnstile_hostname = os.getenv("PORTAL_TURNSTILE_HOSTNAME", "farm.shian.fun")
    if record_login_attempt is None:
        attempts = deque()
        login_lock = Lock()

        def record_login_attempt(valid):
            with login_lock:
                now = time.monotonic()
                while attempts and now - attempts[0] >= 60:
                    attempts.popleft()
                if len(attempts) >= 8:
                    return False
                if valid:
                    attempts.clear()
                else:
                    attempts.append(now)
                return True

    register_http_middleware(app, secret_key, secure=not demo, turnstile_enabled=bool(turnstile_site_key))

    def csrf_token(request):
        if "csrf" not in request.session:
            request.session["csrf"] = secrets.token_urlsafe(32)
        return request.session["csrf"]

    def verify_csrf(request, form):
        if not hmac.compare_digest(csrf_token(request).encode(), form.get("csrf", "").encode()):
            raise RouteError(403)

    def login_page(request, error=None, status=200):
        return HTMLResponse(render_template("login.html", csrf=csrf_token(request), demo=demo, error=error,
                                            turnstile_site_key=turnstile_site_key), status_code=status)

    @app.get("/healthz")
    def health_check():
        return Response(status_code=204, headers={"X-EMS-Health": "portal"})

    @app.get("/login")
    @app.post("/login")
    def login(request: Request, form: FormData = Depends(read_form)):
        error = None
        if request.method == "POST":
            verify_csrf(request, form)
            if turnstile_site_key:
                token = form.get("cf-turnstile-response", "")
                if not token or len(token) > 2048:
                    return login_page(request, "Complete the verification and try again.", 400)
                try:
                    result = requests.post(
                        "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                        data={"secret": turnstile_secret_key, "response": token},
                        timeout=5,
                    )
                    result.raise_for_status()
                    verification = result.json()
                except (requests.RequestException, ValueError):
                    log.warning("[Portal] Turnstile verification unavailable")
                    return login_page(request, "Verification is temporarily unavailable. Try again.", 503)
                if (not isinstance(verification, dict) or verification.get("success") is not True
                        or verification.get("hostname") != turnstile_hostname
                        or verification.get("action") != "login"):
                    return login_page(request, "Verification did not pass. Try again.", 400)
            valid_user = hmac.compare_digest(form.get("username", "").encode(), username.encode())
            valid_password = hmac.compare_digest(form.get("password", "").encode(), password.encode())
            valid = valid_user and valid_password
            try:
                allowed = record_login_attempt(valid)
            except sqlite3.Error:
                log.exception("[Portal] Shared login limiter unavailable")
                return login_page(request, "Sign in is temporarily unavailable. Try again.", 503)
            if not allowed:
                return login_page(request, "Too many attempts. Try again in one minute.", 429)
            if valid:
                request.session.clear()
                request.session["authenticated"] = True
                request.session["_permanent"] = True
                csrf_token(request)
                log.info("[Portal] Operator signed in")
                return RedirectResponse(url_for("index"), status_code=303)
            log.warning("[Portal] Sign-in rejected")
            error = "Check your username and password."
        return login_page(request, error)

    @app.post("/logout")
    def logout(request: Request, form: FormData = Depends(read_form)):
        verify_csrf(request, form)
        request.session.clear()
        log.info("[Portal] Operator signed out")
        return RedirectResponse(url_for("login"), status_code=303)

    def auto_fan_label(pid):
        on = read_auto_fan_status(pid) if pid else None
        if on is None:
            return "Auto · Status unavailable"
        return "Auto · On" if on else "Auto · Off"

    @app.get("/fan/status", response_class=PlainTextResponse)
    def fan_auto_status():
        if demo:
            return "Auto · Off"
        status, pid = service_info("fan")
        return auto_fan_label(pid if status == "Running" else None)

    def controller_cards(request, message=None, error=None, *, current_only=False):
        try:
            state = read_state(database)
        except (OSError, ValueError, SQLAlchemyError):
            log.exception("[Portal] Unable to read controller settings")
            state = None
            error = "Controller settings are unavailable. Check system.db."
        return render_template("ev_current.html" if current_only else "controls.html",
                               state=state, modes=MODES, demo=demo, mode_label=control_mode_label,
                               fan_status=fan_auto_status() if not current_only and state and state["fan"] == "auto" else None,
                               coolbot_min=COOLBOT_MIN_F, coolbot_max=COOLBOT_MAX_F,
                               ev_min=EV_MIN_A, ev_max=EV_MAX_A,
                               csrf=csrf_token(request), message=message, error=None if current_only else error,
                               current_error=error if current_only else None)

    def dashboard_page(request, controls, *, reboot_message=None):
        ems_service = "Preview" if demo else service_status("ems")
        chart_keys = ("range", "overview_range", "solark_range", "egauge_range", "carbon_range", "view")
        chart_query = {key: request.query_params[key] for key in chart_keys if key in request.query_params}
        monitoring_html = render_monitoring(
            request, reboot_message=reboot_message, ems_service=ems_service, controls=controls,
        )
        return render_template("index.html", monitoring=monitoring_html,
                               demo=demo, csrf=csrf_token(request), ems_service=ems_service,
                               reboot_url=url_for("reboot_ems", **chart_query))

    def controls_response(request, message=None, error=None):
        cards = controller_cards(request, message, error)
        if request.headers.get("HX-Request") == "true":
            return cards
        return dashboard_page(request, cards)

    @app.get("/")
    def index(request: Request):
        return dashboard_page(request, controller_cards(request))

    @app.post("/ems/reboot")
    def reboot_ems(request: Request, form: FormData = Depends(read_form)):
        verify_csrf(request, form)
        message = "EMS service restarted."
        try:
            with database.with_name(database.name + ".lock").open("a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if demo or service_status("ems") != "Running":
                    message = "EMS service must be running to restart it."
                else:
                    restart_program("ems")
                    log.info("[Portal] EMS service restarted by operator")
        except BlockingIOError:
            message = "A service change is in progress. Try again shortly."
        except (OSError, ValueError, HTTPException, RPCError):
            log.exception("[Portal] Unable to restart EMS")
            message = "Could not confirm the EMS restart. Check the service status."

        if request.headers.get("HX-Request") == "true":
            return render_monitoring(request, reboot_message=message)
        return dashboard_page(request, controller_cards(request), reboot_message=message)

    @app.post("/coolbot/targets")
    def set_coolbot_targets(request: Request, form: FormData = Depends(read_form)):
        verify_csrf(request, form)
        try:
            clean_f = int(form.get("clean_f", ""))
            other_f = int(form.get("other_f", ""))
        except ValueError:
            return controls_response(request, error="Enter both CoolBot temperatures in whole degrees Fahrenheit.")
        try:
            save_coolbot_targets(clean_f, other_f, database)
        except ValueError as error:
            return controls_response(request, error=str(error))
        except (OSError, SQLAlchemyError):
            log.exception("[Portal] Unable to save CoolBot targets")
            return controls_response(request, error="Could not save the CoolBot targets.")
        log.info("[Portal] CoolBot targets saved: clean=%d°F, otherwise=%d°F", clean_f, other_f)
        return controls_response(request, message="CoolBot targets saved. Auto uses them on the next EMS cycle.")

    @app.post("/mode/{target}")
    def set_mode(target: str, request: Request, form: FormData = Depends(read_form)):
        mode = form.get("mode")
        if target == "charging_policy" and mode == "manual":
            verify_csrf(request, form)
            error = request_ev_current(EV_MAX_A)
            if error:
                return controls_response(request, error=error)
            return controls_response(request, message=f"Manual charging requested at {EV_MAX_A} A.")
        if target not in MODES or mode not in MODES[target]:
            raise RouteError(400)
        verify_csrf(request, form)
        label = CONTROL_LABELS[target]
        display_mode = control_mode_label(target, mode)

        try:
            with database.with_name(database.name + ".lock").open("a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not save_mode(target, mode, database):
                    return controls_response(request, message=f"{label} is already set to {display_mode}.")
                if target in RESTART_MODES:
                    try:
                        if not demo:
                            restart_program("ems" if target == "charging_policy" else target)
                        mark_applied(target, database)
                    except (OSError, ValueError, HTTPException, RPCError, SQLAlchemyError):
                        log.exception("[Portal] Unable to apply %s %s", label, mode)
                        return controls_response(request, error=f"{label} was saved. The process change could not be confirmed. Retry to apply it.")
        except BlockingIOError:
            return controls_response(request, error="A mode change is in progress. Try again shortly.")
        except (OSError, SQLAlchemyError):
            log.exception("[Portal] Unable to save %s %s", label, mode)
            return controls_response(request, error=f"Could not save {label.lower()}.")
        log.info("[Portal] %s applied: %s", label, mode)
        if target == "coolbot" and mode == "auto":
            return controls_response(request, message="CoolBot Auto selected. The EMS uses your targets on its next cycle.")
        return controls_response(request, message=f"{label} applied: {display_mode}.")

    def request_ev_current(amps):
        try:
            with database.with_name(database.name + ".lock").open("a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with ev_control_lock(database):
                    with edit_ev_current(amps, database):
                        if not demo:
                            set_charging(amps > 0, amps)
                            try:
                                clear_manual_override()
                            except requests.RequestException:
                                log.exception("[Portal] OpenEVSE accepted %d A but override release was not confirmed", amps)
                                return "Request saved. Could not confirm that the OpenEVSE Manual override cleared."
            log.info("[Portal] Manual EV charging requested %d A", amps)
        except BlockingIOError:
            return "A mode change is in progress. Try again shortly."
        except (requests.RequestException, OSError, SQLAlchemyError):
            log.exception("[Portal] Could not confirm manual EV current")
            return "Could not confirm the charging current. Check OpenEVSE and try again."
        except ValueError as exc:
            return str(exc)
        return None

    @app.post("/charging/current")
    def set_ev_current(request: Request, form: FormData = Depends(read_form)):
        verify_csrf(request, form)
        mode = form.get("mode")
        if mode == "pause":
            error = request_ev_current(0)
        elif mode == "minimum":
            error = request_ev_current(EV_MIN_A)
        else:
            try:
                amps = int(form.get("amps", ""))
            except ValueError:
                error = f"Choose a current between {EV_MIN_A} and {EV_MAX_A} A."
            else:
                error = request_ev_current(amps)
        if request.headers.get("HX-Request") == "true":
            return controller_cards(request, error=error, current_only=True)
        return controls_response(request, error=error)

    def read_chart(range_key, view, now, *, meter_cache=None):
        legacy_path = None if demo else legacy
        period = PERIODS[range_key]
        if range_key == "max":
            if view is CARBON_VIEW:
                first = read_equipment_carbon_start(telemetry, now)
            else:
                first = read_power_history_start(telemetry, legacy_path, now, view.series)
            period = max_history_period(first, now)
        start = now - period.duration
        buckets = chart_buckets(start, now, period.bucket)
        if view is CARBON_VIEW:
            return period, read_equipment_carbon(telemetry, start, now, buckets), {}
        if meter_cache is None:
            meter_cache = {}
        if period not in meter_cache:
            meter_cache[period] = read_dashboard(telemetry, legacy_path, start, now, buckets)
        latest, rows = meter_cache[period]
        return period, rows, latest

    def selected_solark_view(request):
        view = request.query_params.get("view", "power")
        return view if view in SOLARK_VIEWS else "power"

    @app.get("/monitoring/{chart}.csv")
    def download_csv(chart: str, request: Request):
        range_key = request.query_params.get("range", DEFAULT_PERIOD)
        if range_key not in PERIODS:
            raise RouteError(400, "Unknown chart time range.")
        now = time.time()
        view_key = selected_solark_view(request) if chart == "solark" else None
        try:
            if view_key is not None:
                name, view = f"solark-{view_key}", SOLARK_VIEWS[view_key]
            else:
                exports = {
                    "overview": ("farm-overview", OVERVIEW_VIEW),
                    "egauge": ("egauge", EGAUGE_VIEW),
                    "carbon": ("estimated-co2-avoided", CARBON_VIEW),
                }
                if chart not in exports:
                    raise RouteError(404)
                name, view = exports[chart]
            period, rows, _ = read_chart(range_key, view, now)
        except (OSError, SQLAlchemyError, ValueError):
            log.exception("[Portal] Could not export %s chart", chart)
            raise RouteError(503, "Telemetry is temporarily unavailable.")

        duration = period.label.lower().replace(" ", "-")
        return Response(chart_csv(rows, period, view), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}-{duration}.csv"'})

    def render_monitoring(request, *, reboot_message=None, ems_service=None, controls=None):
        shared_range = request.query_params.get("range", DEFAULT_PERIOD)
        if shared_range not in PERIODS:
            shared_range = DEFAULT_PERIOD
        ranges = {}
        for chart in ("overview", "solark", "egauge", "carbon"):
            selected = request.query_params.get(f"{chart}_range", shared_range)
            ranges[chart] = selected if selected in PERIODS else shared_range
        selected_view = selected_solark_view(request)
        solark_view = SOLARK_VIEWS[selected_view]
        now = time.time()
        chart_periods = {chart: PERIODS[key] for chart, key in ranges.items()}
        unavailable = False
        latest = {}
        meter_rows = {}
        meter_cache = {}
        meter_views = {"overview": OVERVIEW_VIEW, "egauge": EGAUGE_VIEW, "solark": solark_view}
        for chart, view in meter_views.items():
            try:
                chart_periods[chart], meter_rows[chart], sample = read_chart(
                    ranges[chart], view, now, meter_cache=meter_cache,
                )
                if not latest:
                    latest = sample
            except (OSError, SQLAlchemyError):
                log.exception("[Portal] Could not read telemetry")
                meter_rows[chart] = []
                unavailable = True
        try:
            chart_periods["carbon"], carbon_rows, _ = read_chart(ranges["carbon"], CARBON_VIEW, now)
        except (OSError, SQLAlchemyError):
            log.exception("[Portal] Could not read carbon estimates")
            carbon_rows = []
        carbon_totals = {}
        for key in CARBON_VIEW.series:
            field = f"{key}_lb"
            values = [row[field] for row in carbon_rows if numeric(row[field])]
            carbon_totals[key] = sum(values) if values else None
        diagnostics_time = None
        diagnostics = {}
        try:
            diagnostics_time, diagnostics = read_solark_workdata(telemetry, now)
        except (OSError, SQLAlchemyError, ValueError):
            log.exception("[Portal] Could not read Sol-Ark diagnostics")
        egauge_details = {}
        try:
            for source, (stamp, readings) in read_egauge_snapshots(telemetry).items():
                formatted_time = datetime.fromtimestamp(stamp, FARM_TIME).strftime("%b %d, %H:%M")
                egauge_details[source] = (formatted_time, readings, now - stamp > GAP)
        except (OSError, SQLAlchemyError, ValueError):
            log.exception("[Portal] Could not read eGauge details")
        fields = {key: diagnostic_field(key) for key in diagnostics}
        status = json.loads(latest.get("solark_status") or "{}")
        coolbot = read_coolbot() if read_coolbot else None
        coolbot_room_read = (
            datetime.fromtimestamp(coolbot.room_ts, FARM_TIME)
            if coolbot and coolbot.room_ts is not None else None
        )
        coolbot_last_read = (
            datetime.fromtimestamp(coolbot.ts, FARM_TIME).strftime("%b %d, %H:%M")
            if coolbot and coolbot.ts is not None and now - coolbot.ts > STALE_SECONDS
            else None
        )
        coolbot_online = None
        if coolbot and coolbot.status_ts is not None and now - coolbot.status_ts <= STALE_SECONDS:
            coolbot_online = coolbot.hw_online
        query = {f"{chart}_range": key for chart, key in ranges.items()}
        query["view"] = selected_view

        def chart_url(endpoint, **changes):
            return url_for(endpoint, **{**query, **changes})

        def range_url(endpoint, chart, key):
            return chart_url(endpoint, **{f"{chart}_range": key})

        fan_service, fan_pid = ("Preview", None) if demo else service_info("fan")
        fan_mode_label = None
        coolbot_target_label = None
        if fan_service == "Running" or coolbot_online is True:
            try:
                settings = read_state(database)
            except (OSError, ValueError, SQLAlchemyError):
                log.exception("[Portal] Unable to read controller settings for service status")
                settings = None
            if fan_service == "Running":
                fan_mode = settings["fan"] if settings else None
                fan_mode_label = "Mode unavailable"
                if fan_mode:
                    fan_mode_label = auto_fan_label(fan_pid) if fan_mode == "auto" else fan_mode.title()
            if coolbot_online is True:
                coolbot_target_label = "Setpoint unavailable"
                if settings and settings["coolbot"] == "off":
                    coolbot_target_label = "Manual"
                elif (settings and numeric(coolbot.setpoint_f) and coolbot.ts is not None
                      and now - coolbot.ts <= STALE_SECONDS):
                    clean = abs(coolbot.setpoint_f - settings["coolbot_clean_f"]) <= 0.1
                    otherwise = abs(coolbot.setpoint_f - settings["coolbot_other_f"]) <= 0.1
                    if clean and otherwise:
                        coolbot_target_label = "Auto · Clean / Otherwise"
                    elif clean:
                        coolbot_target_label = "Auto · Clean"
                    elif otherwise:
                        coolbot_target_label = "Auto · Otherwise"
                    else:
                        coolbot_target_label = "Setpoint differs from targets"

        update_header = ems_service is None and request.headers.get("HX-Request") == "true"
        if ems_service is None:
            ems_service = "Preview" if demo else service_status("ems")
        outdoor = read_outdoor() if read_outdoor else None
        evse = read_evse() if read_evse else None
        if evse is not None and now - evse.ts > EVSE_STALE_SECONDS:
            evse = None
        evse_label, evse_badge_class = evse_badge(evse)
        return render_template(
            "monitoring.html", latest=latest, controls=controls,
            overview=build_chart(meter_rows["overview"], now, chart_periods["overview"], OVERVIEW_VIEW),
            overview_view=OVERVIEW_VIEW,
            solark=build_chart(meter_rows["solark"], now, chart_periods["solark"], solark_view), solark_view=solark_view,
            egauge=build_chart(meter_rows["egauge"], now, chart_periods["egauge"], EGAUGE_VIEW),
            egauge_view=EGAUGE_VIEW, egauge_details=egauge_details,
            carbon=build_chart(carbon_rows, now, chart_periods["carbon"], CARBON_VIEW), carbon_view=CARBON_VIEW,
            carbon_totals=carbon_totals,
            selected_view=selected_view, diagnostics=diagnostics,
            solark_power_series=SOLARK_VIEWS["power"].series,
            fields=fields, solark_status=status,
            diagnostics_time=(datetime.fromtimestamp(diagnostics_time, FARM_TIME).strftime("%b %d, %H:%M")
                              if diagnostics_time is not None else None),
            periods=PERIODS, ranges=ranges, chart_periods=chart_periods, unavailable=unavailable,
            chart_url=chart_url, range_url=range_url,
            last_sample=datetime.fromtimestamp(latest["ts"], FARM_TIME).strftime("%b %d, %H:%M")
            if latest else None,
            stale=bool(latest and now - latest["ts"] > GAP),
            coolbot=coolbot, coolbot_last_read=coolbot_last_read, coolbot_online=coolbot_online,
            coolbot_room_read=coolbot_room_read,
            outdoor=outdoor,
            outdoor_read_at=datetime.fromtimestamp(outdoor.ts, FARM_TIME) if outdoor else None,
            evse_label=evse_label, evse_badge_class=evse_badge_class,
            evse_current=evse.current_a if evse else None,
            evse_read_at=datetime.fromtimestamp(evse.ts, FARM_TIME) if evse and numeric(evse.current_a) else None,
            pi=read_pi(),
            ems_service=ems_service, update_header=update_header,
            fan_service=fan_service, fan_mode_label=fan_mode_label,
            coolbot_target_label=coolbot_target_label, reboot_message=reboot_message, csrf=csrf_token(request),
            numeric=numeric,
        )

    @app.get("/monitoring")
    def monitoring(request: Request):
        return render_monitoring(request)

    register_environment_settings(app, csrf_token, verify_csrf, render_template, demo=demo)

    log.info("[Portal] Initialized in %s mode", "demo" if demo else "production")
    return app
