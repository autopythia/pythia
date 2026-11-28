"""Google OAuth 2.0 login (PKCE + DPoP) for Gemini Interactions per-user quota."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import secrets
import time
from typing import Any, Callable, Mapping, Optional, Sequence, Union
from urllib.parse import urlencode
from urllib.request import Request

from ._account_http import AccountJsonResponse, AccountServiceError, request_oauth_json
from ._oauth_login import (
    CALLBACK_HOST,
    EnvSetting,
    LoginUnavailable,
    OAuthCliProvider,
    OAuthConfigError,
    code_from_address,
    code_jti,
    dpop_key_from_jwk,
    dpop_key_to_jwk,
    dpop_proof,
    generate_dpop_key,
    jwt_claims,
    locked,
    main as _oauth_cli_main,
    optional_token_field,
    pkce,
    read_env_setting,
    secret,
    token_field,
    validate_client_id,
    validate_client_secret,
    validate_https_url,
    wait_for_code,
    write_private_json,
)
from .node.gateway.acme import p256
from .timeouts import DEFAULT_LOGIN_TIMEOUT_SECONDS, DEFAULT_REQUEST_TIMEOUT_SECONDS


GeminiAuthPath = Union[str, os.PathLike[str]]

ENV_CLIENT_ID = "PYTHIA_GEMINI_OAUTH_CLIENT_ID"
ENV_CLIENT_SECRET = "PYTHIA_GEMINI_OAUTH_CLIENT_SECRET"
ENV_AUTH_URI = "PYTHIA_GEMINI_OAUTH_AUTH_URI"
ENV_TOKEN_URI = "PYTHIA_GEMINI_OAUTH_TOKEN_URI"
ENV_REVOKE_URI = "PYTHIA_GEMINI_OAUTH_REVOKE_URI"
ENV_ISSUER = "PYTHIA_GEMINI_OAUTH_ISSUER"

DEFAULT_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_REVOKE_URI = "https://oauth2.googleapis.com/revoke"
DEFAULT_ISSUER = "https://accounts.google.com"
DEFAULT_ISSUERS = frozenset(("https://accounts.google.com", "accounts.google.com"))

QUOTA_SCOPE = "https://www.googleapis.com/auth/generative-language.peruserquota"
SCOPES = f"openid email profile {QUOTA_SCOPE}"
CALLBACK_PATH = "/oauth2callback"
DEFAULT_PORT = 1458
REFRESH_MARGIN_SECONDS = 300
_DEFAULT_EXPIRES_IN_SECONDS = 3599
_ID_TOKEN_CLOCK_SKEW_SECONDS = 60
_REVOKE_WARNING = (
    "Warning: Google revokes every grant issued to this OAuth client's project for "
    "your account, across all machines signed in with it."
)


class GeminiAuthUnavailable(LoginUnavailable):
    """Gemini OAuth credentials are missing, unreadable, or invalid."""


class GeminiRefreshAuthError(AccountServiceError):
    """Permanent OAuth grant or client failure requiring a new /login."""


@dataclass(frozen=True)
class GeminiCredentials:
    """Stored Gemini OAuth credential snapshot; secret material is repr-redacted."""

    client_id: str
    token_uri: str
    access_token: str = field(repr=False)
    expires_at: float
    refresh_token: str = field(repr=False)
    dpop_key: p256.PrivateKey = field(repr=False)
    auth_file: Path
    dpop_nonce: Optional[str] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        client_id = validate_client_id(self.client_id, "credentials.client_id")
        token_uri = validate_https_url(self.token_uri, "credentials.token_uri")
        object.__setattr__(self, "client_id", client_id)
        object.__setattr__(self, "token_uri", token_uri)
        if not isinstance(self.access_token, str) or not self.access_token or any(
            c.isspace() for c in self.access_token
        ):
            raise ValueError("access_token must be a non-empty string without whitespace")
        if not isinstance(self.refresh_token, str) or not self.refresh_token or any(
            c.isspace() for c in self.refresh_token
        ):
            raise ValueError("refresh_token must be a non-empty string without whitespace")
        if (
            isinstance(self.expires_at, bool)
            or not isinstance(self.expires_at, (int, float))
            or not math.isfinite(self.expires_at)
        ):
            raise ValueError("expires_at must be a finite number")
        if not isinstance(self.dpop_key, p256.PrivateKey):
            raise TypeError("dpop_key must be PrivateKey")
        if not isinstance(self.auth_file, Path):
            raise TypeError("auth_file must be Path")
        if self.dpop_nonce is not None and (
            not isinstance(self.dpop_nonce, str)
            or not self.dpop_nonce.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in self.dpop_nonce)
        ):
            raise ValueError("dpop_nonce must be a printable string or None")

    def is_expiring(
        self,
        *,
        now: Optional[float] = None,
        margin_seconds: float = REFRESH_MARGIN_SECONDS,
    ) -> bool:
        current_time = time.time() if now is None else now
        return current_time >= self.expires_at - margin_seconds


@dataclass(frozen=True)
class GeminiOAuthClient:
    """Resolved Gemini OAuth client parameters and where each value came from."""

    client_id_setting: EnvSetting
    client_secret_setting: EnvSetting
    auth_uri_setting: EnvSetting
    token_uri_setting: EnvSetting
    revoke_uri_setting: EnvSetting
    issuer_setting: EnvSetting

    @property
    def client_id(self) -> Optional[str]:
        return self.client_id_setting.value

    @property
    def client_secret(self) -> Optional[str]:
        return self.client_secret_setting.value

    @property
    def auth_uri(self) -> str:
        assert self.auth_uri_setting.value is not None
        return self.auth_uri_setting.value

    @property
    def token_uri(self) -> str:
        assert self.token_uri_setting.value is not None
        return self.token_uri_setting.value

    @property
    def revoke_uri(self) -> str:
        assert self.revoke_uri_setting.value is not None
        return self.revoke_uri_setting.value

    @property
    def issuer(self) -> str:
        assert self.issuer_setting.value is not None
        return self.issuer_setting.value

    def accepted_issuers(self) -> frozenset[str]:
        if self.issuer_setting.source == "default":
            return DEFAULT_ISSUERS
        return frozenset((self.issuer,))


def client_from_environment(
    *,
    require_client_id: bool = True,
    environ: Optional[Mapping[str, str]] = None,
) -> GeminiOAuthClient:
    """Read and validate Gemini OAuth settings from env vars.

    Google's published endpoints default; the client ID has no default and is
    required unless ``require_client_id=False`` (e.g. for ``--status``).
    """
    client = GeminiOAuthClient(
        client_id_setting=read_env_setting(
            ENV_CLIENT_ID,
            default=None,
            validator=validate_client_id,
            environ=environ,
        ),
        client_secret_setting=read_env_setting(
            ENV_CLIENT_SECRET,
            default=None,
            validator=validate_client_secret,
            secret=True,
            environ=environ,
        ),
        auth_uri_setting=read_env_setting(
            ENV_AUTH_URI,
            default=DEFAULT_AUTH_URI,
            validator=validate_https_url,
            environ=environ,
        ),
        token_uri_setting=read_env_setting(
            ENV_TOKEN_URI,
            default=DEFAULT_TOKEN_URI,
            validator=validate_https_url,
            environ=environ,
        ),
        revoke_uri_setting=read_env_setting(
            ENV_REVOKE_URI,
            default=DEFAULT_REVOKE_URI,
            validator=validate_https_url,
            environ=environ,
        ),
        issuer_setting=read_env_setting(
            ENV_ISSUER,
            default=DEFAULT_ISSUER,
            validator=lambda value, name: validate_https_url(
                value, name, strip_trailing_slash=True
            ),
            environ=environ,
        ),
    )
    if require_client_id and client.client_id is None:
        raise OAuthConfigError(
            f"Gemini OAuth is not configured: set {ENV_CLIENT_ID} "
            f"(and {ENV_CLIENT_SECRET} if your OAuth client uses one)."
        )
    return client


def _normalize_path(value: GeminiAuthPath, field_name: str) -> Path:
    if isinstance(value, os.PathLike):
        path = Path(value)
    elif isinstance(value, str):
        if not value.strip():
            raise ValueError(f"{field_name} must not be empty")
        path = Path(value)
    else:
        raise TypeError(f"{field_name} must be a path-like value")
    return path.expanduser()


def default_auth_home() -> Path:
    try:
        return Path.home() / ".pythia" / "gemini-oauth"
    except RuntimeError as exc:
        raise ValueError("could not determine the Gemini OAuth home directory") from exc


def resolve_auth_file(
    *,
    auth_home: Optional[GeminiAuthPath] = None,
    auth_file: Optional[GeminiAuthPath] = None,
) -> Path:
    """Resolve the Gemini OAuth credential file path (~/.pythia/gemini-oauth/credentials.json)."""
    if auth_file is not None:
        return _normalize_path(auth_file, "auth_file")
    if auth_home is not None:
        home = _normalize_path(auth_home, "auth_home")
    else:
        home = default_auth_home()
    return home / "credentials.json"


def _access_expiry(payload: Mapping[str, Any], *, now: Optional[float] = None) -> float:
    current_time = time.time() if now is None else now
    raw = payload.get("expires_in")
    if raw is None:
        return current_time + _DEFAULT_EXPIRES_IN_SECONDS
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
        raise AccountServiceError("Login token response contained an invalid expires_in.")
    return current_time + float(raw)


def _check_id_token(
    id_token: str,
    *,
    client: GeminiOAuthClient,
    expected_nonce: str,
    now: Optional[float] = None,
) -> None:
    current_time = time.time() if now is None else now
    try:
        claims = jwt_claims(id_token)
    except Exception:
        raise AccountServiceError(
            "Google sign-in returned an ID token that failed validation."
        ) from None
    issuer = claims.get("iss")
    audience = claims.get("aud")
    nonce = claims.get("nonce")
    exp = claims.get("exp")
    issuer_ok = isinstance(issuer, str) and issuer in client.accepted_issuers()
    aud_ok = isinstance(audience, str) and audience == client.client_id
    nonce_ok = isinstance(nonce, str) and secrets.compare_digest(
        nonce.encode("utf-8"), expected_nonce.encode("utf-8")
    )
    exp_ok = (
        not isinstance(exp, bool)
        and isinstance(exp, (int, float))
        and math.isfinite(exp)
        and float(exp) > current_time - _ID_TOKEN_CLOCK_SKEW_SECONDS
    )
    if not (issuer_ok and aud_ok and nonce_ok and exp_ok):
        raise AccountServiceError(
            "Google sign-in returned an ID token that failed validation."
        )


def _token_http_error_message(prefix: str, response: AccountJsonResponse) -> str:
    error_part = f" ({response.oauth_error})" if response.oauth_error else ""
    return f"{prefix}: HTTP {response.status}{error_part}{response.diagnostic_suffix}."


def _serialize_credentials(
    *,
    client_id: str,
    token_uri: str,
    access_token: str,
    expires_at: float,
    refresh_token: str,
    dpop_key: p256.PrivateKey,
    dpop_nonce: Optional[str],
) -> dict[str, Any]:
    return {
        "client_id": client_id,
        "token_uri": token_uri,
        "access": access_token,
        "expires_at": expires_at,
        "refresh": refresh_token,
        "dpop_key": dpop_key_to_jwk(dpop_key),
        "dpop_nonce": dpop_nonce,
    }


def load_gemini_credentials(
    *,
    auth_home: Optional[GeminiAuthPath] = None,
    auth_file: Optional[GeminiAuthPath] = None,
) -> GeminiCredentials:
    """Load stored Gemini OAuth credentials without modifying disk state."""
    resolved = resolve_auth_file(auth_home=auth_home, auth_file=auth_file)
    try:
        raw = resolved.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise GeminiAuthUnavailable(
            f"Gemini OAuth credentials not found: {resolved}; use /login to sign in."
        ) from exc
    except OSError as exc:
        raise GeminiAuthUnavailable(
            f"Could not read Gemini OAuth credentials {resolved}: {exc}"
        ) from exc
    except UnicodeError:
        raise GeminiAuthUnavailable("Gemini OAuth credentials are not valid UTF-8.") from None

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GeminiAuthUnavailable(
            f"Could not parse Gemini OAuth credentials {resolved}: {exc}"
        ) from None
    if not isinstance(payload, Mapping):
        raise GeminiAuthUnavailable(f"Gemini OAuth credentials {resolved} must be a JSON object.")
    try:
        dpop_key = dpop_key_from_jwk(payload.get("dpop_key"))
        nonce = payload.get("dpop_nonce")
        return GeminiCredentials(
            client_id=payload.get("client_id"),  # type: ignore[arg-type]
            token_uri=payload.get("token_uri"),  # type: ignore[arg-type]
            access_token=payload.get("access"),  # type: ignore[arg-type]
            expires_at=payload.get("expires_at"),  # type: ignore[arg-type]
            refresh_token=payload.get("refresh"),  # type: ignore[arg-type]
            dpop_key=dpop_key,
            auth_file=resolved,
            dpop_nonce=nonce,
        )
    except (OAuthConfigError, ValueError, TypeError) as exc:
        raise GeminiAuthUnavailable(
            f"Gemini OAuth credentials {resolved} are incomplete or invalid ({exc})."
        ) from None


def login(
    auth_file: Path,
    *,
    notify,
    cancel,
    timeout_seconds=DEFAULT_LOGIN_TIMEOUT_SECONDS,
    request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    callback_port: int = DEFAULT_PORT,
    paste: Optional[Callable[[str], str]] = None,
    opener=None,
    now: Optional[float] = None,
) -> None:
    """Sign in via Google Desktop OAuth (PKCE + DPoP) and save credentials."""
    if cancel.is_set():
        raise AccountServiceError("Login cancelled.")
    client = client_from_environment(require_client_id=True)
    assert client.client_id is not None
    state = secret(32)
    nonce = secret(32)
    verifier, challenge = pkce()
    dpop_key = generate_dpop_key()
    deadline = time.monotonic() + timeout_seconds

    def authorize_url(redirect_uri: str) -> str:
        query = {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "nonce": nonce,
            "prompt": "consent",
        }
        return f"{client.auth_uri}?{urlencode(query)}"

    if paste is not None:
        if callback_port == 0:
            raise AccountServiceError("Paste login requires a nonzero callback port.")
        redirect_uri = f"http://{CALLBACK_HOST}:{callback_port}{CALLBACK_PATH}"
        notify(f"Open this URL to sign in:\n{authorize_url(redirect_uri)}")
        pasted = paste("Paste the final redirect URL from your browser: ")
        if cancel.is_set():
            raise AccountServiceError("Login cancelled.")
        code = code_from_address(pasted, redirect_uri=redirect_uri, state=state)
    else:
        code, redirect_uri = wait_for_code(
            port=callback_port,
            path=CALLBACK_PATH,
            state=state,
            authorize_url=authorize_url,
            notify=notify,
            cancel=cancel,
            timeout_seconds=timeout_seconds,
            deadline=deadline,
        )

    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "client_id": client.client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
    }
    if client.client_secret is not None:
        form["client_secret"] = client.client_secret
    proof = dpop_proof(
        dpop_key,
        "POST",
        client.token_uri,
        jti=code_jti(code),
        now=None if now is None else int(now),
    )
    # Do not retry code exchange and do not keep its DPoP-Nonce (refreshes use a separate nonce).
    response = request_oauth_json(
        Request(
            client.token_uri,
            data=urlencode(form).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "DPoP": proof,
            },
            method="POST",
        ),
        min(request_timeout_seconds, max(0.001, deadline - time.monotonic())),
        opener=opener,
    )
    if response.status != 200 or response.body is None:
        raise AccountServiceError(_token_http_error_message("Google sign-in failed", response))
    access_token = token_field(response.body, "access_token")
    refresh_token = token_field(response.body, "refresh_token")
    id_token = token_field(response.body, "id_token")
    raw_scope = response.body.get("scope")
    granted_scopes = raw_scope.split() if isinstance(raw_scope, str) else []
    if QUOTA_SCOPE not in granted_scopes:
        raise AccountServiceError(
            f"Google did not grant the required scope ({QUOTA_SCOPE}); "
            "sign in again and allow it."
        )
    _check_id_token(id_token, client=client, expected_nonce=nonce, now=now)
    expires_at = _access_expiry(response.body, now=now)
    if cancel.is_set():
        raise AccountServiceError("Login cancelled; credentials were not saved.")
    payload = _serialize_credentials(
        client_id=client.client_id,
        token_uri=client.token_uri,
        access_token=access_token,
        expires_at=expires_at,
        refresh_token=refresh_token,
        dpop_key=dpop_key,
        dpop_nonce=None,
    )
    write_private_json(auth_file, payload, prefix=".gemini-oauth.")


def refresh_gemini_credentials(
    credentials: GeminiCredentials,
    *,
    timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    opener=None,
    now: Optional[float] = None,
) -> GeminiCredentials:
    """Refresh one Gemini OAuth credential snapshot under a file lock with DPoP retries."""
    if not isinstance(credentials, GeminiCredentials):
        raise TypeError("credentials must be GeminiCredentials")
    client = client_from_environment(require_client_id=True)
    assert client.client_id is not None

    with locked(credentials.auth_file):
        current = load_gemini_credentials(auth_file=credentials.auth_file)
        if current.access_token != credentials.access_token:
            return current
        if current.client_id != client.client_id:
            raise GeminiRefreshAuthError(
                "These Gemini credentials belong to another OAuth client; sign in again with /login."
            )

        form: dict[str, str] = {
            "grant_type": "refresh_token",
            "client_id": current.client_id,
            "refresh_token": current.refresh_token,
        }
        if client.client_secret is not None:
            form["client_secret"] = client.client_secret
        encoded_form = urlencode(form).encode("utf-8")

        nonce = current.dpop_nonce
        proof_iat: Optional[int] = None if now is None else int(now)
        clock_adjusted = False
        response: Optional[AccountJsonResponse] = None

        for attempt in range(3):
            proof = dpop_proof(
                current.dpop_key,
                "POST",
                current.token_uri,
                nonce=nonce,
                now=proof_iat,
            )
            response = request_oauth_json(
                Request(
                    current.token_uri,
                    data=encoded_form,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                        "DPoP": proof,
                    },
                    method="POST",
                ),
                timeout_seconds,
                opener=opener,
            )
            if response.status == 200 or attempt == 2:
                break
            if (
                response.oauth_error == "use_dpop_nonce"
                and response.dpop_nonce is not None
                and response.dpop_nonce != nonce
            ):
                nonce = response.dpop_nonce
                continue
            if (
                response.oauth_error == "invalid_dpop_proof"
                and not clock_adjusted
                and response.server_time is not None
            ):
                proof_iat = response.server_time
                clock_adjusted = True
                continue
            break

        assert response is not None
        if response.status != 200 or response.body is None:
            if response.oauth_error in {"invalid_grant", "unauthorized_client"}:
                raise GeminiRefreshAuthError(
                    "Your Gemini OAuth sign-in is no longer valid; run /login to sign in again."
                )
            raise AccountServiceError(
                _token_http_error_message("Google token refresh failed", response)
            )

        access_token = token_field(response.body, "access_token")
        refresh_token = optional_token_field(
            response.body, "refresh_token", current.refresh_token
        )
        assert refresh_token is not None
        expires_at = _access_expiry(response.body, now=now)
        next_nonce = response.dpop_nonce if response.dpop_nonce is not None else nonce
        payload = _serialize_credentials(
            client_id=current.client_id,
            token_uri=current.token_uri,
            access_token=access_token,
            expires_at=expires_at,
            refresh_token=refresh_token,
            dpop_key=current.dpop_key,
            dpop_nonce=next_nonce,
        )
        write_private_json(credentials.auth_file, payload, prefix=".gemini-oauth.")
        return load_gemini_credentials(auth_file=credentials.auth_file)


class GeminiFileCredentialSource:
    """File-backed Gemini OAuth credential loader and DPoP refresher for the adapter."""

    kind = "login"

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> GeminiCredentials:
        return load_gemini_credentials(auth_file=self.path)

    def refresh(
        self,
        credentials: GeminiCredentials,
        *,
        timeout_seconds: float,
        opener: Optional[Callable[..., Any]] = None,
        now: Optional[float] = None,
    ) -> GeminiCredentials:
        return refresh_gemini_credentials(
            credentials,
            timeout_seconds=timeout_seconds,
            opener=opener,
            now=now,
        )


def status(auth_file: Path, *, now: Optional[float] = None) -> str:
    """Render configured and recorded Gemini OAuth status without exposing secrets."""
    client = client_from_environment(require_client_id=False)
    lines = [
        f"auth_file: {auth_file}",
        f"configured.client_id: {client.client_id_setting.describe()}",
        f"configured.client_secret: {client.client_secret_setting.describe()}",
        f"configured.auth_uri: {client.auth_uri_setting.describe()}",
        f"configured.token_uri: {client.token_uri_setting.describe()}",
        f"configured.revoke_uri: {client.revoke_uri_setting.describe()}",
        f"configured.issuer: {client.issuer_setting.describe()}",
    ]
    try:
        creds = load_gemini_credentials(auth_file=auth_file)
    except LoginUnavailable:
        lines.append("credentials: not signed in")
        return "\n".join(lines)
    current_time = time.time() if now is None else now
    expiry_iso = datetime.fromtimestamp(creds.expires_at, tz=timezone.utc).isoformat()
    remaining = int(creds.expires_at - current_time)
    state = "expired" if remaining <= 0 else f"expires in {remaining}s"
    lines.append(f"credentials: signed in ({state}; {expiry_iso})")
    lines.append(f"recorded.client_id: {creds.client_id}")
    lines.append(f"recorded.token_uri: {creds.token_uri}")
    if client.client_id is not None and client.client_id != creds.client_id:
        lines.append("client_match: mismatch (recorded client differs from configured client)")
    return "\n".join(lines)


def logout(auth_file: Path) -> str:
    """Delete only the local Gemini OAuth credential file (never unlinks .lock)."""
    try:
        auth_file.unlink()
    except FileNotFoundError:
        return f"No Gemini credentials found at {auth_file}."
    return f"Removed Gemini credentials at {auth_file}."


def revoke(
    auth_file: Path,
    *,
    timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    opener=None,
) -> str:
    """Revoke the stored Google refresh token via RFC 7009 and remove the local file."""
    client = client_from_environment(require_client_id=False)
    creds = load_gemini_credentials(auth_file=auth_file)
    response = request_oauth_json(
        Request(
            client.revoke_uri,
            data=urlencode({"token": creds.refresh_token}).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        ),
        timeout_seconds,
        opener=opener,
        allow_empty_body=True,
    )
    if response.status != 200:
        raise AccountServiceError(
            _token_http_error_message("Google token revocation failed", response)
        )
    try:
        auth_file.unlink()
    except FileNotFoundError:
        pass
    return f"Revoked Gemini OAuth grant and removed {auth_file}."


_CLI_PROVIDER = OAuthCliProvider(
    prog="python3 -m pythia.interaction.gemini_oauth_login",
    description="Sign in to Gemini Interactions per-user quota via Google OAuth 2.0.",
    default_port=DEFAULT_PORT,
    default_auth_file=lambda: resolve_auth_file(auth_home=None, auth_file=None),
    login=login,
    status=status,
    logout=logout,
    revoke=revoke,
    revoke_warning=_REVOKE_WARNING,
)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    input_fn=input,
    stdout=None,
    stderr=None,
) -> int:
    return _oauth_cli_main(argv, _CLI_PROVIDER, input_fn=input_fn, stdout=stdout, stderr=stderr)


__all__ = [
    "CALLBACK_PATH",
    "DEFAULT_AUTH_URI",
    "DEFAULT_ISSUER",
    "DEFAULT_ISSUERS",
    "DEFAULT_PORT",
    "DEFAULT_REVOKE_URI",
    "DEFAULT_TOKEN_URI",
    "ENV_AUTH_URI",
    "ENV_CLIENT_ID",
    "ENV_CLIENT_SECRET",
    "ENV_ISSUER",
    "ENV_REVOKE_URI",
    "ENV_TOKEN_URI",
    "GeminiAuthUnavailable",
    "GeminiCredentials",
    "GeminiFileCredentialSource",
    "GeminiOAuthClient",
    "GeminiRefreshAuthError",
    "QUOTA_SCOPE",
    "REFRESH_MARGIN_SECONDS",
    "SCOPES",
    "client_from_environment",
    "default_auth_home",
    "load_gemini_credentials",
    "login",
    "logout",
    "main",
    "refresh_gemini_credentials",
    "resolve_auth_file",
    "revoke",
    "status",
]


if __name__ == "__main__":
    raise SystemExit(main())
