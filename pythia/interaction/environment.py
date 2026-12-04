from __future__ import annotations

from contextlib import contextmanager
import contextvars
import json
import math
import os
import threading
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Dict
from typing import Iterator
from typing import Optional
from typing import Protocol
from typing import Sequence
from typing import TYPE_CHECKING
from typing import Tuple

from .items import InteractionItem
from .items import Message
from .items import ToolCall
from .items import ToolResult
from ._tool_spec import ToolSpec

if TYPE_CHECKING:
    from .display import DisplayItem


class EnvironmentError(ValueError):
    pass


class CancelToken:
    """A one-shot cancel for one tool call, safe to set from any thread.

    A tool that waits can poll ``cancelled``, or add ``fileno()`` to a
    ``select``: it becomes readable once the token is cancelled. The
    descriptor is made on first use and closed with the token. Cancelling
    asks the tool to return early; it never forces it to.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._closed = False
        self._pipe: Optional[Tuple[int, int]] = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            if self._pipe is not None:
                os.write(self._pipe[1], b"x")

    def fileno(self) -> int:
        with self._lock:
            if self._closed:
                raise ValueError("cancel token is closed")
            if self._pipe is None:
                read, write = os.pipe()
                os.set_blocking(write, False)
                self._pipe = (read, write)
                if self._cancelled:
                    os.write(write, b"x")
            return self._pipe[0]

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pipe, self._pipe = self._pipe, None
        for fd in pipe or ():
            os.close(fd)

    def __enter__(self) -> "CancelToken":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


_CANCEL: contextvars.ContextVar[Optional[CancelToken]] = contextvars.ContextVar(
    "pythia_interaction_cancel", default=None)


@contextmanager
def cancel_scope(token: Optional[CancelToken]) -> Iterator[Optional[CancelToken]]:
    """Make ``token`` the running tool call's cancel (see :func:`current_cancel`)."""
    reset = _CANCEL.set(token)
    try:
        yield token
    finally:
        _CANCEL.reset(reset)


def current_cancel() -> Optional[CancelToken]:
    """The running tool call's cancel token, if its caller supplied one.

    Tool handlers read it instead of taking a new argument: the turn loop
    sets it around each call (``cancel_scope``), so a preempting steer or
    stop can end a long wait early.
    """
    return _CANCEL.get()


_CALL: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "pythia_interaction_call", default=None)


@contextmanager
def call_scope(call_id: Optional[str]) -> Iterator[Optional[str]]:
    """Make ``call_id`` the running tool call's ID (see :func:`current_call`)."""
    reset = _CALL.set(call_id)
    try:
        yield call_id
    finally:
        _CALL.reset(reset)


def current_call() -> Optional[str]:
    """The running tool call's ID, if its caller supplied one: what a record of
    what the call did names it by, as the wiki's history does. The turn loop sets
    it around each call (``call_scope``)."""
    return _CALL.get()


_RESULTS_DUE: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "pythia_interaction_results_due", default=None)


@contextmanager
def results_due_scope(due: Optional[float]) -> Iterator[Optional[float]]:
    """Make ``due`` the running tool call's due time (see :func:`current_results_due`)."""
    reset = _RESULTS_DUE.set(due)
    try:
        yield due
    finally:
        _RESULTS_DUE.reset(reset)


def current_results_due() -> Optional[float]:
    """When the running tool call's result is due, as a ``time.monotonic()`` value.

    The turn loop sets it around each call (``results_due_scope``) from the
    sample that proposed the call (``ModelSample.results_due``): a Claude
    relay model stops waiting for the batch's results soon after. A tool that
    waits for something optional, such as more command output, stops waiting
    by then; it still does its work. None means no time is due.
    """
    return _RESULTS_DUE.get()


def _validate_user_messages(messages: Iterable[Message]) -> Tuple[Message, ...]:
    messages = tuple(messages)
    for index, message in enumerate(messages):
        if not isinstance(message, Message) or message.role != "user":
            raise EnvironmentError(
                f"user_messages[{index}] must be a user-role Message"
            )
    return messages


@dataclass(frozen=True)
class ToolOutcome:
    """Tool output plus optional synthetic user messages for the caller to append.

    Messages are explicit, trusted handler data, never parsed from output text.
    They are permitted only on successful outcomes and do not start a new turn.
    """

    output: str
    success: bool = True
    user_messages: Tuple[Message, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.output, str):
            raise TypeError("tool output must be a string")
        if not isinstance(self.success, bool):
            raise TypeError("tool success must be a bool")
        messages = _validate_user_messages(self.user_messages)
        if messages and not self.success:
            raise EnvironmentError(
                "unsuccessful tool outcomes must not contain user messages"
            )
        object.__setattr__(self, "user_messages", messages)


class ToolHandler(Protocol):
    def __call__(
        self,
        arguments: Mapping[str, object],
        *,
        timeout_seconds: Optional[float] = None,
    ) -> ToolOutcome:
        ...


@dataclass(frozen=True)
class Tool:
    spec: ToolSpec
    handler: ToolHandler
    timeout_seconds: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.spec, ToolSpec):
            raise TypeError("spec must be ToolSpec")
        if not callable(self.handler):
            raise TypeError("handler must be callable")
        if self.timeout_seconds is not None:
            value = self.timeout_seconds
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ValueError(
                    "timeout_seconds must be positive and finite or None"
                )
            object.__setattr__(self, "timeout_seconds", float(value))


@dataclass(frozen=True)
class EnvironmentResult:
    """A tool-result batch followed by optional synthetic user messages.

    ``items`` remains tool-result-only. Append ``context_items()`` as one batch
    and checkpoint it before sampling. When tools can return user messages,
    execute the entire pending call batch, not one call at a time: messages
    cannot be appended while other tool calls remain unresolved.
    """

    items: Tuple[InteractionItem, ...]
    user_messages: Tuple[Message, ...] = ()

    def __post_init__(self) -> None:
        items = tuple(self.items)
        for index, item in enumerate(items):
            if not isinstance(item, ToolResult):
                raise EnvironmentError(
                    "environment results must contain only ToolResult items; "
                    f"item {index} is {type(item).__name__}"
                )
        object.__setattr__(self, "items", items)
        messages = _validate_user_messages(self.user_messages)
        if messages and not any(item.success for item in items):
            raise EnvironmentError(
                "user messages require a successful tool result"
            )
        object.__setattr__(self, "user_messages", messages)

    def context_items(self) -> Tuple[InteractionItem, ...]:
        # No UserInteractionBoundary: synthetic messages continue the current
        # turn, including its provider continuity metadata.
        return (*self.items, *self.user_messages)

    def display_items(
        self,
        *,
        source_calls: Iterable[ToolCall] = (),
        renderer: Optional["InteractionItemRenderer"] = None,
    ) -> Tuple["DisplayItem", ...]:
        from .display import render_interaction_items

        if renderer is not None:
            return renderer.render_items(
                self.context_items(),
                source_calls=source_calls,
            )
        return render_interaction_items(
            self.context_items(),
            source_calls=source_calls,
        )


def _failed_result(call: ToolCall, message: str) -> ToolResult:
    return ToolResult(
        call_id=call.call_id,
        output=message,
        success=False,
    )


class Environment:
    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        registrations: Dict[str, Tool] = {}
        for index, tool in enumerate(tools):
            if not isinstance(tool, Tool):
                raise TypeError(f"tools[{index}] must be Tool")
            if tool.spec.name in registrations:
                raise EnvironmentError(
                    f"duplicate tool registration: {tool.spec.name!r}"
                )
            registrations[tool.spec.name] = tool
        self._tools = registrations

    @property
    def tool_specs(self) -> Tuple[ToolSpec, ...]:
        return tuple(tool.spec for tool in self._tools.values())

    def execute_tool_calls(
        self,
        calls: Sequence[ToolCall],
    ) -> EnvironmentResult:
        ordered_calls = tuple(calls)
        seen_call_ids = set()
        for index, call in enumerate(ordered_calls):
            if not isinstance(call, ToolCall):
                raise EnvironmentError(f"calls[{index}] must be ToolCall")
            if call.call_id in seen_call_ids:
                raise EnvironmentError(
                    f"duplicate tool call id: {call.call_id!r}"
                )
            seen_call_ids.add(call.call_id)

        results = []
        user_messages = []
        for call in ordered_calls:
            try:
                parsed_arguments = json.loads(call.arguments_json)
            except json.JSONDecodeError as exc:
                results.append(
                    _failed_result(
                        call,
                        f"Malformed JSON arguments for tool {call.name!r}: {exc}",
                    )
                )
                continue

            if not isinstance(parsed_arguments, Mapping):
                results.append(
                    _failed_result(
                        call,
                        f"Tool {call.name!r} arguments must decode to an object",
                    )
                )
                continue

            registration = self._tools.get(call.name)
            if registration is None:
                results.append(
                    _failed_result(call, f"Unknown tool: {call.name}")
                )
                continue

            try:
                outcome = registration.handler(
                    dict(parsed_arguments),
                    timeout_seconds=registration.timeout_seconds,
                )
                if not isinstance(outcome, ToolOutcome):
                    raise TypeError(
                        "tool handler must return ToolOutcome, got "
                        f"{type(outcome).__name__}"
                    )
            except TimeoutError as exc:
                detail = str(exc).strip()
                suffix = f": {detail}" if detail else ""
                results.append(
                    _failed_result(
                        call,
                        f"Tool {call.name!r} timed out{suffix}",
                    )
                )
                continue
            except Exception as exc:
                results.append(
                    _failed_result(
                        call,
                        f"Tool {call.name!r} failed: "
                        f"{exc.__class__.__name__}: {exc}",
                    )
                )
                continue

            results.append(
                ToolResult(
                    call_id=call.call_id,
                    output=outcome.output,
                    success=outcome.success,
                )
            )
            if outcome.success:
                user_messages.extend(outcome.user_messages)

        return EnvironmentResult(
            items=tuple(results),
            user_messages=tuple(user_messages),
        )


__all__ = [
    "CancelToken",
    "Environment",
    "EnvironmentError",
    "EnvironmentResult",
    "Tool",
    "ToolHandler",
    "ToolOutcome",
    "ToolSpec",
    "call_scope",
    "cancel_scope",
    "current_call",
    "current_cancel",
    "current_results_due",
    "results_due_scope",
]
