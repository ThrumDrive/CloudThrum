"""Delegated read-only Microsoft Graph public-client PKCE authentication."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cloudthrum.core._fs_safety import validate_private_directory
from cloudthrum.core.logging_utils import sanitize_log_line

_TRUSTED_AUTH_HOST = "login.microsoftonline.com"
_TRUSTED_GRAPH_HOST = "graph.microsoft.com"
_MIN_READONLY_SCOPES = ("Files.Read", "User.Read", "offline_access")
_REQUIRED_SCOPES = frozenset({"Files.Read", "User.Read"})
_ALLOWED_SCOPES = frozenset({"Files.Read", "User.Read", "offline_access", "openid", "profile"})
_MAX_AUTH_RESPONSE_BYTES = 1024 * 1024


class AuthError(RuntimeError):
    """Raised when Microsoft Graph authentication, validation, or persistence fails."""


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


def resolve_graph_client_id(state_dir: Path | None = None) -> str | None:
    """Resolve public-client `client_id` from env or private config without code edits."""
    env_id = os.environ.get("CLOUDTHRUM_GRAPH_CLIENT_ID", "").strip()
    if env_id:
        return env_id
    if state_dir is not None:
        cfg_file = state_dir / "graph-client.json"
        if cfg_file.is_file() and not cfg_file.is_symlink():
            try:
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
                cid = str(data.get("client_id", "")).strip()
                if cid:
                    return cid
            except Exception:
                return None
    return None


def generate_pkce_challenge(
    redirect_uri: str = "http://127.0.0.1:8765/callback",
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


def validate_granted_scopes(scope_str: str) -> tuple[str, ...]:
    """Validate that granted scopes include required read-only scopes and nothing broader."""
    granted = tuple(s for s in scope_str.split() if s)
    granted_set = set(granted)
    missing = _REQUIRED_SCOPES - granted_set
    if missing:
        raise AuthError(
            f"Missing required read-only Graph permissions: {sorted(missing)}"
        )
    excessive = granted_set - _ALLOWED_SCOPES
    if excessive:
        raise AuthError(
            f"Refusing unexpectedly broad Graph permissions: {sorted(excessive)}"
        )
    return granted


def parse_token_response(
    resp: dict,
    fallback_refresh: str = "",
) -> tuple[str, str, int, tuple[str, ...]]:
    """Strictly validate an OAuth token response before identity verification."""
    if not isinstance(resp, dict):
        raise AuthError("Token response must be a JSON object.")
    access_token = resp.get("access_token")
    refresh_token = resp.get("refresh_token") or fallback_refresh
    expires_in = resp.get("expires_in")
    scope_raw = resp.get("scope")
    token_type = resp.get("token_type", "Bearer")

    if not isinstance(access_token, str) or not access_token:
        raise AuthError("Token response missing valid access_token.")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise AuthError("Token response missing valid refresh_token.")
    if not isinstance(expires_in, int) or isinstance(expires_in, bool) or expires_in <= 0:
        raise AuthError("Token response contains invalid expires_in.")
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise AuthError("Token response has unsupported token_type.")
    if not isinstance(scope_raw, str) or not scope_raw.strip():
        raise AuthError("Token response missing granted 'scope' field.")

    granted = validate_granted_scopes(scope_raw)
    return access_token, refresh_token, expires_in, granted


def _fsync_dir(directory: Path) -> None:
    try:
        dfd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


class PrivateTokenStore:
    """Atomic, private `0o600` storage for CloudThrum's read-only Graph token bundle."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self._token_file = state_dir / "graph-discovery-auth.json"
        self._store_lock = threading.Lock()

    @property
    def token_file(self) -> Path:
        return self._token_file

    def save(self, bundle: GraphTokenBundle) -> None:
        """Atomically persist token bundle via per-operation temp file, fsync, and os.replace."""
        with self._store_lock:
            validate_private_directory(self._state_dir)
            if self._token_file.is_symlink():
                raise AuthError(f"Refusing symlink token store: {self._token_file}")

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
            tmp_path = (
                self._state_dir
                / f".graph-discovery-auth.tmp.{os.getpid()}.{secrets.token_hex(6)}"
            )

            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(tmp_path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
                written = 0
                while written < len(data):
                    n = os.write(fd, data[written:])
                    if n <= 0:
                        raise AuthError("Short write while persisting Graph token store.")
                    written += n
                os.fsync(fd)
            except Exception:
                os.close(fd)
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                raise
            os.close(fd)

            try:
                os.replace(tmp_path, self._token_file)
                _fsync_dir(self._state_dir)
            except Exception:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                raise

    def load(self) -> GraphTokenBundle | None:
        """Load and strictly validate stored Graph token bundle."""
        with self._store_lock:
            validate_private_directory(self._state_dir)
            if not self._token_file.exists() and not self._token_file.is_symlink():
                return None

            lst = os.lstat(self._token_file)
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
                raise AuthError("Unsafe token store file type or hardlink.")
            uid = os.getuid() if hasattr(os, "getuid") else None
            if uid is not None and lst.st_uid != uid:
                raise AuthError("Unsafe UID on Graph token store.")
            if (lst.st_mode & 0o077) != 0:
                raise AuthError("Unsafe permissions on Graph token store (expected 0600).")
            if lst.st_size > _MAX_AUTH_RESPONSE_BYTES:
                raise AuthError("Stored Graph token file exceeds safe size.")

            flags = os.O_RDONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            if hasattr(os, "O_NONBLOCK"):
                flags |= os.O_NONBLOCK
            fd = os.open(self._token_file, flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                    raise AuthError("Unsafe token store descriptor file type or hardlink.")
                if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                    raise AuthError("Token store changed between lstat and open.")
                if uid is not None and fst.st_uid != uid:
                    raise AuthError("Unsafe UID on Graph token store descriptor.")
                if (fst.st_mode & 0o077) != 0:
                    raise AuthError("Unsafe permissions on Graph token store descriptor.")

                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = os.read(fd, _MAX_AUTH_RESPONSE_BYTES + 1 - total)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_AUTH_RESPONSE_BYTES:
                        raise AuthError("Stored Graph token file exceeds safe size.")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                data = json.loads(raw.decode("utf-8"))
            except AuthError:
                raise
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AuthError(f"Corrupt Graph token store: {exc}") from exc
            finally:
                os.close(fd)

            if not isinstance(data, dict):
                raise AuthError("Malformed Graph token store root object.")
            required = {"access_token", "refresh_token", "expires_at", "scope", "identity"}
            if not required.issubset(data.keys()):
                raise AuthError("Graph token store missing required fields.")

            access_token = data["access_token"]
            refresh_token = data["refresh_token"]
            expires_raw = data["expires_at"]
            scope_raw = data["scope"]
            ident = data["identity"]

            if not isinstance(access_token, str) or not access_token.strip():
                raise AuthError("Graph token store has invalid access_token.")
            if not isinstance(refresh_token, str) or not refresh_token.strip():
                raise AuthError("Graph token store has invalid refresh_token.")
            if not isinstance(expires_raw, str) or not expires_raw.strip():
                raise AuthError("Graph token store has invalid expires_at.")
            if not isinstance(scope_raw, list) or not all(
                isinstance(s, str) and s.strip() for s in scope_raw
            ):
                raise AuthError("Graph token store 'scope' must be a list of nonempty strings.")
            granted_scopes = validate_granted_scopes(" ".join(scope_raw))

            if not isinstance(ident, dict):
                raise AuthError("Graph token store 'identity' must be an object.")
            for key in ("account_id", "drive_id", "user_principal_name"):
                val = ident.get(key)
                if not isinstance(val, str) or not val.strip():
                    raise AuthError(f"Graph token store missing valid identity.{key}.")
            drive_type = ident.get("drive_type", "personal")
            if not isinstance(drive_type, str) or not drive_type.strip():
                raise AuthError("Graph token store has invalid identity.drive_type.")

            try:
                expires_at = datetime.fromisoformat(expires_raw)
            except ValueError as exc:
                raise AuthError("Graph token store has invalid expires_at.") from exc
            if expires_at.tzinfo is None or expires_at.utcoffset() is None:
                raise AuthError("Graph token store expires_at must be timezone-aware.")

            return GraphTokenBundle(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                scope=granted_scopes,
                identity=VerifiedAccountIdentity(
                    account_id=ident["account_id"],
                    drive_id=ident["drive_id"],
                    user_principal_name=ident["user_principal_name"],
                    drive_type=drive_type,
                ),
            )

    def clear(self) -> None:
        with self._store_lock:
            if self._state_dir.exists():
                validate_private_directory(self._state_dir)
            if self._token_file.is_symlink() or self._token_file.is_file():
                self._token_file.unlink()
                _fsync_dir(self._state_dir)


class GraphAuthManager:
    """Serialized PKCE auth, identity/scope verification, refresh, and disconnect."""

    def __init__(
        self,
        client_id: str,
        token_store: PrivateTokenStore,
        http_requester: Callable[..., dict] = default_https_json_request,
    ) -> None:
        self._client_id = client_id.strip()
        self._store = token_store
        self._http = http_requester
        self._lock = threading.RLock()
        self._auth_generation = 0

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
        """Exchange code with PKCE, verify scope & identity, then persist atomically."""
        with self._lock:
            self._auth_generation += 1
            flow_gen = self._auth_generation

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
        access_token, refresh_token, expires_in, granted = parse_token_response(resp)
        identity = self.verify_authenticated_identity(access_token)

        bundle = GraphTokenBundle(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in),
            scope=granted,
            identity=identity,
        )
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelledError("Authentication was cancelled before persistence.")
            if flow_gen != self._auth_generation:
                raise AuthCancelledError("Stale authentication flow fenced before persistence.")
            self._store.save(bundle)
        return bundle

    def refresh_if_needed(
        self,
        bundle: GraphTokenBundle,
        cancel_event: threading.Event | None = None,
        now: datetime | None = None,
    ) -> GraphTokenBundle:
        """Refresh expired token, verify identity & scope, then persist atomically."""
        with self._lock:
            flow_gen = self._auth_generation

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
        access_token, refresh_token, expires_in, granted = parse_token_response(
            resp, fallback_refresh=bundle.refresh_token
        )
        identity = self.verify_authenticated_identity(access_token)

        if (
            identity.account_id != bundle.identity.account_id
            or identity.drive_id != bundle.identity.drive_id
        ):
            raise AuthError(
                "Authenticated Microsoft account or drive changed during token refresh."
            )

        refreshed = GraphTokenBundle(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in),
            scope=granted,
            identity=identity,
        )
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelledError("Token refresh cancelled before persistence.")
            if flow_gen != self._auth_generation:
                raise AuthCancelledError(
                    "Refresh fenced because account was disconnected or re-authorized."
                )
            self._store.save(refreshed)
        return refreshed

    def get_access_token(self) -> str:
        """Return a valid access token from the private store, refreshing if needed."""
        bundle = self._store.load()
        if bundle is None:
            raise AuthError("Not connected to Microsoft Graph; sign in first.")
        refreshed = self.refresh_if_needed(bundle)
        return refreshed.access_token

    def disconnect(self) -> None:
        """Invalidate any in-flight refresh/auth flows and clear stored tokens."""
        with self._lock:
            self._auth_generation += 1
            self._store.clear()


def reconcile_graph_identity_with_profile(
    verified: VerifiedAccountIdentity | None,
    expected_account_id: str | None,
    expected_drive_id: str | None,
) -> tuple[bool, str]:
    """Reconcile Graph identity against independently verified profile identity."""
    if verified is None:
        return False, "No verified Microsoft Graph account identity is available."
    if not expected_account_id or not expected_drive_id:
        return (
            False,
            "Unbound: backend drive identity is not independently verified; "
            "read-only discovery is permitted, but rule application is disabled.",
        )
    if verified.account_id != expected_account_id:
        return False, "Authenticated Microsoft account does not match the active profile."
    if verified.drive_id != expected_drive_id:
        return False, "Authenticated OneDrive drive does not match the active profile."
    return True, "Verified Microsoft Graph account and drive match active profile."
