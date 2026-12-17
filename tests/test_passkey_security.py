"""WebAuthn regression tests with fresh test-only keys and the real verifier."""

import hashlib
import json
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Request
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from webauthn.helpers import bytes_to_base64url, encode_cbor

from trip_tracker.config import Settings
from trip_tracker.models import Base, PasskeyCredential, WebAuthnChallenge, utc_now
from trip_tracker.services import passkeys
from trip_tracker.services.passkeys import PasskeyCeremonyError

RP_ID = "trips.example"
ORIGIN = f"https://{RP_ID}"


@pytest.fixture
def settings() -> Settings:
    """Production settings without any environment file or deployed credentials."""

    return Settings(
        _env_file=None,
        app_env="production",
        secret_key=secrets.token_urlsafe(32),
        web_login_username="test-owner",
        web_login_password=secrets.token_urlsafe(32),
        web_session_cookie_secure=True,
        web_api_key=secrets.token_urlsafe(32),
        owntracks_username="test-device",
        owntracks_password=secrets.token_urlsafe(32),
        owntracks_encryption_key=secrets.token_urlsafe(24),
        passkey_origin=ORIGIN,
        passkey_rp_id="",
    )


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Session]:
    """Isolate the two passkey tables, allowing separate concurrent DB sessions."""

    engine = create_engine(f"sqlite:///{tmp_path / 'passkeys.db'}")
    try:
        Base.metadata.create_all(
            engine, tables=[PasskeyCredential.__table__, WebAuthnChallenge.__table__]
        )
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _browser(state: dict | None = None, *, origin: str = ORIGIN) -> Request:
    """Model the signed session as restored by the application middleware."""

    return Request(
        {
            "type": "http",
            "headers": [(b"origin", origin.encode())] if origin else [],
            "session": dict(state or {}),
        }
    )


class TestAuthenticator:
    """Produce synthetic WebAuthn responses for an ephemeral ES256 credential."""

    __test__ = False

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)

    def response(
        self,
        options: dict,
        *,
        verified: bool = True,
        counter: int = 0,
        origin: str = ORIGIN,
        cross_origin: bool = False,
    ) -> dict:
        """Create a registration attestation or signed assertion for these options."""

        register = "rp" in options
        client_data = json.dumps(
            {
                "type": "webauthn.create" if register else "webauthn.get",
                "challenge": options["challenge"],
                "origin": origin,
                "crossOrigin": cross_origin,
            }
        ).encode()
        flags = 0x01 | (0x04 if verified else 0) | (0x40 if register else 0)
        rp_hash = hashlib.sha256(RP_ID.encode()).digest()
        auth_data = rp_hash + bytes([flags]) + counter.to_bytes(4, "big")
        response = {"clientDataJSON": bytes_to_base64url(client_data)}
        if register:
            # COSE EC2, ES256, P-256, followed by the two public coordinates.
            public = self.key.public_key().public_numbers()
            public_key = encode_cbor(
                {
                    1: 2,
                    3: -7,
                    -1: 1,
                    -2: public.x.to_bytes(32, "big"),
                    -3: public.y.to_bytes(32, "big"),
                }
            )
            auth_data += bytes(16) + len(self.credential_id).to_bytes(2, "big")
            auth_data += self.credential_id + public_key
            response["attestationObject"] = bytes_to_base64url(
                encode_cbor({"fmt": "none", "authData": auth_data, "attStmt": {}})
            )
        else:
            message = auth_data + hashlib.sha256(client_data).digest()
            response["authenticatorData"] = bytes_to_base64url(auth_data)
            response["signature"] = bytes_to_base64url(
                self.key.sign(message, ec.ECDSA(hashes.SHA256()))
            )
        credential_id = bytes_to_base64url(self.credential_id)
        return {
            "type": "public-key",
            "id": credential_id,
            "rawId": credential_id,
            "response": response,
        }


@pytest.fixture
def enrolled(db: Session, settings: Settings) -> TestAuthenticator:
    """Register a credential without substituting the registration verifier."""

    device = TestAuthenticator()
    browser = _browser({"web_session_id": secrets.token_urlsafe()})
    options = json.loads(passkeys.begin_passkey_registration(db, browser, settings))
    db.commit()
    assert options["authenticatorSelection"]["userVerification"] == "required"
    assert options["rp"]["id"] == RP_ID
    passkeys.finish_passkey_registration(db, browser, device.response(options), settings)
    db.commit()
    return device


def _login_options(db: Session, browser: Request, settings: Settings) -> dict:
    """Issue a challenge using the production path and commit like the options route."""

    options = json.loads(
        passkeys.begin_passkey_authentication(
            db,
            browser,
            settings,
            next_url="/",
        )
    )
    db.commit()
    assert options["userVerification"] == "required"
    assert options["rpId"] == RP_ID
    return options


@pytest.mark.parametrize(
    "mode", ["missing_uv", "different_session", "different_account", "oversized_counter"]
)
def test_registration_requires_verified_user_and_original_approval(db, settings, mode):
    """Only a verified device in the approving session can finish enrollment."""

    browser = _browser({"web_session_id": secrets.token_urlsafe()})
    options = json.loads(passkeys.begin_passkey_registration(db, browser, settings))
    db.commit()
    if mode == "different_session":
        browser.session["web_session_id"] = secrets.token_urlsafe()
    elif mode == "different_account":
        settings.web_login_username = "different"
    response = TestAuthenticator().response(
        options,
        verified=mode != "missing_uv",
        counter=2**31 if mode == "oversized_counter" else 0,
    )
    with pytest.raises(PasskeyCeremonyError):
        passkeys.finish_passkey_registration(db, browser, response, settings)
    db.commit()
    assert db.scalar(select(PasskeyCredential)) is None
    assert db.scalar(select(WebAuthnChallenge)) is None


def test_zero_counter_challenge_is_single_use_across_connections(db, settings, enrolled):
    """Two requests sharing the same valid state cannot both consume one challenge."""

    browser = _browser()
    options = _login_options(db, browser, settings)
    response = enrolled.response(options)
    assert options["challenge"] not in json.dumps(browser.session)
    engine = db.get_bind()
    barrier = Barrier(2)

    def attempt() -> bool:
        with Session(engine) as concurrent:
            barrier.wait(timeout=5)
            try:
                passkeys.finish_passkey_authentication(
                    concurrent,
                    _browser(browser.session),
                    response,
                    settings,
                )
            except PasskeyCeremonyError:
                return False
            concurrent.commit()
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        assert sorted(result.result(timeout=10) for result in results) == [False, True]
    assert db.scalar(select(WebAuthnChallenge)) is None


@pytest.mark.parametrize(
    "mode",
    [
        "missing_uv",
        "wrong_origin",
        "cross_origin",
        "different_account",
        "expired",
        "wrong_handle",
        "invalid_credential",
        "invalid_id",
        "invalid_client_data",
        "invalid_signature",
        "replaced",
    ],
)
def test_invalid_assertions_and_expired_challenges_fail_closed(
    db,
    settings,
    enrolled,
    mode,
    monkeypatch,
):
    """Invalid responses cannot authenticate or make consumed challenges reusable."""

    browser = _browser()
    options = _login_options(db, browser, settings)
    original_state = dict(browser.session)
    response = enrolled.response(
        options,
        verified=mode != "missing_uv",
        origin="https://elsewhere.example" if mode == "wrong_origin" else ORIGIN,
        cross_origin=mode == "cross_origin",
    )
    if mode == "different_account":
        settings.web_login_username = "different"
    elif mode == "wrong_handle":
        response["response"]["userHandle"] = "unrelated"
    elif mode == "expired":
        later = utc_now() + passkeys.CHALLENGE_LIFETIME + timedelta(seconds=1)
        monkeypatch.setattr(passkeys, "utc_now", lambda: later)
    elif mode == "invalid_credential":
        response = []
    elif mode == "invalid_id":
        response["rawId"] = response["id"] = "!"
    elif mode == "invalid_client_data":
        response["response"]["clientDataJSON"] = "!"
    elif mode == "invalid_signature":
        response["response"]["signature"] = bytes_to_base64url(bytes(64))
    elif mode == "replaced":
        _login_options(db, _browser(original_state), settings)
    with pytest.raises(PasskeyCeremonyError):
        passkeys.finish_passkey_authentication(db, browser, response, settings)
    db.commit()
    with pytest.raises(PasskeyCeremonyError):
        passkeys.finish_passkey_authentication(
            db,
            _browser(original_state),
            enrolled.response(options),
            settings,
        )
    assert db.scalar(select(PasskeyCredential)).last_used_at is None


def test_increasing_counter_and_current_account_required(db, settings, enrolled):
    """Advancing counters still work and older user handles retain account binding."""

    key = db.scalar(select(PasskeyCredential))
    legacy_handle = hashlib.sha256(b"mileage-logger-passkey:test-owner").digest()
    key.user_handle = bytes_to_base64url(legacy_handle)
    db.commit()
    browser = _browser()
    for counter in (1, 2):
        response = enrolled.response(_login_options(db, browser, settings), counter=counter)
        response["response"]["userHandle"] = key.user_handle
        passkeys.finish_passkey_authentication(db, browser, response, settings)
        db.commit()
        assert key.sign_count == counter
    response = enrolled.response(_login_options(db, browser, settings), counter=2)
    with pytest.raises(PasskeyCeremonyError):
        passkeys.finish_passkey_authentication(db, browser, response, settings)
    db.commit()
    key.user_handle = "unrelated"
    db.commit()
    assert not passkeys.passkey_login_available(db, settings)
    key.user_handle = passkeys.passkey_user_handle_text(settings)
    key.username = "former-owner"
    db.commit()
    assert not passkeys.passkey_login_available(db, settings)


def test_signature_counter_fits_the_database_or_fails_closed(db, settings, enrolled):
    """A larger unsigned counter must never wrap or abort challenge consumption."""

    browser = _browser()
    response = enrolled.response(_login_options(db, browser, settings), counter=2**31 - 1)
    passkeys.finish_passkey_authentication(db, browser, response, settings)
    db.commit()
    response = enrolled.response(_login_options(db, browser, settings), counter=2**31)
    with pytest.raises(PasskeyCeremonyError, match="counter"):
        passkeys.finish_passkey_authentication(db, browser, response, settings)
    db.commit()
    assert db.scalar(select(PasskeyCredential.sign_count)) == 2**31 - 1
    assert db.scalar(select(WebAuthnChallenge)) is None


@pytest.mark.parametrize("action", ["register", "delete:9", "sessions"])
def test_step_up_proof_is_bound_to_session_and_action(db, settings, enrolled, action):
    """Require a separate, fresh proof tied to the specific operation."""

    browser = _browser({"web_session_id": secrets.token_urlsafe()})
    options = json.loads(
        passkeys.begin_passkey_confirmation(
            db,
            browser,
            settings,
            action=action,
        )
    )
    db.commit()
    state = dict(browser.session)
    response = enrolled.response(options)
    with pytest.raises(PasskeyCeremonyError):
        passkeys.finish_passkey_authentication(db, _browser(state), response, settings)
    passkeys.finish_passkey_confirmation(db, browser, response, settings, action=action)
    db.commit()
    with pytest.raises(PasskeyCeremonyError):
        passkeys.finish_passkey_confirmation(db, _browser(state), response, settings, action=action)

    for attempt in ("changed_session", "changed_action"):
        options = json.loads(
            passkeys.begin_passkey_confirmation(
                db,
                browser,
                settings,
                action=action,
            )
        )
        db.commit()
        if attempt == "changed_session":
            browser.session["web_session_id"] = secrets.token_urlsafe()
        with pytest.raises(PasskeyCeremonyError):
            passkeys.finish_passkey_confirmation(
                db,
                browser,
                enrolled.response(options),
                settings,
                action="delete:10" if attempt == "changed_action" else action,
            )
        db.commit()


def test_production_origin_is_pinned_and_required(db, settings, enrolled):
    """Unconfigured or mismatched production origins never inherit visitor headers."""

    assert passkeys.passkey_login_available(db, settings)
    for origin in ("", "null", "https://elsewhere.example", ORIGIN + "/path", ORIGIN + ":bad"):
        with pytest.raises(PasskeyCeremonyError):
            _login_options(db, _browser(origin=origin), settings)
    settings.passkey_rp_id = "elsewhere.example"
    assert not passkeys.passkeys_enabled(settings)
    settings.passkey_rp_id = RP_ID
    settings.passkey_origin = ""
    assert not passkeys.passkey_login_available(db, settings)
    with pytest.raises(PasskeyCeremonyError):
        _login_options(db, _browser(), settings)
