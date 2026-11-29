"""Gemini Interactions API adapter: ``POST /v1/interactions``, stateless, without streaming.

The Interactions API is Google's recommended API for Gemini, and
``generateContent`` (``gemini_legacy``) its legacy predecessor. This adapter
serves profile ``gemini-interactions``, which profile ``gemini`` names too.
``doc/interaction-gemini-api-plan.md`` has the design and the evidence for
it: Google's documentation, and live probes on Gemini 4 (2026-11-27).

Each request carries the whole context as the API's typed steps, and asks
not to be stored (``store: false``): Pythia owns the context, so nothing
server-side is needed, and nothing is kept there (1 day on the free tier, 55
on paid). The endpoint's URL is the complete POST URL; the model goes in the
body.

Thoughts and their signatures
-----------------------------

Gemini's reasoning comes as ``thought`` steps, each with a signature and
perhaps a summary, and signatures appear nowhere else in a model's answer:
not on its text, nor on its function calls (unlike ``generateContent``). A
thought step is one ``Reasoning``: its summary texts, and its signature in
``encrypted_content`` after ``THOUGHT_ENVELOPE``. Later requests send each
one back as it came, which the API requires when a turn calls functions.
Reasoning from anywhere else, ``gemini_legacy``'s included, is never sent.
Pi compaction keeps ``encrypted_content`` reasoning and never splits a
sample, and the API accepts thought steps after a replaced prefix (probed).
"""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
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
from typing import TYPE_CHECKING

from ._gemini_shared import GoogleError
from ._gemini_shared import MAX_ERROR_BODY_BYTES
from ._gemini_shared import MAX_ERROR_DETAIL_CHARS
from ._gemini_shared import REFUSAL_ERROR_CODES
from ._gemini_shared import close_response
from ._gemini_shared import google_error
from ._gemini_shared import http_failure
from ._gemini_shared import read_http_error_body
from ._gemini_shared import retries_status
from ._gemini_shared import retry_delay
from ._gemini_shared import transport_failure
from ._http import user_agent_for
from ._account_http import AccountServiceError
from ._oauth_login import OAuthConfigError
from ._provider_text import loads_json
from ._provider_text import quoted
from ._request_gate import RequestCall
from ._request_gate import RequestGate
from ._request_gate import cancellable_urlopen
from ._request_gate import uncancellable
from ._transport_retry import retry_delay_seconds
from .context import ContextValidationError
from .context import InteractionContext
from .items import CompactionMetadata

if TYPE_CHECKING:
    from .gemini_oauth_login import GeminiCredentials
    from .gemini_oauth_login import GeminiFileCredentialSource
from .items import ContextPrefix
from .items import ExperimentalCitation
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
from .model import ModelAuthenticationError
from .model import ModelError
from .model import ModelRefusal
from .model import ModelResponseError
from .model import ModelSample
from .model import ModelTransportError
from .model import RetryState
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


# What precedes a thought step's signature in a Reasoning's
# encrypted_content. It says the signature is from the Interactions API, so
# that no other reasoning is sent as a thought step, and that a
# gemini_legacy carrier (gemini.thought_signature.v1:) is never taken for one.
THOUGHT_ENVELOPE = "gemini.interactions.thought.v1:"
# The API profile this adapter serves, and its name in messages.
_PROVIDER = "gemini-interactions"
_LABEL = "Gemini Interactions"
# The IDs that the decoder makes up for a call without one, or with one that
# the context already has. Neither has been seen: function_call.id is
# required, and Gemini's are unique (call_<digits>).
_MADE_UP_CALL_ID_PREFIX = "gemini_call_"
_MADE_UP_MODEL_CALL_ID_PREFIX = "gemini_mcall_"
# Search grounding modes supported by Gemini Interactions' google_search tool.
GOOGLE_SEARCH_TYPES = ("web_search", "image_search")
# The generation_config fields that typed SampleParams set: an extension may
# not set them.
_TYPED_GENERATION_FIELDS = frozenset((
    "max_output_tokens", "temperature", "top_p", "stop_sequences", "seed",
))
# The least restrictive threshold for every adjustable harm category, as
# sgl-eval sent to generateContent (its 475811a). The guardrails for core
# harms can't be adjusted. These filters have been off by default since
# Gemini 2.5 (the safety settings guide); sending "off" keeps that if a
# default changes. jailbreak is a newer category, set alike. An extension's
# safety_settings replaces the list. Accepted as is (probed 2026-11-27).
_SAFETY_SETTINGS = tuple(
    {"type": category, "threshold": "off"}
    for category in (
        "harassment", "hate_speech", "sexually_explicit", "dangerous_content", "jailbreak",
    )
)


@dataclass(frozen=True)
class GeminiGoogleSearch:
    """Google-executed search grounding for Gemini Interactions.

    With ``search_types=()`` (default), emits ``{"type": "google_search"}``.
    Setting ``search_types`` emits ``{"type": "google_search", "search_types": [...]}``.
    """

    search_types: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.search_types, (str, bytes)):
            raise TypeError("search_types must be an iterable of strings")
        types = tuple(self.search_types)
        seen: Set[str] = set()
        for index, value in enumerate(types):
            if not isinstance(value, str) or value not in GOOGLE_SEARCH_TYPES:
                raise ModelConfigurationError(
                    f"search_types[{index}] must be one of "
                    + ", ".join(GOOGLE_SEARCH_TYPES)
                )
            if value in seen:
                raise ModelConfigurationError(f"duplicate Google Search type: {value!r}")
            seen.add(value)
        object.__setattr__(self, "search_types", types)

    def request_tool(self) -> Dict[str, Any]:
        tool: Dict[str, Any] = {"type": "google_search"}
        if self.search_types:
            tool["search_types"] = list(self.search_types)
        return tool


@dataclass(frozen=True)
class GeminiInteractionsEndpoint:
    """A gemini-interactions binding, its credential, and its HTTP timeout.

    The binding's endpoint URL is the complete POST URL, such as
    ``GEMINI_INTERACTIONS_API_URL``; its model goes in each request's body.
    """

    binding: ModelBinding = field(repr=False)
    api_key: Optional[str] = field(default=None, repr=False)
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    model_tools: Tuple[GeminiGoogleSearch, ...] = ()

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
        if (self.binding.endpoint.auth in {"none", "gemini-oauth-login"}) != (self.api_key is None):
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
        if isinstance(self.model_tools, (str, bytes)):
            raise TypeError("model_tools must be a sequence of Gemini model tool configs")
        model_tools = tuple(self.model_tools)
        seen_types: Set[str] = set()
        for index, tool in enumerate(model_tools):
            if not isinstance(tool, GeminiGoogleSearch):
                raise TypeError(
                    f"model_tools[{index}] must be GeminiGoogleSearch, got {type(tool).__name__}"
                )
            tool_type = tool.request_tool()["type"]
            if tool_type in seen_types:
                raise ModelConfigurationError(f"duplicate Gemini model tool: {tool_type!r}")
            seen_types.add(tool_type)
        object.__setattr__(self, "model_tools", model_tools)

    @property
    def model(self) -> str:
        return self.binding.endpoint.model

    @property
    def url(self) -> str:
        return self.binding.endpoint.url

    @property
    def auth_source(self) -> str:
        """Where the credential comes from, as the CLI's auth notices name it."""
        auth = self.binding.endpoint.auth
        if auth == "none":
            return "none"
        if auth == "gemini-oauth-login":
            return "login"
        return "environment" if auth.startswith("env:") else "static"


# Request encoding.


def _own_thought(item: Reasoning) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """A thought step's signature and summary texts, or None for reasoning
    that didn't come from this API, which is never sent."""
    if item.content or item.content_signature is not None:
        return None
    opaque = item.encrypted_content
    if opaque is None or not opaque.startswith(THOUGHT_ENVELOPE):
        return None
    signature = opaque[len(THOUGHT_ENVELOPE):]
    return (signature, tuple(item.summary)) if signature else None


def _call_arguments(arguments_json: str, index: int) -> Dict[str, Any]:
    """A call's arguments as the object that ``function_call.arguments`` takes."""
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


def _image(uri: str) -> Dict[str, Any]:
    """An image's content block, from a base64 ``data:`` URI.

    ``uri`` takes Files API URIs; whether it takes any ``https`` URL is
    unprobed, and the host fetches nothing itself.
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
    return {"type": "image", "data": data, "mime_type": media_type}


class _Steps:
    """A request's ``input`` steps and system texts, built item by item."""

    def __init__(self) -> None:
        self.system: List[str] = []
        self.steps: List[Dict[str, Any]] = []
        self.started = False
        # The current model sample's steps, kept until its end: a sample with
        # neither answer text nor calls is left out (end_sample).
        self._sample: List[Dict[str, Any]] = []
        self._answered = False
        self._call_names: Dict[str, str] = {}

    def client(self, step: Dict[str, Any]) -> None:
        """A step of the client's: user input, or a function's result."""
        self.end_sample()
        self.started = True
        self.steps.append(step)

    def model(self, step: Dict[str, Any], *, answer: bool = False) -> None:
        """A step of the current model sample's; ``answer`` for text or a call."""
        self.started = True
        self._sample.append(step)
        self._answered = self._answered or answer

    def end_sample(self) -> None:
        # A sample with no answer text and no calls was an empty answer,
        # which the turn loop retries on the same context: its thoughts are
        # left out with it.
        if self._answered:
            self.steps.extend(self._sample)
        self._sample = []
        self._answered = False

    def call(self, item: ToolCall, index: int) -> None:
        self._call_names[item.call_id] = item.name
        self.model({
            "type": "function_call",
            "id": item.call_id,
            "name": item.name,
            "arguments": _call_arguments(item.arguments_json, index),
        }, answer=True)

    def result(self, item: ToolResult, index: int) -> None:
        name = self._call_names.get(item.call_id)
        if name is None:
            raise ModelConfigurationError(
                f"tool result at item {index} has no call before it: {item.call_id!r}"
            )
        # Blank output is sent as "", which the API accepts (probed
        # 2026-11-27); pi saw whitespace draw 400s on generateContent.
        step: Dict[str, Any] = {
            "type": "function_result",
            "call_id": item.call_id,
            "name": name,
            "result": item.output if item.output.strip() else "",
        }
        if not item.success:
            step["is_error"] = True
        self.client(step)


def _encode_context(
    items: Sequence[InteractionItem],
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """The system texts and ``input`` steps of a context's model items."""
    built = _Steps()
    # Last-wins Instructions, as model_items() already arranges; this is
    # defensive for direct encoder calls. Blank instructions send nothing.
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
                content: List[Dict[str, Any]] = []
                for part in parts:
                    if isinstance(part, TextPart):
                        # An empty text beside media adds nothing.
                        if part.text or len(parts) == 1:
                            content.append({"type": "text", "text": part.text})
                    elif isinstance(part, MediaPart):
                        content.append(_image(part.source_uri))
                    else:
                        raise ModelConfigurationError(
                            f"unsupported message content part: {type(part).__name__}"
                        )
                built.client({"type": "user_input", "content": content})
                continue
            if item.role == "assistant":
                # Signatures are on thought steps only, so empty text, which
                # carries nothing, isn't sent.
                if item.content_text:
                    built.model({
                        "type": "model_output",
                        "content": [{"type": "text", "text": item.content_text}],
                    }, answer=bool(item.content_text.strip()))
                continue
            raise ModelConfigurationError(
                f"unsupported message role at item {index}: {item.role!r}"
            )

        if isinstance(item, Reasoning):
            own = _own_thought(item)
            if own is not None:
                signature, summary = own
                step: Dict[str, Any] = {"type": "thought", "signature": signature}
                if summary:
                    step["summary"] = [{"type": "text", "text": text} for text in summary]
                built.model(step)
            continue

        if isinstance(item, ToolCall):
            built.call(item, index)
            continue

        if isinstance(item, ToolResult):
            built.result(item, index)
            continue

        if isinstance(item, (ModelToolCall, ModelToolResult)):
            if item.api == _PROVIDER and item.payload_json is not None:
                # Replay verbatim in step order, including interleaved with
                # function_call steps (probed 2026-11-29). answer=False keeps
                # retried empty samples dropped together with their thoughts.
                built.model(json.loads(item.payload_json))
            continue

        if isinstance(item, OpaqueCompaction):
            raise ModelConfigurationError(f"{_LABEL} cannot encode OpaqueCompaction")

        if isinstance(item, ContextPrefix):
            raise ModelConfigurationError(
                "ContextPrefix must be projected before request encoding"
            )

        raise ModelConfigurationError(
            f"unsupported interaction item at index {index}: {item!r}"
        )

    built.end_sample()
    if not built.steps:
        raise ModelConfigurationError("cannot sample an empty model context")
    return built.system, built.steps


def _encode_tools(tools: Sequence[Any]) -> Optional[List[Dict[str, Any]]]:
    """``tools``: one function declaration per tool, or None without tools.

    ``parameters`` takes JSON Schema; ``additionalProperties: false`` is
    accepted (probed with a synthetic tool).
    """
    declarations: List[Dict[str, Any]] = []
    seen = set()
    for index, tool in enumerate(tools):
        name = getattr(tool, "name", None)
        description = getattr(tool, "description", None)
        parameters = getattr(tool, "parameters", None)
        if not isinstance(name, str) or not name.strip():
            raise ModelConfigurationError(f"tool {index} must have a non-empty name")
        if name in seen:
            raise ModelConfigurationError(f"duplicate tool name: {name!r}")
        seen.add(name)
        if not isinstance(description, str):
            raise ModelConfigurationError(f"tool {name!r} must have a string description")
        if not isinstance(parameters, Mapping):
            raise ModelConfigurationError(f"tool {name!r} parameters must be a mapping")
        declarations.append({
            "type": "function",
            "name": name,
            "description": description,
            "parameters": thaw_json(parameters),
        })
    return declarations or None


def _generation_config(sample_params: Optional[SampleParams]) -> Dict[str, Any]:
    """The typed knobs' ``generation_config`` fields.

    Gemini 4 ignores in-range temperature and top_p (the text generation
    guide); they are sent when set, as on the other adapters.
    """
    config: Dict[str, Any] = {}
    if sample_params is None:
        return config
    if sample_params.max_output_tokens is not None:
        config["max_output_tokens"] = sample_params.max_output_tokens
    if sample_params.temperature is not None:
        config["temperature"] = sample_params.temperature
    if sample_params.top_p is not None:
        config["top_p"] = sample_params.top_p
    if sample_params.stop:
        config["stop_sequences"] = list(sample_params.stop)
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
    does, except that ``generation_config`` merges with the typed fields.

    A per-call ``extra`` map replaces the binding's, even when empty; None
    uses the binding's. Presets put ``thinking_level`` and
    ``thinking_summaries`` in ``generation_config``. An extension may add
    fields there, but not set the typed ones; nor replace any other field
    that the adapter wrote.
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
    extra_config = extensions.pop("generation_config", None)
    if extra_config is not None:
        if not isinstance(extra_config, dict):
            raise ModelConfigurationError(
                "extra_sample_params generation_config must be an object"
            )
        typed = sorted(name for name in extra_config if name in _TYPED_GENERATION_FIELDS)
        if typed:
            raise ModelConfigurationError(
                "extra_sample_params generation_config cannot set typed sample params: "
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


def _list_value(value: Any, field_name: str) -> Sequence[Any]:
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ModelResponseError(f"{field_name} must be a list")
    return value


def _texts(value: Any, field_name: str) -> List[str]:
    """A content list's texts. Other content (images, audio) isn't asked for
    in this phase, and can't be kept, so it is a ModelResponseError."""
    texts: List[str] = []
    for index, block in enumerate(_list_value(value, field_name)):
        if not isinstance(block, Mapping):
            raise ModelResponseError(f"{field_name}[{index}] must be an object")
        if block.get("type") != "text":
            raise ModelResponseError(
                f"unsupported content at {field_name}[{index}]: {quoted(block.get('type'))}"
            )
        text = block.get("text", "")
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise ModelResponseError(f"{field_name}[{index}].text must be a string")
        texts.append(text)
    return texts


def _utf8_byte_to_char_map(text: str) -> Dict[int, int]:
    """Map valid UTF-8 byte boundary offsets in ``text`` to Unicode char indices."""
    offsets: Dict[int, int] = {0: 0}
    byte_pos = 0
    for char_index, char in enumerate(text):
        byte_pos += len(char.encode("utf-8"))
        offsets[byte_pos] = char_index + 1
    return offsets


def _clean_single_line(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or "\r" in stripped or "\n" in stripped:
        return None
    return stripped


def _decode_block_citations(
    block: Mapping,
    block_text: str,
    char_offset: int,
) -> List[ExperimentalCitation]:
    """Decode ``url_citation`` annotations from a text block, converting UTF-8
    byte offsets (NB 20261129: proven on non-ASCII/emoji responses) to Unicode
    character indices. Malformed or non-URL annotations are skipped defensively."""
    raw_annotations = block.get("annotations")
    if not isinstance(raw_annotations, list) or not raw_annotations:
        return []
    byte_map = _utf8_byte_to_char_map(block_text)
    citations: List[ExperimentalCitation] = []
    for annotation in raw_annotations:
        if not isinstance(annotation, Mapping):
            continue
        if annotation.get("type") != "url_citation":
            continue
        raw_start = annotation.get("start_index")
        raw_end = annotation.get("end_index")
        if raw_start is None:
            raw_start = 0
        if (
            isinstance(raw_start, bool)
            or not isinstance(raw_start, int)
            or isinstance(raw_end, bool)
            or not isinstance(raw_end, int)
        ):
            continue
        start_char = byte_map.get(raw_start)
        end_char = byte_map.get(raw_end)
        if start_char is None or end_char is None or end_char < start_char:
            continue
        url = _clean_single_line(annotation.get("url"))
        title = _clean_single_line(annotation.get("title"))
        if url is None and title is None:
            continue
        citations.append(
            ExperimentalCitation(
                start=char_offset + start_char,
                end=char_offset + end_char,
                url=url,
                title=title,
            )
        )
    return citations


def _decode_model_output(
    value: Any,
    field_name: str,
) -> Tuple[str, Tuple[ExperimentalCitation, ...]]:
    blocks = _list_value(value, field_name)
    texts = _texts(blocks, field_name)
    citations: List[ExperimentalCitation] = []
    char_offset = 0
    for block, block_text in zip(blocks, texts):
        citations.extend(_decode_block_citations(block, block_text, char_offset))
        char_offset += len(block_text)
    return "".join(texts), tuple(citations)


def _decode_call(step: Mapping, index: int, call_ids: Set[str]) -> ToolCall:
    """A ``function_call`` step's call, with the model's argument order."""
    name = step.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ModelResponseError(f"steps[{index}] function_call has no name")
    arguments = step.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise ModelResponseError(f"steps[{index}].arguments must be an object")
    try:
        # Not sorted, as Messages does: a replayed call stays as close as it
        # can to the original.
        arguments_json = json.dumps(dict(arguments), ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ModelResponseError(
            f"steps[{index}].arguments are not JSON-compatible"
        ) from exc
    call_id = step.get("id")
    if not isinstance(call_id, str) or not call_id.strip() or call_id in call_ids:
        # TODO 20261127: never seen. A made-up ID goes back to the API in
        # the call and its result; whether it accepts one is unprobed.
        call_id = _MADE_UP_CALL_ID_PREFIX + uuid.uuid4().hex
    call_ids.add(call_id)
    return ToolCall(name=name, call_id=call_id, arguments_json=arguments_json)


def _canonical_step_json(step: Mapping, index: int) -> str:
    try:
        return json.dumps(
            dict(step),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ModelResponseError(f"steps[{index}] is not JSON-compatible") from exc


def _decode_google_search_call(
    step: Mapping,
    index: int,
    model_call_ids: Set[str],
    unresolved_model_calls: List[Tuple[Optional[str], str]],
) -> ModelToolCall:
    arguments = step.get("arguments")
    arguments_json: Optional[str] = None
    if arguments is not None:
        if not isinstance(arguments, Mapping):
            raise ModelResponseError(f"steps[{index}].arguments must be an object")
        try:
            arguments_json = json.dumps(
                dict(arguments),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ModelResponseError(
                f"steps[{index}].arguments are not JSON-compatible"
            ) from exc
    raw_id = step.get("id")
    valid_raw_id = (
        raw_id
        if isinstance(raw_id, str)
        and raw_id.strip()
        and "\r" not in raw_id
        and "\n" not in raw_id
        else None
    )
    if valid_raw_id is None or valid_raw_id in model_call_ids:
        call_id = _MADE_UP_MODEL_CALL_ID_PREFIX + uuid.uuid4().hex
    else:
        call_id = valid_raw_id
    model_call_ids.add(call_id)
    unresolved_model_calls.append((valid_raw_id, call_id))
    return ModelToolCall(
        name="google_search",
        call_id=call_id,
        arguments_json=arguments_json,
        api=_PROVIDER,
        payload_json=_canonical_step_json(step, index),
    )


def _decode_google_search_result(
    step: Mapping,
    index: int,
    unresolved_model_calls: List[Tuple[Optional[str], str]],
) -> ModelToolResult:
    _list_value(step.get("result"), f"steps[{index}].result")
    is_error = step.get("is_error", False)
    if is_error is None:
        is_error = False
    if not isinstance(is_error, bool):
        raise ModelResponseError(f"steps[{index}].is_error must be a boolean")
    raw_call_id = step.get("call_id")
    match_index: Optional[int] = None
    if isinstance(raw_call_id, str) and raw_call_id.strip():
        for pos, (raw_id, resolved_id) in enumerate(unresolved_model_calls):
            if raw_id == raw_call_id or resolved_id == raw_call_id:
                match_index = pos
                break
    if match_index is None:
        for pos, (raw_id, _resolved_id) in enumerate(unresolved_model_calls):
            if raw_id is None:
                match_index = pos
                break
    if match_index is None:
        raise ModelResponseError(
            f"steps[{index}] google_search_result has no matching call"
        )
    _, resolved_call_id = unresolved_model_calls.pop(match_index)
    return ModelToolResult(
        call_id=resolved_call_id,
        output=None,
        success=not is_error,
        name="google_search",
        api=_PROVIDER,
        payload_json=_canonical_step_json(step, index),
    )


def _decode_steps(
    steps: Sequence[Any],
    known_call_ids: AbstractSet[str],
    known_model_call_ids: AbstractSet[str] = frozenset(),
) -> List[InteractionItem]:
    items: List[InteractionItem] = []
    call_ids: Set[str] = set(known_call_ids)
    model_call_ids: Set[str] = set(known_model_call_ids)
    unresolved_model_calls: List[Tuple[Optional[str], str]] = []
    for index, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise ModelResponseError(f"steps[{index}] must be an object")
        kind = step.get("type")
        if kind == "thought":
            signature = step.get("signature")
            if signature is not None and not isinstance(signature, str):
                raise ModelResponseError(f"steps[{index}] thought signature must be a string")
            summary = _texts(step.get("summary"), f"steps[{index}].summary")
            # NB 20261129: before a google_search_call, Gemini emits a thought
            # step with signature="" (moving the signature onto google_search_call).
            # Allow empty/absent signature when explicitly "" or carrying a summary.
            if signature is None and not summary:
                raise ModelResponseError(f"steps[{index}] thought has no signature")
            items.append(Reasoning(
                content="",
                summary=tuple(summary),
                encrypted_content=THOUGHT_ENVELOPE + signature if signature else None,
            ))
        elif kind == "function_call":
            items.append(_decode_call(step, index, call_ids))
        elif kind == "google_search_call":
            items.append(
                _decode_google_search_call(step, index, model_call_ids, unresolved_model_calls)
            )
        elif kind == "google_search_result":
            items.append(
                _decode_google_search_result(step, index, unresolved_model_calls)
            )
        elif kind == "model_output":
            text, citations = _decode_model_output(step.get("content"), f"steps[{index}].content")
            items.append(Message(role="assistant", content=text, experimental_citations=citations))
        else:
            # Server tools' steps, among others: no request asks for them.
            raise ModelResponseError(f"unsupported Gemini step at steps[{index}]: {quoted(kind)}")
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
    """``usage``: thoughts are output, which total_output_tokens leaves out
    (total_tokens is input, output, and thoughts); cached tokens are part of
    the input; implicit caching reports them unasked."""
    if not isinstance(value, Mapping):
        return TokenUsage()
    input_tokens = (
        _nonnegative_int(value.get("total_input_tokens"))
        + _nonnegative_int(value.get("total_tool_use_tokens"))
    )
    output_tokens = (
        _nonnegative_int(value.get("total_output_tokens"))
        + _nonnegative_int(value.get("total_thought_tokens"))
    )
    total_tokens = _nonnegative_int(value.get("total_tokens"))
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens or input_tokens + output_tokens,
        cached_input_tokens=min(input_tokens, _nonnegative_int(value.get("total_cached_tokens"))),
    )


def _failed(payload: Mapping) -> ModelResponseError:
    """The error for an interaction whose status is ``failed``.

    TODO 20261127: unprobed. The API reports a block on a foreground request
    as HTTP 400 (the safety settings guide); ``failed`` with ``errors`` is
    documented for background requests, which this adapter never makes.
    """
    codes: List[str] = []
    for error in _list_value(payload.get("errors"), "errors"):
        code = error.get("code") if isinstance(error, Mapping) else None
        # The reference describes code as a URI; keep its last segment.
        if isinstance(code, str) and code.strip():
            codes.append(code.strip().rstrip("/").rsplit("/", 1)[-1][:64])
    blocked = [code for code in codes if code in REFUSAL_ERROR_CODES]
    if blocked:
        return ModelRefusal({"type": "blocked", "category": blocked[0]})
    return ModelResponseError(
        f"{_LABEL} interaction failed" + (f" ({', '.join(codes)})" if codes else "")
    )


def _decode_response(
    payload: Any,
    known_call_ids: AbstractSet[str] = frozenset(),
    known_model_call_ids: AbstractSet[str] = frozenset(),
) -> ModelSample:
    if not isinstance(payload, Mapping):
        raise ModelResponseError(f"{_LABEL} response must be an object")
    status = payload.get("status")
    if status == "failed":
        raise _failed(payload)
    # NB 20261127: the API reference marks steps required, but an incomplete
    # interaction (max_output_tokens reached while thinking) came without
    # them. Missing steps are none.
    items = _decode_steps(
        _list_value(payload.get("steps"), "steps"),
        known_call_ids,
        known_model_call_ids,
    )
    calls = any(isinstance(item, ToolCall) for item in items)

    if status == "completed":
        stop_reason = "tool_use" if calls else "end_turn"
    elif status == "requires_action":
        if not calls:
            raise ModelResponseError(f"{_LABEL} requires action, but sent no function call")
        stop_reason = "tool_use"
    elif status == "incomplete":
        if calls:
            # Not a tool batch: a cut-off batch never runs.
            raise ModelResponseError(f"{_LABEL} reached its output limit after function calls")
        # A continuation_token, if any, is for long decode, never asked for.
        stop_reason = "max_tokens"
    elif status is None:
        raise ModelResponseError(f"{_LABEL} response has no status")
    else:
        # in_progress (background), requires_continuation (long decode),
        # cancelled, and statuses newer than this adapter.
        # TODO 20261127: a non-streaming request produces at most 32,768
        # tokens on Carbon and Argon (the thinking guide), half the default
        # cap; what a longer answer returns, perhaps requires_continuation,
        # is unprobed.
        raise ModelResponseError(f"{_LABEL} response has an unsupported status: {quoted(status)}")

    if not items:
        # The turn loop retries an empty answer.
        items = [Message(role="assistant", content="")]
    return ModelSample(
        items=tuple(items),
        stop_reason=stop_reason,
        usage=_decode_usage(payload.get("usage")),
    )


def _response_id(payload: Any) -> Optional[str]:
    """The interaction's ID. NB 20261127: the API reference marks id
    required, but an interaction that isn't stored has none."""
    value = payload.get("id") if isinstance(payload, Mapping) else None
    if (isinstance(value, str) and value.strip() and len(value) <= 256
            and "\r" not in value and "\n" not in value):
        return value
    return None


class GeminiInteractionsModel:
    """A Gemini model on the Interactions API: one stateless interaction per sample.

    ``retire`` and ``close`` cancel the request in flight (``RequestGate``).
    Compaction is the host's: the API has no provider compaction.
    """

    auto_compaction_owner = "host"

    def __init__(
        self,
        endpoint: GeminiInteractionsEndpoint,
        *,
        opener: Optional[Callable[..., Any]] = None,
        auth_opener: Optional[Callable[..., Any]] = None,
        retry_sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        if not isinstance(endpoint, GeminiInteractionsEndpoint):
            raise TypeError("endpoint must be GeminiInteractionsEndpoint")
        if auth_opener is not None and not callable(auth_opener):
            raise TypeError("auth_opener must be callable or None")
        if retry_sleep is not None and not callable(retry_sleep):
            raise TypeError("retry_sleep must be callable or None")
        credential_source: Optional[GeminiFileCredentialSource] = None
        if endpoint.binding.endpoint.auth == "gemini-oauth-login":
            from .gemini_oauth_login import GeminiFileCredentialSource
            from .gemini_oauth_login import client_from_environment as gemini_client_from_environment
            from .gemini_oauth_login import resolve_auth_file as resolve_gemini_auth_file

            # Validate OAuth client env vars before loading credentials so an unconfigured
            # or invalid client fails immediately with ModelConfigurationError.
            try:
                gemini_client_from_environment(require_client_id=True)
            except OAuthConfigError as exc:
                raise ModelConfigurationError(str(exc)) from None
            auth_file = resolve_gemini_auth_file(
                auth_file=endpoint.binding.endpoint.auth_file,
            ).resolve()
            if endpoint.binding.endpoint.auth_file is None:
                endpoint = replace(
                    endpoint,
                    binding=replace(
                        endpoint.binding,
                        endpoint=replace(endpoint.binding.endpoint, auth_file=str(auth_file)),
                    ),
                )
            credential_source = GeminiFileCredentialSource(auth_file)
            # Eager load so missing credentials raise GeminiAuthUnavailable (LoginUnavailable).
            credential_source.load()
        self.endpoint = endpoint
        self.binding = endpoint.binding
        self._opener = opener or cancellable_urlopen
        self._auth_opener = auth_opener
        self._credential_source = credential_source
        self._refreshed_token: Optional[str] = None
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
        """Known output ceiling, or None; does not change max_output_tokens."""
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
        system, steps = _encode_context(context.model_items())
        payload: Dict[str, Any] = {"model": self.endpoint.model, "store": False}
        if system:
            payload["system_instruction"] = "\n\n".join(system)
        declarations = _encode_tools(tools)
        use_model_tools = bool(self.endpoint.model_tools) and (
            sample_params is None or sample_params.enable_model_tools is not False
        )
        if use_model_tools:
            declarations = list(declarations or ())
            declarations.extend(tool.request_tool() for tool in self.endpoint.model_tools)
        if declarations:
            # Sent with every request: the API keeps no tools between them.
            payload["tools"] = declarations
        generation_config = _generation_config(
            _with_sample_param_defaults(self.binding, sample_params),
        )
        payload["input"] = steps
        _apply_extensions(payload, generation_config, self.binding, sample_params)
        if "safety_settings" not in payload:
            payload["safety_settings"] = [dict(setting) for setting in _SAFETY_SETTINGS]
        if generation_config:
            payload["generation_config"] = generation_config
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
        known_model_call_ids: AbstractSet[str] = frozenset(),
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
            return _decode_response(decoded, known_call_ids, known_model_call_ids)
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
        info: GoogleError,
        attempts: int,
        recovery: List[str],
        headers: Any,
    ) -> ModelError:
        return http_failure(
            status,
            detail,
            info,
            label=_LABEL,
            provider=_PROVIDER,
            model=self.endpoint.model,
            auth_source=self.endpoint.auth_source,
            attempt_count=attempts,
            recovery=tuple(recovery),
            headers=headers,
        )

    def _transport_failure(
        self,
        *,
        timeout: bool,
        attempts: int,
        recovery: List[str],
        timeout_seconds: Optional[float] = None,
    ) -> ModelTransportError:
        return transport_failure(
            timeout=timeout,
            label=_LABEL,
            provider=_PROVIDER,
            model=self.endpoint.model,
            attempt_count=attempts,
            recovery=tuple(recovery),
            timeout_seconds=timeout_seconds,
        )

    def _load_oauth_credentials(self, attempts: int, recovery: List[str]) -> GeminiCredentials:
        assert self._credential_source is not None
        from .gemini_oauth_login import GeminiAuthUnavailable

        try:
            return self._credential_source.load()
        except GeminiAuthUnavailable as exc:
            message = "Gemini OAuth credentials could not be loaded; use /login."
            raise ModelAuthenticationError(
                message,
                failure=ModelFailure(
                    category="authentication",
                    message=message,
                    provider=_PROVIDER,
                    model=self.endpoint.model,
                    auth_source="login",
                    attempt_count=max(1, attempts),
                    recovery=tuple(recovery),
                ),
            ) from exc

    def _refresh_oauth_credentials(
        self,
        credentials: GeminiCredentials,
        *,
        timeout_seconds: float,
        attempts: int,
        recovery: List[str],
    ) -> GeminiCredentials:
        assert self._credential_source is not None
        from .gemini_oauth_login import GeminiAuthUnavailable
        from .gemini_oauth_login import GeminiRefreshAuthError

        try:
            refreshed = self._credential_source.refresh(
                credentials,
                timeout_seconds=timeout_seconds,
                opener=self._auth_opener,
            )
        except OAuthConfigError as exc:
            raise ModelConfigurationError(
                str(exc),
                failure=ModelFailure(
                    category="configuration",
                    message=str(exc),
                    provider=_PROVIDER,
                    model=self.endpoint.model,
                    attempt_count=max(1, attempts),
                    recovery=tuple(recovery),
                ),
            ) from None
        except (GeminiRefreshAuthError, GeminiAuthUnavailable) as exc:
            raise ModelAuthenticationError(
                str(exc),
                failure=ModelFailure(
                    category="authentication",
                    message=str(exc),
                    provider=_PROVIDER,
                    model=self.endpoint.model,
                    auth_source="login",
                    attempt_count=max(1, attempts),
                    recovery=tuple(recovery),
                ),
            ) from None
        except AccountServiceError as exc:
            raise ModelTransportError(
                str(exc),
                failure=ModelFailure(
                    category="request_transport",
                    message=str(exc),
                    provider=_PROVIDER,
                    model=self.endpoint.model,
                    auth_source="login",
                    attempt_count=max(1, attempts),
                    recovery=tuple(recovery),
                ),
                retry_state=RetryState.ELIGIBLE,
            ) from None
        self._refreshed_token = refreshed.access_token
        return refreshed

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
        model_items = context.model_items()
        known_call_ids = frozenset(
            item.call_id for item in model_items if isinstance(item, ToolCall)
        )
        known_model_call_ids = frozenset(
            item.call_id for item in model_items if isinstance(item, ModelToolCall)
        )
        try:
            request_data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ModelConfigurationError(f"{_LABEL} request is not JSON-serializable") from exc
        base_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": user_agent_for(self.binding.endpoint),
        }
        if self.endpoint.api_key is not None:
            # In a header, never in ?key=: URLs reach more logs than headers.
            # No Api-Revision: the API has ignored it since 2026-06-08 (the
            # May 2026 breaking changes guide), though its examples send it.
            base_headers["x-goog-api-key"] = self.endpoint.api_key
        url = self.endpoint.url
        timeout_seconds = _request_timeout_seconds(self.endpoint, sample_params)
        # The transient failures this call retries itself (none for the turn
        # loop's samples, which it retries instead).
        max_retries = _transient_retries(sample_params)
        attempts = 0
        retries = 0
        recovery: List[str] = []
        oauth_creds: Optional[GeminiCredentials] = None
        oauth_401_recovered = False
        if self._credential_source is not None:
            oauth_creds = self._load_oauth_credentials(attempts, recovery)
            if oauth_creds.is_expiring():
                call.check()
                with uncancellable():
                    oauth_creds = self._refresh_oauth_credentials(
                        oauth_creds,
                        timeout_seconds=timeout_seconds,
                        attempts=attempts,
                        recovery=recovery,
                    )
                recovery.append("oauth_refresh")
        while True:
            call.check()
            attempts += 1
            headers = dict(base_headers)
            if oauth_creds is not None:
                headers["Authorization"] = f"Bearer {oauth_creds.access_token}"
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
                    body = read_http_error_body(exc)
                    # Without a body, the status line's text, which can be long.
                    detail = (body or str(exc))[:MAX_ERROR_DETAIL_CHARS]
                    status = exc.code
                    response_headers = exc.headers
                    exc.close()
                    info = google_error(body)
                    if status == 401 and oauth_creds is not None and not oauth_401_recovered:
                        oauth_401_recovered = True
                        reloaded = self._load_oauth_credentials(attempts, recovery)
                        if reloaded.access_token != oauth_creds.access_token:
                            oauth_creds = reloaded
                            recovery.append("credential_reload")
                            continue
                        if self._refreshed_token != oauth_creds.access_token:
                            call.check()
                            with uncancellable():
                                oauth_creds = self._refresh_oauth_credentials(
                                    oauth_creds,
                                    timeout_seconds=timeout_seconds,
                                    attempts=attempts,
                                    recovery=recovery,
                                )
                            recovery.append("oauth_refresh")
                            continue
                    if retries_status(
                        status,
                        detail,
                        retries,
                        max_retries,
                        info=info,
                        auth_source=self.endpoint.auth_source,
                    ):
                        retries += 1
                        recovery.append(f"http_{status}_retry")
                        call.wait(retry_delay(retries, response_headers, info),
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
                    body = bytes(raw[:MAX_ERROR_BODY_BYTES]).decode("utf-8", errors="replace")
                    detail = body[:MAX_ERROR_DETAIL_CHARS]
                    info = google_error(body)
                    if status == 401 and oauth_creds is not None and not oauth_401_recovered:
                        oauth_401_recovered = True
                        close_response(response)
                        response = None
                        reloaded = self._load_oauth_credentials(attempts, recovery)
                        if reloaded.access_token != oauth_creds.access_token:
                            oauth_creds = reloaded
                            recovery.append("credential_reload")
                            continue
                        if self._refreshed_token != oauth_creds.access_token:
                            call.check()
                            with uncancellable():
                                oauth_creds = self._refresh_oauth_credentials(
                                    oauth_creds,
                                    timeout_seconds=timeout_seconds,
                                    attempts=attempts,
                                    recovery=recovery,
                                )
                            recovery.append("oauth_refresh")
                            continue
                    if retries_status(
                        status,
                        detail,
                        retries,
                        max_retries,
                        info=info,
                        auth_source=self.endpoint.auth_source,
                    ):
                        retries += 1
                        recovery.append(f"http_{status}_retry")
                        close_response(response)
                        response = None
                        call.wait(retry_delay(retries, response_headers, info),
                                  self._retry_sleep)
                        continue
                    raise self._failure(status, detail, info, attempts, recovery,
                                        response_headers)
                try:
                    sample = self._decode(
                        raw,
                        attempts,
                        tuple(recovery),
                        known_call_ids,
                        known_model_call_ids,
                    )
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
                    close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise self._transport_failure(
                    timeout=timeout, attempts=attempts, recovery=recovery,
                    timeout_seconds=timeout_seconds,
                ) from exc
            except (TimeoutError, socket.timeout) as exc:
                if retries < max_retries:
                    retries += 1
                    recovery.append("request_timeout_retry")
                    close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise self._transport_failure(
                    timeout=True, attempts=attempts, recovery=recovery,
                    timeout_seconds=timeout_seconds,
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                if retries < max_retries:
                    retries += 1
                    recovery.append("connection_retry")
                    close_response(response)
                    response = None
                    call.wait(retry_delay_seconds(retries), self._retry_sleep, cause=exc)
                    continue
                raise self._transport_failure(
                    timeout=False, attempts=attempts, recovery=recovery,
                ) from exc
            finally:
                close_response(response)


__all__ = [
    "GOOGLE_SEARCH_TYPES",
    "GeminiGoogleSearch",
    "GeminiInteractionsEndpoint",
    "GeminiInteractionsModel",
    "THOUGHT_ENVELOPE",
]
