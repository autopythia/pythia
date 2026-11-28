from __future__ import annotations

import os
import select
import signal
import shutil
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from threading import Lock
from typing import Dict
from typing import Optional
from typing import Tuple
from typing import Union

from .._debug_trace import annotate_operation
from ..environment import Tool
from ..environment import ToolOutcome
from ..environment import ToolSpec
from ..environment import current_cancel
from ..environment import current_results_due
from ..timeouts import DEFAULT_TOOL_TIMEOUT_SECONDS
from ._workspace import WorkspacePolicy

# After stdout reaches EOF, the shell may still be exiting. Wait at least this
# long for it, even on a zero-length poll, before reporting a live session.
_EOF_EXIT_GRACE_SECONDS = 0.05
# Linux may end a select() (poll, epoll) wait up to 0.1% of its timeout late,
# 0.5% for a niced process, and at most 100 ms (fs/select.c,
# select_estimate_accuracy); on an idle CPU it usually does: a 59 s wait
# returned after 59.059 s. So a wait asks for that much less
# (_select_timeout), then waits out what is left the same way, and ends within
# about 0.1 ms of its deadline, as time.sleep() does.
#
# This runs on every platform: it is harmless elsewhere. macOS delays every
# timeout alike to coalesce timers (select, kevent, nanosleep): by at most 1/8
# of the time left and 1 ms for a foreground process, more in the background
# or under App Nap (XNU, osfmk/kern/timer_call.c; not measured here). There a
# wait still ends within that millisecond of its deadline, at the cost of a
# couple more select() calls, since the loop ends a wait early only at EOF or
# a cancel.
_SELECT_LATE_SHARE = 0.005
_SELECT_LATE_MAX_SECONDS = 0.1


def _select_timeout(remaining: float) -> float:
    """A select() timeout that ends by ``remaining``, however late Linux fires it."""
    return remaining - min(remaining * _SELECT_LATE_SHARE, _SELECT_LATE_MAX_SECONDS)


_STRIPPED_COMMAND_ENV_VARS = frozenset(("PYTHIA_GEMINI_OAUTH_CLIENT_SECRET",))


def _subprocess_env() -> Optional[dict[str, str]]:
    if not any(name in os.environ for name in _STRIPPED_COMMAND_ENV_VARS):
        return None
    return {k: v for k, v in os.environ.items() if k not in _STRIPPED_COMMAND_ENV_VARS}


@dataclass
class _CommandSession:
    session_id: int
    process: subprocess.Popen
    started_at: float
    cwd: Path
    cmd: str
    lock: Lock = field(default_factory=Lock)


@dataclass(frozen=True)
class _Wait:
    """One command call's wait for output: what it asked for, after the tool's cap."""

    requested_seconds: float
    seconds: float
    limited_by: str  # "request" or "tool_cap" (``Tool.timeout_seconds``)

    def from_now(self) -> float:
        """The wait, starting now, ending by the time the call's result is due.

        Never below zero: past that time the call still starts its process or
        writes its input, then returns at once (``current_results_due``). The
        limits are added to the traced tool call, if any.
        """
        seconds, limited_by = self.seconds, self.limited_by
        due = current_results_due()
        if due is not None:
            left = max(0.0, due - time.monotonic())
            if left < seconds:
                seconds, limited_by = left, "results_due"
        annotate_operation(
            wait_requested_seconds=round(self.requested_seconds, 3),
            wait_seconds=round(seconds, 3),
            wait_limited_by=limited_by,
        )
        return seconds


def _require_nonnegative_integer(
    value: object,
    field_name: str,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a nonnegative integer")
    return value


def _optional_positive_integer(
    value: object,
    field_name: str,
) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer or null")
    return value


def _approx_token_count(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _truncate_output(text: str, max_tokens: Optional[int]) -> str:
    if max_tokens is None:
        return text
    max_chars = max_tokens * 4
    if len(text) <= max_chars:
        return text
    marker = "\n... output truncated ...\n"
    available = max(0, max_chars - len(marker))
    prefix_chars = available // 2
    suffix_chars = available - prefix_chars
    prefix = text[:prefix_chars]
    suffix = text[-suffix_chars:] if suffix_chars else ""
    return f"{prefix}{marker}{suffix}"


def _nonempty_environment_value(name: str) -> Optional[str]:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return None
    return value


def _detect_default_shell() -> str:
    bash_detected = any(
        _nonempty_environment_value(name) is not None
        for name in ("BASH_VERSION", "BASH_VERSINFO")
    )
    zsh_detected = _nonempty_environment_value("ZSH_VERSION") is not None

    if bash_detected and not zsh_detected:
        bash_path = _nonempty_environment_value("BASH")
        if bash_path is not None:
            return bash_path
        discovered_bash = shutil.which("bash")
        if discovered_bash is not None:
            return discovered_bash

    if zsh_detected and not bash_detected:
        discovered_zsh = shutil.which("zsh")
        if discovered_zsh is not None:
            return discovered_zsh

    configured_shell = _nonempty_environment_value("SHELL")
    if configured_shell is not None:
        return configured_shell

    return shutil.which("bash") or shutil.which("sh") or "/bin/sh"


class CommandRuntime:
    """Owns unsandboxed local subprocesses shared by command tools."""

    def __init__(
        self,
        cwd: Union[str, Path] = ".",
        *,
        shell: Optional[str] = None,
        enable_workspace: bool = True,
        default_exec_yield_time_ms: int = 10_000,
        default_write_yield_time_ms: int = 250,
        default_max_output_tokens: Optional[int] = 4_000,
        max_yield_time_ms: int = round(DEFAULT_TOOL_TIMEOUT_SECONDS * 1000),
        _workspace_policy: Optional[WorkspacePolicy] = None,
    ) -> None:
        root = Path(cwd).expanduser().resolve()
        if not root.exists():
            raise ValueError(f"cwd does not exist: {root}")
        if not root.is_dir():
            raise ValueError(f"cwd is not a directory: {root}")

        if shell is not None and (
            not isinstance(shell, str) or not shell.strip()
        ):
            raise ValueError("shell must not be empty")
        if not isinstance(enable_workspace, bool):
            raise TypeError("enable_workspace must be a bool")
        selected_shell = shell if shell is not None else _detect_default_shell()
        resolved_shell = shutil.which(selected_shell)
        if resolved_shell is None:
            raise ValueError(f"shell is not executable: {selected_shell}")

        self.cwd = root
        self.shell = resolved_shell
        if _workspace_policy is not None and not isinstance(
            _workspace_policy,
            WorkspacePolicy,
        ):
            raise TypeError("_workspace_policy must be WorkspacePolicy or None")
        self._workspace_policy = (
            _workspace_policy or WorkspacePolicy(enable_workspace)
        )
        self.default_exec_yield_time_ms = _require_nonnegative_integer(
            default_exec_yield_time_ms,
            "default_exec_yield_time_ms",
        )
        self.default_write_yield_time_ms = _require_nonnegative_integer(
            default_write_yield_time_ms,
            "default_write_yield_time_ms",
        )
        self.default_max_output_tokens = _optional_positive_integer(
            default_max_output_tokens,
            "default_max_output_tokens",
        )
        self.max_yield_time_ms = _require_nonnegative_integer(
            max_yield_time_ms,
            "max_yield_time_ms",
        )
        if self.default_exec_yield_time_ms > self.max_yield_time_ms:
            raise ValueError(
                "default_exec_yield_time_ms must not exceed max_yield_time_ms"
            )
        if self.default_write_yield_time_ms > self.max_yield_time_ms:
            raise ValueError(
                "default_write_yield_time_ms must not exceed "
                "max_yield_time_ms"
            )

        self._sessions: Dict[int, _CommandSession] = {}
        self._next_session_id = 1
        self._next_chunk_id = 1
        self._lock = Lock()
        self._closed = False

    @property
    def active_session_ids(self) -> Tuple[int, ...]:
        with self._lock:
            return tuple(sorted(self._sessions))

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("command runtime is closed")

    def _resolve_workdir(self, value: object) -> Path:
        if value is None or value == "":
            return self.cwd
        if not isinstance(value, str):
            raise ValueError("workdir must be a string")
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self.cwd / candidate
        resolved = candidate.resolve()
        if (
            self._workspace_policy.enabled
            and resolved != self.cwd
            and self.cwd not in resolved.parents
        ):
            raise ValueError(f"workdir escapes configured cwd: {value}")
        if not resolved.is_dir():
            raise ValueError(f"workdir is not a directory: {value}")
        return resolved

    def _next_chunk(self) -> str:
        with self._lock:
            chunk_id = self._next_chunk_id
            self._next_chunk_id += 1
        return str(chunk_id)

    def _next_session(self, process: subprocess.Popen, cwd: Path, cmd: str) -> int:
        with self._lock:
            if self._closed:
                self._terminate_process(process)
                raise RuntimeError("command runtime is closed")
            session_id = self._next_session_id
            self._next_session_id += 1
            self._sessions[session_id] = _CommandSession(
                session_id=session_id,
                process=process,
                started_at=time.monotonic(),
                cwd=cwd,
                cmd=cmd,
            )
            return session_id

    def _wait(
        self,
        arguments: Mapping[str, object],
        timeout_seconds: Optional[float],
        *,
        default_yield_time_ms: int,
    ) -> _Wait:
        raw_yield = arguments.get("yield_time_ms", default_yield_time_ms)
        yield_time_ms = _require_nonnegative_integer(
            raw_yield,
            "yield_time_ms",
        )
        if yield_time_ms > self.max_yield_time_ms:
            raise ValueError(
                f"yield_time_ms must not exceed {self.max_yield_time_ms}"
            )
        requested = yield_time_ms / 1000.0
        if timeout_seconds is not None and timeout_seconds < requested:
            return _Wait(requested, timeout_seconds, "tool_cap")
        return _Wait(requested, requested, "request")

    def _max_output_tokens(
        self,
        arguments: Mapping[str, object],
    ) -> Optional[int]:
        return _optional_positive_integer(
            arguments.get(
                "max_output_tokens",
                self.default_max_output_tokens,
            ),
            "max_output_tokens",
        )

    def exec_command(
        self,
        arguments: Mapping[str, object],
        *,
        timeout_seconds: Optional[float] = None,
    ) -> ToolOutcome:
        self._ensure_open()
        if not isinstance(arguments, Mapping):
            raise TypeError("exec_command arguments must be a mapping")

        cmd = arguments.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError("exec_command requires a non-empty cmd")
        raw_login = arguments.get("login", True)
        if not isinstance(raw_login, bool):
            raise ValueError("login must be a bool")

        workdir = self._resolve_workdir(arguments.get("workdir"))
        wait = self._wait(
            arguments,
            timeout_seconds,
            default_yield_time_ms=self.default_exec_yield_time_ms,
        )
        max_output_tokens = self._max_output_tokens(arguments)
        argv = [self.shell, "-lc" if raw_login else "-c", cmd]

        started_at = time.monotonic()
        process = subprocess.Popen(
            argv,
            cwd=str(workdir),
            env=_subprocess_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=False,
            start_new_session=os.name == "posix",
        )
        session_id = None
        try:
            if process.stdout is not None:
                os.set_blocking(process.stdout.fileno(), False)

            output, interrupted = self._read_process_output(process, wait.from_now())
            exit_code = process.poll()
            if exit_code is None:
                session_id = self._next_session(process, workdir, cmd)
            else:
                self._close_process_pipes(process)

            return ToolOutcome(
                output=self._format_response(
                    chunk_id=self._next_chunk(),
                    wall_time_seconds=time.monotonic() - started_at,
                    exit_code=exit_code,
                    session_id=session_id,
                    output=output,
                    max_output_tokens=max_output_tokens,
                    interrupted=interrupted,
                ),
                success=True,
            )
        except BaseException:
            # A read/setup/formatting failure must not leave a child for which
            # no usable handle was returned (possibly not registered yet).
            if session_id is not None:
                with self._lock:
                    self._sessions.pop(session_id, None)
            self._terminate_process(process)
            raise

    def write_stdin(
        self,
        arguments: Mapping[str, object],
        *,
        timeout_seconds: Optional[float] = None,
    ) -> ToolOutcome:
        self._ensure_open()
        if not isinstance(arguments, Mapping):
            raise TypeError("write_stdin arguments must be a mapping")

        raw_session_id = arguments.get("session_id")
        if (
            isinstance(raw_session_id, bool)
            or not isinstance(raw_session_id, int)
            or raw_session_id <= 0
        ):
            raise ValueError("write_stdin requires a positive session_id")
        chars = arguments.get("chars", "")
        if not isinstance(chars, str):
            raise ValueError("chars must be a string")

        wait = self._wait(
            arguments,
            timeout_seconds,
            default_yield_time_ms=self.default_write_yield_time_ms,
        )
        max_output_tokens = self._max_output_tokens(arguments)
        with self._lock:
            session = self._sessions.get(raw_session_id)
        if session is None:
            raise ValueError(f"unknown session_id: {raw_session_id}")

        started_at = time.monotonic()
        process = session.process
        with session.lock:
            if chars and process.poll() is None:
                if process.stdin is None:
                    raise ValueError("process stdin is unavailable")
                try:
                    process.stdin.write(chars.encode("utf-8"))
                    process.stdin.flush()
                except BrokenPipeError as exc:
                    raise ValueError("process stdin is closed") from exc

            output, interrupted = self._read_process_output(process, wait.from_now())
            exit_code = process.poll()
            session_id = raw_session_id
            if exit_code is not None:
                with self._lock:
                    self._sessions.pop(raw_session_id, None)
                self._close_process_pipes(process)
                session_id = None

        return ToolOutcome(
            output=self._format_response(
                chunk_id=self._next_chunk(),
                wall_time_seconds=time.monotonic() - started_at,
                exit_code=exit_code,
                session_id=session_id,
                output=output,
                max_output_tokens=max_output_tokens,
                interrupted=interrupted,
            ),
            success=True,
        )

    def _read_process_output(
        self,
        process: subprocess.Popen,
        timeout_seconds: float,
    ) -> Tuple[str, bool]:
        """The output within the wait, and whether a cancel ended the wait.

        The running tool call's cancel token (``current_cancel``), if any,
        ends the wait early, as if the yield time had run out: the process
        keeps running and its output so far is returned. A wait that runs to
        its deadline ends within about 0.1 ms of it (``_select_timeout``).
        """
        if process.stdout is None:
            return "", False
        fd = process.stdout.fileno()
        cancel = current_cancel()
        watched = [fd] if cancel is None else [fd, cancel.fileno()]
        chunks = []
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        eof = False
        interrupted = False

        while True:
            if cancel is not None and cancel.cancelled:
                interrupted = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select(watched, [], [], _select_timeout(remaining))
            if not ready:
                continue  # it ended a little early, on purpose: the deadline is checked above
            if fd not in ready:
                continue  # the cancel: checked above
            try:
                data = os.read(fd, 65_536)
            except BlockingIOError:
                continue
            if not data:
                eof = True
                break
            chunks.append(data)

        while not eof:
            ready, _, _ = select.select([fd], [], [], 0)
            if not ready:
                break
            try:
                data = os.read(fd, 65_536)
            except BlockingIOError:
                break
            if not data:
                eof = True
                break
            chunks.append(data)

        if eof:
            # EOF only means every writer closed stdout: the shell may not have
            # been reaped yet. Wait for it (within the yield time, plus a short
            # grace) so a finished command reports its exit code rather than a
            # session that is already done.
            try:
                process.wait(timeout=max(
                    deadline - time.monotonic(), _EOF_EXIT_GRACE_SECONDS))
            except subprocess.TimeoutExpired:
                pass

        return b"".join(chunks).decode("utf-8", errors="replace"), interrupted

    def _format_response(
        self,
        *,
        chunk_id: str,
        wall_time_seconds: float,
        exit_code: Optional[int],
        session_id: Optional[int],
        output: str,
        max_output_tokens: Optional[int],
        interrupted: bool = False,
    ) -> str:
        rendered_output = _truncate_output(output, max_output_tokens)
        sections = [
            f"Chunk ID: {chunk_id}",
            f"Wall time: {wall_time_seconds:.4f} seconds",
        ]
        if exit_code is not None:
            sections.append(f"Process exited with code {exit_code}")
        if session_id is not None:
            sections.append(f"Process running with session ID {session_id}")
            if interrupted:
                sections.append("Wait interrupted by the user.")
        sections.extend(
            (
                f"Original token count: {_approx_token_count(output)}",
                "Output:",
                rendered_output,
            )
        )
        return "\n".join(sections)

    def _close_process_pipes(self, process: subprocess.Popen) -> None:
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, stream_name, None)
            if stream is None:
                continue
            try:
                stream.close()
            except OSError:
                pass

    def _terminate_process(self, process: subprocess.Popen) -> None:
        if process.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                    process.wait(timeout=1.0)
                except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
                    pass
            except (OSError, ProcessLookupError):
                pass
        self._close_process_pipes(process)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = tuple(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            with session.lock:
                self._terminate_process(session.process)

    def __enter__(self) -> "CommandRuntime":
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        del exc_type, exc, traceback
        self.close()


def _yield_time_description(
    runtime: CommandRuntime,
    default_ms: int,
    timeout_seconds: Optional[float],
) -> str:
    """Describe ``yield_time_ms``: its maximum, default, and the tool's cap."""
    text = (
        f"How long to wait for output, at most {runtime.max_yield_time_ms}. "
        f"Defaults to {default_ms}."
    )
    cap = timeout_seconds  # Tool validates it; describe only a real cap
    if (
        isinstance(cap, (int, float))
        and not isinstance(cap, bool)
        and 0 < cap * 1000 < runtime.max_yield_time_ms
    ):
        text += (
            f" Waits end after {round(cap * 1000)} or sooner; poll a process "
            "that is still running with write_stdin."
        )
    return text


def create_exec_command_tool(
    runtime: CommandRuntime,
    *,
    timeout_seconds: Optional[float] = None,
) -> Tool:
    if not isinstance(runtime, CommandRuntime):
        raise TypeError("runtime must be CommandRuntime")
    return Tool(
        spec=ToolSpec(
            name="exec_command",
            description=(
                "Run a shell command with pipes, returning output or a "
                "session ID for an ongoing process."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "cmd": {
                        "type": "string",
                        "description": "Shell command to execute.",
                    },
                    "workdir": {
                        "type": "string",
                        "description": (
                            "Working directory under the configured root."
                        ),
                    },
                    "yield_time_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "description": _yield_time_description(
                            runtime,
                            runtime.default_exec_yield_time_ms,
                            timeout_seconds,
                        ),
                    },
                    "max_output_tokens": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Approximate returned-output limit. Defaults to "
                            "4000."
                        ),
                    },
                    "login": {
                        "type": "boolean",
                        "description": (
                            "Run the selected shell as a login shell. "
                            "Defaults to true."
                        ),
                    },
                },
                "required": ["cmd"],
                "additionalProperties": False,
            },
        ),
        handler=runtime.exec_command,
        timeout_seconds=timeout_seconds,
    )


def create_write_stdin_tool(
    runtime: CommandRuntime,
    *,
    timeout_seconds: Optional[float] = None,
) -> Tool:
    if not isinstance(runtime, CommandRuntime):
        raise TypeError("runtime must be CommandRuntime")
    return Tool(
        spec=ToolSpec(
            name="write_stdin",
            description=(
                "Write text to an existing command session, or poll it for "
                "recent output."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "integer",
                        "description": "Running command-session identifier.",
                    },
                    "chars": {
                        "type": "string",
                        "description": (
                            "Text to write, or an empty string to poll."
                        ),
                    },
                    "yield_time_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "description": _yield_time_description(
                            runtime,
                            runtime.default_write_yield_time_ms,
                            timeout_seconds,
                        ),
                    },
                    "max_output_tokens": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Approximate returned-output limit. Defaults to "
                            "4000."
                        ),
                    },
                },
                "required": ["session_id"],
                "additionalProperties": False,
            },
        ),
        handler=runtime.write_stdin,
        timeout_seconds=timeout_seconds,
    )


__all__ = [
    "CommandRuntime",
    "create_exec_command_tool",
    "create_write_stdin_tool",
]
