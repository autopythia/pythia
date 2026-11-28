"""Bounded, non-redirecting account requests with secret-safe diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
import email.utils
import json
import re
from typing import Any, Optional
import urllib.error
import urllib.request

from ._http import USER_AGENT, http_handlers


_MAX_ACCOUNT_BODY_BYTES = 1_048_576
_SAFE_OAUTH_ERROR = re.compile(r"[A-Za-z0-9_-]{1,64}")


class AccountServiceError(ValueError):
    """Only application-authored, credential-free messages belong here."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_account_opener():
    """Return the non-redirecting opener used by account requests by default."""
    return urllib.request.build_opener(*http_handlers(), _NoRedirect()).open


def _safe_header(headers, name):
    try:
        value = headers.get(name)
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (
        not value
        or len(value) > 256
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        return None
    return value


def _http_diagnostic_suffix(headers):
    request_id = _safe_header(headers, "x-request-id") or _safe_header(
        headers,
        "x-oai-request-id",
    )
    cf_ray = _safe_header(headers, "cf-ray")
    fields = []
    if request_id is not None:
        fields.append(f"request_id={request_id}")
    if cf_ray is not None:
        fields.append(f"cf_ray={cf_ray}")
    return "" if not fields else f" ({' '.join(fields)})"


def _parse_server_time(headers) -> Optional[int]:
    raw = _safe_header(headers, "Date")
    if raw is None:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _safe_oauth_error_from_body(body: bytes) -> Optional[str]:
    if not body or len(body) > _MAX_ACCOUNT_BODY_BYTES:
        return None
    try:
        value = json.loads(body)
    except Exception:
        return None
    if not isinstance(value, dict):
        return None
    code = value.get("error")
    if isinstance(code, str) and _SAFE_OAUTH_ERROR.fullmatch(code):
        return code
    return None


@dataclass(frozen=True)
class AccountJsonResponse:
    """Structured, secret-safe OAuth HTTP response with DPoP/clock headers."""

    status: int
    body: Optional[dict[str, Any]]
    oauth_error: Optional[str] = None
    dpop_nonce: Optional[str] = None
    server_time: Optional[int] = None
    diagnostic_suffix: str = ""


def request_oauth_json(
    request,
    timeout_seconds,
    *,
    opener=None,
    allow_empty_body: bool = False,
) -> AccountJsonResponse:
    """Perform one bounded, non-redirecting OAuth HTTP request, preserving safe headers/errors."""
    if request.get_header("User-agent") is None:
        request.add_header("User-Agent", USER_AGENT)
    open_request = opener or default_account_opener()
    try:
        try:
            response = open_request(request, timeout=timeout_seconds)
        except urllib.error.HTTPError as exc:
            headers = exc.headers
            status = exc.code
            try:
                raw = exc.read(_MAX_ACCOUNT_BODY_BYTES + 1)
            except Exception:
                raw = b""
            finally:
                exc.close()
            return AccountJsonResponse(
                status=status,
                body=None,
                oauth_error=_safe_oauth_error_from_body(raw if isinstance(raw, (bytes, bytearray)) else b""),
                dpop_nonce=_safe_header(headers, "DPoP-Nonce"),
                server_time=_parse_server_time(headers),
                diagnostic_suffix=_http_diagnostic_suffix(headers),
            )

        try:
            status = int(getattr(response, "status", 200))
            headers = getattr(response, "headers", None)
            raw = response.read(_MAX_ACCOUNT_BODY_BYTES + 1)
        finally:
            response.close()

        if not isinstance(raw, (bytes, bytearray)):
            raise AccountServiceError("Account service returned invalid data.")
        if len(raw) > _MAX_ACCOUNT_BODY_BYTES:
            raise AccountServiceError("Account service response was too large.")
        dpop_nonce = _safe_header(headers, "DPoP-Nonce")
        server_time = _parse_server_time(headers)
        suffix = _http_diagnostic_suffix(headers)
        if not 200 <= status < 300:
            return AccountJsonResponse(
                status=status,
                body=None,
                oauth_error=_safe_oauth_error_from_body(bytes(raw)),
                dpop_nonce=dpop_nonce,
                server_time=server_time,
                diagnostic_suffix=suffix,
            )
        if not raw and allow_empty_body:
            return AccountJsonResponse(
                status=status,
                body={},
                dpop_nonce=dpop_nonce,
                server_time=server_time,
                diagnostic_suffix=suffix,
            )
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise AccountServiceError("Account service returned invalid data.")
        return AccountJsonResponse(
            status=status,
            body=value,
            dpop_nonce=dpop_nonce,
            server_time=server_time,
            diagnostic_suffix=suffix,
        )
    except AccountServiceError:
        raise
    except Exception:
        raise AccountServiceError(
            "Account service request failed or returned invalid data."
        ) from None


def request_json(request, timeout_seconds, *, opener=None):
    if request.get_header("User-agent") is None:
        request.add_header("User-Agent", USER_AGENT)
    open_request = opener or default_account_opener()
    try:
        response = open_request(request, timeout=timeout_seconds)
        try:
            if not 200 <= getattr(response, "status", 200) < 300:
                raise AccountServiceError("Account service returned an unsuccessful response.")
            body = response.read(1_048_577)
        finally:
            response.close()
        if len(body) > 1_048_576:
            raise AccountServiceError("Account service response was too large.")
        value = json.loads(body)
        if not isinstance(value, dict):
            raise AccountServiceError("Account service returned invalid data.")
        return value
    except urllib.error.HTTPError as exc:
        suffix = _http_diagnostic_suffix(exc.headers)
        exc.close()
        raise AccountServiceError(
            f"Account service HTTP {exc.code}{suffix}."
        ) from None
    except AccountServiceError:
        raise
    except Exception:
        # Do not echo response bodies, request URLs, headers, or arbitrary errors.
        raise AccountServiceError("Account service request failed or returned invalid data.") from None
