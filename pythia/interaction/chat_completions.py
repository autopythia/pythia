from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple
from typing import Union

from ._http import user_agent_for
from ._provider_text import loads_json
from ._provider_text import repaired_json_text
from ._request_gate import RequestCall
from ._request_gate import RequestGate
from ._request_gate import cancellable_urlopen
from ._token_trace import NOTICES as _TRACE_NOTICES
from ._token_trace import TraceChain
from ._token_trace import decode as _decode_token_trace
from ._token_trace import extends_latest_sample as _extends_latest_sample
from ._token_trace import frame_of as _trace_frame_of
from ._token_trace import level_of as _trace_level
from ._token_trace import request_fields as _trace_request_fields
from ._transport_retry import body_error_codes
from ._transport_retry import quota_error_code
from ._transport_retry import retry_after_seconds
from ._transport_retry import retry_delay_seconds
from ._transport_retry import transient_http_status
from .context import ContextValidationError
from .context import InteractionContext
from .items import CompactionMetadata
from .items import ContextPrefix
from .items import Init
from .items import Instructions
from .items import Tools
from .items import InteractionItem
from .items import Message
from .items import ModelFailure
from .items import ModelSampleBoundary
from .items import ModelToolCall
from .items import ModelToolResult
from .items import OpaqueCompaction
from .items import Reasoning
from .items import ToolCall
from .items import ToolResult
from .items import SampleMetadata
from .items import TextPart
from .items import TurnSummary
from .items import UserInteractionBoundary
from .model import ModelConfigurationError
from .model import ModelContextWindowError
from .model import ModelError
from .model import ModelRateLimitError
from .model import ModelResponseError
from .model import ModelSample
from .model import ModelTimeoutError
from .model import ModelTransportError
from .model import RetryState
from .model import SampleParams
from .model import _apply_extra_sample_params
from .model import _invalid_response
from .model import _load_api_key_file
from .model import _request_timeout_seconds
from .model import _timeout_message
from .model import _transient_retries
from .model import _with_sample_param_defaults
from .model_catalog import ModelBinding
from .model_catalog import default_prefix_caching_for_api
from .model_catalog import validate_prefix_caching
from .model import TokenUsage
from .model import _timed_sample
from .timeouts import DEFAULT_REQUEST_TIMEOUT_SECONDS
from .timeouts import validate_timeout_seconds


_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)
# An error body, or the status line's text in its place, is kept to this many
# characters, as Messages keeps it: the error shows it, on every attempt of a
# long rate-limit retry, and a proxy's HTML error page can be long. The debug
# trace keeps the whole body.
_MAX_ERROR_DETAIL_CHARS = 4096


@dataclass(frozen=True)
class ChatCompletionsEndpoint:
    binding: ModelBinding = field(repr=False)
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    api_key: Optional[str] = field(default=None, repr=False)
    api_key_file: Optional[Union[str, Path]] = field(default=None, repr=False)
    _from_env: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.binding, ModelBinding):
            raise TypeError("binding must be ModelBinding")
        if self.binding.api != "chat-completions":
            raise ModelConfigurationError(
                "Chat Completions endpoint requires a chat-completions binding"
            )

        if self.api_key is not None and self.api_key_file is not None:
            raise ModelConfigurationError(
                "pass at most one of api_key and api_key_file"
            )
        if self.api_key is not None:
            if not isinstance(self.api_key, str):
                raise TypeError("api_key must be a string or None")
            api_key = self.api_key.strip()
            if not api_key:
                raise ModelConfigurationError("api_key must not be empty")
            if any(character.isspace() for character in api_key):
                raise ModelConfigurationError(
                    "api_key must not contain whitespace"
                )
            object.__setattr__(self, "api_key", api_key)
        elif self.api_key_file is not None:
            if self.binding.endpoint.auth != "supplied":
                raise ModelConfigurationError(
                    "api_key_file requires endpoint auth 'supplied'"
                )
            token = _load_api_key_file(self.api_key_file)
            object.__setattr__(
                self,
                "api_key_file",
                Path(os.fspath(self.api_key_file)).expanduser(),
            )
            object.__setattr__(self, "api_key", token)
        elif self.binding.endpoint.environment_variable is not None:
            var = self.binding.endpoint.environment_variable
            env_value = os.environ.get(var)
            if env_value is None or not env_value.strip():
                raise ModelConfigurationError(
                    f"{var} is required for this Chat Completions model"
                )
            api_key = env_value.strip()
            if any(character.isspace() for character in api_key):
                raise ModelConfigurationError(
                    f"{var} must not contain whitespace"
                )
            object.__setattr__(self, "api_key", api_key)
            object.__setattr__(self, "_from_env", True)

        try:
            timeout = validate_timeout_seconds(
                self.request_timeout_seconds, "request_timeout_seconds",
            )
        except ValueError as exc:
            raise ModelConfigurationError(str(exc)) from None
        object.__setattr__(self, "request_timeout_seconds", timeout)
        if ((self.binding.endpoint.auth == "none") != (self.api_key is None)):
            raise ModelConfigurationError("Credentials do not match the resolved endpoint auth policy")

    @property
    def model(self) -> Optional[str]:
        return self.binding.endpoint.model

    @property
    def url(self) -> str:
        return self.binding.endpoint.url


def _append_text(existing: Optional[str], value: str, separator: str = "") -> str:
    if not existing:
        return value
    if not value:
        return existing
    return f"{existing}{separator}{value}"


def _encode_context_messages(
    items: Sequence[InteractionItem],
) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    assistant: Optional[Dict[str, Any]] = None

    def ensure_assistant() -> Dict[str, Any]:
        nonlocal assistant
        if assistant is None:
            assistant = {"role": "assistant"}
        return assistant

    def flush_assistant() -> None:
        nonlocal assistant
        if assistant is None:
            return
        if "content" not in assistant:
            assistant["content"] = None if assistant.get("tool_calls") else ""
        messages.append(assistant)
        assistant = None

    # Last-wins Instructions: emit effective once at front (system role).
    # Empty/whitespace-only text is preserved; absence means no system item.
    # model_items() already collapses+hoists, this is defensive for direct
    # encoder calls.
    effective: Optional[Instructions] = None
    for item in items:
        if isinstance(item, Instructions):
            effective = item
    if effective is not None:
        messages.append({"role": "system", "content": effective.text})

    for index, item in enumerate(items):
        if isinstance(
            item,
            (
                ModelSampleBoundary,
                ModelFailure,
                Init,
                SampleMetadata,
                CompactionMetadata,
                TurnSummary,
                UserInteractionBoundary,
            ),
        ):
            flush_assistant()
            continue

        if isinstance(item, (Instructions, Tools)):
            # Instructions were emitted above; tool snapshots are audit-only.
            continue

        if isinstance(item, Message):
            if item.role == "assistant":
                pending = ensure_assistant()
                pending["content"] = _append_text(
                    pending.get("content"),
                    item.content,
                )
                continue
            if item.role not in {"system", "developer", "user"}:
                raise ModelConfigurationError(
                    f"unsupported message role at item {index}: {item.role!r}"
                )
            flush_assistant()
            if isinstance(item.content, str):
                messages.append({"role": item.role, "content": item.content})
            else:
                # Non-text content is user-only (constructor-enforced); the
                # OpenAI chat format uses text/image_url parts here.
                if item.role != "user":
                    raise ModelConfigurationError(
                        "media content requires the user role at item "
                        f"{index}: {item.role!r}"
                    )
                # TODO: an attachment-only message emits an image_url-only
                # array. If a provider rejects that, add a leading empty
                # {"type": "text", "text": ""} part (waiting on a real error).
                messages.append(
                    {
                        "role": item.role,
                        "content": [
                            (
                                {"type": "text", "text": part.text}
                                if isinstance(part, TextPart)
                                else {
                                    "type": "image_url",
                                    "image_url": {"url": part.source_uri},
                                }
                            )
                            for part in item.content
                        ],
                    }
                )
            continue

        if isinstance(item, Reasoning):
            pending = ensure_assistant()
            reasoning_text = item.content or "\n".join(item.summary)
            pending["reasoning_content"] = _append_text(
                pending.get("reasoning_content"),
                reasoning_text,
                separator="\n",
            )
            continue

        if isinstance(item, ToolCall):
            pending = ensure_assistant()
            tool_calls = pending.setdefault("tool_calls", [])
            if not isinstance(tool_calls, list):
                raise ModelConfigurationError(
                    "assistant tool_calls accumulator must be a list"
                )
            tool_calls.append(
                {
                    "id": item.call_id,
                    "type": "function",
                    "function": {
                        "name": item.name,
                        "arguments": item.arguments_json,
                    },
                }
            )
            continue

        if isinstance(item, ToolResult):
            flush_assistant()
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.call_id,
                    "content": item.output,
                }
            )
            continue

        if isinstance(item, (ModelToolCall, ModelToolResult)):
            # Provider-executed model tool steps are not replayed here.
            continue

        if isinstance(item, OpaqueCompaction):
            raise ModelConfigurationError(
                "Chat Completions cannot encode OpaqueCompaction"
            )

        if isinstance(item, ContextPrefix):
            raise ModelConfigurationError(
                "ContextPrefix must be projected before request encoding"
            )

        raise ModelConfigurationError(
            f"unsupported interaction item at index {index}: {item!r}"
        )

    flush_assistant()
    if not messages:
        raise ModelConfigurationError("cannot sample an empty model context")
    return messages


def _encode_tools(tools: Sequence[Any]) -> List[Dict[str, Any]]:
    encoded: List[Dict[str, Any]] = []
    seen = set()
    for index, tool in enumerate(tools):
        name = getattr(tool, "name", None)
        description = getattr(tool, "description", None)
        parameters = getattr(tool, "parameters", None)
        if not isinstance(name, str) or not name.strip():
            raise ModelConfigurationError(
                f"tool {index} must have a non-empty name"
            )
        if name in seen:
            raise ModelConfigurationError(f"duplicate tool name: {name!r}")
        seen.add(name)
        if not isinstance(description, str):
            raise ModelConfigurationError(
                f"tool {name!r} must have a string description"
            )
        if not isinstance(parameters, Mapping):
            raise ModelConfigurationError(
                f"tool {name!r} parameters must be a mapping"
            )
        encoded.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": dict(parameters),
                },
            }
        )
    return encoded


def _apply_sample_params(
    payload: Dict[str, Any],
    sample_params: Optional[SampleParams],
) -> None:
    if sample_params is None:
        return
    if sample_params.max_output_tokens is not None:
        payload["max_tokens"] = sample_params.max_output_tokens
    if sample_params.temperature is not None:
        payload["temperature"] = sample_params.temperature
    if sample_params.top_p is not None:
        payload["top_p"] = sample_params.top_p
    if sample_params.stop:
        payload["stop"] = list(sample_params.stop)
    if sample_params.seed is not None:
        payload["seed"] = sample_params.seed


def _coerce_content_text(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        parts: List[str] = []
        for index, part in enumerate(value):
            if not isinstance(part, Mapping):
                raise ModelResponseError(
                    f"{field_name}[{index}] must be an object"
                )
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
                continue
            content = part.get("content")
            if isinstance(content, str):
                parts.append(content)
        return "".join(parts)
    raise ModelResponseError(f"{field_name} must be text, a content list, or null")


def _extract_reasoning_and_content(message: Mapping[str, Any]) -> Tuple[str, str]:
    content = _coerce_content_text(message.get("content"), "message.content")

    # Provider field names vary.  Prefer a non-empty "reasoning" value, but
    # retain compatibility with inference engines that still use
    # "reasoning_content".  A present-but-empty field must not hide the other.
    reasoning = ""
    for field_name in ("reasoning", "reasoning_content"):
        reasoning_value = message.get(field_name)
        if reasoning_value is None:
            continue
        reasoning = _coerce_content_text(
            reasoning_value,
            f"message.{field_name}",
        )
        if reasoning:
            break

    if not reasoning:
        match = _THINK_RE.search(content)
        if match is not None:
            reasoning = match.group(1).strip()
            content = f"{content[:match.start()]}{content[match.end():]}".strip()
    return reasoning, content


def _decode_tool_calls(raw_tool_calls: Any) -> Tuple[ToolCall, ...]:
    if raw_tool_calls is None:
        return ()
    if not isinstance(raw_tool_calls, Sequence) or isinstance(
        raw_tool_calls,
        (str, bytes, bytearray),
    ):
        raise ModelResponseError("message.tool_calls must be a list")

    calls: List[ToolCall] = []
    for index, raw_call in enumerate(raw_tool_calls):
        if not isinstance(raw_call, Mapping):
            raise ModelResponseError(f"tool call {index} must be an object")
        call_id = raw_call.get("id", raw_call.get("call_id"))
        function = raw_call.get("function")
        if isinstance(function, Mapping):
            name = function.get("name")
            arguments = function.get("arguments", "")
        else:
            name = raw_call.get("name")
            arguments = raw_call.get("arguments", "")

        if not isinstance(call_id, str) or not call_id.strip():
            raise ModelResponseError(f"tool call {index} has no call id")
        if not isinstance(name, str) or not name.strip():
            raise ModelResponseError(f"tool call {index} has no name")
        if isinstance(arguments, str):
            # JSON text: an escaped lone surrogate in it would reach the tool.
            arguments = repaired_json_text(arguments)
        else:
            try:
                arguments = json.dumps(
                    arguments,
                    ensure_ascii=False,
                    sort_keys=True,
                )
            except (TypeError, ValueError) as exc:
                raise ModelResponseError(
                    f"tool call {index} arguments are not JSON-compatible"
                ) from exc

        calls.append(
            ToolCall(
                name=name,
                call_id=call_id,
                arguments_json=arguments,
            )
        )
    return tuple(calls)


def _nonnegative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _decode_usage(raw_usage: Any) -> TokenUsage:
    if not isinstance(raw_usage, Mapping):
        return TokenUsage()
    input_tokens = _nonnegative_int(raw_usage.get("prompt_tokens"))
    output_tokens = _nonnegative_int(raw_usage.get("completion_tokens"))
    total_tokens = _nonnegative_int(raw_usage.get("total_tokens"))
    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens

    cached_input_tokens = 0
    details = raw_usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        cached_input_tokens = min(
            input_tokens,
            _nonnegative_int(details.get("cached_tokens")),
        )
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached_input_tokens,
    )


def _map_finish_reason(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ModelResponseError("finish_reason must be a string or null")
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "tool_call": "tool_use",
        "content_filter": "refusal",
    }.get(value, value)


def _decode_response(payload: Any) -> ModelSample:
    if not isinstance(payload, Mapping):
        raise ModelResponseError("Chat Completions response must be an object")
    choices = payload.get("choices")
    if not isinstance(choices, Sequence) or isinstance(
        choices,
        (str, bytes, bytearray),
    ) or not choices:
        raise ModelResponseError("Chat Completions response has no choices")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ModelResponseError("choices[0] must be an object")
    message = choice.get("message")
    if not isinstance(message, Mapping):
        raise ModelResponseError("choices[0].message must be an object")

    reasoning, content = _extract_reasoning_and_content(message)
    calls = _decode_tool_calls(message.get("tool_calls"))
    items: List[InteractionItem] = []
    if reasoning:
        items.append(Reasoning(content=reasoning))
    if content or not calls:
        items.append(Message(role="assistant", content=content))
    items.extend(calls)

    return ModelSample(
        items=tuple(items),
        stop_reason=_map_finish_reason(choice.get("finish_reason")),
        usage=_decode_usage(payload.get("usage")),
    )


def _read_http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        payload = exc.read()
    except Exception:
        return ""
    if not isinstance(payload, (bytes, bytearray)):
        return ""
    return bytes(payload).decode("utf-8", errors="replace")[:_MAX_ERROR_DETAIL_CHARS]


def _is_context_window_error(text: str) -> bool:
    normalized = text.lower()
    return any(
        marker in normalized
        for marker in (
            "context window",
            "maximum context length",
            "context length exceeded",
            "too many tokens",
        )
    )


def _decode_body(raw: bytes) -> Tuple[Any, ModelSample]:
    """A successful response's body, decoded, and its sample; ModelResponseError
    if it isn't one."""
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ModelResponseError("response is not UTF-8 JSON") from exc
    try:
        # Lone surrogates become U+FFFD: UTF-8 can't save them.
        decoded = loads_json(text)
    except json.JSONDecodeError as exc:
        raise ModelResponseError("response is not valid JSON") from exc
    try:
        return decoded, _decode_response(decoded)
    except ContextValidationError as exc:
        raise ModelResponseError(str(exc)) from exc
    except ModelResponseError:
        raise
    except (TypeError, ValueError) as exc:
        raise ModelResponseError(str(exc)) from exc


def _chat_http_failure(
    status: int,
    detail: str,
    *,
    model: Optional[str],
    attempt_count: int,
    recovery: Tuple[str, ...],
    headers: Any = None,
) -> ModelError:
    # A 429 is a rate limit, or an exhausted quota, never an overflow.
    context_window = status != 429 and _is_context_window_error(detail)
    message = (
        f"Chat Completions HTTP {status}: {detail}"
        if detail
        else f"Chat Completions HTTP {status}: request failed"
    )
    if status == 429:
        # A rate limit, or an exhausted quota or plan (QUOTA_ERROR_CODES):
        # the turn loop retries either, and the failure says which.
        codes = body_error_codes(detail)
        reason = "quota exceeded" if quota_error_code(detail) else "rate limited"
        return ModelRateLimitError(message, failure=ModelFailure(
            category="rate_limit",
            message=f"Chat Completions HTTP {status}: {reason}",
            provider="chat-completions",
            model=model,
            http_status=status,
            error_code=codes[0] if codes else None,
            attempt_count=attempt_count,
            recovery=recovery,
        ), retry_after_seconds=retry_after_seconds(headers, cap=None))
    failure = ModelFailure(
        category="context_window" if context_window else "http_error",
        message=(
            f"Chat Completions HTTP {status}: context window exceeded"
            if context_window
            else f"Chat Completions HTTP {status}: request failed"
        ),
        provider="chat-completions",
        model=model,
        http_status=status,
        attempt_count=attempt_count,
        recovery=recovery,
    )
    if context_window:
        # It has its own recovery.
        return ModelContextWindowError(message, failure=failure)
    # Nothing of a response was kept, so the turn loop may sample again
    # (RetryState.ELIGIBLE), within the count of the status's class: a
    # transient status's, as this adapter's retries do, a 401's (auth), or
    # any other's (error).
    return ModelTransportError(
        message, failure=failure, retry_state=RetryState.ELIGIBLE,
        retry_class=("transient" if transient_http_status(status)
                     else "auth" if status == 401 else "error"))


def _chat_transport_failure(
    *,
    timeout: bool,
    model: Optional[str],
    attempt_count: int,
    recovery: Tuple[str, ...],
    timeout_seconds: Optional[float] = None,
) -> ModelTransportError:
    message = (
        _timeout_message("Chat Completions request timed out", timeout_seconds)
        if timeout
        else "Chat Completions request failed before a response was completed"
    )
    failure = ModelFailure(
        category="request_timeout" if timeout else "request_transport",
        message=message,
        provider="chat-completions",
        model=model,
        attempt_count=attempt_count,
        recovery=recovery,
    )
    error_type = ModelTimeoutError if timeout else ModelTransportError
    # Transient: nothing of a response was kept, so the turn loop may sample
    # again (RetryState.ELIGIBLE), as this adapter's retries do.
    return error_type(message, failure=failure, retry_state=RetryState.ELIGIBLE)


def _close_response(response: Any) -> None:
    if response is None:
        return
    close = getattr(response, "close", None)
    if callable(close):
        close()


class ChatCompletionsModel:
    auto_compaction_owner = "host"

    def __init__(
        self,
        endpoint: Optional[ChatCompletionsEndpoint] = None,
        *,
        binding: Optional[ModelBinding] = None,
        api_key: Optional[str] = None,
        api_key_file: Optional[Union[str, Path]] = None,
        request_timeout_seconds: Optional[float] = None,
        opener: Optional[Callable[..., Any]] = None,
        retry_sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        if endpoint is not None:
            if not isinstance(endpoint, ChatCompletionsEndpoint):
                raise TypeError("endpoint must be ChatCompletionsEndpoint or None")
            conflicting_options = [name for name, value in (
                ("binding", binding),
                ("api_key", api_key),
                ("api_key_file", api_key_file),
                ("request_timeout_seconds", request_timeout_seconds),
            ) if value is not None]
            if conflicting_options:
                raise ModelConfigurationError(
                    "endpoint cannot be combined with endpoint-construction "
                    "options: "
                    + ", ".join(conflicting_options)
                )
        else:
            if not isinstance(binding, ModelBinding):
                raise TypeError("binding must be ModelBinding when endpoint is omitted")
            endpoint = ChatCompletionsEndpoint(
                binding=binding,
                request_timeout_seconds=(
                    DEFAULT_REQUEST_TIMEOUT_SECONDS
                    if request_timeout_seconds is None
                    else request_timeout_seconds
                ),
                api_key=api_key,
                api_key_file=api_key_file,
            )
        if retry_sleep is not None and not callable(retry_sleep):
            raise TypeError("retry_sleep must be callable or None")
        self.endpoint = endpoint
        self.binding = endpoint.binding
        self._opener = opener or cancellable_urlopen
        # None: a backoff that a cancel ends at once (RequestCall.wait).
        self._retry_sleep = retry_sleep
        self._gate = RequestGate(provider="chat-completions", label="Chat Completions",
                                 model=endpoint.model)
        # Token traces: the tokens before the next sample, for its gap and to
        # send back; the notices already shown, once each; whether this
        # session sends the previous tokens back (until a server ignores or
        # refuses them); and the last traced request's frame (frame_of).
        self._trace_chain = TraceChain()
        self._trace_noticed = set()
        self._trace_sends = True
        self._trace_frame = None

    def retire(self) -> None:
        """Cancel the request in flight, if any, from any thread; the model stays usable."""
        self._gate.retire()

    def close(self) -> None:
        """Cancel the request in flight, and refuse every later one."""
        self._gate.close()

    def _resolve_api_key(self) -> Optional[str]:
        if self.endpoint.api_key_file is not None:
            return _load_api_key_file(self.endpoint.api_key_file)
        if self.endpoint._from_env and self.binding.endpoint.environment_variable is not None:
            var = self.binding.endpoint.environment_variable
            env_value = os.environ.get(var)
            if env_value is None or not env_value.strip():
                raise ModelConfigurationError(
                    f"{var} is required for this Chat Completions model"
                )
            api_key = env_value.strip()
            if any(character.isspace() for character in api_key):
                raise ModelConfigurationError(
                    f"{var} must not contain whitespace"
                )
            return api_key
        return self.endpoint.api_key

    def _build_request_payload(
        self,
        context: InteractionContext,
        tools: Sequence[Any],
        sample_params: Optional[SampleParams],
    ) -> Dict[str, Any]:
        if not isinstance(context, InteractionContext):
            raise TypeError("context must be InteractionContext")
        context.assert_model_ready()
        payload: Dict[str, Any] = {
            "messages": _encode_context_messages(context.model_items()),
            "stream": False,
        }
        if self.binding.endpoint.model is not None:
            payload["model"] = self.binding.endpoint.model
        encoded_tools = _encode_tools(tools)
        if encoded_tools:
            payload["tools"] = encoded_tools
            payload["parallel_tool_calls"] = False
        prefix_caching = (
            None if sample_params is None else sample_params.prefix_caching
        )
        if prefix_caching is None:
            prefix_caching = self.binding.endpoint.prefix_caching
        if prefix_caching is None:
            prefix_caching = default_prefix_caching_for_api(self.binding.api) or "none"
        try:
            prefix_caching = validate_prefix_caching(
                prefix_caching, api=self.binding.api, name="prefix_caching",
            )
        except ValueError as exc:
            raise ModelConfigurationError(str(exc)) from None
        if prefix_caching != "none" and context.items and isinstance(context.items[0], Init):
            payload["prompt_cache_key"] = context.items[0].prefix_id
        _apply_sample_params(payload, _with_sample_param_defaults(self.binding, sample_params))
        # The token trace's vLLM fields, which extensions can't set (TOKEN_TRACE_FIELDS).
        payload.update(_trace_request_fields(
            None if sample_params is None else sample_params.token_trace))
        _apply_extra_sample_params(payload, self.binding, sample_params)
        return payload

    @_timed_sample
    def sample(
        self,
        context: InteractionContext,
        *,
        tools: Sequence[Any] = (),
        sample_params: Optional[SampleParams] = None,
    ) -> ModelSample:
        with self._gate.call() as call:
            return self._sample(call, context, tools, sample_params)

    def _sample(
        self,
        call: RequestCall,
        context: InteractionContext,
        tools: Sequence[Any],
        sample_params: Optional[SampleParams],
    ) -> ModelSample:
        if sample_params is not None and not isinstance(sample_params, SampleParams):
            raise TypeError("sample_params must be SampleParams or None")
        payload = self._build_request_payload(context, tools, sample_params)
        level = None if sample_params is None else sample_params.token_trace
        before, sent, frame, problems = (None, None), None, None, []
        if _trace_level(level):
            before = self._trace_chain.before(context)
            frame = _trace_frame_of(payload)
            sent = self._previous_tokens(context, payload, frame)
            if sent is not None:
                payload["prompt_token_ids"], payload["token_ids"] = sent[0].tolist(), sent[1].tolist()
        request_data = _request_data(payload)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": user_agent_for(self.binding.endpoint),
        }
        bearer_token = self._resolve_api_key()
        if bearer_token is not None:
            headers["Authorization"] = f"Bearer {bearer_token}"
        timeout_seconds = _request_timeout_seconds(self.endpoint, sample_params)
        # The transient failures this call retries itself (none for the turn
        # loop's samples, which it retries instead).
        max_retries = _transient_retries(sample_params)
        attempts = 0
        retries = 0
        recovery: List[str] = []
        while True:
            call.check()
            attempts += 1
            request = urllib.request.Request(
                self.endpoint.url,
                data=request_data,
                headers=headers,
                method="POST",
            )
            response = None
            try:
                try:
                    response = self._opener(
                        request,
                        timeout=timeout_seconds,
                    )
                except urllib.error.HTTPError as exc:
                    body = _read_http_error_body(exc)
                    # Without a body, the status line's text, which can be long.
                    detail = (body or str(exc))[:_MAX_ERROR_DETAIL_CHARS]
                    status = exc.code
                    response_headers = exc.headers
                    exc.close()
                    if _refuses_tokens(sent, status, detail):
                        # The server refused the previous tokens: send the
                        # request again without them, and no more after it.
                        sent, self._trace_sends = None, False
                        problems.append("refused_ids")
                        recovery.append("token_ids_refused")
                        del payload["prompt_token_ids"], payload["token_ids"]
                        request_data = _request_data(payload)
                        continue
                    if (
                        transient_http_status(status)
                        and (status == 429 or not _is_context_window_error(detail))
                        and retries < max_retries
                    ):
                        retries += 1
                        recovery.append(f"http_{status}_retry")
                        call.wait(retry_delay_seconds(retries, response_headers),
                                  self._retry_sleep, cause=exc)
                        continue
                    raise _chat_http_failure(
                        status,
                        detail,
                        model=self.endpoint.model,
                        attempt_count=attempts,
                        recovery=tuple(recovery),
                        headers=response_headers,
                    ) from exc

                status = getattr(response, "status", None)
                response_headers = getattr(response, "headers", None)
                raw = response.read()
                if not isinstance(raw, (bytes, bytearray)):
                    raise _invalid_response(
                        ModelResponseError("HTTP response body must be bytes"),
                        label="Chat Completions", provider="chat-completions",
                        model=self.endpoint.model, http_status=status,
                        attempt_count=attempts, recovery=tuple(recovery))
                if isinstance(status, int) and not 200 <= status < 300:
                    detail = bytes(raw).decode("utf-8", errors="replace")[:_MAX_ERROR_DETAIL_CHARS]
                    if _refuses_tokens(sent, status, detail):
                        sent, self._trace_sends = None, False
                        problems.append("refused_ids")
                        recovery.append("token_ids_refused")
                        del payload["prompt_token_ids"], payload["token_ids"]
                        request_data = _request_data(payload)
                        _close_response(response)
                        response = None
                        continue
                    if (
                        transient_http_status(status)
                        and (status == 429 or not _is_context_window_error(detail))
                        and retries < max_retries
                    ):
                        retries += 1
                        recovery.append(f"http_{status}_retry")
                        _close_response(response)
                        response = None
                        call.wait(retry_delay_seconds(retries, response_headers),
                                  self._retry_sleep)
                        continue
                    raise _chat_http_failure(
                        status,
                        detail,
                        model=self.endpoint.model,
                        attempt_count=attempts,
                        recovery=tuple(recovery),
                        headers=response_headers,
                    )

                try:
                    decoded, sample = _decode_body(raw)
                except ModelResponseError as exc:
                    # Nothing of it is kept: the turn loop may sample again.
                    _invalid_response(exc, label="Chat Completions",
                                      provider="chat-completions", model=self.endpoint.model,
                                      http_status=status, attempt_count=attempts,
                                      recovery=tuple(recovery))
                    raise
                if _trace_level(level):
                    sample = self._traced(sample, decoded, level, before, sent, problems)
                    self._trace_frame = frame
                return replace(
                    sample,
                    request_attempts=attempts,
                    recovery=tuple(recovery),
                )
            except urllib.error.URLError as exc:
                timeout = isinstance(
                    exc.reason,
                    (TimeoutError, socket.timeout),
                )
                if retries < max_retries:
                    retries += 1
                    recovery.append(
                        "request_timeout_retry"
                        if timeout
                        else "connection_retry"
                    )
                    _close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise _chat_transport_failure(
                    timeout=timeout,
                    model=self.endpoint.model,
                    attempt_count=attempts,
                    recovery=tuple(recovery),
                    timeout_seconds=timeout_seconds,
                ) from exc
            except (TimeoutError, socket.timeout) as exc:
                if retries < max_retries:
                    retries += 1
                    recovery.append("request_timeout_retry")
                    _close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise _chat_transport_failure(
                    timeout=True,
                    model=self.endpoint.model,
                    attempt_count=attempts,
                    recovery=tuple(recovery),
                    timeout_seconds=timeout_seconds,
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                if retries < max_retries:
                    retries += 1
                    recovery.append("connection_retry")
                    _close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise _chat_transport_failure(
                    timeout=False,
                    model=self.endpoint.model,
                    attempt_count=attempts,
                    recovery=tuple(recovery),
                ) from exc
            finally:
                _close_response(response)

    def _previous_tokens(self, context: InteractionContext, payload: Mapping,
                         frame: str) -> Optional[Tuple[Any, Any]]:
        """The latest sample's prompt and sample, to send back with a request
        that extends it, or None.

        It extends it when the model and the rest of the request (tools,
        extensions; ``frame_of``) are as they were for the last traced
        request, if this model sent one, and when its messages start with
        the messages through that sample's assistant message and go on. A
        save's first sample, a compaction, or a change of instructions,
        tools or options start a new chain instead. After a resume the frame
        is unknown, and a patched server checks what it can (decision 8 of
        doc/chat-completions-token-trace-plan.md).
        """
        if not self._trace_sends:
            return None
        previous = self._trace_chain.previous(context)
        if previous is None:
            return None
        prompt, sample, model = previous
        if model is not None and payload.get("model") not in (None, model):
            return None
        if self._trace_frame is not None and frame != self._trace_frame:
            return None
        if not _extends_latest_sample(context, payload["messages"], _encode_context_messages):
            return None
        return prompt, sample

    def _traced(self, sample: ModelSample, payload: Mapping, level: str,
                before: Tuple[Any, Any], sent: Optional[Tuple[Any, Any]],
                problems: List[str]) -> ModelSample:
        """The sample with its token trace, and a notice for each part that the
        response lacked, the first time it lacks it."""
        decoded = _decode_token_trace(payload, level, sample.usage, *before, sent=sent)
        self._trace_chain.after(decoded)
        if "ignored_ids" in decoded.problems:
            self._trace_sends = False
        notices = []
        for problem in (*problems, *decoded.problems):
            if problem not in self._trace_noticed:
                self._trace_noticed.add(problem)
                notices.append(_TRACE_NOTICES[problem])
        return replace(sample, tokens=decoded.record, notices=tuple(notices))


def _request_data(payload: Mapping) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ModelConfigurationError(
            "Chat Completions request is not JSON-serializable"
        ) from exc


def _refuses_tokens(sent: Optional[Tuple[Any, Any]], status: int, detail: str) -> bool:
    """Whether a failure refused the previous tokens that a request sent back:
    an HTTP 400 that names their fields."""
    return sent is not None and status == 400 and (
        "prompt_token_ids" in detail or "token_ids" in detail)


__all__ = [
    "ChatCompletionsEndpoint",
    "ChatCompletionsModel",
]
