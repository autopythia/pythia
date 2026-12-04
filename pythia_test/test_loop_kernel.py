"""run_turn with a scripted model and a host that records every call."""

from __future__ import annotations

import contextlib
import select
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from pythia.interaction import ContextPrefix, Environment, Init, InteractionContext, Message
from pythia.interaction import InteractionItemRenderer
from pythia.interaction import ModelSample, Tool, ToolCall, ToolOutcome, ToolResult, ToolSpec
from pythia.interaction.claude_relay._cli_protocol import NativeStreamInterrupted, NativeToolInputRewritten
from pythia.interaction.claude_relay._mcp import MCPError, NativeToolRejected
from pythia.interaction.claude_relay._recovery import DeliveryUnacknowledged, ExpiredCall, NativeMCPTimeout
from pythia.interaction.environment import current_cancel, current_results_due
from pythia.interaction.items import ModelFailure, ModelSampleBoundary, SampleMetadata, TurnSummary
from pythia.interaction.loop import Interrupt, MissingFinalText, Preemption, SampleLimitExceeded, Steer
from pythia.interaction.loop import TurnHost, TurnResult, run_turn
from pythia.interaction.loop import Urgency, command_urgency, escalated_stop
from pythia.interaction.loop import kernel
from pythia.interaction.loop.preemption import CANCEL_RETRY, CANCEL_STEER, CANCEL_STOP
from pythia.interaction.compaction import CompactionResult, NothingToCompact
from pythia.interaction.model import ModelCancelled, ModelContinuationExpired, ModelContextWindowError
from pythia.interaction.model import ModelError, ModelRateLimitError, ModelRefusal, ModelResponseError
from pythia.interaction.model import ModelAuthenticationError, ModelTimeoutError
from pythia.interaction.model import ModelTransportError
from pythia.interaction.model_catalog import ERROR_RETRY_CLASSES
from pythia.interaction.model import RetryState
from pythia.interaction.model import SampleParams
from pythia.interaction.runtime_config import InteractionConfigSnapshot


def _call(call_id, name="probe"):
    return ToolCall(name=name, call_id=call_id, arguments_json="{}")


def _answer(text):
    return ModelSample((Message("assistant", text),))


def _calls(*calls):
    return ModelSample(tuple(calls))


def _expired():
    return ModelContinuationExpired('expired', failure=ModelFailure(
        'ModelContinuationExpired', 'Native MCP operation expired', provider='claude-relay',
        error_code='native_mcp_timeout'))


def _rejected():
    """A rejected tool name, as the Claude relay raises it: eligible for a retry,
    with its failure."""
    error = NativeToolRejected('probe', 'mcp__pythia__probe')
    error.failure = ModelFailure('NativeToolRejected', str(error), provider='claude-relay',
                                 error_code='native_tool_name_rejected')
    return error


def _rate_limited(retry_after=None):
    """A rate limit, as an HTTP adapter raises it once its own retries are
    used up: eligible, with the last response's Retry-After."""
    return ModelRateLimitError('Messages HTTP 429: slow down', failure=ModelFailure(
        'rate_limit', 'Messages HTTP 429: rate limited', provider='messages', http_status=429,
        error_code='rate_limit_error', attempt_count=3), retry_after_seconds=retry_after)


def _transient(error_type=ModelTransportError, category='http_error', http_status=503):
    """A transient HTTP failure, as an adapter raises it for the turn loop's
    own samples, with no retries of its own: eligible, with its failure."""
    return error_type('transient', failure=ModelFailure(
        category, 'Messages request failed', provider='messages', http_status=http_status,
        attempt_count=1), retry_state=RetryState.ELIGIBLE)


def _record_waits(test):
    """Have run_turn record each wait before a retry instead of waiting; the
    waits themselves are RetryWaitTests'."""
    waits = []
    patcher = mock.patch.object(kernel, '_wait_to_auto_retry',
                                lambda host, seconds: waits.append(seconds))
    patcher.start()
    test.addCleanup(patcher.stop)
    return waits


def _default_delays(*seconds):
    """Every class's waits, for the tests of the wait itself."""
    return mock.patch.object(kernel, 'AUTO_RETRY_DELAYS_SECONDS', seconds)


_EXPIRED_NOTICE = 'Model continuation expired; restarting from saved tool results in {} s ({}/8).'


class _Model:
    def __init__(self, host, *script):
        self.host, self.script, self.retired, self.threads = host, list(script), 0, set()

    def sample(self, context, *, tools=(), sample_params=None):
        self.threads.add(threading.get_ident())
        self.host.events.append(("sample", len(context)))
        step = self.script.pop(0)
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return step

    def retire(self):
        self.retired += 1


class _ParkingModel(_Model):
    """A model that can keep its work after a yield, as the Claude relay keeps its
    process waiting for the batch's results (doc/claude-relay-warm-yield-plan.md)."""

    def __init__(self, host, *script):
        super().__init__(host, *script)
        self.parked = 0

    def park(self):
        self.parked += 1


class _Host(TurnHost):
    def __init__(self, stop_after_calls=None):
        self.events, self.stop, self.retryable, self.notices = [], False, 0, []
        self.stop_after_calls, self.calls_run, self.threads = stop_after_calls, 0, set()

    def append(self, context, items):
        self.threads.add(threading.get_ident())
        items = tuple(items)
        context.extend(items)
        self.events.append(("append", tuple(type(i).__name__ for i in items)))

    def show(self, items):
        self.events.append(("show", len(tuple(items))))

    def phase(self, phase):
        self.events.append(("phase", phase))

    def should_stop(self):
        if self.stop_after_calls is not None and self.calls_run >= self.stop_after_calls:
            self.stop = True
        return self.stop

    def interrupt(self):
        self.events.append(("interrupt",))
        return super().interrupt()

    def trace(self, op, **tags):
        events = self.events

        class _Trace:
            def __enter__(self):
                events.append(("trace", op))

            def __exit__(self, *exc):
                events.append(("trace-end", op))
        return _Trace()

    def notice(self, text):
        self.notices.append(text)

    def retryable_failure(self):
        self.retryable += 1


class _TracingHost(_Host):
    """Also records each traced operation's tags."""

    def __init__(self):
        super().__init__()
        self.traced = []

    def trace(self, op, **tags):
        self.traced.append((op, tags))
        return super().trace(op, **tags)


class _ErrorHost(_Host):
    """Also records, in one list, each notice and each error it shows."""

    def __init__(self):
        super().__init__()
        self.shown = []

    def notice(self, text):
        super().notice(text)
        self.shown.append(text)

    def show_error(self, exc):
        self.shown.append(exc)


class _LiveHost(_Host):
    """A host whose compaction settings change during a turn, as /config
    changes the CLI's (TurnHost.compaction_config): ``live`` gives them as they
    are at each compaction point, the last of them from then on."""

    def __init__(self, *live):
        super().__init__()
        self.live = list(live)

    def compaction_config(self, config):
        now = self.live.pop(0) if len(self.live) > 1 else self.live[0]
        return config.with_compaction(now)


class _ParamsModel(_Model):
    """Also records each sample's params."""

    def __init__(self, host, *script):
        super().__init__(host, *script)
        self.params = []

    def sample(self, context, *, tools=(), sample_params=None):
        self.params.append(sample_params)
        return super().sample(context, tools=tools, sample_params=sample_params)


def _environment(host, *, inject=None):
    def handler(arguments, *, timeout_seconds=None):
        host.calls_run += 1
        host.events.append(("tool", host.calls_run))
        messages = ()
        if inject is not None and host.calls_run == inject:
            messages = (Message("user", "injected"),)
        return ToolOutcome(output=f"ran {host.calls_run}", user_messages=messages)
    return Environment((Tool(ToolSpec("probe", "Probe.", {"type": "object"}), handler),))


def _context():
    return InteractionContext((Init(model="scripted"), Message("user", "task")))


def _config(**values):
    return InteractionConfigSnapshot(**values)


class RunTurnTests(unittest.TestCase):
    def setUp(self):
        self.waits = _record_waits(self)

    def test_continuation_recovery_retries_sampling_not_tools(self):
        host, context = _Host(), _context()
        model = _Model(host, _calls(_call('a')), _expired(), _answer('recovered'))
        result = run_turn(context, model, _environment(host), _config(max_samples=2), host)
        self.assertEqual(result.final_text, 'recovered')
        self.assertEqual(host.calls_run, 1)
        self.assertEqual(host.notices, [_EXPIRED_NOTICE.format(2, 1)])
        self.assertEqual(self.waits, [2])
        self.assertEqual(host.retryable, 0)
        metadata = [i for i in context if isinstance(i, SampleMetadata)]
        self.assertEqual(metadata[-1].recovery, (kernel.CONTINUATION_RECOVERY,))
        self.assertEqual(metadata[-1].request_attempts, 1)
        order = [e for e in host.events if e[0] in ('append', 'sample', 'tool')]
        failure = next(n for n,e in enumerate(order) if e[0] == 'append' and 'ModelFailure' in e[1])
        self.assertEqual(order[failure + 1][0], 'sample')

    def test_each_sample_gets_its_own_attempts_across_tool_batches_and_compaction(self):
        host, context = _Host(), _context()
        model = _Model(host, _expired(), _calls(_call('a')), _expired(), _answer('done'))
        with _fake_compaction(host, due=False), mock.patch.object(
                kernel, 'auto_compaction_due', side_effect=[False, True, False, False]):
            result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, 'done')
        self.assertEqual(host.calls_run, 1)
        # The second sample starts at its first attempt again.
        self.assertEqual(host.notices, [_EXPIRED_NOTICE.format(2, 1)] * 2)
        self.assertEqual(self.waits, [2, 2])
        self.assertEqual(host.retryable, 0)
        self.assertIn(('compacted',), host.events)
        self.assertEqual([i.recovery for i in context if isinstance(i, SampleMetadata)],
                         [(kernel.CONTINUATION_RECOVERY,)] * 2)

    def test_failed_failure_checkpoint_prevents_relaunch(self):
        class CannotSave(_Host):
            def append(self, context, items):
                if any(isinstance(i, ModelFailure) for i in items):
                    raise OSError('save failed')
                super().append(context, items)
        host = CannotSave()
        model = _Model(host, _expired(), _answer('never'))
        with self.assertRaisesRegex(OSError, 'save failed'):
            run_turn(_context(), model, _environment(host), _config(), host)
        self.assertEqual(len(model.script), 1)
        self.assertEqual(host.notices, [])

    def test_stop_or_steering_rechecked_before_cold_retry(self):
        class StopAfterNotice(_Host):
            def notice(self, text):
                super().notice(text)
                self.stop = True
        host = StopAfterNotice()
        model = _Model(host, _expired(), _answer('never'))
        self.assertEqual(run_turn(_context(), model, _environment(host), _config(), host).kind, 'stopped')
        self.assertEqual(len(model.script), 1)
        class SteerAfterNotice(_Host):
            def interrupt(self):
                return Steer((Message('user', 'steer recovery'),)) if self.notices else Interrupt.CONTINUE
        host, context = SteerAfterNotice(), _context()
        model = _Model(host, _expired(), _answer('done'))
        run_turn(context, model, _environment(host), _config(), host)
        self.assertIn(Message('user', 'steer recovery'), context.items)

    def test_generic_transport_error_and_unresolved_context_do_not_auto_retry(self):
        for unresolved in (False, True):
            host, context = _Host(), _context()
            if unresolved:
                context.append(_call('unresolved'))
            error = _expired() if unresolved else ModelTransportError('other transport error')
            model = _Model(host, error, _answer('never'))
            with self.subTest(unresolved=unresolved), self.assertRaises(ModelTransportError):
                run_turn(context, model, _environment(host), _config(), host)
            self.assertEqual(host.calls_run, 0)
            self.assertEqual(host.notices, [])
            self.assertEqual(len(model.script), 1)
            # The loop's own check blocks the expiry; the other error never claimed a retry.
            self.assertIs(error.retry_state, RetryState.BLOCKED if unresolved else RetryState.NONE)

    def test_marker_contract_and_loop_defenses_require_metadata_and_no_partial_output(self):
        with self.assertRaises(TypeError):
            ModelContinuationExpired('no metadata')
        with self.assertRaises(ValueError):
            ModelContinuationExpired('partial', failure=_expired().failure, completed_items=(_call('a'),))
        for field, value in (('failure', None), ('completed_items', (_call('a'),))):
            error = _expired()
            setattr(error, field, value)  # a provider violating the marker contract
            host, context = _Host(), _context()
            model = _Model(host, error, _answer('never'))
            with self.subTest(field=field), self.assertRaises(ModelContinuationExpired):
                run_turn(context, model, _environment(host), _config(), host)
            self.assertEqual(host.notices, [])
            self.assertEqual(host.calls_run, 0)
            self.assertIs(error.retry_state, RetryState.BLOCKED)

    def test_saves_each_result_before_the_next_call_and_ends(self):
        host, context = _Host(), _context()
        model = _Model(host, _calls(_call("a"), _call("b")), _answer("done"))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result, TurnResult("ended", "done"))
        appends = [e for e in host.events if e[0] in ("append", "tool")]
        self.assertEqual(appends[1:5], [("tool", 1), ("append", ("ToolResult",)),
                                        ("tool", 2), ("append", ("ToolResult",))])
        self.assertEqual(appends[0][0], "append")  # the response, before any tool
        self.assertIn("ToolCall", appends[0][1])
        self.assertIsInstance(context.items[-1], TurnSummary)
        self.assertEqual(context.pending_tool_calls(), ())
        self.assertEqual(model.retired, 0)  # kept after a final answer (see below)
        self.assertEqual(model.threads | host.threads, {threading.get_ident()})

    def test_the_model_is_retired_when_a_turn_ends_other_than_with_a_final_answer(self):
        # After a final answer a model may keep its work for the next turn, as
        # the Claude relay keeps its native process; a stop or a failure leaves
        # nothing to keep. After a yield, a model that can't park is retired too.
        outcomes = {}
        host = _Host()
        model = _Model(host, _answer("done"))
        outcomes["ended"] = (run_turn(_context(), model, _environment(host), _config(), host).kind,
                             model.retired)
        host = _Host(stop_after_calls=1)
        model = _Model(host, _calls(_call("a"), _call("b")))
        outcomes["stopped"] = (run_turn(_context(), model, _environment(host), _config(), host).kind,
                               model.retired)
        host = _Host()
        model = _Model(host, _calls(_call("a")))
        outcomes["yielded"] = (run_turn(_context(), model, _environment(host), _config(), host,
                                        control=_Control(host, after_calls=1)).kind, model.retired)
        host = _Host()
        model = _Model(host, ModelTransportError("lost"))
        with self.assertRaises(ModelTransportError):
            run_turn(_context(), model, _environment(host), _config(), host)
        outcomes["failed"] = ("failed", model.retired)
        self.assertEqual(outcomes, {"ended": ("ended", 0), "stopped": ("stopped", 1),
                                    "yielded": ("yielded", 1), "failed": ("failed", 1)})

    def test_after_a_yield_a_model_that_can_park_is_parked(self):
        host = _Host()
        model = _ParkingModel(host, _calls(_call("a")))
        result = run_turn(_context(), model, _environment(host), _config(), host,
                          control=_Control(host, after_calls=1))
        self.assertEqual((result.kind, model.parked, model.retired), ("yielded", 1, 0))
        # Only after a yield: a stop retires it, and a final answer leaves it be.
        host = _Host(stop_after_calls=1)
        model = _ParkingModel(host, _calls(_call("a"), _call("b")))
        self.assertEqual(run_turn(_context(), model, _environment(host), _config(), host).kind,
                         "stopped")
        self.assertEqual((model.parked, model.retired), (0, 1))
        host = _Host()
        model = _ParkingModel(host, _answer("done"))
        self.assertEqual(run_turn(_context(), model, _environment(host), _config(), host).kind,
                         "ended")
        self.assertEqual((model.parked, model.retired), (0, 0))

    def test_each_call_runs_with_its_samples_results_due_and_is_traced(self):
        host, context = _TracingHost(), _context()
        due = time.monotonic() + 30
        seen = []

        def record(arguments, *, timeout_seconds=None):
            seen.append(current_results_due())
            return ToolOutcome("ok")
        model = _Model(host, ModelSample((_call("a", "t0"), _call("b", "t0")), results_due=due),
                       _calls(_call("c", "t0")), _answer("done"))
        result = run_turn(context, model, _tools(record), _config(), host)
        self.assertEqual(result, TurnResult("ended", "done"))
        self.assertEqual(seen, [due, due, None])  # a sample without one, as from HTTP
        self.assertIsNone(current_results_due())
        calls = [tags for op, tags in host.traced if op == "tool_call"]
        self.assertEqual([(tags["call_id"], tags["tool"]) for tags in calls],
                         [("a", "t0"), ("b", "t0"), ("c", "t0")])
        self.assertTrue(all(25 < tags["results_due_in_seconds"] <= 30 for tags in calls[:2]))
        self.assertIsNone(calls[2]["results_due_in_seconds"])

    def test_injected_messages_wait_for_the_whole_batch(self):
        host, context = _Host(), _context()
        model = _Model(host, _calls(_call("a"), _call("b")), _answer("done"))
        run_turn(context, model, _environment(host, inject=1), _config(), host)
        kinds = [type(i).__name__ for i in context.items]
        start = kinds.index("ToolResult")
        self.assertEqual(kinds[start:start + 3], ["ToolResult", "ToolResult", "Message"])
        self.assertEqual(context.items[start + 2].content, "injected")

    def test_stop_before_a_tool_call_leaves_unstarted_calls_unanswered(self):
        host, context = _Host(stop_after_calls=1), _context()
        model = _Model(host, _calls(_call("a"), _call("b")))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.kind, "stopped")
        self.assertEqual(host.calls_run, 1)
        self.assertEqual([c.call_id for c in context.pending_tool_calls()], ["b"])
        self.assertEqual(model.retired, 1)

    def test_interrupt_runs_once_right_before_each_sample(self):
        host, context = _Host(), _context()
        model = _Model(host, _calls(_call("a"), _call("b")), _answer("done"))
        run_turn(context, model, _environment(host), _config(), host)
        order = [e[0] for e in host.events if e[0] in ("interrupt", "sample", "tool")]
        self.assertEqual(order, ["interrupt", "sample", "tool", "tool", "interrupt", "sample"])

    def test_interrupt_stop_returns_stopped_without_sampling(self):
        class Stopping(_Host):
            def interrupt(self):
                return Interrupt.STOP
        host = Stopping()
        model = _Model(host)
        result = run_turn(_context(), model, _environment(host), _config(), host)
        self.assertEqual(result.kind, "stopped")
        self.assertEqual(model.retired, 1)

    def test_a_steer_is_saved_right_before_the_sample_and_continues_the_turn(self):
        class Steering(_Host):
            steered = False

            def interrupt(self):
                super().interrupt()
                if self.calls_run and not self.steered:
                    self.steered = True
                    return Steer((Message("user", "also this"), Message("user", "and that")))
                return Interrupt.CONTINUE
        host, context = Steering(), _context()
        model = _Model(host, _calls(_call("a")), _answer("done"))
        run_turn(context, model, _environment(host), _config(), host)
        kinds = [type(item).__name__ for item in context.items]
        start = kinds.index("ToolResult") + 1
        self.assertEqual([item.content for item in context.items[start:start + 2]],
                         ["also this", "and that"])
        self.assertIn(("sample", start + 2), host.events)  # the next sample saw both
        # Like tool-injected messages: no UserInteractionBoundary, so the
        # provider turn (e.g. Codex turn state) continues.
        self.assertNotIn("UserInteractionBoundary", kinds)
        with self.assertRaises(ValueError):
            Steer(())

    def test_failed_sample_saves_partial_output_and_closes_its_calls(self):
        host, context = _Host(), _context()
        error = ModelTransportError("lost", completed_items=(_call("a"),))
        model = _Model(host, error)
        with self.assertRaises(ModelTransportError):
            run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(host.calls_run, 0)
        self.assertEqual(host.retryable, 1)
        self.assertIsInstance(context.items[-2], ModelSampleBoundary)
        closing = context.items[-1]
        self.assertIsInstance(closing, ToolResult)
        self.assertFalse(closing.success)
        self.assertIn("Not executed", closing.output)
        self.assertEqual(model.retired, 1)

    def test_failure_after_a_stop_request_is_a_stop(self):
        host, context = _Host(), _context()

        def retired_by_stop():
            host.stop = True
            return ModelTransportError("retired", completed_items=(Message("assistant", "par"),))
        model = _Model(host, retired_by_stop)
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.kind, "stopped")
        self.assertEqual(host.retryable, 0)
        self.assertEqual(context.items[-2].content, "par")  # the partial output is saved

    def test_overflow_compacts_and_retries_at_most_once(self):
        host, context = _Host(), _context()
        model = _Model(host, ModelContextWindowError("full"), ModelContextWindowError("full"))
        with _fake_compaction(host, due=False):
            with self.assertRaises(ModelContextWindowError):
                run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual([e for e in host.events if e[0] == "compacted"], [("compacted",)])
        self.assertEqual(host.notices, [kernel.OVERFLOW_NOTICE])
        self.assertEqual(host.retryable, 1)

    def test_a_compaction_that_a_stop_fails_is_a_stop(self):
        for overflow, stopping in ((False, True), (True, True), (False, False), (True, False)):
            host, context = _Host(), _context()
            script = (ModelContextWindowError("full"),) if overflow else ()
            model = _Model(host, *script, _answer("never"))

            class Compactor:
                def compact(self, context, *, tools=(), sample_params=None):
                    host.stop = stopping  # e.g. a stop that retired the model
                    raise ModelTransportError("retired")
            with self.subTest(overflow=overflow, stopping=stopping), \
                    mock.patch.object(kernel, "auto_compaction_due", return_value=not overflow), \
                    mock.patch.object(kernel, "uses_host_auto_compaction", return_value=True), \
                    mock.patch.object(kernel, "create_default_compactor", return_value=Compactor()):
                if stopping:
                    result = run_turn(context, model, _environment(host), _config(), host)
                    self.assertEqual(result.kind, "stopped")
                    self.assertEqual(host.retryable, 0)
                else:
                    with self.assertRaises(ModelTransportError):
                        run_turn(context, model, _environment(host), _config(), host)
                    self.assertEqual(host.retryable, 1 if overflow else 0)
                self.assertEqual(len(model.script), 1)  # never sampled again
                self.assertEqual(model.retired, 2)  # the compaction's end, then the turn's

    def test_due_compaction_runs_before_the_interrupt_and_sample(self):
        host, context = _Host(), _context()
        model = _Model(host, _answer("done"))
        with _fake_compaction(host, due=True):
            run_turn(context, model, _environment(host), _config(), host)
        order = [e[0] if e[0] != "trace" else e for e in host.events
                 if e[0] in ("compacted", "interrupt", "sample", "trace")]
        self.assertEqual(order, [("trace", "compact"), "compacted", "interrupt",
                                 ("trace", "sample"), "sample"])

    def test_each_compaction_point_reads_the_compaction_settings_that_the_host_gives(self):
        # As /config changes them during a turn: the threshold at each point, and
        # the next sample's compaction policy, for a model that compacts on its
        # server; the rest of the config stays the turn's.
        host = _LiveHost(_config(), _config(auto_compaction_context_tokens=100,
                                            max_output_tokens=99))
        model = _ParamsModel(host, _calls(_call("a")), _answer("done"))
        seen = []

        def due(model, context, config):
            seen.append(config.auto_compaction_context_tokens)
            return False
        with mock.patch.object(kernel, "auto_compaction_due", side_effect=due):
            result = run_turn(_context(), model, _environment(host),
                              _config(max_output_tokens=7), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual(seen, [None, 100])
        self.assertEqual([(params.auto_compaction_context_tokens, params.max_output_tokens)
                          for params in model.params], [(None, 7), (100, 7)])
        # A host that gives none of its own: the turn's.
        config = _config()
        self.assertIs(TurnHost().compaction_config(config), config)

    def test_an_overflow_recovers_as_the_hosts_compaction_settings_say(self):
        # The turn started with automatic compaction off; the host's settings,
        # now on, recover the overflow with a compaction, and the turn goes on.
        host = _LiveHost(_config(enable_auto_compaction=True))
        model = _Model(host, ModelContextWindowError("full"), _answer("done"))
        with _fake_compaction(host, due=False):
            result = run_turn(_context(), model, _environment(host),
                              _config(enable_auto_compaction=False), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual([e for e in host.events if e[0] == "compacted"], [("compacted",)])
        self.assertEqual(host.notices, [kernel.OVERFLOW_NOTICE])

    def test_control_compact_runs_after_batch_before_interrupt_and_next_sample(self):
        seen = []
        due_calls = 0
        checkpoint = CompactionResult(
            items=(ContextPrefix((Message("user", "compacted checkpoint"),)),),
            protocol="coldstart",
        )

        class Control:
            def __init__(self):
                self.pending = None

            def request(self):
                return None

            def take_compact(self):
                req, self.pending = self.pending, None
                return req

        control = Control()

        class Host(_SteeringHost):
            def compacted(self, result):
                self.events.append(("compacted", result.protocol))

        host, context = Host(), _context()

        def trigger(arguments, *, timeout_seconds=None):
            control.pending = SimpleNamespace(focus="keep the trace")
            host.steer("follow-up steer")
            return ToolOutcome("Compaction scheduled")

        env = Environment((Tool(ToolSpec("probe", "Probe.", {"type": "object"}), trigger),))
        model = _Model(host, _calls(_call("c1")), _answer("done"))

        class Compactor:
            def compact(self, ctx, *, tools=(), sample_params=None, instructions=None):
                seen.append((instructions, isinstance(ctx.items[-1], ToolResult)))
                return checkpoint

        def fake_due(model, ctx, cfg):
            nonlocal due_calls
            due_calls += 1
            return False

        with mock.patch.object(kernel, "auto_compaction_due", side_effect=fake_due), \
                mock.patch.object(kernel, "create_default_compactor", return_value=Compactor()):
            result = run_turn(
                context, model, env,
                _config(enable_auto_compaction=False),
                host, control=control,
            )
        self.assertEqual(result.final_text, "done")
        self.assertEqual(due_calls, 1)  # skipped on the requested-compaction iteration
        self.assertEqual(seen, [("keep the trace", True)])
        order = [e[0] if e[0] != "trace" else e for e in host.events
                 if e[0] in ("compacted", "interrupt", "sample", "trace")]
        self.assertEqual(order, [
            "interrupt", ("trace", "sample"), "sample", ("trace", "tool_call"),
            ("trace", "compact"), "compacted", "interrupt", ("trace", "sample"), "sample",
        ])
        # Second sample sees the checkpoint followed by the steer.
        users = [m.content_text for m in context.model_items()
                 if isinstance(m, Message) and m.role == "user"]
        self.assertEqual(users, ["compacted checkpoint", "follow-up steer"])

    def test_control_compact_nothing_to_compact_notifies_and_continues(self):
        class Control:
            def __init__(self):
                self.pending = SimpleNamespace(focus=None)
            def request(self):
                return None
            def take_compact(self):
                req, self.pending = self.pending, None
                return req

        host, context = _Host(), _context()
        model = _Model(host, _calls(_call("c1")), _answer("done"))
        with mock.patch.object(kernel, "run_compaction", side_effect=NothingToCompact("too small")):
            result = run_turn(context, model, _environment(host), _config(), host, control=Control())
        self.assertEqual(result.final_text, "done")
        self.assertIn("Compaction skipped: nothing to compact (too small).", host.notices)

    def test_control_compact_does_not_run_when_stop_requested_after_batch(self):
        class Control:
            def request(self):
                return None
            def take_compact(self):
                return SimpleNamespace(focus=None)

        class Host(_Host):
            def append(self, context, items):
                super().append(context, items)
                if any(isinstance(item, ToolResult) for item in items):
                    self.stop = True

        host, context = Host(), _context()
        model = _Model(host, _calls(_call("c1")), _answer("never"))
        with mock.patch.object(kernel, "run_compaction", side_effect=AssertionError("should not compact")):
            result = run_turn(context, model, _environment(host), _config(), host, control=Control())
        self.assertEqual(result.kind, "stopped")

    def test_compaction_pause_samples_again(self):
        host, context = _Host(), _context()
        paused = ModelSample((Message("assistant", "..."),), stop_reason="compaction")
        model = _Model(host, paused, _answer("done"))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual(len([e for e in host.events if e[0] == "sample"]), 2)

    def test_limits_and_blank_answers_raise_the_shared_types(self):
        host = _Host()
        model = _Model(host, _calls(_call("a")))
        with self.assertRaises(SampleLimitExceeded):
            run_turn(_context(), model, _environment(host), _config(max_samples=1), host)
        host = _Host()
        model = _Model(host, _answer("   "))
        # Without retries: EmptyAnswerTests has them.
        with self.assertRaises(MissingFinalText):
            run_turn(_context(), model, _environment(host), _config(endpoint_error_retries=0),
                     host)
        self.assertEqual(host.retryable, 1)
        self.assertEqual(model.retired, 1)

    def test_turn_result_validation(self):
        with self.assertRaises(ValueError):
            TurnResult("ended", " ")
        with self.assertRaises(ValueError):
            TurnResult("stopped", "text")
        with self.assertRaises(ValueError):
            TurnResult("yielded")
        with self.assertRaises(ValueError):
            TurnResult("ended", "text", note="note")
        with self.assertRaises(ValueError):
            TurnResult("paused")

    def test_a_recorded_yield_ends_the_turn_after_the_saved_batch(self):
        host, context = _Host(), _context()
        model = _Model(host, _calls(_call("a"), _call("b")), _answer("never"))
        result = run_turn(context, model, _environment(host), _config(), host,
                          control=_Control(host, after_calls=1))
        self.assertEqual(result, TurnResult("yielded", note="please review"))
        self.assertEqual(host.calls_run, 2)  # the rest of the batch still runs
        self.assertEqual(context.pending_tool_calls(), ())
        self.assertIsInstance(context.items[-1], TurnSummary)
        self.assertEqual(len([e for e in host.events if e[0] == "sample"]), 1)
        self.assertEqual(model.retired, 1)

    def test_a_yield_on_the_last_allowed_sample_is_a_yield(self):
        host, context = _Host(), _context()
        model = _Model(host, _calls(_call("a")))
        result = run_turn(context, model, _environment(host), _config(max_samples=1), host,
                          control=_Control(host, after_calls=1))
        self.assertEqual(result.kind, "yielded")

    def test_a_stop_during_the_batch_wins_over_a_yield(self):
        host, context = _Host(stop_after_calls=1), _context()
        model = _Model(host, _calls(_call("a"), _call("b")))
        result = run_turn(context, model, _environment(host), _config(), host,
                          control=_Control(host, after_calls=1))
        self.assertEqual(result.kind, "stopped")


class _Control:
    """Reports a handoff note once a given number of calls has run."""

    def __init__(self, host, after_calls):
        self.host, self.after_calls = host, after_calls

    def request(self):
        return "please review" if self.host.calls_run >= self.after_calls else None


class _FakeCompaction:
    def __init__(self, host):
        self.host = host

    def context_items(self):
        return ()

    def display_items(self):
        return ()


def _fake_compaction(host, *, due):
    class Compactor:
        def compact(self, context, *, tools=(), sample_params=None):
            host.events.append(("compacted",))
            return _FakeCompaction(host)
    patches = (
        mock.patch.object(kernel, "auto_compaction_due",
                          side_effect=[due] + [False] * 10),
        mock.patch.object(kernel, "uses_host_auto_compaction", return_value=True),
        mock.patch.object(kernel, "create_default_compactor",
                          return_value=Compactor()),
        mock.patch.object(kernel, "CompactionResult", _FakeCompaction),
    )
    combined = contextlib.ExitStack()
    for patch in patches:
        combined.enter_context(patch)
    return combined


class _SteeringHost(_Host):
    """A host with steers: a queue, and a Preemption that tests flush."""

    def __init__(self, **options):
        super().__init__(**options)
        self.preemption, self.queued = Preemption(), []

    def steer(self, text, level=Urgency.IMMEDIATE):
        self.queued.append(Message("user", text))
        self.preemption.flush(level)

    def interrupt(self):
        answer = super().interrupt()
        if answer is Interrupt.STOP:
            return answer
        self.preemption.take()
        messages, self.queued = tuple(self.queued), []
        return Steer(messages) if messages else answer

    def should_steer(self):
        return self.preemption.due()

    def preemptible(self, cancel, *, retry=False):
        return self.preemption.operation(cancel, retry=retry)


def _results(context):
    return [(item.call_id, item.output, item.success) for item in context
            if isinstance(item, ToolResult)]


def _tools(*handlers):
    """An environment of tools named t0, t1, ... with these handlers."""
    return Environment(tuple(Tool(ToolSpec(f"t{index}", "Tool.", {"type": "object"}), handler)
                             for index, handler in enumerate(handlers)))


def _ok(arguments, *, timeout_seconds=None):
    return ToolOutcome("ok")


class ToolApprovalTests(unittest.TestCase):
    def test_a_host_denial_replaces_execution_and_is_not_traced(self):
        host, context = _TracingHost(), _context()

        def denied(call):
            host.approvals.append(call.call_id)
            return ToolResult(call.call_id, "denied", success=False)
        host.approvals = []
        host.tool_approval = denied
        result = run_turn(context, _Model(host, _calls(_call("a")), _answer("done")),
                          _environment(host), _config(), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual(host.calls_run, 0)
        self.assertEqual(host.approvals, ["a"])
        self.assertEqual(_results(context), [("a", "denied", False)])
        self.assertNotIn(("trace", "tool_call"), host.traced)

    def test_samples_show_as_the_hosts_renderer_renders_them(self):
        shown = []

        class Host(_Host):
            renderer = InteractionItemRenderer(awaits_approval=lambda name: True)

            def show(self, items):
                shown.extend(item.text for item in items)

        host, context = Host(), _context()
        plan = ToolCall("update_plan", "a", '{"plan":[{"step":"Pick","status":"pending"}]}')
        run_turn(context, _Model(host, _calls(plan), _answer("done")),
                 _environment(host), _config(), host)
        self.assertIn("[tool-call] update_plan (#1)\n[plan] Proposed plan\n[plan] [ ] Pick", shown)

    def test_a_host_approval_runs_the_tool_normally(self):
        host, context = _Host(), _context()
        host.tool_approval = lambda call: None
        result = run_turn(context, _Model(host, _calls(_call("a")), _answer("done")),
                          _environment(host), _config(), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual(host.calls_run, 1)
        self.assertEqual(_results(context), [("a", "ran 1", True)])


class SteeringTests(unittest.TestCase):
    """Immediate and preempting steers, and preempting stops, in run_turn."""

    def test_a_steer_shows_its_messages_as_they_are_saved(self):
        host, context = _SteeringHost(), _context()

        def sample():
            host.steer("first")
            host.steer("second")
            return _calls(_call("a", "t0"))
        run_turn(context, _Model(host, sample, _answer("done")), _tools(_ok), _config(), host)
        # Both, right after they're saved, where they enter the context.
        index = host.events.index(("append", ("Message", "Message")))
        self.assertEqual(host.events[index + 1], ("show", 2))

    def test_the_host_says_what_a_skipped_call_s_result_is(self):
        class Rebooting(_SteeringHost):
            def skipped_output(self):
                return "Not executed: rebooting."
        host, context = Rebooting(), _context()

        def sample():
            host.steer("change of plan")
            return _calls(_call("a", "t0"))
        run_turn(context, _Model(host, sample, _answer("done")), _tools(_ok), _config(), host)
        self.assertEqual(_results(context), [("a", "Not executed: rebooting.", False)])

    def test_an_immediate_steer_during_a_sample_skips_its_calls_and_comes_next(self):
        host, context = _SteeringHost(), _context()

        def sample():
            host.steer("change of plan")
            return _calls(_call("a", "t0"), _call("b", "t0"))
        model = _Model(host, sample, _answer("done"))
        result = run_turn(context, model, _tools(_ok), _config(), host)
        self.assertEqual(result.final_text, "done")
        skipped = kernel.SKIPPED_OUTPUT
        self.assertEqual(_results(context), [("a", skipped, False), ("b", skipped, False)])
        kinds = [type(item).__name__ for item in context.items]
        steer = kinds.index("ToolResult") + 2
        self.assertEqual(context.items[steer], Message("user", "change of plan"))
        self.assertIn(("sample", steer + 1), host.events)  # the next sample saw it
        self.assertNotIn("UserInteractionBoundary", kinds)
        self.assertFalse(host.preemption.due())

    def test_a_steer_during_a_final_answer_continues_the_turn(self):
        host, context = _SteeringHost(), _context()

        def sample():
            host.steer("one more thing")
            return _answer("first")
        model = _Model(host, sample, _answer("second"))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, "second")
        texts = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(texts, ["task", "first", "one more thing", "second"])
        self.assertEqual(sum(isinstance(item, TurnSummary) for item in context.items), 1)

    def test_a_steer_on_the_last_allowed_sample_waits_for_the_next_turn(self):
        host, context = _SteeringHost(), _context()

        def sample():
            host.steer("too late")
            return _answer("final")
        model = _Model(host, sample)
        result = run_turn(context, model, _environment(host), _config(max_samples=1), host)
        self.assertEqual(result.final_text, "final")  # no sample is left for the steer
        self.assertEqual([m.content for m in host.queued], ["too late"])

    def test_a_steer_during_a_call_skips_the_rest_of_the_batch(self):
        host, context = _SteeringHost(), _context()

        def steering(arguments, *, timeout_seconds=None):
            host.steer("stop that")
            return ToolOutcome("ran", user_messages=(Message("user", "injected"),))
        model = _Model(host, _calls(_call("a", "t0"), _call("b", "t1"), _call("c", "t1")),
                       _answer("done"))
        run_turn(context, model, _tools(steering, _ok), _config(), host)
        skipped = kernel.SKIPPED_OUTPUT
        self.assertEqual(_results(context), [("a", "ran", True), ("b", skipped, False),
                                             ("c", skipped, False)])
        tail = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(tail[-3:], ["injected", "stop that", "done"])

    def test_a_preempting_steer_cancels_a_sample_without_a_failure(self):
        host, context = _SteeringHost(), _context()

        def sample():
            host.steer("now", Urgency.PREEMPT)
            deadline = time.monotonic() + 5
            while not model.retired and time.monotonic() < deadline:
                time.sleep(0.001)  # the cancel retires the model on a helper thread
            return ModelTransportError("retired", completed_items=(Message("assistant", "par"),))
        model = _Model(host, sample, _answer("done"))
        result = run_turn(context, model, _environment(host), _config(max_samples=1), host)
        self.assertEqual(result.final_text, "done")  # the cancelled sample did not count
        self.assertEqual(model.retired, 1)  # the cancel; the turn ended with a final answer
        self.assertEqual(host.retryable, 0)
        texts = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(texts, ["task", "par", "now", "done"])

    def test_a_preempting_steer_cancels_a_tool_call_s_wait(self):
        host, context = _SteeringHost(), _context()

        def waiting(arguments, *, timeout_seconds=None):
            host.steer("enough", Urgency.PREEMPT)
            token = current_cancel()
            woke = select.select([token.fileno()], [], [], 5)[0]
            return ToolOutcome("cut short" if woke else "waited")
        model = _Model(host, _calls(_call("a", "t0"), _call("b", "t0")), _answer("done"))
        run_turn(context, model, _tools(waiting), _config(), host)
        self.assertEqual(_results(context), [("a", "cut short", True),
                                             ("b", kernel.SKIPPED_OUTPUT, False)])
        self.assertEqual(model.retired, 0)  # a tool's cancel never retires the model

    def test_a_preempting_steer_during_compaction_cancels_and_skips_nothing(self):
        # Compaction is not a preemptible operation: the steer waits for it and
        # comes at the interrupt point right after it, before the next sample.
        host, context = _SteeringHost(), _context()

        class Compactor:
            def compact(self, context, *, tools=(), sample_params=None):
                host.steer("after compacting", Urgency.PREEMPT)
                host.events.append(("compacted",))
                return _FakeCompaction(host)
        model = _Model(host, _answer("done"))
        with _fake_compaction(host, due=True), \
                mock.patch.object(kernel, "create_default_compactor", return_value=Compactor()):
            result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual(model.retired, 1)  # the compaction's end only: nothing was cancelled
        self.assertEqual([e[0] for e in host.events if e[0] in ("compacted", "interrupt", "sample")],
                         ["compacted", "interrupt", "sample"])
        texts = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(texts, ["task", "after compacting", "done"])

    def test_input_after_the_interrupt_point_skips_the_sample(self):
        class Late(_SteeringHost):
            def interrupt(self):
                answer = super().interrupt()
                if not self.steered:
                    self.steered = True
                    self.steer("just in time")  # arrives right after the handover
                return answer
        host, context = Late(), _context()
        host.steered = False
        model = _Model(host, _answer("done"))
        run_turn(context, model, _environment(host), _config(), host)
        samples = [event for event in host.events if event[0] == "sample"]
        self.assertEqual(len(samples), 1)
        self.assertEqual([e[0] for e in host.events if e[0] in ("interrupt", "sample")],
                         ["interrupt", "interrupt", "sample"])
        texts = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(texts, ["task", "just in time", "done"])

    def test_a_stop_beats_a_steer_and_a_recorded_yield_beats_a_steer(self):
        host, context = _SteeringHost(), _context()

        def stopping(arguments, *, timeout_seconds=None):
            host.steer("too late")
            host.stop = True
            return ToolOutcome("ran")
        model = _Model(host, _calls(_call("a", "t0"), _call("b", "t0")))
        self.assertEqual(run_turn(context, model, _tools(stopping), _config(), host).kind,
                         "stopped")
        self.assertEqual([c.call_id for c in context.pending_tool_calls()], ["b"])
        host, context = _SteeringHost(), _context()
        control = SimpleNamespace(note=None, request=lambda: control.note)

        def handing_off(arguments, *, timeout_seconds=None):
            control.note = "Please review."
            host.steer("meanwhile")
            return ToolOutcome("Recorded.")
        model = _Model(host, _calls(_call("y", "t0"), _call("b", "t1")))
        result = run_turn(context, model, _tools(handing_off, _ok), _config(), host,
                          control=control)
        self.assertEqual((result.kind, result.note), ("yielded", "Please review."))
        self.assertEqual(_results(context)[1], ("b", kernel.SKIPPED_OUTPUT, False))
        self.assertEqual([m.content for m in host.queued], ["meanwhile"])  # still pending

    def test_a_preempting_stop_cancels_and_skips_every_later_operation(self):
        host, context = _SteeringHost(), _context()

        def waiting(arguments, *, timeout_seconds=None):
            host.stop = True
            host.preemption.stop(Urgency.PREEMPT)
            woke = select.select([current_cancel().fileno()], [], [], 5)[0]
            return ToolOutcome("cut short" if woke else "waited")
        model = _Model(host, _calls(_call("a", "t0"), _call("b", "t0")))
        self.assertEqual(run_turn(context, model, _tools(waiting), _config(), host).kind,
                         "stopped")
        self.assertEqual(_results(context), [("a", "cut short", True)])
        self.assertEqual([c.call_id for c in context.pending_tool_calls()], ["b"])


class _LevelHost(_SteeringHost):
    """A host whose stops have levels, as the apps' hosts do: both stop
    checks read the Preemption, and a stop drops the queued steers."""

    def request_stop(self, level):
        self.queued = []
        self.preemption.stop(level)

    def should_stop(self):
        level = self.preemption.stop_level
        return level is not None and level >= Urgency.IMMEDIATE

    def stop_requested(self):
        return self.preemption.stop_level is not None


def _compaction_due_after_the_first_sample(host):
    """Compaction that is due at every interrupt point but the first."""
    stack = _fake_compaction(host, due=False)
    stack.enter_context(mock.patch.object(kernel, "auto_compaction_due",
                                          side_effect=[False] + [True] * 10))
    return stack


class StopLevelTests(unittest.TestCase):
    """Stops at the three levels in run_turn, and with flushed steers."""

    def test_a_gentle_stop_lets_the_whole_batch_run_then_stops_before_compacting(self):
        host, context = _LevelHost(), _context()

        def sample():
            host.request_stop(Urgency.QUEUED)  # /exit during the sample
            return _calls(_call("a", "t0"), _call("b", "t1"))

        def stopping(arguments, *, timeout_seconds=None):
            host.request_stop(Urgency.QUEUED)  # and again during a call
            return ToolOutcome("ran")
        model = _Model(host, sample, _answer("never"))
        with _compaction_due_after_the_first_sample(host):
            result = run_turn(context, model, _tools(stopping, _ok), _config(), host)
        self.assertEqual(result.kind, "stopped")
        self.assertEqual(_results(context), [("a", "ran", True), ("b", "ok", True)])
        self.assertEqual(context.pending_tool_calls(), ())
        self.assertEqual([e[0] for e in host.events if e[0] in ("sample", "compacted")],
                         ["sample"])  # no compaction and no sample after the stop
        self.assertFalse(any(isinstance(item, TurnSummary) for item in context.items))

    def test_a_gentle_stop_lets_a_final_answer_end_the_turn(self):
        host, context = _LevelHost(), _context()

        def sample():
            host.request_stop(Urgency.QUEUED)
            return _answer("done")
        result = run_turn(context, _Model(host, sample), _environment(host), _config(), host)
        self.assertEqual((result.kind, result.final_text), ("ended", "done"))
        self.assertIsInstance(context.items[-1], TurnSummary)

    def test_a_gentle_stop_after_a_failed_sample_neither_retries_nor_recovers(self):
        for failure in (ModelTransportError("lost"), _expired()):
            with self.subTest(failure=type(failure).__name__):
                host, context = _LevelHost(), _context()

                def sample():
                    host.request_stop(Urgency.QUEUED)
                    return failure
                model = _Model(host, sample, _answer("never"))
                result = run_turn(context, model, _environment(host), _config(), host)
                self.assertEqual(result.kind, "stopped")
                self.assertEqual(len([e for e in host.events if e[0] == "sample"]), 1)
                self.assertEqual((host.retryable, host.notices), (0, []))

    def test_a_stop_after_the_last_allowed_batch_is_not_a_sample_limit_failure(self):
        for level in Urgency:
            with self.subTest(level=level.name):
                host, context = _LevelHost(), _context()

                def stopping(arguments, *, timeout_seconds=None):
                    host.request_stop(level)
                    return ToolOutcome("ran")
                model = _Model(host, _calls(_call("a", "t0")))
                result = run_turn(context, model, _tools(stopping), _config(max_samples=1),
                                  host)
                self.assertEqual(result.kind, "stopped")
                self.assertEqual(_results(context), [("a", "ran", True)])
        host = _LevelHost()  # without a stop, the limit is still a failure
        with self.assertRaises(SampleLimitExceeded):
            run_turn(_context(), _Model(host, _calls(_call("a", "t0"))), _tools(_ok),
                     _config(max_samples=1), host)

    def test_a_stop_drops_a_flushed_steer_but_keeps_its_calls_from_starting(self):
        host, context = _LevelHost(), _context()

        def sample():
            host.steer("change of plan")  # /steer!, then /exit
            host.request_stop(Urgency.QUEUED)
            return _calls(_call("a", "t0"), _call("b", "t0"))
        tool = mock.Mock(return_value=ToolOutcome("ran"))
        model = _Model(host, sample, _answer("never"))
        result = run_turn(context, model, _tools(tool), _config(), host)
        self.assertEqual(result.kind, "stopped")
        tool.assert_not_called()
        # Not closed as skipped "because the user sent a message": the stop
        # dropped the message. They stay unanswered, as at any level-2 stop.
        self.assertEqual(_results(context), [])
        self.assertEqual([c.call_id for c in context.pending_tool_calls()], ["a", "b"])
        self.assertEqual(host.preemption.stop_level, Urgency.IMMEDIATE)
        texts = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(texts, ["task"])

    def test_a_stop_after_a_flushed_steer_lets_a_final_answer_stand(self):
        host, context = _LevelHost(), _context()

        def sample():
            host.steer("one more thing")
            host.request_stop(Urgency.IMMEDIATE)  # a first Ctrl-C
            return _answer("first")
        model = _Model(host, sample, _answer("never"))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual((result.kind, result.final_text), ("ended", "first"))
        self.assertEqual(len([e for e in host.events if e[0] == "sample"]), 1)


class PreemptionTests(unittest.TestCase):
    def test_a_cancel_runs_once_and_only_while_its_operation_runs(self):
        preemption, cancels = Preemption(), []
        with preemption.operation(lambda: cancels.append(1)) as operation:
            self.assertFalse(operation.skipped)
            preemption.flush(Urgency.IMMEDIATE)  # waits; cancels nothing
            self.assertFalse(operation.cancelled)
            preemption.flush(Urgency.PREEMPT)
            preemption.flush(Urgency.PREEMPT)
            self.assertEqual(preemption.level, Urgency.PREEMPT)
            preemption.stop(Urgency.PREEMPT)
        self.assertTrue(operation.cancelled)
        self.assertEqual(cancels, [1])  # done before the operation ended
        self.assertEqual(preemption.level, Urgency.QUEUED)  # the stop dropped the steers
        self.assertEqual(preemption.stop_level, Urgency.PREEMPT)
        with preemption.operation(lambda: cancels.append(2)) as later:
            self.assertTrue(later.skipped)  # after a preempting stop, nothing starts
        self.assertEqual(cancels, [1])

    def test_a_stop_only_rises_and_skips_operations_from_level_2(self):
        preemption, cancels = Preemption(), []
        preemption.stop(Urgency.QUEUED)  # /exit
        with preemption.operation(lambda: cancels.append(1)) as operation:
            self.assertFalse(operation.skipped)  # the batch may finish
            preemption.flush(Urgency.PREEMPT)  # a stop dropped the steers
            self.assertFalse(preemption.due())
            self.assertEqual(preemption.level, Urgency.QUEUED)
            preemption.stop(Urgency.IMMEDIATE)  # Ctrl-C
            preemption.stop(Urgency.QUEUED)
        self.assertEqual((cancels, preemption.stop_level), ([], Urgency.IMMEDIATE))
        with preemption.operation() as later:
            self.assertTrue(later.skipped)

    def test_steers_flushed_before_a_stop_raise_it_to_level_2_but_never_3(self):
        for flushed in (Urgency.QUEUED, Urgency.IMMEDIATE, Urgency.PREEMPT):
            with self.subTest(flushed=flushed.name):
                preemption, cancels = Preemption(), []
                with preemption.operation(lambda: cancels.append(1)):
                    preemption.flush(flushed)
                    preemption.stop(Urgency.QUEUED)
                    self.assertFalse(preemption.due())
                expected = Urgency.QUEUED if flushed == Urgency.QUEUED else Urgency.IMMEDIATE
                self.assertEqual(preemption.stop_level, expected)
                # Only the preempting steer cancelled; the stop cancels nothing.
                self.assertEqual(cancels, [1] if flushed == Urgency.PREEMPT else [])

    def test_the_notation_and_ctrl_c(self):
        names = ("/exit", "/quit")
        for word, expected in (("/exit", Urgency.QUEUED), ("/quit!", Urgency.IMMEDIATE),
                               ("/exit!!", Urgency.PREEMPT), ("/quit!!!!", Urgency.PREEMPT)):
            with self.subTest(word=word):
                self.assertIs(command_urgency(word, *names), expected)
        for word in ("/exits", "/exit!x", "exit", "!", "", "/steer"):
            with self.subTest(word=word):
                self.assertIsNone(command_urgency(word, *names))
        self.assertIs(command_urgency("/steer!", "/steer"), Urgency.IMMEDIATE)
        self.assertEqual([escalated_stop(level) for level in (None, *Urgency)],
                         [Urgency.IMMEDIATE, Urgency.IMMEDIATE, Urgency.PREEMPT,
                          Urgency.PREEMPT])

    def test_leaving_waits_for_a_slow_cancel_so_it_never_reaches_the_next_operation(self):
        preemption, events = Preemption(), []
        started, release = threading.Event(), threading.Event()

        def slow_cancel():
            started.set()
            release.wait(5)
            events.append("cancelled")
        with preemption.operation(slow_cancel):
            preemption.flush(Urgency.PREEMPT)
            self.assertTrue(started.wait(5))
            threading.Timer(0.05, release.set).start()
        events.append("left")
        self.assertEqual(events, ["cancelled", "left"])
        preemption.take()
        with preemption.operation(lambda: events.append("wrong")) as later:
            self.assertFalse(later.skipped)
        self.assertEqual(events, ["cancelled", "left"])

    def test_operations_do_not_nest_and_a_failed_cancel_is_contained(self):
        preemption = Preemption()

        def broken():
            raise RuntimeError("cannot cancel")
        with preemption.operation(broken) as operation:
            with self.assertRaises(RuntimeError):
                with preemption.operation():
                    pass
            preemption.flush(Urgency.PREEMPT)
        self.assertTrue(operation.cancelled)
        self.assertTrue(preemption.due())

    def test_a_retry_cancel_reaches_only_a_retry_s_operation(self):
        # /cancel!!: a retried attempt or the wait before one, never a first
        # attempt or a tool call; and it skips nothing later.
        preemption, cancels = Preemption(), []
        self.assertFalse(preemption.cancel_retry())  # nothing in flight
        with preemption.operation(lambda: cancels.append("first")) as first:
            self.assertFalse(preemption.cancel_retry())
        self.assertFalse(first.cancelled)
        with preemption.operation(lambda: cancels.append("retry"), retry=True) as retried:
            self.assertTrue(preemption.cancel_retry())
            self.assertFalse(preemption.cancel_retry())  # at most once
        self.assertEqual((retried.cancelled, retried.cancel_reason), (True, CANCEL_RETRY))
        self.assertEqual(cancels, ["retry"])
        self.assertEqual((preemption.level, preemption.stop_level), (Urgency.QUEUED, None))
        with preemption.operation(lambda: cancels.append("next"), retry=True) as later:
            self.assertFalse(later.skipped)
        self.assertEqual(cancels, ["retry"])

    def test_each_cancel_says_what_cancelled_it_and_the_first_one_wins(self):
        kinds = ((lambda p: p.flush(Urgency.PREEMPT), CANCEL_STEER),
                 (lambda p: p.stop(Urgency.PREEMPT), CANCEL_STOP),
                 (lambda p: p.cancel_retry(), CANCEL_RETRY))
        for cancel, reason in kinds:
            for later, _ in kinds:
                with self.subTest(reason=reason):
                    preemption = Preemption()
                    with preemption.operation(lambda: None, retry=True) as operation:
                        cancel(preemption)
                        later(preemption)
                    self.assertEqual((operation.cancelled, operation.cancel_reason),
                                     (True, reason))


class RetryStateTests(unittest.TestCase):
    """ModelError.retry_state: who vouches for a retry, and how it may move."""

    def test_errors_start_none_unless_their_class_vouches_for_a_retry(self):
        failure = _expired().failure
        eligible = (NativeToolRejected('probe'), ModelContinuationExpired('expired', failure=failure),
                    ModelRateLimitError('rate limited'))
        none = (ModelError('failed'), ModelCancelled('cancelled'), ModelTransportError('lost'),
                ModelRefusal({'type': 'refusal'}), MCPError('bad call'),
                NativeMCPTimeout(ExpiredCall('toolu_a', True, False)), DeliveryUnacknowledged(),
                NativeStreamInterrupted('cut'),
                NativeToolInputRewritten('toolu_a', 'probe', 'snapshot', 'detail', adopted=False))
        for error in eligible + none:
            with self.subTest(error=type(error).__name__):
                self.assertIs(error.retry_state,
                              RetryState.ELIGIBLE if error in eligible else RetryState.NONE)
        # Every constructor takes it, as it takes failure.
        self.assertIs(NativeToolRejected('probe', retry_state=RetryState.NONE).retry_state,
                      RetryState.NONE)
        self.assertIs(NativeMCPTimeout(ExpiredCall('toolu_a', True, False),
                                       retry_state=RetryState.ELIGIBLE).retry_state,
                      RetryState.ELIGIBLE)
        self.assertIs(ModelRefusal(retry_state=RetryState.ELIGIBLE).retry_state, RetryState.ELIGIBLE)
        self.assertIs(ModelRateLimitError('x', retry_state=RetryState.NONE).retry_state,
                      RetryState.NONE)
        self.assertEqual([state.value for state in RetryState],
                         ['none', 'eligible', 'blocked', 'retried', 'exhausted', 'cancelled'])

    def test_a_rate_limit_carries_the_provider_s_whole_retry_after(self):
        self.assertIsNone(ModelRateLimitError('x').retry_after_seconds)
        self.assertEqual(ModelRateLimitError('x', retry_after_seconds=7200).retry_after_seconds,
                         7200.0)
        self.assertEqual(ModelRateLimitError('x', retry_after_seconds=0).retry_after_seconds, 0.0)
        for bad in (-1, float('inf'), float('nan'), True, '5'):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    ValueError, 'retry_after_seconds must be a non-negative number or None'):
                ModelRateLimitError('x', retry_after_seconds=bad)
        # Anything that catches transport errors still catches it.
        self.assertTrue(issubclass(ModelRateLimitError, ModelTransportError))

    def test_it_only_moves_forward(self):
        with self.assertRaisesRegex(TypeError, 'retry_state must be a RetryState'):
            ModelError('failed', retry_state='eligible')
        settled_states = (RetryState.BLOCKED, RetryState.RETRIED, RetryState.EXHAUSTED,
                          RetryState.CANCELLED)
        for state in settled_states:
            with self.subTest(state=state), self.assertRaisesRegex(
                    ValueError, "A new ModelError's retry_state must be NONE or ELIGIBLE"):
                ModelError('failed', retry_state=state)
        for settled in settled_states:
            error = ModelError('failed')
            with self.assertRaisesRegex(ValueError, "can't move from NONE to " + settled.name):
                error.retry_state = settled
            error.retry_state = RetryState.ELIGIBLE
            error.retry_state = settled
            for state in RetryState:
                if (settled, state) == (RetryState.RETRIED, RetryState.CANCELLED):
                    continue  # /cancel!! cancelled the attempt that retried it (below)
                with self.subTest(settled=settled, state=state), self.assertRaises(ValueError):
                    error.retry_state = state
            self.assertIs(error.retry_state, settled)
        error = ModelError('failed', retry_state=RetryState.ELIGIBLE)
        error.retry_state = RetryState.RETRIED
        error.retry_state = RetryState.CANCELLED  # the one move after settling
        with self.assertRaises(ValueError):
            error.retry_state = RetryState.RETRIED
        with self.assertRaises(TypeError):
            ModelError('failed').retry_state = None


class SampleRetryTests(unittest.TestCase):
    """A failure the model vouches for is sampled again, within the sample's attempts."""

    def setUp(self):
        self.waits = _record_waits(self)

    def test_a_rejected_tool_name_is_sampled_again_until_an_attempt_succeeds(self):
        host, context = _Host(), _context()
        errors = [_rejected(), _rejected()]
        model = _Model(host, *errors, _answer('done'))
        # Failed attempts don't count toward max_samples.
        result = run_turn(context, model, _environment(host), _config(max_samples=1), host)
        self.assertEqual(result, TurnResult('ended', 'done'))
        self.assertEqual(self.waits, [2, 2])
        # Each notice counts the attempts failed so far, of the attempts in all.
        self.assertEqual(host.notices, ['Sampling again in 2 s (1/8).', 'Sampling again in 2 s (2/8).'])
        self.assertEqual([error.retry_state for error in errors], [RetryState.RETRIED] * 2)
        self.assertEqual(host.retryable, 0)
        failures = [item for item in context if isinstance(item, ModelFailure)]
        self.assertEqual([failure.error_code for failure in failures], ['native_tool_name_rejected'] * 2)
        [metadata] = [item for item in context if isinstance(item, SampleMetadata)]
        self.assertEqual(metadata.recovery, ('native_tool_name_rejected_retry',) * 2)
        # Each attempt samples the context with the failures before it saved.
        self.assertEqual([e for e in host.events if e[0] == 'sample'],
                         [('sample', 2), ('sample', 4), ('sample', 6)])

    def test_the_last_attempt_s_failure_ends_the_turn_with_retry_offered(self):
        for make in (_rejected, _expired):
            with self.subTest(error=make.__name__):
                self.waits.clear()
                host, context = _Host(), _context()
                errors = [make() for _ in range(3)]
                model = _Model(host, *errors, _answer('never'))
                with self.assertRaises(ModelError) as caught:
                    run_turn(context, model, _environment(host),
                             _config(endpoint_error_retries=2), host)
                self.assertIs(caught.exception, errors[2])
                self.assertEqual([error.retry_state for error in errors],
                                 [RetryState.RETRIED, RetryState.RETRIED, RetryState.EXHAUSTED])
                self.assertEqual(self.waits, [2, 2])
                self.assertEqual(len(host.notices), 2)
                self.assertEqual(host.retryable, 1)
                self.assertEqual(len(model.script), 1)
                self.assertEqual(sum(isinstance(item, ModelFailure) for item in context), 3)

    def test_each_class_counts_its_own_attempts(self):
        # An expiry is transient, a rejected tool name a response's error.
        host, context = _Host(), _context()
        model = _Model(host, _expired(), _calls(_call('a')), _rejected(), _expired(), _answer('done'))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, 'done')
        self.assertEqual(self.waits, [2, 2, 2])
        self.assertEqual(host.notices, [_EXPIRED_NOTICE.format(2, 1), 'Sampling again in 2 s (1/8).',
                                        _EXPIRED_NOTICE.format(2, 1)])
        self.assertEqual([item.recovery for item in context if isinstance(item, SampleMetadata)],
                         [(kernel.CONTINUATION_RECOVERY,),
                          ('native_tool_name_rejected_retry', kernel.CONTINUATION_RECOVERY)])

    def test_errors_not_vouched_for_are_not_retried(self):
        for error in (ModelTransportError('lost'), ModelResponseError('bad'),
                      ModelRefusal({'type': 'refusal'}),
                      NativeToolInputRewritten('toolu_a', 'probe', 'snapshot', 'detail', adopted=False)):
            host = _Host()
            model = _Model(host, error, _answer('never'))
            with self.subTest(error=type(error).__name__), self.assertRaises(ModelError):
                run_turn(_context(), model, _environment(host), _config(), host)
            self.assertIs(error.retry_state, RetryState.NONE)
            self.assertEqual(host.notices, [])
            self.assertEqual(host.retryable, 1)
        self.assertEqual(self.waits, [])

    def test_the_loop_blocks_a_retry_it_cannot_make_safely(self):
        def no_failure(error):
            error.failure = None
        for spoil in (no_failure, None):
            host, context = _Host(), _context()
            error = _rejected()
            if spoil is None:
                context.append(_call('unresolved'))  # the context isn't ready for the model
            else:
                spoil(error)  # an adapter breaking ELIGIBLE's contract
            model = _Model(host, error, _answer('never'))
            with self.subTest(spoil=getattr(spoil, '__name__', 'unresolved')), \
                    self.assertRaises(NativeToolRejected):
                run_turn(context, model, _environment(host), _config(), host)
            self.assertIs(error.retry_state, RetryState.BLOCKED)
            self.assertEqual(host.notices, [])
            self.assertEqual(host.retryable, 1)
        self.assertEqual(self.waits, [])

    def test_each_decision_is_traced(self):
        host = _TracingHost()
        model = _Model(host, _rejected(), _rejected(), _rejected())
        with self.assertRaises(NativeToolRejected):
            run_turn(_context(), model, _environment(host), _config(endpoint_error_retries=2),
                     host)
        retries = [tags for op, tags in host.traced if op == 'sample_retry']
        # The policy is the error's class: a rejected tool name is a response's.
        self.assertEqual([(t['policy'], t['attempt'], t['retry_state'], t['delay_seconds'])
                          for t in retries],
                         [('response', 1, 'retried', 2), ('response', 2, 'retried', 2),
                          ('response', 3, 'exhausted', None)])
        self.assertEqual({t['error_code'] for t in retries}, {'native_tool_name_rejected'})
        self.assertEqual({t['retry_after_seconds'] for t in retries}, {None})


class RateLimitRetryTests(unittest.TestCase):
    """A rate limit (ModelRateLimitError) is sampled again under its class's
    policy: the config's endpoint_rate_limit_error_retries, else
    endpoint_error_retries, which count every retry, and the waits
    AUTO_RETRY_DELAYS_SECONDS (not the provider's Retry-After, yet)."""

    def setUp(self):
        self.waits = _record_waits(self)

    def test_a_rate_limit_is_sampled_again_on_its_own_schedule(self):
        # No count in the config: the default, 7 retries.
        host, context = _Host(), _context()
        errors = [_rate_limited() for _ in range(7)]
        model = _Model(host, *errors, _answer('done'))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, 'done')
        self.assertEqual(self.waits, [2, 2, 5, 10, 20, 30, 30])
        self.assertEqual(host.notices, [f'Sampling again in {delay} s ({failed}/8).'
                                        for failed, delay in enumerate(self.waits, 1)])
        self.assertEqual([error.retry_state for error in errors], [RetryState.RETRIED] * 7)
        self.assertEqual(host.retryable, 0)
        failures = [item for item in context if isinstance(item, ModelFailure)]
        self.assertEqual({(failure.category, failure.http_status) for failure in failures},
                         {('rate_limit', 429)})
        [metadata] = [item for item in context if isinstance(item, SampleMetadata)]
        self.assertEqual(metadata.recovery, (kernel.RATE_LIMIT_RECOVERY,) * 7)
        self.assertEqual(kernel.RATE_LIMIT_RECOVERY, 'rate_limit_retry')

    def test_the_config_sets_the_count_and_zero_turns_it_off(self):
        for retries, waits in ((2, [2, 2]), (0, []), (9, [2, 2, 5, 10, 20, 30, 30, 30, 30])):
            with self.subTest(retries=retries):
                self.waits.clear()
                host, context = _Host(), _context()
                errors = [_rate_limited() for _ in range(retries + 1)]
                model = _Model(host, *errors, _answer('never'))
                with self.assertRaises(ModelRateLimitError) as caught:
                    run_turn(context, model, _environment(host),
                             _config(endpoint_rate_limit_error_retries=retries), host)
                self.assertIs(caught.exception, errors[-1])
                self.assertEqual([error.retry_state for error in errors],
                                 [RetryState.RETRIED] * retries + [RetryState.EXHAUSTED])
                self.assertEqual(self.waits, waits)
                self.assertEqual(len(host.notices), retries)
                self.assertEqual(host.retryable, 1)
                self.assertEqual(len(model.script), 1)

    def test_unbounded_keeps_going_until_a_sample_succeeds_or_the_user_cancels(self):
        host, context = _Host(), _context()
        model = _Model(host, *(_rate_limited() for _ in range(10)), _answer('done'))
        result = run_turn(context, model, _environment(host),
                          _config(endpoint_rate_limit_error_retries='unbounded'), host)
        self.assertEqual(result.final_text, 'done')
        self.assertEqual(self.waits, [2, 2, 5, 10, 20] + [30] * 5)
        self.assertEqual(host.notices[0], 'Sampling again in 2 s (1/∞).')
        self.assertEqual(host.notices[-1], 'Sampling again in 30 s (10/∞).')

        # /cancel during the third wait: no retry after it.
        waits = self.waits
        waits.clear()

        class Host(_Host):
            def retry_cancelled(self):
                return len(waits) >= 3
        host, context = Host(), _context()
        errors = [_rate_limited() for _ in range(6)]
        model = _Model(host, *errors, _answer('never'))
        with self.assertRaises(ModelRateLimitError) as caught:
            run_turn(context, model, _environment(host),
                     _config(endpoint_rate_limit_error_retries='unbounded'), host)
        self.assertIs(caught.exception, errors[2])
        self.assertEqual([error.retry_state for error in errors[:3]],
                         [RetryState.RETRIED, RetryState.RETRIED, RetryState.CANCELLED])
        self.assertEqual(waits, [2, 2, 5])
        self.assertEqual(host.retryable, 1)
        self.assertEqual(len(model.script), 4)

    def test_a_provider_s_retry_after_does_not_change_the_waits_yet(self):
        # Neither longer nor blocking, however long, with a count or without.
        for retry_after, retries in ((12.2, None), (301, None), (7200, 'unbounded')):
            with self.subTest(retry_after=retry_after, retries=retries):
                self.waits.clear()
                host, context = _Host(), _context()
                error = _rate_limited(retry_after)
                model = _Model(host, error, _answer('done'))
                config = _config(endpoint_rate_limit_error_retries=retries)
                result = run_turn(context, model, _environment(host), config, host)
                self.assertEqual(result.final_text, 'done')
                self.assertIs(error.retry_state, RetryState.RETRIED)
                self.assertEqual(self.waits, [2])
                self.assertEqual(host.notices[0].split(' (')[0], 'Sampling again in 2 s')

    def test_each_policy_counts_its_own_attempts_and_a_success_resets_them(self):
        host, context = _Host(), _context()
        model = _Model(host, _rejected(), _rate_limited(), _rejected(), _rate_limited(),
                       _calls(_call('a')), _rate_limited(), _answer('done'))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, 'done')
        self.assertEqual(self.waits, [2, 2, 2, 2, 2])
        self.assertEqual(host.notices, [
            'Sampling again in 2 s (1/8).', 'Sampling again in 2 s (1/8).',
            'Sampling again in 2 s (2/8).', 'Sampling again in 2 s (2/8).',
            'Sampling again in 2 s (1/8).',
        ])
        self.assertEqual([item.recovery for item in context if isinstance(item, SampleMetadata)], [
            ('native_tool_name_rejected_retry', 'rate_limit_retry') * 2,
            ('rate_limit_retry',),
        ])

    def test_a_cancel_ends_the_turn_before_any_retry_of_any_policy(self):
        for make in (_rate_limited, _rejected):
            class Host(_TracingHost):
                def retry_cancelled(self):
                    return True
            host = Host()
            error = make()
            model = _Model(host, error, _answer('never'))
            with self.subTest(error=make.__name__), self.assertRaises(ModelError):
                run_turn(_context(), model, _environment(host), _config(), host)
            self.assertIs(error.retry_state, RetryState.CANCELLED)
            self.assertEqual(host.notices, [])
            self.assertEqual(host.retryable, 1)
            [retry] = [tags for op, tags in host.traced if op == 'sample_retry']
            self.assertEqual((retry['retry_state'], retry['delay_seconds']), ('cancelled', None))
        self.assertEqual(self.waits, [])

    def test_rate_limit_decisions_are_traced_with_the_retry_after_they_do_not_follow(self):
        host = _TracingHost()
        model = _Model(host, _rate_limited(7), _rate_limited(), _answer('never'))
        with self.assertRaises(ModelRateLimitError):
            run_turn(_context(), model, _environment(host),
                     _config(endpoint_rate_limit_error_retries=1), host)
        retries = [tags for op, tags in host.traced if op == 'sample_retry']
        self.assertEqual([(t['policy'], t['attempt'], t['retry_state'], t['delay_seconds'],
                           t['retry_after_seconds'], t['error_code']) for t in retries],
                         [('rate_limit', 1, 'retried', 2, 7.0, 'rate_limit_error'),
                          ('rate_limit', 2, 'exhausted', None, None, 'rate_limit_error')])

    def test_a_rate_limit_shows_each_error_it_retries_from_the_3rd_attempt(self):
        # The turn's end, where the frontend shows the error, may be minutes
        # off, or never come when unbounded. A count's display is the
        # unbounded one's, cut short where its attempts end; the turn's end
        # then shows the last error.
        self.assertEqual(kernel.SHOW_ERRORS_FROM_ATTEMPT, 3)
        for retries in ('unbounded', 4, 2):
            with self.subTest(retries=retries):
                errors = [_rate_limited() for _ in range(5)]
                attempts = '∞' if retries == 'unbounded' else retries + 1

                def notice(failed):
                    delay = (2, 2, 5, 10, 20)[failed - 1]
                    return f'Sampling again in {delay} s ({failed}/{attempts}).'
                shown = {
                    'unbounded': [notice(1), notice(2), errors[2], notice(3),
                                  errors[3], notice(4), errors[4], notice(5)],
                    4: [notice(1), notice(2), errors[2], notice(3), errors[3], notice(4)],
                    2: [notice(1), notice(2)],  # its 3rd attempt is its last
                }[retries]
                host = _ErrorHost()
                model = _Model(host, *errors, _answer('done'))
                config = _config(endpoint_rate_limit_error_retries=retries)
                if retries == 'unbounded':
                    self.assertEqual(run_turn(_context(), model, _environment(host), config,
                                              host).final_text, 'done')
                else:
                    with self.assertRaises(ModelRateLimitError) as raised:
                        run_turn(_context(), model, _environment(host), config, host)
                    self.assertIs(raised.exception, errors[retries])
                self.assertEqual(host.shown, shown)

    def test_a_class_that_gives_up_at_its_3rd_attempt_leaves_its_error_to_the_end(self):
        # Where the errors would start; every class shows them from there.
        host = _ErrorHost()
        errors = [_rejected() for _ in range(3)]
        model = _Model(host, *errors, _answer('never'))
        with self.assertRaises(NativeToolRejected) as raised:
            run_turn(_context(), model, _environment(host), _config(endpoint_error_retries=2),
                     host)
        self.assertIs(raised.exception, errors[-1])
        self.assertEqual(host.shown, ['Sampling again in 2 s (1/3).',
                                      'Sampling again in 2 s (2/3).'])


class TransientRetryTests(unittest.TestCase):
    """A transient HTTP failure (a retryable status, a timeout, a connection
    error, a broken stream) is the loop's to retry: its own samples ask the
    model for no retries of its own, and it samples again under the policy
    of its class, as it does the Claude relay's failures."""

    def setUp(self):
        self.waits = _record_waits(self)

    def test_each_kind_is_sampled_again_under_its_class_s_policy(self):
        # Each retry's label is the one an adapter's own retry gave it.
        cases = (
            (ModelTransportError, 'http_error', 503, 'http_503_retry'),
            (ModelTimeoutError, 'request_timeout', None, 'request_timeout_retry'),
            (ModelTransportError, 'request_transport', None, 'request_transport_retry'),
            (ModelResponseError, 'stream_closed', None, 'stream_closed_retry'),
        )
        for error_type, category, status, label in cases:
            with self.subTest(category=category):
                self.waits.clear()
                host, context = _Host(), _context()
                errors = [_transient(error_type, category, status) for _ in range(2)]
                model = _Model(host, *errors, _answer('done'))
                result = run_turn(context, model, _environment(host), _config(), host)
                self.assertEqual(result.final_text, 'done')
                self.assertEqual(self.waits, [2, 2])
                self.assertEqual(host.notices, ['Sampling again in 2 s (1/8).',
                                                'Sampling again in 2 s (2/8).'])
                self.assertEqual([error.retry_state for error in errors], [RetryState.RETRIED] * 2)
                # Each failed attempt is saved, as the loop saves every failure.
                self.assertEqual(sum(isinstance(item, ModelFailure) for item in context), 2)
                [metadata] = [item for item in context if isinstance(item, SampleMetadata)]
                self.assertEqual(metadata.recovery, (label, label))

    def test_the_last_failure_ends_the_turn_with_retry_offered(self):
        host = _Host()
        errors = [_transient() for _ in range(3)]
        model = _Model(host, *errors, _answer('never'))
        with self.assertRaises(ModelTransportError) as caught:
            run_turn(_context(), model, _environment(host), _config(endpoint_error_retries=2),
                     host)
        self.assertIs(caught.exception, errors[2])
        self.assertEqual([error.retry_state for error in errors],
                         [RetryState.RETRIED, RetryState.RETRIED, RetryState.EXHAUSTED])
        self.assertEqual(host.retryable, 1)

    def test_the_loop_s_own_samples_ask_the_model_for_no_transient_retries(self):
        seen = []

        class Model(_Model):
            def sample(self, context, *, tools=(), sample_params=None):
                seen.append(sample_params)
                return super().sample(context, tools=tools, sample_params=sample_params)
        # The turn's params, with 0 added; a caller's own choice stands.
        for given, expected in ((None, replace(_config().sample_params(), transient_retries=0)),
                                (SampleParams(transient_retries=2), SampleParams(transient_retries=2))):
            with self.subTest(given=given):
                seen.clear()
                host = _Host()
                run_turn(_context(), Model(host, _answer('done')), _environment(host),
                         _config(), host, sample_params=given)
                self.assertEqual(seen, [expected])

    def test_the_host_hears_each_retry_s_progress_with_its_notice(self):
        progress = []

        class Host(_Host):
            def retry_progress(self, failed, attempts):
                progress.append((failed, attempts, len(self.notices)))
        host = Host()
        model = _Model(host, _transient(), _rate_limited(), _rate_limited(), _answer('done'))
        run_turn(_context(), model, _environment(host),
                 _config(endpoint_rate_limit_error_retries='unbounded'), host)
        # (failed, attempts in all, notices so far): each right after its notice.
        self.assertEqual(progress, [(1, 8, 1), (1, None, 2), (2, None, 3)])

    def test_the_loop_s_labels_come_before_the_attempt_s_own_recovery(self):
        # In order: the loop's retries came first.
        host, context = _Host(), _context()
        success = replace(_answer('done'), recovery=('credential_reload',))
        run_turn(context, _Model(host, _transient(), success), _environment(host), _config(), host)
        [metadata] = [item for item in context if isinstance(item, SampleMetadata)]
        self.assertEqual(metadata.recovery, ('http_503_retry', 'credential_reload'))


class RetryWaitTests(unittest.TestCase):
    """The wait before a retry: a preemptible operation, in the phase "retrying"."""

    def test_a_host_without_preemption_waits_it_out(self):
        host = _Host()
        model = _Model(host, _rejected(), _answer('done'))
        with _default_delays(0.2, 0.2):
            started = time.monotonic()
            result = run_turn(_context(), model, _environment(host), _config(), host)
            elapsed = time.monotonic() - started
        self.assertEqual(result.final_text, 'done')
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertEqual([e[1] for e in host.events if e[0] == 'phase'],
                         ['sampling', 'retrying', 'sampling'])

    def test_a_plain_steer_typed_during_the_wait_lets_it_run_out_and_goes_in_before_the_retry(self):
        class Host(_SteeringHost):
            def phase(self, phase):
                super().phase(phase)
                if phase == 'retrying':
                    self.steer('also this', Urgency.QUEUED)
        host, context = Host(), _context()
        model = _Model(host, _rejected(), _answer('done'))
        with _default_delays(0.6, 0.6):
            started = time.monotonic()
            run_turn(context, model, _environment(host), _config(), host)
            self.assertGreaterEqual(time.monotonic() - started, 0.6)
        items = list(context.items)
        failure = next(n for n, item in enumerate(items) if isinstance(item, ModelFailure))
        self.assertLess(failure, items.index(Message('user', 'also this')))
        self.assertLess(items.index(Message('user', 'also this')), items.index(Message('assistant', 'done')))

    def test_a_preempting_steer_or_stop_cuts_the_wait_short(self):
        for kind in ('steer', 'stop'):
            class Host(_LevelHost):
                def phase(self, phase):
                    super().phase(phase)
                    if phase == 'retrying':
                        if kind == 'steer':
                            self.steer('now', Urgency.PREEMPT)  # /steer!! now
                        else:
                            self.request_stop(Urgency.PREEMPT)  # /exit!!
            host, context = Host(), _context()
            model = _Model(host, _rejected(), _answer('done'))
            with self.subTest(kind=kind), _default_delays(30, 30):
                started = time.monotonic()
                result = run_turn(context, model, _environment(host), _config(), host)
                self.assertLess(time.monotonic() - started, 10)
                if kind == 'steer':
                    self.assertEqual(result.final_text, 'done')
                    self.assertIn(Message('user', 'now'), context.items)
                else:
                    self.assertEqual(result.kind, 'stopped')
                    self.assertEqual(len(model.script), 1)  # no attempt after the stop

    def test_an_earlier_bang_skips_the_wait_and_one_during_it_ends_it(self):
        host, context = _SteeringHost(), _context()

        def rejected_after_a_steer():
            host.steer('first', Urgency.IMMEDIATE)  # /steer! during the failing sample
            return _rejected()
        model = _Model(host, rejected_after_a_steer, _answer('done'))
        with _default_delays(30, 30):
            started = time.monotonic()
            run_turn(context, model, _environment(host), _config(), host)
            self.assertLess(time.monotonic() - started, 10)
        self.assertNotIn(('phase', 'retrying'), host.events)
        self.assertIn(Message('user', 'first'), context.items)

        class Host(_SteeringHost):
            def phase(self, phase):
                super().phase(phase)
                if phase == 'retrying':
                    self.steer('second', Urgency.IMMEDIATE)  # /steer! during the wait
        host, context = Host(), _context()
        model = _Model(host, _rejected(), _answer('done'))
        with _default_delays(30, 30):
            started = time.monotonic()
            result = run_turn(context, model, _environment(host), _config(), host)
            self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(result.final_text, 'done')
        items = list(context.items)
        self.assertLess(items.index(Message('user', 'second')),
                        items.index(Message('assistant', 'done')))

    def test_a_stop_a_reboot_or_a_cancel_during_the_wait_ends_it(self):
        # Each at its gentlest: a plain /exit, a plain /reboot, /cancel.
        for kind in ('stop', 'reboot', 'cancel'):
            class Host(_LevelHost):
                rebooting = cancelled = False

                def phase(self, phase):
                    super().phase(phase)
                    if phase != 'retrying':
                        return
                    if kind == 'stop':
                        self.request_stop(Urgency.QUEUED)
                    elif kind == 'reboot':
                        self.rebooting = True
                    else:
                        self.cancelled = True

                def reboot_requested(self):
                    return self.rebooting

                def retry_cancelled(self):
                    return self.cancelled
            host, context = Host(), _context()
            error = _rejected()
            model = _Model(host, error, _answer('never'))
            with self.subTest(kind=kind), _default_delays(30, 30):
                started = time.monotonic()
                if kind == 'cancel':
                    with self.assertRaises(NativeToolRejected):
                        run_turn(context, model, _environment(host), _config(), host)
                    self.assertIs(error.retry_state, RetryState.CANCELLED)
                    self.assertEqual(host.retryable, 1)
                else:
                    # The restarted CLI continues the turn after a reboot.
                    result = run_turn(context, model, _environment(host), _config(), host)
                    self.assertEqual(result.kind, 'stopped')
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual(len(model.script), 1)  # no attempt after it


class _RetryCancelHost(_LevelHost):
    """A host with the CLI's /cancel: its flag, and at /cancel!! the
    Preemption's retry cancel too (_UIState._cancel_command)."""

    def __init__(self, **options):
        super().__init__(**options)
        self.cancelled = False

    def cancel(self, level=Urgency.QUEUED):
        self.cancelled = True  # first, as the CLI does
        return level >= Urgency.PREEMPT and self.preemption.cancel_retry()

    def retry_cancelled(self):
        return self.cancelled


def _retired(model, action):
    """A sample step that runs ``action`` (a cancel), then fails once the cancel
    has retired the model, as a Claude relay sample does."""
    def step():
        action()
        deadline = time.monotonic() + 5
        while not model.retired and time.monotonic() < deadline:
            time.sleep(0.001)  # the cancel retires the model on a helper thread
        return ModelTransportError("Claude Relay continuation retired", failure=ModelFailure(
            "ModelTransportError", "Claude Relay continuation retired", provider="claude-relay"))
    return step


def _failure_codes(context):
    return [item.error_code for item in context.items if isinstance(item, ModelFailure)]


class RetryCancelTests(unittest.TestCase):
    """/cancel!!: the retried attempt in flight is cancelled, and the turn ends."""

    def test_only_a_retry_s_attempts_and_waits_are_marked(self):
        class Host(_Host):
            def __init__(self):
                super().__init__()
                self.marks = []

            def preemptible(self, cancel, *, retry=False):
                self.marks.append(retry)
                return super().preemptible(cancel, retry=retry)
        host = Host()
        model = _Model(host, _calls(_call("a")), _rejected(), _rejected(), _answer("done"))
        with _default_delays(0, 0):
            result = run_turn(_context(), model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, "done")
        # A first attempt and its tool call; the next sample's first attempt,
        # then each wait and each retried attempt.
        self.assertEqual(host.marks, [False, False, False, True, True, True, True])

    def test_it_ends_the_turn_with_the_failure_that_the_attempt_retried(self):
        _record_waits(self)
        host, context = _RetryCancelHost(), _context()
        error = _rejected()
        model = _Model(host, error, None, _answer("never"))
        model.script[1] = _retired(model, lambda: self.assertTrue(host.cancel(Urgency.PREEMPT)))
        with self.assertRaises(NativeToolRejected) as raised:
            run_turn(context, model, _environment(host), _config(), host)
        self.assertIs(raised.exception, error)
        self.assertIs(error.retry_state, RetryState.CANCELLED)
        self.assertEqual(len(model.script), 1)  # no attempt after it
        self.assertEqual(host.retryable, 1)
        self.assertEqual(_failure_codes(context), ["native_tool_name_rejected", "preempted_by_cancel"])

    def test_the_decision_is_traced_as_cancelled(self):
        _record_waits(self)

        class Host(_RetryCancelHost):
            def __init__(self):
                super().__init__()
                self.traced = []

            def trace(self, op, **tags):
                self.traced.append((op, tags))
                return super().trace(op, **tags)
        host = Host()
        model = _Model(host, _rejected(), None, _answer("never"))
        model.script[1] = _retired(model, lambda: host.cancel(Urgency.PREEMPT))
        with self.assertRaises(NativeToolRejected):
            run_turn(_context(), model, _environment(host), _config(), host)
        retries = [(tags['policy'], tags['attempt'], tags['retry_state'], tags['delay_seconds'],
                    tags['error_code']) for op, tags in host.traced if op == 'sample_retry']
        self.assertEqual(retries, [
            ('response', 1, 'retried', 2, 'native_tool_name_rejected'),
            ('response', 2, 'cancelled', None, 'native_tool_name_rejected'),
        ])

    def test_a_plain_cancel_lets_the_attempt_finish_and_a_late_cancel_keeps_its_answer(self):
        _record_waits(self)
        for level in (Urgency.QUEUED, Urgency.PREEMPT):
            host = _RetryCancelHost()

            def answered():
                # /cancel lets it finish; /cancel!! comes too late to stop it.
                host.cancel(level)
                return _answer("done")
            model = _Model(host, _rejected(), answered)
            with self.subTest(level=level.name):
                result = run_turn(_context(), model, _environment(host), _config(), host)
                self.assertEqual(result.final_text, "done")
                self.assertEqual(model.retired, 1 if level == Urgency.PREEMPT else 0)

    def test_a_cancel_after_the_wait_keeps_the_retried_attempt_from_starting(self):
        _record_waits(self)

        class Host(_TracingHost):
            asked = 0

            def retry_cancelled(self):
                # False for _auto_retry's checks on either side of the wait, then
                # true: the cancel came after the wait (during a compaction, say).
                self.asked += 1
                return self.asked > 2
        host = Host()
        error = _rejected()
        model = _Model(host, error, _answer("never"))
        with self.assertRaises(NativeToolRejected):
            run_turn(_context(), model, _environment(host), _config(), host)
        self.assertIs(error.retry_state, RetryState.CANCELLED)
        self.assertEqual(len(model.script), 1)  # the retried attempt never started
        self.assertEqual(host.retryable, 1)
        retries = [tags['retry_state'] for op, tags in host.traced if op == 'sample_retry']
        self.assertEqual(retries, ['retried', 'cancelled'])

    def test_a_preempting_steer_during_a_retried_attempt_goes_in_and_samples_again(self):
        _record_waits(self)
        host, context = _RetryCancelHost(), _context()
        model = _Model(host, _rejected(), None, _answer("done"))
        model.script[1] = _retired(model, lambda: host.steer("now", Urgency.PREEMPT))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, "done")
        self.assertEqual(_failure_codes(context), ["native_tool_name_rejected", "preempted_by_steer"])
        texts = [item.content for item in context.items if isinstance(item, Message)]
        self.assertEqual(texts, ["task", "now", "done"])

    def test_after_a_plain_cancel_a_preempting_steer_ends_the_turn_and_its_steer_waits(self):
        # No retried attempt starts once the retries are cancelled: the steer
        # stays queued, for the host to keep (the CLI sends it next).
        _record_waits(self)
        host, context = _RetryCancelHost(), _context()
        error = _rejected()

        def cancel_then_steer():
            host.cancel()
            host.steer("now", Urgency.PREEMPT)
        model = _Model(host, error, None, _answer("never"))
        model.script[1] = _retired(model, cancel_then_steer)
        with self.assertRaises(NativeToolRejected):
            run_turn(context, model, _environment(host), _config(), host)
        self.assertIs(error.retry_state, RetryState.CANCELLED)
        self.assertEqual(host.queued, [Message("user", "now")])
        self.assertNotIn(Message("user", "now"), context.items)
        self.assertEqual(len(model.script), 1)

    def test_a_preempting_stop_names_itself_in_the_cancelled_sample_s_failure(self):
        host, context = _RetryCancelHost(), _context()
        model = _Model(host, None, _answer("never"))
        model.script[0] = _retired(model, lambda: host.request_stop(Urgency.PREEMPT))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.kind, "stopped")
        self.assertEqual(_failure_codes(context), ["preempted_by_stop"])


class ErrorClassTests(unittest.TestCase):
    """Each error's class (ModelError.retry_class) picks its policy: today's
    rate-limit one for every class, with the count of the class's own key
    where it has one and it is set, else endpoint_error_retries, else 7."""

    def setUp(self):
        self.waits = _record_waits(self)

    def test_every_class_starts_with_the_rate_limit_policy(self):
        self.assertEqual(kernel.AUTO_RETRY_DELAYS_SECONDS, (2, 2, 5, 10, 20, 30))
        errors = {
            'rate_limit': _rate_limited(), 'transient': _transient(), 'timeout':
            ModelTimeoutError('slow'), 'response': ModelResponseError('bad'),
            'empty_response': MissingFinalText('none'), 'refusal': ModelRefusal(),
            'auth': ModelAuthenticationError('who'), 'error': ModelError('else'),
        }
        self.assertEqual(tuple(errors), ERROR_RETRY_CLASSES)
        for name, error in errors.items():
            with self.subTest(retry_class=name):
                self.assertEqual(error.retry_class, name)
                policy = kernel.auto_retry_policy(error, _config())
                self.assertEqual(policy, kernel.AutoRetryPolicy(
                    name, 8, kernel.AUTO_RETRY_DELAYS_SECONDS,
                    label='rate_limit_retry' if name == 'rate_limit' else None))
        # Unbound, as from a Python caller without a config.
        self.assertEqual(kernel.auto_retry_policy(_transient(), None).attempts, 8)
        # Relay errors have their classes too.
        self.assertEqual(_rejected().retry_class, 'response')
        self.assertEqual(_expired().retry_class, 'transient')

    def test_a_class_s_own_key_beats_the_general_key_and_unset_follows_it(self):
        config = _config(endpoint_error_retries=3, endpoint_timeout_error_retries=1,
                         endpoint_refusal_error_retries='unbounded')
        attempts = {name: kernel.auto_retry_policy(error, config).attempts for name, error in (
            ('timeout', ModelTimeoutError('slow')), ('refusal', ModelRefusal()),
            ('transient', _transient()), ('auth', ModelAuthenticationError('who')),
            ('rate_limit', _rate_limited()))}
        self.assertEqual(attempts, {'timeout': 2, 'refusal': None, 'transient': 4, 'auth': 4,
                                    'rate_limit': 4})
        config = _config(endpoint_error_retries='unbounded', endpoint_auth_error_retries=0)
        self.assertIsNone(kernel.auto_retry_policy(_transient(), config).attempts)
        self.assertEqual(kernel.auto_retry_policy(ModelAuthenticationError('who'),
                                                  config).attempts, 1)

    def test_an_adapter_may_set_the_class(self):
        error = ModelTransportError('HTTP 401', retry_class='auth')
        self.assertEqual(error.retry_class, 'auth')
        error.retry_class = None  # back to its type's
        self.assertEqual(error.retry_class, 'transient')
        with self.assertRaisesRegex(ValueError, 'retry_class must be one of'):
            ModelError('x', retry_class='other')

    def test_a_count_of_0_ends_the_turn_at_the_first_failure(self):
        host = _TracingHost()
        error = _transient()
        model = _Model(host, error, _answer('never'))
        with self.assertRaises(ModelTransportError):
            run_turn(_context(), model, _environment(host), _config(endpoint_error_retries=0),
                     host)
        self.assertIs(error.retry_state, RetryState.EXHAUSTED)
        self.assertEqual(host.notices, [])
        self.assertEqual(host.retryable, 1)
        [retry] = [tags for op, tags in host.traced if op == 'sample_retry']
        self.assertEqual((retry['policy'], retry['attempt'], retry['retry_state']),
                         ('transient', 1, 'exhausted'))
        self.assertEqual(self.waits, [])


def _partial(*items):
    """A failed response that output ``items`` first, as a Responses stream's
    failure carries them: eligible, its failure counting them."""
    return ModelResponseError('failed', failure=ModelFailure(
        'response_failed', 'Responses reported a failed response', provider='responses',
        error_code='server_error', completed_item_count=len(items)),
        completed_items=items, retry_state=RetryState.ELIGIBLE)


class PartialOutputTests(unittest.TestCase):
    """A retried attempt's partial output is dropped; a last attempt's is saved."""

    def setUp(self):
        self.waits = _record_waits(self)

    def test_a_retry_samples_the_same_context_without_the_output(self):
        host, context = _Host(), _context()
        error = _partial(Message('assistant', 'half'), _call('x'))
        model = _Model(host, error, _answer('done'))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, 'done')
        self.assertIs(error.retry_state, RetryState.RETRIED)
        self.assertEqual(error.completed_items, ())
        self.assertNotIn(Message('assistant', 'half'), context.items)
        self.assertFalse(any(isinstance(item, (ToolCall, ToolResult)) for item in context))
        [failure] = [item for item in context if isinstance(item, ModelFailure)]
        self.assertEqual(failure.completed_item_count, 2)
        # Both attempts sampled the same context, the failure aside.
        self.assertEqual([e for e in host.events if e[0] == 'sample'],
                         [('sample', 2), ('sample', 4)])
        self.assertEqual(host.calls_run, 0)

    def test_the_last_attempt_keeps_its_output_and_closes_its_calls(self):
        host, context = _Host(), _context()
        errors = [_partial(Message('assistant', 'first'), _call('x')),
                  _partial(Message('assistant', 'last'), _call('y'))]
        model = _Model(host, *errors, _answer('never'))
        with self.assertRaises(ModelResponseError) as raised:
            run_turn(context, model, _environment(host), _config(endpoint_error_retries=1), host)
        self.assertIs(raised.exception, errors[1])
        self.assertIs(errors[1].retry_state, RetryState.EXHAUSTED)
        self.assertNotIn(Message('assistant', 'first'), context.items)
        self.assertIn(Message('assistant', 'last'), context.items)
        [result] = [item for item in context if isinstance(item, ToolResult)]
        self.assertEqual((result.call_id, result.output, result.success),
                         ('y', kernel.NOT_EXECUTED_OUTPUT, False))
        self.assertEqual(context.pending_tool_calls(), ())
        self.assertEqual(host.calls_run, 0)


class EmptyAnswerTests(unittest.TestCase):
    """A final answer with neither text nor tool calls stays saved, but it is a
    failed attempt of class empty_response: the loop samples again after it,
    as /retry does, then raises MissingFinalText."""

    def setUp(self):
        self.waits = _record_waits(self)

    def test_an_empty_answer_is_sampled_again_after_it(self):
        host, context = _Host(), _context()
        model = _Model(host, _answer('  '), _answer('done'))
        # Failed attempts don't count toward max_samples.
        result = run_turn(context, model, _environment(host), _config(max_samples=1), host)
        self.assertEqual(result.final_text, 'done')
        self.assertEqual(self.waits, [2])
        self.assertEqual(host.notices, ['Sampling again in 2 s (1/8).'])
        self.assertEqual(host.retryable, 0)
        items = list(context.items)
        empty = items.index(Message('assistant', '  '))
        [failure] = [item for item in items if isinstance(item, ModelFailure)]
        self.assertEqual((failure.category, failure.error_code, failure.message),
                         ('empty_response', 'empty_response', kernel.EMPTY_RESPONSE_MESSAGE))
        self.assertLess(empty, items.index(failure))
        self.assertLess(items.index(failure), items.index(Message('assistant', 'done')))
        metadata = [item for item in items if isinstance(item, SampleMetadata)]
        self.assertEqual([m.recovery for m in metadata], [(), ('empty_response_retry',)])
        # The second attempt sampled after the empty one (its message, metadata
        # and boundary) and the failure (with its boundary).
        self.assertEqual([e for e in host.events if e[0] == 'sample'],
                         [('sample', 2), ('sample', 7)])

    def test_the_last_empty_answer_raises_missing_final_text_with_its_failure(self):
        host, context = _Host(), _context()
        model = _Model(host, _answer(''), _answer(' '), _answer('never'))
        with self.assertRaises(MissingFinalText) as raised:
            run_turn(context, model, _environment(host), _config(endpoint_error_retries=1), host)
        error = raised.exception
        self.assertIsInstance(error, ModelResponseError)
        self.assertEqual(str(error), 'Model returned no final assistant text.')
        self.assertIs(error.retry_state, RetryState.EXHAUSTED)
        self.assertEqual(error.failure.category, 'empty_response')
        self.assertEqual(sum(isinstance(item, ModelFailure) for item in context), 2)
        self.assertEqual(self.waits, [2])
        self.assertEqual(host.retryable, 1)
        self.assertEqual(len(model.script), 1)

    def test_an_empty_answer_does_not_end_the_retries_in_progress(self):
        # It isn't a success: a /cancel during it still stops the retries.
        class Host(_Host):
            successes, cancelled = 0, False

            def after_sample(self, model, sample):
                self.successes += 1

            def retry_cancelled(self):
                return self.cancelled
        host = Host()

        def empty_after_a_cancel():
            host.cancelled = True  # /cancel while the retried attempt runs
            return _answer('')
        model = _Model(host, _transient(), empty_after_a_cancel, _answer('never'))
        with self.assertRaises(MissingFinalText) as raised:
            run_turn(_context(), model, _environment(host), _config(), host)
        self.assertIs(raised.exception.retry_state, RetryState.CANCELLED)
        self.assertEqual(host.successes, 0)
        self.assertEqual(len(model.script), 1)

    def test_a_steer_after_an_empty_answer_goes_in_without_a_failure(self):
        class Host(_SteeringHost):
            def phase(self, phase):
                super().phase(phase)
                if phase == 'sampling' and not self.steered:
                    self.steered = True
                    self.steer('go on')  # /steer! go on
            steered = False
        host, context = Host(), _context()
        model = _Model(host, _answer(''), _answer('done'))
        result = run_turn(context, model, _environment(host), _config(), host)
        self.assertEqual(result.final_text, 'done')
        self.assertFalse(any(isinstance(item, ModelFailure) for item in context))
        self.assertIn(Message('user', 'go on'), context.items)
        self.assertEqual(self.waits, [])


if __name__ == "__main__":
    unittest.main()
