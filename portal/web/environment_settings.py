"""Authenticated editor for a fixed set of deployment settings."""

import fcntl
import logging
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import dotenv_values, set_key
from dotenv.parser import parse_stream
from fastapi import Depends, HTTPException, Request
from starlette.datastructures import FormData

from portal.web.portal_http import read_form

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
FIELDS = {
    "core": (
        "WT_USERNAME", "WT_PASSWORD", "WT_REGION", "SIT_EMAIL", "SIT_PASSWORD",
        "SOLARK_USERNAME", "SOLARK_PASSWORD", "SOLARK_PLANT_ID",
        "OPENEVSE_USER", "OPENEVSE_PASSWORD", "OPENEVSE_CLAIM_ID",
        "EGAUGE_METER_NAME", "EGAUGE_USER", "EGAUGE_PASSWORD",
        "CF_DATA_TOKEN", "POWER_PUBLISH_INTERVAL", "PUBLISH_CARBON",
        "CARBON_PUBLISH_MINUTES", "CARBON_FAN_POWER_W", "CARBON_START_EV_SOC_PERCENT",
    ),
    "portal": ("PORTAL_TURNSTILE_SITE_KEY", "PORTAL_TURNSTILE_SECRET_KEY"),
}
TURNSTILE_KEYS = FIELDS["portal"]


def quote_value(value):
    if not value:
        return ""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def parse_editor(source, keys):
    updates = {}
    for number, line in enumerate(source.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        binding = next(parse_stream(StringIO(line)), None)
        if binding is None or binding.error or binding.value is None:
            raise ValueError(f"Line {number} must use KEY=value.")
        key, value = binding.key, binding.value
        if key not in keys:
            raise ValueError(f"Line {number} contains a setting that cannot be edited here.")
        if key in updates:
            raise ValueError(f"Line {number} repeats a setting.")
        if len(value) > 1024 or any(c in value for c in ("\r", "\n", "\0", "${")):
            raise ValueError(f"Line {number} must use a single-line value without variable references.")
        updates[key] = value
    return updates


def save_environment(path, updates):
    if not updates:
        return
    original = path.read_bytes() if path.exists() else b""
    with NamedTemporaryFile(dir=path.parent, prefix=".env-save-", delete=False) as temp:
        staged = Path(temp.name)
        try:
            temp.write(original)
            temp.flush()
            for key, value in updates.items():
                set_key(staged, key, quote_value(value), quote_mode="never")
            staged.chmod(0o600)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def register_environment_settings(app, csrf_token, verify_csrf, render_template, *, demo=False):
    @app.get("/settings/environment")
    @app.post("/settings/environment")
    def environment_settings(request: Request, form: FormData = Depends(read_form)):
        if demo:
            raise HTTPException(404)
        section = request.query_params.get("section", "portal")
        if section not in FIELDS:
            raise HTTPException(404)
        source = None
        if request.method == "POST":
            verify_csrf(request, form)
            source = form.get("environment", "")
        keys = FIELDS[section]
        path = ROOT / section / ".env"
        message = error = None
        values = {}
        try:
            with path.with_name(".env.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if path.exists():
                    values = dotenv_values(path, interpolate=False)
                if source is not None:
                    updates = {key: value for key, value in parse_editor(source, keys).items()
                               if value != (values.get(key) or "")}
                    if section == "portal":
                        desired = {**values, **updates}
                        if bool((desired.get(TURNSTILE_KEYS[0]) or "").strip()) != bool(
                            (desired.get(TURNSTILE_KEYS[1]) or "").strip()
                        ):
                            raise ValueError("Set or clear both Turnstile keys together.")
                    save_environment(path, updates)
                    values.update(updates)
                    source = None
                    message = "Settings saved." if updates else "No changes to save."
                    if updates:
                        log.info("Operator saved %s environment settings", section)
        except ValueError as exc:
            error = str(exc)
        except (OSError, UnicodeError):
            log.warning("Could not read or save %s environment settings", section)
            error = "Could not read or save settings. Check the file permissions."
        if source is None:
            source = "\n".join(f"{key}={quote_value(values.get(key) or '')}" for key in keys)
        return render_template(
            "environment_settings.html", section=section, source=source,
            csrf=csrf_token(request), message=message, error=error,
            fragment=request.headers.get("HX-Request") == "true",
        )
