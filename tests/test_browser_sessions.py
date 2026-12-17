"""Exercise browser authentication across requests, sessions and database transactions."""

import base64
import gzip
import json
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from itsdangerous import TimestampSigner
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.datastructures import State
from starlette.testclient import TestClient
from test_passkey_security import ORIGIN, TestAuthenticator

from trip_tracker.app import app
from trip_tracker.config import Settings
from trip_tracker.database import get_db
from trip_tracker.models import (
    Base,
    PasskeyCredential,
    WebAuthnChallenge,
    WebLoginAudit,
    WebLoginThrottle,
    WebSession,
)
from trip_tracker.web import auth, routes
from trip_tracker.web.security import BrowserSecurityMiddleware

COOKIE = "trip_tracker_session"


@pytest.fixture
def site(monkeypatch):
    """Use independent clients and the same SQLAlchemy settings as deployed request handlers."""
    settings = Settings(
        _env_file=None,
        app_env="production",
        database_url="sqlite://",
        secret_key=secrets.token_urlsafe(32),
        web_login_username="Ådmin",
        web_login_password="  " + secrets.token_urlsafe(24) + "🔑  ",
        web_api_key=secrets.token_urlsafe(),
        owntracks_username="device",
        owntracks_password=secrets.token_urlsafe(),
        owntracks_encryption_key=secrets.token_urlsafe(24),
        passkey_origin=ORIGIN,
        web_session_cookie_secure=False,
    )
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def database():
        with factory() as db:
            yield db

    # Build the actual stack with production cookie and origin policy for this test.
    for middleware in app.user_middleware:
        if middleware.cls in (auth.BrowserSessionMiddleware, BrowserSecurityMiddleware):
            monkeypatch.setitem(middleware.kwargs, "settings", settings)
    monkeypatch.setattr(app, "middleware_stack", None)
    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setattr(app, "state", State({"web_session_factory": factory}))
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    try:
        yield settings, factory
    finally:
        engine.dispose()


def _client() -> TestClient:
    return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, follow_redirects=False)


def _sign_in(client, settings, *, public=False):
    response = client.post(
        "/login",
        data={
            "username": settings.web_login_username,
            "password": settings.web_login_password,
            "public_device": public,
            "next_url": "/trips?selected_month=2026-12",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/trips?selected_month=2026-12"
    flags = response.headers["set-cookie"].lower().split("; ")[1:]
    assert {"httponly", "samesite=lax", "secure"}.issubset(flags)
    return client.cookies[COOKIE]


def _csrf(client):
    response = client.get("/diagnostics")
    assert response.status_code == 200
    return response.context["csrf_token"]


def _signed_out(client):
    response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login?")


def test_password_comparison_and_failure_audit_are_private(site, caplog):
    settings, factory = site
    client = _client()
    assert settings.web_session_cookie_secure
    assert settings.web_session_idle_seconds == 86400
    assert settings.web_session_max_seconds == 1209600
    incorrect = settings.web_login_password.strip()
    for username in ("私の名前", settings.web_login_username):
        response = client.post(
            "/login",
            data={
                "username": username,
                "password": incorrect,
                "next_url": "/trips?year=2026&month=6",
            },
        )
        assert response.status_code == 200
        assert "Invalid username or password" in response.text
        assert incorrect not in response.text
    _signed_out(client)
    with factory() as db:
        entries = db.scalars(select(WebLoginAudit)).all()
        assert len(entries) == 2
        assert db.scalar(select(WebLoginThrottle.failed_count)) == 2
        for audit in entries:
            assert audit.payload["next_url"] == "/trips"
            assert {"username", "username_length", "password_length"}.isdisjoint(audit.payload)
            assert incorrect not in json.dumps(audit.payload)
    assert incorrect not in caplog.text
    _sign_in(client, settings)
    with factory() as db:
        assert db.scalar(select(WebLoginThrottle)) is None


def test_no_verified_ip_disables_ip_actions_and_keeps_independent_browsers(site, monkeypatch):
    settings, factory = site
    settings.web_login_max_attempts = 1
    settings.cloudflare_auto_block_failed_login_attempts = 1
    monkeypatch.setattr(routes, "cloudflare_ip_blocking_configured", lambda _: True)
    monkeypatch.setattr(
        routes, "_create_app_cloudflare_block", lambda *a, **k: pytest.fail("IP block")
    )
    client = _client()
    client.post(
        "/login",
        data={"username": "someone", "password": "incorrect"},
        headers={"X-Trip-Tracker-Client-IP": "192.0.2.12", "CF-Connecting-IP": "192.0.2.12"},
    )
    with factory() as db:
        audit = db.scalar(select(WebLoginAudit))
        assert audit.payload["client_ip"] == "unverified"
        assert audit.payload["cf_connecting_ip"] == ""
        assert db.scalar(select(WebLoginThrottle.client_key)).startswith("browser:")
    _sign_in(_client(), settings)


def test_verified_client_throttle_is_shared_and_expires(site, monkeypatch):
    settings, factory = site
    settings.web_trusted_proxy_cidrs = "192.0.2.0/24"
    settings.web_login_max_attempts = 1
    instant = datetime.now(UTC)
    monkeypatch.setattr(auth, "_now", lambda: instant)
    address = {"X-Trip-Tracker-Client-IP": "198.51.100.12"}
    first, second = _client(), _client()
    first.post("/login", headers=address, data={"username": "user", "password": "incorrect"})
    second.headers.update(address)
    locked = second.post(
        "/login",
        data={"username": settings.web_login_username, "password": settings.web_login_password},
    )
    assert "temporarily unavailable" in locked.text
    instant += timedelta(seconds=901)
    _sign_in(second, settings)
    with factory() as db:
        assert db.scalar(select(WebLoginThrottle)) is None


@pytest.mark.parametrize("event", ["logout", "rotate", "password", "username", "revoke-all"])
def test_server_revocation_disallows_copied_cookies(site, event):
    settings, factory = site
    first, other, copy = _client(), _client(), _client()
    cookie = _sign_in(first, settings)
    _sign_in(other, settings)
    copy.cookies.set(COOKIE, cookie, domain="trips.example", path="/")
    assert copy.get("/").status_code == 200
    if event == "logout":
        assert first.post("/logout").status_code == 303
    elif event == "rotate":
        assert _sign_in(first, settings) != cookie
    elif event == "password":
        settings.web_login_password = secrets.token_urlsafe()
    elif event == "username":
        settings.web_login_username = "different"
    else:
        result = first.post(
            "/diagnostics/sessions/revoke-all",
            data={"csrf_token": _csrf(first), "current_password": settings.web_login_password},
        )
        assert result.status_code == 303
        with factory() as db:
            assert db.scalar(select(WebSession)) is None
    _signed_out(copy)
    if event in {"logout", "rotate"}:
        assert other.get("/").status_code == 200
    else:
        _signed_out(other)


@pytest.mark.parametrize("keep_active", [False, True])
def test_idle_and_absolute_session_deadlines(site, monkeypatch, keep_active):
    settings, _ = site
    settings.web_session_idle_seconds = 600
    settings.web_session_max_seconds = 900
    client = _client()
    instant = datetime.now(UTC)
    monkeypatch.setattr(auth, "_now", lambda: instant)
    _sign_in(client, settings)
    if keep_active:
        instant += timedelta(seconds=500)
        assert client.get("/").status_code == 200
        instant += timedelta(seconds=400)
    else:
        instant += timedelta(seconds=600)
    _signed_out(client)


@pytest.mark.parametrize("mode", ["public", "no_csrf", "wrong_password", "no_password"])
def test_credential_management_requires_fresh_proof(site, mode):
    settings, factory = site
    client = _client()
    _sign_in(client, settings, public=mode == "public")
    csrf = _csrf(client)
    proof = {
        "csrf_token": "" if mode == "no_csrf" else csrf,
        "current_password": {"no_password": "", "wrong_password": "incorrect"}.get(
            mode, settings.web_login_password
        ),
    }
    assert client.post("/diagnostics/passkeys/register/options", json=proof).status_code == 403
    assert client.post("/diagnostics/passkeys/1/delete", data=proof).status_code == 403
    assert client.post("/diagnostics/sessions/revoke-all", data=proof).status_code == 403
    if mode == "public":
        assert client.post("/diagnostics/passkeys/register/verify", json=proof).status_code == 403
        assert client.post("/diagnostics/passkeys/confirm/options", json=proof).status_code == 403
    proof["confirmation"] = "RESTORE"
    assert (
        client.post(
            "/diagnostics/restore", data=proof, files={"backup_file": ("example.gz", b"unused")}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/diagnostics/automatic-backups/restore", data={**proof, "filename": "example.gz"}
        ).status_code
        == 403
    )
    with factory() as db:
        assert db.scalar(select(WebAuthnChallenge)) is None
        assert db.scalar(select(WebSession)) is not None


def test_passkey_changes_recovery_and_backup_isolation(site):
    """Perform real verified registration, login, step-up deletion and password restore."""
    settings, factory = site
    client, other = _client(), _client()
    _sign_in(client, settings)
    csrf = _csrf(client)
    device = TestAuthenticator()
    proof = {"csrf_token": csrf, "current_password": settings.web_login_password}
    options = client.post("/diagnostics/passkeys/register/options", json=proof)
    assert options.status_code == 200
    verified = client.post(
        "/diagnostics/passkeys/register/verify",
        json={**device.response(options.json()), "csrf_token": csrf},
    )
    assert verified.status_code == 200
    key_id = verified.json()["passkey_id"]
    options = other.post("/passkeys/login/options", json={})
    assert options.status_code == 200
    login = other.post(
        "/passkeys/login/verify",
        json={**device.response(options.json()), "next_url": "/trips?year=2026&month=6"},
    )
    assert login.status_code == 200
    assert login.json()["redirect_url"] == "/trips?year=2026&month=6"
    assert other.get("/").status_code == 200
    options = client.post(
        "/diagnostics/passkeys/confirm/options",
        json={"csrf_token": csrf, "action": f"delete:{key_id}"},
    )
    assert options.status_code == 200
    backup = client.get("/diagnostics/backup").content
    tables = json.loads(gzip.decompress(backup))["tables"]
    assert tables["passkey_credentials"]
    assert {"web_sessions", "webauthn_challenges", "web_login_throttles"}.isdisjoint(tables)
    removal = client.post(
        f"/diagnostics/passkeys/{key_id}/delete",
        data={"csrf_token": csrf, "assertion": json.dumps(device.response(options.json()))},
    )
    assert removal.status_code == 303
    with factory() as db:
        assert db.scalar(select(PasskeyCredential)) is None
    before = client.cookies[COOKIE]
    restore = client.post(
        "/diagnostics/restore",
        data={**proof, "confirmation": "RESTORE"},
        files={"backup_file": ("backup.gz", backup)},
    )
    assert restore.status_code == 303
    assert client.cookies[COOKIE] != before
    assert client.get("/").status_code == 200
    _signed_out(other)
    with factory() as db:
        assert db.scalar(select(PasskeyCredential.id)) == key_id
        assert db.scalar(select(WebAuthnChallenge)) is None


def test_legacy_signed_login_flag_cannot_authorize_a_page(site):
    settings, _ = site
    client = _client()
    legacy = base64.b64encode(json.dumps({"web_authenticated": True}).encode())
    signed = TimestampSigner(settings.secret_key).sign(legacy).decode()
    client.cookies.set(COOKIE, signed, domain="trips.example", path="/")
    _signed_out(client)


def test_missing_session_storage_returns_only_outage_page(site, monkeypatch):
    settings, _ = site
    client = _client()
    _sign_in(client, settings)

    def unavailable():
        raise OperationalError("SELECT", {}, Exception("offline"))

    monkeypatch.setattr(app, "state", State({"web_session_factory": unavailable}))
    outage = client.get("/diagnostics")
    assert outage.headers["X-Trip-Tracker-Limp-Mode"] == "true"
    assert "Service Temporarily Unavailable" in outage.text
    assert "Configure Passkey" not in outage.text


def test_public_cleanup_survives_another_device_revoking_the_session(site):
    settings, _ = site
    public, private = _client(), _client()
    _sign_in(public, settings, public=True)
    _sign_in(private, settings)
    response = private.post(
        "/diagnostics/sessions/revoke-all",
        data={"csrf_token": _csrf(private), "current_password": settings.web_login_password},
    )
    assert response.status_code == 303
    assert public.get("/").headers["Clear-Site-Data"] == auth.PUBLIC_DEVICE_CLEAR_SITE_DATA


@pytest.mark.parametrize(
    "overrides",
    [
        {"web_session_idle_seconds": "invalid"},
        {"web_session_max_seconds": -1},
        {"secret_key": "too-short"},
        {"secret_key": "x" * 64},
        {"web_login_password": "change-web-login-password"},
    ],
)
def test_unsafe_browser_configuration_disables_web_only(site, monkeypatch, overrides):
    settings, _ = site
    invalid = Settings(_env_file=None, **{**settings.model_dump(), **overrides})
    assert invalid.web_security_error
    monkeypatch.setattr(auth, "get_settings", lambda: invalid)
    monkeypatch.setattr("trip_tracker.api.deps.get_settings", lambda: invalid)
    client = _client()
    assert client.get("/login").status_code == 503
    assert client.get("/diagnostics").status_code == 503
    assert client.post("/api/pub", json={}).status_code == 401


def test_same_origin_policy_and_csrf_apply_to_production_pages(site):
    settings, _ = site
    client, other = _client(), _client()
    page = client.get("/login")
    assert "max-age=31536000" in page.headers["Strict-Transport-Security"]
    nonce = page.context["request"].state.csp_nonce
    assert f'nonce="{nonce}"' in page.text
    assert f"'nonce-{nonce}'" in page.headers["Content-Security-Policy"]
    _sign_in(client, settings)
    _sign_in(other, settings)
    proof = {"csrf_token": _csrf(other), "current_password": settings.web_login_password}
    assert client.post("/diagnostics/passkeys/register/options", json=proof).status_code == 403
    assert client.post("/logout", headers={"Origin": "https://other.example"}).status_code == 403
    assert client.get("/").status_code == 200


def test_malformed_confirmation_stays_local_and_cannot_trigger_ip_block(site, monkeypatch):
    settings, factory = site
    settings.web_trusted_proxy_cidrs = "192.0.2.0/24"
    settings.cloudflare_auto_block_failed_login_attempts = 1
    monkeypatch.setattr(routes, "cloudflare_ip_blocking_configured", lambda _: True)
    monkeypatch.setattr(
        routes, "_create_app_cloudflare_block", lambda *a, **k: pytest.fail("IP block")
    )
    client = _client()
    client.headers["X-Trip-Tracker-Client-IP"] = "203.0.113.54"
    _sign_in(client, settings)
    csrf = _csrf(client)
    for assertion in ['{"id":"a","id":"b"}', '{"id":' + "9" * 5000 + "}"]:
        result = client.post(
            "/diagnostics/sessions/revoke-all",
            data={
                "csrf_token": csrf,
                "assertion": assertion,
            },
        )
        assert result.status_code == 403
    with factory() as db:
        assert db.scalar(select(WebLoginThrottle.failed_count)) == 2
    assert client.get("/").status_code == 200


def test_missing_origin_disables_only_device_sign_in(site):
    settings, _ = site
    settings.passkey_origin = ""
    client = _client()
    _sign_in(client, settings)
    assert (
        client.post(
            "/diagnostics/passkeys/register/options",
            json={"csrf_token": _csrf(client), "current_password": settings.web_login_password},
        ).status_code
        == 400
    )
    assert client.get("/").status_code == 200
