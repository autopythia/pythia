"""The node's wiki in its server (doc/node-wiki-and-apps-plan.md, W1c): its pages in
the glui view (``lem/wiki.lem``), each with its links resolved, its backlinks and its
history, beside the wiki's tree, its recent changes and a search; each page's plain
form, for a browser without script; and its attachments.

Its routes, past the token (``view.py``, ``server.py``), where ``lem/w/PATH`` leads to
``w/PATH``, as a page of the view's did before the view took the plain pages' place:

- ``w/PATH``: a page of the view that opens wiki page PATH, or the start page,
  Index, for none, in a tab of the wiki's (``view.py``, W1d); its facts, as JSON steps,
  at ``lem/facts/w/PATH``; a search's, at
  ``lem/wfound/=TEXT``, after a ``=`` so that no text is a path's ``.`` or ``..``; and
  the diff of a change, at ``lem/wdiff/BEFORE-AFTER``, its revisions, ``none`` for no
  page.
- ``lem/wfile/PATH``: attachment PATH, an image, by its first bytes, as one, SVG under
  a policy that runs nothing, and any other file to download (``attachment``), to which
  the view's pages and the plain pages link (``file_url``): not ``w/PATH``, where a
  click on a link would open a tab of the wiki's.
- ``legacy/w/PATH``, with the other plain pages (``pages.py``): page PATH's plain page,
  its text as written, else attachment PATH, as before attachments had a route of
  their own; and, for none, the wiki's pages, listed.

A page's links resolve here, where both the wiki's tree and the node's roots are known
(Prose's ``links``): to a page of the view, an attachment, or a root's log; to a line
of it, or a turn, as ``#L12`` or ``#turn-3`` after the address of the view's page of
the log, which the log's tab goes to, as a jump does. A root is named by its label,
``feat-1 (12)``, its number, the start of its key, or its name, if no other root has
it; one that names none, or several, goes nowhere, and says why. A change in a page's
history names who made it, and, while its context is one of this node's roots, links to
the line of the call that made it.
"""

from __future__ import annotations

import json
import os
import re
import stat
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

from .._cli_editor import safe_text
from ..display import _format_byte_count as byte_count
from ..wiki import (MAX_CHANGES, NoPage, PAGE_SUFFIX, START_PAGE, Resolved, Wiki, WikiError,
                    check_name, file_type, front_matter, link_key, link_resolver, parse_links,
                    resolve_text, revision_diff)
from ..wiki_history import Change
from .contexts import Context, shown_path
from .pages import Pages, Response, h, when

# An attachment that the server sends, in bytes at most.
MAX_FILE_BYTES = 32 << 20
# What a page of the view shows of a page's text, and of a diff, in characters at most.
TEXT_CUT = 200_000
DIFF_CUT = 100_000
# The changes that a page shows of its history, and of the wiki's; and the matches of a
# search.
HISTORY_SHOWN = 50
RECENT_SHOWN = 20
FOUND_SHOWN = 100
# A row of the tree, indented for each folder that holds it.
INDENT = "\u00a0" * 4
# An attachment's policy: an image, or a file to download, runs nothing; nor does an
# SVG opened alone, in a sandbox.
FILE_CSP = "default-src 'none'; frame-ancestors 'none'"
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox; frame-ancestors 'none'"
_REVISION = re.compile(r"(?:none|[0-9a-f]{64})\Z")


def _quoted(name: str) -> str:
    return quote(name.encode("utf-8", "surrogateescape"), safe="/")


def split_front(text: str) -> Tuple[str, str]:
    """A page's text as its front matter, the lines between ``---`` lines at its start,
    and the rest: ``("", text)`` for none, or front matter that isn't closed."""
    lines = text.split("\n")
    if lines[0].rstrip("\r") != "---":
        return "", text
    for index, line in enumerate(lines[1:], 1):
        if line.rstrip("\r") in ("---", "..."):
            return "\n".join(lines[:index + 1]), "\n".join(lines[index + 1:])
    return "", text


def _change_words(change: Change) -> str:
    """What a change was, but for when: who made it, and what else it says."""
    words = f"by {change.who}"
    if change.op == "move" and change.to:
        words += f", from {change.page} to {change.to}"
    elif change.op == "delete" and change.trash:
        words += f", to {change.trash}"
    elif change.op == "restore" and change.after:
        words += f", to revision {change.after[:12]}"
    cause = change.cause or {}
    if isinstance(cause.get("move"), str):
        words += f", as {cause['move']} moved"
    if change.after is not None:
        words += f"; {byte_count(change.size)}"
    return words


class WikiView:
    """The wiki's routes in the node server: ``wiki``'s pages, as ``pages`` link them."""

    def __init__(self, wiki: Wiki) -> None:
        self.wiki = wiki

    @staticmethod
    def view_url(pages: Pages, name: str = START_PAGE) -> str:
        """The view's page of page ``name``, the start page unless it's given."""
        return f"{pages.base}/w/{_quoted(name)}"

    @staticmethod
    def log_url(pages: Pages, context: Context, mark: str = "") -> str:
        """The view's page of root ``context``'s log; at ``mark``, if it's given, ``L12``
        for a line or ``turn-3`` for a turn, which the log's tab goes to, as a jump does."""
        return f"{pages.base}/c/{_quoted(context.id)}" + (f"#{mark}" if mark else "")

    @staticmethod
    def plain_url(pages: Pages, path: str = "") -> str:
        """Page ``path``'s plain page; the wiki's list, for ""."""
        return f"{pages.plain}/w/{_quoted(path)}"

    @staticmethod
    def file_url(pages: Pages, path: str) -> str:
        """Attachment ``path``, at its own route (``attachment``), for the view's pages and
        the plain pages alike."""
        return f"{pages.base}/lem/wfile/{_quoted(path)}"

    # The view's facts.

    def facts(self, pages: Pages, path: str) -> list:
        """The facts of the view's page of page ``path``, or of the start page for "": the
        page, as Prose shows it, with its links resolved, its front matter, when and by
        whom it changed, its backlinks and its history; or why it's not there; and the
        tree, which marks it, and the wiki's recent changes."""
        roots = _Roots(pages)
        steps: list = [["+", "Nav", {"n": 0, "text": "Contexts", "to": f"{pages.base}/"}]]
        name = path.strip("/") or START_PAGE
        page = None
        try:
            name = check_name(name)
            page = self.wiki.read(name)
        except NoPage as exc:
            why = str(exc)
            if name == START_PAGE:
                why = (f"There's no page {START_PAGE} yet: it's the start page of the wiki, "
                       f"{shown_path(self.wiki.root)}/{START_PAGE}{PAGE_SUFFIX}.")
            steps.append(["+", "Missing", {"why": safe_text(why)}])
        except WikiError as exc:
            steps.append(["+", "Missing", {"why": safe_text(str(exc))}])
        body, links = "", ""
        if page is not None:
            steps.append(["+", "Nav", {"n": 1, "text": "Plain page",
                                       "to": self.plain_url(pages, page.name)}])
            front, body = split_front(page.text)
            matter = front_matter(page.text) if front else {}
            said = [f"{key}: {value}" if key == "title" else f"{key}: {', '.join(value)}"
                    for key, value in matter.items() if value]
            steps.extend(["+", "Front", {"n": n, "text": safe_text(text)}]
                         for n, text in enumerate(said))
            links = self._link_map(pages, body, resolve_text(self.wiki, body, page.name), roots)
            if len(body) > TEXT_CUT:
                body = (body[:TEXT_CUT] + "\n\n*The rest is cut here; [its plain page]"
                        f"(<{self.plain_url(pages, page.name)}>) has it whole.*")
            steps.extend(["+", "Back", {"n": n, "name": safe_text(other),
                                        "to": self.view_url(pages, other)}]
                         for n, other in enumerate(self.wiki.links(page.name).back))
        if name != START_PAGE:
            steps.append(["+", "Nav", {"n": 2, "text": START_PAGE, "to": self.view_url(pages)}])
        steps.insert(0, ["+", "Page", {"title": safe_text(f"{name} · wiki"),
                                       "name": safe_text(name), "text": safe_text(body),
                                       "links": links}])
        if isinstance(name, str) and page is not None:
            steps.extend(self._history(pages, name, page, roots))
        steps.extend(self._tree(pages, None if page is None else page.name))
        steps.extend(self._recent(pages))
        return steps

    def _link_map(self, pages: Pages, text: str, links: Iterable[Resolved], roots: "_Roots") -> str:
        """Prose's map: each target as written to a server path, or to why it goes nowhere."""
        found: Dict[str, str] = {}
        for resolved in links:
            key = link_key(text, resolved.link)
            if key not in found:
                found[key] = self._target(pages, resolved, roots)
        return json.dumps(found, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def link_messages(self, pages: Pages, steps: list) -> None:
        """Add [[...]] destinations to a log chunk's formatted prose. A session is not
        a wiki page: start at the wiki root, not the CLI's working directory. Only scan
        the tree if needed, once per chunk, outside the log index's lock."""
        resolve, roots = link_resolver(self.wiki), _Roots(pages)
        for _, kind, fields in steps:
            if kind != "Message" or fields["tone"] != "Assistant" or "[[" not in fields["text"]:
                continue
            text = fields["text"]
            links = parse_links(text, wiki_only=True)
            if links:
                fields["links"] = self._link_map(pages, text, (resolve(link, "") for link in links), roots)

    def _target(self, pages: Pages, resolved: Resolved, roots: "_Roots") -> str:
        link = resolved.link
        if link.context is not None:
            context, why = roots.find(link.context)
            if context is None:
                return why
            if link.line is not None:
                return self.log_url(pages, context, f"L{link.line}")
            if link.turn is not None:
                return self.log_url(pages, context, f"turn-{link.turn}")
            if link.heading:
                return (f"#{link.heading} isn't a place in {context.label}'s log: a link names "
                        "a line as #L12, or a turn as #turn-3")
            return self.log_url(pages, context)
        if resolved.page is not None:
            return self.view_url(pages, resolved.page)
        if resolved.file is not None:
            return self.file_url(pages, resolved.file)
        if not link.target:
            return "the link names nothing"
        return f"there's no page or file {link.target!r} in the wiki"

    def _history(self, pages: Pages, name: str, page, roots: "_Roots") -> list:
        """When page ``name`` changed, by whom, and its call's line; and its changes,
        newest first, each with its revisions, which its diff names, as Rev; each
        numbered from its first change, so that a number stays a change's."""
        changes = self.wiki.history(name, limit=MAX_CHANGES)
        newest = changes[0] if changes else None
        call, to = ("", "") if newest is None else roots.call(pages, newest)
        if newest is not None and newest.after == page.revision:
            text = f"changed {when(newest.when)} {_change_words(newest).split(';')[0]}"
        else:
            call, to = "", ""
            text = f"changed {when(page.changed)}" + (
                ", outside the wiki: its history doesn't have this change yet" if changes else "")
        steps: list = [["+", "Changed", {"text": safe_text(text), "call": safe_text(call),
                                         "to": to}]]
        for index, change in enumerate(changes[:HISTORY_SHOWN]):
            n = len(changes) - 1 - index
            steps.append(["+", "Rev", {
                "n": n, "id": f"{change.before or 'none'}-{change.after or 'none'}",
                "label": f"{when(change.when)} {change.op}",
                "text": safe_text(_change_words(change))}])
            call, to = roots.call(pages, change)
            if to:
                steps.append(["+", "RevCall", {"n": n, "text": safe_text(call), "to": to}])
        return steps

    def _tree(self, pages: Pages, here: Optional[str]) -> list:
        """The wiki's pages and files, a row each, by path, folder by folder, after a row
        for each folder that holds them, each indented by how deep it is, a page's and a
        file's with its size and when it changed in its tooltip; and the page shown."""
        steps: list = []
        folders = set()
        for entry in self.wiki.tree():
            page = entry.kind == "page"
            path = entry.name + PAGE_SUFFIX if page else entry.name
            parts = path.split("/")
            for depth in range(1, len(parts)):
                folder = "/".join(parts[:depth])
                if folder not in folders:
                    folders.add(folder)
                    steps.append(["+", "Tree", {
                        "path": safe_text(folder),
                        "parent": safe_text("/".join(parts[:depth - 1])),
                        "rank": len(steps), "pad": INDENT * (depth - 1),
                        "text": safe_text(parts[depth - 1]), "folder": True, "to": "", "tip": ""}])
            steps.append(["+", "Tree", {
                "path": safe_text(path), "parent": safe_text("/".join(parts[:-1])),
                "rank": len(steps), "pad": INDENT * (len(parts) - 1),
                "text": safe_text(entry.name.rsplit("/", 1)[-1]), "folder": False,
                "to": self.view_url(pages, entry.name) if page else self.file_url(pages, path),
                "tip": f"{byte_count(entry.size)}, changed {when(entry.changed)}"}])
        if here is not None:
            steps.append(["+", "Here", {"path": safe_text(here + PAGE_SUFFIX)}])
        return steps

    def _recent(self, pages: Pages) -> list:
        """The wiki's last changes, newest first, each linking to its page, while it's
        there."""
        steps: list = []
        for n, change in enumerate(self.wiki.changes(limit=RECENT_SHOWN)):
            target = change.to if change.op == "move" and change.to else change.page
            there = change.op != "delete" and self._is_page(target)
            moved = f" → {change.to}" if change.op == "move" and change.to else ""
            steps.append(["+", "Recent", {
                "n": n, "text": safe_text(f"{when(change.when)} {change.op} {change.page}{moved}, "
                                          f"by {change.who}"),
                "to": self.view_url(pages, target) if there else ""}])
        return steps

    def _is_page(self, name: str) -> bool:
        try:
            return os.path.isfile(self.wiki._page_path(check_name(name)))
        except WikiError:
            return False

    def found(self, pages: Pages, query: str) -> list:
        """What a search for ``query`` found, as the view's search asks for it: each page
        whose name holds it, then each line that does, with its page, as Found; and, for
        the query, how many, as FoundAll."""
        matches = self.wiki.search(query, limit=FOUND_SHOWN) if query.strip() else []
        steps: list = [["+", "Found", {
            "n": n, "to": self.view_url(pages, match.page),
            "text": safe_text(f"{match.page}:{match.line}: {match.text}" if match.line
                              else match.page)}] for n, match in enumerate(matches)]
        steps.append(["+", "FoundAll", {"query": query, "count": len(matches)}])
        return steps

    def diff(self, change: str) -> list:
        """The diff of a change, ``BEFORE-AFTER``, its revisions, ``none`` for no page, as a
        page's history asks for it: as Diff, or why not, as DiffFailed."""
        before, _, after = change.partition("-")
        if not (_REVISION.match(before) and _REVISION.match(after)):
            return [["+", "DiffFailed", {"id": change, "why": "that isn't a change's revisions"}]]
        try:
            text = revision_diff(self.wiki, None if before == "none" else before,
                                 None if after == "none" else after)
        except WikiError as exc:
            return [["+", "DiffFailed", {"id": change, "why": safe_text(str(exc))}]]
        if len(text) > DIFF_CUT:
            text = text[:DIFF_CUT] + "\n… the rest is cut here"
        return [["+", "Diff", {"id": change, "text": safe_text(text or "Its text didn't change."),
                               "diff": bool(text)}]]

    # Plain pages, and attachments.

    def plain(self, pages: Pages, path: str) -> Response:
        """Page ``path``'s plain page; else attachment ``path``; the list of pages, for
        ""."""
        if not path.strip("/"):
            return self._listing(pages)
        try:
            page = self.wiki.read(path)
        except NoPage:
            page = None
        except WikiError as exc:
            return pages.not_found(str(exc))
        if page is not None:
            return pages.document(f"{page.name} · wiki", [
                ("contexts", pages.url()), ("wiki", self.plain_url(pages)), (page.name, None)],
                f"<h1>{h(page.name)}</h1>\n<p><a href=\"{h(self.view_url(pages, page.name))}\">"
                f"In the glui view</a>, with its links. Changed {h(when(page.changed))}; "
                f"{h(byte_count(page.size))}.</p>\n<pre>{h(page.text)}</pre>\n")
        return self.attachment(pages, path)

    def _listing(self, pages: Pages) -> Response:
        def url(entry) -> str:  # a page's plain page, or an attachment
            return (self.plain_url if entry.kind == "page" else self.file_url)(pages, entry.name)

        rows = "".join(
            f'<li><a href="{h(url(entry))}">{h(entry.name)}</a>'
            f" <span class=note>{h(entry.kind)}, {h(byte_count(entry.size))}</span></li>\n"
            for entry in self.wiki.tree())
        return pages.document("wiki", [("contexts", pages.url()), ("wiki", None)], (
            f"<h1>The wiki</h1>\n<p>{h(shown_path(self.wiki.root))}/; "
            f'<a href="{h(self.view_url(pages))}">in the glui view</a>.</p>\n'
            + (f"<ul>\n{rows}</ul>\n" if rows else "<p>It has no pages yet.</p>\n")))

    def attachment(self, pages: Pages, path: str) -> Response:
        """Attachment ``path``: an image, by its first bytes, as one; an SVG, in a
        sandbox; anything else to download."""
        try:
            name = check_name(path, "file")
        except WikiError as exc:
            return pages.not_found(str(exc))
        where = self.wiki.root.joinpath(*name.split("/"))
        root = os.path.realpath(self.wiki.root)
        real = os.path.realpath(where)
        if not real.startswith(root.rstrip(os.sep) + os.sep):
            return pages.not_found(f"There's no page or file {name!r} in the wiki.")
        try:
            info = os.stat(real)
            if not stat.S_ISREG(info.st_mode):
                raise FileNotFoundError(real)
            if info.st_size > MAX_FILE_BYTES:
                return pages.not_found(f"{name!r} is {byte_count(info.st_size)}, more than the "
                                       f"{byte_count(MAX_FILE_BYTES)} that the wiki sends.")
            with open(real, "rb") as file:
                data = file.read(MAX_FILE_BYTES + 1)
        except OSError:
            return pages.not_found(f"There's no page or file {name!r} in the wiki.")
        kind = file_type(data[:4096], name)
        if kind.startswith("image/"):
            return Response(200, content_type=kind, raw=data,
                            csp=SVG_CSP if kind == "image/svg+xml" else FILE_CSP)
        last = _quoted(name.rsplit("/", 1)[-1]).replace("/", "%2F")
        return Response(200, content_type="application/octet-stream", raw=data, csp=FILE_CSP,
                        headers=[("Content-Disposition", f"attachment; filename*=UTF-8''{last}")])


class _Roots:
    """The node's roots, read once, when a page's links or history first need them: to
    find one by a link's name, and a call's line in one's log."""

    def __init__(self, pages: Pages) -> None:
        self.pages = pages
        self._contexts: Optional[List[Context]] = None

    @property
    def contexts(self) -> List[Context]:
        if self._contexts is None:
            self._contexts = self.pages.roots.contexts()
        return self._contexts

    def find(self, name: str) -> Tuple[Optional[Context], str]:
        """The root that a link names: by its label, its number, the start of its key,
        or its name; else None, and why."""
        name = name.strip()
        if not name:
            return None, "a link to a context needs its name, as context:feat-1"
        if "/" in name:
            return None, f"{name!r} names a remote node's context, which a link can't reach yet"
        tests = (lambda context: context.label == name, lambda context: context.id == name,
                 lambda context: (name.startswith("context_") and len(name) >= 12
                                  and context.key.startswith(name)),
                 lambda context: context.name == name)
        for test in tests:
            matched = [context for context in self.contexts if test(context)]
            if len(matched) == 1:
                return matched[0], ""
            if matched:
                shown = ", ".join(context.label for context in matched[:4])
                return None, (f"{name!r} names {len(matched)} root contexts here: {shown}"
                              + (", …" if len(matched) > 4 else ""))
        return None, f"no root context here is named {name!r}"

    def call(self, pages: Pages, change: Change) -> Tuple[str, str]:
        """The call that made ``change``, in words, and the URL of its line in its
        context's log: ``("", "")`` while that context isn't one of this node's roots, or
        the call's line isn't in its log."""
        key, call = change.by.get("context"), change.by.get("call")
        if not isinstance(key, str) or not isinstance(call, str):
            return "", ""
        context = next((each for each in self.contexts if each.key == key), None)
        if context is None:
            return "", ""
        try:
            line = context.refresh().index.call_lines.get(call)
        except OSError:
            return "", ""
        if line is None:
            return "", ""
        return f"its call, line {line} of {context.label}", WikiView.log_url(pages, context,
                                                                             f"L{line}")


__all__ = ["FILE_CSP", "MAX_FILE_BYTES", "SVG_CSP", "WikiView", "split_front"]
