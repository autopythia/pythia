"""Gemini legacy API adapter: ``models.generateContent``, without streaming.

Google now calls ``generateContent`` a legacy API. Its successor, the
Interactions API, is profile ``gemini``'s
(``doc/interaction-gemini-api-plan.md``); this adapter serves profile
``gemini-legacy``. Each request carries the whole context, as on Messages and
Chat Completions, and asks not to be stored.
``doc/interaction-gemini-legacy-api-plan.md`` has the design. Live probes
have confirmed its text, tool-call, and signature handling on Gemini 4; the
other behaviors marked ``P<n>`` below come from Google's documentation or
pi's experience, and are unverified here.

The endpoint's URL is the API base, version included
(``GEMINI_LEGACY_API_URL``). The model and the method are in the path, which
the adapter appends:
``/models/<model>:generateContent``. That is the one exception to the
catalog's complete-POST-URL rule.

Thought signatures
------------------

Gemini can sign any part of a response, and wants each signature back in the
part it came in. Gemini 3 and later answer HTTP 400 when a function call of
the current turn lacks its signature. Pythia's items have no per-part
signature, so the decoder keeps each one in a *carrier*: a ``Reasoning``
whose ``encrypted_content`` is the signature after
``THOUGHT_SIGNATURE_ENVELOPE``.

A signature belongs to the part that the encoder emits right after the item
carrying it, and the decoder places items so that this holds:

- A carrier's own ``summary`` entries are thought parts, emitted first, so the
  unsigned thought parts right before a signed part ride in its carrier.
- A signed thought part gets a carrier like any other signed part.
- Adjacent answer-text parts decode as one ``Message``, signed by the run's
  signature; an empty signed text part decodes as a carrier and an empty
  ``Message``.

Pi compaction keeps ``encrypted_content`` reasoning and never splits a
sample, so carriers stay with their parts. Reasoning from another provider
(with ``content``, ``content_signature``, or other ``encrypted_content``) is
never sent to Gemini: opaque history doesn't move between endpoints.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import AbstractSet
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import Tuple

from ._gemini_shared import GoogleError as _GoogleError
from ._gemini_shared import MAX_ERROR_BODY_BYTES as _MAX_ERROR_BODY_BYTES
from ._gemini_shared import MAX_ERROR_DETAIL_CHARS as _MAX_ERROR_DETAIL_CHARS
from ._gemini_shared import close_response as _close_response
from ._gemini_shared import google_error as _google_error
from ._gemini_shared import http_failure
from ._gemini_shared import read_http_error_body as _read_http_error_body
from ._gemini_shared import retries_status as _retries_status
from ._gemini_shared import retry_delay as _retry_delay
from ._gemini_shared import transport_failure
from ._http import user_agent_for
from ._provider_text import loads_json
from ._provider_text import quoted
from ._request_gate import RequestCall
from ._request_gate import RequestGate
from ._request_gate import cancellable_urlopen
from ._transport_retry import retry_delay_seconds
from .context import ContextValidationError
from .context import InteractionContext
from .items import CompactionMetadata
from .items import ContextPrefix
from .items import Init
from .items import Instructions
from .items import InteractionItem
from .items import MediaPart
from .items import Message
from .items import ModelFailure
from .items import ModelSampleBoundary
from .items import ModelToolCall
from .items import ModelToolResult
from .items import OpaqueCompaction
from .items import Reasoning
from .items import SampleMetadata
from .items import TextPart
from .items import ToolCall
from .items import ToolResult
from .items import Tools
from .items import TurnSummary
from .items import UserInteractionBoundary
from .model import ModelConfigurationError
from .model import ModelError
from .model import ModelRefusal
from .model import ModelResponseError
from .model import ModelSample
from .model import ModelTransportError
from .model import SampleParams
from .model import _invalid_response
from .model import _request_timeout_seconds
from .model import _timed_sample
from .model import _transient_retries
from .model import _with_sample_param_defaults
from .model_catalog import ModelBinding
from .model_catalog import freeze_extra_sample_params
from .model_catalog import thaw_json
from .timeouts import DEFAULT_REQUEST_TIMEOUT_SECONDS
from .timeouts import validate_timeout_seconds
from .usage import TokenUsage


# What precedes a thought signature in a carrier's ``encrypted_content``. It
# says the signature is Gemini's, and which version of these rules placed it,
# so that other reasoning is never sent as a Gemini signature.
THOUGHT_SIGNATURE_ENVELOPE = "gemini.thought_signature.v1:"
# The API profile this adapter serves, and its name in messages. Profile
# "gemini" is the Interactions API's (doc/interaction-gemini-api-plan.md).
_PROVIDER = "gemini-legacy"
_LABEL = "Gemini legacy"
# The IDs that the decoder makes up for calls that come without one (Gemini
# 2.5 sends none), or with one that the context already has. They are never
# sent back: Gemini didn't issue them.
_MADE_UP_CALL_ID_PREFIX = "gemini_call_"
_MADE_UP_CALL_ID = re.compile(r"gemini_call_[0-9a-f]{32}")
# generationConfig.stopSequences takes at most this many.
_MAX_STOP_SEQUENCES = 5
# Gemini's function names: letters, digits, and _ . : - (P11 confirms the
# length limit).
_FUNCTION_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]{0,127}")
# What a blank tool result says. Whitespace-only output drew HTTP 400s, which
# then repeated on every request (pi #8720); pi sends an empty output (P10).
_BLANK_TOOL_OUTPUT = ""
# The generationConfig fields that typed SampleParams set, in both of the JSON
# spellings that Google accepts: an extension may not set them.
_TYPED_GENERATION_FIELDS = frozenset((
    "maxOutputTokens", "max_output_tokens", "temperature", "topP", "top_p",
    "stopSequences", "stop_sequences", "seed", "candidateCount", "candidate_count",
))
# Finish reasons that refuse the answer or its images. A refused prompt has
# no candidates, and says why in promptFeedback.blockReason.
_REFUSAL_FINISH_REASONS = frozenset((
    "SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION",
    "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION",
))
# Finish reasons for a function call that Gemini couldn't produce.
_FAILED_CALL_FINISH_REASONS = frozenset((
    "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS",
))
# The least restrictive threshold for every adjustable harm category, as
# sgl-eval sent on every request (its 475811a). The guardrails for core harms
# can't be adjusted. These filters have been off by default since Gemini 2.5
# (the safety settings guide); sending OFF keeps that if a default changes.
# sgl-eval's fifth category, HARM_CATEGORY_CIVIC_INTEGRITY, is no longer
# documented, though still accepted (probed 2026-11-27). An extension's
# safetySettings, in either JSON spelling, replaces the list.
_SAFETY_SETTINGS = tuple(
    {"category": category, "threshold": "OFF"}
    for category in (
        "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
        "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT",
    )
)
# Part fields of the kinds that no request of this adapter asks for.
_UNSUPPORTED_PART_FIELDS = (
    "inlineData", "fileData", "executableCode", "codeExecutionResult", "functionResponse",
)


@dataclass(frozen=True)
class GeminiLegacyEndpoint:
    """A gemini-legacy binding, its credential, and its HTTP timeout.

    The binding's endpoint URL is the API base, such as
    ``GEMINI_LEGACY_API_URL``; ``url`` is its model's ``generateContent``
    URL. A model whose name has a ``/`` (``models/...``, ``tunedModels/...``)
    is its own resource path.
    """

    binding: ModelBinding = field(repr=False)
    api_key: Optional[str] = field(default=None, repr=False)
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.binding, ModelBinding):
            raise TypeError("binding must be ModelBinding")
        if self.binding.api != _PROVIDER:
            raise ModelConfigurationError(f"{_LABEL} endpoint requires a {_PROVIDER} binding")
        if self.binding.endpoint.model is None:
            raise ModelConfigurationError(f"{_LABEL} endpoint model is required")
        if self.api_key is not None:
            if not isinstance(self.api_key, str):
                raise TypeError("api_key must be a string or None")
            api_key = self.api_key.strip()
            if not api_key:
                raise ModelConfigurationError("api_key must not be empty")
            if any(character.isspace() for character in api_key):
                raise ModelConfigurationError("api_key must not contain whitespace")
            object.__setattr__(self, "api_key", api_key)
        if (self.binding.endpoint.auth == "none") != (self.api_key is None):
            raise ModelConfigurationError(
                "Credentials do not match the resolved endpoint auth policy"
            )
        try:
            timeout = validate_timeout_seconds(
                self.request_timeout_seconds, "request_timeout_seconds",
            )
        except ValueError as exc:
            raise ModelConfigurationError(str(exc)) from None
        object.__setattr__(self, "request_timeout_seconds", timeout)

    @property
    def model(self) -> str:
        return self.binding.endpoint.model

    @property
    def api_url(self) -> str:
        """The API base, version included."""
        return self.binding.endpoint.url

    @property
    def url(self) -> str:
        """The model's ``generateContent`` URL."""
        return self.method_url("generateContent")

    def method_url(self, method: str) -> str:
        """``<api_url>/<resource>:<method>``, with the model's resource quoted."""
        model = self.model
        resource = model if "/" in model else f"models/{model}"
        return f"{self.api_url.rstrip('/')}/{urllib.parse.quote(resource, safe='/')}:{method}"

    @property
    def auth_source(self) -> str:
        """Where the credential comes from, as the CLI's auth notices name it."""
        auth = self.binding.endpoint.auth
        if auth == "none":
            return "none"
        return "environment" if auth.startswith("env:") else "static"


# Request encoding.


def _own_reasoning(item: Reasoning) -> Optional[Tuple[Tuple[str, ...], Optional[str]]]:
    """A Gemini reasoning item's thought texts and signature, or None for
    another provider's reasoning, which is never sent."""
    if item.content or item.content_signature is not None:
        return None
    opaque = item.encrypted_content
    if opaque is None:
        return item.summary, None
    if not opaque.startswith(THOUGHT_SIGNATURE_ENVELOPE):
        return None
    return item.summary, opaque[len(THOUGHT_SIGNATURE_ENVELOPE):] or None


def _made_up(call_id: str) -> bool:
    return _MADE_UP_CALL_ID.fullmatch(call_id) is not None


def _call_args(arguments_json: str, index: int) -> Dict[str, Any]:
    """A call's arguments as the object that ``functionCall.args`` takes."""
    text = arguments_json.strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ModelConfigurationError(
            f"tool call at item {index} has invalid JSON arguments"
        ) from exc
    if not isinstance(value, dict):
        raise ModelConfigurationError(
            f"tool call at item {index} arguments must decode to an object"
        )
    return value


def _inline_data(uri: str) -> Dict[str, Any]:
    """An image's part: ``inlineData`` from a base64 ``data:`` URI.

    ``fileData`` takes Files API URIs; whether it takes any ``https`` URL is
    unverified (P16), and the host fetches nothing itself.
    """
    if not uri.startswith("data:"):
        raise ModelConfigurationError(
            "Gemini takes images inline only for now: attach a local file, not a URL"
        )
    header, comma, data = uri.partition(",")
    media_type, _, encoding = header[len("data:"):].partition(";")
    if not comma or not media_type or encoding != "base64" or not data:
        raise ModelConfigurationError(
            "an image data URI must be data:<media type>;base64,<data>"
        )
    return {"inlineData": {"mimeType": media_type, "data": data}}


class _Contents:
    """A request's ``contents`` and system texts, built item by item."""

    def __init__(self) -> None:
        self.system: List[str] = []
        self.contents: List[Dict[str, Any]] = []
        self.started = False
        # The current model sample's parts, kept until its end: a sample with
        # neither answer text nor calls is left out (end_sample).
        self._sample: List[Dict[str, Any]] = []
        # A carrier's signature, waiting for the next part.
        self._signature: Optional[str] = None
        self._call_names: Dict[str, str] = {}

    @property
    def signed(self) -> bool:
        """Whether a signature waits for the next part."""
        return self._signature is not None

    def _add(self, role: str, part: Dict[str, Any]) -> None:
        # Consecutive contents of one role merge: Gemini has rejected a
        # function-call turn that doesn't follow a user or function-response
        # turn (P9).
        self.started = True
        if self.contents and self.contents[-1]["role"] == role:
            self.contents[-1]["parts"].append(part)
        else:
            self.contents.append({"role": role, "parts": [part]})

    def user(self, part: Dict[str, Any]) -> None:
        self.end_sample()
        self._add("user", part)

    def model(self, part: Dict[str, Any]) -> None:
        """A part of the current model sample; the waiting signature goes on it."""
        self.started = True
        if self._signature is not None:
            part["thoughtSignature"] = self._signature
            self._signature = None
        self._sample.append(part)

    def sign_next(self, signature: str) -> None:
        if self._signature is not None:
            # Two carriers in a row, which this decoder never writes: the
            # first one's part is gone. Its signature keeps an empty part.
            self.model({"text": ""})
        self._signature = signature

    def call(self, item: ToolCall, index: int) -> None:
        function_call: Dict[str, Any] = {
            "name": item.name,
            "args": _call_args(item.arguments_json, index),
        }
        if not _made_up(item.call_id):
            function_call["id"] = item.call_id
        self._call_names[item.call_id] = item.name
        self.model({"functionCall": function_call})

    def result(self, item: ToolResult, index: int) -> None:
        name = self._call_names.get(item.call_id)
        if name is None:
            raise ModelConfigurationError(
                f"tool result at item {index} has no call before it: {item.call_id!r}"
            )
        output = item.output if item.output.strip() else _BLANK_TOOL_OUTPUT
        function_response: Dict[str, Any] = {
            "name": name,
            "response": {"output": output} if item.success else {"error": output},
        }
        if not _made_up(item.call_id):
            function_response["id"] = item.call_id
        # A batch's results merge into one user content, in the context's
        # order, which is the calls' (run_tool_calls runs one at a time).
        self.user({"functionResponse": function_response})

    def end_sample(self) -> None:
        """End the current model sample: keep its parts, or leave it out."""
        if self._signature is not None:
            # A signature whose part is gone keeps an empty one.
            self.model({"text": ""})
        parts, self._sample = self._sample, []
        if any("functionCall" in part
               or (not part.get("thought") and str(part.get("text", "")).strip())
               for part in parts):
            for part in parts:
                self._add("model", part)
        # Otherwise it was an empty answer, which the turn loop retries on the
        # same context: it is left out of every request, its signatures too
        # (P8).


def _encode_context(
    items: Sequence[InteractionItem],
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """The system texts and ``contents`` of a context's model items."""
    built = _Contents()
    # Last-wins Instructions, as model_items() already arranges; this is
    # defensive for direct encoder calls. Blank instructions send nothing:
    # Gemini takes no empty system part.
    effective: Optional[Instructions] = None
    for item in items:
        if isinstance(item, Instructions):
            effective = item
    if effective is not None and effective.text.strip():
        built.system.append(effective.text)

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
            built.end_sample()
            continue

        if isinstance(item, (Instructions, Tools)):
            continue

        if isinstance(item, Message):
            if item.role in {"system", "developer"}:
                if built.started:
                    raise ModelConfigurationError(
                        f"{item.role} message at item {index} appears after Gemini "
                        "conversation content"
                    )
                if item.content_text.strip():
                    built.system.append(item.content_text)
                continue
            if item.role == "user":
                parts = item.parts
                for part in parts:
                    if isinstance(part, TextPart):
                        # An empty text beside media adds nothing.
                        if part.text or len(parts) == 1:
                            built.user({"text": part.text})
                    elif isinstance(part, MediaPart):
                        built.user(_inline_data(part.source_uri))
                    else:
                        raise ModelConfigurationError(
                            f"unsupported message content part: {type(part).__name__}"
                        )
                continue
            if item.role == "assistant":
                # Empty text goes only where a signature needs its part.
                if item.content_text or built.signed:
                    built.model({"text": item.content_text})
                continue
            raise ModelConfigurationError(
                f"unsupported message role at item {index}: {item.role!r}"
            )

        if isinstance(item, Reasoning):
            own = _own_reasoning(item)
            if own is None:
                continue
            thoughts, signature = own
            for text in thoughts:
                if text or built.signed:
                    built.model({"thought": True, "text": text})
            if signature is not None:
                built.sign_next(signature)
            continue

        if isinstance(item, ToolCall):
            built.call(item, index)
            continue

        if isinstance(item, ToolResult):
            built.result(item, index)
            continue

        if isinstance(item, (ModelToolCall, ModelToolResult)):
            # Provider-executed model tool steps from other APIs are not replayed here.
            continue

        if isinstance(item, OpaqueCompaction):
            raise ModelConfigurationError("Gemini cannot encode OpaqueCompaction")

        if isinstance(item, ContextPrefix):
            raise ModelConfigurationError(
                "ContextPrefix must be projected before request encoding"
            )

        raise ModelConfigurationError(
            f"unsupported interaction item at index {index}: {item!r}"
        )

    built.end_sample()
    if not built.contents:
        raise ModelConfigurationError("cannot sample an empty model context")
    return built.system, built.contents


def _encode_tools(tools: Sequence[Any]) -> Optional[List[Dict[str, Any]]]:
    """``tools``: one entry of ``functionDeclarations``, or None without tools.

    Schemas go in ``parametersJsonSchema``, which takes JSON Schema; the
    OpenAPI subset of ``parameters`` has rejected Pythia's
    ``additionalProperties``. Gemini ignores ``const`` there (pi rewrites it
    as a one-value ``enum``); no Pythia tool uses it yet.
    """
    declarations: List[Dict[str, Any]] = []
    seen = set()
    for index, tool in enumerate(tools):
        name = getattr(tool, "name", None)
        description = getattr(tool, "description", None)
        parameters = getattr(tool, "parameters", None)
        if not isinstance(name, str) or not name.strip():
            raise ModelConfigurationError(f"tool {index} must have a non-empty name")
        if _FUNCTION_NAME.fullmatch(name) is None:
            raise ModelConfigurationError(
                f"tool name {name!r} doesn't fit Gemini's function names: letters, "
                "digits, and _ . : -, starting with a letter or _"
            )
        if name in seen:
            raise ModelConfigurationError(f"duplicate tool name: {name!r}")
        seen.add(name)
        if not isinstance(description, str):
            raise ModelConfigurationError(f"tool {name!r} must have a string description")
        if not isinstance(parameters, Mapping):
            raise ModelConfigurationError(f"tool {name!r} parameters must be a mapping")
        declarations.append({
            "name": name,
            "description": description,
            "parametersJsonSchema": thaw_json(parameters),
        })
    if not declarations:
        return None
    return [{"functionDeclarations": declarations}]


def _generation_config(sample_params: Optional[SampleParams]) -> Dict[str, Any]:
    """The typed knobs' ``generationConfig`` fields."""
    config: Dict[str, Any] = {}
    if sample_params is None:
        return config
    if sample_params.max_output_tokens is not None:
        config["maxOutputTokens"] = sample_params.max_output_tokens
    if sample_params.temperature is not None:
        config["temperature"] = sample_params.temperature
    if sample_params.top_p is not None:
        config["topP"] = sample_params.top_p
    if sample_params.stop:
        if len(sample_params.stop) > _MAX_STOP_SEQUENCES:
            raise ModelConfigurationError(
                f"Gemini takes at most {_MAX_STOP_SEQUENCES} stop sequences"
            )
        config["stopSequences"] = list(sample_params.stop)
    if sample_params.seed is not None:
        config["seed"] = sample_params.seed
    return config


def _apply_extensions(
    payload: Dict[str, Any],
    generation_config: Dict[str, Any],
    binding: ModelBinding,
    sample_params: Optional[SampleParams],
) -> None:
    """Add one request's body extensions, as ``_apply_extra_sample_params``
    does, except that ``generationConfig`` merges with the typed fields.

    A per-call ``extra`` map replaces the binding's, even when empty; None
    uses the binding's. Presets put ``thinkingConfig`` in ``generationConfig``.
    An extension may add fields there, but not set the typed ones; nor
    replace any other field that the adapter wrote.
    """
    override = None if sample_params is None else sample_params.extra
    if override is None:
        params = binding.extra_sample_params
    else:
        try:
            params = freeze_extra_sample_params(override, binding.api)
        except ValueError as exc:
            raise ModelConfigurationError(str(exc)) from None
    extensions = thaw_json(params)
    extra_config = extensions.pop("generationConfig", None)
    if extra_config is not None:
        if not isinstance(extra_config, dict):
            raise ModelConfigurationError(
                "extra_sample_params generationConfig must be an object"
            )
        typed = sorted(name for name in extra_config if name in _TYPED_GENERATION_FIELDS)
        if typed:
            raise ModelConfigurationError(
                "extra_sample_params generationConfig cannot set typed sample params: "
                + ", ".join(typed)
            )
        generation_config.update(extra_config)
    replaced = sorted(extensions.keys() & payload.keys())
    if replaced:
        raise ModelConfigurationError(
            "extra_sample_params cannot replace adapter-owned request fields: "
            + ", ".join(replaced)
        )
    payload.update(extensions)


# Response decoding.


def _signature(value: Any, index: int) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ModelResponseError(f"parts[{index}].thoughtSignature must be a string")
    return value


def _part_text(part: Mapping, index: int) -> str:
    text = part.get("text", "")
    if text is None:
        return ""
    if not isinstance(text, str):
        raise ModelResponseError(f"parts[{index}].text must be a string")
    return text


def _decode_call(value: Any, index: int, call_ids: Set[str]) -> ToolCall:
    """A ``functionCall`` part's call, with the model's argument order.

    The call keeps Gemini's ID when it has one that is new to the context, and
    gets a made-up one otherwise (P3: are Gemini's IDs unique across
    responses?). A made-up ID is never sent back.
    """
    if not isinstance(value, Mapping):
        raise ModelResponseError(f"parts[{index}].functionCall must be an object")
    name = value.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ModelResponseError(f"parts[{index}].functionCall has no name")
    args = value.get("args")
    if args is None:
        args = {}
    if not isinstance(args, Mapping):
        raise ModelResponseError(f"parts[{index}].functionCall.args must be an object")
    try:
        # Not sorted, as Messages does: a replayed call stays as close as it
        # can to the original.
        arguments_json = json.dumps(dict(args), ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ModelResponseError(
            f"parts[{index}].functionCall.args are not JSON-compatible"
        ) from exc
    call_id = value.get("id")
    if not isinstance(call_id, str) or not call_id.strip() or call_id in call_ids:
        call_id = _MADE_UP_CALL_ID_PREFIX + uuid.uuid4().hex
    call_ids.add(call_id)
    return ToolCall(name=name, call_id=call_id, arguments_json=arguments_json)


def _decode_parts(
    parts: Sequence[Any],
    known_call_ids: AbstractSet[str],
) -> List[InteractionItem]:
    """A candidate's parts as items, each signature in a carrier (see the module)."""
    items: List[InteractionItem] = []
    thoughts: List[str] = []  # unsigned thought parts, waiting for their item
    answer: Optional[List[str]] = None  # the current run of answer-text parts
    answer_signature: Optional[str] = None
    call_ids: Set[str] = set(known_call_ids)

    def carrier(signature: Optional[str]) -> None:
        """The waiting thought parts, then the signature of the part after them."""
        nonlocal thoughts
        if thoughts or signature is not None:
            items.append(Reasoning(
                content="",
                summary=tuple(thoughts),
                encrypted_content=(
                    None if signature is None else THOUGHT_SIGNATURE_ENVELOPE + signature
                ),
            ))
            thoughts = []

    def end_answer() -> None:
        # The run's parts are one Message, without a separator, as pi
        # concatenates streamed text (P2 checks it; sgl-eval used "\n"). One
        # Message per part would cut the turn's final text to its last part.
        nonlocal answer, answer_signature
        if answer is not None:
            carrier(answer_signature)
            items.append(Message(role="assistant", content="".join(answer)))
            answer, answer_signature = None, None

    for index, part in enumerate(parts):
        if not isinstance(part, Mapping):
            raise ModelResponseError(f"parts[{index}] must be an object")
        signature = _signature(part.get("thoughtSignature"), index)
        if "functionCall" in part:
            end_answer()
            carrier(signature)
            items.append(_decode_call(part["functionCall"], index, call_ids))
            continue
        unsupported = [name for name in _UNSUPPORTED_PART_FIELDS if name in part]
        if unsupported:
            raise ModelResponseError(
                f"unsupported Gemini part at parts[{index}]: {', '.join(unsupported)}"
            )
        if part.get("thought") is True:
            end_answer()
            if signature is not None:
                carrier(signature)
            thoughts.append(_part_text(part, index))
            continue
        if "text" in part or signature is not None:
            if answer is not None and signature is not None and answer_signature is not None:
                end_answer()  # two signatures never share a part
            if answer is None:
                answer = []
            answer.append(_part_text(part, index))
            if signature is not None:
                answer_signature = signature
            continue
        # A part with nothing that this adapter knows, such as metadata alone.
    end_answer()
    carrier(None)
    return items


def _nonnegative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _decode_usage(value: Any) -> TokenUsage:
    """``usageMetadata``: thoughts are output, and cached tokens are part of
    the prompt (pi #2588); implicit caching reports them unasked."""
    if not isinstance(value, Mapping):
        return TokenUsage()
    input_tokens = (
        _nonnegative_int(value.get("promptTokenCount"))
        + _nonnegative_int(value.get("toolUsePromptTokenCount"))
    )
    output_tokens = (
        _nonnegative_int(value.get("candidatesTokenCount"))
        + _nonnegative_int(value.get("thoughtsTokenCount"))
    )
    total_tokens = _nonnegative_int(value.get("totalTokenCount"))
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens or input_tokens + output_tokens,
        cached_input_tokens=min(
            input_tokens, _nonnegative_int(value.get("cachedContentTokenCount")),
        ),
    )


def _has_answer_text(items: Sequence[InteractionItem]) -> bool:
    return any(
        isinstance(item, Message) and item.content_text.strip() for item in items
    )


def _list_value(value: Any, field_name: str) -> Sequence[Any]:
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ModelResponseError(f"{field_name} must be a list")
    return value


def _decode_response(
    payload: Any,
    known_call_ids: AbstractSet[str] = frozenset(),
) -> ModelSample:
    if not isinstance(payload, Mapping):
        raise ModelResponseError("Gemini response must be an object")
    candidates = _list_value(payload.get("candidates"), "candidates")
    if not candidates:
        # A blocked prompt is an HTTP 200 without candidates (sgl-eval
        # 475811a).
        feedback = payload.get("promptFeedback")
        reason = feedback.get("blockReason") if isinstance(feedback, Mapping) else None
        if reason is not None:
            raise ModelRefusal({
                "type": "prompt_blocked",
                "category": reason,
                "explanation": feedback.get("blockReasonMessage"),
            })
        raise ModelResponseError("Gemini response has no candidates")
    candidate = candidates[0]
    if not isinstance(candidate, Mapping):
        raise ModelResponseError("candidates[0] must be an object")
    finish = candidate.get("finishReason")
    if finish is not None and not isinstance(finish, str):
        raise ModelResponseError("candidates[0].finishReason must be a string")
    # A candidate can come without parts, or content (sgl-eval 002a37d).
    content = candidate.get("content")
    if content is not None and not isinstance(content, Mapping):
        raise ModelResponseError("candidates[0].content must be an object")
    parts = _list_value(
        None if content is None else content.get("parts"), "candidates[0].content.parts",
    )
    items = _decode_parts(parts, known_call_ids)
    calls = any(isinstance(item, ToolCall) for item in items)

    if finish == "STOP":
        stop_reason = "tool_use" if calls else "end_turn"
    elif finish == "MAX_TOKENS":
        if calls:
            # Not a tool batch (pi #8059): a cut-off batch never runs.
            raise ModelResponseError("Gemini reached its output limit after function calls")
        stop_reason = "max_tokens"
    elif finish in _REFUSAL_FINISH_REASONS:
        if calls or not _has_answer_text(items):
            raise ModelRefusal({
                "type": "refusal",
                "category": finish,
                "explanation": candidate.get("finishMessage"),
            })
        # Answer text without calls is kept, as on Messages.
        stop_reason = "refusal"
    elif finish in _FAILED_CALL_FINISH_REASONS:
        raise ModelResponseError(f"Gemini couldn't produce a valid function call ({finish})")
    elif finish is None:
        raise ModelResponseError("Gemini response has no finish reason")
    else:
        # OTHER, LANGUAGE, unspecified, and reasons newer than this adapter.
        raise ModelResponseError(f"Gemini stopped for an unsupported reason: {quoted(finish)}")

    if not items:
        # The turn loop retries an empty answer.
        items = [Message(role="assistant", content="")]
    return ModelSample(
        items=tuple(items),
        stop_reason=stop_reason,
        usage=_decode_usage(payload.get("usageMetadata")),
    )


def _response_id(payload: Any) -> Optional[str]:
    value = payload.get("responseId") if isinstance(payload, Mapping) else None
    if (isinstance(value, str) and value.strip() and len(value) <= 256
            and "\r" not in value and "\n" not in value):
        return value
    return None


# Failures.


def _gemini_http_failure(
    status: int, detail: str, info: _GoogleError, **fields: Any,
) -> ModelError:
    return http_failure(status, detail, info, label=_LABEL, provider=_PROVIDER, **fields)


def _gemini_transport_failure(**fields: Any) -> ModelTransportError:
    return transport_failure(label=_LABEL, provider=_PROVIDER, **fields)


class GeminiLegacyModel:
    """A Gemini model: one ``generateContent`` request per sample.

    ``retire`` and ``close`` cancel the request in flight (``RequestGate``).
    Compaction is the host's: Gemini has no provider compaction.
    """

    auto_compaction_owner = "host"

    def __init__(
        self,
        endpoint: GeminiLegacyEndpoint,
        *,
        opener: Optional[Callable[..., Any]] = None,
        retry_sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        if not isinstance(endpoint, GeminiLegacyEndpoint):
            raise TypeError("endpoint must be GeminiLegacyEndpoint")
        if retry_sleep is not None and not callable(retry_sleep):
            raise TypeError("retry_sleep must be callable or None")
        self.endpoint = endpoint
        self.binding = endpoint.binding
        self._opener = opener or cancellable_urlopen
        # None: a backoff that a cancel ends at once (RequestCall.wait).
        self._retry_sleep = retry_sleep
        self._gate = RequestGate(provider=_PROVIDER, label=_LABEL, model=endpoint.model)

    def retire(self) -> None:
        """Cancel the request in flight, if any, from any thread; the model stays usable."""
        self._gate.retire()

    def close(self) -> None:
        """Cancel the request in flight, and refuse every later one."""
        self._gate.close()

    @property
    def auto_compaction_context_tokens(self) -> Optional[int]:
        spec = self.binding.spec
        return None if spec is None else spec.limits.auto_compaction_context_tokens

    @property
    def max_context_tokens(self) -> Optional[int]:
        """Known context ceiling, or None."""
        spec = self.binding.spec
        return None if spec is None else spec.limits.max_context_tokens

    @property
    def max_output_tokens(self) -> Optional[int]:
        """Known output ceiling, or None; does not change maxOutputTokens."""
        spec = self.binding.spec
        return None if spec is None else spec.limits.max_output_tokens

    def _build_request_payload(
        self,
        context: InteractionContext,
        tools: Sequence[Any],
        sample_params: Optional[SampleParams],
    ) -> Dict[str, Any]:
        if not isinstance(context, InteractionContext):
            raise TypeError("context must be InteractionContext")
        context.assert_model_ready()
        system, contents = _encode_context(context.model_items())
        # Not stored: since 2026-10-26, new paid-tier projects keep
        # generateContent requests unless asked not to (55 days, as for
        # Interactions). Responses sends store=False too.
        payload: Dict[str, Any] = {"contents": contents, "store": False}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": text} for text in system]}
        declarations = _encode_tools(tools)
        if declarations is not None:
            # No toolConfig: the API's default mode is AUTO.
            payload["tools"] = declarations
        generation_config = _generation_config(
            _with_sample_param_defaults(self.binding, sample_params),
        )
        _apply_extensions(payload, generation_config, self.binding, sample_params)
        if "safetySettings" not in payload and "safety_settings" not in payload:
            payload["safetySettings"] = [dict(setting) for setting in _SAFETY_SETTINGS]
        if generation_config:
            payload["generationConfig"] = generation_config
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

    def _decode(
        self,
        raw: bytes,
        attempts: int,
        recovery: Tuple[str, ...],
        known_call_ids: AbstractSet[str],
    ) -> ModelSample:
        """A successful response's body as a sample; ModelResponseError if it
        isn't one, or a ModelRefusal, with its failure."""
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
            return _decode_response(decoded, known_call_ids)
        except ModelRefusal as exc:
            exc.failure = ModelFailure(
                category="refusal",
                message=str(exc),
                provider=_PROVIDER,
                model=self.endpoint.model,
                response_id=_response_id(decoded),
                error_code=ModelRefusal.error_code,
                attempt_count=attempts,
                recovery=recovery,
            )
            raise
        except ContextValidationError as exc:
            raise ModelResponseError(str(exc)) from exc
        except ModelResponseError:
            raise
        except (TypeError, ValueError) as exc:
            raise ModelResponseError(str(exc)) from exc

    def _failure(
        self,
        status: int,
        detail: str,
        info: _GoogleError,
        attempts: int,
        recovery: List[str],
        headers: Any,
    ) -> ModelError:
        return _gemini_http_failure(
            status,
            detail,
            info,
            model=self.endpoint.model,
            auth_source=self.endpoint.auth_source,
            attempt_count=attempts,
            recovery=tuple(recovery),
            headers=headers,
        )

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
        # The calls' IDs so far: a new call can't take one (_decode_call).
        known_call_ids = frozenset(
            item.call_id for item in context.model_items() if isinstance(item, ToolCall)
        )
        try:
            request_data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ModelConfigurationError(f"{_LABEL} request is not JSON-serializable") from exc
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": user_agent_for(self.binding.endpoint),
        }
        if self.endpoint.api_key is not None:
            # In a header, never in ?key=: URLs reach more logs than headers.
            headers["x-goog-api-key"] = self.endpoint.api_key
        url = self.endpoint.url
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
                url,
                data=request_data,
                headers=headers,
                method="POST",
            )
            response = None
            try:
                try:
                    response = self._opener(request, timeout=timeout_seconds)
                except urllib.error.HTTPError as exc:
                    body = _read_http_error_body(exc)
                    # Without a body, the status line's text, which can be long.
                    detail = (body or str(exc))[:_MAX_ERROR_DETAIL_CHARS]
                    status = exc.code
                    response_headers = exc.headers
                    exc.close()
                    info = _google_error(body)
                    if _retries_status(status, detail, retries, max_retries):
                        retries += 1
                        recovery.append(f"http_{status}_retry")
                        call.wait(_retry_delay(retries, response_headers, info),
                                  self._retry_sleep, cause=exc)
                        continue
                    raise self._failure(
                        status, detail, info, attempts, recovery, response_headers,
                    ) from exc

                status = getattr(response, "status", None)
                response_headers = getattr(response, "headers", None)
                raw = response.read()
                if not isinstance(raw, (bytes, bytearray)):
                    raise _invalid_response(
                        ModelResponseError("HTTP response body must be bytes"),
                        label=_LABEL, provider=_PROVIDER, model=self.endpoint.model,
                        http_status=status, attempt_count=attempts, recovery=tuple(recovery))
                if isinstance(status, int) and not 200 <= status < 300:
                    body = bytes(raw[:_MAX_ERROR_BODY_BYTES]).decode("utf-8", errors="replace")
                    detail = body[:_MAX_ERROR_DETAIL_CHARS]
                    info = _google_error(body)
                    if _retries_status(status, detail, retries, max_retries):
                        retries += 1
                        recovery.append(f"http_{status}_retry")
                        _close_response(response)
                        response = None
                        call.wait(_retry_delay(retries, response_headers, info),
                                  self._retry_sleep)
                        continue
                    raise self._failure(status, detail, info, attempts, recovery,
                                        response_headers)
                try:
                    sample = self._decode(raw, attempts, tuple(recovery), known_call_ids)
                except ModelResponseError as exc:
                    # Nothing of it is kept: the turn loop may sample again.
                    _invalid_response(exc, label=_LABEL, provider=_PROVIDER,
                                      model=self.endpoint.model, http_status=status,
                                      attempt_count=attempts, recovery=tuple(recovery))
                    raise
                return replace(
                    sample,
                    request_attempts=attempts,
                    recovery=tuple(recovery),
                )
            except urllib.error.URLError as exc:
                timeout = isinstance(exc.reason, (TimeoutError, socket.timeout))
                if retries < max_retries:
                    retries += 1
                    recovery.append("request_timeout_retry" if timeout else "connection_retry")
                    _close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise _gemini_transport_failure(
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
                raise _gemini_transport_failure(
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
                raise _gemini_transport_failure(
                    timeout=False,
                    model=self.endpoint.model,
                    attempt_count=attempts,
                    recovery=tuple(recovery),
                ) from exc
            finally:
                _close_response(response)


__all__ = [
    "GeminiLegacyEndpoint",
    "GeminiLegacyModel",
    "THOUGHT_SIGNATURE_ENVELOPE",
]
