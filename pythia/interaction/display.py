"""Static display formatting for interaction item batches."""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from threading import Lock
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import Tuple

from ._provider_text import QUOTED_VALUE_CHARS
from ._provider_text import quoted
from ._cli_editor import safe_text
from ._markdown_display import style_markdown
from .compaction import _compaction_summary_text
from .compaction import is_coldstart_pointer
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
from .items import UserToolCall
from .items import UserToolResult
from .items import is_interaction_item
from .tokens import TokenRecord
from .usage import TokenUsage


_SHELL_TOOL_NAMES = frozenset(
    {
        "shell",
        "container.exec",
        "local_shell",
        "shell_command",
        "exec_command",
        "write_stdin",
    }
)

_CODE_EDIT_TOOL_NAMES = frozenset(
    {
        "apply_patch",
        "create_file",
        "edit_file",
        "insert_into_file",
        "replace_in_file",
        "write_file",
    }
)

_SHELL_COMMAND_SEPARATOR_TOKENS = frozenset(
    {"&&", "||", ";", "|", "&"}
)

_GIT_GLOBAL_OPTIONS_WITH_VALUE = frozenset(
    {
        "-c",
        "-C",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--exec-path",
        "--config-env",
        "--super-prefix",
    }
)

_GIT_GLOBAL_OPTION_PREFIXES_WITH_VALUE = (
    "--git-dir=",
    "--work-tree=",
    "--namespace=",
    "--exec-path=",
    "--config-env=",
    "--super-prefix=",
)

_ANSI_RED = "\x1b[31m"
_ANSI_GREEN = "\x1b[32m"
_ANSI_BRIGHT_BLACK = "\x1b[90m"
_ANSI_RESET = "\x1b[0m"


@dataclass(frozen=True)
class DisplayItem:
    """One complete human-readable interaction display block.

    ``text`` is the canonical, undecorated block contents.  Printing an item
    applies the Autopythia/Contradex left-hand quote gutter and, for diff
    blocks, the Contradex diff colorscheme.

    ``label`` optionally identifies the renderer-owned leading ``[label]``
    token in ``text``. It does not affect equality; frontends can use it to
    add attribution without mistaking bracket-leading payloads for labels.

    ``is_markdown`` marks an assistant message's text, which printing shows
    with its markdown styled (``_markdown_display``): headings, bold and
    tables, after the label. A frontend that shows it as written
    (``display.assistant = plain``) clears it. Never with ``is_diff``.
    """

    text: str
    is_diff: bool = field(default=False)
    label: Optional[str] = field(default=None, compare=False, repr=False)
    is_markdown: bool = field(default=False)

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise TypeError("display item text must be a string")
        if not self.text:
            raise ValueError("display item text must not be empty")
        if self.text.endswith(("\n", "\r")):
            raise ValueError(
                "display item text must not have a trailing newline"
            )
        if not isinstance(self.is_diff, bool):
            raise TypeError("display item is_diff must be a bool")
        if not isinstance(self.is_markdown, bool):
            raise TypeError("display item is_markdown must be a bool")
        if self.is_diff and self.is_markdown:
            raise ValueError("a display item is a diff or markdown, not both")
        if self.label is not None:
            if not isinstance(self.label, str):
                raise TypeError("display item label must be a string or None")
            if not self.label or not self.text.startswith(f"[{self.label}]"):
                raise ValueError("display item label must match its leading [label] token")

    def __str__(self) -> str:
        return self.render()

    def render(self, *, width: Optional[int] = None) -> str:
        """The block as a terminal prints it, ``text`` decorated: the gutter,
        and a diff's colors or a markdown item's styles. ``width`` is the
        terminal's columns, which markdown tables fit (less the gutter's);
        None leaves them at their natural widths.

        ``text`` must already be safe (``_cli_editor.safe_text``): the escape
        sequences added here are the only ones a terminal should act on.
        """
        if self.is_diff:
            text = _colorize_diff_text(self.text)
        elif self.is_markdown:
            prefix = _label_prefix(self.text, self.label)
            text = style_markdown(
                self.text[len(prefix):], prefix=prefix,
                width=None if width is None else max(1, width - _GUTTER_COLUMNS),
            )
        else:
            text = self.text
        return _quote_wrap_display_text(text)


def safe_display_item(item: DisplayItem) -> DisplayItem:
    """``item`` with its text safe for a terminal (``_cli_editor.safe_text``),
    to print: content's controls show as code points, so that only the ANSI
    that printing adds acts on the terminal. The label and the markdown
    marker stay, so that styling starts after the label."""
    text = safe_text(item.text)
    label = item.label
    if label is not None and not text.startswith(f"[{label}]"):
        label = None
    return DisplayItem(text, is_diff=item.is_diff, label=label, is_markdown=item.is_markdown)


class ToolCallDisplayIds:
    """Monotonic per-context display IDs (``#1``, ``#2``, ...) for tool calls.

    Shares one 1-based counter across ``ToolCall``, ``UserToolCall``, and
    ``ModelToolCall`` while keying lookups by ``(kind, raw_call_id)`` so raw
    IDs reused across kinds or across ``ContextPrefix`` compactions never
    collide. Underlying raw ``call_id`` values in the context, saves, and
    provider API requests are never modified.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._next_id = 1
        self._latest: Dict[Tuple[str, str], int] = {}

    @staticmethod
    def format_number(number: int) -> str:
        return f"#{number}"

    def _allocate_locked(self, kind: str, call_id: str) -> int:
        number = self._next_id
        self._next_id += 1
        self._latest[(kind, call_id)] = number
        return number

    def seed(self, items: Iterable[InteractionItem]) -> None:
        """Advance the counter from top-level call items (e.g. on /reboot).

        Calls nested inside ``ContextPrefix.prefix_items`` are ignored so kept
        compaction-tail items are never double-counted.
        """
        with self._lock:
            for item in items:
                if isinstance(item, ToolCall):
                    self._allocate_locked("tool", item.call_id)
                elif isinstance(item, UserToolCall):
                    self._allocate_locked("user", item.call.call_id)
                elif isinstance(item, ModelToolCall):
                    self._allocate_locked("model", item.call_id)

    def register(self, kind: str, call_id: str) -> str:
        """Allocate the next monotonic display ID for a rendered call item."""
        with self._lock:
            return self.format_number(self._allocate_locked(kind, call_id))

    def ensure(self, kind: str, call_id: str) -> str:
        """Return an existing display ID for ``(kind, call_id)`` or allocate one."""
        with self._lock:
            existing = self._latest.get((kind, call_id))
            if existing is not None:
                return self.format_number(existing)
            return self.format_number(self._allocate_locked(kind, call_id))

    def lookup(self, kind: str, call_id: str) -> str:
        """Return the latest display ID for ``(kind, call_id)``, or ``call_id`` if unseen."""
        with self._lock:
            existing = self._latest.get((kind, call_id))
            return call_id if existing is None else self.format_number(existing)


@dataclass(frozen=True)
class InteractionItemRenderer:
    """Render completed interaction items using Contradex-style labels."""

    color: bool = True
    show_generic_arguments: bool = False
    # Show raw provider/internal tool call IDs instead of monotonic #1, #2, ...
    show_raw_tool_call_ids: bool = False
    # The session's working directory, or None: an exec_command call shows a
    # workdir that names another one (_exec_command_extras).
    cwd: Optional[str] = None
    # Whether the user approves a model call of the tool of this name before it
    # runs (the CLI's --require-tool-approval), or None: no call waits. Such a
    # call shows what it would do in full: write_stdin's input uncut, and
    # update_plan's plan.
    awaits_approval: Optional[Callable[[str], bool]] = field(default=None, compare=False)
    # Per-context display-ID tracker, or None for a fresh local counter per render_items().
    display_ids: Optional[ToolCallDisplayIds] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.color, bool):
            raise TypeError("color must be a bool")
        if not isinstance(self.show_generic_arguments, bool):
            raise TypeError("show_generic_arguments must be a bool")
        if not isinstance(self.show_raw_tool_call_ids, bool):
            raise TypeError("show_raw_tool_call_ids must be a bool")
        if self.cwd is not None and not isinstance(self.cwd, str):
            raise TypeError("cwd must be a str or None")
        if self.awaits_approval is not None and not callable(self.awaits_approval):
            raise TypeError("awaits_approval must be callable or None")
        if self.display_ids is not None and not isinstance(self.display_ids, ToolCallDisplayIds):
            raise TypeError("display_ids must be ToolCallDisplayIds or None")

    def display_call_id(self, kind: str, call_id: str) -> str:
        """Return the displayed ID for an already-registered call (e.g. approval prompt)."""
        if self.show_raw_tool_call_ids:
            return call_id
        if self.display_ids is not None:
            return self.display_ids.ensure(kind, call_id)
        return call_id

    def render_items(
        self,
        items: Iterable[InteractionItem],
        *,
        source_calls: Iterable[ToolCall] = (),
        source_user_calls: Iterable[UserToolCall] = (),
    ) -> Tuple[DisplayItem, ...]:
        source_calls_tuple = tuple(source_calls)
        source_user_calls_tuple = tuple(source_user_calls)
        call_by_id = self._source_call_map(source_calls_tuple)
        user_call_by_id = self._source_call_map(i.call for i in source_user_calls_tuple)
        model_call_by_id: Dict[str, ModelToolCall] = {}
        item_tuple = tuple(items)
        ids = (
            self.display_ids
            if self.display_ids is not None
            else (None if self.show_raw_tool_call_ids else ToolCallDisplayIds())
        )
        if ids is not None:
            item_tool_ids = {i.call_id for i in item_tuple if isinstance(i, ToolCall)}
            item_user_ids = {i.call.call_id for i in item_tuple if isinstance(i, UserToolCall)}
            for call in source_calls_tuple:
                if call.call_id not in item_tool_ids:
                    ids.ensure("tool", call.call_id)
            for user_call in source_user_calls_tuple:
                if user_call.call.call_id not in item_user_ids:
                    ids.ensure("user", user_call.call.call_id)
        rendered: List[DisplayItem] = []

        for index, item in enumerate(item_tuple):
            if not is_interaction_item(item):
                raise TypeError(
                    "items must contain only InteractionItem values; "
                    f"item {index} is {type(item).__name__}"
                )

            blocks: Tuple[str, ...]
            label: Optional[str] = None
            diff_block_indices: Set[int] = set()
            markdown_block_indices: Set[int] = set()
            if isinstance(item, UserToolCall):
                label = "user-tool-call"
                user_call_by_id[item.call.call_id] = item.call
                shown_id = (
                    ids.register("user", item.call.call_id)
                    if ids is not None
                    else item.call.call_id
                )
                if self.show_raw_tool_call_ids:
                    shown_id = item.call.call_id
                blocks = self._render_tool_call(
                    item.call, diff_block_indices, user=True, display_id=shown_id,
                )
            elif isinstance(item, UserToolResult):
                label = "user-tool-ret"
                shown_id = (
                    item.result.call_id
                    if self.show_raw_tool_call_ids or ids is None
                    else ids.lookup("user", item.result.call_id)
                )
                blocks = self._render_tool_result(
                    item.result, user_call_by_id.get(item.result.call_id),
                    diff_block_indices, user=True, display_id=shown_id,
                )
            elif isinstance(item, Instructions):
                label = "instructions"
                blocks = _render_instructions(item)
            elif isinstance(item, Tools):
                label = "tools"
                names = ", ".join(spec.name for spec in item.specs) or "(none)"
                blocks = (f"[tools] {names}",)
            elif isinstance(item, Message):
                label = item.role.strip() or "message"
                blocks = _render_message(item)
                if label == "assistant" and item.content_text.strip():
                    markdown_block_indices.add(0)  # the text; images follow it
            elif isinstance(item, Reasoning):
                label = "reasoning"
                blocks = _render_reasoning(item)
            elif isinstance(item, ToolCall):
                label = "tool-call"
                call_by_id[item.call_id] = item
                shown_id = (
                    ids.register("tool", item.call_id)
                    if ids is not None
                    else item.call_id
                )
                if self.show_raw_tool_call_ids:
                    shown_id = item.call_id
                blocks = self._render_tool_call(
                    item,
                    diff_block_indices,
                    display_id=shown_id,
                )
            elif isinstance(item, ToolResult):
                label = "tool-ret"
                shown_id = (
                    item.call_id
                    if self.show_raw_tool_call_ids or ids is None
                    else ids.lookup("tool", item.call_id)
                )
                blocks = self._render_tool_result(
                    item,
                    call_by_id.get(item.call_id),
                    diff_block_indices,
                    display_id=shown_id,
                )
            elif isinstance(item, ModelToolCall):
                label = "model-tool-call"
                model_call_by_id[item.call_id] = item
                shown_id = (
                    ids.register("model", item.call_id)
                    if ids is not None
                    else item.call_id
                )
                if self.show_raw_tool_call_ids:
                    shown_id = item.call_id
                blocks = _render_model_tool_call(item, display_id=shown_id)
            elif isinstance(item, ModelToolResult):
                label = "model-tool-ret"
                shown_id = (
                    item.call_id
                    if self.show_raw_tool_call_ids or ids is None
                    else ids.lookup("model", item.call_id)
                )
                blocks = _render_model_tool_result(
                    item,
                    model_call_by_id.get(item.call_id),
                    display_id=shown_id,
                )
            elif isinstance(item, SampleMetadata):
                label = "sample"
                blocks = _render_sample_metadata(item)
            elif isinstance(item, CompactionMetadata):
                label = "compaction"
                blocks = _render_compaction_metadata(item)
            elif isinstance(item, ModelFailure):
                label = "model"
                blocks = _render_model_failure(item)
            elif isinstance(item, TurnSummary):
                label = "turn"
                blocks = _render_turn_summary(item)
            elif isinstance(
                item,
                (ModelSampleBoundary, Init, UserInteractionBoundary),
            ):
                blocks = ()
            elif isinstance(item, OpaqueCompaction):
                label = "compaction"
                blocks = ("[compaction] opaque checkpoint",)
            elif isinstance(item, ContextPrefix):
                label = "context prefix"
                blocks = _render_context_prefix(item)
            else:
                raise TypeError(
                    f"unsupported interaction item: {type(item).__name__}"
                )

            for block_index, block in enumerate(blocks):
                normalized = _normalize_display_block(block)
                if normalized is not None:
                    rendered.append(
                        DisplayItem(
                            normalized,
                            is_diff=(
                                self.color
                                and block_index in diff_block_indices
                            ),
                            is_markdown=block_index in markdown_block_indices,
                            # Extra tool-call and context-prefix blocks are
                            # literal payloads, even when their text happens
                            # to start with [a label].
                            label=(None if block_index > 0 and isinstance(
                                item,
                                (
                                    ToolCall,
                                    UserToolCall,
                                    ModelToolCall,
                                    ModelToolResult,
                                    ContextPrefix,
                                ),
                            ) else None if (
                                block_index > 0
                                and isinstance(item, Message)
                                and label is not None
                                and not normalized.startswith(f"[{label}]")
                            ) else label),
                        )
                    )

        return tuple(rendered)

    def _source_call_map(
        self,
        source_calls: Iterable[ToolCall],
    ) -> Dict[str, ToolCall]:
        calls: Dict[str, ToolCall] = {}
        for index, call in enumerate(tuple(source_calls)):
            if not isinstance(call, ToolCall):
                raise TypeError(
                    "source_calls must contain only ToolCall values; "
                    f"item {index} is {type(call).__name__}"
                )
            if call.call_id in calls:
                raise ValueError(
                    f"duplicate source tool call id: {call.call_id!r}"
                )
            calls[call.call_id] = call
        return calls

    def _render_tool_call(
        self,
        item: ToolCall,
        diff_block_indices: Set[int],
        *,
        user: bool = False,
        display_id: Optional[str] = None,
    ) -> Tuple[str, ...]:
        shown_id = item.call_id if display_id is None else display_id
        label = (f"[user-tool-call] {item.name} ({shown_id})" if user
                 else _format_tool_call_label(item.name, shown_id))
        parsed, raw_arguments = _parse_tool_arguments(item.arguments_json)
        payload = parsed if isinstance(parsed, Mapping) else {}

        if item.name == "icron" and not user and isinstance(parsed, Mapping):
            # The call it stands for, then its code, whole, as apply_patch
            # shows its patch, and its text field, whole too, under a line
            # that says what it is.
            call, code = _format_icron_call(parsed)
            blocks = (f"{label}\n{call}",) + (() if code is None else (code,))
            text = parsed.get("text")
            return blocks + ((_icron_text_block(text),) if isinstance(text, str) else ())

        if item.name in ("media", "ui") and not user and isinstance(parsed, Mapping):
            # The call it stands for, as icron's show.
            return (f"{label}\n{_format_method_call(item.name, parsed)}",)

        # A model call that awaits the user's approval shows what it would do in
        # full (awaits_approval).
        whole = (not user and self.awaits_approval is not None
                 and bool(self.awaits_approval(item.name)))

        if item.name == "write_stdin":
            summary = _format_write_stdin_summary(payload, whole=whole)
            if summary is not None:
                return (f"{label}\n{summary}",)

        command = _extract_shell_command(item.name, payload)
        if command is not None:
            if item.name == "exec_command":
                extras = _exec_command_extras(payload, self.cwd)
                if extras:
                    # On the call's line, so that its block stays the command alone.
                    return (f"{label} {' '.join(extras)}\n{command}",)
            return (f"{label}\n{command}",)

        code_payload = _extract_code_payload(
            item.name,
            parsed,
            raw_arguments,
        )
        if code_payload is not None:
            if item.name == "apply_patch":
                diff_block_indices.add(1)
            return (label, code_payload)

        if item.name == "update_plan":
            if whole and isinstance(parsed, Mapping):
                # The plan it proposes; its result shows it again, as updated.
                plan = _render_update_plan_lines(parsed, heading="Proposed plan")
                if plan:
                    return ("\n".join((label, *plan)),)
            return (label,)

        if self.show_generic_arguments or user:
            # Elide only empty user-call objects, not model debug arguments or
            # falsy non-object values that may be useful in diagnostics.
            if user and isinstance(parsed, Mapping) and not parsed:
                return (label,)
            generic_arguments = _format_generic_arguments(
                parsed,
                raw_arguments,
            )
            if generic_arguments is not None:
                return (label, generic_arguments)

        return (label,)

    def _render_tool_result(
        self,
        item: ToolResult,
        source_call: Optional[ToolCall],
        diff_block_indices: Set[int],
        *,
        user: bool = False,
        display_id: Optional[str] = None,
    ) -> Tuple[str, ...]:
        name = source_call.name if source_call is not None else "tool"
        status = "ok" if item.success else "error"
        shown_id = item.call_id if display_id is None else display_id
        lines = [
            f"[user-tool-ret]  {name} ({shown_id}) [{status}]" if user else _format_tool_result_label(
                name,
                shown_id,
                status=status,
            )
        ]

        plan_lines = ()
        if item.success and name == "update_plan" and source_call is not None:
            parsed, _ = _parse_tool_arguments(source_call.arguments_json)
            if isinstance(parsed, Mapping):
                plan_lines = _render_update_plan_lines(parsed)
                lines.extend(plan_lines)

        output = _normalize_tool_output(item.output)
        if output is not None and not (
            plan_lines and output == "Plan updated"
        ):
            if (
                source_call is not None
                and name in _SHELL_TOOL_NAMES
            ):
                parsed, _ = _parse_tool_arguments(
                    source_call.arguments_json
                )
                payload = parsed if isinstance(parsed, Mapping) else {}
                command = _extract_shell_command(name, payload)
                if (
                    command is not None
                    and _looks_like_git_diff_command(command)
                ):
                    diff_block_indices.add(0)
            lines.append(output)

        return ("\n".join(lines),)


def render_interaction_items(
    items: Iterable[InteractionItem],
    *,
    source_calls: Iterable[ToolCall] = (),
    source_user_calls: Iterable[UserToolCall] = (),
    color: bool = True,
    show_generic_arguments: bool = False,
    show_raw_tool_call_ids: bool = False,
) -> Tuple[DisplayItem, ...]:
    return InteractionItemRenderer(
        color=color,
        show_generic_arguments=show_generic_arguments,
        show_raw_tool_call_ids=show_raw_tool_call_ids,
    ).render_items(
        items,
        source_calls=source_calls,
        source_user_calls=source_user_calls,
    )


def _format_byte_count(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size} B"


def _describe_non_text_source(source_uri: str) -> str:
    """A compact, payload-free label for a ``MediaPart`` source URI."""
    if not source_uri.startswith("data:"):
        return source_uri
    header, _, encoded = source_uri.partition(",")
    media_type = header[len("data:"):].split(";", 1)[0]
    if not media_type:
        media_type = "application/octet-stream"
    padding = encoded[-2:].count("=")
    size = max(0, len(encoded) * 3 // 4 - padding)
    return f"{media_type} {_format_byte_count(size)}"


def _format_model_tool_arguments(name: str, arguments_json: Optional[str]) -> Optional[str]:
    if arguments_json is None:
        return None
    parsed, raw = _parse_tool_arguments(arguments_json)
    if name == "google_search" and isinstance(parsed, Mapping):
        queries = parsed.get("queries")
        if isinstance(queries, list):
            shown = [str(q).strip() for q in queries if isinstance(q, str) and q.strip()]
            if shown:
                prefix = "query" if len(shown) == 1 else "queries"
                return f"{prefix}: " + "; ".join(shown)
        query = parsed.get("query")
        if isinstance(query, str) and query.strip():
            return f"query: {query.strip()}"
    return _format_generic_arguments(parsed, raw)


def _render_model_tool_call(
    item: ModelToolCall,
    *,
    display_id: Optional[str] = None,
) -> Tuple[str, ...]:
    shown_id = item.call_id if display_id is None else display_id
    header = f"[model-tool-call] {item.name} ({shown_id})"
    args_text = _format_model_tool_arguments(item.name, item.arguments_json)
    if args_text:
        return (f"{header}\n{args_text}",)
    return (header,)


def _render_model_tool_result(
    item: ModelToolResult,
    source_call: Optional[ModelToolCall],
    *,
    display_id: Optional[str] = None,
) -> Tuple[str, ...]:
    name = item.name or (source_call.name if source_call is not None else "model_tool")
    status = "ok" if item.success else "error"
    shown_id = item.call_id if display_id is None else display_id
    lines = [f"[model-tool-ret]  {name} ({shown_id}) [{status}]"]
    if item.output is not None:
        output = _normalize_tool_output(item.output)
        if output is not None:
            lines.append(output)
    return ("\n".join(lines),)


def _render_message_citations(item: Message) -> Optional[str]:
    if not item.experimental_citations:
        return None
    seen = set()
    lines: List[str] = []
    for citation in item.experimental_citations:
        key = (citation.title, citation.url, citation.cited_text)
        if key in seen:
            continue
        seen.add(key)
        index = len(lines) + 1
        if citation.title and citation.url:
            lines.append(f"[{index}] {citation.title} <{citation.url}>")
        elif citation.url:
            lines.append(f"[{index}] <{citation.url}>")
        elif citation.title:
            lines.append(f"[{index}] {citation.title}")
        elif citation.cited_text:
            snippet = " ".join(citation.cited_text.split())
            lines.append(f"[{index}] {snippet[:120]}")
    if not lines:
        return None
    return "Sources:\n" + "\n".join(lines)


def _render_message(item: Message) -> Tuple[str, ...]:
    role = item.role.strip() or "message"
    blocks = []
    text = item.content_text
    if text.strip():
        blocks.append(f"[{role}] {text}")
    for part in item.parts:
        if isinstance(part, TextPart):
            continue
        blocks.append(
            f"[{role}] [image] {_describe_non_text_source(part.source_uri)}"
        )
    sources = _render_message_citations(item)
    if sources is not None:
        blocks.append(sources)
    return tuple(blocks)


def message_summary(message: Message) -> str:
    """A message's text with each image as its payload-free label, in order.

    For example ``[image] image/png 12.0 KiB``, as the transcript shows it
    (without role tags). A plain-string message is just its text.
    """
    if not message.has_media:
        return message.content_text
    return "\n".join(
        part.text if isinstance(part, TextPart)
        else f"[image] {_describe_non_text_source(part.source_uri)}"
        for part in message.parts
    )


def _render_instructions(item: Instructions) -> Tuple[str, ...]:
    # Unlike Message, empty/whitespace-only instructions are still shown
    # so the audit trail preserves presence vs absence.
    if not item.text.strip():
        return ("[instructions]",)
    return (f"[instructions] {item.text}",)


def _render_context_prefix(item: ContextPrefix) -> Tuple[str, ...]:
    """The item count, then the checkpoint's new text, if it has any.

    That is a pi summary's text, or else a coldstart pointer, which is always
    a coldstart checkpoint's last item; such a checkpoint never holds a
    summary. The kept items were already shown where they first appeared.
    """
    item_count = len(item.prefix_items)
    noun = "item" if item_count == 1 else "items"
    blocks = [f"[context prefix] {item_count} {noun}"]
    for prefix_item in reversed(item.prefix_items):
        summary = _compaction_summary_text(prefix_item)
        if summary is not None:
            blocks.append(summary)
            break
    else:
        if item.prefix_items and is_coldstart_pointer(item.prefix_items[-1]):
            blocks.append(item.prefix_items[-1].content)
    return tuple(blocks)


def _render_sample_metadata(item: SampleMetadata) -> Tuple[str, ...]:
    usage = item.usage
    elapsed = (
        "" if item.elapsed_seconds is None else f" elapsed={item.elapsed_seconds:.2f}s"
    )
    attempts = (
        "" if item.request_attempts == 1 else f" attempts={item.request_attempts}"
    )
    recovery = (
        "" if not item.recovery else f" recovery={_runs_text(item.recovery)}"
    )
    tokens = "" if item.tokens is None else _token_trace_text(item.tokens, usage)
    return (
        "[sample] "
        f"input={usage.input_tokens} "
        f"output={usage.output_tokens} "
        f"total={usage.total_tokens} "
        f"cached={usage.cached_input_tokens}{tokens}{elapsed}{attempts}{recovery}",
    )


def _token_trace_text(tokens: TokenRecord, usage: TokenUsage) -> str:
    """A sample's token trace, as its ``[sample]`` line shows it: the prompt's
    tokens that the record saves and the sample's (- for a part that the
    server didn't send), then the offset when it isn't the cache hit (after
    a preemption), and the gap when there is one."""
    prefix = "-" if tokens.prefix_token_ids is None else len(tokens.prefix_token_ids)
    sample = "-" if tokens.sample_token_ids is None else len(tokens.sample_token_ids)
    text = f" tokens={prefix}/{sample}"
    if tokens.prefix_offset is not None and tokens.prefix_offset != usage.cached_input_tokens:
        text += f" offset={tokens.prefix_offset}"
    if tokens.prefix_gap_token_ids is not None:
        text += f" gap={len(tokens.prefix_gap_token_ids)}"
    return text


def _render_compaction_metadata(
    item: CompactionMetadata,
) -> Tuple[str, ...]:
    usage = item.usage
    fields = [
        "[compaction]",
        f"protocol={item.protocol}",
        f"input={usage.input_tokens}",
        f"output={usage.output_tokens}",
        f"total={usage.total_tokens}",
        f"cached={usage.cached_input_tokens}",
    ]
    if item.elapsed_seconds is not None:
        fields.append(f"elapsed={item.elapsed_seconds:.2f}s")
    if item.request_attempts != 1:
        fields.append(f"attempts={item.request_attempts}")
    if item.recovery:
        fields.append(f"recovery={_runs_text(item.recovery)}")
    return (" ".join(fields),)


# A shown list of labels has one entry per run of equal labels, with the run's
# length in parentheses past 1, such as rate_limit_retry(36). Past this many
# runs, it shows the first and the last, with the number of labels between
# them: http_503_retry(2),…(33),connection_retry.
_MAX_SHOWN_RUNS = 4


def _runs_text(labels: Tuple[str, ...]) -> str:
    """A list of labels as a line shows it, bounded: a ``recovery`` list, to
    which an automatic retry adds a label each time, without limit when
    unbounded, or a model failure's ``event_types``, such as the last 64
    events of a Claude Relay stream. Saves keep the whole list."""
    runs: List[List] = []
    for label in labels:
        if runs and runs[-1][0] == label:
            runs[-1][1] += 1
        else:
            runs.append([label, 1])
    shown = [label if count == 1 else f"{label}({count})" for label, count in runs]
    if len(runs) > _MAX_SHOWN_RUNS:
        between = sum(count for _label, count in runs[1:-1])
        shown = [shown[0], f"…({between})", shown[-1]]
    return ",".join(shown)


def _render_model_failure(item: ModelFailure) -> Tuple[str, ...]:
    fields = [f"[model] {item.message}", f"kind={item.category}"]
    for name, value in (
        ("provider", item.provider),
        ("model", item.model),
        ("auth_source", item.auth_source),
        ("status", item.http_status),
        # The requests of this one attempt, as on a [sample] line: shown past 1.
        ("attempts", None if item.attempt_count == 1 else item.attempt_count),
        ("request_id", item.request_id),
        ("response_id", item.response_id),
        ("cf_ray", item.cf_ray),
        ("auth_error", item.authorization_error),
        ("auth_code", item.auth_error_code),
        ("error_code", item.error_code),
        ("events", item.event_count or None),
        ("completed_items", item.completed_item_count or None),
        ("last_event", item.last_event_type),
        ("last_sequence", item.last_sequence_number),
        (
            "elapsed",
            None if item.elapsed_seconds is None else f"{item.elapsed_seconds:.2f}s",
        ),
    ):
        if value is not None:
            fields.append(f"{name}={value}")
    if item.recovery:
        fields.append(f"recovery={_runs_text(item.recovery)}")
    if item.event_types:
        fields.append(f"event_types={_runs_text(item.event_types)}")
    return (" ".join(fields),)


def _render_turn_summary(item: TurnSummary) -> Tuple[str, ...]:
    # Contradex-style end-of-turn aggregate: warm = cached, cold = non-cached.
    # Keep field-order stable for tests: input/output sums, cold sum,
    # warm sum/max, context window, sample/compaction counts.
    return (
        "[turn] "
        f"input_sum={item.input_tokens_sum} "
        f"output_sum={item.output_tokens_sum} "
        f"cold_sum={item.non_cached_input_tokens_sum} "
        f"cached_sum={item.cached_input_tokens_sum} "
        f"cached_max={item.cached_input_tokens_max} "
        f"context={item.context_tokens} "
        f"samples={item.sample_count} "
        f"compactions={item.compaction_count}"
        + (
            ""
            if item.elapsed_seconds is None
            else f" elapsed={item.elapsed_seconds:.2f}s"
        ),
    )


def _render_reasoning(item: Reasoning) -> Tuple[str, ...]:
    summaries = tuple(
        value.strip()
        for value in item.summary
        if value.strip()
    )
    if summaries:
        return tuple(f"[reasoning] {value}" for value in summaries)
    fallback = item.content.strip()
    if fallback:
        return (f"[reasoning] {fallback}",)
    # Providers can return a valid reasoning item whose only payload is opaque:
    # a Responses item containing only ``encrypted_content``, or a Messages
    # thinking block with empty ``thinking`` text and only a ``signature``
    # (``content_signature``).  That data is needed for provider replay but is
    # not human-readable and must not be printed.  Still render a redacted
    # marker so the transcript does not silently lose the item's position.
    if item.encrypted_content is not None or item.content_signature is not None:
        return ("[reasoning] ...",)
    return ()


def _parse_tool_arguments(
    arguments_json: str,
) -> Tuple[Optional[object], str]:
    raw = arguments_json
    stripped = raw.strip()
    if not stripped:
        return None, raw
    try:
        return json.loads(stripped), raw
    except json.JSONDecodeError:
        return None, raw


def _stringify_command(value: object) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    if isinstance(value, list):
        normalized = [
            str(part).strip()
            for part in value
            if str(part).strip()
        ]
        if normalized:
            return " ".join(normalized)
    return None


def _extract_shell_command(
    name: str,
    payload: Mapping[str, object],
) -> Optional[str]:
    if name not in _SHELL_TOOL_NAMES:
        return None
    if name == "write_stdin":
        return None  # its input, not a command (_format_write_stdin_summary)
    command = payload.get("cmd")
    if command is None:
        command = payload.get("command")
    return _stringify_command(command)


def _format_write_stdin_summary(
    payload: Mapping[str, object],
    *, whole: bool = False,
) -> Optional[str]:
    """Its session, and its input as a Python literal, so that Enter (a
    newline) and control keys show: cut as ``quoted`` cuts, with its size,
    unless ``whole``."""
    parts = []
    if "session_id" in payload:
        parts.append(f"session_id={payload['session_id']}")
    if "chars" in payload:
        chars = str(payload.get("chars") or "")
        shown = repr(chars)
        if not whole and len(shown) > QUOTED_VALUE_CHARS:
            shown = f"{quoted(chars)} ({len(chars.encode('utf-8'))} bytes)"
        parts.append(f"chars={shown}")
    return " ".join(parts) if parts else None


def _exec_command_extras(
    arguments: Mapping[str, object],
    cwd: Optional[str],
) -> List[str]:
    """exec_command's arguments that change where or how its command runs,
    when they aren't the defaults: a workdir that names a directory other than
    the session's (``cwd``; none shows while that is unknown), and a login
    other than true."""
    extras = []
    workdir = arguments.get("workdir")
    if cwd is not None and workdir not in (None, "") and not (
            isinstance(workdir, str) and _names_directory(workdir, cwd)):
        extras.append(f"workdir={workdir!r}")
    login = arguments.get("login", True)
    if login is not True:
        extras.append(f"login={login!r}")
    return extras


def _names_directory(workdir: str, cwd: str) -> bool:
    """Whether ``workdir`` names ``cwd``, read as exec_command reads it (after
    ``~``, from ``cwd``) but lexically: no symlink is followed."""
    path = os.path.join(cwd, os.path.expanduser(workdir))
    return os.path.normpath(path) == os.path.normpath(cwd)


def _extract_code_payload(
    name: str,
    parsed: Optional[object],
    raw_arguments: str,
) -> Optional[str]:
    if name not in _CODE_EDIT_TOOL_NAMES:
        return None

    if isinstance(parsed, Mapping):
        for key in (
            "patch",
            "input",
            "diff",
            "raw",
            "value",
            "content",
            "text",
            "code",
        ):
            payload = _normalize_tool_payload(parsed.get(key))
            if payload is not None:
                return payload
        return None

    if isinstance(parsed, str):
        return _normalize_tool_payload(parsed)
    if parsed is None:
        return _normalize_tool_payload(raw_arguments)
    return None


def _format_generic_arguments(
    parsed: Optional[object],
    raw_arguments: str,
) -> Optional[str]:
    if parsed is not None:
        return json.dumps(
            parsed,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    return _normalize_tool_payload(raw_arguments)


def _format_tool_call_label(name: str, call_id: str) -> str:
    return f"[tool-call] {name} ({call_id})"


def _format_icron_call(arguments: Mapping[str, object]) -> Tuple[str, Optional[str]]:
    """An icron tool call as the Python call icron reads, and its code.

    Every form of a call reads the same: ``{"call": "schedule('Hi', after=10*60)"}``
    and the first version's ``{"action": "schedule", "message": "Hi", "after":
    600}`` both read ``icron.schedule(message='Hi', after=600)``, and code
    alone reads ``icron.exec()``. Values are Python literals, messages in
    full. A call that icron refuses shows as written.
    """
    from .loop.icron import call_text  # here, since the loop imports this module

    read = call_text(arguments)
    if read is not None:
        return read[0], _normalize_tool_payload(read[1])
    code = _normalize_tool_payload(arguments.get("code"))
    written = arguments.get("call")
    if isinstance(written, str):
        written = written.strip()
        return (written if written.startswith("icron.") else f"icron.{written}"), code
    action = arguments.get("action")
    method = ("yield_" if action == "yield" else action) if isinstance(action, str) else "?"
    keywords = ", ".join(f"{key}={value!r}" for key, value in arguments.items()
                         if key not in ("action", "code", "text"))
    return f"icron.{method}({keywords})", code


def _icron_text_block(text: str) -> str:
    """An icron call's text field, which its code sees as text: whole, as its code
    shows, under a line that says what it is."""
    body = text.rstrip("\r\n")
    return f"text:\n{body}" if body.strip() else "text: (blank)"


def _format_method_call(tool: str, arguments: Mapping[str, object]) -> str:
    """A media or ui tool call as the Python call the tool reads, such as
    ``media.attach('build/shot.png', text='Is it green?')``, its arguments in
    full. A call that the tool refuses shows as written."""
    # Here, since the tools' modules import this one.
    if tool == "media":
        from .media_tool import call_text
    else:
        from .ui_tool import call_text

    read = call_text(arguments)
    if read is not None:
        return read
    written = arguments.get("call")
    if isinstance(written, str):
        written = written.strip()
        return written if written.startswith(f"{tool}.") else f"{tool}.{written}"
    keywords = ", ".join(f"{key}={value!r}" for key, value in arguments.items())
    return f"{tool}({keywords})"


def _format_tool_result_label(
    name: str,
    call_id: str,
    *,
    status: str,
) -> str:
    return f"[tool-ret]  {name} ({call_id}) [{status}]"


def _render_update_plan_lines(
    payload: Mapping[str, object],
    *, heading: str = "Updated plan",
) -> Tuple[str, ...]:
    raw_plan = payload.get("plan")
    if not isinstance(raw_plan, list):
        return ()

    lines = [f"[plan] {heading}"]
    explanation = payload.get("explanation")
    if isinstance(explanation, str):
        normalized_explanation = explanation.strip()
        if normalized_explanation:
            lines.append(f"[plan] note: {normalized_explanation}")

    rendered_steps = 0
    for item in raw_plan:
        if not isinstance(item, Mapping):
            continue
        step = str(item.get("step") or "").strip()
        if not step:
            continue
        status = str(item.get("status") or "").strip()
        lines.append(f"[plan] {_format_plan_status(status)} {step}")
        rendered_steps += 1

    if rendered_steps == 0:
        lines.append("[plan] (no steps provided)")
    return tuple(lines)


def _format_plan_status(status: str) -> str:
    if status == "completed":
        return "[x]"
    if status == "in_progress":
        return "[>]"
    if status == "pending":
        return "[ ]"
    return f"[{status or '?'}]"


def _normalize_tool_payload(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    normalized = value.rstrip("\r\n")
    if not normalized.strip():
        return None
    return normalized


def _normalize_tool_output(value: object) -> Optional[str]:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    normalized = text.rstrip("\r\n")
    if not normalized.strip():
        return None
    return normalized


def _normalize_display_block(value: object) -> Optional[str]:
    if not isinstance(value, str):
        raise TypeError("display blocks must be strings")
    normalized = value.rstrip("\r\n")
    if not normalized.strip():
        return None
    return normalized


def _colorize_diff_text(payload: str) -> str:
    lines = payload.split("\n")
    metadata_header_indices = _collect_diff_metadata_header_indices(lines)
    return "\n".join(
        _colorize_diff_line(
            line,
            is_metadata_header=(index in metadata_header_indices),
        )
        for index, line in enumerate(lines)
    )


def _bright_black(text: str) -> str:
    return f"{_ANSI_BRIGHT_BLACK}{text}{_ANSI_RESET}"


# The columns that the gutter takes on each line (_quote_wrap_display_text).
_GUTTER_COLUMNS = 4


def _label_prefix(text: str, label: Optional[str]) -> str:
    """The leading ``[label]`` of ``text`` and the space after it, if any."""
    if label is None:
        return ""
    prefix = f"[{label}]"
    return prefix + " " if text.startswith(prefix + " ") else prefix


def _quote_wrap_display_text(text: str) -> str:
    """Apply the Autopythia display gutter to a completed block."""
    lines = text.split("\n")
    if len(lines) == 1:
        return f"   {_bright_black('[')}{lines[0]}"

    parts = [f"   {_bright_black('⌜')}{lines[0]}"]
    parts.extend(f"    {line}" if line else "" for line in lines[1:-1])
    parts.append(f"   {_bright_black('⌞')}{lines[-1]}")
    return "\n".join(parts)


def _colorize_diff_line(
    line: str,
    *,
    is_metadata_header: bool = False,
) -> str:
    if not line or is_metadata_header:
        return line
    if line.startswith("+"):
        return f"{_ANSI_GREEN}{line}{_ANSI_RESET}"
    if line.startswith("-"):
        return f"{_ANSI_RED}{line}{_ANSI_RESET}"
    return line


def _collect_diff_metadata_header_indices(lines: List[str]) -> set:
    metadata_indices = set()
    pending_old_indices = []
    in_hunk = False

    for index, line in enumerate(lines):
        if in_hunk:
            if _is_unified_diff_hunk_line(line):
                continue
            in_hunk = False

        if _is_unified_diff_hunk_header(line):
            in_hunk = True
            pending_old_indices.clear()
            continue

        if _is_unified_old_file_header_line(line):
            pending_old_indices.append(index)
            continue

        if _is_unified_new_file_header_line(line):
            if pending_old_indices:
                metadata_indices.update(pending_old_indices)
                metadata_indices.add(index)
            pending_old_indices.clear()
            continue

        pending_old_indices.clear()

    return metadata_indices


def _is_unified_diff_hunk_header(line: str) -> bool:
    return line.startswith("@@")


def _is_unified_diff_hunk_line(line: str) -> bool:
    if not line:
        return False
    return line.startswith((" ", "+", "-", "\\"))


def _is_unified_old_file_header_line(line: str) -> bool:
    return _is_unified_file_header_line(line, prefix="---")


def _is_unified_new_file_header_line(line: str) -> bool:
    return _is_unified_file_header_line(line, prefix="+++")


def _is_unified_file_header_line(line: str, *, prefix: str) -> bool:
    if not line.startswith(prefix):
        return False
    if len(line) == len(prefix):
        return False
    return line[len(prefix)] in {" ", "\t"}


def _looks_like_git_diff_command(command: str) -> bool:
    stripped = command.strip()
    if not stripped:
        return False

    try:
        tokens = shlex.split(stripped)
    except ValueError:
        tokens = stripped.split()

    if not tokens:
        return False

    segment = []
    for token in tokens:
        if token in _SHELL_COMMAND_SEPARATOR_TOKENS:
            if _segment_invokes_git_diff(segment):
                return True
            segment = []
            continue
        segment.append(token)

    return _segment_invokes_git_diff(segment)


def _segment_invokes_git_diff(tokens: List[str]) -> bool:
    if not tokens:
        return False

    index = 0
    while index < len(tokens) and _looks_like_env_assignment(tokens[index]):
        index += 1

    if index < len(tokens) and tokens[index] == "env":
        index += 1
        while index < len(tokens):
            token = tokens[index]
            if token == "-u" and index + 1 < len(tokens):
                index += 2
                continue
            if token.startswith("-") or _looks_like_env_assignment(token):
                index += 1
                continue
            break

    if index >= len(tokens) or tokens[index] != "git":
        return False

    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == "diff":
            return True
        if token in _GIT_GLOBAL_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if token.startswith(_GIT_GLOBAL_OPTION_PREFIXES_WITH_VALUE):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return False

    return False


def _looks_like_env_assignment(token: str) -> bool:
    if "=" not in token:
        return False
    name, _, _ = token.partition("=")
    if not name or not (name[0].isalpha() or name[0] == "_"):
        return False
    return all(char.isalnum() or char == "_" for char in name)


__all__ = [
    "DisplayItem",
    "InteractionItemRenderer",
    "ToolCallDisplayIds",
    "message_summary",
    "render_interaction_items",
]
