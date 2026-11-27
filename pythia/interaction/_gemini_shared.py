"""What the two Gemini adapters share: error bodies, failures, and retries.

``gemini_legacy`` (``generateContent``) and ``gemini_interactions`` (the
Interactions API) talk to one service, which reports errors in two shapes:
google.rpc's ``Status``, ``{"error": {"code": <HTTP status>, "status",
"message", "details"}}``, and the Interactions API's own, ``{"error":
{"code": "<snake_case>", "message"}}``. One parser reads both, and one
builder turns a failed request into the error that its retry class needs.
Only identifiers from a body go into a failure, never its free text.
"""

from __future__ import annotations

import json
import math
import re
import urllib.error
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from typing import List
from typing import Optional
from typing import Tuple

from ._transport_retry import MAX_RETRY_AFTER_SECONDS
from ._transport_retry import retry_after_seconds
from ._transport_retry import retry_delay_seconds
from ._transport_retry import transient_http_status
from .items import ModelFailure
from .model import ModelAuthenticationError
from .model import ModelContextWindowError
from .model import ModelError
from .model import ModelRateLimitError
from .model import ModelRefusal
from .model import ModelThinkingBindingError
from .model import ModelTimeoutError
from .model import ModelTransportError
from .model import RetryState
from .model import _timeout_message


# An error body, or the status line's text in its place, is kept to this many
# characters in the error, as on Messages; the debug trace keeps it whole.
MAX_ERROR_DETAIL_CHARS = 4096
# The most of an error body that is read to find its details.
MAX_ERROR_BODY_BYTES = 65_536
# The Interactions API's codes for a request that a filter or a policy
# blocked, its input or its answer (the API errors and safety guides). The
# API answers HTTP 400, and returns nothing of the blocked content.
REFUSAL_ERROR_CODES = frozenset((
    "safety", "recitation", "language", "prohibited_content", "spii", "blocklist",
    "jailbreak", "image_safety", "image_prohibited_content", "image_recitation",
    "image_other", "content_blocked",
))
# Identifiers from an error body, never its free text, which may hold a secret.
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# A google.protobuf.Duration in JSON: decimal seconds and an "s".
_DURATION = re.compile(r"([0-9]{1,10}(?:\.[0-9]{1,9})?)s")


@dataclass(frozen=True)
class GoogleError:
    """The identifiers in a Gemini error body."""

    status: Optional[str] = None  # google.rpc's, such as RESOURCE_EXHAUSTED
    reasons: Tuple[str, ...] = ()  # ErrorInfo reasons, such as API_KEY_INVALID
    quota_ids: Tuple[str, ...] = ()  # QuotaFailure violations
    retry_delay: Optional[float] = None  # RetryInfo, in seconds
    code: Optional[str] = None  # the Interactions API's, such as quota_exceeded

    @property
    def error_code(self) -> Optional[str]:
        if self.reasons:
            return self.reasons[0]
        return self.status or self.code


def _identifier(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _duration_seconds(value: Any) -> Optional[float]:
    match = _DURATION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    seconds = float(match.group(1))
    return seconds if math.isfinite(seconds) else None


def google_error(body: str) -> GoogleError:
    """An error body's identifiers; none for a body that isn't Google's."""
    try:
        value = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return GoogleError()
    if isinstance(value, list) and value:
        # A streamed error comes in a list. NB 20261127: so does the
        # Interactions API's answer to a bad key, a google.rpc body that the
        # API errors guide doesn't show (it documents 401 authentication).
        value = value[0]
    error = value.get("error") if isinstance(value, Mapping) else None
    if not isinstance(error, Mapping):
        return GoogleError()
    reasons: List[str] = []
    quota_ids: List[str] = []
    retry_delay = None
    details = error.get("details")
    for detail in details if isinstance(details, list) else ():
        if not isinstance(detail, Mapping) or not isinstance(detail.get("@type"), str):
            continue
        kind = detail["@type"]
        if kind.endswith("google.rpc.ErrorInfo"):
            reason = _identifier(detail.get("reason"))
            if reason is not None:
                reasons.append(reason)
        elif kind.endswith("google.rpc.QuotaFailure"):
            violations = detail.get("violations")
            for violation in violations if isinstance(violations, list) else ():
                quota_id = _identifier(
                    violation.get("quotaId") if isinstance(violation, Mapping) else None
                )
                if quota_id is not None:
                    quota_ids.append(quota_id)
        elif kind.endswith("google.rpc.RetryInfo"):
            retry_delay = _duration_seconds(detail.get("retryDelay"))
    # google.rpc's code is the HTTP status, a number; the Interactions API's
    # is a string.
    code = error.get("code")
    return GoogleError(
        status=_identifier(error.get("status")),
        reasons=tuple(reasons),
        quota_ids=tuple(quota_ids),
        retry_delay=retry_delay,
        code=_identifier(code) if isinstance(code, str) else None,
    )


def read_http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        payload = exc.read()
    except Exception:
        return ""
    if not isinstance(payload, (bytes, bytearray)):
        return ""
    return bytes(payload[:MAX_ERROR_BODY_BYTES]).decode("utf-8", errors="replace")


def is_context_window_error(text: str) -> bool:
    normalized = text.lower()
    return any(
        marker in normalized
        for marker in (
            # Gemini's answer to an input over the window (HTTP 400; P12).
            "exceeds the maximum number of tokens",
            "input token count",
            "context window",
            "maximum context length",
            "context length exceeded",
            "too many tokens",
        )
    )


def is_signature_error(text: str) -> bool:
    """A rejected or missing thought signature.

    On both APIs, a missing or corrupted signature draws HTTP 400 with
    "Function call is missing a thought_signature in functionCall parts"
    (probed 2026-11-27).
    """
    normalized = text.lower()
    return any(marker in normalized for marker in (
        "thought_signature", "thought signature", "thoughtsignature",
    ))


def retries_status(status: int, detail: str, retries: int, max_retries: int) -> bool:
    """Whether the adapter sends a failed request again: a transient status,
    never an overflow, within the call's budget."""
    return (
        transient_http_status(status)
        and (status == 429 or not is_context_window_error(detail))
        and retries < max_retries
    )


def retry_delay(retries: int, headers: Any, info: GoogleError) -> float:
    """An adapter retry's wait: ``Retry-After``, else Google's ``RetryInfo``,
    each at most ``MAX_RETRY_AFTER_SECONDS``, else the backoff."""
    if retry_after_seconds(headers) is None and info.retry_delay is not None:
        return min(info.retry_delay, MAX_RETRY_AFTER_SECONDS)
    return retry_delay_seconds(retries, headers)


def http_failure(
    status: int,
    detail: str,
    info: GoogleError,
    *,
    label: str,
    provider: str,
    model: str,
    auth_source: str,
    attempt_count: int,
    recovery: Tuple[str, ...],
    headers: Any = None,
) -> ModelError:
    """The error for a failed request: its HTTP status, body, and identifiers."""
    message = (
        f"{label} HTTP {status}: {detail}"
        if detail
        else f"{label} HTTP {status}: request failed"
    )

    def failure(category: str, summary: str, **fields: Any) -> ModelFailure:
        return ModelFailure(
            category=category,
            message=f"{label} HTTP {status}: {summary}",
            provider=provider,
            model=model,
            http_status=status,
            error_code=info.error_code,
            attempt_count=attempt_count,
            recovery=recovery,
            **fields,
        )

    if status == 429:
        # A rate limit, or an exhausted quota, which a quota ID names by its
        # period, and the Interactions API by its code: the turn loop retries
        # either, and the failure says which.
        quota = (
            info.code == "quota_exceeded"
            or any("perday" in quota_id.lower() for quota_id in info.quota_ids)
        )
        delay = retry_after_seconds(headers, cap=None)
        return ModelRateLimitError(
            message,
            failure=failure("rate_limit", "quota exceeded" if quota else "rate limited"),
            retry_after_seconds=info.retry_delay if delay is None else delay,
        )
    if status == 400 and info.code in REFUSAL_ERROR_CODES:
        # A filter or a policy blocked the input or the answer (Interactions;
        # generateContent reports its blocks in a successful response). The
        # code is the reason; the message, free text, stays out.
        error = ModelRefusal(
            {"type": "blocked", "category": info.code},
            retry_state=RetryState.ELIGIBLE,
        )
        error.failure = ModelFailure(
            category="refusal",
            message=str(error),
            provider=provider,
            model=model,
            http_status=status,
            error_code=ModelRefusal.error_code,
            attempt_count=attempt_count,
            recovery=recovery,
        )
        return error
    if status == 413 or (status == 400 and is_context_window_error(detail)):
        # It has its own recovery.
        return ModelContextWindowError(
            message, failure=failure("context_window", "context window exceeded"),
        )
    # NB 20261127: the API errors guide lists missing_thought_signature for
    # the Interactions API, but a missing or corrupted signature draws
    # invalid_request there, with the message that generateContent sends.
    # Either is matched.
    if status == 400 and (info.code == "missing_thought_signature" or is_signature_error(detail)):
        # As for Anthropic's signed thinking: sending the same request again
        # fails the same way, and warmpi sends pi's request instead.
        return ModelThinkingBindingError(
            message, failure=failure("thinking_binding", "a thought signature was rejected"),
        )
    # NB 20261127: Google answers a bad key with HTTP 400 and ErrorInfo
    # reason API_KEY_INVALID, on the Interactions API too, where its API
    # errors guide documents 401 authentication. Both are matched.
    if status in (401, 403) or any(reason.startswith("API_KEY_") for reason in info.reasons):
        summary = (
            "the environment credential was rejected; update it and restart the process"
            if auth_source == "environment"
            else "authentication failed"
        )
        return ModelAuthenticationError(
            message,
            failure=failure("authentication", summary, auth_source=auth_source),
            retry_state=RetryState.ELIGIBLE,
            retry_class="auth",
        )
    # Nothing of a response was kept, so the turn loop may sample again
    # (RetryState.ELIGIBLE), within the count of the status's class. An
    # unknown model is one of these. NB 20261127: the Interactions API calls
    # it not_found, not model_not_found as its API errors guide says;
    # neither is matched.
    return ModelTransportError(
        message,
        failure=failure("http_error", "request failed"),
        retry_state=RetryState.ELIGIBLE,
        retry_class="transient" if transient_http_status(status) else "error",
    )


def transport_failure(
    *,
    timeout: bool,
    label: str,
    provider: str,
    model: str,
    attempt_count: int,
    recovery: Tuple[str, ...],
    timeout_seconds: Optional[float] = None,
) -> ModelTransportError:
    """The error for a request that got no complete response."""
    message = (
        _timeout_message(f"{label} request timed out", timeout_seconds)
        if timeout
        else f"{label} request failed before a response was completed"
    )
    failure = ModelFailure(
        category="request_timeout" if timeout else "request_transport",
        message=message,
        provider=provider,
        model=model,
        attempt_count=attempt_count,
        recovery=recovery,
    )
    error_type = ModelTimeoutError if timeout else ModelTransportError
    # Transient: nothing of a response was kept, so the turn loop may sample
    # again (RetryState.ELIGIBLE), as the adapters' retries do.
    return error_type(message, failure=failure, retry_state=RetryState.ELIGIBLE)


def close_response(response: Any) -> None:
    if response is None:
        return
    close = getattr(response, "close", None)
    if callable(close):
        close()


__all__ = [
    "GoogleError",
    "MAX_ERROR_BODY_BYTES",
    "MAX_ERROR_DETAIL_CHARS",
    "REFUSAL_ERROR_CODES",
    "close_response",
    "google_error",
    "http_failure",
    "is_context_window_error",
    "is_signature_error",
    "read_http_error_body",
    "retries_status",
    "retry_delay",
    "transport_failure",
]
