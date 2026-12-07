"""Authenticated editor for a fixed set of deployment settings."""

from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from dotenv import dotenv_values, set_key
from flask import abort, render_template, request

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
SECRETS = frozenset(
    key for keys in FIELDS.values() for key in keys
    if key.endswith(("_PASSWORD", "_SECRET_KEY", "_TOKEN"))
)
TURNSTILE_KEYS = FIELDS["portal"]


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
                escaped = value.replace("\\", "\\\\").replace("'", "\\'")
                set_key(staged, key, f"'{escaped}'", quote_mode="never")
            staged.chmod(0o600)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def register_environment_settings(app, csrf_token, verify_csrf, *, demo=False):
    lock = Lock()

    @app.route("/settings/environment", methods=["GET", "POST"])
    def environment_settings():
        if demo:
            abort(404)
        section = request.args.get("section", "portal")
        if section not in FIELDS:
            abort(404)
        if request.method == "POST":
            verify_csrf()
        keys = FIELDS[section]
        path = ROOT / section / ".env"
        message = error = None
        values = {}
        try:
            with lock:
                if path.exists():
                    values = dotenv_values(path, interpolate=False)
                if request.method == "POST":
                    updates = {}
                    for key in keys:
                        value = request.form.get(key, "")
                        if key in request.form.getlist("clear"):
                            updates[key] = ""
                        elif value:
                            if len(value) > 1024 or any(c in value for c in ("\r", "\n", "\0", "${")):
                                raise ValueError("Enter single-line values without variable references.")
                            updates[key] = value
                    if section == "portal":
                        desired = {**values, **updates}
                        if bool((desired.get(TURNSTILE_KEYS[0]) or "").strip()) != bool(
                            (desired.get(TURNSTILE_KEYS[1]) or "").strip()
                        ):
                            raise ValueError("Set or clear both Turnstile keys together.")
                    save_environment(path, updates)
                    values.update(updates)
                    message = "Settings saved." if updates else "No changes to save."
                    if updates:
                        app.logger.info("Operator saved %s environment settings", section)
        except ValueError as exc:
            error = str(exc)
        except (OSError, UnicodeError):
            app.logger.warning("Could not read or save %s environment settings", section)
            error = "Could not read or save settings. Check the file permissions."
        fields = [
            (key, key in SECRETS, bool(values.get(key)), "" if key in SECRETS else (values.get(key) or ""))
            for key in keys
        ]
        return render_template(
            "environment_settings.html", section=section, fields=fields,
            csrf=csrf_token(), message=message, error=error,
            fragment=request.headers.get("HX-Request") == "true",
        )
