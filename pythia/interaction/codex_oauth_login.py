"""Explicit ChatGPT/Codex OAuth login; no model, terminal, or interaction-log ownership."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os  # Keep module reference so tests patching codex_oauth_login.os.replace intercept saves.
from pathlib import Path
import time
from typing import Mapping, Optional, Sequence
from urllib.parse import urlencode
from urllib.request import Request

from ._account_http import AccountServiceError, request_json
from ._oauth_login import (
    CALLBACK_HOST,
    EnvSetting,
    LoginUnavailable,
    OAuthCliProvider,
    OAuthProvenance,
    callback_failure,
    code_from_address,
    jwt_claims,
    main as _oauth_cli_main,
    optional_token_field,
    pkce,
    read_env_setting,
    secret,
    token_field,
    validate_client_id,
    validate_https_url,
    wait_for_code,
    write_private_json,
)
from .codex_auth import CodexAuth
from .codex_auth import CodexCredentials
from .codex_auth import _resolve_auth_file
from .codex_auth import load_codex_credentials
from .timeouts import DEFAULT_LOGIN_TIMEOUT_SECONDS, DEFAULT_REQUEST_TIMEOUT_SECONDS


_ISSUER = "https://auth.openai.com"
_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_ORIGINATOR = "codex_cli_rs"
_CALLBACK_PATH = "/auth/callback"
_DEFAULT_PORT = 1457
_SCOPE = "openid profile email offline_access api.connectors.read api.connectors.invoke"

ENV_CLIENT_ID = "PYTHIA_CODEX_OAUTH_CLIENT_ID"
ENV_ISSUER = "PYTHIA_CODEX_OAUTH_ISSUER"
ENV_ORIGINATOR = "PYTHIA_CODEX_OAUTH_ORIGINATOR"


@dataclass(frozen=True)
class CodexOAuthClient:
    """Resolved Codex OAuth client parameters and where each value came from."""

    client_id_setting: EnvSetting
    issuer_setting: EnvSetting
    originator_setting: EnvSetting

    @property
    def client_id(self) -> str:
        assert self.client_id_setting.value is not None
        return self.client_id_setting.value

    @property
    def issuer(self) -> str:
        assert self.issuer_setting.value is not None
        return self.issuer_setting.value

    @property
    def originator(self) -> str:
        assert self.originator_setting.value is not None
        return self.originator_setting.value


def client_from_environment(
    environ: Optional[Mapping[str, str]] = None,
) -> CodexOAuthClient:
    """Read and validate Codex OAuth settings from env vars, falling back to defaults."""
    return CodexOAuthClient(
        client_id_setting=read_env_setting(
            ENV_CLIENT_ID,
            default=_CLIENT_ID,
            validator=validate_client_id,
            environ=environ,
        ),
        issuer_setting=read_env_setting(
            ENV_ISSUER,
            default=_ISSUER,
            validator=lambda value, name: validate_https_url(
                value, name, strip_trailing_slash=True
            ),
            environ=environ,
        ),
        originator_setting=read_env_setting(
            ENV_ORIGINATOR,
            default=_ORIGINATOR,
            validator=validate_client_id,
            environ=environ,
        ),
    )


def _account_id(id_token: str) -> str:
    # The token comes from the trusted TLS token exchange, not command input.
    try:
        payload = jwt_claims(id_token)
        account = payload["https://api.openai.com/auth"]["chatgpt_account_id"]
        if not isinstance(account, str) or not account or any(c.isspace() for c in account):
            raise ValueError
        return account
    except Exception:
        raise AccountServiceError("Login response did not identify a Codex account.") from None


def _codex_refusal(code, description):
    if code == "access_denied" and "missing_codex_entitlement" in description.lower():
        return (
            "Codex is not enabled for this workspace. Ask your workspace administrator "
            "for access, then run /login again.",
            "Codex is not enabled for your workspace. Contact your workspace "
            "administrator, then return to the terminal.",
        )
    return None


def _callback_failure(params, state):
    """Return fixed (terminal, browser) text for a Codex provider error callback."""
    return callback_failure(params, state, refusal=_codex_refusal)


def _save_credentials(path: Path, tokens: dict) -> None:
    try:
        try:
            original = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(original, dict):
                raise ValueError
        except FileNotFoundError:
            original = {}
        # Keep unrelated fields, but replace the previous authentication mode.
        payload = {
            **original,
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": tokens,
            "last_refresh": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        raise AccountServiceError(
            "Credentials could not be saved; check the credential file and its directory."
        ) from None
    write_private_json(path, payload, prefix=".auth.")


def login(
    auth_file: Path,
    *,
    notify,
    cancel,
    workspace_id=None,
    expected_account=None,
    timeout_seconds=DEFAULT_LOGIN_TIMEOUT_SECONDS,
    request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    callback_port=_DEFAULT_PORT,
    paste=None,
    opener=None,
) -> None:
    """Write credentials after explicit login. Challenge text is transient only."""
    if cancel.is_set():
        raise AccountServiceError("Login cancelled.")
    if workspace_id and expected_account and workspace_id != expected_account:
        raise AccountServiceError("Account switching requires a fresh session.")
    client = client_from_environment()
    state = secret(32)
    verifier, challenge = pkce()
    deadline = time.monotonic() + timeout_seconds

    def authorize_url(redirect_uri: str) -> str:
        query = {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "scope": _SCOPE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "state": state,
            "originator": client.originator,
        }
        if workspace_id or expected_account:
            query["allowed_workspace_id"] = workspace_id or expected_account
        return f"{client.issuer}/oauth/authorize?{urlencode(query)}"

    if paste is not None:
        if callback_port == 0:
            raise AccountServiceError("Paste login requires a nonzero callback port.")
        redirect_uri = f"http://{CALLBACK_HOST}:{callback_port}{_CALLBACK_PATH}"
        notify(f"Open this URL to sign in:\n{authorize_url(redirect_uri)}")
        pasted = paste("Paste the final redirect URL from your browser: ")
        if cancel.is_set():
            raise AccountServiceError("Login cancelled.")
        code = code_from_address(
            pasted,
            redirect_uri=redirect_uri,
            state=state,
            refusal=_codex_refusal,
        )
    else:
        code, redirect_uri = wait_for_code(
            port=callback_port,
            path=_CALLBACK_PATH,
            state=state,
            authorize_url=authorize_url,
            notify=notify,
            cancel=cancel,
            timeout_seconds=timeout_seconds,
            deadline=deadline,
            refusal=_codex_refusal,
        )
    data = urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": client.client_id,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        }
    ).encode()
    response = request_json(
        Request(
            f"{client.issuer}/oauth/token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        ),
        min(request_timeout_seconds, max(0.001, deadline - time.monotonic())),
        opener=opener,
    )
    tokens = {key: token_field(response, key) for key in ("access_token", "refresh_token", "id_token")}
    account = _account_id(tokens["id_token"])
    if any(expected and account != expected for expected in (expected_account, workspace_id)):
        raise AccountServiceError("Account mismatch; previous credentials were not replaced.")
    CodexAuth(tokens["access_token"], account)  # Validate before replacing any file.
    tokens["account_id"] = account
    tokens["oauth_provenance"] = OAuthProvenance(
        issuer=client.issuer,
        client_id=client.client_id,
    ).to_dict()
    if cancel.is_set():
        raise AccountServiceError("Login cancelled; credentials were not saved.")
    _save_credentials(auth_file, tokens)


def refresh_codex_credentials(
    credentials: CodexCredentials,
    *,
    timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    opener=None,
) -> CodexCredentials:
    """Refresh one same-account ChatGPT credential snapshot and persist it."""
    if not isinstance(credentials, CodexCredentials):
        raise TypeError("credentials must be CodexCredentials")
    current = load_codex_credentials(auth_file=credentials.auth_file)
    if current != credentials:
        if (
            credentials.auth.account_id is not None
            and current.auth.account_id != credentials.auth.account_id
        ):
            raise AccountServiceError(
                "Codex credential account changed before token refresh."
            )
        return current
    if credentials.refresh_token is None:
        raise AccountServiceError(
            "Codex credentials do not contain a refresh token; use /login."
        )
    if credentials.oauth_provenance is not None:
        issuer = credentials.oauth_provenance.issuer
        client_id = credentials.oauth_provenance.client_id
    else:
        client = client_from_environment()
        issuer = client.issuer
        client_id = client.client_id
    request_body = json.dumps(
        {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": credentials.refresh_token,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    response = request_json(
        Request(
            f"{issuer}/oauth/token",
            data=request_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        ),
        timeout_seconds,
        opener=opener,
    )
    access_token = optional_token_field(
        response,
        "access_token",
        credentials.auth.access_token,
    )
    refresh_token = optional_token_field(
        response,
        "refresh_token",
        credentials.refresh_token,
    )
    returned_id_token = response.get("id_token")
    id_token = optional_token_field(response, "id_token", credentials.id_token)
    if returned_id_token is not None:
        account_id = _account_id(id_token)
    elif credentials.auth.account_id is not None:
        account_id = credentials.auth.account_id
    else:
        account_id = _account_id(id_token) if id_token is not None else None
    if (
        credentials.auth.account_id is not None
        and account_id != credentials.auth.account_id
    ):
        raise AccountServiceError(
            "Refreshed credentials identified a different Codex account."
        )
    CodexAuth(access_token, account_id)
    latest = load_codex_credentials(auth_file=credentials.auth_file)
    if latest != credentials:
        if (
            credentials.auth.account_id is not None
            and latest.auth.account_id != credentials.auth.account_id
        ):
            raise AccountServiceError(
                "Codex credential account changed during token refresh."
            )
        return latest
    try:
        current_payload = json.loads(
            credentials.auth_file.read_text(encoding="utf-8")
        )
        current_tokens = current_payload.get("tokens", {})
        if not isinstance(current_tokens, dict):
            current_tokens = {}
    except Exception:
        current_tokens = {}
    tokens = {
        **current_tokens,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "account_id": account_id,
    }
    if id_token is not None:
        tokens["id_token"] = id_token
    _save_credentials(credentials.auth_file, tokens)
    return load_codex_credentials(auth_file=credentials.auth_file)


def status(auth_file: Path) -> str:
    """Render configured and recorded Codex OAuth status without exposing secrets."""
    client = client_from_environment()
    lines = [
        f"auth_file: {auth_file}",
        f"configured.client_id: {client.client_id_setting.describe()}",
        f"configured.issuer: {client.issuer_setting.describe()}",
        f"configured.originator: {client.originator_setting.describe()}",
    ]
    try:
        creds = load_codex_credentials(auth_file=auth_file)
    except LoginUnavailable:
        lines.append("credentials: not signed in")
        return "\n".join(lines)
    lines.append("credentials: signed in")
    lines.append(f"refresh_token: {'present' if creds.refresh_token else 'absent'}")
    if creds.oauth_provenance is not None:
        lines.append(f"recorded.client_id: {creds.oauth_provenance.client_id}")
        lines.append(f"recorded.issuer: {creds.oauth_provenance.issuer}")
    else:
        lines.append("recorded.client_id: (none; legacy file)")
        lines.append("recorded.issuer: (none; legacy file)")
    return "\n".join(lines)


def logout(auth_file: Path) -> str:
    """Delete the local Codex credential file."""
    try:
        auth_file.unlink()
    except FileNotFoundError:
        return f"No Codex credentials found at {auth_file}."
    return f"Removed Codex credentials at {auth_file}."


_CLI_PROVIDER = OAuthCliProvider(
    prog="python3 -m pythia.interaction.codex_oauth_login",
    description="Sign in to Codex/ChatGPT via OAuth 2.0.",
    default_port=_DEFAULT_PORT,
    default_auth_file=lambda: _resolve_auth_file(codex_home=None, auth_file=None),
    login=login,
    status=status,
    logout=logout,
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
    "CodexOAuthClient",
    "ENV_CLIENT_ID",
    "ENV_ISSUER",
    "ENV_ORIGINATOR",
    "client_from_environment",
    "login",
    "logout",
    "main",
    "refresh_codex_credentials",
    "status",
]


if __name__ == "__main__":
    raise SystemExit(main())
