"""Delegated read-only Microsoft Graph public-client PKCE authentication."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cloudthrum.core._fs_safety import open_private_regular_file, validate_private_directory
from cloudthrum.core.logging_utils import sanitize_log_line

_TRUSTED_AUTH_HOST = "login.microsoftonline.com"
_TRUSTED_GRAPH_HOST = "graph.microsoft.com"
_MIN_READONLY_SCOPES = ("Files.Read", "User.Read", "offline_access")
_MAX_AUTH_RESPONSE_BYTES = 1024 * 1024


class AuthError(RuntimeError):
    """Raised when Microsoft Graph authentication or verification fails."""


class AuthCancelledError(AuthError):
    """Raised when authentication is cancelled by the user."""


@dataclass(frozen=True)
class PkceChallenge:
    """OAuth 2.0 PKCE S256 verifier, challenge, and anti-CSRF state."""

    code_verifier: str
    code_challenge: str
    state: str
    redirect_uri: str


@dataclass(frozen=True)
class VerifiedAccountIdentity:
    """Account and drive identity obtained strictly from Graph `/me` and `/me/drive`."""

    account_id: str
    drive_id: str
    user_principal_name: str
    drive_type: str = "personal"


@dataclass(frozen=True)
class GraphTokenBundle:
    """Private delegated Graph token bundle (strictly separate from OneDrive CLI tokens)."""

    access_token: str
    refresh_token: str
    expires_at: datetime
    scope: tuple[str, ...]
    identity: VerifiedAccountIdentity

    def is_expired(self, now: datetime | None = None, skew_seconds: int = 60) -> bool:
        """Return True if the access token is expired or within `skew_seconds` of expiry."""
        check = now if now is not None else datetime.now(timezone.utc)
        return check >= (self.expires_at - timedelta(seconds=skew_seconds))


def generate_pkce_challenge(
    redirect_uri: str = "http://localhost:8765/callback",
) -> PkceChallenge:
    """Generate a cryptographic PKCE S256 challenge and state without client secrets."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    return PkceChallenge(
        code_verifier=verifier,
        code_challenge=challenge,
        state=state,
        redirect_uri=redirect_uri,
    )


def build_authorize_url(
    client_id: str,
    pkce: PkceChallenge,
    scopes: tuple[str, ...] = _MIN_READONLY_SCOPES,
) -> str:
    """Build the Microsoft personal-account OAuth 2.0 PKCE authorization URL."""
    if not client_id.strip():
        raise AuthError("Public client_id must not be empty.")
    params = urllib.parse.urlencode(
        {
            "client_id": client_id.strip(),
            "response_type": "code",
            "redirect_uri": pkce.redirect_uri,
            "response_mode": "query",
            "scope": " ".join(scopes),
            "code_challenge": pkce.code_challenge,
            "code_challenge_method": "S256",
            "state": pkce.state,
            "prompt": "select_account",
        }
    )
    return f"https://{_TRUSTED_AUTH_HOST}/consumers/oauth2/v2.0/authorize?{params}"


def _validate_trusted_https_url(url: str, expected_host: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise AuthError("Refusing non-HTTPS authentication/Graph endpoint.")
    if parsed.username is not None or parsed.password is not None:
        raise AuthError("Refusing URL containing userinfo credentials.")
    if parsed.hostname != expected_host or parsed.port is not None:
        raise AuthError(f"Refusing untrusted host in endpoint: {parsed.hostname!r}")


class _NoUntrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Blocks redirects to untrusted hosts or non-HTTPS schemes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise AuthError("HTTP redirects are disabled on authenticated Graph/token requests.")


def default_https_json_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    form_data: dict[str, str] | None = None,
    timeout_seconds: float = 15.0,
) -> dict:
    """Execute a bounded, redirect-blocked HTTPS JSON request using stdlib urllib."""
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname not in (_TRUSTED_AUTH_HOST, _TRUSTED_GRAPH_HOST):
        raise AuthError("Refusing request to untrusted host.")
    _validate_trusted_https_url(url, parsed.hostname)

    body = (
        urllib.parse.urlencode(form_data).encode("utf-8")
        if form_data is not None
        else None
    )
    req_headers = dict(headers or {})
    if body is not None:
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    opener = urllib.request.build_opener(_NoUntrustedRedirectHandler())
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            raw = resp.read(_MAX_AUTH_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_AUTH_RESPONSE_BYTES:
                raise AuthError("Authentication/Graph response exceeded size limit.")
            parsed_json = json.loads(raw.decode("utf-8"))
    except AuthError:
        raise
    except urllib.error.HTTPError as exc:
        raise AuthError(f"HTTP {exc.code} during authentication/verification.") from exc
    except Exception as exc:
        raise AuthError(
            f"Network/JSON error: {sanitize_log_line(str(exc), max_chars=160)}"
        ) from exc

    if not isinstance(parsed_json, dict):
        raise AuthError("Malformed JSON object in authentication response.")
    return parsed_json


class PrivateTokenStore:
    """Private `0o600` storage for CloudThrum's read-only Graph token bundle."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self._token_file = state_dir / "graph-discovery-auth.json"

    @property
    def token_file(self) -> Path:
        return self._token_file

    def save(self, bundle: GraphTokenBundle) -> None:
        validate_private_directory(self._state_dir)
        payload = {
            "access_token": bundle.access_token,
            "refresh_token": bundle.refresh_token,
            "expires_at": bundle.expires_at.isoformat(),
            "scope": list(bundle.scope),
            "identity": {
                "account_id": bundle.identity.account_id,
                "drive_id": bundle.identity.drive_id,
                "user_principal_name": bundle.identity.user_principal_name,
                "drive_type": bundle.identity.drive_type,
            },
        }
        fd = open_private_regular_file(
            self._token_file, os.O_WRONLY | os.O_TRUNC, "Graph token store"
        )
        try:
            data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
            os.fsync(fd)
        finally:
            os.close(fd)

    def load(self) -> GraphTokenBundle | None:
        if not self._token_file.exists() and not self._token_file.is_symlink():
            return None
        fd = open_private_regular_file(self._token_file, os.O_RDONLY, "Graph token store")
        try:
            raw = os.read(fd, _MAX_AUTH_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_AUTH_RESPONSE_BYTES:
                raise AuthError("Stored Graph token file exceeds safe size.")
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AuthError(f"Corrupt Graph token store: {exc}") from exc
        finally:
            os.close(fd)

        ident = data["identity"]
        return GraphTokenBundle(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            expires_at=datetime.fromisoformat(data["expires_at"]),
            scope=tuple(data["scope"]),
            identity=VerifiedAccountIdentity(
                account_id=str(ident["account_id"]),
                drive_id=str(ident["drive_id"]),
                user_principal_name=str(ident["user_principal_name"]),
                drive_type=str(ident.get("drive_type", "personal")),
            ),
        )

    def clear(self) -> None:
        if self._token_file.is_symlink() or self._token_file.is_file():
            self._token_file.unlink()


class GraphAuthManager:
    """Manages PKCE token exchange, refresh, disconnect, and Graph identity verification."""

    def __init__(
        self,
        client_id: str,
        token_store: PrivateTokenStore,
        http_requester: Callable[..., dict] = default_https_json_request,
    ) -> None:
        self._client_id = client_id.strip()
        self._store = token_store
        self._http = http_requester

    def verify_authenticated_identity(self, access_token: str) -> VerifiedAccountIdentity:
        """Query Graph `/me` and `/me/drive` to establish verified account/drive identity."""
        headers = {"Authorization": f"Bearer {access_token}"}
        me = self._http("GET", f"https://{_TRUSTED_GRAPH_HOST}/v1.0/me", headers=headers)
        drive = self._http(
            "GET", f"https://{_TRUSTED_GRAPH_HOST}/v1.0/me/drive", headers=headers
        )

        account_id = me.get("id")
        upn = me.get("userPrincipalName") or me.get("mail")
        drive_id = drive.get("id")
        drive_type = drive.get("driveType", "personal")

        if not isinstance(account_id, str) or not account_id:
            raise AuthError("Graph /me response missing verified account id.")
        if not isinstance(drive_id, str) or not drive_id:
            raise AuthError("Graph /me/drive response missing verified drive id.")
        if not isinstance(upn, str) or not upn:
            raise AuthError("Graph /me response missing userPrincipalName.")

        return VerifiedAccountIdentity(
            account_id=account_id,
            drive_id=drive_id,
            user_principal_name=upn,
            drive_type=str(drive_type),
        )

    def exchange_code_with_pkce(
        self,
        code: str,
        pkce: PkceChallenge,
        returned_state: str,
        cancel_event: threading.Event | None = None,
    ) -> GraphTokenBundle:
        """Exchange an authorization code with PKCE and verify Graph account identity."""
        if cancel_event is not None and cancel_event.is_set():
            raise AuthCancelledError("Authentication was cancelled.")
        if returned_state != pkce.state:
            raise AuthError("OAuth state mismatch; possible CSRF or stale flow.")
        if not code.strip():
            raise AuthError("Empty authorization code.")

        token_url = f"https://{_TRUSTED_AUTH_HOST}/consumers/oauth2/v2.0/token"
        resp = self._http(
            "POST",
            token_url,
            form_data={
                "client_id": self._client_id,
                "grant_type": "authorization_code",
                "code": code.strip(),
                "redirect_uri": pkce.redirect_uri,
                "code_verifier": pkce.code_verifier,
                "scope": " ".join(_MIN_READONLY_SCOPES),
            },
        )
        return self._bundle_from_token_response(resp, cancel_event=cancel_event)

    def refresh_if_needed(
        self,
        bundle: GraphTokenBundle,
        cancel_event: threading.Event | None = None,
        now: datetime | None = None,
    ) -> GraphTokenBundle:
        """Refresh expired access token and re-verify Graph account/drive identity."""
        if cancel_event is not None and cancel_event.is_set():
            raise AuthCancelledError("Token refresh cancelled.")
        if not bundle.is_expired(now=now):
            return bundle
        if not bundle.refresh_token:
            raise AuthError("No refresh token available; re-authorization required.")

        token_url = f"https://{_TRUSTED_AUTH_HOST}/consumers/oauth2/v2.0/token"
        resp = self._http(
            "POST",
            token_url,
            form_data={
                "client_id": self._client_id,
                "grant_type": "refresh_token",
                "refresh_token": bundle.refresh_token,
                "scope": " ".join(_MIN_READONLY_SCOPES),
            },
        )
        refreshed = self._bundle_from_token_response(
            resp, fallback_refresh=bundle.refresh_token, cancel_event=cancel_event
        )
        if (
            refreshed.identity.account_id != bundle.identity.account_id
            or refreshed.identity.drive_id != bundle.identity.drive_id
        ):
            raise AuthError(
                "Authenticated Microsoft account or drive changed during token refresh."
            )
        return refreshed

    def disconnect(self) -> None:
        """Disconnect Graph discovery account by clearing stored tokens."""
        self._store.clear()

    def _bundle_from_token_response(
        self,
        resp: dict,
        fallback_refresh: str = "",
        cancel_event: threading.Event | None = None,
    ) -> GraphTokenBundle:
        if cancel_event is not None and cancel_event.is_set():
            raise AuthCancelledError("Authentication was cancelled.")
        access_token = resp.get("access_token")
        refresh_token = resp.get("refresh_token") or fallback_refresh
        expires_in = resp.get("expires_in", 3600)
        if not isinstance(access_token, str) or not access_token:
            raise AuthError("Token response missing access_token.")
        if not isinstance(expires_in, int) or expires_in <= 0:
            raise AuthError("Token response contains invalid expires_in.")

        identity = self.verify_authenticated_identity(access_token)
        scope_str = str(resp.get("scope", " ".join(_MIN_READONLY_SCOPES)))
        bundle = GraphTokenBundle(
            access_token=access_token,
            refresh_token=str(refresh_token),
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in),
            scope=tuple(scope_str.split()),
            identity=identity,
        )
        self._store.save(bundle)
        return bundle


def reconcile_graph_identity_with_profile(
    verified: VerifiedAccountIdentity | None,
    expected_account_id: str | None,
    expected_drive_id: str | None,
) -> tuple[bool, str]:
    """Reconcile Graph identity against expected profile identity evidence."""
    if verified is None:
        return False, "No verified Microsoft Graph account identity is available."
    if not expected_account_id or not expected_drive_id:
        return (
            False,
            "Profile account_id and drive_id are not bound; operational changes "
            "cannot be authorized without independent profile identity evidence.",
        )
    if verified.account_id != expected_account_id:
        return False, "Authenticated Microsoft account does not match the active profile."
    if verified.drive_id != expected_drive_id:
        return False, "Authenticated OneDrive drive does not match the active profile."
    return True, "Verified Microsoft Graph account and drive match active profile."
