"""Web-only authentication, revocation, and shared login throttling."""

import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from math import ceil
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from trip_tracker.config import PRODUCTION_ENVIRONMENTS, Settings, get_settings
from trip_tracker.models import WebAuthnChallenge, WebLoginThrottle, WebSession
from trip_tracker.web.security import valid_next_path

WEB_SESSION_ID = "web_session_id"
PUBLIC_CLEANUP_HINT = "web_public_device"
# Single-account credential maintenance, separate from the per-client attempt locks.
WEB_CREDENTIAL_CHANGE_LOCK = 1540001
PUBLIC_DEVICE_IDLE_TIMEOUT_SECONDS = 15 * 60
PUBLIC_DEVICE_CLEAR_SITE_DATA = '"cache", "cookies", "storage"'
WEB_AUTH_OPEN_PATHS = {
    "/apple-touch-icon.png",
    "/login",
    "/logout",
    "/favicon.ico",
    "/manifest.webmanifest",
    "/passkeys/login/options",
    "/passkeys/login/verify",
    "/service-worker.js",
    "/site.webmanifest",
}


class BrowserSessionMiddleware(SessionMiddleware):
    """Keep browser cookies entirely out of device ingestion and API authentication."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        super().__init__(
            app,
            secret_key=settings.secret_key,
            session_cookie="trip_tracker_session",
            max_age=settings.web_session_max_seconds,
            same_site="lax",
            https_only=settings.web_session_cookie_secure,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Only decode or issue signed cookies on browser paths."""
        path = scope.get("path", "")
        if path == "/api" or path.startswith("/api/"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def web_login_enabled(settings: Settings | None = None) -> bool:
    """Return whether both configured web credentials are present."""
    active = settings or get_settings()
    return bool(active.web_login_username.strip() and active.web_login_password.strip())


def login_client_key(request: Request, settings: Settings | None = None) -> str:
    """Use only the canonical address supplied by the isolated browser proxy."""
    active = settings or get_settings()
    headers = request.headers.getlist("x-trip-tracker-client-ip")
    if active.web_trusted_proxy_cidrs.strip() and len(headers) == 1:
        try:
            if "%" not in headers[0]:
                return str(ipaddress.ip_address(headers[0]))
        except ValueError:
            pass
    if not headers and active.app_env.strip().casefold() not in PRODUCTION_ENVIRONMENTS:
        return request.client.host if request.client else "unknown"
    return "unverified"


def _throttle_key(request: Request, settings: Settings) -> str:
    """Never lock out an entire shared tunnel as if it were a single visitor."""
    key = login_client_key(request, settings)
    if key == "unverified":
        # No verified IP is available. Maintain a per-browser backoff alongside
        # the independent aggregate proxy rate limit, never an IP block.
        if "login_budget" not in request.session:
            request.session["login_budget"] = secrets.token_hex(24)
        key = "browser:" + request.session["login_budget"]
    return key


def _now() -> datetime:
    return datetime.fromtimestamp(time.time(), UTC)


def _utc(value: datetime) -> datetime:
    """SQLite tests return naive UTC, while PostgreSQL preserves timezone information."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def login_failure_state(
    db: Session, request: Request, settings: Settings
) -> WebLoginThrottle | None:
    """Serialize the check and update, including the first attempt for a new address."""
    key = _throttle_key(request, settings)
    if db.get_bind().dialect.name == "postgresql":
        # A row lock alone cannot protect the first attempt before a row exists.
        digest = hashlib.sha256(("web-login:" + key).encode()).digest()
        db.execute(select(func.pg_advisory_xact_lock(int.from_bytes(digest[:8], signed=True))))
    state = db.get(WebLoginThrottle, key, with_for_update=True)
    if state and _utc(state.expires_at) <= _now():
        state.failed_count = 0
        state.locked_until = None
    return state


def login_lockout_remaining_seconds(state: WebLoginThrottle | None) -> int:
    """Return seconds remaining, rounding up so a partial second stays locked."""
    if state is None or state.locked_until is None:
        return 0
    return max(0, ceil((_utc(state.locked_until) - _now()).total_seconds()))


def record_login_failure(
    db: Session, request: Request, settings: Settings, state: WebLoginThrottle | None
) -> WebLoginThrottle:
    """Count a failed check in the caller's transaction and retire old client state."""
    now = _now()
    key = _throttle_key(request, settings)
    if state is None:
        state = WebLoginThrottle(client_key=key, failed_count=0)
        db.add(state)
    state.failed_count += 1
    if state.failed_count >= settings.web_login_max_attempts:
        state.locked_until = now + timedelta(seconds=settings.web_login_lockout_seconds)
    state.expires_at = now + timedelta(seconds=max(900, settings.web_login_lockout_seconds))
    # Bound housekeeping work and leave rows being updated by another worker alone.
    expired_keys = (
        select(WebLoginThrottle.client_key)
        .where(WebLoginThrottle.expires_at <= now, WebLoginThrottle.client_key != key)
        .limit(100)
        .with_for_update(skip_locked=True)
    )
    db.execute(
        delete(WebLoginThrottle)
        .where(WebLoginThrottle.client_key.in_(expired_keys))
        .execution_options(synchronize_session=False)
    )
    return state


def login_redirect_for_request(request: Request) -> RedirectResponse:
    """Preserve only supported, application-local destinations."""
    next_path = request.url.path
    if request.url.query:
        next_path += f"?{request.url.query}"
    return RedirectResponse(
        url=f"/login?next={quote(valid_next_path(next_path), safe='')}", status_code=303
    )


def request_is_authenticated(request: Request) -> bool:
    """Only the database-backed middleware can establish this request flag."""
    return getattr(request.state, "web_authenticated", False) is True


def request_is_public_device(request: Request) -> bool:
    """Read the mode from the validated server record, never from the submitted form."""
    return request_is_authenticated(request) and request.state.web_public_device


def authenticate_web_credentials(username: str, password: str, settings: Settings) -> bool:
    """Compare exact UTF-8 bytes without altering Unicode, whitespace or letter case."""
    if not (0 < len(username) <= 256 and 0 < len(password) <= 1024):
        return False
    username_matches = secrets.compare_digest(
        username.encode(), settings.web_login_username.encode()
    )
    password_matches = secrets.compare_digest(
        password.encode(), settings.web_login_password.encode()
    )
    return username_matches and password_matches


def _account_binding(settings: Settings) -> str:
    """Invalidate sessions on configuration changes without persisting a password hash."""
    values = json.dumps([settings.web_login_username, settings.web_login_password])
    return hmac.digest(
        settings.secret_key.encode(), b"web-account:" + values.encode(), "sha256"
    ).hex()


def _session_hash(request: Request) -> str:
    """Return the lookup digest of an unguessable, signed browser token."""
    token = request.session.get(WEB_SESSION_ID)
    if not isinstance(token, str) or not token:
        return ""
    return hashlib.sha256(token.encode()).hexdigest()


def credential_csrf_token(request: Request, settings: Settings) -> str:
    """Bind credential management and restore requests to this authenticated session."""
    message = "web-security:" + _session_hash(request)
    return hmac.digest(settings.secret_key.encode(), message.encode(), "sha256").hex()


def require_credential_session(
    db: Session, request: Request, settings: Settings, csrf_token: str
) -> WebLoginThrottle | None:
    """Recheck revocation under lock and return this client's failure window."""
    if (
        not request_is_authenticated(request)
        or request_is_public_device(request)
        or not isinstance(csrf_token, str)
        or not secrets.compare_digest(
            csrf_token.encode(), credential_csrf_token(request, settings).encode()
        )
    ):
        raise HTTPException(403, "A trusted session and security confirmation are required.")
    # Two simultaneous sign-out-all/restore requests must not lock their own
    # session first and then wait on one another. Only authenticated credential
    # actions take this lock. Follow the login order of client before session.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(WEB_CREDENTIAL_CHANGE_LOCK)))
    state = login_failure_state(db, request, settings)
    now = _now()
    session = db.scalar(
        select(WebSession)
        .where(
            WebSession.token_hash == _session_hash(request),
            WebSession.account_binding == _account_binding(settings),
            WebSession.public_device.is_(False),
            WebSession.idle_until > now,
            WebSession.expires_at > now,
        )
        .with_for_update()
    )
    if session is None:
        raise HTTPException(403, "Sign in again.")
    return state


def revoke_session(db: Session, request: Request, *, all_devices: bool = False) -> None:
    """Revoke login state and outstanding approvals before deleting the cookie."""
    sessions = delete(WebSession)
    challenges = delete(WebAuthnChallenge)
    if not all_devices:
        token_hash = _session_hash(request)
        if not token_hash:
            request.session.clear()
            return
        sessions = sessions.where(WebSession.token_hash == token_hash)
        challenges = challenges.where(WebAuthnChallenge.session_hash == token_hash)
    db.execute(sessions)
    db.execute(challenges)
    request.session.clear()


def mark_request_authenticated(
    db: Session, request: Request, settings: Settings, *, public_device: bool
) -> None:
    """Rotate the opaque browser token at every successful sign-in."""
    revoke_session(db, request)
    now = _now()
    db.execute(
        delete(WebSession)
        .where(or_(WebSession.idle_until <= now, WebSession.expires_at <= now))
        .execution_options(synchronize_session=False)
    )
    request.session[WEB_SESSION_ID] = secrets.token_urlsafe(32)
    if public_device:
        # Another browser can revoke this session or purge its expired row.
        # The signed hint requests site cleanup only. It never grants access.
        request.session[PUBLIC_CLEANUP_HINT] = True
    idle = (
        PUBLIC_DEVICE_IDLE_TIMEOUT_SECONDS if public_device else settings.web_session_idle_seconds
    )
    db.add(
        WebSession(
            token_hash=_session_hash(request),
            account_binding=_account_binding(settings),
            public_device=public_device,
            idle_until=now + timedelta(seconds=idle),
            expires_at=now + timedelta(seconds=settings.web_session_max_seconds),
        )
    )


def _validate_session(request: Request, settings: Settings) -> tuple[bool, bool]:
    """Verify a live record and release the connection before dispatching the page."""
    with request.app.state.web_session_factory() as db:
        record = db.get(WebSession, _session_hash(request), with_for_update=True)
        if record is None:
            return False, request.session.get(PUBLIC_CLEANUP_HINT) is True
        public = record.public_device
        now = _now()
        if (
            _utc(record.expires_at) <= now
            or _utc(record.idle_until) <= now
            or not secrets.compare_digest(record.account_binding, _account_binding(settings))
        ):
            db.delete(record)
            db.commit()
            return False, public
        # Passive page refreshes must never extend a public-device login.
        if not public or (
            request.method == "POST" and request.scope["path"] == "/session/activity"
        ):
            idle = (
                PUBLIC_DEVICE_IDLE_TIMEOUT_SECONDS if public else settings.web_session_idle_seconds
            )
            record.idle_until = now + timedelta(seconds=idle)
            db.commit()
        return True, public


def add_public_device_clear_site_data(response: RedirectResponse) -> RedirectResponse:
    """Ask supported browsers to remove cached and stored site data."""
    response.headers["Clear-Site-Data"] = PUBLIC_DEVICE_CLEAR_SITE_DATA
    response.headers["Cache-Control"] = "no-store"
    return response


async def enforce_web_login(request: Request, call_next):
    """Require live authorization for every protected page, independently of the API."""
    path = request.scope["path"]
    if path == "/api" or path.startswith(("/api/", "/static/")):
        return await call_next(request)
    settings = get_settings()
    if settings.web_security_error:
        return PlainTextResponse("Browser login unavailable.", status_code=503)
    if not web_login_enabled(settings):
        return await call_next(request)
    if path in WEB_AUTH_OPEN_PATHS and path != "/logout":
        return await call_next(request)
    if _session_hash(request):
        valid, public = await run_in_threadpool(_validate_session, request, settings)
        if valid:
            request.state.web_authenticated = True
            request.state.web_public_device = public
            return await call_next(request)
        request.session.clear()
        if public:
            return add_public_device_clear_site_data(
                RedirectResponse(url="/login?public_timeout=1", status_code=303)
            )
    if path == "/logout":
        return await call_next(request)
    return login_redirect_for_request(request)
