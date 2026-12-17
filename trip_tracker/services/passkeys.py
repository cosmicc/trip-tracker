"""WebAuthn passkey registration and authentication helpers."""

import hashlib
import json
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from fastapi import Request
from sqlalchemy import Select, delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from trip_tracker.config import PRODUCTION_ENVIRONMENTS, Settings
from trip_tracker.models import PasskeyCredential, WebAuthnChallenge, utc_now

PASSKEY_REGISTRATION_SESSION_KEY = "passkey_registration_context"
PASSKEY_AUTHENTICATION_SESSION_KEY = "passkey_authentication_context"
PASSKEY_CONFIRMATION_SESSION_KEY = "passkey_confirmation_context"
CHALLENGE_LIFETIME = timedelta(minutes=2)
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Some malformed JSON, CBOR and key encodings raise native decoding errors before
# py_webauthn can wrap them. Keep this exception boundary limited to the verifier.
_INVALID_RESPONSE = (
    WebAuthnException,
    ValueError,
    TypeError,
    LookupError,
    OverflowError,
    RecursionError,
)


class PasskeyCeremonyError(ValueError):
    """Raised when a WebAuthn ceremony cannot be completed safely."""


def passkey_user_handle(settings: Settings) -> bytes:
    """Return a stable opaque WebAuthn user handle for the configured web-login account."""

    username = settings.web_login_username.strip()
    return hashlib.sha256(f"trip-tracker-passkey:{username}".encode()).digest()


def passkey_user_handle_text(settings: Settings) -> str:
    """Return the stored text representation of the configured user's WebAuthn handle."""

    return bytes_to_base64url(passkey_user_handle(settings))


def _account_keys(settings: Settings) -> Select[tuple[PasskeyCredential]]:
    """Select only keys belonging to this account, including its pre-1.5 handles."""

    username = settings.web_login_username.strip()
    legacy_handle = hashlib.sha256(f"mileage-logger-passkey:{username}".encode()).digest()
    handles = (passkey_user_handle_text(settings), bytes_to_base64url(legacy_handle))
    return select(PasskeyCredential).where(
        PasskeyCredential.username == username,
        PasskeyCredential.user_handle.in_(handles),
    )


def list_passkeys(db: Session, settings: Settings) -> list[PasskeyCredential]:
    """Return the current account's passkeys newest-first for Diagnostics rendering."""

    return list(
        db.scalars(
            _account_keys(settings).order_by(
                PasskeyCredential.created_at.desc(),
                PasskeyCredential.id.desc(),
            )
        )
    )


def _valid_origin(value: str) -> str:
    """Require a browser-serialized HTTPS origin, allowing local HTTP for testing."""

    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError as exc:
        raise PasskeyCeremonyError("Invalid passkey origin.") from exc
    if len(host) > 253 or not all(_HOST_LABEL.fullmatch(part) for part in host.split(".")):
        raise PasskeyCeremonyError("Invalid passkey host.")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and host in {"localhost", "127.0.0.1"}
    ):
        raise PasskeyCeremonyError("Passkey origin must use HTTPS.")
    origin = f"{parsed.scheme}://{host}"
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        origin += f":{port}"
    # Rebuilding the authority rejects credentials, paths, control characters and junk.
    if origin != value:
        raise PasskeyCeremonyError("Invalid passkey origin.")
    return origin


def passkey_rp_id_for_origin(origin: str, settings: Settings) -> str:
    """Keep this single-host application scoped to its exact relying party."""

    hostname = urlsplit(origin).hostname
    if not hostname or (settings.passkey_rp_id and settings.passkey_rp_id != hostname):
        raise PasskeyCeremonyError("The relying-party ID must match the passkey host.")
    return hostname


def passkeys_enabled(settings: Settings) -> bool:
    """Disable only passkeys when production site settings are absent or inconsistent."""

    if (
        settings.app_env.strip().casefold() in PRODUCTION_ENVIRONMENTS
        and not settings.passkey_origin.startswith("https://")
    ):
        return False
    if settings.passkey_origin:
        try:
            passkey_rp_id_for_origin(_valid_origin(settings.passkey_origin), settings)
        except PasskeyCeremonyError:
            return False
    return bool(settings.web_login_username.strip() and settings.web_login_password.strip())


def passkey_login_available(db: Session, settings: Settings) -> bool:
    """Return whether passkeys are enabled and the current account has an eligible key."""

    return passkeys_enabled(settings) and bool(db.scalar(select(_account_keys(settings).exists())))


def passkey_origin_for_request(request: Request, settings: Settings) -> str:
    """Pin the expected production origin independently of incoming request metadata."""

    if not passkeys_enabled(settings):
        raise PasskeyCeremonyError("Passkeys require a configured HTTPS origin and host.")
    origins = request.headers.getlist("origin")
    if len(origins) != 1:
        raise PasskeyCeremonyError("A single passkey origin is required.")
    origin = _valid_origin(origins[0])
    if settings.passkey_origin and origin != settings.passkey_origin:
        raise PasskeyCeremonyError("Passkey origin did not match.")
    return origin


def _public_key_descriptor(passkey: PasskeyCredential) -> PublicKeyCredentialDescriptor:
    """Build a WebAuthn credential descriptor from a stored passkey."""

    transports = []
    for transport in passkey.transports or []:
        try:
            transports.append(AuthenticatorTransport(transport))
        except ValueError:
            continue
    try:
        return PublicKeyCredentialDescriptor(
            id=base64url_to_bytes(passkey.credential_id),
            transports=transports or None,
        )
    except ValueError as exc:
        raise PasskeyCeremonyError("Stored credential ID is invalid.") from exc


def _token_hash(token: str) -> str:
    """Avoid persisting bearer values in the challenge table."""

    return hashlib.sha256(token.encode()).hexdigest()


def _confirmation_purpose(action: str) -> str:
    """Scope step-up verification to one specific change, including its target ID."""

    if not isinstance(action, str) or not re.fullmatch(
        r"register|delete:[1-9][0-9]{0,9}|sessions", action
    ):
        raise PasskeyCeremonyError("Invalid confirmation action.")
    return f"confirm:{action}"


def _nonce_key(purpose: str) -> str:
    """Keep sign-in, enrollment and step-up attempts separate in the signed cookie."""

    if purpose == "login":
        return PASSKEY_AUTHENTICATION_SESSION_KEY
    if purpose == "register":
        return PASSKEY_REGISTRATION_SESSION_KEY
    return PASSKEY_CONFIRMATION_SESSION_KEY


def _session_binding(request: Request, purpose: str) -> str:
    """Make credential changes depend on the specific session that approved them."""

    if purpose == "login":
        return ""
    session_id = request.session.get("web_session_id")
    if not isinstance(session_id, str) or not session_id:
        raise PasskeyCeremonyError("Passkey management requires a signed-in session.")
    return _token_hash(session_id)


def _store_context(
    db: Session,
    request: Request,
    settings: Settings,
    *,
    purpose: str,
    challenge: bytes,
    rp_id: str,
    origin: str,
) -> None:
    """Persist challenge state in the database and put only a nonce in the browser."""

    session_hash = _session_binding(request, purpose)
    session_key = _nonce_key(purpose)
    now = utc_now()
    expired = WebAuthnChallenge.expires_at <= now
    previous = request.session.get(session_key)
    if isinstance(previous, str):
        # An abandoned ceremony must not become usable again via an older cookie.
        expired = or_(expired, WebAuthnChallenge.token_hash == _token_hash(previous))
    db.execute(
        delete(WebAuthnChallenge).where(expired).execution_options(synchronize_session=False)
    )
    nonce = secrets.token_urlsafe(32)
    db.add(
        WebAuthnChallenge(
            token_hash=_token_hash(nonce),
            purpose=purpose,
            account_handle=passkey_user_handle_text(settings),
            session_hash=session_hash,
            challenge=bytes_to_base64url(challenge),
            rp_id=rp_id,
            origin=origin,
            expires_at=now + CHALLENGE_LIFETIME,
        )
    )
    request.session[session_key] = nonce


def _consume_context(
    db: Session,
    request: Request,
    settings: Settings,
    purpose: str,
) -> WebAuthnChallenge:
    """Claim one live challenge once, including when authenticators use a zero counter.

    A single DELETE RETURNING arbitrates racing requests across processes. The route
    commits this transaction on either success or a rejected authentication attempt.
    """

    nonce = request.session.pop(_nonce_key(purpose), None)
    if not isinstance(nonce, str):
        raise PasskeyCeremonyError("Passkey challenge was missing or expired.")
    context = db.scalar(
        delete(WebAuthnChallenge)
        .where(
            WebAuthnChallenge.token_hash == _token_hash(nonce),
            WebAuthnChallenge.expires_at > utc_now(),
        )
        .returning(WebAuthnChallenge)
        .execution_options(synchronize_session=False)
    )
    if context is None:
        raise PasskeyCeremonyError("Passkey challenge was missing or expired.")
    origin = passkey_origin_for_request(request, settings)
    if (
        context.purpose != purpose
        or context.account_handle != passkey_user_handle_text(settings)
        or context.session_hash != _session_binding(request, purpose)
        or context.origin != origin
        or context.rp_id != passkey_rp_id_for_origin(origin, settings)
    ):
        raise PasskeyCeremonyError("Passkey challenge context changed.")
    return context


def begin_passkey_registration(
    db: Session,
    request: Request,
    settings: Settings,
) -> str:
    """Create WebAuthn registration options for the configured web-login user."""

    origin = passkey_origin_for_request(request, settings)
    rp_id = passkey_rp_id_for_origin(origin, settings)
    existing_passkeys = list_passkeys(db, settings)
    options = generate_registration_options(
        rp_id=rp_id,
        timeout=int(CHALLENGE_LIFETIME.total_seconds() * 1000),
        rp_name=settings.passkey_rp_name.strip() or settings.app_name,
        user_id=passkey_user_handle(settings),
        user_name=settings.web_login_username.strip(),
        user_display_name=settings.web_login_username.strip(),
        exclude_credentials=[_public_key_descriptor(passkey) for passkey in existing_passkeys],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    _store_context(
        db,
        request,
        settings,
        purpose="register",
        challenge=options.challenge,
        rp_id=rp_id,
        origin=origin,
    )
    return options_to_json(options)


def begin_passkey_authentication(
    db: Session,
    request: Request,
    settings: Settings,
    *,
    next_url: str,
) -> str:
    """Request sign-in proof. Only the route handles the validated return URL."""

    return _begin_assertion(db, request, settings, purpose="login")


def begin_passkey_confirmation(
    db: Session,
    request: Request,
    settings: Settings,
    *,
    action: str,
) -> str:
    """Request fresh proof of an existing passkey for one sensitive operation."""

    return _begin_assertion(db, request, settings, purpose=_confirmation_purpose(action))


def _begin_assertion(db: Session, request: Request, settings: Settings, *, purpose: str) -> str:
    """Request a user-verified assertion scoped to one operation and account."""

    passkeys = list_passkeys(db, settings)
    if not passkeys:
        raise PasskeyCeremonyError("No passkeys are configured.")

    origin = passkey_origin_for_request(request, settings)
    rp_id = passkey_rp_id_for_origin(origin, settings)
    options = generate_authentication_options(
        rp_id=rp_id,
        timeout=int(CHALLENGE_LIFETIME.total_seconds() * 1000),
        allow_credentials=[_public_key_descriptor(passkey) for passkey in passkeys],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    _store_context(
        db,
        request,
        settings,
        purpose=purpose,
        challenge=options.challenge,
        rp_id=rp_id,
        origin=origin,
    )
    return options_to_json(options)


def _validate_credential(credential: dict) -> str:
    """Bound credential IDs and reject cross-origin frames before verification.

    The verifier checks origin and authenticity using the original client data.
    Separately forbid framed ceremonies, even if their inner origin is correct.
    """

    if not isinstance(credential, dict):
        raise PasskeyCeremonyError("Invalid passkey credential.")
    raw_id = credential.get("rawId")
    # WebAuthn permits up to 1023 bytes, encoded without base64url padding.
    if (
        not isinstance(raw_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{2,1364}", raw_id)
        or raw_id != credential.get("id")
    ):
        raise PasskeyCeremonyError("Invalid passkey credential ID.")
    response = credential.get("response")
    if not isinstance(response, dict) or not isinstance(response.get("clientDataJSON"), str):
        raise PasskeyCeremonyError("Passkey client data was missing.")
    try:
        client_data = json.loads(base64url_to_bytes(response["clientDataJSON"]))
    except (ValueError, RecursionError) as exc:
        raise PasskeyCeremonyError("Invalid passkey client data.") from exc
    if (
        not isinstance(client_data, dict)
        or client_data.get("crossOrigin", False) is not False
        or "topOrigin" in client_data
    ):
        raise PasskeyCeremonyError("Invalid passkey ceremony origin.")
    return raw_id


def _transports_from_registration_response(credential: dict) -> list[str]:
    """Extract optional authenticator transports from the browser registration response."""

    response = credential.get("response")
    if not isinstance(response, dict):
        return []
    transports = response.get("transports")
    if not isinstance(transports, list):
        return []
    return [
        transport.value for transport in AuthenticatorTransport if transport.value in transports
    ]


def _stored_counter(value: int) -> int:
    """Reject WebAuthn uint32 values outside the signed PostgreSQL INTEGER column."""

    if not 0 <= value <= 2_147_483_647:
        raise PasskeyCeremonyError("Unsupported authenticator signature counter.")
    return value


def finish_passkey_registration(
    db: Session,
    request: Request,
    credential: dict,
    settings: Settings,
) -> PasskeyCredential:
    """Verify and persist a WebAuthn registration response."""

    context = _consume_context(db, request, settings, "register")
    credential_id = _validate_credential(credential)
    try:
        verification = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(context.challenge),
            expected_rp_id=context.rp_id,
            expected_origin=context.origin,
            require_user_verification=True,
        )
    except _INVALID_RESPONSE as exc:
        raise PasskeyCeremonyError("Passkey registration response could not be verified.") from exc

    if credential_id != bytes_to_base64url(verification.credential_id):
        raise PasskeyCeremonyError("The registered credential ID did not match.")

    passkey = PasskeyCredential(
        credential_id=credential_id,
        user_handle=passkey_user_handle_text(settings),
        username=settings.web_login_username.strip(),
        public_key=bytes_to_base64url(verification.credential_public_key),
        sign_count=_stored_counter(verification.sign_count),
        transports=_transports_from_registration_response(credential),
        aaguid=verification.aaguid,
        credential_type=verification.credential_type.value,
        device_type=verification.credential_device_type.value,
        backed_up=verification.credential_backed_up,
    )
    try:
        # Let the unique index decide simultaneous registrations. A savepoint
        # preserves the earlier challenge deletion even if the key already exists.
        with db.begin_nested():
            db.add(passkey)
            db.flush()
    except IntegrityError as exc:
        if (
            db.scalar(
                select(PasskeyCredential.id).where(PasskeyCredential.credential_id == credential_id)
            )
            is None
        ):
            raise
        raise PasskeyCeremonyError("That passkey is already configured.") from exc
    return passkey


def finish_passkey_authentication(
    db: Session,
    request: Request,
    credential: dict,
    settings: Settings,
) -> PasskeyCredential:
    """Verify a WebAuthn assertion and update the stored passkey sign count."""

    return _finish_assertion(db, request, credential, settings, purpose="login")


def finish_passkey_confirmation(
    db: Session,
    request: Request,
    credential: dict,
    settings: Settings,
    *,
    action: str,
) -> PasskeyCredential:
    """Consume proof for the requested change without establishing a login."""

    return _finish_assertion(
        db, request, credential, settings, purpose=_confirmation_purpose(action)
    )


def _finish_assertion(
    db: Session,
    request: Request,
    credential: dict,
    settings: Settings,
    *,
    purpose: str,
) -> PasskeyCredential:
    """Verify the signature under the original account, operation and site policy."""

    context = _consume_context(db, request, settings, purpose)
    credential_id = _validate_credential(credential)
    # Serialize signature counter updates when two *different* challenges are
    # outstanding for the same credential.
    passkey = db.scalar(
        _account_keys(settings)
        .where(PasskeyCredential.credential_id == credential_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if passkey is None:
        raise PasskeyCeremonyError("Passkey credential is not configured.")

    user_handle = credential["response"].get("userHandle")
    if user_handle is not None and user_handle != passkey.user_handle:
        raise PasskeyCeremonyError("Passkey user handle did not match.")

    try:
        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(context.challenge),
            expected_rp_id=context.rp_id,
            expected_origin=context.origin,
            credential_public_key=base64url_to_bytes(passkey.public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
    except _INVALID_RESPONSE as exc:
        raise PasskeyCeremonyError(
            "Passkey authentication response could not be verified."
        ) from exc

    passkey.sign_count = _stored_counter(verification.new_sign_count)
    passkey.device_type = verification.credential_device_type.value
    passkey.backed_up = verification.credential_backed_up
    passkey.last_used_at = utc_now()
    return passkey
