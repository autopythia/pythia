from __future__ import annotations

import difflib
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Dict
from typing import List
from typing import Optional
from typing import Sequence
from typing import Set
from typing import Tuple
from typing import Union

from ..environment import Tool
from ..environment import ToolOutcome
from ..environment import ToolSpec
from ._patch_report import FileView
from ._patch_report import HunkFacts
from ._patch_report import PATCH_ENDING
from ._patch_report import PLAIN_ENDING
from ._patch_report import Placed
from ._patch_report import Problem
from ._patch_report import compose
from ._patch_report import count
from ._patch_report import hunk_failure
from ._patch_report import inline
from ._patch_report import problem
from ._patch_report import quote
from ._patch_report import span
from ._workspace import WorkspacePolicy


@dataclass(frozen=True)
class _Hunk:
    rows: Tuple[Tuple[str, str], ...]
    row_lines: Tuple[int, ...] = ()
    first_line: int = 0
    last_line: int = 0
    end_of_file: bool = False
    end_marker_line: int = 0
    anchor: str = ""
    anchor_line: int = 0
    old_start_hint: Optional[int] = None
    is_unified: bool = False
    unified_old_start: int = 0
    old_no_newline: bool = False
    new_no_newline: bool = False


@dataclass(frozen=True)
class _PatchOperation:
    kind: str
    path: str
    move_to: Optional[str] = None
    content_lines: Tuple[str, ...] = ()
    hunks: Tuple[_Hunk, ...] = ()
    line: int = 0
    move_line: int = 0
    trailing_newline: bool = True


@dataclass(frozen=True)
class _ResolvedOperation:
    kind: str
    path: str
    source: Path
    move_to: Optional[str] = None
    destination: Optional[Path] = None
    content_lines: Tuple[str, ...] = ()
    hunks: Tuple[_Hunk, ...] = ()
    line: int = 0
    move_line: int = 0
    trailing_newline: bool = True


@dataclass(frozen=True)
class _OriginalFile:
    exists: bool
    content: bytes = b""
    mode: Optional[int] = None


_FILE_DIRECTIVES = (
    "*** Add File: ",
    "*** Delete File: ",
    "*** Update File: ",
)

_UNIFIED_HUNK_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?:.*)$"
)

_UNIFIED_BOUNDARY_PREFIXES = (
    "@@",
    "diff ",
    "--- ",
    "+++ ",
    "index ",
    "new file ",
    "deleted file ",
    "old mode ",
    "new mode ",
    "similarity ",
    "dissimilarity ",
    "rename ",
    "copy ",
    "Binary ",
    "GIT ",
    "Only in ",
)


def _split_lines(text: str) -> Tuple[List[str], str, bool]:
    """Split text strictly on LF or CRLF, preserving form feeds and Unicode
    line separators, and returning ``(lines, newline, had_trailing_newline)``."""
    if not text:
        return [], "\n", False
    has_trailing_nl = text.endswith("\n")
    body = text[:-1] if has_trailing_nl else text
    raw_lines = body.split("\n")
    term_count = len(raw_lines) if has_trailing_nl else len(raw_lines) - 1
    crlf_count = sum(1 for i in range(term_count) if raw_lines[i].endswith("\r"))
    newline = "\r\n" if term_count > 0 and crlf_count * 2 >= term_count else "\n"
    lines = [
        raw_lines[i][:-1] if i < term_count and raw_lines[i].endswith("\r") else raw_lines[i]
        for i in range(len(raw_lines))
    ]
    return lines, newline, has_trailing_nl


def _is_file_directive(line: str) -> bool:
    return line.startswith(_FILE_DIRECTIVES)


def _parse_error(
    line_no: int,
    detail: str,
    *,
    quoted: Optional[str] = None,
) -> ValueError:
    head = f"patch line {line_no}: {detail}" if line_no > 0 else detail
    if quoted is None:
        return ValueError(head)
    label = f"patch line {line_no}"
    return ValueError(f"{head}\n{quote(label, quoted, len(label))}")


def _after_end_patch_error(lines: Sequence[str], end_index: int) -> ValueError:
    next_index = end_index + 1
    while next_index < len(lines) and lines[next_index] == "":
        next_index += 1
    next_line = next_index + 1
    if next_index >= len(lines):
        return _parse_error(end_index + 1, "'*** End Patch' must be the last line.")
    text = lines[next_index]
    if text.strip().startswith("```"):
        return _parse_error(
            next_line,
            "unexpected code fence after '*** End Patch', which must be the last line.",
        )
    return _parse_error(
        next_line,
        "unexpected line after '*** End Patch', which must be the last line (shown between backticks):",
        quoted=text,
    )


def _missing_plus_error(
    lines: Sequence[str],
    start_index: int,
    end_index: int,
    path: str,
    first_bad_index: int,
) -> ValueError:
    total = 0
    bad: List[int] = []
    last_body_line = first_bad_index + 1
    pos = start_index
    while pos < end_index and not _is_file_directive(lines[pos]):
        row = lines[pos]
        if row.strip() == "*** End Patch":
            break
        if row.startswith("@@"):
            pos += 1
            continue
        total += 1
        last_body_line = pos + 1
        if not row.startswith("+"):
            bad.append(pos + 1)
        pos += 1
    first_line = bad[0]
    first_text = lines[first_line - 1]
    section = span(start_index + 1, last_body_line)
    if len(bad) == total and total > 1:
        scope = f"none of these {total} lines do"
    elif len(bad) == 1:
        scope = "this line is empty" if first_text == "" else "this line doesn't"
    elif bad[-1] - bad[0] == len(bad) - 1:
        scope = f"{span(bad[0], bad[-1])} ({len(bad)} lines) don't"
    else:
        scope = f"{len(bad)} lines (starting at patch line {first_line}) don't"
    which = "The line" if len(bad) == 1 else "The first"
    label = f"patch line {first_line}"
    return ValueError(
        f"patch line {first_line}, in *** Add File: {path} ({section}): "
        f"every line of a new file starts with `+` (an empty line is a lone `+`), "
        f"and {scope}. {which}, shown between backticks:\n"
        f"{quote(label, first_text, len(label))}"
    )


def _parse_hunks(
    lines: Sequence[Tuple[int, str]],
    path: str,
    *,
    all_lines: Sequence[str] = (),
) -> Tuple[_Hunk, ...]:
    hunks: List[_Hunk] = []
    prev_had_changes = True
    prev_first = 0
    prev_last = 0
    index = 0
    while index < len(lines):
        while index < len(lines) and not lines[index][1]:
            index += 1
        if index >= len(lines):
            break
        header_line, header = lines[index]
        if header.strip() == "*** End Patch":
            raise _after_end_patch_error(all_lines, header_line - 1)
        anchor = ""
        anchor_line = 0
        old_start_hint: Optional[int] = None
        if header.startswith("@@"):
            unified_match = _UNIFIED_HUNK_RE.match(header)
            if unified_match is not None:
                old_start_hint = max(0, int(unified_match.group("old_start")) - 1)
            elif header != "@@":
                rest = header[3:] if header.startswith("@@ ") else header[2:]
                if rest.strip():
                    anchor = rest.strip()
                    anchor_line = header_line
            index += 1
        elif not hunks and (header == "*** End of File" or header[0] in {" ", "+", "-"}):
            pass
        else:
            raise _parse_error(
                header_line,
                f"in *** Update File: {path}, this line comes before any `@@` header "
                "(shown between backticks):",
                quoted=header,
            )
        hunk_num = len(hunks) + 1

        rows = []
        row_lines = []
        end_of_file = False
        end_marker_line = 0
        last_line = header_line
        while index < len(lines) and not lines[index][1].startswith("@@"):
            line_no, row = lines[index]
            if row == "*** End of File":
                end_of_file = True
                end_marker_line = line_no
                last_line = line_no
                index += 1
                continue
            if row == "":
                rows.append((" ", ""))
                row_lines.append(line_no)
                last_line = line_no
                index += 1
                continue
            prefix = row[0]
            if prefix not in {" ", "+", "-"}:
                if row.strip() == "*** End Patch":
                    raise _after_end_patch_error(all_lines, line_no - 1)
                raise _parse_error(
                    line_no,
                    f"in hunk {hunk_num} of {path}, every hunk line must start with "
                    "` `, `+`, or `-` (an unchanged line starts with a space). "
                    "Shown between backticks:",
                    quoted=row,
                )
            rows.append((prefix, row[1:]))
            row_lines.append(line_no)
            last_line = line_no
            index += 1

        if not rows and not end_of_file:
            detail = (
                f"the `@@` in *** Update File: {path} starts an empty hunk with no "
                "lines after it."
            )
            if hunks and not prev_had_changes:
                detail += (
                    f" Hunk {hunk_num - 1} ({span(prev_first, prev_last)}) has no "
                    "`+` or `-` lines either, so it changes nothing; were the lines "
                    "to add left out?"
                )
            raise _parse_error(header_line, detail)
        prev_had_changes = any(prefix in {"+", "-"} for prefix, _ in rows)
        prev_first = header_line
        prev_last = last_line
        hunks.append(
            _Hunk(
                rows=tuple(rows),
                row_lines=tuple(row_lines),
                first_line=header_line,
                last_line=last_line,
                end_of_file=end_of_file,
                end_marker_line=end_marker_line,
                anchor=anchor,
                anchor_line=anchor_line,
                old_start_hint=old_start_hint,
            )
        )
    return tuple(hunks)


def _parse_v4a_patch(patch_text: str) -> Tuple[_PatchOperation, ...]:
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise ValueError("apply_patch requires non-empty patch text")
    lines, _, _ = _split_lines(patch_text)
    if not lines or lines[0].strip() != "*** Begin Patch":
        raise ValueError("apply_patch input must start with *** Begin Patch")
    last_nonblank = len(lines) - 1
    while last_nonblank >= 1 and lines[last_nonblank] == "":
        last_nonblank -= 1
    if last_nonblank >= 1 and lines[last_nonblank].rstrip() == "*** End Patch":
        end = last_nonblank
    else:
        end = len(lines)

    operations: List[_PatchOperation] = []
    index = 1
    while index < end:
        line = lines[index]
        line_no = index + 1
        if not line:
            index += 1
            continue
        if line.strip() == "*** End Patch":
            raise _after_end_patch_error(lines, index)

        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: ") :].strip()
            index += 1
            body_start = index
            content_lines = []
            while index < end and not _is_file_directive(lines[index]):
                row = lines[index]
                if row.strip() == "*** End Patch":
                    raise _after_end_patch_error(lines, index)
                if row.startswith("@@"):
                    index += 1
                    continue
                if not row.startswith("+"):
                    raise _missing_plus_error(lines, body_start, end, path, index)
                content_lines.append(row[1:])
                index += 1
            if not content_lines:
                raise _parse_error(line_no, f"*** Add File: {path} has no content lines.")
            operations.append(
                _PatchOperation(
                    kind="add",
                    path=path,
                    content_lines=tuple(content_lines),
                    line=line_no,
                )
            )
            continue

        if line.startswith("*** Delete File: "):
            path = line[len("*** Delete File: ") :].strip()
            operations.append(_PatchOperation(kind="delete", path=path, line=line_no))
            index += 1
            continue

        if line.startswith("*** Update File: "):
            path = line[len("*** Update File: ") :].strip()
            index += 1
            move_to = None
            move_line = 0
            if (
                index < end
                and lines[index].startswith("*** Move to: ")
            ):
                move_to = lines[index][len("*** Move to: ") :].strip()
                move_line = index + 1
                index += 1

            hunk_lines: List[Tuple[int, str]] = []
            while index < end and not _is_file_directive(lines[index]):
                hunk_lines.append((index + 1, lines[index]))
                index += 1
            hunks = _parse_hunks(hunk_lines, path, all_lines=lines) if hunk_lines else ()
            if not hunks and move_to is None:
                raise _parse_error(line_no, f"*** Update File: {path} has no hunks.")
            operations.append(
                _PatchOperation(
                    kind="update",
                    path=path,
                    move_to=move_to,
                    hunks=hunks,
                    line=line_no,
                    move_line=move_line,
                )
            )
            continue

        hint = ""
        if line.lstrip().startswith("*** "):
            hint = " Remove the leading indentation before the directive."
        elif operations and operations[-1].kind == "delete":
            hint = " '*** Delete File' takes no body lines."
        raise _parse_error(
            line_no,
            f"unsupported patch directive (shown between backticks).{hint}",
            quoted=line,
        )

    if not operations:
        raise ValueError("apply_patch contains no file operations")
    return tuple(operations)


def _parse_unified_path(header_value: str, line_no: int = 0) -> str:
    value = header_value.split("\t", 1)[0].strip()
    if not value:
        raise _parse_error(line_no, "unified diff file path must not be empty.")
    if value.startswith('"'):
        raise _parse_error(
            line_no,
            f"quoted unified diff path {inline(value)} is not supported; use V4A (*** Begin Patch) for paths with special characters.",
        )
    if value == "/dev/null":
        return value
    for prefix in ("a/", "b/"):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def _parse_unified_metadata_path(header_value: str, line_no: int = 0) -> str:
    value = header_value.strip()
    if not value:
        raise _parse_error(line_no, "unified diff rename path must not be empty.")
    if value.startswith('"'):
        raise _parse_error(
            line_no,
            f"quoted unified diff path {inline(value)} is not supported; use V4A (*** Begin Patch) for paths with special characters.",
        )
    return value


def _unified_count_error(
    path: str,
    hunk_num: int,
    header_line: int,
    header: str,
    old_seen: int,
    old_count: int,
    new_seen: int,
    new_count: int,
) -> ValueError:
    parts = []
    if old_seen != old_count:
        parts.append(f"{count(old_seen, 'line')} on the old side (header says {old_count})")
    if new_seen != new_count:
        parts.append(f"{count(new_seen, 'line')} on the new side (header says {new_count})")
    detail = " and ".join(parts) if parts else "wrong line counts"
    return ValueError(
        f"hunk {hunk_num} of {path} (patch line {header_line}, {inline(header)}) "
        f"has {detail}. Fix the counts, or use the V4A form (*** Begin Patch), which needs none."
    )


def _count_remaining_unified_rows(
    lines: Sequence[str],
    start_index: int,
    old_seen: int,
    new_seen: int,
) -> Tuple[int, int]:
    peek = start_index
    total_old, total_new = old_seen, new_seen
    while peek < len(lines):
        prow = lines[peek]
        if prow == "\\ No newline at end of file":
            peek += 1
            continue
        if prow == "" or prow == "-- " or prow.startswith(_UNIFIED_BOUNDARY_PREFIXES):
            break
        if prow[0] == " ":
            total_old += 1
            total_new += 1
        elif prow[0] == "-":
            total_old += 1
        elif prow[0] == "+":
            total_new += 1
        else:
            break
        peek += 1
    return total_old, total_new


def _parse_git_diff_paths(header: str, line_no: int) -> Tuple[str, str]:
    rest = header[len("diff --git ") :].strip()
    if rest.startswith('"'):
        raise _parse_error(
            line_no,
            f"quoted unified diff path {inline(rest)} is not supported; use V4A (*** Begin Patch) for paths with special characters.",
        )
    if len(rest) >= 5 and len(rest) % 2 == 1 and rest.startswith("a/"):
        half = (len(rest) - 1) // 2
        if rest[half : half + 3] == " b/" and rest[2:half] == rest[half + 3 :]:
            same = rest[2:half]
            return same, same
    parts = rest.split(" ")
    if len(parts) == 2 and parts[0].startswith("a/") and parts[1].startswith("b/"):
        return parts[0][2:], parts[1][2:]
    raise _parse_error(
        line_no,
        "could not parse paths from git diff header (shown between backticks):",
        quoted=header,
    )


def _parse_unified_hunk(
    lines: List[str],
    index: int,
    path: str,
    hunk_num: int = 1,
) -> Tuple[_Hunk, int]:
    header_line = index + 1
    header = lines[index]
    match = _UNIFIED_HUNK_RE.match(header)
    if match is None:
        raise _parse_error(
            header_line,
            f"invalid unified diff hunk header for {path} (shown between backticks):",
            quoted=header,
        )
    old_start = int(match.group("old_start"))
    old_count = int(match.group("old_count") or "1")
    new_count = int(match.group("new_count") or "1")
    index += 1

    old_seen = 0
    new_seen = 0
    rows = []
    row_lines = []
    last_line = header_line
    last_prefix: Optional[str] = None
    old_no_newline = False
    new_no_newline = False

    def _mark_no_newline() -> None:
        nonlocal old_no_newline, new_no_newline
        if last_prefix == "-":
            old_no_newline = True
        elif last_prefix == "+":
            new_no_newline = True
        elif last_prefix == " ":
            old_no_newline = True
            new_no_newline = True

    while old_seen < old_count or new_seen < new_count:
        if index >= len(lines):
            raise _unified_count_error(
                path, hunk_num, header_line, header, old_seen, old_count, new_seen, new_count,
            )
        row = lines[index]
        if row == "\\ No newline at end of file":
            _mark_no_newline()
            index += 1
            continue
        if row.startswith("@@"):
            raise _unified_count_error(
                path, hunk_num, header_line, header, old_seen, old_count, new_seen, new_count,
            )
        if row == "":
            prefix, text = " ", ""
        else:
            prefix, text = row[0], row[1:]
        if prefix == " ":
            old_seen += 1
            new_seen += 1
        elif prefix == "-":
            old_seen += 1
        elif prefix == "+":
            new_seen += 1
        else:
            raise _parse_error(
                index + 1,
                f"in hunk {hunk_num} of {path}, every hunk line must start with "
                "` `, `+`, or `-` (shown between backticks):",
                quoted=row,
            )
        if old_seen > old_count or new_seen > new_count:
            total_old, total_new = _count_remaining_unified_rows(
                lines, index + 1, old_seen, new_seen
            )
            raise _unified_count_error(
                path, hunk_num, header_line, header, total_old, old_count, total_new, new_count,
            )
        rows.append((prefix, text))
        row_lines.append(index + 1)
        last_line = index + 1
        last_prefix = prefix
        index += 1

    while (
        index < len(lines)
        and lines[index] == "\\ No newline at end of file"
    ):
        _mark_no_newline()
        index += 1
    if index < len(lines):
        nxt = lines[index]
        if (
            nxt != ""
            and nxt != "-- "
            and not nxt.startswith(_UNIFIED_BOUNDARY_PREFIXES)
            and nxt[0] in {" ", "+", "-"}
        ):
            total_old, total_new = _count_remaining_unified_rows(
                lines, index, old_seen, new_seen
            )
            raise _unified_count_error(
                path, hunk_num, header_line, header, total_old, old_count, total_new, new_count,
            )
    if not rows and old_count == 0 and new_count == 0:
        raise _parse_error(header_line, f"empty unified diff hunk for {path}.")
    return (
        _Hunk(
            rows=tuple(rows),
            row_lines=tuple(row_lines),
            first_line=header_line,
            last_line=last_line,
            old_start_hint=max(0, old_start - 1),
            is_unified=True,
            unified_old_start=old_start,
            old_no_newline=old_no_newline,
            new_no_newline=new_no_newline,
        ),
        index,
    )


def _no_unified_operations_error(lines: Sequence[str]) -> ValueError:
    for idx, line in enumerate(lines, 1):
        if line.strip() == "*** Begin Patch":
            return _parse_error(
                idx,
                "'*** Begin Patch' must be the first line (remove any text or code fence before it).",
            )
    for idx, line in enumerate(lines, 1):
        if _is_file_directive(line.lstrip()):
            return _parse_error(
                idx,
                f"the patch starts with {inline(line.strip())}; a V4A patch must start with '*** Begin Patch'.",
            )
    if len(lines) == 1 and "\\n" in lines[0]:
        return ValueError(
            "the patch is a single line containing literal `\\n`; use actual newlines instead."
        )
    return ValueError("apply_patch contains no unified diff file operations")


def _parse_unified_patch(patch_text: str) -> Tuple[_PatchOperation, ...]:
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise ValueError("apply_patch requires non-empty patch text")
    lines, _, _ = _split_lines(patch_text)
    if any(
        line.startswith("GIT binary patch")
        or line.startswith("Binary files ")
        for line in lines
    ):
        raise ValueError("apply_patch does not support binary diffs")

    operations = []
    index = 0
    in_git_block = False
    while index < len(lines):
        if lines[index].startswith("diff --git "):
            block_end = index + 1
            while (
                block_end < len(lines)
                and not lines[block_end].startswith("diff --git ")
            ):
                block_end += 1
            has_file_headers = any(
                lines[position].startswith("--- ")
                and position + 1 < block_end
                and lines[position + 1].startswith("+++ ")
                for position in range(index + 1, block_end)
            )
            for pos in range(index + 1, block_end):
                if lines[pos].startswith(("copy from ", "copy to ")):
                    raise _parse_error(
                        pos + 1,
                        "git copy diffs are not supported; use *** Add File in V4A instead.",
                    )
            if not has_file_headers:
                rename_from = None
                rename_to = None
                rename_from_line = 0
                rename_to_line = 0
                new_file_line = 0
                deleted_file_line = 0
                mode_change_line = 0
                for pos in range(index + 1, block_end):
                    metadata_line = lines[pos]
                    if metadata_line.startswith("rename from "):
                        rename_from = _parse_unified_metadata_path(
                            metadata_line[len("rename from ") :],
                            pos + 1,
                        )
                        rename_from_line = pos + 1
                    elif metadata_line.startswith("rename to "):
                        rename_to = _parse_unified_metadata_path(
                            metadata_line[len("rename to ") :],
                            pos + 1,
                        )
                        rename_to_line = pos + 1
                    elif metadata_line.startswith("new file mode "):
                        new_file_line = pos + 1
                    elif metadata_line.startswith("deleted file mode "):
                        deleted_file_line = pos + 1
                    elif metadata_line.startswith(("old mode ", "new mode ")):
                        mode_change_line = mode_change_line or (pos + 1)
                if rename_from is not None or rename_to is not None:
                    if rename_from is None or rename_to is None:
                        raise _parse_error(
                            index + 1,
                            "unified diff rename requires both rename from and rename to.",
                        )
                    operations.append(
                        _PatchOperation(
                            kind="update",
                            path=rename_from,
                            move_to=rename_to,
                            line=rename_from_line,
                            move_line=rename_to_line,
                        )
                    )
                elif new_file_line:
                    _, dest_path = _parse_git_diff_paths(lines[index], index + 1)
                    operations.append(
                        _PatchOperation(
                            kind="add",
                            path=dest_path,
                            content_lines=(),
                            line=index + 1,
                            trailing_newline=False,
                        )
                    )
                elif deleted_file_line:
                    src_path, _ = _parse_git_diff_paths(lines[index], index + 1)
                    operations.append(
                        _PatchOperation(
                            kind="delete",
                            path=src_path,
                            line=index + 1,
                        )
                    )
                elif mode_change_line:
                    raise _parse_error(
                        mode_change_line,
                        "file mode-only diffs are not supported by apply_patch.",
                    )
                else:
                    orphan_line = next(
                        (pos + 1 for pos in range(index + 1, block_end) if lines[pos].startswith("--- ")),
                        0,
                    )
                    if orphan_line:
                        raise _parse_error(
                            orphan_line,
                            "found '--- ' header without a following '+++ ' header (shown between backticks):",
                            quoted=lines[orphan_line - 1],
                        )
                    raise _parse_error(
                        index + 1,
                        "git diff block has no file headers or supported file operation (shown between backticks):",
                        quoted=lines[index],
                    )
                index = block_end
                in_git_block = False
                continue
            in_git_block = True
            index += 1
            continue

        if not lines[index].startswith("--- "):
            index += 1
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise _parse_error(
                index + 1,
                "found '--- ' header without a following '+++ ' header (shown between backticks):",
                quoted=lines[index],
            )

        source_line = index + 1
        destination_line = index + 2
        source_path = _parse_unified_path(lines[index][4:], source_line)
        destination_path = _parse_unified_path(lines[index + 1][4:], destination_line)
        display_path = (
            destination_path
            if destination_path != "/dev/null"
            else source_path
        )
        index += 2
        hunks = []

        while index < len(lines):
            if lines[index].startswith("diff --git "):
                break
            if lines[index].startswith("--- "):
                break
            if lines[index].startswith("@@"):
                hunk, index = _parse_unified_hunk(
                    lines,
                    index,
                    display_path,
                    hunk_num=len(hunks) + 1,
                )
                hunks.append(hunk)
                continue
            index += 1

        git_file = in_git_block
        in_git_block = False

        if source_path == "/dev/null":
            content_lines = tuple(
                text
                for hunk in hunks
                for prefix, text in hunk.rows
                if prefix in {" ", "+"}
            )
            trailing_newline = not (hunks and hunks[-1].new_no_newline)
            operations.append(
                _PatchOperation(
                    kind="add",
                    path=destination_path,
                    content_lines=content_lines,
                    line=destination_line,
                    trailing_newline=trailing_newline,
                )
            )
            continue

        if destination_path == "/dev/null":
            operations.append(
                _PatchOperation(
                    kind="delete",
                    path=source_path,
                    line=source_line,
                )
            )
            continue

        if git_file:
            target_path = source_path
            target_line = source_line
            move_to = destination_path if destination_path != source_path else None
        else:
            # Plain `diff -u old new` edits the `+++` path in place (like GNU patch / git apply).
            target_path = destination_path
            target_line = destination_line
            move_to = None
        if not hunks and move_to is None:
            raise _parse_error(
                target_line,
                f"unified diff update has no hunks: {target_path}.",
            )
        operations.append(
            _PatchOperation(
                kind="update",
                path=target_path,
                move_to=move_to,
                hunks=tuple(hunks),
                line=target_line,
                move_line=destination_line if move_to is not None else 0,
            )
        )

    if not operations:
        raise _no_unified_operations_error(lines)
    return tuple(operations)


def _parse_patch(patch_text: str) -> Tuple[_PatchOperation, ...]:
    lines, _, _ = _split_lines(patch_text)
    first_line = lines[0].strip() if lines else ""
    if first_line == "*** Begin Patch":
        return _parse_v4a_patch(patch_text)
    return _parse_unified_patch(patch_text)


def _resolve_workspace_path(
    root: Path,
    raw_path: str,
    *,
    enable_workspace: bool,
    line_no: int = 0,
) -> Path:
    prefix = f"patch line {line_no}: " if line_no > 0 else ""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{prefix}apply_patch path must not be empty")
    if "\x00" in raw_path:
        raise ValueError(f"{prefix}the path contains a NUL character.")
    if raw_path.endswith("/") or (os.sep != "/" and raw_path.endswith(os.sep)):
        raise ValueError(
            f"{prefix}apply_patch path cannot end with '/': {raw_path} (apply_patch edits files, not directories)"
        )
    path = Path(raw_path)
    escape_note = (
        f" (outside {root}; apply_patch only edits files under the workspace, "
        "and relative paths start there)"
    )
    if enable_workspace and ".." in path.parts:
        raise ValueError(f"{prefix}apply_patch path escapes workspace: {raw_path}{escape_note}")

    candidate = path if path.is_absolute() else root.joinpath(path)
    resolved = candidate.resolve(strict=False)
    if enable_workspace and resolved != root and root not in resolved.parents:
        raise ValueError(f"{prefix}apply_patch path escapes workspace: {raw_path}{escape_note}")
    if candidate.name in ("", ".", ".."):
        return resolved
    return candidate.parent.resolve(strict=False) / candidate.name


def _resolve_operations(
    root: Path,
    operations: Tuple[_PatchOperation, ...],
    *,
    enable_workspace: bool,
) -> Tuple[_ResolvedOperation, ...]:
    resolved = []
    for operation in operations:
        source = _resolve_workspace_path(
            root,
            operation.path,
            enable_workspace=enable_workspace,
            line_no=operation.line,
        )
        destination = None
        if operation.move_to is not None:
            destination = _resolve_workspace_path(
                root,
                operation.move_to,
                enable_workspace=enable_workspace,
                line_no=operation.move_line or operation.line,
            )
        resolved.append(
            _ResolvedOperation(
                kind=operation.kind,
                path=operation.path,
                source=source,
                move_to=operation.move_to,
                destination=destination,
                content_lines=operation.content_lines,
                hunks=operation.hunks,
                line=operation.line,
                move_line=operation.move_line,
                trailing_newline=operation.trailing_newline,
            )
        )
    return tuple(resolved)


def _apply_hunks(
    raw: str,
    hunks: Tuple[_Hunk, ...],
    path: str,
) -> Tuple[Optional[str], List[Problem]]:
    original_lines, newline, had_trailing_newline = _split_lines(raw)
    current_lines = list(original_lines)
    orig_view = FileView(original_lines)
    placed: List[Placed] = []
    problems: List[Problem] = []
    cur_cursor = 0
    orig_cursor = 0
    total_hunks = len(hunks)

    for hunk_index, hunk in enumerate(hunks, 1):
        old_block = [
            text
            for prefix, text in hunk.rows
            if prefix in {" ", "-"}
        ]
        new_block = [
            text
            for prefix, text in hunk.rows
            if prefix in {" ", "+"}
        ]
        row_lines = hunk.row_lines or tuple(range(1, len(hunk.rows) + 1))
        expected = tuple(
            (line_no, text)
            for (prefix, text), line_no in zip(hunk.rows, row_lines)
            if prefix in {" ", "-"}
        )
        facts = HunkFacts(
            path=path,
            number=hunk_index,
            count=total_hunks,
            first_line=hunk.first_line or (row_lines[0] if row_lines else 1),
            last_line=hunk.last_line or (row_lines[-1] if row_lines else 1),
            expected=expected,
            written=tuple(new_block),
            added=tuple(text for prefix, text in hunk.rows if prefix == "+"),
            changes=any(prefix in {"+", "-"} for prefix, _ in hunk.rows),
            anchor=hunk.anchor,
            anchor_line=hunk.anchor_line,
            end_marker="*** End of File" if hunk.end_of_file else "",
            end_marker_line=hunk.end_marker_line,
        )

        anchor_orig: Optional[int] = None
        if hunk.anchor:
            anchor_orig = orig_view.find_line(hunk.anchor, orig_cursor)
            if anchor_orig is None:
                problems.append(
                    hunk_failure(
                        orig_view,
                        facts,
                        placed,
                        orig_cursor,
                        anchor_index=None,
                        hint=hunk.old_start_hint,
                    )
                )
                continue
            search_orig = anchor_orig + 1 if not old_block else anchor_orig
        else:
            search_orig = orig_cursor

        orig_start: Optional[int]
        if not old_block:
            if hunk.is_unified:
                target_orig = hunk.unified_old_start
                if target_orig < orig_cursor or target_orig > len(original_lines):
                    problems.append(
                        Problem(
                            lines=(
                                f"{facts.lead()}: its header places this insertion at line "
                                f"{target_orig}, outside the remaining range "
                                f"({orig_cursor}–{len(original_lines)}).",
                            ),
                            summary=f"Also {facts.lead()}.",
                            path=path,
                            hunk=hunk_index,
                            first_line=facts.first_line,
                            last_line=facts.last_line,
                        )
                    )
                    continue
                orig_start = target_orig
            elif hunk.end_of_file:
                orig_start = len(original_lines)
            elif anchor_orig is not None:
                orig_start = search_orig
            elif not original_lines:
                orig_start = orig_cursor
            else:
                problems.append(
                    Problem(
                        lines=(
                            f"{facts.lead()}: this hunk has only `+` lines and no context "
                            "lines to show where in the file to insert them. Include "
                            "unchanged context lines around the insertion, or add "
                            "'*** End of File' to append.",
                        ),
                        summary=f"Also {facts.lead()}.",
                        path=path,
                        hunk=hunk_index,
                        first_line=facts.first_line,
                        last_line=facts.last_line,
                    )
                )
                continue
        else:
            orig_matches = orig_view.find_all(
                old_block,
                start=search_orig,
                at_end=hunk.end_of_file,
            )
            if not orig_matches:
                problems.append(
                    hunk_failure(
                        orig_view,
                        facts,
                        placed,
                        orig_cursor,
                        anchor_index=anchor_orig,
                        hint=hunk.old_start_hint,
                    )
                )
                continue
            if len(orig_matches) == 1 or hunk.old_start_hint is None:
                orig_start = orig_matches[0]
            else:
                hint = hunk.old_start_hint
                orig_start = min(orig_matches, key=lambda pos: (abs(pos - hint), pos))

        start = cur_cursor + (orig_start - orig_cursor)
        orig_end = orig_start + len(old_block)
        placed.append(Placed(hunk_index, orig_start, len(old_block)))
        end = start + len(old_block)
        current_lines = [
            *current_lines[:start],
            *new_block,
            *current_lines[end:],
        ]
        orig_cursor = orig_end
        cur_cursor = start + len(new_block)
        if hunk.is_unified and orig_end == len(original_lines):
            if hunk.new_no_newline:
                had_trailing_newline = False
            elif hunk.old_no_newline or (not original_lines and new_block):
                had_trailing_newline = True

    if problems:
        return None, problems
    rendered = newline.join(current_lines)
    if had_trailing_newline and current_lines:
        rendered = f"{rendered}{newline}"
    return rendered, []


def _relative_display(path: Path, root: Path) -> str:
    for base in (root, root.resolve(strict=False)):
        try:
            return str(path.relative_to(base))
        except ValueError:
            continue
    return str(path)


def _os_error(action: str, display_path: str, exc: OSError) -> ValueError:
    detail = exc.strerror or str(exc)
    return ValueError(f"{action} {display_path} failed: {detail}.")


def _missing_file_error(path: Path, display_path: str) -> ValueError:
    suggestion = ""
    try:
        parent = path.parent
        if parent.is_dir():
            names = [entry.name for entry in parent.iterdir()]
            matches = difflib.get_close_matches(path.name, names, n=1, cutoff=0.6)
            if matches:
                suggested = str(Path(display_path).with_name(matches[0]))
                suggestion = f" Did you mean {suggested}?"
    except OSError:
        pass
    return ValueError(
        f"cannot access missing file: {display_path}.{suggestion} "
        "To create a file, use *** Add File."
    )


def _lstat_regular(path: Path, display_path: str) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise _missing_file_error(path, display_path) from None
    except OSError as exc:
        raise _os_error("accessing", display_path, exc) from None
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        raise ValueError(f"apply_patch does not modify symlink files: {display_path}")
    if stat.S_ISDIR(mode):
        raise ValueError(f"cannot modify directory with apply_patch: {display_path}")
    if not stat.S_ISREG(mode):
        raise ValueError(
            f"apply_patch only edits regular files (not special files like FIFOs or sockets): {display_path}"
        )
    return st


def _decode_utf8_bytes(raw: bytes, display_path: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        line_no = raw[: exc.start].count(b"\n") + 1
        col = exc.start - raw.rfind(b"\n", 0, exc.start)
        byte = raw[exc.start]
        raise ValueError(
            f"{display_path} isn't UTF-8 text (byte 0x{byte:02x} at line {line_no}, "
            f"column {col}); apply_patch edits UTF-8 text only."
        ) from None


def _check_deletable_file(
    path: Path,
    staged: Dict[Path, Optional[bytes]],
    display_path: str,
) -> None:
    if path in staged:
        if staged[path] is None:
            raise ValueError(f"cannot access deleted file: {display_path}")
        return
    _lstat_regular(path, display_path)


def _read_virtual_bytes(
    path: Path,
    staged: Dict[Path, Optional[bytes]],
    display_path: str,
    staged_modes: Optional[Dict[Path, Optional[int]]] = None,
) -> Tuple[bytes, Optional[int]]:
    if path in staged:
        content = staged[path]
        if content is None:
            raise ValueError(f"cannot access deleted file: {display_path}")
        mode = staged_modes.get(path) if staged_modes is not None else None
        return content, mode
    st = _lstat_regular(path, display_path)
    try:
        return path.read_bytes(), st.st_mode & 0o7777
    except OSError as exc:
        raise _os_error("reading", display_path, exc) from None


def _read_virtual_text(
    path: Path,
    staged: Dict[Path, Optional[bytes]],
    display_path: str,
    staged_modes: Optional[Dict[Path, Optional[int]]] = None,
) -> Tuple[str, Optional[int]]:
    raw, mode = _read_virtual_bytes(path, staged, display_path, staged_modes)
    return _decode_utf8_bytes(raw, display_path), mode


def _stage_operations(
    operations: Tuple[_ResolvedOperation, ...],
) -> Tuple[Dict[Path, Optional[bytes]], Tuple[str, ...], Dict[Path, str], Dict[Path, Optional[int]]]:
    staged: Dict[Path, Optional[bytes]] = {}
    staged_modes: Dict[Path, Optional[int]] = {}
    changes = []
    display_paths: Dict[Path, str] = {}
    problems: List[Problem] = []
    failed_paths: Set[Path] = set()

    for operation in operations:
        source = operation.source
        display_paths.setdefault(source, operation.path)
        if operation.destination is not None and operation.move_to is not None:
            display_paths.setdefault(operation.destination, operation.move_to)
        if source in failed_paths or (
            operation.destination is not None and operation.destination in failed_paths
        ):
            continue

        if operation.kind == "add":
            if source in staged:
                if staged[source] is not None:
                    problems.append(problem(f"cannot add existing file: {operation.path}"))
                    failed_paths.add(source)
                    continue
            else:
                try:
                    st = os.lstat(source)
                except FileNotFoundError:
                    st = None
                except OSError:
                    st = None
                if st is not None:
                    if stat.S_ISDIR(st.st_mode):
                        problems.append(problem(f"cannot add {operation.path}: it is an existing directory"))
                    else:
                        problems.append(problem(f"cannot add existing file: {operation.path}"))
                    failed_paths.add(source)
                    continue
            body = "\n".join(operation.content_lines)
            if operation.content_lines and operation.trailing_newline:
                body = f"{body}\n"
            staged[source] = body.encode("utf-8")
            staged_modes[source] = None
            changes.append(f"A {operation.path}")
            continue

        if operation.kind == "delete":
            try:
                _check_deletable_file(source, staged, operation.path)
            except ValueError as exc:
                problems.append(problem(str(exc)))
                failed_paths.add(source)
                continue
            staged[source] = None
            staged_modes[source] = None
            changes.append(f"D {operation.path}")
            continue

        if operation.kind == "update":
            if not operation.hunks and operation.destination is not None:
                try:
                    rendered_bytes, source_mode = _read_virtual_bytes(
                        source, staged, operation.path, staged_modes
                    )
                except ValueError as exc:
                    problems.append(problem(str(exc)))
                    failed_paths.add(source)
                    continue
            else:
                try:
                    raw, source_mode = _read_virtual_text(
                        source, staged, operation.path, staged_modes
                    )
                except ValueError as exc:
                    problems.append(problem(str(exc)))
                    failed_paths.add(source)
                    continue
                rendered, hunk_problems = _apply_hunks(raw, operation.hunks, operation.path)
                if hunk_problems:
                    problems.extend(hunk_problems)
                    failed_paths.add(source)
                    continue
                assert rendered is not None
                rendered_bytes = rendered.encode("utf-8")
            if operation.destination is None:
                staged[source] = rendered_bytes
                staged_modes[source] = source_mode
                changes.append(f"M {operation.path}")
                continue

            destination = operation.destination
            assert operation.move_to is not None
            if destination != source:
                dest_kind = "file"
                if destination in staged:
                    destination_exists = staged[destination] is not None
                else:
                    try:
                        dst_st = os.lstat(destination)
                    except FileNotFoundError:
                        destination_exists = False
                    except OSError:
                        destination_exists = False
                    else:
                        destination_exists = True
                        if stat.S_ISDIR(dst_st.st_mode):
                            dest_kind = "directory"
                if destination_exists:
                    problems.append(
                        problem(f"cannot move to existing {dest_kind}: {operation.move_to}")
                    )
                    failed_paths.add(source)
                    failed_paths.add(destination)
                    continue
                staged[destination] = rendered_bytes
                staged_modes[destination] = source_mode
                staged[source] = None
                staged_modes[source] = None
            else:
                staged[source] = rendered_bytes
                staged_modes[source] = source_mode
            changes.append(f"R {operation.path} -> {operation.move_to}")
            continue

        raise ValueError(f"unsupported patch operation: {operation.kind}")

    if problems:
        raise ValueError(compose(problems))
    return staged, tuple(changes), display_paths, staged_modes


def _snapshot_originals(
    staged: Mapping[Path, Optional[bytes]],
    display_paths: Mapping[Path, str],
) -> Dict[Path, _OriginalFile]:
    originals = {}
    for path in staged:
        display = display_paths.get(path, str(path))
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            originals[path] = _OriginalFile(exists=False)
            continue
        except OSError as exc:
            raise _os_error("accessing", display, exc) from None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"apply_patch does not modify symlink files: {display}")
        if stat.S_ISDIR(st.st_mode):
            raise ValueError(f"cannot modify directory with apply_patch: {display}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(
                f"apply_patch only edits regular files (not special files like FIFOs or sockets): {display}"
            )
        try:
            mode = st.st_mode & 0o7777
            originals[path] = _OriginalFile(
                exists=True,
                content=path.read_bytes(),
                mode=mode,
            )
        except OSError as exc:
            raise _os_error("reading", display, exc) from None
    return originals


def _restore_originals(
    originals: Mapping[Path, _OriginalFile],
    touched: Sequence[Path],
    created_dirs: Sequence[Path],
    display_paths: Mapping[Path, str],
) -> Tuple[str, ...]:
    unrestored: List[str] = []
    ordered = list(reversed(touched))
    # 1. Remove newly created files first so newly created directories become empty.
    for path in ordered:
        original = originals[path]
        if original.exists:
            continue
        try:
            if path.exists() or path.is_symlink():
                if not path.is_dir():
                    path.unlink()
        except OSError as exc:
            display = display_paths.get(path, str(path))
            unrestored.append(f"{display} ({exc.strerror or exc})")
    # 2. Remove newly created directories before restoring overwritten/deleted files
    #    (handles a deleted file that was replaced by a directory of the same name).
    for directory in reversed(created_dirs):
        try:
            directory.rmdir()
        except OSError:
            pass
    # 3. Restore previously existing files that were modified or deleted.
    for path in ordered:
        original = originals[path]
        if not original.exists:
            continue
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original.content)
            if original.mode is not None:
                os.chmod(path, original.mode)
        except OSError as exc:
            display = display_paths.get(path, str(path))
            unrestored.append(f"{display} ({exc.strerror or exc})")
    return tuple(unrestored)


def _ensure_parent_dirs(
    parent: Path,
    created_dirs: List[Path],
    display_path: str,
    workspace_root: Path,
) -> None:
    to_create: List[Path] = []
    current = parent
    while not current.exists():
        if current.is_symlink():
            break
        to_create.append(current)
        if current.parent == current:
            break
        current = current.parent
    if current.exists() and not current.is_dir():
        blocker = _relative_display(current, workspace_root)
        raise ValueError(
            f"cannot write {display_path}: {blocker} is a file, not a directory."
        )
    for directory in reversed(to_create):
        try:
            directory.mkdir()
        except FileExistsError:
            if not directory.is_dir():
                blocker = _relative_display(directory, workspace_root)
                raise ValueError(
                    f"cannot write {display_path}: {blocker} is a file, not a directory."
                ) from None
            continue
        except OSError as exc:
            raise _os_error("creating directory for", display_path, exc) from None
        created_dirs.append(directory)


def _commit_staged(
    staged: Mapping[Path, Optional[bytes]],
    originals: Mapping[Path, _OriginalFile],
    display_paths: Mapping[Path, str],
    staged_modes: Mapping[Path, Optional[int]],
    workspace_root: Path,
) -> None:
    created_dirs: List[Path] = []
    touched: List[Path] = []
    action = "writing"
    current_display = ""
    try:
        for path, content in staged.items():
            current_display = display_paths.get(path, str(path))
            if content is None:
                action = "deleting"
                if path.exists() or path.is_symlink():
                    if path.is_dir():
                        raise ValueError(
                            f"cannot delete directory with apply_patch: {current_display}"
                        )
                    touched.append(path)
                    path.unlink()
                continue

            action = "writing"
            _ensure_parent_dirs(path.parent, created_dirs, current_display, workspace_root)
            touched.append(path)
            path.write_bytes(content)
            original = originals[path]
            target_mode = staged_modes.get(path)
            if target_mode is None and original.exists:
                target_mode = original.mode
            if target_mode is not None:
                os.chmod(path, target_mode)
    except Exception as exc:
        unrestored = _restore_originals(originals, touched, created_dirs, display_paths)
        if isinstance(exc, OSError):
            message = str(_os_error(action, current_display, exc))
        elif type(exc) is ValueError:
            message = str(exc)
        else:
            message = f"{action} {current_display} failed: {exc}"
        if unrestored:
            ending = (
                "Rollback could not restore: "
                + ", ".join(unrestored)
                + "; those files may be partially changed."
            )
        else:
            ending = PLAIN_ENDING
        raise ValueError(f"{message}\n{ending}") from None


def _apply_patch_text(
    workspace_root: Path,
    patch_text: str,
    *,
    enable_workspace: bool,
) -> str:
    """Apply ``patch_text``, all files or none, and return one line per file
    operation (``A``, ``M``, ``D``, ``R old -> new``).

    Relative paths start at ``workspace_root``; with ``enable_workspace``,
    every path must stay inside it. The tool passes its root and workspace
    policy; the apply_patch command (``pythia.interaction.apply_patch``) its
    working directory, with no workspace limit.
    """
    try:
        if isinstance(patch_text, str):
            try:
                patch_text.encode("utf-8")
            except UnicodeEncodeError as exc:
                line_no = patch_text[: exc.start].count("\n") + 1
                code_point = ord(patch_text[exc.start])
                extra = " (an unpaired surrogate)" if 0xD800 <= code_point <= 0xDFFF else ""
                raise ValueError(
                    f"patch line {line_no} contains U+{code_point:04X}{extra}, "
                    "which UTF-8 cannot encode."
                ) from None
        operations = _parse_patch(patch_text)
        resolved = _resolve_operations(
            workspace_root,
            operations,
            enable_workspace=enable_workspace,
        )
        staged, changes, display_paths, staged_modes = _stage_operations(resolved)
        originals = _snapshot_originals(staged, display_paths)
    except ValueError as exc:
        raise ValueError(f"{exc}\n{PATCH_ENDING}") from None
    _commit_staged(staged, originals, display_paths, staged_modes, workspace_root)
    return "\n".join(changes)


def create_apply_patch_tool(
    workspace_root: Union[str, Path],
    *,
    enable_workspace: bool = True,
    timeout_seconds: Optional[float] = None,
    _workspace_policy: Optional[WorkspacePolicy] = None,
) -> Tool:
    root = Path(workspace_root).expanduser().resolve()
    if not root.exists():
        raise ValueError(f"workspace_root does not exist: {root}")
    if not root.is_dir():
        raise ValueError(f"workspace_root is not a directory: {root}")
    if not isinstance(enable_workspace, bool):
        raise TypeError("enable_workspace must be a bool")
    if _workspace_policy is not None and not isinstance(
        _workspace_policy,
        WorkspacePolicy,
    ):
        raise TypeError("_workspace_policy must be WorkspacePolicy or None")
    workspace_policy = _workspace_policy or WorkspacePolicy(enable_workspace)
    apply_lock = Lock()

    def apply_patch(
        arguments: Mapping[str, object],
        *,
        timeout_seconds: Optional[float] = None,
    ) -> ToolOutcome:
        del timeout_seconds
        if not isinstance(arguments, Mapping):
            raise TypeError("apply_patch arguments must be a mapping")
        patch_text = arguments.get("patch")
        if not isinstance(patch_text, str) or not patch_text.strip():
            if "patch" not in arguments and arguments:
                passed = ", ".join(sorted(str(key) for key in arguments))
                raise ValueError(
                    f"apply_patch's argument is patch; this call had {passed}."
                )
            raise ValueError("apply_patch requires a non-empty patch string")
        with apply_lock:
            return ToolOutcome(
                output=_apply_patch_text(
                    root,
                    patch_text,
                    enable_workspace=workspace_policy.enabled,
                )
            )

    return Tool(
        spec=ToolSpec(
            name="apply_patch",
            description=(
                "Apply file edits in the configured workspace. File paths may "
                "be workspace-relative or absolute paths within the workspace. "
                "The patch may use either the V4A (*** Begin Patch) format or "
                "a standard unified diff produced by diff -u or git diff."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "patch": {
                        "type": "string",
                        "description": (
                            "Patch text in either V4A (*** Begin Patch) or "
                            "standard unified-diff format."
                        ),
                    },
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        ),
        handler=apply_patch,
        timeout_seconds=timeout_seconds,
    )


__all__ = [
    "create_apply_patch_tool",
]
