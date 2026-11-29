from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from pythia.interaction import (
    BUILTIN_MODEL_CATALOG,
    ContextPrefix,
    ExperimentalCitation,
    GeminiGoogleSearch,
    GeminiInteractionsEndpoint,
    GeminiInteractionsModel,
    Init,
    InteractionContext,
    InteractionItemRenderer,
    Message,
    ModelConfigurationError,
    ModelResponseError,
    ModelSample,
    ModelSampleBoundary,
    ModelToolCall,
    ModelToolResult,
    PiCompactor,
    Reasoning,
    SampleParams,
    ToolCall,
    ToolResult,
    ToolSpec,
    WarmPiCompactor,
    parse_model_catalog,
)
from pythia.interaction._model_binding_debug import _debug_entry
from pythia.interaction.chat_completions import _encode_context_messages as encode_chat
from pythia.interaction.claude_relay._context import Snapshot as RelaySnapshot
from pythia.interaction.compaction import (
    CompactionError,
    _cut_points,
    _item_chars,
    _serialize_transcript,
)
from pythia.interaction.context import ContextValidationError
from pythia.interaction.gemini_interactions import THOUGHT_ENVELOPE
from pythia.interaction.gemini_legacy import _encode_context as encode_gemini_legacy
from pythia.interaction.loop.tail import turn_tail
from pythia.interaction.messages import _encode_context as encode_messages
from pythia.interaction.model import RetryState
from pythia.interaction.model_config import (
    build_model,
    build_parser,
    google_search_warning,
    prepare_namespace,
    render_model_catalog,
)
from pythia.interaction.node.contexts import Context as NodeContext
from pythia.interaction.node.pages import Renderer as NodeRenderer
from pythia.interaction.node.pages import gist as node_gist
from pythia.interaction.node.styles import BUILT_IN as NODE_STYLES
from pythia.interaction.node.view import summary as node_run_summary
from pythia.interaction.responses import _encode_context_items as encode_responses
from pythia.interaction.save import (
    SaveError,
    interaction_item_from_dict,
    interaction_item_to_dict,
    load_interaction_save,
    public_log_line,
    public_log_lines,
    save_interaction_save,
)


NO_RETRY = SampleParams(transient_retries=0)
LOCAL_TOOLS = (
    ToolSpec(
        "get_local_note",
        "Retrieve a local note.",
        {
            "type": "object",
            "properties": {"topic": {"type": "string"}},
            "required": ["topic"],
        },
    ),
)


class _Response:
    def __init__(self, body, status=200):
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._stream = io.BytesIO(raw)
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def read(self, *args):
        return self._stream.read(*args)

    def close(self):
        self._stream.close()


class _Opener:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(json.loads(request.data.decode("utf-8")))
        return self._responses.pop(0)


def _gemini_model(opener, *, model_tools=(GeminiGoogleSearch(),), selector="gemini-4-hydrogen"):
    binding = BUILTIN_MODEL_CATALOG.bind(
        "gemini-interactions", selector, endpoint_auth="supplied",
    )
    endpoint = GeminiInteractionsEndpoint(
        binding=binding, api_key="test-key", model_tools=model_tools,
    )
    return GeminiInteractionsModel(endpoint, opener=opener)


# Fixtures modeled directly on live 2026-11-29 /v1/interactions responses.
STANDALONE_SEARCH_RESPONSE = {
    "status": "completed",
    "usage": {
        "total_tokens": 991,
        "total_input_tokens": 241,
        "total_cached_tokens": 0,
        "total_output_tokens": 84,
        "total_tool_use_tokens": 0,
        "total_thought_tokens": 666,
        "grounding_tool_count": [{"type": "google_search", "count": 1}],
    },
    "steps": [
        {
            "signature": "",
            "summary": [{"type": "text", "text": "**Search plan**\nConfirm Euro 2024 winner."}],
            "type": "thought",
        },
        {
            "id": "call_search_1",
            "signature": "U0VBUkNIX0NBTExfU0lH",
            "type": "google_search_call",
            "arguments": {"queries": ["UEFA Euro 2024 final winner score"]},
            "search_type": "web_search",
        },
        {
            "call_id": "call_search_1",
            "signature": "U0VBUkNIX1JFU1VMVF9TSUc=" * 20,
            "type": "google_search_result",
            "result": [{"search_suggestions": "<style>.c{}</style><div>widget</div>"}],
        },
        {
            "signature": "U0lHX0FGVEVSX1NFQVJDSA==",
            "summary": [{"type": "text", "text": "**Summary**\nSpain beat England 2-1."}],
            "type": "thought",
        },
        {
            "type": "model_output",
            "content": [
                {
                    "type": "text",
                    "text": "Spain won UEFA Euro 2024. They defeated England 2\u20131 in Berlin.",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "start_index": 0,
                            "end_index": 24,
                            "url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA",
                            "title": "wikipedia.org",
                        },
                        {
                            "type": "url_citation",
                            "start_index": 26,
                            # En-dash U+2013 is 3 UTF-8 bytes (+2 over char length 62 -> 64 total, 63 before '.')
                            "end_index": 63,
                            "url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA",
                            "title": "wikipedia.org",
                        },
                        {
                            "type": "url_citation",
                            "start_index": 26,
                            "end_index": 63,
                            "url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/BBB",
                            "title": "uefa.com",
                        },
                    ],
                }
            ],
        },
    ],
}

PARALLEL_INTERLEAVED_RESPONSE = {
    "status": "requires_action",
    "usage": {"total_input_tokens": 500, "total_output_tokens": 40, "total_tokens": 540},
    "steps": [
        {
            "signature": "",
            "summary": [{"type": "text", "text": "Search and read local note in parallel."}],
            "type": "thought",
        },
        {
            "id": "call_s_parallel",
            "signature": "U0lHX1BBUkFMTEVMX0NBTEw=",
            "type": "google_search_call",
            "arguments": {"queries": ["Super Bowl LX score February 2026"]},
            "search_type": "web_search",
        },
        {
            "id": "call_fn_parallel",
            "type": "function_call",
            "name": "get_local_note",
            "arguments": {"topic": "superbowl"},
        },
        {
            "call_id": "call_s_parallel",
            "signature": "U0lHX1BBUkFMTEVMX1JFU1VMVA==",
            "type": "google_search_result",
            "result": [{"search_suggestions": "<div>html</div>"}],
        },
    ],
}


class ItemAndContextTests(unittest.TestCase):
    def test_model_tool_call_and_result_validation(self):
        minimal_call = ModelToolCall("google_search", "c1")
        self.assertIsNone(minimal_call.arguments_json)
        self.assertIsNone(minimal_call.api)
        self.assertIsNone(minimal_call.payload_json)

        minimal_res = ModelToolResult("c1")
        self.assertIsNone(minimal_res.output)
        self.assertTrue(minimal_res.success)
        self.assertIsNone(minimal_res.name)

        # Payload canonicalizes preserving key order and requires api.
        with self.assertRaisesRegex(ValueError, "payload_json requires api"):
            ModelToolCall("google_search", "c1", payload_json='{"z":1,"a":2}')
        with self.assertRaisesRegex(ValueError, "unsupported model tool api"):
            ModelToolCall("google_search", "c1", api="unknown-api")
        with self.assertRaisesRegex(ValueError, "JSON object"):
            ModelToolCall("google_search", "c1", api="gemini-interactions", payload_json="[1,2]")
        with self.assertRaisesRegex(ValueError, "finite JSON"):
            ModelToolCall("google_search", "c1", api="gemini-interactions", payload_json='{"x":NaN}')

        call = ModelToolCall(
            "google_search",
            "c1",
            arguments_json='{"queries":["q"]}',
            api="gemini-interactions",
            payload_json='{"z": 1, "a": 2}',
        )
        self.assertEqual(call.payload_json, '{"z":1,"a":2}')
        self.assertNotIn("z", repr(call))  # payload_json excluded from repr

    def test_experimental_citation_and_message_validation(self):
        c = ExperimentalCitation(0, 5, url="https://example.com", title="example.com")
        msg = Message("assistant", "Hello world", experimental_citations=(c,))
        self.assertEqual(msg.experimental_citations, (c,))
        self.assertEqual(Message("assistant", "Hello").experimental_citations, ())

        with self.assertRaisesRegex(ValueError, "at least one"):
            ExperimentalCitation(0, 2)
        with self.assertRaisesRegex(ValueError, "end must be >= start"):
            ExperimentalCitation(5, 2, url="https://example.com")
        with self.assertRaisesRegex(ValueError, "newlines"):
            ExperimentalCitation(0, 2, url="https://example.com\nbad")
        with self.assertRaisesRegex(ValueError, "require role 'assistant'"):
            Message("user", "Hello", experimental_citations=(c,))
        with self.assertRaisesRegex(ValueError, "exceeds content length"):
            Message("assistant", "Hi", experimental_citations=(c,))

    def test_context_validation_for_model_tools_and_parallel_interleaving(self):
        call = ModelToolCall("google_search", "mc1", '{"queries":["a"]}', "gemini-interactions", '{"type":"google_search_call"}')
        res = ModelToolResult("mc1", None, True, "google_search", "gemini-interactions", '{"type":"google_search_result"}')
        fn_call = ToolCall("get_local_note", "fn1", '{"topic":"x"}')
        fn_res = ToolResult("fn1", "note")

        # Parallel interleaved within one sample is valid!
        ctx = InteractionContext([
            Message("user", "hello"),
            call,
            fn_call,
            res,
            ModelSampleBoundary(),
            fn_res,
            Message("assistant", "done"),
        ])
        ctx.assert_model_ready()
        self.assertEqual(ctx.pending_tool_calls(), ())

        # Unresolved ModelToolCall does NOT block assert_model_ready().
        ctx_unresolved = InteractionContext([
            Message("user", "hello"),
            call,
            Message("assistant", "done"),
        ])
        ctx_unresolved.assert_model_ready()

        # Duplicate ModelToolCall id fails.
        with self.assertRaisesRegex(ContextValidationError, "duplicate model tool call id"):
            InteractionContext([Message("user", "hi"), call, call])

        # Orphan or duplicate ModelToolResult fails.
        with self.assertRaisesRegex(ContextValidationError, "does not match an unresolved model tool call"):
            InteractionContext([Message("user", "hi"), res])
        with self.assertRaisesRegex(ContextValidationError, "does not match an unresolved model tool call"):
            InteractionContext([Message("user", "hi"), call, res, res])

        # ModelToolResult after ModelSampleBoundary while local ToolCall is pending fails!
        with self.assertRaisesRegex(ContextValidationError, "unresolved tool results"):
            InteractionContext([
                Message("user", "hi"),
                call,
                fn_call,
                ModelSampleBoundary(),
                res,
            ])

    def test_sample_and_turn_tail_semantics(self):
        mc = ModelToolCall("google_search", "mc1", '{"queries":["q"]}', "gemini-interactions", '{"type":"google_search_call"}')
        mr = ModelToolResult("mc1", None, True, "google_search", "gemini-interactions", '{"type":"google_search_result"}')
        sample = ModelSample(items=(mc, mr, Message("assistant", "answer")), stop_reason="end_turn")
        self.assertEqual(sample.tool_calls, ())
        self.assertEqual(sample.model_tool_calls, (mc,))

        self.assertTrue(turn_tail([Init("ctx"), Message("user", "hi"), mc]).unfinished)
        self.assertTrue(turn_tail([Init("ctx"), Message("user", "hi"), mc, mr]).unfinished)


class SaveAndPublicLogTests(unittest.TestCase):
    def test_round_trip_and_public_log_strips_payload_only(self):
        call = ModelToolCall(
            "google_search",
            "call_1",
            '{"queries":["euro 2024"]}',
            "gemini-interactions",
            '{"type":"google_search_call","id":"call_1","signature":"SECRET_SIG"}',
        )
        res = ModelToolResult(
            "call_1",
            None,
            True,
            "google_search",
            "gemini-interactions",
            '{"type":"google_search_result","call_id":"call_1","result":[{"search_suggestions":"<style>html</style>"}],"signature":"HUGE_SIG"}',
        )
        citation = ExperimentalCitation(0, 5, url="https://example.com/1", title="example.com")
        msg = Message("assistant", "Spain won.", experimental_citations=(citation,))
        prefix = ContextPrefix((Message("user", "q"), call, res, msg))

        # Direct dict round-trip.
        for item in (call, res, msg, prefix):
            encoded = interaction_item_to_dict(item)
            self.assertEqual(interaction_item_from_dict(encoded), item)

        # Empty citations omitted from JSON.
        self.assertNotIn("experimental_citations", interaction_item_to_dict(Message("assistant", "plain")))
        # None output omitted from JSON.
        self.assertNotIn("output", interaction_item_to_dict(res))

        # Full save round-trip.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "save.jsonl"
            ctx = InteractionContext([Init("ctx"), Message("user", "q"), call, res, msg, prefix])
            save_interaction_save(path, ctx)
            loaded = load_interaction_save(path)
            self.assertEqual(loaded.items, ctx.items)

            # Public log strips "payload" at top level and inside context_prefix,
            # while preserving arguments_json, api, success, name, and experimental_citations.
            raw_bytes = path.read_bytes()
            pub_lines = public_log_lines(raw_bytes)
            self.assertEqual(len(pub_lines), len(ctx.items))
            for item, pub in zip(ctx.items, pub_lines):
                self.assertEqual(pub, public_log_line(item))
                self.assertNotIn(b"SECRET_SIG", pub)
                self.assertNotIn(b"HUGE_SIG", pub)
                self.assertNotIn(b"search_suggestions", pub)
            pub_call = json.loads(pub_lines[2])
            self.assertEqual(pub_call["name"], "google_search")
            self.assertEqual(pub_call["arguments_json"], '{"queries":["euro 2024"]}')
            self.assertNotIn("payload", pub_call)
            pub_res = json.loads(pub_lines[3])
            self.assertEqual(pub_res["call_id"], "call_1")
            self.assertTrue(pub_res["success"])
            self.assertNotIn("payload", pub_res)
            pub_msg = json.loads(pub_lines[4])
            self.assertEqual(len(pub_msg["experimental_citations"]), 1)
            pub_prefix = json.loads(pub_lines[5])
            self.assertNotIn("payload", pub_prefix["prefix_items"][1])
            self.assertNotIn("payload", pub_prefix["prefix_items"][2])

        # Bad payload type rejected.
        with self.assertRaises(SaveError):
            interaction_item_from_dict({
                "type": "model_tool_call", "name": "google_search",
                "call_id": "c1", "api": "gemini-interactions", "payload": "not-an-object",
            })


class GeminiGoogleSearchAdapterTests(unittest.TestCase):
    def test_google_search_config_and_request_encoding(self):
        self.assertEqual(GeminiGoogleSearch().request_tool(), {"type": "google_search"})
        self.assertEqual(
            GeminiGoogleSearch(("web_search",)).request_tool(),
            {"type": "google_search", "search_types": ["web_search"]},
        )
        with self.assertRaises(ModelConfigurationError):
            GeminiGoogleSearch(("bogus",))
        with self.assertRaises(ModelConfigurationError):
            GeminiGoogleSearch(("web_search", "web_search"))
        with self.assertRaises(ModelConfigurationError):
            _gemini_model(_Opener(), model_tools=(GeminiGoogleSearch(), GeminiGoogleSearch()))

        # Enabled: appends google_search after local function declarations.
        opener = _Opener(_Response(STANDALONE_SEARCH_RESPONSE))
        model = _gemini_model(opener, model_tools=(GeminiGoogleSearch(),))
        ctx = InteractionContext([Message("user", "Who won Euro 2024?")])
        model.sample(ctx, tools=LOCAL_TOOLS, sample_params=NO_RETRY)
        self.assertEqual(opener.requests[0]["tools"][-1], {"type": "google_search"})
        self.assertEqual(opener.requests[0]["tools"][0]["type"], "function")

        # Suppressed by SampleParams(enable_model_tools=False).
        opener2 = _Opener(_Response(STANDALONE_SEARCH_RESPONSE))
        model2 = _gemini_model(opener2, model_tools=(GeminiGoogleSearch(),))
        model2.sample(ctx, tools=(), sample_params=SampleParams(transient_retries=0, enable_model_tools=False))
        self.assertNotIn("tools", opener2.requests[0])

        # Disabled on endpoint: no tools key when no local tools.
        opener3 = _Opener(_Response({"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "text", "text": "ok"}]}]}))
        model3 = _gemini_model(opener3, model_tools=())
        model3.sample(ctx, tools=(), sample_params=NO_RETRY)
        self.assertNotIn("tools", opener3.requests[0])

    def test_decode_standalone_search_and_utf8_byte_offset_citations(self):
        opener = _Opener(_Response(STANDALONE_SEARCH_RESPONSE))
        model = _gemini_model(opener)
        sample = model.sample(InteractionContext([Message("user", "Who won Euro 2024?")]), sample_params=NO_RETRY)

        # Empty-sig leading thought, search call, search result, signed thought, cited message.
        t0, sc, sr, t1, msg = sample.items
        self.assertIsInstance(t0, Reasoning)
        self.assertIsNone(t0.encrypted_content)
        self.assertEqual(t0.summary, ("**Search plan**\nConfirm Euro 2024 winner.",))
        self.assertIsInstance(sc, ModelToolCall)
        self.assertEqual((sc.name, sc.call_id, sc.api), ("google_search", "call_search_1", "gemini-interactions"))
        self.assertEqual(json.loads(sc.arguments_json), {"queries": ["UEFA Euro 2024 final winner score"]})
        self.assertIsInstance(sr, ModelToolResult)
        self.assertEqual((sr.call_id, sr.name, sr.success, sr.output), ("call_search_1", "google_search", True, None))
        self.assertEqual(t1.encrypted_content, THOUGHT_ENVELOPE + "U0lHX0FGVEVSX1NFQVJDSA==")

        # Check en-dash UTF-8 byte offsets converted cleanly to Unicode char offsets!
        self.assertIsInstance(msg, Message)
        self.assertEqual(len(msg.experimental_citations), 3)
        c0, c1, c2 = msg.experimental_citations
        self.assertEqual(msg.content[c0.start:c0.end], "Spain won UEFA Euro 2024")
        self.assertEqual(msg.content[c1.start:c1.end], "They defeated England 2\u20131 in Berlin")
        self.assertEqual(msg.content[c2.start:c2.end], "They defeated England 2\u20131 in Berlin")
        self.assertEqual(c2.title, "uefa.com")

    def test_decode_japanese_and_emoji_utf8_byte_offsets(self):
        jp_text = "\U0001f3c6 UEFA EURO 2024\u3067\u512a\u52dd\u3057\u305f\u306e\u306f\u30b9\u30da\u30a4\u30f3\u3067\u3059\u3002\u30a4\u30f3\u30b0\u30e9\u30f3\u30c9\u3068\u306e\u6c7a\u52dd\u6226\u3067\u306f\u3001\u30df\u30b1\u30eb\u30fb\u30aa\u30e4\u30eb\u30b5\u30d0\u30eb\u304c\u6c7a\u52dd\u30b4\u30fc\u30eb\u3092\u6c7a\u3081\u307e\u3057\u305f\u3002"
        response = {
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": jp_text,
                            "annotations": [
                                # Omitted start_index defaults to 0.
                                {"type": "url_citation", "end_index": 58, "url": "https://r/1", "title": "wikipedia.org"},
                                {"type": "url_citation", "start_index": 61, "end_index": 169, "url": "https://r/2", "title": "abema.tv"},
                                # Malformed mid-codepoint or unknown type skipped defensively.
                                {"type": "url_citation", "start_index": 1, "end_index": 2, "url": "https://r/bad"},
                                {"type": "place_citation", "start_index": 0, "end_index": 58, "name": "Berlin"},
                            ],
                        }
                    ],
                }
            ],
        }
        opener = _Opener(_Response(response))
        sample = _gemini_model(opener).sample(InteractionContext([Message("user", "jp")]), sample_params=NO_RETRY)
        msg = sample.items[0]
        self.assertEqual(len(msg.experimental_citations), 2)
        c0, c1 = msg.experimental_citations
        self.assertEqual(msg.content[c0.start:c0.end], "\U0001f3c6 UEFA EURO 2024\u3067\u512a\u52dd\u3057\u305f\u306e\u306f\u30b9\u30da\u30a4\u30f3\u3067\u3059")
        self.assertEqual(msg.content[c1.start:c1.end], "\u30a4\u30f3\u30b0\u30e9\u30f3\u30c9\u3068\u306e\u6c7a\u52dd\u6226\u3067\u306f\u3001\u30df\u30b1\u30eb\u30fb\u30aa\u30e4\u30eb\u30b5\u30d0\u30eb\u304c\u6c7a\u52dd\u30b4\u30fc\u30eb\u3092\u6c7a\u3081\u307e\u3057\u305f")

    def test_parallel_interleaved_decode_and_verbatim_stateless_replay(self):
        opener = _Opener(
            _Response(PARALLEL_INTERLEAVED_RESPONSE),
            _Response({"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "text", "text": "Combined answer."}]}]}),
        )
        model = _gemini_model(opener)
        ctx = InteractionContext([Message("user", "Check Super Bowl and local note.")])
        sample1 = model.sample(ctx, tools=LOCAL_TOOLS, sample_params=NO_RETRY)
        self.assertEqual(sample1.stop_reason, "tool_use")
        self.assertEqual(len(sample1.tool_calls), 1)
        self.assertEqual(len(sample1.model_tool_calls), 1)
        self.assertEqual(
            [type(item) for item in sample1.items],
            [Reasoning, ModelToolCall, ToolCall, ModelToolResult],
        )
        ctx.extend(sample1.context_items())
        ctx.append(ToolResult(sample1.tool_calls[0].call_id, "Local note: Alex in Seattle."))

        sample2 = model.sample(ctx, tools=LOCAL_TOOLS, sample_params=NO_RETRY)
        self.assertEqual(sample2.stop_reason, "end_turn")
        replayed_steps = opener.requests[1]["input"]
        # Unsigned empty-sig thought omitted; search call, function call, search result
        # replayed verbatim in exact original order before function_result!
        self.assertEqual(
            [st["type"] for st in replayed_steps],
            ["user_input", "google_search_call", "function_call", "google_search_result", "function_result"],
        )
        self.assertEqual(replayed_steps[1]["signature"], "U0lHX1BBUkFMTEVMX0NBTEw=")
        self.assertEqual(replayed_steps[3]["signature"], "U0lHX1BBUkFMTEVMX1JFU1VMVA==")

    def test_missing_or_orphan_search_ids_and_error_result(self):
        # Missing id synthesized and matched to google_search_result; is_error -> success=False.
        response = {
            "status": "completed",
            "steps": [
                {"type": "google_search_call", "arguments": {"queries": ["q"]}},
                {"type": "google_search_result", "call_id": "x", "is_error": True, "result": []},
                {"type": "model_output", "content": [{"type": "text", "text": "fallback"}]},
            ],
        }
        opener = _Opener(_Response(response))
        sample = _gemini_model(opener).sample(InteractionContext([Message("user", "hi")]), sample_params=NO_RETRY)
        sc, sr, _ = sample.items
        self.assertTrue(sc.call_id.startswith("gemini_mcall_"))
        self.assertEqual(sr.call_id, sc.call_id)
        self.assertFalse(sr.success)

        # Orphan google_search_result fails as retryable ModelResponseError.
        bad = {
            "status": "completed",
            "steps": [{"type": "google_search_result", "call_id": "missing", "result": []}],
        }
        with self.assertRaisesRegex(ModelResponseError, "no matching call") as caught:
            _gemini_model(_Opener(_Response(bad))).sample(
                InteractionContext([Message("user", "hi")]), sample_params=NO_RETRY,
            )
        self.assertIs(caught.exception.retry_state, RetryState.ELIGIBLE)

    def test_cross_provider_adapters_skip_foreign_model_tools(self):
        call = ModelToolCall("google_search", "c1", '{"queries":["q"]}', "gemini-interactions", '{"type":"google_search_call"}')
        res = ModelToolResult("c1", None, True, "google_search", "gemini-interactions", '{"type":"google_search_result"}')
        msg = Message("assistant", "Spain won.", experimental_citations=(ExperimentalCitation(0, 5, url="https://x", title="x"),))
        items = (Message("user", "Who won?"), call, res, msg, Message("user", "Score?"))
        ctx = InteractionContext(items)

        self.assertEqual(len(encode_responses(items)), 3)
        _, msg_encoded = encode_messages(items)
        self.assertEqual(len(msg_encoded), 3)
        self.assertEqual(len(encode_chat(items)), 3)
        _, legacy_contents = encode_gemini_legacy(items)
        self.assertEqual(len(legacy_contents), 3)
        snap = RelaySnapshot.build(ctx, ())
        self.assertEqual(len(snap.records), 3)


class CompactionDisplayAndNodeTests(unittest.TestCase):
    def test_compaction_item_chars_cut_points_transcript_and_suppression(self):
        huge_sig = "X" * 40_000
        call = ModelToolCall(
            "google_search", "c1", '{"queries":["euro 2024"]}',
            "gemini-interactions", json.dumps({"type": "google_search_call", "signature": huge_sig}),
        )
        res = ModelToolResult(
            "c1", None, True, "google_search",
            "gemini-interactions", json.dumps({"type": "google_search_result", "signature": huge_sig}),
        )
        msg = Message("assistant", "Spain won.", experimental_citations=(ExperimentalCitation(0, 5, url="https://a.test", title="a.test"),))
        # Huge signature never inflates _item_chars.
        self.assertLess(_item_chars(call), 100)
        self.assertEqual(_item_chars(res), 0)

        # Sample stays atomic for _cut_points.
        span = (Message("user", "q"), call, res, msg, ModelSampleBoundary(), Message("user", "q2"))
        self.assertEqual(_cut_points(span), [0, 1, 5])

        transcript = _serialize_transcript(span)
        self.assertIn('google_search(queries=["euro 2024"])', transcript)
        self.assertIn("[Sources]: a.test (https://a.test)", transcript)
        self.assertNotIn("XXXX", transcript)

        # WarmPi preserves enable_model_tools for cache hit and rejects model_tool_calls in summary.
        class _Model:
            def __init__(self, sample):
                self.sample_val = sample
                self.calls = []

            def sample(self, context, *, tools=(), sample_params=None):
                self.calls.append((tools, sample_params))
                return self.sample_val

        good_summary = ModelSample(items=(Message("assistant", "## Goal\nKeep going."),), stop_reason="end_turn")
        m_warm = _Model(good_summary)
        ctx = InteractionContext([Message("user", "a" * 200), Message("assistant", "b" * 200), ModelSampleBoundary(), Message("user", "c")])
        WarmPiCompactor(m_warm, keep_recent_tokens=10).compact(ctx, tools=LOCAL_TOOLS)
        self.assertIsNone(m_warm.calls[0][1].enable_model_tools)

        bad_summary = ModelSample(items=(call, res, Message("assistant", "## Goal\nSearched.")), stop_reason="end_turn")
        with self.assertRaisesRegex(CompactionError, "model tool calls"):
            WarmPiCompactor(_Model(bad_summary), keep_recent_tokens=10).compact(ctx, tools=LOCAL_TOOLS)

        # PiCompactor forces enable_model_tools=False.
        m_pi = _Model(good_summary)
        PiCompactor(m_pi, keep_recent_tokens=10).compact(ctx, tools=LOCAL_TOOLS)
        self.assertIs(m_pi.calls[0][1].enable_model_tools, False)

    def test_terminal_display_and_node_ui(self):
        call = ModelToolCall(
            "google_search", "c1", '{"queries":["q1","q2"]}',
            "gemini-interactions", '{"type":"google_search_call","signature":"SECRET"}',
        )
        res = ModelToolResult(
            "c1", None, True, "google_search",
            "gemini-interactions", '{"type":"google_search_result","result":[{"search_suggestions":"<style>x</style>"}],"signature":"SECRET"}',
        )
        c1 = ExperimentalCitation(0, 5, url="https://example.com/1", title="example.com")
        c2 = ExperimentalCitation(6, 10, url="https://example.com/1", title="example.com")  # duplicate
        c3 = ExperimentalCitation(6, 10, url="javascript:alert(1)", title="bad.test")
        msg = Message("assistant", "Spain won.", experimental_citations=(c1, c2, c3))

        rendered = InteractionItemRenderer(color=False).render_items((call, res, msg))
        joined = "\n".join(item.text for item in rendered)
        self.assertIn("[model-tool-call] google_search (c1)\nqueries: q1; q2", joined)
        self.assertIn("[model-tool-ret]  google_search (c1) [ok]", joined)
        self.assertIn("Sources:\n[1] example.com <https://example.com/1>\n[2] bad.test <javascript:alert(1)>", joined)
        self.assertNotIn("SECRET", joined)
        self.assertNotIn("<style>", joined)
        # Assistant markdown block stays markdown; Sources block has label=None and is_markdown=False.
        self.assertTrue(rendered[2].is_markdown)
        self.assertEqual(rendered[2].label, "assistant")
        self.assertFalse(rendered[3].is_markdown)
        self.assertIsNone(rendered[3].label)

        # Node renderer + gists + styles + run summary.
        chat_style = next(style for style in NODE_STYLES if style.name == "chat")
        self.assertIn("model_tool_call", chat_style.fold)
        self.assertIn("model_tool_result", chat_style.fold)

        call_rec = interaction_item_to_dict(call)
        res_rec = interaction_item_to_dict(res)
        msg_rec = interaction_item_to_dict(msg)
        self.assertEqual(node_gist(call_rec), "q1; q2")
        self.assertEqual(node_gist(res_rec), "ok")

        class _Linker:
            def line(self, line_num):
                return f"#L{line_num}"
            def pointer_spans(self, text):
                return ()

        node_renderer = NodeRenderer(_Linker(), {}, {}, fold=chat_style.fold)
        html_call = node_renderer.item(1, call_rec)
        html_res = node_renderer.item(2, res_rec)
        html_msg = node_renderer.item(3, msg_rec)
        self.assertIn("[model-tool-call] google_search", html_call)
        self.assertIn("queries: q1; q2", html_call)
        self.assertNotIn("SECRET", html_call)
        self.assertIn("[model-tool-ret] google_search [ok]", html_res)
        self.assertNotIn("SECRET", html_res)
        self.assertIn('<a href="https://example.com/1">example.com</a>', html_msg)
        # Non-http(s) URLs must never become clickable links.
        self.assertNotIn('href="javascript:', html_msg)

        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / "ctx._private"
            private.mkdir()
            log_path = private / "context.jsonl"
            save_interaction_save(log_path, InteractionContext([Init("ctx"), Message("user", "hi"), call, res, msg]))
            nctx = NodeContext(1, "ctx", private)
            nctx.refresh()
            self.assertIn("1 tool call (1 google_search)", node_run_summary(nctx, 2, 3))


class CatalogAndFrontendConfigTests(unittest.TestCase):
    def test_catalog_ini_and_cli_option_and_build_model(self):
        catalog = parse_model_catalog(
            "[catalog]\nversion = 4\n"
            "[model.gemini-4-hydrogen-search]\n"
            "endpoint.api = gemini-interactions\n"
            "endpoint.url = https://generativelanguage.googleapis.com/v1/interactions\n"
            "endpoint.model = gemini-4-hydrogen\n"
            "endpoint.auth = none\n"
            "endpoint.google_search = true\n"
        )
        binding = catalog.bind("gemini-interactions", "gemini-4-hydrogen-search")
        self.assertTrue(binding.endpoint.google_search)
        self.assertIn("google_search=true", render_model_catalog(catalog))
        self.assertIs(_debug_entry(binding)["endpoint"]["google_search"], True)

        # Invalid API or value in catalog rejected.
        with self.assertRaisesRegex(ValueError, "requires endpoint.api gemini-interactions"):
            parse_model_catalog(
                "[catalog]\nversion = 4\n"
                "[model.bad]\nendpoint.api = messages\n"
                "endpoint.url = https://api.anthropic.com/v1/messages\n"
                "endpoint.model = x\nendpoint.auth = none\n"
                "endpoint.google_search = true\n"
            )
        with self.assertRaisesRegex(ValueError, "must be true, false, or null"):
            parse_model_catalog(
                "[catalog]\nversion = 4\n"
                "[model.bad]\nendpoint.api = gemini-interactions\n"
                "endpoint.url = https://generativelanguage.googleapis.com/v1/interactions\n"
                "endpoint.model = gemini-4-hydrogen\nendpoint.auth = none\n"
                "endpoint.google_search = maybe\n"
            )

        # CLI parser: bare flag = True, =False overrides catalog.
        parser = build_parser("test")
        args_on = prepare_namespace(
            parser.parse_args(["--model", "gemini-4-hydrogen", "--endpoint-google-search", "--endpoint-auth", "none"]),
        )
        self.assertTrue(args_on.model_binding.endpoint.google_search)
        built = build_model(args_on)
        self.assertEqual(built.endpoint.model_tools, (GeminiGoogleSearch(),))

        args_off = prepare_namespace(
            parser.parse_args(["--model", "gemini-4-hydrogen-search", "--endpoint-google-search=False"]),
            catalog=catalog,
        )
        self.assertFalse(args_off.model_binding.endpoint.google_search)
        built_off = build_model(args_off, catalog=catalog)
        self.assertEqual(built_off.endpoint.model_tools, ())

        # Non-gemini-interactions API rejected early before credentials load.
        with self.assertRaisesRegex(ValueError, "requires --endpoint-api gemini-interactions"):
            prepare_namespace(parser.parse_args(["--model", "claude-opus-5.5", "--endpoint-google-search"]))

        # Warning text differs with/without local tools.
        self.assertIn("unsandboxed local tools", google_search_warning(local_tools=True))
        self.assertNotIn("unsandboxed local tools", google_search_warning(local_tools=False))

    def test_auto_applies_endpoint_google_search_to_gemini_roles_only(self):
        from pythia.interaction._auto_config import resolve_config
        from pythia.interaction.auto import _Session
        from pythia.interaction.cli import _startup_notices
        from types import SimpleNamespace

        # CLI startup notice includes the Google Search warning when enabled.
        parser = build_parser("test")
        args = prepare_namespace(
            parser.parse_args(["--model", "gemini-4-hydrogen", "--endpoint-google-search", "--endpoint-auth", "none"]),
        )
        args.enable_default_tools = True
        notices = []
        state = SimpleNamespace(
            notice=notices.append,
            trace=None,
            headless=True,
            icron=None,
            afk=None,
            ui=None,
        )
        save = SimpleNamespace(notices=(), shown=Path("save.jsonl"), private=None)
        _startup_notices(state, args, save)
        self.assertTrue(any("Gemini Google Search grounding is enabled" in n for n in notices))

        # Auto applies endpoint_google_search to gemini-interactions roles only.
        with tempfile.TemporaryDirectory() as tmp:
            settings = resolve_config(
                None,
                {"model": "gemini-4-hydrogen", "endpoint_auth": "none"},
                role_models={-1: "claude-opus-5.5"},
                roles=(1, -1),
            )
            settings.gemini_interactions_options = {"endpoint_google_search": True}
            session = _Session(Path(tmp) / "auto-save", settings)
            self.assertIs(session.bindings[1].endpoint.google_search, True)
            self.assertIsNone(session.bindings[-1].endpoint.google_search)
            self.assertTrue(any("Gemini Google Search grounding is enabled" in n for n in session._tool_notices()))


if __name__ == "__main__":
    unittest.main()
