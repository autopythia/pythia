"""Cross-API prefix_caching policy, explicit Init -> prompt_cache_key, and legacy prompt_caching aliases."""

from __future__ import annotations

from dataclasses import replace
import json
import unittest

from pythia.interaction import (
    BUILTIN_MODEL_CATALOG,
    ChatCompletionsEndpoint,
    ChatCompletionsModel,
    CodexResponsesModel,
    Init,
    Instructions,
    InteractionConfigSnapshot,
    InteractionContext,
    Message,
    MessagesEndpoint,
    MessagesPrefixCaching,
    MessagesPromptCaching,
    ModelConfigurationError,
    ResponsesModel,
    SampleParams,
    parse_model_catalog,
)
from pythia.interaction.model_catalog import EndpointSpec
from pythia_test.interaction_helpers import responses_json_answer
from pythia_test.test_responses import (
    _FakeSSEResponse,
    _ScriptedOpener,
    _completed_event,
    _message_event,
    _request_headers,
    _request_payload,
)


class _FakeJSONResponse:
    def __init__(self, payload, *, status=200, headers=None):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self, _n=-1):
        return self._raw

    def close(self):
        pass


def _ok_sse(text: str = "done") -> _FakeSSEResponse:
    return _FakeSSEResponse(_message_event(0, text), _completed_event())


def _ok_json(text: str = "done") -> _FakeJSONResponse:
    return _FakeJSONResponse(responses_json_answer(text))


class ResponsesPrefixCachingTests(unittest.TestCase):
    def _binding(self, *, prefix_caching=None):
        return BUILTIN_MODEL_CATALOG.bind(
            "responses",
            "gpt-4o-2024-11-20",
            endpoint_url="https://api.example.test/v1/responses",
            endpoint_auth="none",
            endpoint_prefix_caching=prefix_caching,
        )

    def test_explicit_init_sends_prompt_cache_key_without_codex_state(self):
        opener = _ScriptedOpener(_ok_json(), _ok_json())
        model = ResponsesModel(binding=self._binding(), opener=opener)

        with_init = InteractionContext((
            Init(prefix_id="batch-prefix-1"),
            Instructions("Be concise."),
            Message("user", "hello"),
        ))
        without_init = InteractionContext((
            Instructions("Be concise."),
            Message("user", "hello"),
        ))

        s1 = model.sample(with_init)
        s2 = model.sample(without_init)

        p1 = _request_payload(opener, 0)
        p2 = _request_payload(opener, 1)
        self.assertEqual(p1["prompt_cache_key"], "batch-prefix-1")
        self.assertNotIn("prompt_cache_key", p2)

        # Still zero Codex headers or continuity fields on public Responses.
        self.assertEqual(
            set(_request_headers(opener, 0)),
            {"accept", "content-type", "user-agent"},
        )
        for sample in (s1, s2):
            self.assertIsNone(sample.provider_session_id)
            self.assertIsNone(sample.provider_turn_id)
            self.assertIsNone(sample.provider_turn_state)

    def test_prefix_caching_none_disables_prompt_cache_key_with_precedence(self):
        context = InteractionContext((Init("shared-prefix"), Message("user", "hello")))

        # Endpoint disabled omits prompt_cache_key even with explicit Init.
        opener = _ScriptedOpener(_ok_json(), _ok_json())
        disabled = ResponsesModel(binding=self._binding(prefix_caching="none"), opener=opener)
        disabled.sample(context)
        # Per-call "auto" overrides endpoint "none".
        disabled.sample(context, sample_params=SampleParams(prefix_caching="auto"))
        self.assertNotIn("prompt_cache_key", _request_payload(opener, 0))
        self.assertEqual(_request_payload(opener, 1)["prompt_cache_key"], "shared-prefix")

        # Per-call "none" overrides default "auto".
        opener2 = _ScriptedOpener(_ok_json())
        enabled = ResponsesModel(binding=self._binding(), opener=opener2)
        enabled.sample(context, sample_params=SampleParams(prefix_caching="none"))
        self.assertNotIn("prompt_cache_key", _request_payload(opener2, 0))

    def test_messages_ttl_rejected_on_responses(self):
        model = ResponsesModel(binding=self._binding(), opener=_ScriptedOpener())
        context = InteractionContext((Init("k"), Message("user", "hello")))
        with self.assertRaisesRegex(ModelConfigurationError, "auto or none"):
            model.sample(context, sample_params=SampleParams(prefix_caching="5m"))


class CodexPrefixCachingTests(unittest.TestCase):
    def test_prefix_caching_none_omits_prompt_cache_key_but_keeps_codex_headers(self):
        binding = BUILTIN_MODEL_CATALOG.bind(
            "codex",
            "codex-gpt-6-luna",
            endpoint_url="https://api.example.test/backend-api/codex/responses",
            endpoint_auth="none",
        )
        opener = _ScriptedOpener(_ok_sse(), _ok_sse())
        model = CodexResponsesModel(binding=binding, opener=opener)
        context = InteractionContext((Init("codex-prefix"), Message("user", "hello")))

        model.sample(context)
        model.sample(context, sample_params=SampleParams(prefix_caching="none"))

        self.assertEqual(_request_payload(opener, 0)["prompt_cache_key"], "codex-prefix")
        self.assertNotIn("prompt_cache_key", _request_payload(opener, 1))
        self.assertEqual(_request_headers(opener, 1)["session_id"], "codex-prefix")


class ChatCompletionsPrefixCachingTests(unittest.TestCase):
    def test_default_off_opt_in_auto_with_explicit_init(self):
        with_init = InteractionContext((Init("cc-prefix"), Message("user", "hello")))
        without_init = InteractionContext((Message("user", "hello"),))

        default_binding = BUILTIN_MODEL_CATALOG.bind(
            "chat-completions",
            "gpt-4o-2024-11-20",
            endpoint_url="http://127.0.0.1:8000/v1/chat/completions",
            endpoint_auth="none",
        )
        default_model = ChatCompletionsModel(ChatCompletionsEndpoint(binding=default_binding))
        # Default is "none" so local servers never receive unknown fields.
        self.assertNotIn(
            "prompt_cache_key",
            default_model._build_request_payload(with_init, (), None),
        )
        # Per-call opt-in sends explicit Init.prefix_id, and still omits without Init.
        self.assertEqual(
            default_model._build_request_payload(
                with_init, (), SampleParams(prefix_caching="auto"),
            )["prompt_cache_key"],
            "cc-prefix",
        )
        self.assertNotIn(
            "prompt_cache_key",
            default_model._build_request_payload(
                without_init, (), SampleParams(prefix_caching="auto"),
            ),
        )
        # Endpoint opt-in works too and can be disabled per call.
        auto_binding = BUILTIN_MODEL_CATALOG.bind(
            "chat-completions",
            "gpt-4o-2024-11-20",
            endpoint_url="https://api.example.test/v1/chat/completions",
            endpoint_auth="none",
            endpoint_prefix_caching="auto",
        )
        auto_model = ChatCompletionsModel(ChatCompletionsEndpoint(binding=auto_binding))
        self.assertEqual(
            auto_model._build_request_payload(with_init, (), None)["prompt_cache_key"],
            "cc-prefix",
        )
        self.assertNotIn(
            "prompt_cache_key",
            auto_model._build_request_payload(
                with_init, (), SampleParams(prefix_caching="none"),
            ),
        )
        with self.assertRaisesRegex(ModelConfigurationError, "auto or none"):
            auto_model._build_request_payload(
                with_init, (), SampleParams(prefix_caching="5m"),
            )


class PromptCachingBackwardCompatAliasTests(unittest.TestCase):
    def test_python_and_catalog_aliases_warn_and_map_to_prefix_caching(self):
        self.assertIs(MessagesPromptCaching, MessagesPrefixCaching)

        with self.assertWarnsRegex(FutureWarning, "EndpointSpec.prompt_caching"):
            ep = EndpointSpec("messages", "http://127.0.0.1:9/v1/messages", prompt_caching="1h")
        self.assertEqual(ep.prefix_caching, "1h")
        self.assertEqual(ep.prompt_caching, "1h")

        with self.assertWarnsRegex(FutureWarning, "endpoint_prompt_caching"):
            binding = BUILTIN_MODEL_CATALOG.bind(
                "messages", "claude-sonnet-5.5", endpoint_prompt_caching="none",
            )
        self.assertEqual(binding.endpoint.prefix_caching, "none")
        self.assertEqual(binding.endpoint.prompt_caching, "none")

        with self.assertWarnsRegex(FutureWarning, "SampleParams.prompt_caching"):
            params = SampleParams(prompt_caching="none")
        self.assertEqual(params.prefix_caching, "none")
        self.assertEqual(params.prompt_caching, "none")

        msg_binding = BUILTIN_MODEL_CATALOG.bind(
            "messages",
            "fixture",
            endpoint_url="http://127.0.0.1:9/v1/messages",
            endpoint_auth="none",
        )
        with self.assertWarnsRegex(FutureWarning, "MessagesEndpoint.prompt_caching"):
            msg_ep = MessagesEndpoint(
                binding=msg_binding,
                max_output_tokens=100,
                prompt_caching=MessagesPromptCaching(ttl="1h"),
            )
        self.assertEqual(msg_ep.prefix_caching, MessagesPrefixCaching(ttl="1h"))
        self.assertEqual(msg_ep.prompt_caching, MessagesPrefixCaching(ttl="1h"))
        with self.assertWarnsRegex(FutureWarning, "MessagesEndpoint.prompt_caching"):
            cleared = replace(msg_ep, prompt_caching=None)
        self.assertIsNone(cleared.prefix_caching)

        with self.assertWarnsRegex(FutureWarning, "InteractionConfigSnapshot.endpoint_prompt_caching"):
            snap = InteractionConfigSnapshot(endpoint_prompt_caching="none")
        self.assertEqual(snap.endpoint_prefix_caching, "none")
        self.assertEqual(snap.endpoint_prompt_caching, "none")

        with self.assertWarnsRegex(FutureWarning, "deprecated endpoint.prompt_caching"):
            cat = parse_model_catalog(
                "[catalog]\nversion = 4\n[model.legacy]\n"
                "endpoint.api = messages\nendpoint.url = http://127.0.0.1:9/v1/messages\n"
                "endpoint.model = fixture\nendpoint.auth = none\n"
                "endpoint.prompt_caching = 1h\nlimits.max_output_tokens = 100\n"
            )
        self.assertEqual(cat.bind("messages", "legacy").endpoint.prefix_caching, "1h")

        with self.assertRaisesRegex(ValueError, "set only the new name"):
            parse_model_catalog(
                "[catalog]\nversion = 4\n[model.both]\n"
                "endpoint.api = messages\nendpoint.url = http://127.0.0.1:9/v1/messages\n"
                "endpoint.model = fixture\nendpoint.auth = none\n"
                "endpoint.prompt_caching = 1h\nendpoint.prefix_caching = 5m\n"
                "limits.max_output_tokens = 100\n"
            )


if __name__ == "__main__":
    unittest.main()
