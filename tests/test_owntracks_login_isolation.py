"""Exercise the device HTTP contract through the complete browser middleware stack."""

import base64
import json
import secrets
from collections.abc import Iterator

import pytest
from fastapi import Request
from nacl.secret import SecretBox
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.datastructures import State
from starlette.testclient import TestClient

from trip_tracker.api.routes import get_owntracks_session_factory
from trip_tracker.app import app
from trip_tracker.config import Settings
from trip_tracker.database import get_db
from trip_tracker.models import Base, OwnTracksLocation


@pytest.fixture
def device_sessions() -> Iterator[sessionmaker[Session]]:
    """Share one disposable in-memory database across the client and request threads."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    try:
        Base.metadata.create_all(engine)
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.mark.parametrize("path", ["/api/owntracks", "/api/owntracks/", "/api/pub", "/api/pub/"])
def test_encrypted_device_retries_are_independent_of_browser_login(
    path: str, device_sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Device authentication, outage responses and replay detection survive web hardening."""
    settings = Settings(
        _env_file=None,
        app_env="production",
        database_url="sqlite://",
        secret_key=secrets.token_hex(32),
        web_login_username="dashboard",
        web_login_password=secrets.token_urlsafe(24),
        web_api_key=secrets.token_urlsafe(24),
        owntracks_username="mobile",
        owntracks_password=secrets.token_urlsafe(24),
        owntracks_encryption_key=secrets.token_hex(16),
        automatic_trip_processing_enabled=False,
    )
    for module in ("api.deps", "services.owntracks", "web.auth"):
        monkeypatch.setattr(f"trip_tracker.{module}.get_settings", lambda: settings)
    monkeypatch.setattr("trip_tracker.api.routes.run_migrations_once_on_reconnect", lambda: None)

    def no_browser_access() -> None:
        pytest.fail("Device ingestion must not consult browser authentication or its database")

    monkeypatch.setitem(app.dependency_overrides, get_db, no_browser_access)
    monkeypatch.setattr(app, "state", State({"web_session_factory": no_browser_access}))
    # No lifespan context: background workers must not start during an in-process upload.
    client = TestClient(
        app,
        follow_redirects=False,
        headers={"Sec-Fetch-Site": "cross-site", "Cookie": "trip_tracker_session=malformed"},
    )
    assert client.get("/diagnostics").status_code == 303
    assert client.post("/login", data={"username": "dashboard"}).status_code == 403
    monkeypatch.setattr("trip_tracker.web.auth.get_settings", no_browser_access)

    database_offline = True

    def open_database() -> Session:
        if database_offline:
            raise OperationalError("INSERT", {}, Exception("database offline"))
        return device_sessions()

    def device_database(request: Request):
        assert "session" not in request.scope
        assert "csp_nonce" not in request.scope.get("state", {})
        return open_database

    monkeypatch.setitem(app.dependency_overrides, get_owntracks_session_factory, device_database)
    location = {
        "_type": "location",
        "lat": 42.3314,
        "lon": -83.0458,
        "tst": 1782820800,
        "tid": "TS",
        "topic": "owntracks/synthetic/phone",
    }
    box = SecretBox(settings.owntracks_encryption_key.encode())
    ciphertext = box.encrypt(json.dumps(location).encode())
    envelope = {"_type": "encrypted", "data": base64.b64encode(ciphertext).decode("ascii")}
    device_auth = (settings.owntracks_username, settings.owntracks_password)
    browser_auth = (settings.web_login_username, settings.web_login_password)
    rejected = client.post(path, auth=browser_auth, json=envelope)
    assert rejected.status_code == 401
    plaintext = client.post(path, auth=device_auth, json=location)
    assert plaintext.status_code == 400
    outage = client.post(path, auth=device_auth, json=envelope)
    assert outage.status_code == 503
    assert outage.headers["Retry-After"] == "30"
    assert outage.headers["Cache-Control"] == "no-store"
    assert outage.json() == {"detail": "Database is unavailable; OwnTracks should retry later"}

    database_offline = False
    accepted = client.post(path, auth=device_auth, json=envelope)
    retry = client.post(path, auth=device_auth, json=envelope)
    for response in (accepted, retry):
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == []
    for response in (rejected, plaintext, outage, accepted, retry):
        assert "Location" not in response.headers
        assert "Set-Cookie" not in response.headers
        assert "Content-Security-Policy" not in response.headers
    with device_sessions() as db:
        stored = db.scalars(select(OwnTracksLocation)).one()
        assert stored.raw_payload["_decrypted"] is True
