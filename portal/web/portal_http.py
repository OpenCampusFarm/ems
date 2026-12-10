"""HTTP helpers for the Portal's HTMX forms and signed sessions."""

from hashlib import sha1
from urllib.parse import parse_qsl, urlencode

from fastapi import HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.datastructures import FormData

SESSION_SECONDS = 60 * 24 * 60 * 60
PUBLIC_PATHS = {"/login", "/healthz"}


async def read_form(request: Request) -> FormData:
    if request.method != "POST":
        return FormData()
    limit = 64 * 1024 if request.url.path == "/settings/environment" else 4096
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        return FormData(parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=64))
    except ValueError as error:
        raise HTTPException(400, "Invalid form data.") from error


def portal_url(app, name, **values):
    path_keys = {"static": "path", "set_mode": "target", "download_csv": "chart"}
    path_key = path_keys.get(name)
    path_params = {path_key: values.pop(path_key)} if path_key else {}
    path = str(app.url_path_for(name, **path_params))
    query = urlencode({key: value for key, value in values.items() if value is not None})
    return f"{path}?{query}" if query else path


def register_http_middleware(app, secret_key, *, secure, turnstile_enabled):
    # Keep the existing Flask cookie signature and simple JSON payload so active
    # operators remain signed in across the server migration.
    signer = URLSafeTimedSerializer(secret_key, salt="cookie-session",
                                    signer_kwargs={"key_derivation": "hmac", "digest_method": sha1})
    cookie_options = {"secure": secure, "httponly": True, "samesite": "strict"}

    @app.middleware("http")
    async def portal_http(request, call_next):
        original = {}
        cookie = request.cookies.get("session")
        if cookie:
            try:
                decoded = signer.loads(cookie, max_age=SESSION_SECONDS)
                if isinstance(decoded, dict):
                    original = decoded
            except BadData:
                pass
        request.scope["session"] = original.copy()

        path = request.url.path
        if path not in PUBLIC_PATHS and not path.startswith("/static/") and not original.get("authenticated"):
            login = portal_url(app, "login")
            if request.headers.get("HX-Request") == "true":
                response = Response(headers={"HX-Redirect": login})
            else:
                response = RedirectResponse(login, status_code=302)
        else:
            response = await call_next(request)

        if request.session != original:
            if request.session:
                response.set_cookie("session", signer.dumps(request.session), **cookie_options,
                                    max_age=SESSION_SECONDS if request.session.get("_permanent") else None)
            else:
                response.delete_cookie("session", **cookie_options)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        turnstile = (
            " https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com"
            if turnstile_enabled and path == "/login" else ""
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'" + turnstile
            + "; object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        return response
