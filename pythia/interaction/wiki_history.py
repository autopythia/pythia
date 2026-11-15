"""The wiki's history: who changed which page, when and how, with the text of each
revision (doc/node-wiki-and-apps-plan.md, "The history (W3)").

It's the wiki's ``.history/`` folder, which the wiki's listings, the node's view and
Obsidian leave out, as they do every name that starts with ``.``:

- ``YYYY-MM.jsonl``: a month's changes (UTC), a JSON line each, appended; a new file
  each month, so that no file grows without end, and an old month can be archived
  whole;
- ``blobs/REVISION.gz``: a revision's bytes, gzipped, by the revision, the SHA-256 of
  those bytes, so that the same text twice is one blob.

A line (``Change``) says when (``at``), what (``op``), which page, its revision before
and after (null for no page), its size after (``bytes``), and who (``by``). ``op`` is
``write``, ``edit``, ``append``, ``move`` (with ``to``, its new name), ``delete`` (with
``trash``, its file in ``.trash/``), ``restore`` (to its revision after), or ``seen``:
a change found rather than made, by an editor, by Obsidian's sync, or by a crash
between a page and its line. A page that a move rewrites has an ``edit`` of its own,
with ``cause``, ``{"move": "Old/Name"}``. ``by`` has ``kind``: ``main``, with
``call``, the ID of the tool call whose code made it; ``job``, with the ``job``, who
scheduled it (``origin``), and the ``call`` that did; ``user``, by /py; ``host``; or
``outside``, for ``seen``; and, once the wiki knows it, the context: its key
(``context``), its ``name`` and its ``number``.

The wiki writes it under its lock (``wiki.py``): the blob, if it's new, then the page,
then the line, each with fsync. Reading takes no lock: a line is appended in one
write, and a blob is written whole, then renamed into place. In a process, what was
read is kept, for the threads that read it, under a lock of its own.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Dict, List, Optional, Tuple
import zlib

FOLDER = ".history"
BLOBS = "blobs"
VERSION = 1
OPS = ("write", "edit", "append", "move", "delete", "restore", "seen")
# A line's bytes at most, as it's read: a longer one is left out.
MAX_LINE_BYTES = 64 * 1024
_MONTH = re.compile(r"[0-9]{4}-[0-9]{2}\.jsonl\Z")
_REVISION = re.compile(r"[0-9a-f]{64}\Z")


def time_text(seconds: float) -> str:
    """A time as a line writes it: in UTC, to the millisecond, with Z."""
    moment = datetime.fromtimestamp(seconds, timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def seconds_of(text: str) -> float:
    """Epoch seconds, from ISO 8601 text, as a line's ``at``; without a zone, in the
    host's. ValueError if it isn't a time."""
    text = text.strip()
    moment = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    return moment.timestamp()


def _context_words(by: Dict[str, object]) -> str:
    name, number = by.get("name"), by.get("number")
    if isinstance(name, str) and number is not None:
        return f"{name} ({number})"
    return name if isinstance(name, str) else ""


@dataclass(frozen=True)
class Change:
    """A line of the wiki's history: a change to a page, made or found (the module's
    docstring). ``size`` is its line's ``bytes``."""

    at: str
    op: str
    page: str
    before: Optional[str]
    after: Optional[str]
    size: int
    by: Dict[str, object] = field(default_factory=dict)
    to: Optional[str] = None
    trash: Optional[str] = None
    cause: Optional[Dict[str, object]] = None

    @property
    def when(self) -> float:
        """Its time, in epoch seconds."""
        return seconds_of(self.at)

    @property
    def who(self) -> str:
        """Who made it, in a few words: a context, as a link names it, such as
        ``feat-1 (12)``, or its job; the user; the host; or outside."""
        kind, context = self.by.get("kind") or "host", _context_words(self.by)
        if kind == "main":
            return context or "a context"
        if kind == "job":
            job = f"job {self.by.get('job')}"
            return f"{context}'s {job}" if context else job
        if kind == "user":
            return f"the user, in {context}" if context else "the user"
        if kind == "outside":
            return "outside"
        return f"the host, in {context}" if context and kind == "host" else f"the {kind}"

    def __repr__(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.when))
        what = f"{self.op} {self.page!r}" + (f" to {self.to!r}" if self.to else "")
        revision = f": {self.after[:12]}" if self.after else ""
        return f"<change {when} {what} by {self.who}{revision}>"


def _line_of(change: Change) -> bytes:
    value = {"v": VERSION, "at": change.at, "op": change.op, "page": change.page,
             "before": change.before, "after": change.after, "bytes": change.size,
             "by": change.by}
    for name in ("to", "trash", "cause"):
        if getattr(change, name) is not None:
            value[name] = getattr(change, name)
    return (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")


def _change_of(value: object) -> Optional[Change]:
    """A line's change, or None for a line that isn't one."""
    if not isinstance(value, dict):
        return None
    at, op, page = value.get("at"), value.get("op"), value.get("page")
    if not (isinstance(at, str) and isinstance(op, str) and isinstance(page, str)):
        return None
    try:
        seconds_of(at)
    except ValueError:
        return None

    def text(name: str) -> Optional[str]:
        item = value.get(name)
        return item if isinstance(item, str) else None

    def revision(name: str) -> Optional[str]:
        item = text(name)
        return item if item is not None and _REVISION.match(item) else None

    size, by, cause = value.get("bytes"), value.get("by"), value.get("cause")
    return Change(at, op, page, revision("before"), revision("after"),
                  size if isinstance(size, int) and not isinstance(size, bool) else 0,
                  by if isinstance(by, dict) else {}, text("to"), text("trash"),
                  cause if isinstance(cause, dict) else None)


class History:
    """The history of the wiki at ``root``: its lines, read as they're appended, and its
    blobs, of ``limit`` bytes at most. The wiki adds to it under its lock; reading
    needs none."""

    def __init__(self, root, limit: int) -> None:
        self.root = Path(root)
        self.folder = self.root / FOLDER
        self.limit = limit
        self._changes: List[Change] = []
        self._last: Dict[str, Optional[str]] = {}
        self._read: Dict[str, Tuple[int, int]] = {}  # a month's file: its inode, bytes read
        self._lock = threading.Lock()  # over what was read, for a process's threads

    # Lines.

    def changes(self) -> List[Change]:
        """Every change, oldest first, as the files hold them now."""
        with self._lock:
            self._refresh()
            return list(self._changes)

    def last(self, page: str) -> Optional[str]:
        """The revision that the last line to name page ``page`` left it at; None if
        none names it, or it was deleted or moved away."""
        with self._lock:
            self._refresh()
            return self._last.get(page)

    def add(self, change: Change) -> None:
        """Append ``change`` to its month's file, in one write, with fsync. The wiki's
        lock is held."""
        data = _line_of(change)
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        descriptor = os.open(self.folder / f"{change.at[:7]}.jsonl",
                             os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view):]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _refresh(self) -> None:
        """Read what the months' files gained since they were last read; all of them
        anew if one shrank, went or was replaced, or one but the last read grew."""
        try:
            names = sorted(name for name in os.listdir(self.folder) if _MONTH.match(name))
        except (FileNotFoundError, NotADirectoryError):
            names = []
        stats: Dict[str, Tuple[int, int]] = {}
        for name in names:
            with suppress(OSError):
                info = os.stat(self.folder / name)
                stats[name] = (info.st_ino, info.st_size)
        if self._read:
            newest = max(self._read)
            if any(name not in stats or stats[name][0] != inode or stats[name][1] < size
                   or (name != newest and stats[name][1] != size)
                   for name, (inode, size) in self._read.items()) \
                    or any(name < newest and name not in self._read for name in stats):
                self._changes, self._last, self._read = [], {}, {}
        for name in sorted(stats):
            inode, size = stats[name]
            start = self._read.get(name, (inode, 0))[1]
            if size > start:
                try:
                    with open(self.folder / name, "rb") as file:
                        file.seek(start)
                        data = file.read(size - start)
                except OSError:
                    continue
                end = data.rfind(b"\n") + 1  # complete lines alone: the last may be coming
                for raw in data[:end].split(b"\n")[:-1]:
                    self._take(raw)
                start += end
            self._read[name] = (inode, start)

    def _take(self, raw: bytes) -> None:
        if len(raw) > MAX_LINE_BYTES:
            return
        try:
            change = _change_of(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            return
        if change is None:
            return
        self._changes.append(change)
        if change.op == "move":
            self._last[change.page] = None
            if change.to is not None:
                self._last[change.to] = change.after
        else:
            self._last[change.page] = None if change.op == "delete" else change.after

    # Blobs.

    def keep(self, data: bytes) -> str:
        """Keep ``data`` as a blob, unless it's kept already; its revision."""
        revision = hashlib.sha256(data).hexdigest()
        path = self._blob_path(revision)
        if path.is_file():
            return revision
        os.makedirs(path.parent, mode=0o700, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(gzip.compress(data, mtime=0))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except BaseException:
            with suppress(OSError):
                os.unlink(temporary)
            raise
        return revision

    def blob(self, revision: str) -> bytes:
        """A revision's bytes: FileNotFoundError if they aren't kept; ValueError if
        their blob is damaged, or holds more than ``limit`` bytes."""
        if not _REVISION.match(revision):
            raise FileNotFoundError(f"{revision!r} isn't a revision")
        with open(self._blob_path(revision), "rb") as file:
            packed = file.read()
        try:
            unpacker = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = unpacker.decompress(packed, self.limit + 1)
        except zlib.error:
            raise ValueError(f"the blob of revision {revision[:12]} is damaged") from None
        if len(data) > self.limit:
            raise ValueError(f"the blob of revision {revision[:12]} holds more than "
                             f"{self.limit:,} bytes")
        if hashlib.sha256(data).hexdigest() != revision:
            raise ValueError(f"the blob of revision {revision[:12]} is damaged")
        return data

    def _blob_path(self, revision: str) -> Path:
        return self.folder / BLOBS / f"{revision}.gz"


__all__ = ["BLOBS", "Change", "FOLDER", "History", "OPS", "VERSION", "seconds_of",
           "time_text"]
