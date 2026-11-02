from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import streamlit as st
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from streamlit.errors import StreamlitSecretNotFoundError

from core.database import (
    DatabaseError,
    create_auth_session,
    is_auth_session_active,
    revoke_auth_session,
)


MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 5 * 60
SESSION_TTL_SECONDS = 12 * 60 * 60
SESSION_COOKIE_NAME = "chill_point_director_session"
SESSION_TOKEN_STATE_KEY = "director_session_token"
SESSION_COOKIE_WRITE_PENDING_KEY = "director_cookie_write_pending"
SESSION_COOKIE_DELETE_PENDING_KEY = "director_cookie_delete_pending"
SESSION_COOKIE_DELETE_NONCE_KEY = "director_cookie_delete_nonce"
SESSION_TOKEN_VERSION = 1
MAX_SESSION_TOKEN_LENGTH = 1024
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{40,64}$")
PASSWORD_HASHER = PasswordHasher(
    time_cost=2,
    memory_cost=19_456,
    parallelism=1,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


# This component deliberately uses Streamlit's v2 API. V1 components run in
# sandboxed iframes, so cookies written by them can be partitioned or blocked by
# the browser. V2 executes in the app page and therefore uses the app's
# first-party cookie jar.
_COOKIE_COMPONENT_JS = r"""
function cookieValue(name) {
    const prefix = `${name}=`;
    const row = document.cookie
        .split(";")
        .map((part) => part.trim())
        .find((part) => part.startsWith(prefix));
    if (!row) return "";
    return row.slice(prefix.length);
}

export default function(component) {
    const { data, setStateValue } = component;
    const name = String(data?.name || "");
    const action = String(data?.action || "read");
    let value = "";
    let ok = false;

    try {
        if (action === "set") {
            const token = String(data?.value || "");
            const maxAge = Math.max(0, Number(data?.maxAge || 0));
            const expiresAt = Number(data?.expiresAt || 0);
            const attributes = [
                `Path=/`,
                `Max-Age=${Math.floor(maxAge)}`,
                `Expires=${new Date(expiresAt * 1000).toUTCString()}`,
                `SameSite=Strict`,
            ];
            if (window.location.protocol === "https:") attributes.push("Secure");
            document.cookie = `${name}=${token}; ${attributes.join("; ")}`;
            value = cookieValue(name);
            ok = value === token;
        } else if (action === "delete") {
            const attributes = [
                `Path=/`,
                `Max-Age=0`,
                `Expires=Thu, 01 Jan 1970 00:00:00 GMT`,
                `SameSite=Strict`,
            ];
            if (window.location.protocol === "https:") attributes.push("Secure");
            document.cookie = `${name}=; ${attributes.join("; ")}`;
            value = cookieValue(name);
            ok = value === "";
        } else {
            value = cookieValue(name);
            ok = true;
        }
    } catch (_) {
        value = "";
        ok = false;
    }

    setStateValue("result", JSON.stringify({ready: true, ok, value}));
}
"""

_COOKIE_COMPONENT = st.components.v2.component(
    "chill_point_first_party_session_cookie",
    js=_COOKIE_COMPONENT_JS,
)


@dataclass
class _AttemptState:
    failures: int = 0
    locked_until: float = 0.0


@dataclass(frozen=True)
class SessionClaims:
    session_id: str
    issued_at: int
    expires_at: int


class LoginAttemptLimiter:
    """Process-wide limiter for the application's single director account."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = _AttemptState()

    def seconds_remaining(self) -> int:
        with self._lock:
            remaining = max(0, int(self._state.locked_until - time.time()) + 1)
            if remaining == 0 and self._state.locked_until:
                self._state = _AttemptState()
            return remaining

    def record_failure(self) -> int:
        with self._lock:
            self._state.failures += 1
            if self._state.failures >= MAX_FAILED_ATTEMPTS:
                self._state.locked_until = time.time() + LOCKOUT_SECONDS
                return 0
            return MAX_FAILED_ATTEMPTS - self._state.failures

    def record_success(self) -> None:
        with self._lock:
            self._state = _AttemptState()


@st.cache_resource
def _attempt_limiter() -> LoginAttemptLimiter:
    return LoginAttemptLimiter()


def hash_password(password: str) -> str:
    """Create a salted Argon2id hash suitable for the secrets configuration."""
    return PASSWORD_HASHER.hash(password)


def verify_credentials(
    supplied_login_id: str,
    supplied_password: str,
    configured_login_id: str,
    configured_password_hash: str,
) -> bool:
    """Verify both fields without revealing which one is incorrect."""
    login_matches = hmac.compare_digest(
        supplied_login_id.strip().casefold(),
        configured_login_id.strip().casefold(),
    )
    try:
        password_matches = PASSWORD_HASHER.verify(
            configured_password_hash,
            supplied_password,
        )
    except (InvalidHashError, VerificationError, VerifyMismatchError):
        password_matches = False
    return login_matches and password_matches


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _base64url_decode(value: str) -> bytes:
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Encodage base64url invalide.")
    padding = "=" * (-len(value) % 4)
    decoded = base64.urlsafe_b64decode(value + padding)
    if _base64url_encode(decoded) != value:
        raise ValueError("Encodage base64url non canonique.")
    return decoded


def _session_signing_key(session_secret: str, password_hash: str) -> bytes:
    return hmac.new(
        session_secret.encode("utf-8"),
        b"chill-point/director-session/v1\0" + password_hash.encode("utf-8"),
        hashlib.sha256,
    ).digest()


def _session_id_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("ascii")).hexdigest()


def issue_session_token(
    session_secret: str,
    password_hash: str,
    *,
    now: datetime | None = None,
) -> tuple[str, SessionClaims]:
    """Create a signed opaque session token containing no account credentials."""
    issued_at = int((now or datetime.now(timezone.utc)).timestamp())
    claims = SessionClaims(
        session_id=secrets.token_urlsafe(32),
        issued_at=issued_at,
        expires_at=issued_at + SESSION_TTL_SECONDS,
    )
    payload = json.dumps(
        {
            "exp": claims.expires_at,
            "iat": claims.issued_at,
            "sid": claims.session_id,
            "v": SESSION_TOKEN_VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded_payload = _base64url_encode(payload)
    signature = hmac.new(
        _session_signing_key(session_secret, password_hash),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_base64url_encode(signature)}", claims


def validate_session_token(
    token: str,
    session_secret: str,
    password_hash: str,
    *,
    now: datetime | None = None,
) -> SessionClaims | None:
    """Validate signature, structure, issue time, maximum lifetime, and expiry."""
    if not token or len(token) > MAX_SESSION_TOKEN_LENGTH or token.count(".") != 1:
        return None
    try:
        encoded_payload, encoded_signature = token.split(".", 1)
        supplied_signature = _base64url_decode(encoded_signature)
        expected_signature = hmac.new(
            _session_signing_key(session_secret, password_hash),
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(supplied_signature, expected_signature):
            return None
        raw_claims = json.loads(_base64url_decode(encoded_payload))
        if not isinstance(raw_claims, dict) or set(raw_claims) != {"v", "sid", "iat", "exp"}:
            return None
        if raw_claims["v"] != SESSION_TOKEN_VERSION:
            return None
        if type(raw_claims["iat"]) is not int or type(raw_claims["exp"]) is not int:
            return None
        session_id = raw_claims["sid"]
        if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
            return None
        checked_at = int((now or datetime.now(timezone.utc)).timestamp())
        issued_at = raw_claims["iat"]
        expires_at = raw_claims["exp"]
        if issued_at > checked_at + 60:
            return None
        if expires_at <= checked_at or expires_at <= issued_at:
            return None
        if expires_at - issued_at > SESSION_TTL_SECONDS:
            return None
        return SessionClaims(session_id, issued_at, expires_at)
    except (TypeError, ValueError, UnicodeError, binascii.Error, json.JSONDecodeError):
        return None


def create_persistent_session(
    session_secret: str,
    password_hash: str,
    *,
    now: datetime | None = None,
) -> tuple[str, SessionClaims]:
    token, claims = issue_session_token(
        session_secret,
        password_hash,
        now=now,
    )
    create_auth_session(
        _session_id_hash(claims.session_id),
        datetime.fromtimestamp(claims.expires_at, tz=timezone.utc),
    )
    return token, claims


def validate_persistent_session(
    token: str,
    session_secret: str,
    password_hash: str,
    *,
    now: datetime | None = None,
) -> SessionClaims | None:
    claims = validate_session_token(token, session_secret, password_hash, now=now)
    if claims is None:
        return None
    checked_at = now or datetime.now(timezone.utc)
    if not is_auth_session_active(_session_id_hash(claims.session_id), checked_at):
        return None
    return claims


def revoke_persistent_session(
    token: str,
    session_secret: str,
    password_hash: str,
) -> None:
    claims = validate_session_token(token, session_secret, password_hash)
    if claims is not None:
        revoke_auth_session(_session_id_hash(claims.session_id))


def _secret_section(name: str) -> Mapping[str, Any]:
    try:
        section = st.secrets.get(name, {})
    except (StreamlitSecretNotFoundError, FileNotFoundError):
        return {}
    return section if isinstance(section, Mapping) else {}


def _show_auth_logo(logo_path: str | None) -> None:
    if logo_path:
        st.image(logo_path, width=180)


def _show_missing_configuration(logo_path: str | None) -> None:
    _show_auth_logo(logo_path)
    st.title(":material/lock: Connexion")
    st.write("Cette application de gestion est réservée au dirigeant de l’entreprise.")
    with st.container(border=True):
        st.subheader("Accès dirigeant")
        st.text_input("Identifiant", disabled=True)
        st.text_input("Mot de passe", type="password", disabled=True)
        st.button(
            "Se connecter",
            type="primary",
            icon=":material/login:",
            disabled=True,
        )
    st.warning(
        "L’identifiant, le mot de passe ou le secret de session ne sont pas encore configurés. "
        "Les données commerciales restent verrouillées.",
        icon=":material/lock:",
    )
    st.caption(
        "Créez la configuration locale avec `python scripts/configurer_acces.py`, "
        "puis redémarrez l’application."
    )


def _cookie_action(
    action: str,
    *,
    key: str,
    value: str = "",
    expires_at: int = 0,
) -> Mapping[str, Any] | None:
    result = _COOKIE_COMPONENT(
        key=key,
        data={
            "action": action,
            "name": SESSION_COOKIE_NAME,
            "value": value,
            "expiresAt": expires_at,
            "maxAge": SESSION_TTL_SECONDS,
        },
        default={"result": ""},
        on_result_change=lambda: None,
        height=0,
    )
    try:
        payload = json.loads(str(result.result or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("ready") is not True:
        return None
    return {
        "ready": True,
        "ok": payload.get("ok") is True,
        "value": str(payload.get("value", "")),
    }


def _browser_cookie() -> tuple[bool, str]:
    """Return (browser_read_completed, token) from the first-party cookie jar."""
    try:
        context_value = str(st.context.cookies.get(SESSION_COOKIE_NAME, ""))
        if context_value:
            return True, context_value
    except (AttributeError, KeyError, TypeError):
        pass

    result = _cookie_action("read", key="director_first_party_cookie_reader")
    if result is None:
        return False, ""
    return True, str(result.get("value", ""))


def _set_browser_cookie(token: str, expires_at: int) -> bool | None:
    token_fingerprint = hashlib.sha256(token.encode("ascii")).hexdigest()[:16]
    result = _cookie_action(
        "set",
        key=f"director_first_party_cookie_set_{token_fingerprint}",
        value=token,
        expires_at=expires_at,
    )
    return None if result is None else result.get("ok") is True


def _delete_browser_cookie() -> bool | None:
    nonce = st.session_state.setdefault(SESSION_COOKIE_DELETE_NONCE_KEY, secrets.token_hex(8))
    result = _cookie_action(
        "delete",
        key=f"director_first_party_cookie_delete_{nonce}",
    )
    return None if result is None else result.get("ok") is True


def _queue_cookie_delete() -> None:
    st.session_state[SESSION_COOKIE_DELETE_PENDING_KEY] = True
    st.session_state[SESSION_COOKIE_DELETE_NONCE_KEY] = secrets.token_hex(8)


def _complete_pending_cookie_actions(
    session_secret: str,
    password_hash: str,
) -> bool:
    skip_cookie_restore = False
    if st.session_state.get(SESSION_COOKIE_DELETE_PENDING_KEY):
        # Revocation in PostgreSQL is authoritative. Keep the first-party
        # component mounted for best-effort browser cleanup, but never leave
        # the user blocked waiting for a client-side acknowledgement.
        _delete_browser_cookie()
        st.session_state.pop(SESSION_COOKIE_DELETE_PENDING_KEY, None)
        st.session_state.pop(SESSION_COOKIE_DELETE_NONCE_KEY, None)
        skip_cookie_restore = True

    pending_write = st.session_state.get(SESSION_COOKIE_WRITE_PENDING_KEY)
    if isinstance(pending_write, Mapping):
        token = str(pending_write.get("token", ""))
        expires_at = int(pending_write.get("expires_at", 0))
        written = _set_browser_cookie(token, expires_at)
        if written is None:
            st.caption("Enregistrement de la session sécurisée…")
            st.stop()
        st.session_state.pop(SESSION_COOKIE_WRITE_PENDING_KEY, None)
        if not written:
            try:
                revoke_persistent_session(token, session_secret, password_hash)
            except DatabaseError:
                pass
            finally:
                _clear_auth_state()
            st.error(
                "Le navigateur a refusé l’enregistrement de la session sécurisée.",
                icon=":material/cookie_off:",
            )
            st.stop()
    return skip_cookie_restore


def _clear_auth_state() -> None:
    st.session_state.pop("director_authenticated", None)
    st.session_state.pop("director_display_name", None)
    st.session_state.pop(SESSION_TOKEN_STATE_KEY, None)


def logout_director() -> None:
    access = _secret_section("access")
    session_secret = str(access.get("session_secret", "")).strip()
    password_hash = str(access.get("password_hash", "")).strip()
    token = str(st.session_state.get(SESSION_TOKEN_STATE_KEY, ""))
    if not token:
        cookie_ready, cookie_token = _browser_cookie()
        token = cookie_token if cookie_ready else ""
    try:
        if token and session_secret and password_hash:
            revoke_persistent_session(token, session_secret, password_hash)
    finally:
        _clear_auth_state()
        _queue_cookie_delete()


def require_director_auth(logo_path: str | None = None) -> Mapping[str, str]:
    """Stop before business data is loaded unless the director is authenticated."""
    access = _secret_section("access")
    configured_login_id = str(access.get("login_id", "")).strip()
    configured_password_hash = str(access.get("password_hash", "")).strip()
    session_secret = str(access.get("session_secret", "")).strip()
    display_name = str(access.get("display_name", "Dirigeant")).strip() or "Dirigeant"

    if (
        not configured_login_id
        or not configured_password_hash.startswith("$argon2id$")
        or len(session_secret) < 32
    ):
        _show_missing_configuration(logo_path)
        st.stop()

    skip_cookie_restore = _complete_pending_cookie_actions(
        session_secret,
        configured_password_hash,
    )

    state_token = str(st.session_state.get(SESSION_TOKEN_STATE_KEY, ""))
    if state_token and validate_persistent_session(
        state_token,
        session_secret,
        configured_password_hash,
    ):
        st.session_state.director_authenticated = True
        return {"name": st.session_state.get("director_display_name", display_name)}

    _clear_auth_state()
    if skip_cookie_restore:
        cookie_ready, cookie_token = True, ""
    else:
        cookie_ready, cookie_token = _browser_cookie()
    if not cookie_ready:
        st.caption("Vérification de la session sécurisée…")
        st.stop()
    if cookie_token and validate_persistent_session(
        cookie_token,
        session_secret,
        configured_password_hash,
    ):
        st.session_state.director_authenticated = True
        st.session_state.director_display_name = display_name
        st.session_state[SESSION_TOKEN_STATE_KEY] = cookie_token
        return {"name": display_name}
    if cookie_token:
        _delete_browser_cookie()

    _show_auth_logo(logo_path)
    st.title(":material/lock: Connexion")
    st.write("Cette application de gestion est réservée au dirigeant de l’entreprise.")

    limiter = _attempt_limiter()
    locked_for = limiter.seconds_remaining()
    with st.container(border=True):
        st.subheader("Accès dirigeant")
        with st.form("director_login", clear_on_submit=False):
            login_id = st.text_input(
                "Identifiant",
                autocomplete="username",
                disabled=locked_for > 0,
            )
            password = st.text_input(
                "Mot de passe",
                type="password",
                autocomplete="current-password",
                disabled=locked_for > 0,
            )
            submitted = st.form_submit_button(
                "Se connecter",
                type="primary",
                icon=":material/login:",
                disabled=locked_for > 0,
            )

        if locked_for > 0:
            minutes, seconds = divmod(locked_for, 60)
            st.error(
                f"Trop de tentatives. Réessayez dans {minutes:02d}:{seconds:02d}.",
                icon=":material/lock_clock:",
            )
        elif submitted:
            if verify_credentials(
                login_id,
                password,
                configured_login_id,
                configured_password_hash,
            ):
                try:
                    token, claims = create_persistent_session(
                        session_secret,
                        configured_password_hash,
                    )
                except DatabaseError:
                    st.error(
                        "La session sécurisée n’a pas pu être créée. Réessayez dans un instant.",
                        icon=":material/database_off:",
                    )
                    st.stop()
                limiter.record_success()
                st.session_state.director_authenticated = True
                st.session_state.director_display_name = display_name
                st.session_state[SESSION_TOKEN_STATE_KEY] = token
                st.session_state[SESSION_COOKIE_WRITE_PENDING_KEY] = {
                    "token": token,
                    "expires_at": claims.expires_at,
                }
                st.rerun()
            attempts_left = limiter.record_failure()
            if attempts_left:
                st.error(
                    f"Identifiant ou mot de passe incorrect. {attempts_left} tentative(s) restante(s).",
                    icon=":material/error:",
                )
            else:
                st.error(
                    "Trop de tentatives. L’accès est bloqué pendant cinq minutes.",
                    icon=":material/lock_clock:",
                )

    st.stop()
