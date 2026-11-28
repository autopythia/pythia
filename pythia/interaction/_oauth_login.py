"""Shared standard OAuth 2.0 building blocks for Codex and Gemini sign-in."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlsplit

from ._account_http import AccountServiceError
from .node.gateway.acme import jws, p256


# Bound, advertised in redirect_uri, and required as the callback Host (RFC 8252 section 8.3).
CALLBACK_HOST = "127.0.0.1"
OAUTH_ERROR_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}")
CALLBACK_FAILED_TEXT = "Sign-in failed. Return to the terminal for details."
_MAX_CALLBACK_URL_LENGTH = 8192
_MAX_QUERY_FIELDS = 16
_MAX_IDENTIFIER_LENGTH = 256
_MAX_URL_LENGTH = 2048


class LoginUnavailable(ValueError):
    """OAuth login credentials are missing or unreadable, distinct from bad config."""


class OAuthConfigError(ValueError):
    """OAuth client environment configuration is missing or invalid."""


@dataclass(frozen=True)
class EnvSetting:
    """One OAuth client setting read from an environment variable or default."""

    name: str
    value: Optional[str] = field(repr=False)
    source: str  # "env", "default", or "unset"
    secret: bool = False

    def describe(self) -> str:
        """Safe one-line summary for --status; never exposes secret values."""
        if self.source == "unset" or self.value is None:
            return f"unset ({self.name})"
        if self.secret:
            origin = self.name if self.source == "env" else "default"
            return f"set ({origin})"
        origin = self.name if self.source == "env" else "default"
        return f"{self.value} ({origin})"


@dataclass(frozen=True)
class OAuthProvenance:
    """Authority recorded at sign-in so refreshes go to the same issuer and client."""

    issuer: str
    client_id: str

    def __post_init__(self) -> None:
        issuer = validate_https_url(
            self.issuer,
            "oauth_provenance.issuer",
            strip_trailing_slash=True,
        )
        client_id = validate_client_id(self.client_id, "oauth_provenance.client_id")
        object.__setattr__(self, "issuer", issuer)
        object.__setattr__(self, "client_id", client_id)

    def to_dict(self) -> dict[str, str]:
        return {"issuer": self.issuer, "client_id": self.client_id}

    @classmethod
    def from_mapping(cls, value: Any) -> "OAuthProvenance":
        if not isinstance(value, Mapping):
            raise OAuthConfigError("oauth_provenance must be a JSON object.")
        return cls(
            issuer=value.get("issuer"),  # type: ignore[arg-type]
            client_id=value.get("client_id"),  # type: ignore[arg-type]
        )


def _is_printable_ascii_token(value: Any, *, max_length: int = _MAX_IDENTIFIER_LENGTH) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= max_length
        and all(33 <= ord(character) <= 126 for character in value)
    )


def validate_client_id(value: Any, name: str) -> str:
    """Validate an OAuth client ID or originator without echoing its value."""
    if not _is_printable_ascii_token(value):
        raise OAuthConfigError(
            f"{name} must be 1 to {_MAX_IDENTIFIER_LENGTH} printable ASCII characters without whitespace."
        )
    return value


def validate_client_secret(value: Any, name: str) -> str:
    """Validate an OAuth client secret without echoing its value."""
    if not _is_printable_ascii_token(value):
        raise OAuthConfigError(
            f"{name} must be 1 to {_MAX_IDENTIFIER_LENGTH} printable ASCII characters without whitespace."
        )
    return value


def validate_https_url(
    value: Any,
    name: str,
    *,
    strip_trailing_slash: bool = False,
) -> str:
    """Validate an https URL with a host and no credentials, query, or fragment."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_URL_LENGTH
        or any(ord(character) <= 32 or ord(character) == 127 for character in value)
    ):
        raise OAuthConfigError(
            f"{name} must be an https URL with a host and no credentials, query, or fragment."
        )
    parsed = urlsplit(value)
    try:
        _ = parsed.port
    except ValueError:
        raise OAuthConfigError(
            f"{name} must be an https URL with a host and no credentials, query, or fragment."
        ) from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
    ):
        raise OAuthConfigError(
            f"{name} must be an https URL with a host and no credentials, query, or fragment."
        )
    if strip_trailing_slash:
        normalized = value.rstrip("/")
        if not urlsplit(normalized).hostname:
            raise OAuthConfigError(
                f"{name} must be an https URL with a host and no credentials, query, or fragment."
            )
        return normalized
    return value


def read_env_setting(
    name: str,
    *,
    default: Optional[str] = None,
    validator: Callable[[Any, str], str],
    secret: bool = False,
    environ: Optional[Mapping[str, str]] = None,
) -> EnvSetting:
    """Read one env var; unset or whitespace-only uses default (or None)."""
    env = os.environ if environ is None else environ
    raw = env.get(name)
    if raw is None or not raw.strip():
        if default is None:
            return EnvSetting(name=name, value=None, source="unset", secret=secret)
        return EnvSetting(name=name, value=validator(default, name), source="default", secret=secret)
    return EnvSetting(name=name, value=validator(raw, name), source="env", secret=secret)


def pkce() -> Tuple[str, str]:
    """Generate a PKCE (RFC 7636) verifier and S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def secret(nbytes: int = 32) -> str:
    """Generate a URL-safe random token for OAuth state, nonce, or jti."""
    return secrets.token_urlsafe(nbytes)


def token_field(payload: Mapping[str, Any], key: str) -> str:
    """Extract a required non-whitespace string token from a JSON response."""
    value = payload.get(key)
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise AccountServiceError("Login token response was incomplete or invalid.")
    return value


def optional_token_field(payload: Mapping[str, Any], key: str, fallback: Optional[str]) -> Optional[str]:
    """Extract an optional token field, keeping fallback when omitted or null."""
    value = payload.get(key)
    if value is None:
        return fallback
    return token_field(payload, key)


def jwt_claims(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying its signature (for TLS token-endpoint responses)."""
    if not isinstance(token, str):
        raise ValueError("JWT must be a string.")
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise ValueError("JWT must have three segments.")
    part = parts[1]
    raw = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    claims = json.loads(raw)
    if not isinstance(claims, dict):
        raise ValueError("JWT payload must be a JSON object.")
    return claims


def callback_failure(
    params: Mapping[str, Sequence[str]],
    state: str,
    *,
    refusal: Optional[Callable[[Optional[str], str], Optional[Tuple[str, str]]]] = None,
) -> Tuple[str, str]:
    """Return fixed (terminal, browser) text for a provider error callback.

    Only a validated OAuth error identifier is echoed. Any provider description
    may be inspected by ``refusal`` for known markers, never displayed or recorded.
    """
    errors = params.get("error", ())
    descriptions = params.get("error_description", ())
    code = errors[0] if len(errors) == 1 else None
    if code is not None and (not OAUTH_ERROR_CODE.fullmatch(code) or state in code):
        code = None
    description = descriptions[0] if len(descriptions) == 1 else ""
    if refusal is not None:
        custom = refusal(code, description)
        if custom is not None:
            return custom
    if code == "access_denied":
        return (
            "Login was declined by the provider.",
            "Sign-in was declined. Return to the terminal.",
        )
    if code is not None:
        return f"Login failed: the provider returned OAuth error {code}.", CALLBACK_FAILED_TEXT
    return "Login failed: the provider returned an unrecognized error.", CALLBACK_FAILED_TEXT


def wait_for_code(
    *,
    port: int,
    path: str,
    state: str,
    authorize_url: Callable[[str], str],
    notify: Callable[[str], None],
    cancel: threading.Event,
    timeout_seconds: float,
    deadline: Optional[float] = None,
    refusal: Optional[Callable[[Optional[str], str], Optional[Tuple[str, str]]]] = None,
) -> Tuple[str, str]:
    """Listen on loopback for one OAuth callback and return (code, redirect_uri)."""
    code: Optional[str] = None
    failure: Optional[str] = None
    callback_host = ""

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal code, failure
            status, message = 400, "Invalid login callback."
            try:
                parsed = urlsplit(self.path)
                params = parse_qs(parsed.query, max_num_fields=_MAX_QUERY_FIELDS)
                candidate = params.get("state", [])
                if (
                    len(self.path) <= _MAX_CALLBACK_URL_LENGTH
                    and self.headers.get("Host") == callback_host
                    and parsed.path == path
                    and len(candidate) == 1
                    and secrets.compare_digest(candidate[0].encode(), state.encode())
                ):
                    values = params.get("code", [])
                    if code is not None or failure is not None:
                        status, message = 409, "Callback already received."
                    elif "error" in params:
                        failure, message = callback_failure(params, state, refusal=refusal)
                        status = 200
                    elif (
                        len(values) == 1
                        and values[0]
                        and not any(c.isspace() for c in values[0])
                    ):
                        code = values[0]
                        status, message = (
                            200,
                            "Callback received. Check sign-in status in the terminal.",
                        )
                    else:
                        # The provider answered this flow without a usable code; say so now
                        # instead of reporting a timeout at the deadline.
                        failure = (
                            "Login failed: the provider callback did not include a usable "
                            "authorization code."
                        )
                        message = CALLBACK_FAILED_TEXT
            except Exception:
                pass
            try:
                body = message.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

    class Server(HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(1.0)
            return connection, address

        def handle_error(self, request, client_address):
            # A malformed/slow callback must not dump request data to stderr.
            pass

    try:
        server = Server((CALLBACK_HOST, port), Callback)
    except OSError:
        raise AccountServiceError(
            "Could not open the loopback login listener (port may be in use)."
        ) from None
    effective_deadline = time.monotonic() + timeout_seconds if deadline is None else deadline
    callback_host = f"{CALLBACK_HOST}:{server.server_port}"
    redirect_uri = f"http://{callback_host}{path}"
    try:
        url = authorize_url(redirect_uri)
        notify(f"Open this URL to sign in (waiting up to {int(timeout_seconds)}s):\n{url}")
        server.timeout = 0.1
        while (
            code is None
            and failure is None
            and not cancel.is_set()
            and time.monotonic() < effective_deadline
        ):
            server.handle_request()
    finally:
        server.server_close()
    if cancel.is_set():
        raise AccountServiceError("Login cancelled.")
    if failure is not None:
        raise AccountServiceError(failure)
    if code is None:
        raise AccountServiceError("Login timed out.")
    return code, redirect_uri


def code_from_address(
    text: str,
    *,
    redirect_uri: str,
    state: str,
    refusal: Optional[Callable[[Optional[str], str], Optional[Tuple[str, str]]]] = None,
) -> str:
    """Extract and validate an authorization code from a pasted callback URL."""
    if not isinstance(text, str):
        raise AccountServiceError("Invalid pasted callback URL.")
    stripped = text.strip()
    if (
        not stripped
        or len(stripped) > _MAX_CALLBACK_URL_LENGTH
        or any(ord(c) < 32 or ord(c) == 127 for c in stripped)
    ):
        raise AccountServiceError("Invalid pasted callback URL.")
    expected = urlsplit(redirect_uri)
    parsed = urlsplit(stripped)
    try:
        parsed_port = parsed.port
        expected_port = expected.port
    except ValueError:
        raise AccountServiceError("Invalid pasted callback URL.") from None
    if (
        parsed.scheme != expected.scheme
        or parsed.hostname != expected.hostname
        or parsed_port != expected_port
        or parsed.path != expected.path
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AccountServiceError(
            "Pasted URL does not match the expected loopback callback address."
        )
    try:
        params = parse_qs(parsed.query, max_num_fields=_MAX_QUERY_FIELDS)
    except ValueError:
        raise AccountServiceError("Invalid pasted callback URL.") from None
    candidate = params.get("state", [])
    if len(candidate) != 1 or not secrets.compare_digest(candidate[0].encode(), state.encode()):
        raise AccountServiceError("Pasted callback URL failed state verification.")
    if "error" in params:
        terminal, _ = callback_failure(params, state, refusal=refusal)
        raise AccountServiceError(terminal)
    values = params.get("code", [])
    if len(values) == 1 and values[0] and not any(c.isspace() for c in values[0]):
        return values[0]
    raise AccountServiceError(
        "Login failed: the pasted callback URL did not include a usable authorization code."
    )


def write_private_json(path: Path, payload: Mapping[str, Any], *, prefix: str = ".auth.") -> None:
    """Atomically write a JSON object with 0600 permissions inside a 0700 parent directory."""
    temporary_name: Optional[str] = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as out:
            temporary_name = out.name
            os.chmod(out.name, 0o600)
            json.dump(payload, out, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary_name, path)
        temporary_name = None
    except Exception:
        raise AccountServiceError(
            "Credentials could not be saved; check the credential file and its directory."
        ) from None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Acquire an exclusive flock on PATH.lock; never unlinks the lock file."""
    lock_path = Path(f"{path}.lock")
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def generate_dpop_key() -> p256.PrivateKey:
    """Generate a new P-256 key pair for DPoP token binding."""
    return p256.PrivateKey.generate()


def dpop_key_to_jwk(key: p256.PrivateKey) -> dict[str, str]:
    """Serialize a P-256 private key to an EC JWK with only kty, crv, x, y, d."""
    return {
        **jws.jwk(key),
        "d": jws.b64(key.secret.to_bytes(p256.SIZE, "big")),
    }


def dpop_key_from_jwk(data: Any) -> p256.PrivateKey:
    """Load and verify a P-256 private key from its stored JWK."""
    if not isinstance(data, Mapping):
        raise ValueError("DPoP key must be a JSON object.")
    if data.get("kty") != "EC" or data.get("crv") != "P-256":
        raise ValueError("DPoP key must be an EC P-256 JWK.")
    raw_d = data.get("d")
    raw_x = data.get("x")
    raw_y = data.get("y")
    if not all(isinstance(part, str) and part for part in (raw_d, raw_x, raw_y)):
        raise ValueError("DPoP key JWK is incomplete.")
    d_bytes = jws.unb64(raw_d)  # type: ignore[arg-type]
    if len(d_bytes) != p256.SIZE:
        raise ValueError("DPoP key scalar must be 32 bytes.")
    key = p256.PrivateKey(int.from_bytes(d_bytes, "big"))
    public_jwk = jws.jwk(key)
    if public_jwk["x"] != raw_x or public_jwk["y"] != raw_y:
        raise ValueError("DPoP key public coordinates do not match private scalar.")
    return key


def code_jti(code: str) -> str:
    """Return BASE64URL(SHA-256(code)) for Google's authorization-code DPoP jti."""
    return jws.b64(hashlib.sha256(code.encode("utf-8")).digest())


def _compact_json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def dpop_proof(
    key: p256.PrivateKey,
    method: str,
    url: str,
    *,
    nonce: Optional[str] = None,
    jti: Optional[str] = None,
    now: Optional[int] = None,
) -> str:
    """Create a compact ES256 RFC 9449 DPoP proof JWT with raw R||S signature."""
    header = {
        "alg": "ES256",
        "jwk": jws.jwk(key),
        "typ": "dpop+jwt",
    }
    payload: dict[str, Any] = {
        "htm": method.upper(),
        "htu": url,
        "iat": int(time.time()) if now is None else int(now),
        "jti": secret(24) if jti is None else jti,
    }
    if nonce is not None:
        payload["nonce"] = nonce
    signing_input = f"{jws.b64(_compact_json(header))}.{jws.b64(_compact_json(payload))}"
    r, s = key.sign(signing_input.encode("ascii"))
    signature = jws.b64(r.to_bytes(p256.SIZE, "big") + s.to_bytes(p256.SIZE, "big"))
    return f"{signing_input}.{signature}"


@dataclass(frozen=True)
class OAuthCliProvider:
    """Provider hooks for the shared standalone OAuth login command."""

    prog: str
    description: str
    default_port: int
    default_auth_file: Callable[[], Path]
    login: Callable[..., None]
    status: Callable[[Path], str]
    logout: Callable[[Path], str]
    revoke: Optional[Callable[..., str]] = None
    revoke_warning: Optional[str] = None


def main(
    argv: Optional[Sequence[str]],
    provider: OAuthCliProvider,
    *,
    input_fn: Callable[[str], str] = input,
    stdout=None,
    stderr=None,
) -> int:
    """Shared standalone CLI for OAuth login, --status, --logout, and optional --revoke."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    parser = argparse.ArgumentParser(prog=provider.prog, description=provider.description)
    parser.add_argument(
        "--auth-file",
        default=None,
        help="Path to the credential JSON file (default: provider default).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=provider.default_port,
        help=f"Loopback callback port (default: {provider.default_port}; 0 for an OS-assigned port).",
    )
    parser.add_argument(
        "--paste",
        action="store_true",
        help="Do not open a local listener; print the sign-in URL and read back the final redirect URL.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show configured and recorded OAuth client info and credential status (never secrets).",
    )
    parser.add_argument(
        "--logout",
        action="store_true",
        help="Delete the local credential file.",
    )
    if provider.revoke is not None:
        parser.add_argument(
            "--revoke",
            action="store_true",
            help="Revoke the remote OAuth grant and delete the local credential file.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Confirm --revoke without prompting.",
        )

    args = parser.parse_args(list(argv) if argv is not None else None)
    actions = [
        flag
        for flag, active in (
            ("--status", args.status),
            ("--logout", args.logout),
            ("--revoke", getattr(args, "revoke", False)),
        )
        if active
    ]
    if len(actions) > 1:
        print(f"Cannot combine {' and '.join(actions)}.", file=err)
        return 2
    if actions and args.paste:
        print(f"--paste cannot be combined with {actions[0]}.", file=err)
        return 2
    if not (0 <= args.port <= 65535):
        print("--port must be between 0 and 65535.", file=err)
        return 2
    if args.paste and args.port == 0:
        print("--paste requires a nonzero --port.", file=err)
        return 2
    if getattr(args, "yes", False) and not getattr(args, "revoke", False):
        print("--yes only applies to --revoke.", file=err)
        return 2

    try:
        auth_file = (
            Path(args.auth_file).expanduser().resolve()
            if args.auth_file is not None
            else provider.default_auth_file().resolve()
        )
        if args.status:
            print(provider.status(auth_file), file=out)
            return 0
        if args.logout:
            print(provider.logout(auth_file), file=out)
            return 0
        if getattr(args, "revoke", False):
            assert provider.revoke is not None
            if not getattr(args, "yes", False):
                if provider.revoke_warning:
                    print(provider.revoke_warning, file=out)
                answer = input_fn("Proceed with revocation? [y/N]: ").strip().lower()
                if answer not in {"y", "yes"}:
                    print("Revocation cancelled.", file=out)
                    return 1
            print(provider.revoke(auth_file), file=out)
            return 0

        cancel = threading.Event()
        if args.paste:
            def read_paste(prompt_text: str) -> str:
                return input_fn(prompt_text)

            provider.login(
                auth_file,
                notify=lambda message: print(message, file=out, flush=True),
                cancel=cancel,
                callback_port=args.port,
                paste=read_paste,
            )
        else:
            provider.login(
                auth_file,
                notify=lambda message: print(message, file=out, flush=True),
                cancel=cancel,
                callback_port=args.port,
            )
        print(f"Credentials saved to {auth_file}.", file=out)
        return 0
    except KeyboardInterrupt:
        print("Cancelled.", file=err)
        return 130
    except (AccountServiceError, LoginUnavailable, OAuthConfigError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=err)
        return 1


__all__ = [
    "CALLBACK_FAILED_TEXT",
    "CALLBACK_HOST",
    "EnvSetting",
    "LoginUnavailable",
    "OAUTH_ERROR_CODE",
    "OAuthCliProvider",
    "OAuthConfigError",
    "OAuthProvenance",
    "callback_failure",
    "code_from_address",
    "code_jti",
    "dpop_key_from_jwk",
    "dpop_key_to_jwk",
    "dpop_proof",
    "generate_dpop_key",
    "jwt_claims",
    "locked",
    "main",
    "optional_token_field",
    "pkce",
    "read_env_setting",
    "secret",
    "token_field",
    "validate_client_id",
    "validate_client_secret",
    "validate_https_url",
    "wait_for_code",
    "write_private_json",
]
