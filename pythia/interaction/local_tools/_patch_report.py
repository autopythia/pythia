"""Failure messages and near-miss search for apply_patch.

Every message says where: lines of the patch, and for a hunk that doesn't
match, the file lines it comes closest to and its first difference there.
Lines are quoted whole between backticks, never escaped: showing ``\\"``
would invite a patch with ``\\"``.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

QUOTE_WIDTH = 160
DETAILED = 3
SUMMARIZED = 8

PATCH_ENDING = "No file was changed; send the corrected patch whole."
PLAIN_ENDING = "No file was changed."


# -- Wording -----------------------------------------------------------------


def span(first: int, last: int, noun: str = "patch") -> str:
    """``patch line 3``, or ``patch lines 3–18``."""
    return f"{noun} line {first}" if last <= first else f"{noun} lines {first}–{last}"


def join_and(items: Sequence[str], word: str = "and") -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} {word} {items[-1]}"


def count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def inline(text: str, limit: int = 120) -> str:
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return f"`{text}`"


def quote(label: str, text: str, width: int = 0) -> str:
    if len(text) > QUOTE_WIDTH:
        text = text[: QUOTE_WIDTH - 1] + "…"
    return f"  {label:<{width}} | `{text}`"


def first_difference(one: str, other: str) -> int:
    for index, (a, b) in enumerate(zip(one, other)):
        if a != b:
            return index
    return min(len(one), len(other))


def _columns(text: str) -> Optional[int]:
    """Display width of text, or None if a tab/control char makes width viewer-dependent."""
    width = 0
    for character in text:
        if character == "\t" or unicodedata.category(character) in ("Cc", "Cf", "Zl", "Zp"):
            return None
        if unicodedata.combining(character):
            continue
        width += 2 if unicodedata.east_asian_width(character) in ("W", "F") else 1
    return width


def pair(
    patch_label: str,
    patch_text: str,
    file_label: str,
    file_text: Optional[str],
    *,
    missing_note: str = "(past the end of the file)",
) -> List[str]:
    """Stack patch_text over file_text in backticks with a caret at the first difference."""
    width = max(len(patch_label), len(file_label))
    if file_text is None:
        return [
            quote(patch_label, patch_text, width),
            f"  {file_label:<{width}} | {missing_note}",
        ]
    column = first_difference(patch_text, file_text)
    longest = max(len(patch_text), len(file_text))
    start = 0
    if longest > QUOTE_WIDTH:
        start = max(0, min(column - QUOTE_WIDTH // 4, longest - QUOTE_WIDTH))

    def shown(text: str) -> str:
        return (
            ("…" if start else "")
            + text[start : start + QUOTE_WIDTH]
            + ("…" if len(text) > start + QUOTE_WIDTH else "")
        )

    gutter = 2 + width + 3  # "  " + label + " | "
    lines = [
        f"  {patch_label:<{width}} | `{shown(patch_text)}`",
        f"  {file_label:<{width}} | `{shown(file_text)}`",
    ]
    offset = _columns(patch_text[start:column])
    if offset is None:
        lines.append(" " * (gutter + 1) + f"column {column + 1}")
    else:
        lines.append(" " * (gutter + 1 + (1 if start else 0) + offset) + f"^ column {column + 1}")
    return lines


# -- Line-difference causes --------------------------------------------------

_LOOK_ALIKES = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-",
    "\u2015": "-", "\u2212": "-",
    "\u00a0": " ", "\u2007": " ", "\u2009": " ", "\u200a": " ", "\u202f": " ",
    "\u3000": " ",
    "\u200b": "", "\u200c": "", "\u200d": "", "\u2060": "", "\ufeff": "",
}
_LOOK_ALIKE_TABLE = str.maketrans(_LOOK_ALIKES)
_SHORT_NAMES = {
    " ": "space",
    "\t": "tab",
    "\x0b": "vertical tab",
    "\x0c": "form feed",
    "\r": "carriage return",
    "\ufeff": "byte order mark",
}
_ESCAPES = (('\\"', '"'), ("\\'", "'"))
_HOW = {
    "whitespace": "in whitespace",
    "escapes": "by backslash escapes",
    "look-alikes": "by look-alike characters",
}


def unescape(text: str) -> str:
    for escaped, plain in _ESCAPES:
        text = text.replace(escaped, plain)
    return text


def loose(text: str) -> str:
    """Normalize whitespace, escaped quotes, and look-alike characters."""
    return "".join(unescape(text.translate(_LOOK_ALIKE_TABLE)).split())


def _char_name(ch: str) -> Optional[str]:
    name = _SHORT_NAMES.get(ch)
    if name is None and unicodedata.category(ch)[0] in ("C", "Z"):
        name = unicodedata.name(ch, "").lower() or "control character"
    return name


def _code(ch: str) -> str:
    return "" if ch in " \t" else f" (U+{ord(ch):04X})"


def describe(ch: str) -> str:
    name = _char_name(ch)
    if name is not None:
        article = "an" if name[0] in "aeiou" else "a"
        return f"{article} {name}{_code(ch)}"
    return f"`{ch}`" if ord(ch) < 128 else f"`{ch}` (U+{ord(ch):04X})"


def _space_summary(text: str) -> str:
    runs: List[List] = []
    for ch in text:
        if runs and runs[-1][0] == ch:
            runs[-1][1] += 1
        else:
            runs.append([ch, 1])
    parts = [
        describe(ch) if n == 1 else f"{n} {_char_name(ch) or 'character'}s{_code(ch)}"
        for ch, n in runs
    ]
    return join_and(parts)


@dataclass(frozen=True)
class Cause:
    kind: str  # "whitespace", "escapes", or "look-alikes"
    detail: str
    signature: str = ""


def cause(patch_label: str, patch_text: str, file_label: str, file_text: str) -> Optional[Cause]:
    if "".join(patch_text.split()) == "".join(file_text.split()):
        return Cause("whitespace", _whitespace(patch_label, patch_text, file_label, file_text))
    for text, other, whose, others in (
        (patch_text, file_text, "the patch", "the file"),
        (file_text, patch_text, "the file", "the patch"),
    ):
        if text != other and unescape(text) == other:
            used = [(esc, plain) for esc, plain in _ESCAPES if esc in text]
            detail = (
                f"{whose} has {join_and([f'`{esc}`' for esc, _ in used])} where "
                f"{others} has {join_and([f'`{plain}`' for _, plain in used])}"
            )
            return Cause("escapes", detail, f"escapes:{detail}")
    if patch_text.translate(_LOOK_ALIKE_TABLE) == file_text.translate(_LOOK_ALIKE_TABLE):
        detail, token = _look_alike(patch_label, patch_text, file_label, file_text)
        return Cause("look-alikes", detail, f"look-alikes:{token}")
    return None


def _whitespace(patch_label: str, patch_text: str, file_label: str, file_text: str) -> str:
    patch_body, file_body = patch_text.strip(), file_text.strip()
    if not patch_body and not file_body:
        if not patch_text:
            return f"{file_label} has {_space_summary(file_text)} while {patch_label} is empty"
        if not file_text:
            return f"{patch_label} has {_space_summary(patch_text)} while {file_label} is empty"
        return f"{file_label} has {_space_summary(file_text)}, {patch_label} has {_space_summary(patch_text)}"
    patch_lead = patch_text[: len(patch_text) - len(patch_text.lstrip())]
    file_lead = file_text[: len(file_text) - len(file_text.lstrip())]
    patch_trail = patch_text[len(patch_text.rstrip()) :]
    file_trail = file_text[len(file_text.rstrip()) :]
    clauses = []
    if patch_lead != file_lead:
        clauses.append(
            f"{file_label} starts with {_space_summary(file_lead) or 'no indentation'}, "
            f"{patch_label} with {_space_summary(patch_lead) or 'no indentation'}"
        )
    if patch_body != file_body:
        col = first_difference(patch_body, file_body)
        mine, theirs = patch_body[col : col + 1], file_body[col : col + 1]
        if theirs.isspace() and not mine.isspace():
            clauses.append(f"{file_label} has {describe(theirs)} at column {len(file_lead) + col + 1} that {patch_label} lacks")
        elif mine.isspace() and not theirs.isspace():
            clauses.append(f"{patch_label} has {describe(mine)} at column {len(patch_lead) + col + 1} that {file_label} lacks")
        else:
            clauses.append(f"{file_label} has {describe(theirs)} at column {len(file_lead) + col + 1} where {patch_label} has {describe(mine)}")
    if patch_trail != file_trail:
        if not patch_trail:
            clauses.append(f"{file_label} ends in {_space_summary(file_trail)} that {patch_label} lacks")
        elif not file_trail:
            clauses.append(f"{patch_label} ends in {_space_summary(patch_trail)} that {file_label} lacks")
        else:
            clauses.append(f"{file_label} ends in {_space_summary(file_trail)}, {patch_label} in {_space_summary(patch_trail)}")
    return "; ".join(clauses)


def _look_alike(patch_label: str, patch_text: str, file_label: str, file_text: str) -> Tuple[str, str]:
    mine = theirs = 0
    while mine < len(patch_text) and theirs < len(file_text):
        a, b = patch_text[mine], file_text[theirs]
        if a == b:
            mine += 1
            theirs += 1
        elif _LOOK_ALIKES.get(b) == "":
            where = "starts with" if theirs == 0 else f"has at column {theirs + 1}"
            return f"{file_label} {where} {describe(b)}, which {patch_label} lacks", f"+{b}"
        elif _LOOK_ALIKES.get(a) == "":
            where = "starts with" if mine == 0 else f"has at column {mine + 1}"
            return f"{patch_label} {where} {describe(a)}, which {file_label} lacks", f"-{a}"
        else:
            return f"{file_label} has {describe(b)} where {patch_label} has {describe(a)}", a + b
    if theirs < len(file_text):
        return f"{file_label} ends in {describe(file_text[theirs])}, which {patch_label} lacks", f"+{file_text[theirs]}"
    return f"{patch_label} ends in {describe(patch_text[mine])}, which {file_label} lacks", f"-{patch_text[mine]}"


# -- Searches ----------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    start: int
    exact: int
    explained: int
    prefix: int
    differing: Tuple[int, ...]


class FileView:
    """Original file lines, indexed lazily for failure diagnosis."""

    def __init__(self, lines: Sequence[str]) -> None:
        self.lines = list(lines)
        self._exact: Optional[Dict[str, List[int]]] = None
        self._loose: Optional[List[str]] = None
        self._loose_index: Optional[Dict[str, List[int]]] = None

    def find_all(self, block: Sequence[str], start: int = 0, *, at_end: bool = False) -> List[int]:
        block = list(block)
        size = len(self.lines)
        if at_end:
            position = size - len(block)
            return [position] if position >= start and self.lines[position:] == block else []
        if not block:
            return [start] if start <= size else []
        if self._exact is None:
            index: Dict[str, List[int]] = {}
            for position, line in enumerate(self.lines):
                index.setdefault(line, []).append(position)
            self._exact = index
        return [
            position
            for position in self._exact.get(block[0], ())
            if position >= start and self.lines[position : position + len(block)] == block
        ]

    def loose_lines(self) -> List[str]:
        if self._loose is None:
            self._loose = [loose(line) for line in self.lines]
        return self._loose

    def find_line(self, text: str, start: int = 0) -> Optional[int]:
        """First line at or after start matching text (stripped, loosely, or as a
        word-boundary prefix so ``class Foo`` matches ``class Foo(Base):``)."""
        target = text.strip()
        if not target:
            return None
        start = max(0, start)
        for position in range(start, len(self.lines)):
            if self.lines[position].strip() == target:
                return position
        key = loose(target)
        loose_lines = self.loose_lines()
        for position in range(start, len(self.lines)):
            if loose_lines[position] == key:
                return position
        for position in range(start, len(self.lines)):
            line = self.lines[position].strip()
            after = line[len(target) : len(target) + 1]
            if line.startswith(target) and not (after.isalnum() or after == "_"):
                return position
        return None

    def window(self, start: int, expected: Sequence[str], keys: Sequence[str]) -> Window:
        loose_lines = self.loose_lines()
        exact = explained = prefix = 0
        in_prefix = True
        differing = []
        for offset, text in enumerate(expected):
            position = start + offset
            inside = 0 <= position < len(self.lines)
            if inside and self.lines[position] == text:
                exact += 1
                if in_prefix:
                    prefix += 1
                continue
            in_prefix = False
            differing.append(offset)
            if inside and loose_lines[position] == keys[offset]:
                explained += 1
        return Window(start, exact, explained, prefix, tuple(differing))

    def closest(self, expected: Sequence[str], near: int) -> Optional[Window]:
        loose_lines = self.loose_lines()
        if self._loose_index is None:
            index: Dict[str, List[int]] = {}
            for position, key in enumerate(loose_lines):
                if key:
                    index.setdefault(key, []).append(position)
            self._loose_index = index
        where = self._loose_index
        keys = [loose(text) for text in expected]
        votes: Counter = Counter()
        budget = 200_000
        offsets = sorted(
            (offset for offset, key in enumerate(keys) if key),
            key=lambda offset: len(where.get(keys[offset], ())),
        )
        for offset in offsets:
            positions = where.get(keys[offset], ())
            if len(positions) > budget:
                break
            budget -= len(positions)
            for position in positions:
                votes[position - offset] += 1
        best: Optional[Tuple[Tuple[int, ...], Window]] = None
        for start, _ in votes.most_common(32):
            window = self.window(start, expected, keys)
            rank = (window.exact + window.explained, window.exact, window.prefix, -abs(start - near), -start)
            if best is None or rank > best[0]:
                best = (rank, window)
        return None if best is None else best[1]


# -- Problems ----------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    lines: Tuple[str, ...]
    summary: str
    path: str = ""
    hunk: int = 0
    first_line: int = 0
    last_line: int = 0
    signature: str = ""


def problem(text: str) -> Problem:
    first = text.split("\n", 1)[0]
    if len(first) > 160:
        first = first[:159] + "…"
    return Problem(tuple(text.split("\n")), summary=f"Also: {first}")


@dataclass(frozen=True)
class HunkFacts:
    path: str
    number: int
    count: int
    first_line: int
    last_line: int
    expected: Tuple[Tuple[int, str], ...]  # (patch line, text): unchanged and removed
    written: Tuple[str, ...]  # unchanged and added
    added: Tuple[str, ...]
    changes: bool
    anchor: str = ""
    anchor_line: int = 0
    end_marker: str = ""
    end_marker_line: int = 0

    def lead(self) -> str:
        return (
            f"unable to apply hunk {self.number} of {self.count} to {self.path} "
            f"({span(self.first_line, self.last_line)})"
        )


@dataclass(frozen=True)
class Placed:
    number: int
    start: int
    length: int

    @property
    def where(self) -> str:
        return span(self.start + 1, self.start + max(self.length, 1), "file")


def _after(placed: Sequence[Placed], position: int) -> Optional[Placed]:
    return next((mark for mark in placed if mark.start > position), None)


def hunk_failure(
    view: FileView,
    facts: HunkFacts,
    placed: Sequence[Placed],
    cursor: int,
    *,
    anchor_index: Optional[int] = None,
    hint: Optional[int] = None,
) -> Problem:
    lead = facts.lead()
    texts = [text for _, text in facts.expected]
    size = len(texts)

    def failed(*lines: str, signature: str = "") -> Problem:
        return Problem(
            tuple(lines),
            summary=f"Also {lead}.",
            path=facts.path,
            hunk=facts.number,
            first_line=facts.first_line,
            last_line=facts.last_line,
            signature=signature,
        )

    names = (
        f"its `@@` line (patch line {facts.anchor_line}) names {inline(facts.anchor)}"
        if facts.anchor
        else ""
    )
    if facts.anchor and anchor_index is None:
        earlier = view.find_line(facts.anchor)
        later = None if earlier is None else _after(placed, earlier)
        if earlier is not None and later is not None:
            return failed(
                f"{lead}: {names}, which is file line {earlier + 1}, above hunk "
                f"{later.number} ({later.where}). Hunks must follow the file's order: "
                f"move this one before hunk {later.number}."
            )
        if earlier is not None:
            shared = next(
                (m for m in placed if m.start <= earlier < m.start + m.length),
                None,
            )
            if shared is not None:
                return failed(
                    f"{lead}: {names}, which is file line {earlier + 1}, inside hunk "
                    f"{shared.number} ({shared.where}). Merge these hunks or choose an "
                    f"anchor after hunk {shared.number}."
                )
        return failed(
            f"{lead}: {names}, but no line of the file reads that. The text after `@@` "
            "must be a line of the file above the change, such as its `def` or `class` "
            "line; or leave it out."
        )

    if not facts.expected:
        return failed(f"{lead}: the hunk has no expected context lines to match.")

    start = cursor if anchor_index is None else anchor_index
    found = view.find_all(texts)
    if found:
        later_ones = [position for position in found if position >= start]
        if later_ones and facts.end_marker:
            where = span(later_ones[0] + 1, later_ones[0] + size, "file")
            return failed(
                f"{lead}: the lines it expects are at {where}, but {facts.end_marker} "
                f"(patch line {facts.end_marker_line}) says they end the file, which has "
                f"{count(len(view.lines), 'line')}."
            )
        if anchor_index is not None:
            between = [position for position in found if cursor <= position < anchor_index]
            if between:
                where = span(between[-1] + 1, between[-1] + size, "file")
                return failed(
                    f"{lead}: the lines it expects are at {where}, but {names}, file line "
                    f"{anchor_index + 1}, and they must come after it."
                )
        before = [position for position in found if position < cursor]
        if before:
            position = before[-1]
            where = span(position + 1, position + size, "file")
            shared = next(
                (m for m in placed if m.start < position + size and position < m.start + m.length),
                None,
            )
            if shared is not None:
                return failed(
                    f"{lead}: the lines it expects are at {where}, which overlap hunk "
                    f"{shared.number} ({shared.where}). Two hunks can't share lines: merge them into one."
                )
            later = _after(placed, position)
            if later is not None:
                return failed(
                    f"{lead}: the lines it expects are at {where}, above hunk "
                    f"{later.number} ({later.where}). Hunks must follow the file's order: "
                    f"move this one before hunk {later.number}."
                )
    if (
        not found
        and facts.changes
        and list(facts.written) != texts
        and (len(facts.written) > 1 or any(line.strip() for line in facts.added))
    ):
        made = view.find_all(facts.written)
        if made:
            where = span(made[0] + 1, made[0] + len(facts.written), "file")
            return failed(
                f"{lead}: the lines it expects aren't in the file, but the lines it would "
                f"write are, at {where}. The change looks already made; leave this hunk out."
            )
    window = view.closest(texts, near=start if hint is None else hint)
    if window is not None and window.differing and (
        2 * (window.exact + window.explained) >= size
        or _shift(view, facts, window) is not None
    ):
        return _near_miss(view, facts, window, placed, cursor, failed)
    first_line, first_text = next(
        ((line, text) for line, text in facts.expected if text.strip()),
        facts.expected[0],
    )
    which = "The first" if first_line == facts.expected[0][0] else "The first that isn't blank"
    label = f"patch line {first_line}"
    shown = quote(label, first_text, len(label))
    advice = "Read the file again, or check the path."
    matched = 0 if window is None else window.exact + window.explained
    if size == 1:
        return failed(f"{lead}: the line it expects isn't in the file. {advice} The line, shown between backticks:", shown)
    if matched == 0:
        return failed(f"{lead}: none of the {size} lines it expects are in the file. {advice} {which}, shown between backticks:", shown)
    where = span(max(window.start, 0) + 1, min(window.start + size, len(view.lines)), "file")
    return failed(
        f"{lead}: the {size} lines it expects aren't in the file; at most {matched} match "
        f"in one place, {where}. {advice} {which}, shown between backticks:",
        shown,
    )


def _near_miss(
    view: FileView,
    facts: HunkFacts,
    window: Window,
    placed: Sequence[Placed],
    cursor: int,
    failed: Callable[..., Problem],
) -> Problem:
    size = len(facts.expected)
    total = len(view.lines)
    where = span(max(window.start, 0) + 1, min(window.start + size, total), "file")
    differing = window.differing
    if size == 1:
        head = f"{facts.lead()}: the line it expects doesn't match {where} exactly. The two, shown between backticks:"
    else:
        if window.exact == 0:
            matched = f"none of the {size} lines it expects match {where} exactly"
        elif window.exact == 1:
            matched = f"1 of the {size} lines it expects matches {where}"
        else:
            matched = f"{window.exact} of the {size} lines it expects match {where}"
        which = "The one that differs" if len(differing) == 1 else f"The first of {len(differing)} that differ"
        head = f"{facts.lead()}: {matched}. {which}, shown between backticks:"
    patch_line, patch_text = facts.expected[differing[0]]
    position = window.start + differing[0]
    if position < 0:
        file_label, file_text, missing_note = "file", None, "(before the start of the file)"
    elif position >= total:
        file_label, file_text, missing_note = f"file line {position + 1}", None, "(past the end of the file)"
    else:
        file_label, file_text, missing_note = f"file line {position + 1}", view.lines[position], ""
    lines = [head, *pair(f"patch line {patch_line}", patch_text, file_label, file_text, missing_note=missing_note)]
    causes = [
        cause(f"patch line {line}", text, f"file line {at + 1}", view.lines[at])
        if 0 <= at < total
        else None
        for offset in differing
        for at in (window.start + offset,)
        for line, text in (facts.expected[offset],)
    ]
    first = causes[0]
    signature = ""
    if first is None:
        shifted = _shift(view, facts, window)
        if shifted is not None:
            lines.append(shifted)
    elif len(differing) == 1:
        signature = first.signature
        lines.append(f"It differs only {_HOW[first.kind]}: {first.detail}.")
    elif all(other is not None and other.kind == first.kind for other in causes):
        if all(other.signature == first.signature for other in causes):
            signature = first.signature
        if first.kind == "escapes" and signature:
            lines.append(f"All {len(differing)} differ only by backslash escapes: {first.detail}.")
        else:
            lines.append(f"All {len(differing)} differ only {_HOW[first.kind]}; in the one shown, {first.detail}.")
    else:
        lines.append(f"The one shown differs only {_HOW[first.kind]}: {first.detail}.")
    if window.start < cursor:
        later = _after(placed, window.start)
        if later is not None:
            lines.append(f"Those lines come before hunk {later.number} ({later.where}), and hunks must follow the file's order.")
    return failed(*lines, signature=signature)


def _shift(view: FileView, facts: HunkFacts, window: Window) -> Optional[str]:
    """Detect 1–3 extra or missing lines at the first difference if the rest aligns."""
    texts = [text for _, text in facts.expected]
    lines = view.lines
    start, size, first = window.start, len(texts), window.differing[0]
    if start < 0:
        return None
    for extra in (1, 2, 3):
        rest = texts[first + extra :]
        if rest and window.prefix + len(rest) >= 2 and lines[start + first : start + first + len(rest)] == rest:
            nums = sorted({line for line, _ in facts.expected[first : first + extra]})
            which = (
                span(nums[0], nums[-1])
                if nums[-1] - nums[0] == len(nums) - 1
                else "patch lines " + join_and([str(n) for n in nums])
            )
            which = which[:1].upper() + which[1:]
            verb, them = ("is", "it") if extra == 1 else ("are", "them")
            return f"{which} {verb} extra: leave {them} out and the hunk matches {span(start + 1, start + size - extra, 'file')}."
        rest = texts[first:]
        at = start + first + extra
        if window.prefix + len(rest) >= 2 and at + len(rest) <= len(lines) and lines[at : at + len(rest)] == rest:
            them = "it" if extra == 1 else "them"
            return f"The patch leaves out {span(start + first + 1, start + first + extra, 'file')}: add {them} and the hunk matches {span(start + 1, start + size + extra, 'file')}."
    return None


def compose(problems: Sequence[Problem]) -> str:
    """Format problems: up to DETAILED in full, consecutive same-cause hunks grouped, rest 1 line each."""
    out: List[str] = []
    later: List[str] = []
    shown = 0
    index = 0
    while index < len(problems):
        problem_ = problems[index]
        end = index + 1
        while (
            problem_.signature
            and end < len(problems)
            and problems[end].signature == problem_.signature
            and problems[end].path == problem_.path
            and problems[end].hunk == problems[end - 1].hunk + 1
        ):
            end += 1
        group = problems[index + 1 : end]
        if shown < DETAILED:
            out.extend(problem_.lines)
            if group:
                where = span(group[0].first_line, group[-1].last_line)
                if len(group) == 1:
                    out.append(f"Hunk {group[0].hunk} ({where}) fails the same way.")
                else:
                    out.append(f"Hunks {group[0].hunk}–{group[-1].hunk} ({where}) fail the same way.")
            shown += 1
        else:
            later.append(problem_.summary)
            later.extend(member.summary for member in group)
        index = end
    if len(later) > SUMMARIZED:
        later = later[: SUMMARIZED - 1] + [f"…and {len(later) - SUMMARIZED + 1} more."]
    out.extend(later)
    return "\n".join(out)
