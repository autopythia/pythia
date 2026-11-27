"""The Gemini legacy adapter (gemini_legacy, generateContent), offline:
scripted openers stand in for the API. Its design is in
doc/interaction-gemini-legacy-api-plan.md."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from typing import Any

from pythia.interaction import Init
from pythia.interaction import Instructions
from pythia.interaction import InteractionContext
from pythia.interaction import MediaPart
from pythia.interaction import Message
from pythia.interaction import ModelAuthenticationError
from pythia.interaction import ModelConfigurationError
from pythia.interaction import ModelContextWindowError
from pythia.interaction import ModelFailure
from pythia.interaction import ModelRateLimitError
from pythia.interaction import ModelRefusal
from pythia.interaction import ModelResponseError
from pythia.interaction import ModelSampleBoundary
from pythia.interaction import ModelThinkingBindingError
from pythia.interaction import ModelTransportError
from pythia.interaction import Reasoning
from pythia.interaction import RetryState
from pythia.interaction import SampleParams
from pythia.interaction import TextPart
from pythia.interaction import ToolCall
from pythia.interaction import ToolResult
from pythia.interaction import ToolSpec
from pythia.interaction.gemini_interactions import THOUGHT_ENVELOPE as INTERACTIONS_ENVELOPE
from pythia.interaction.gemini_legacy import GeminiLegacyEndpoint
from pythia.interaction.gemini_legacy import GeminiLegacyModel
from pythia.interaction.gemini_legacy import THOUGHT_SIGNATURE_ENVELOPE as ENVELOPE
from pythia.interaction.model_catalog import BUILTIN_MODEL_CATALOG
from pythia.interaction.model_catalog import GEMINI_LEGACY_API_URL


class _Response:
    def __init__(self, payload: Any, *, status: int = 200, headers=None):
        self.status, self.headers, self.payload = status, dict(headers or {}), payload

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()

    def close(self) -> None:
        pass


class _Opener:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request, *, timeout):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    def body(self, index: int = -1) -> dict:
        return json.loads(self.requests[index].data)


def _model(opener, name="gemini-4-hydrogen", **bind):
    binding = BUILTIN_MODEL_CATALOG.bind("gemini-legacy", name, endpoint_auth="supplied", **bind)
    return GeminiLegacyModel(GeminiLegacyEndpoint(binding=binding, api_key="key-1"),
                             opener=opener, retry_sleep=lambda seconds: None)


def _answer(*parts, finish="STOP", **extra):
    return _Response({"candidates": [{"finishReason": finish, "content": {"parts": list(parts)}, **extra}]})


def _google(code, status, *details, message="error"):
    return {"error": {"code": code, "message": message, "status": status, "details": list(details)}}


def _http_error(status, body):
    return urllib.error.HTTPError(GEMINI_LEGACY_API_URL, status, "error", {},
                                  io.BytesIO(json.dumps(body).encode()))


def _context(*items):
    return InteractionContext([Init(model="m"), Instructions("Be brief."), Message("user", "list"), *items])


TOOLS = (ToolSpec("run_command", "Run a command.", {
    "type": "object", "properties": {"cmd": {"type": "string"}},
    "required": ["cmd"], "additionalProperties": False,
}),)
NO_RETRY = SampleParams(transient_retries=0)


class RequestTests(unittest.TestCase):
    def test_a_generate_content_request_with_the_key_in_a_header(self):
        opener = _Opener(_answer({"text": "ok"}))
        _model(opener).sample(_context(), tools=TOOLS, sample_params=NO_RETRY)
        request = opener.requests[0]
        self.assertEqual(request.full_url,
                         GEMINI_LEGACY_API_URL + "/models/gemini-4-hydrogen:generateContent")
        self.assertEqual(request.get_header("X-goog-api-key"), "key-1")
        body = opener.body()
        self.assertIs(body["store"], False)
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "Be brief."}]})
        self.assertEqual(body["tools"], [{"functionDeclarations": [{
            "name": "run_command", "description": "Run a command.",
            "parametersJsonSchema": TOOLS[0].parameters}]}])
        self.assertNotIn("toolConfig", body)
        self.assertNotIn("generationConfig", body)
        # sgl-eval's least-restrictive override, for the documented categories.
        self.assertEqual(body["safetySettings"], [{"category": category, "threshold": "OFF"} for category in (
            "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
            "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")])

    def test_a_model_path_is_its_own_resource(self):
        binding = BUILTIN_MODEL_CATALOG.bind("gemini-legacy", "tunedModels/my-model:x", endpoint_auth="supplied")
        self.assertEqual(GeminiLegacyEndpoint(binding=binding, api_key="k").url,
                         GEMINI_LEGACY_API_URL + "/tunedModels/my-model%3Ax:generateContent")

    def test_extensions_merge_into_generation_config_and_replace_safety_settings(self):
        extra = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "high", "includeThoughts": True}},
                 "safetySettings": [{"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_ONLY_HIGH"}]}
        body = _model(_Opener())._build_request_payload(_context(), (), SampleParams(
            max_output_tokens=1000, temperature=1.0, stop=("END",), extra=extra))
        self.assertEqual(body["generationConfig"], {
            "maxOutputTokens": 1000, "temperature": 1.0, "stopSequences": ["END"],
            "thinkingConfig": {"thinkingLevel": "high", "includeThoughts": True}})
        self.assertEqual(body["safetySettings"], extra["safetySettings"])
        # Google's other spelling replaces the default too.
        snake = _model(_Opener())._build_request_payload(_context(), (), SampleParams(
            extra={"safety_settings": []}))
        self.assertNotIn("safetySettings", snake)
        for params, pattern in (
                (SampleParams(extra={"generationConfig": {"temperature": 0}}), "typed sample params: temperature"),
                (SampleParams(stop=tuple("abcdef")), "at most 5 stop sequences")):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ModelConfigurationError, pattern):
                _model(_Opener())._build_request_payload(_context(), (), params)
        for reserved in ("store", "contents", "systemInstruction", "cachedContent", "generation_config"):
            with self.subTest(reserved=reserved), self.assertRaises(ValueError):
                BUILTIN_MODEL_CATALOG.bind("gemini-legacy", "m", extra_sample_params={reserved: 1})

    def test_images_go_inline_and_urls_and_late_system_messages_are_refused(self):
        image = Message("user", (TextPart("look"), MediaPart("data:image/png;base64,iVBORw0KGgo=")))
        opener = _Opener(_answer({"text": "ok"}))
        _model(opener).sample(InteractionContext([Init(model="m"), image]), sample_params=NO_RETRY)
        self.assertEqual(opener.body()["contents"], [{"role": "user", "parts": [
            {"text": "look"}, {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}]}])
        for message, pattern in ((Message("user", (TextPart("x"), MediaPart("https://example.test/a.png"))),
                                  "inline only"),
                                 (Message("system", "late"), "appears after")):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ModelConfigurationError, pattern):
                _model(_Opener())._build_request_payload(_context(message), (), None)


class SignatureTests(unittest.TestCase):
    def test_each_signature_goes_back_on_its_own_part(self):
        parts = [{"text": "t1", "thought": True, "thoughtSignature": "UzE="},
                 {"text": "t2", "thought": True, "thoughtSignature": "UzI="},
                 {"text": "t3", "thought": True},
                 {"functionCall": {"name": "run_command", "args": {"cmd": "x", "a": 1}, "id": "c1"},
                  "thoughtSignature": "UzM="},
                 {"functionCall": {"name": "run_command", "args": {"cmd": "y"}, "id": "c2"}}]
        sample = _model(_Opener(_answer(*parts))).sample(_context(), tools=TOOLS, sample_params=NO_RETRY)
        self.assertEqual(
            [(item.summary, item.encrypted_content) if isinstance(item, Reasoning) else item.call_id
             for item in sample.items],
            [((), ENVELOPE + "UzE="), (("t1",), ENVELOPE + "UzI="), (("t2", "t3"), ENVELOPE + "UzM="),
             "c1", "c2"])
        self.assertEqual(sample.stop_reason, "tool_use")
        opener = _Opener(_answer({"text": "done"}))
        _model(opener).sample(_context(*sample.context_items(), ToolResult("c1", "out"),
                                       ToolResult("c2", "bad", success=False)),
                              tools=TOOLS, sample_params=NO_RETRY)
        contents = opener.body()["contents"]
        self.assertEqual(contents[1], {"role": "model", "parts": parts})
        self.assertEqual(contents[2]["parts"], [
            {"functionResponse": {"name": "run_command", "response": {"output": "out"}, "id": "c1"}},
            {"functionResponse": {"name": "run_command", "response": {"error": "bad"}, "id": "c2"}}])

    def test_split_answers_merge_and_the_signed_tail_keeps_its_signature(self):
        sample = _model(_Opener(_answer({"text": "Files: a, "}, {"text": "b and c."},
                                        {"text": "", "thoughtSignature": "UzQ="}))).sample(
            _context(), sample_params=NO_RETRY)
        self.assertEqual(sample.last_assistant_text, "Files: a, b and c.")
        opener = _Opener(_answer({"text": "ok"}))
        _model(opener).sample(_context(*sample.context_items(), Message("user", "thanks")),
                              sample_params=NO_RETRY)
        self.assertEqual(opener.body()["contents"][1], {"role": "model", "parts": [
            {"text": "Files: a, b and c.", "thoughtSignature": "UzQ="}]})

    def test_made_up_ids_stay_home_and_other_reasoning_and_empty_answers_are_left_out(self):
        # Gemini 2.5 sent no call IDs.
        sample = _model(_Opener(_answer({"functionCall": {"name": "run_command", "args": {}}}))).sample(
            _context(), tools=TOOLS, sample_params=NO_RETRY)
        call_id = sample.tool_calls[0].call_id
        self.assertTrue(call_id.startswith("gemini_call_"))
        empty = _model(_Opener(_answer({"text": "hmm", "thought": True},
                                       {"text": "", "thoughtSignature": "UzU="}))).sample(
            _context(), sample_params=NO_RETRY)
        context = _context(*sample.context_items(), ToolResult(call_id, "out"),
                           Reasoning(content="claude's", content_signature="signed"),
                           Reasoning(content="", encrypted_content=INTERACTIONS_ENVELOPE + "SIG"),
                           Message("assistant", "answer"), ModelSampleBoundary(),
                           Message("user", "again"), *empty.context_items(),
                           ModelFailure(category="empty_response", message="empty"), ModelSampleBoundary())
        opener = _Opener(_answer({"text": "real answer"}))
        _model(opener).sample(context, tools=TOOLS, sample_params=NO_RETRY)
        contents = opener.body()["contents"]
        self.assertEqual(contents[1:], [
            {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "run_command",
                                                             "response": {"output": "out"}}}]},
            {"role": "model", "parts": [{"text": "answer"}]},
            {"role": "user", "parts": [{"text": "again"}]},
        ])

    def test_an_id_the_context_already_has_is_replaced(self):
        context = _context(ToolCall("run_command", "dup", "{}"), ToolResult("dup", "out"))
        sample = _model(_Opener(_answer({"functionCall": {"name": "run_command", "args": {}, "id": "dup"}}))).sample(
            context, tools=TOOLS, sample_params=NO_RETRY)
        self.assertTrue(sample.tool_calls[0].call_id.startswith("gemini_call_"))


class ResponseTests(unittest.TestCase):
    def sample(self, response):
        return _model(_Opener(response)).sample(_context(), tools=TOOLS, sample_params=NO_RETRY)

    def test_finish_reasons(self):
        self.assertEqual(self.sample(_answer({"text": "cut"}, finish="MAX_TOKENS")).stop_reason, "max_tokens")
        kept = self.sample(_answer({"text": "partial answer"}, finish="SAFETY"))
        self.assertEqual((kept.stop_reason, kept.last_assistant_text), ("refusal", "partial answer"))
        no_content = self.sample(_Response({"candidates": [{"finishReason": "STOP"}]}))
        self.assertEqual(no_content.items, (Message("assistant", ""),))
        for response, error_type, pattern in (
                (_answer(finish="SAFETY"), ModelRefusal, "SAFETY"),
                (_Response({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}), ModelRefusal,
                 "PROHIBITED_CONTENT"),
                (_answer({"functionCall": {"name": "run_command", "args": {}}}, finish="MAX_TOKENS"),
                 ModelResponseError, "output limit after function calls"),
                (_answer(finish="MALFORMED_FUNCTION_CALL"), ModelResponseError, "valid function call"),
                (_answer({"text": "x"}, finish="SOMETHING_NEW"), ModelResponseError, "unsupported reason"),
                (_Response({"candidates": []}), ModelResponseError, "no candidates")):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(error_type, pattern) as caught:
                    self.sample(response)
                self.assertIs(caught.exception.retry_state, RetryState.ELIGIBLE)

    def test_usage_counts_thoughts_as_output(self):
        sample = self.sample(_Response({"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "pong"}]}}], "usageMetadata": {
            "promptTokenCount": 38, "candidatesTokenCount": 5, "thoughtsTokenCount": 23,
            "cachedContentTokenCount": 10, "totalTokenCount": 66}}))
        self.assertEqual((sample.usage.input_tokens, sample.usage.output_tokens, sample.usage.total_tokens,
                          sample.usage.cached_input_tokens), (38, 28, 66, 10))


class ErrorTests(unittest.TestCase):
    def fail_with(self, error_type, *responses, params=NO_RETRY):
        with self.assertRaises(error_type) as caught:
            _model(_Opener(*responses)).sample(_context(), sample_params=params)
        return caught.exception

    def test_google_errors_map_to_retry_classes(self):
        error = self.fail_with(ModelRateLimitError, _http_error(429, _google(429, "RESOURCE_EXHAUSTED",
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"})))
        self.assertEqual((error.failure.message, error.retry_after_seconds),
                         ("Gemini legacy HTTP 429: quota exceeded", 34.0))
        error = self.fail_with(ModelAuthenticationError, _http_error(400, _google(400, "INVALID_ARGUMENT",
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"})))
        self.assertEqual((error.failure.error_code, error.retry_class), ("API_KEY_INVALID", "auth"))
        error = self.fail_with(ModelContextWindowError, _http_error(400, _google(400, "INVALID_ARGUMENT",
            message="The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).")))
        self.assertEqual(error.failure.category, "context_window")
        error = self.fail_with(ModelThinkingBindingError, _http_error(400, _google(400, "INVALID_ARGUMENT",
            message="Function call is missing a thought_signature in functionCall parts.")))
        self.assertEqual(error.failure.category, "thinking_binding")
        error = self.fail_with(ModelTransportError, _http_error(404, _google(404, "NOT_FOUND")))
        self.assertEqual((error.retry_class, error.failure.error_code), ("error", "NOT_FOUND"))

    def test_direct_callers_retry_a_503_after_retry_info(self):
        waits = []
        binding = BUILTIN_MODEL_CATALOG.bind("gemini-legacy", "gemini-4-hydrogen", endpoint_auth="supplied")
        model = GeminiLegacyModel(GeminiLegacyEndpoint(binding=binding, api_key="key-1"), opener=_Opener(
            _http_error(503, _google(503, "UNAVAILABLE", {"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                                          "retryDelay": "1.5s"})),
            _answer({"text": "fine"})), retry_sleep=waits.append)
        sample = model.sample(_context(), sample_params=SampleParams(transient_retries=2))
        self.assertEqual((sample.request_attempts, sample.recovery, waits), (2, ("http_503_retry",), [1.5]))


if __name__ == "__main__":
    unittest.main()
