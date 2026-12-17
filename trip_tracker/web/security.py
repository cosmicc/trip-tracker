"""Browser authentication request boundaries and safe post-login navigation."""

import json
import re
import secrets
from urllib.parse import parse_qsl

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from trip_tracker.config import PRODUCTION_ENVIRONMENTS, Settings, get_settings

# Mirror the proxy limits. Check the actual stream even when Content-Length is missing.
LOGIN_BODY_LIMIT = 16 * 1024
PASSKEY_BODY_LIMIT = 64 * 1024
_FORM = "application/x-www-form-urlencoded"
_JSON = "application/json"
_SESSION_ACTIONS = {"/logout", "/session/activity"}
_RESTORE_ACTIONS = {"/diagnostics/restore", "/diagnostics/automatic-backups/restore"}
_PAGINATION_FIELDS = {
    "/waypoints": {"page"},
    "/diagnostics": {
        "owntracks_page",
        "state_changes_page",
        "login_successes_page",
        "login_failures_page",
        "cloudflare_blocks_page",
    },
}
_RETURN_PAGES = {"/", "/trips", "/sites", *_PAGINATION_FIELDS}


def _valid_month_query(fields: dict[str, str]) -> bool:
    """Validate the two month-picker formats accepted by the trips page."""

    if fields.keys() == {"selected_month"}:
        year, _, month = fields["selected_month"].partition("-")
        if len(month) != 2:
            return False
    elif fields.keys() == {"year", "month"}:
        year, month = fields["year"], fields["month"]
    else:
        return False
    # The report also computes the first day of the following month.
    return bool(
        re.fullmatch("[0-9]{4}", year)
        and 1 <= int(year) <= 9998
        and re.fullmatch("0?[1-9]|1[0-2]", month)
    )


def valid_next_path(value: str | None) -> str:
    """Allow only known page paths and their numeric navigation parameters.

    Avoid passing arbitrary URL syntax between Python, redirect headers and browser
    JavaScript. No login return destination needs escapes, a fragment or free text.
    """

    if not value or len(value) > 256:
        return "/"
    path, _, query = value.partition("?")
    if path not in _RETURN_PAGES:
        return "/"
    if not query:
        return path
    if not re.fullmatch("[a-z0-9_=&-]+", query):
        return "/"
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=5)
    except ValueError:
        return "/"
    fields = dict(pairs)
    if len(fields) != len(pairs):
        return "/"
    if path == "/trips":
        return value if _valid_month_query(fields) else "/"
    allowed = _PAGINATION_FIELDS.get(path, set())
    if fields.keys() <= allowed and all(
        re.fullmatch("[1-9][0-9]{0,8}", n) for n in fields.values()
    ):
        return value
    return "/"


def _auth_media_type(path: str) -> str | None:
    """Identify only the small browser sign-in and credential-management actions."""

    if path in _SESSION_ACTIONS or path == "/login" or path.startswith("/diagnostics/sessions/"):
        return _FORM
    if path.startswith("/passkeys/login/"):
        return _JSON
    if path.startswith("/diagnostics/passkeys/"):
        return _FORM if path.endswith("/delete") else _JSON
    return None


def _same_origin(headers: Headers, scheme: str, production: bool) -> bool:
    """Check the browser's origin against the target host, including nondefault ports."""

    sites = headers.getlist("sec-fetch-site")
    if sites and sites != ["same-origin"]:
        return False
    origins = headers.getlist("origin")
    if not origins:
        return not production
    hosts = headers.getlist("host")
    if len(origins) != 1 or len(hosts) != 1:
        return False
    host = hosts[0].lower()
    if not re.fullmatch(r"(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?", host):
        return False
    # TLS terminates before the app in production. Forwarding headers must never
    # select which cross-origin requests are authorized.
    expected_scheme = "https" if production else scheme
    host = host.removesuffix(":443" if expected_scheme == "https" else ":80")
    return origins[0].lower() == f"{expected_scheme}://{host}"


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous field selection in either form or JSON input."""

    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate fields")
    return fields


def credential_json_object(text: str) -> dict:
    """Check both JSON requests and assertions embedded in a native form POST."""

    payload = json.loads(text, object_pairs_hook=_unique_fields)
    if not isinstance(payload, dict):
        raise ValueError("Expected object")
    # Reject lone escaped surrogates and non-finite numbers before a
    # credential or audit field reaches a UTF-8 database or verifier.
    json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return payload


def _validate_body(body: bytes, media_type: str) -> None:
    """Reject malformed payloads without reflecting submitted values in errors."""

    try:
        if media_type == _JSON:
            credential_json_object(body.decode("utf-8"))
        else:
            if re.search(rb"%(?![0-9a-fA-F]{2})", body):
                raise ValueError("Bad form escape")
            pairs = parse_qsl(
                body.decode("ascii"),
                keep_blank_values=True,
                strict_parsing=True,
                errors="strict",
                max_num_fields=16,
            )
            _unique_fields(pairs)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400) from exc


async def _bounded_receive(
    receive: Receive,
    headers: Headers,
    path: str,
    media_type: str,
) -> Receive:
    """Read a bounded request once, then replay its exact bytes to the framework."""

    limit = LOGIN_BODY_LIMIT if path == "/login" else PASSKEY_BODY_LIMIT
    lengths = headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not re.fullmatch("[0-9]{1,16}", lengths[0]):
            raise HTTPException(400)
        if int(lengths[0]) > limit:
            raise HTTPException(413)
    types = headers.getlist("content-type")
    if types or path not in _SESSION_ACTIONS:
        if len(types) != 1 or types[0].partition(";")[0].strip().lower() != media_type:
            raise HTTPException(415)
    if headers.getlist("content-encoding") not in ([], ["identity"]):
        raise HTTPException(415)

    data = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ClientDisconnect()
        chunk = message.get("body", b"")
        if len(data) + len(chunk) > limit:
            raise HTTPException(413)
        data.extend(chunk)
        if not message.get("more_body", False):
            break
    if lengths and len(data) != int(lengths[0]):
        raise HTTPException(400)
    if data and not types:
        raise HTTPException(415)
    body = bytes(data)
    _validate_body(body, media_type)
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


def _secure_headers(headers: MutableHeaders, nonce: str, production: bool) -> None:
    """Use a fresh nonce for inline scripts and styles on authentication pages."""

    policy = "base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'"
    if nonce:
        policy += (
            f"; default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'"
            "; img-src 'self' data:; connect-src 'self'; manifest-src 'self'; worker-src 'self'"
        )
    headers["Content-Security-Policy"] = policy
    headers["Cache-Control"] = "no-store"
    headers["Referrer-Policy"] = "same-origin"
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    if production:
        headers["Strict-Transport-Security"] = "max-age=31536000"


class BrowserSecurityMiddleware:
    """Apply authentication protections before FastAPI parses browser submissions."""

    def __init__(self, app: ASGIApp, settings: Settings | None = None) -> None:
        self.app = app
        environment = (settings or get_settings()).app_env.strip().casefold()
        self.production = environment in PRODUCTION_ENVIRONMENTS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bypass non-HTTP and API traffic entirely, including OwnTracks retries."""

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Match mounted ASGI apps and trailing slash redirects as the router does.
        # A regex end anchor can also match immediately before a final newline.
        path = scope["path"]
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        path = path.rstrip("/\n") or "/"
        if path == "/api" or path.startswith("/api/"):
            await self.app(scope, receive, send)
            return
        media_type = _auth_media_type(path)
        sensitive = media_type is not None or path == "/diagnostics"
        nonce = secrets.token_urlsafe(24) if sensitive else ""
        scope.setdefault("state", {})["csp_nonce"] = nonce

        async def send_secure(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if sensitive or headers.get("content-type", "").startswith("text/html"):
                    _secure_headers(headers, nonce, self.production)
            await send(message)

        if scope["method"] == "POST" and (media_type or path in _RESTORE_ACTIONS):
            headers = Headers(scope=scope)
            try:
                if not _same_origin(headers, scope.get("scheme", "http"), self.production):
                    raise HTTPException(403)
                # Backup restores need an origin check but keep their upload policy.
                if media_type:
                    receive = await _bounded_receive(receive, headers, path, media_type)
            except ClientDisconnect:
                return
            except HTTPException as exc:
                error = JSONResponse({"error": "Invalid request."}, status_code=exc.status_code)
                await error(scope, receive, send_secure)
                return
        await self.app(scope, receive, send_secure)
