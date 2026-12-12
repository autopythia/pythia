"""ResponsesModel: the public Responses API route, never Codex auth (offline)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from pythia.interaction import (
    BUILTIN_MODEL_CATALOG, CodexResponsesModel, CompactionError, ConfigError,
    ContextPrefix, Init, InteractionConfig, InteractionConfigSnapshot,
    InteractionContext, Instructions, Message, ModelAuthenticationError,
    ModelConfigurationError, ModelSampleBoundary, PiCompactor, ResponsesModel,
    ResponsesOpaqueCompactor, ToolSpec, TurnSummary, UserInteractionBoundary,
    create_default_compactor, parse_model_catalog,
)
from pythia.interaction import responses
from pythia_test.interaction_helpers import responses_endpoint, responses_json_answer
from pythia_test.test_responses import (
    _FakeSSEResponse, _ScriptedOpener, _completed_event, _http_error,
    _message_event, _request_headers, _request_payload,
)


CATALOG = parse_model_catalog('''[catalog]
version = 4
[model.public-test]
endpoint.api = responses
endpoint.url = https://api.example.test/v1/responses
endpoint.model = public-wire
endpoint.auth = env:PUBLIC_TEST_KEY
limits.auto_compaction_context_tokens = 90000
limits.max_context_tokens = 128000
extra_sample_params.truncation = "auto"
''')
TOOL_FIELDS = {"tools", "tool_choice", "parallel_tool_calls"}


class _FakeJSONResponse:
    def __init__(self, payload, *, status=200, headers=None):
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self, _n=-1):
        return self._raw

    def close(self):
        pass


def _ok(text="done"):
    return _FakeJSONResponse(responses_json_answer(text))


def _ok_sse(text="done"):
    return _FakeSSEResponse(_message_event(0, text), _completed_event())


def _context():
    return InteractionContext((Instructions("Be brief."), Message("user", "hello")))


def _anonymous_binding():
    return BUILTIN_MODEL_CATALOG.bind(
        "responses", "local-wire",
        endpoint_url="http://127.0.0.1:9/v1/responses", endpoint_auth="none",
    )


class ResponsesModelConstructionTests(unittest.TestCase):
    def test_environment_supplied_and_anonymous_auth(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "env-key-1"}):
            opener = _ScriptedOpener(_ok(), _ok())
            model = ResponsesModel(
                binding=BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test"), opener=opener,
            )
            self.assertEqual(model.binding.endpoint.auth, "env:OPENAI_API_KEY")
            model.sample(_context())
            os.environ["OPENAI_API_KEY"] = "env-key-2"  # Reread before each sample.
            model.sample(_context())
        self.assertEqual(opener.calls[0][0].full_url, "https://api.openai.com/v1/responses")
        self.assertEqual(
            [_request_headers(opener, index)["authorization"] for index in (0, 1)],
            ["Bearer env-key-1", "Bearer env-key-2"],
        )

        supplied = BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test", endpoint_auth="supplied")
        opener = _ScriptedOpener(_ok())
        ResponsesModel(binding=supplied, api_key=" literal-key ", opener=opener).sample(_context())
        self.assertEqual(_request_headers(opener)["authorization"], "Bearer literal-key")

        opener = _ScriptedOpener(_ok())
        model = ResponsesModel(binding=_anonymous_binding(), opener=opener)
        self.assertIsNone(model.endpoint.bearer_token)
        model.sample(_context())
        self.assertNotIn("authorization", _request_headers(opener))
        self.assertEqual(opener.calls[0][0].full_url, "http://127.0.0.1:9/v1/responses")

        with mock.patch.dict(os.environ, {}, clear=True), \
                self.assertRaisesRegex(ModelConfigurationError, "OPENAI_API_KEY"):
            ResponsesModel(binding=BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test"))

    def test_endpoint_construction_uses_the_endpoint_credential(self):
        endpoint = responses_endpoint(
            api_url="https://api.example.test/v1", model="wire", bearer_token="endpoint-key",
        )
        opener = _ScriptedOpener(_ok())
        model = ResponsesModel(endpoint, opener=opener)
        self.assertIs(model.endpoint, endpoint)
        model.sample(_context())
        self.assertEqual(_request_headers(opener)["authorization"], "Bearer endpoint-key")

    def test_codex_routes_conflicting_options_and_bad_keys_are_rejected(self):
        generic = responses_endpoint(api_url="https://x.test/v1", model="m", bearer_token="k")
        codex = responses_endpoint(
            api_url="https://x.test/v1", model="m", bearer_token="k", api_provider="codex",
        )
        environment = BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test")
        supplied = BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test", endpoint_auth="supplied")
        codex_binding = BUILTIN_MODEL_CATALOG.bind(
            "codex", "codex-gpt-6.1-sol", endpoint_auth="none",
        )
        for kwargs, error, pattern in (
            ({"binding": codex_binding}, ModelConfigurationError, "requires a responses binding"),
            ({"endpoint": codex}, ModelConfigurationError, "requires a responses endpoint"),
            ({"endpoint": generic, "api_key": "k"}, ModelConfigurationError, "options: api_key$"),
            ({"endpoint": generic, "binding": environment, "request_timeout_seconds": 5},
             ModelConfigurationError, "options: binding, request_timeout_seconds$"),
            ({"endpoint": object()}, TypeError, "endpoint must be StreamingResponsesEndpoint"),
            ({}, TypeError, "binding must be ModelBinding"),
            ({"binding": environment, "api_key": "k"}, ModelConfigurationError,
             "api_key requires endpoint auth 'supplied'"),
            ({"binding": supplied}, ModelConfigurationError, "pass api_key"),
            ({"binding": supplied, "api_key": b"k"}, TypeError, "api_key must be a string"),
            ({"binding": supplied, "api_key": "  "}, ModelConfigurationError, "nonempty"),
            ({"binding": supplied, "api_key": "two words"}, ModelConfigurationError, "whitespace"),
        ):
            with self.subTest(options=sorted(kwargs)), self.assertRaisesRegex(error, pattern):
                ResponsesModel(**kwargs)
        # Codex credential, OAuth, and identifier options do not exist here.
        for option in ("auth", "auth_opener", "identifier_factory"):
            with self.subTest(option=option), self.assertRaises(TypeError):
                ResponsesModel(binding=supplied, api_key="k", **{option: None})


class ResponsesModelIsolationTests(unittest.TestCase):
    def setUp(self):
        for name in ("_resolve_auth_file", "load_codex_auth", "load_codex_credentials",
                     "refresh_codex_credentials"):
            patcher = mock.patch.object(
                responses, name, side_effect=AssertionError(f"{name} called"),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_requests_carry_no_codex_state_and_a_401_is_final(self):
        tool = ToolSpec("lookup", "Look things up.", {"type": "object", "properties": {}})
        unauthorized = _http_error(401, body=b'{"error": {"code": "invalid_api_key"}}')
        opener = _ScriptedOpener(_ok(), _ok(), unauthorized)
        with mock.patch.dict(os.environ, {"PUBLIC_TEST_KEY": "public-key"}):
            model = ResponsesModel(
                binding=CATALOG.bind(name="public-test"), opener=opener,
                retry_sleep=lambda _delay: None,
            )
            model.sample(_context(), tools=(tool,))
            model.sample(_context())
            with self.assertRaises(ModelAuthenticationError) as raised:
                model.sample(_context())
        self.assertEqual(len(opener.calls), 3)  # The 401 was not retried.
        self.assertEqual(raised.exception.failure.auth_source, "environment")
        with_tools, without_tools = _request_payload(opener, 0), _request_payload(opener, 1)
        self.assertEqual(opener.calls[0][0].full_url, "https://api.example.test/v1/responses")
        self.assertEqual(with_tools["model"], "public-wire")
        self.assertEqual([item.get("role") for item in with_tools["input"]], ["system", "user"])
        self.assertEqual(with_tools["truncation"], "auto")
        self.assertEqual((with_tools["tool_choice"], with_tools["parallel_tool_calls"]),
                         ("auto", False))
        self.assertFalse(TOOL_FIELDS & without_tools.keys())
        for index in (0, 1):
            payload = _request_payload(opener, index)
            self.assertEqual((payload["store"], payload["stream"]), (False, False))
            self.assertNotIn("prompt_cache_key", payload)
            self.assertEqual(set(_request_headers(opener, index)),
                             {"accept", "authorization", "content-type", "user-agent"})
            self.assertEqual(_request_headers(opener, index)["accept"], "application/json")

    def test_pi_compaction_sends_no_tools_and_never_installs_a_refusal(self):
        context = InteractionContext((
            Init("session"),
            Instructions("Be brief."),
            Message("user", "First request."),
            UserInteractionBoundary(),
            Message("assistant", "First answer."),
            ModelSampleBoundary(),
            TurnSummary(sample_count=1),
            Message("user", "Second request."),
        ))
        refusal_body = {
            "id": "resp_refusal",
            "status": "completed",
            "output": [{
                "type": "message",
                "role": "assistant",
                "content": [{"type": "refusal", "refusal": "I can't do that."}],
            }],
        }
        opener = _ScriptedOpener(_ok("## Goal\n- Finish."), _FakeJSONResponse(refusal_body))
        model = ResponsesModel(binding=_anonymous_binding(), opener=opener)
        self.assertIsInstance(create_default_compactor(model), PiCompactor)
        compactor = PiCompactor(model, keep_recent_tokens=0)  # Summarize everything.
        result = compactor.compact(context)
        self.assertEqual(result.protocol, "pi")
        self.assertIsInstance(result.items[0], ContextPrefix)
        self.assertFalse(TOOL_FIELDS & _request_payload(opener).keys())
        with self.assertRaises(CompactionError):
            compactor.compact(context)
        self.assertEqual(len(opener.calls), 2)


class ResponsesModelConfigurationTests(unittest.TestCase):
    def test_python_configuration_resolves_pi_and_catalog_policy(self):
        with mock.patch.dict(os.environ, {"PUBLIC_TEST_KEY": "public-key"}):
            model = ResponsesModel(binding=CATALOG.bind(name="public-test"))
        config = InteractionConfig.from_model(model)
        self.assertEqual(config.get("compaction_mode"), "coldstart,warmpi:2")
        self.assertEqual(config.get("auto_compaction_context_tokens"), 90000)
        self.assertEqual(config.get("max_context_tokens"), 128000)
        self.assertEqual(dict(config.get("extra_sample_params")), {"truncation": "auto"})
        self.assertFalse(model.supports_remote_compaction)
        self.assertNotIsInstance(model, CodexResponsesModel)
        with self.assertRaisesRegex(ConfigError, "no provider compaction"):
            InteractionConfig.from_model(
                model, InteractionConfigSnapshot(compaction_mode="provider"),
            )
        with self.assertRaisesRegex(TypeError, "CodexResponsesModel"):
            ResponsesOpaqueCompactor(model)

    def test_api_key_file_rereads_per_sample_and_validates_conflicts(self):
        supplied = BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test", endpoint_auth="supplied")
        env_binding = BUILTIN_MODEL_CATALOG.bind("responses", "gpt-test")
        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "openai.key"
            key_path.write_text("file-key-1\n", encoding="utf-8")
            opener = _ScriptedOpener(_ok(), _ok())
            model = ResponsesModel(binding=supplied, api_key_file=key_path, opener=opener)
            model.sample(_context())
            key_path.write_text("file-key-2\n", encoding="utf-8")
            model.sample(_context())
            self.assertEqual(
                [_request_headers(opener, index)["authorization"] for index in (0, 1)],
                ["Bearer file-key-1", "Bearer file-key-2"],
            )
            # Validation and conflicts.
            with self.assertRaisesRegex(ModelConfigurationError, "at most one of api_key"):
                ResponsesModel(binding=supplied, api_key="k", api_key_file=key_path)
            with self.assertRaisesRegex(ModelConfigurationError, "endpoint auth 'supplied'"):
                ResponsesModel(binding=env_binding, api_key_file=key_path)
            key_path.write_text("   \n", encoding="utf-8")
            with self.assertRaisesRegex(ModelConfigurationError, "nonempty token"):
                ResponsesModel(binding=supplied, api_key_file=key_path)
            with self.assertRaisesRegex(ModelConfigurationError, "Could not read api_key_file"):
                ResponsesModel(binding=supplied, api_key_file=Path(tmp) / "missing.key")

    def test_concurrent_sample_calls_overlap_on_shared_model(self):
        for api, cls, binding in (
            ("responses", ResponsesModel, _anonymous_binding()),
            (
                "codex",
                CodexResponsesModel,
                BUILTIN_MODEL_CATALOG.bind(
                    "codex",
                    "codex-gpt-6-luna",
                    endpoint_url="http://127.0.0.1:9/backend-api/codex/responses",
                    endpoint_auth="none",
                ),
            ),
        ):
            with self.subTest(api=api):
                barrier = threading.Barrier(2, timeout=2.0)
                results = []
                errors = []

                def overlapping_opener(request, timeout=None):
                    del request, timeout
                    # Both calls must enter the opener concurrently; serializing
                    # behind _credential_lock would raise BrokenBarrierError.
                    barrier.wait()
                    return _ok_sse(f"ok-{api}") if api == "codex" else _ok(f"ok-{api}")

                model = cls(binding=binding, opener=overlapping_opener)

                def worker(idx: int):
                    try:
                        ctx = InteractionContext((
                            Init(f"worker-{idx}"),
                            Instructions("Be brief."),
                            Message("user", f"hello {idx}"),
                        ))
                        results.append(model.sample(ctx).last_assistant_text)
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)
                self.assertEqual(errors, [])
                self.assertEqual(results, [f"ok-{api}", f"ok-{api}"])


    def test_nonstreaming_responses_decodes_json_and_errors(self):
        from pythia.interaction import ModelResponseError, SampleParams, model_from_binding

        ok_body = {
            "id": "resp_nonstream_1",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hello nonstream"}],
                }
            ],
            "usage": {
                "input_tokens": 12,
                "output_tokens": 4,
                "total_tokens": 16,
                "input_tokens_details": {"cached_tokens": 8},
            },
        }
        refusal_body = {
            "id": "resp_nonstream_2",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "refusal", "refusal": "Cannot comply."}],
                }
            ],
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        }
        tool_body = {
            "id": "resp_nonstream_3",
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_ns_1",
                    "name": "lookup",
                    "arguments": '{"q":"hi"}',
                }
            ],
            "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8},
        }
        incomplete_body = {
            "id": "resp_nonstream_4",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [],
        }
        failed_body = {
            "id": "resp_nonstream_5",
            "status": "failed",
            "error": {"code": "server_error", "message": "boom"},
            "output": [],
        }
        opener = _ScriptedOpener(
            _FakeJSONResponse(ok_body),
            _FakeJSONResponse(refusal_body),
            _FakeJSONResponse(tool_body),
            _FakeJSONResponse(incomplete_body),
            _FakeJSONResponse(failed_body),
            _FakeJSONResponse(b"not json"),
        )
        model = model_from_binding(_anonymous_binding(), opener=opener)
        sample = model.sample(
            _context(),
            sample_params=SampleParams(max_output_tokens=16384, temperature=0.7, top_p=0.95),
        )
        self.assertEqual(sample.last_assistant_text, "hello nonstream")
        self.assertEqual(sample.stop_reason, "end_turn")
        self.assertEqual(sample.usage.cached_input_tokens, 8)
        payload = _request_payload(opener, 0)
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["max_output_tokens"], 16384)
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["top_p"], 0.95)
        self.assertEqual(_request_headers(opener, 0)["accept"], "application/json")

        refusal = model.sample(_context())
        self.assertEqual(refusal.stop_reason, "refusal")
        self.assertEqual(refusal.last_assistant_text, "Cannot comply.")

        tool_sample = model.sample(_context())
        self.assertEqual(tool_sample.stop_reason, "tool_use")
        self.assertEqual(tool_sample.tool_calls[0].call_id, "call_ns_1")

        with self.assertRaisesRegex(ModelResponseError, "incomplete") as incomplete_exc:
            model.sample(_context())
        self.assertEqual(incomplete_exc.exception.failure.response_id, "resp_nonstream_4")
        with self.assertRaisesRegex(ModelResponseError, "failed") as failed_exc:
            model.sample(_context())
        self.assertEqual(failed_exc.exception.failure.response_id, "resp_nonstream_5")
        with self.assertRaisesRegex(ModelResponseError, "invalid JSON"):
            model.sample(_context())

        # Opt-in SSE streaming remains supported via stream=True.
        sse_opener = _ScriptedOpener(_ok_sse("hello stream"), _ok_sse("hello bound stream"))
        stream_model = ResponsesModel(binding=_anonymous_binding(), stream=True, opener=sse_opener)
        self.assertEqual(stream_model.sample(_context()).last_assistant_text, "hello stream")
        self.assertIs(_request_payload(sse_opener, 0)["stream"], True)
        self.assertEqual(_request_headers(sse_opener, 0)["accept"], "text/event-stream")
        bound_stream = model_from_binding(_anonymous_binding(), stream=True, opener=sse_opener)
        self.assertEqual(bound_stream.sample(_context()).last_assistant_text, "hello bound stream")
        self.assertIs(_request_payload(sse_opener, 1)["stream"], True)
        self.assertEqual(_request_headers(sse_opener, 1)["accept"], "text/event-stream")

        # Non-streaming body read retries record request/connection recovery labels.
        class _FailRead:
            status = 200
            headers = {}
            def __init__(self, exc):
                self._exc = exc
            def read(self):
                raise self._exc
            def close(self):
                pass

        retry_opener = _ScriptedOpener(_FailRead(TimeoutError("read")), _FailRead(OSError("reset")), _ok("recovered"))
        retry_model = ResponsesModel(binding=_anonymous_binding(), opener=retry_opener, retry_sleep=lambda _d: None)
        recovered = retry_model.sample(_context())
        self.assertEqual(recovered.last_assistant_text, "recovered")
        self.assertEqual(recovered.recovery, ("request_timeout_retry", "connection_retry"))

        with self.assertRaises(TypeError):
            ResponsesModel(binding=_anonymous_binding(), stream="no")
        with self.assertRaisesRegex(ModelConfigurationError, "Codex Responses requires stream=True"):
            model_from_binding(
                BUILTIN_MODEL_CATALOG.bind("codex", "codex-gpt-6-luna", endpoint_auth="none"),
                stream=False,
            )


if __name__ == "__main__":
    unittest.main()
