"""The glui view: the node's root contexts, in glui's widgets, in a browser; the node
server's pages, at ``/TOKEN/``, which took the place of its plain pages (``pages.py``),
under ``/TOKEN/legacy/`` since.

Its two pages, ``/TOKEN/`` for the roots and ``/TOKEN/c/N`` for root
N's log, each load glui's scripts and stylesheets, and the program that shows
them, ``lem/contexts.lem`` compiled, from ``_pythia_ui/`` beside the package
(``Files``), at ``/TOKEN/lem/files/NAME``. Each also names what a page with
tabs needs: the index's facts, where a root's tab finds its log's URLs,
``/TOKEN/lem/tab/N``, and, for a log, the tab that it opens. What the pages ask for
is under ``/TOKEN/lem/``, where the pages themselves were before, whose addresses
there lead to theirs now (``moved``). A page's facts
come as JSON steps (``_pythia_ui/src/lem/host.rs``), from
``/TOKEN/lem/facts/`` and ``/TOKEN/lem/facts/c/N``: for a log, its turns, each
with the line where it starts, and its last rows. A log's rows are its
messages, each with its text; its compactions and icron's wake-ups, each with
its item, which folds; and its runs, the other items between two of those
within a turn, each with what's in it. More rows come as either end of those
on the page comes near the screen,
from ``/TOKEN/lem/rows/N/before/LINE`` and ``/TOKEN/lem/rows/N/after/LINE``,
so that a page holds what's been scrolled through, and those around a line
that the page jumps to, from ``/TOKEN/lem/rows/N/around/LINE``; a run's items
when it's opened, from ``/TOKEN/lem/run/N/LINE``; and an item's body when its
entry opens, from ``/TOKEN/lem/body/N/LINE``. A log that grows says so, to a
page that asks every few seconds what it gained since it had LINES lines, from
``/TOKEN/lem/grow/N/GENERATION/LINES``: its length, and the turns that
changed; its later rows then come as others do, the run that it ended with
whole, if it went on. A log's facts hold the lines starred in it, which a page
sets or clears at ``/TOKEN/lem/stars/N``, and the server keeps by the root's
key (``store.py``); and the pins of its page's panel: each line starred, and
the user's messages that a starred answer answers, which come anew from
``/TOKEN/lem/pins/N`` once a star changes. The index's facts and a log's say
what each context is doing, for the dot before it, and whether its user is
away (``activity.py``); a log's, where its context works, as its CLI last said
in its save's lock; and so does each answer to what a log gained, since a
context may change without a line. After this node's roots, the index's facts hold each remote node's
(``remote.py``): a row for the node, which says how many roots it has, or why
it can't be reached, then its roots, as its own index gives them, by ids of
their own, as ``NAME/ID``, linking through this server. The index's facts give
each of this node's roots its label and tags, as the store keeps them by its
key, which a page sets at ``/TOKEN/lem/roots/N``, as each root's facts say,
and each tag in use, with how many roots have it, by which the index groups
them; a log's title, and its tab's, end with its label. An item's label and
gist are those of the server's plain pages, and its body holds what they show
for it (``pages.Renderer``), as text, cut as they cut it. Every text is as
pythia's terminal shows it, each character to escape as its code point.

The view's pages have a content security policy of their own, which runs
the server's scripts, styles and fetches, and nothing else; its facts,
bodies and files allow nothing.

With the node's wiki, ``/TOKEN/w/PATH`` is a page of the view that opens
wiki page PATH in a tab of the wiki's, or shows the tab that has it, which a
program of its own shows, ``lem/wiki.lem``, from its facts at
``/TOKEN/lem/facts/w/PATH``, each page with its links resolved, its backlinks
and its history, beside the wiki's tree, its recent changes and a search
(``wikiview.py``). Each page of the view then names what a tab of the wiki's
needs, and draws images from this server too; the server's store keeps the
wiki's tabs, each with its page and its history (``wiki-tabs``); its attachments
come from ``/TOKEN/lem/wfile/PATH`` (``WikiView.attachment``). The index
links to the wiki's start page. A log's formatted messages resolve their [[links]]
from this node's wiki root, in each chunk's Message facts.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from .._cli_editor import safe_text
from ..display import _format_byte_count as byte_count
from ..loop.icron import WAKE_HEADER
from .._save_lock import last
from .activity import GRAY, away, doing
from .contexts import Context, content_text, message_content, parse, shown_path
from .store import Store
from .pages import (CUT, GIST_CHARS, TITLE_CHARS, Block, Fold, Inline, Line, Note, Pages,
                    Renderer, Response, cut, gist, h, hidden, when)
from .wikiview import WikiView
from ..wiki import START_PAGE, Wiki, WikiError, check_name

# _pythia_ui/ in the checkout that holds the package: pythia's installs are
# editable, so it's always there.
UI_DIRECTORY = Path(__file__).resolve().parents[3] / "_pythia_ui"
# The view's files: each name in its URL, and its path in _pythia_ui/.
FILES = {
    "lem.js": "src/lem/lem.js",
    "glem.js": "src/glem/glem.js",
    "glui.js": "src/glui/glui.js",
    "contexts.js": "web/contexts.js",
    "glui.css": "web/glui.css",
    "native.css": "web/native.css",
    "contexts.css": "web/contexts.css",
    # contexts.js fetches these beside itself.
    "compiled/contexts.json": "web/compiled/contexts.json",
    "compiled/tabs.json": "web/compiled/tabs.json",
    "compiled/wiki.json": "web/compiled/wiki.json",
    "compiled/theme-dark.json": "web/compiled/theme-dark.json",
    "compiled/theme-light.json": "web/compiled/theme-light.json",
}
TYPES = {".js": "text/javascript", ".css": "text/css", ".json": "application/json"}
SCRIPTS = ("lem.js", "glem.js", "glui.js", "contexts.js")
STYLESHEETS = ("glui.css", "native.css", "contexts.css")
# The view's pages run this server's scripts, styles and fetches, and draw images from
# data: URLs alone, such as Prose's figures of SVG (glui.js); its data, nothing at all.
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# With the node's wiki, a page of the view draws images from this server too: the
# wiki's attachments, in its tabs.
WIKI_CSP = PAGE_CSP.replace("img-src data:", "img-src 'self' data:")
DATA_CSP = "default-src 'none'; frame-ancestors 'none'"
# Why a node shows no wiki: the node server finds it as the CLI does.
NO_WIKI = "This node server has no wiki: $PYTHIA_WIKI is none."
# An item's tone, by its kind's class on the plain pages; any other is Dim. But for one of
# these types, which is read as a message is, and which would be Dim by its class: reasoning,
# and a compaction.
TONES = {"user": "User", "assistant": "Assistant", "tool": "Tool", "tool err": "Error",
         "err": "Error"}
TYPE_TONES = {"reasoning": "Normal", "context_prefix": "Normal", "context_compaction": "Normal",
              "opaque_compaction": "Normal"}
# How far back a result's body looks for its call, which may make it a diff.
CALL_LINES = 64
# A line's number in a body's URL, and a turn's in a turn's.
_LINE = re.compile(r"[1-9][0-9]{0,11}\Z")
_WHOLE = re.compile(r"(?:0|[1-9][0-9]{0,11})\Z")
# About how many rows a stretch of a log holds that the view sends at once:
# it ends where a row ends.
CHUNK_ROWS = 200
# A message shows whole, but for one of more than this many characters, which
# is cut there, and which its line's page shows whole; an item's body is cut
# as the plain pages cut it.
MESSAGE_CUT = 100_000
# A run's summary names this many tools at most.
SUMMARY_TOOLS = 3
# The lines that are rows alone and show open by default: a user's message, the
# assistant's, and update_plan tool calls; plus compactions (which fold), standing
# between the runs before them and after them.
_TALK = (("message", "user"), ("message", "assistant"), ("tool_call", "update_plan"))
_COMPACTIONS = frozenset(("context_prefix", "context_compaction", "opaque_compaction",
                          "compaction_metadata"))
# How icron's wake-ups start (Wakeup.text): user messages whose rows are rows alone,
# whose items fold, as a compaction's do.
_WAKE = WAKE_HEADER + " at "


def _alone(kind) -> bool:
    """Whether a line of ``kind``, as the index gives it, is a row alone (``spans``)."""
    return kind in _TALK or kind[0] in _COMPACTIONS


def woke(record: dict) -> bool:
    """Whether ``record`` is one of icron's wake-ups: a user message that starts with
    its header and the time."""
    return (record.get("type") == "message" and record.get("role") == "user"
            and content_text(message_content(record)).startswith(_WAKE))


def moved(rest: str) -> bool:
    """Whether ``rest``, a path past ``/TOKEN/lem/``, is the address that one of the view's
    pages had there (``View.page``), before they took the plain pages' place: the roots',
    "", a log's, ``c/N``, or a page of the wiki's, ``w/PATH``; which the server sends on to
    the same path past the token."""
    what, _, name = rest.partition("/")
    return not rest or (what == "c" and bool(name)) or what == "w"


class Files:
    """The view's files, by name (``FILES``), read from ``directory`` for each request, so
    that an edit shows at the next reload; no other file, and no path from a URL."""

    def __init__(self, directory=UI_DIRECTORY) -> None:
        self.directory = Path(directory)

    def missing(self) -> List[str]:
        """The files that the view needs and that aren't there, by their paths."""
        return [path for path in FILES.values() if not (self.directory / path).is_file()]

    def get(self, name: str) -> Optional[Response]:
        """File ``name``, with its type; None if it isn't one of the view's, or can't be read."""
        path = FILES.get(name)
        if path is None:
            return None
        try:
            text = (self.directory / path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return Response(200, text, content_type=TYPES[Path(path).suffix], csp=DATA_CSP)


def _steps(steps: list) -> Response:
    return Response(200, json.dumps(steps, ensure_ascii=False, separators=(",", ":")),
                    content_type="application/json", csp=DATA_CSP)


def _plain(status: int, text: str) -> Response:
    return Response(status, text + "\n", content_type="text/plain", csp=DATA_CSP)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def turn_label(name: str, count: int) -> str:
    """A turn's label: its name and how many items it has, ``Turn 12 · 51 items``."""
    return f"{name} \u00b7 {count:,} item{'' if count == 1 else 's'}"


def _more_label(more: int) -> str:
    return f"Show all (+{more:,} character{'' if more == 1 else 's'})"


def body_parts(renderer: Renderer, parts) -> Tuple[List[Tuple[str, bool]], int]:
    """An item's parts as (text, diff) pairs, cut at ``renderer.cut``, plus the
    total number of omitted characters across cut blocks (0 if nothing was cut).

    A fold's parts are unwrapped without its summary. The items that a context
    prefix keeps (a Nest) show nothing, as in the CLI.
    """
    found: List[Tuple[str, bool]] = []
    more = 0
    for part in parts:
        if isinstance(part, Block):
            text = part.text
            if renderer.cut is not None and len(text) > renderer.cut:
                prefix = text[:renderer.cut]
                marker = "\u2026" if prefix.endswith("\n") else "\n\u2026"
                found.append((prefix + marker, part.diff))
                more += len(text) - renderer.cut
            else:
                found.append((text, part.diff))
        elif isinstance(part, (Inline, Note, Line)):
            if part.text.strip():
                found.append((part.text, False))
        elif isinstance(part, Fold):
            nested, nested_more = body_parts(renderer, part.parts)
            found.extend(nested)
            more += nested_more
    return found, more


def texts(renderer: Renderer, parts) -> List[Tuple[str, bool]]:
    """An item's parts as its body's texts, each with whether it's a diff."""
    return body_parts(renderer, parts)[0]


def item(renderer: Renderer, line: int, run: int, record: dict) -> Optional[dict]:
    """Line ``line``'s Item, in the run that starts at line ``run``: its tone, label and
    gist, and whether it has a body, which it has unless its gist is all of it, on one
    line. None for a line that shows nothing.

    A message has no gist of its own: its gist is its text, on one line, cut.
    """
    shown = renderer.shown(record)
    if shown is None:
        return None
    body, more = body_parts(renderer, shown.parts)
    line_gist = gist(record) or (cut(_one_line(body[0][0]), GIST_CHARS) if body else "")
    whole = not more and len(body) == 1 and not body[0][1] and body[0][0].strip() == line_gist
    tone = TYPE_TONES.get(record.get("type")) or TONES.get(shown.css, "Dim")
    return {"line": line, "run": run, "tone": tone,
            "label": safe_text(shown.label), "gist": safe_text(line_gist),
            "body": bool(body) and not whole}


def spans(context: Context, start: int, forward: bool, most: Optional[int] = None
          ) -> Tuple[int, int, List[Tuple[int, int]]]:
    """Up to about ``most`` of ``context``'s rows, ``CHUNK_ROWS`` by default, from line
    ``start`` (from 0), forward or back, in order, stopping where a row ends: a user's or the
    assistant's message is a row alone, and so is a compaction, and the other lines that
    show, from one of those to the next within a turn, are a run. Each row is its first and
    last lines, from 0; and the lines that the rows cover, from 0, as a range, hold those
    that show nothing too, and, at an end of the log, the lines before its first row or after
    its last."""
    index = context.index
    most = CHUNK_ROWS if most is None else most
    found: List[Tuple[int, int]] = []
    run: Optional[List[int]] = None  # the run being gathered: its ends, and its turn
    line = start
    while 0 <= line < len(index):
        kind = index.kind(line)
        if not hidden(kind[0]):
            talk = _alone(kind)
            turn = context.turn_of(line)
            if run is not None and (talk or run[2] != turn):
                found.append((min(run[0], run[1]), max(run[0], run[1])))
                run = None
            if run is None:
                if len(found) >= most:
                    break
                if talk:
                    found.append((line, line))
                else:
                    run = [line, line, turn]
            else:
                run[1] = line
        line += 1 if forward else -1
    if run is not None:
        found.append((min(run[0], run[1]), max(run[0], run[1])))
    if forward:
        return start, line, found
    found.reverse()
    return line + 1, start + 1, found


def around(context: Context, at: int) -> Tuple[int, int, List[Tuple[int, int]]]:
    """About ``CHUNK_ROWS`` of ``context``'s rows around line ``at`` (from 0), as ``spans``
    gives them: half of them before the row that holds it, whole, and the rest from that
    row on."""
    back = spans(context, at, False, 1)[2]
    start = back[0][0] if back else at
    low, _, before = spans(context, start - 1, False, CHUNK_ROWS // 2) if start > 0 \
        else (start, start, [])
    _, high, after = spans(context, start, True, CHUNK_ROWS - len(before))
    return low, high, before + after


def summary(context: Context, first: int, last: int) -> str:
    """What the run of lines ``first`` to ``last`` (from 0) of ``context``'s log holds, such
    as ``9 tool calls (7 exec_command, 2 apply_patch) | 2 reasoning``."""
    index = context.index
    calls: Dict[str, int] = {}
    results = reasoning = other = 0
    for offset, raw in enumerate(index.read(first, last + 1)):
        kind = index.kind(first + offset)[0]
        if hidden(kind):
            continue
        if kind in ("tool_call", "user_tool_call", "model_tool_call"):
            record = parse(raw)
            call = record.get("call") if kind == "user_tool_call" else record
            name = call.get("name") if isinstance(call, dict) else None
            named = isinstance(name, str) and name.strip()
            name = safe_text(_one_line(name)) if named else "a tool"
            calls[name] = calls.get(name, 0) + 1
        elif kind in ("tool_result", "user_tool_result", "model_tool_result"):
            results += 1
        elif kind == "reasoning":
            reasoning += 1
        else:
            other += 1
    parts = []
    total = sum(calls.values())
    if total:
        named = sorted(calls.items(), key=lambda pair: (-pair[1], pair[0]))
        tools = ", ".join(f"{count} {name}" for name, count in named[:SUMMARY_TOOLS])
        more = ", \u2026" if len(named) > SUMMARY_TOOLS else ""
        parts.append(f"{total} tool call{'' if total == 1 else 's'} ({tools}{more})")
    elif results:
        parts.append(f"{results} tool result{'' if results == 1 else 's'}")
    if reasoning:
        parts.append(f"{reasoning} reasoning")
    if other:
        parts.append(f"{other} other")
    return " | ".join(parts) or "nothing that shows"


class View:
    """The view's pages, past the token (``page``), and what they ask for, past
    ``/TOKEN/lem/`` (``respond``), on the server's pages (``pages.Pages``); and, with
    ``wiki``, the wiki's (``wikiview.py``)."""

    def __init__(self, files: Optional[Files] = None, store: Optional[Store] = None,
                 wiki: Optional[Wiki] = None) -> None:
        self.files = Files() if files is None else files
        self.store = store
        self.wiki = None if wiki is None else WikiView(wiki)

    def page(self, pages: Pages, rest: str) -> Optional[Response]:
        """The view's page whose path past the token is ``rest``, percent-decoded: the
        roots', for ""; root N's log, ``c/N``; and, with the node's wiki, a page of the
        wiki's, ``w/PATH``. None for any other path."""
        what, _, name = rest.partition("/")
        if not rest:
            return self._page(pages, "root contexts", f"{pages.base}/lem/facts/")
        if what == "c" and name:
            return self._log_page(pages, name)
        if what == "w":
            return self._wiki(pages, what, name)
        return None

    def respond(self, pages: Pages, rest: str) -> Response:
        """What the view's pages ask for, ``rest`` being its path past ``/TOKEN/lem/``,
        percent-decoded: facts, rows, runs, bodies, files and the like."""
        what, _, name = rest.partition("/")
        if what == "facts" and not name:
            return _steps(self.index_facts(pages))
        if what in ("wfound", "wdiff", "wfile") or (what == "facts" and (
                name == "w" or name.startswith("w/"))):
            return self._wiki(pages, what, name)
        if what == "facts" and name.startswith("c/"):
            facts = self.log_facts(pages, name[2:])
            return _plain(404, "There's no such root context here.") if facts is None \
                else _steps(facts)
        if what == "rows":
            cid, _, rest = name.partition("/")
            way, _, line = rest.partition("/")
            return self.rows(pages, cid, way, line)
        if what == "run":
            cid, _, line = name.partition("/")
            return self.run(pages, cid, line)
        if what == "pins":
            return self.pins(pages, name)
        if what == "tab":
            return self.tab(pages, name)
        if what == "grow":
            cid, _, rest = name.partition("/")
            generation, _, lines = rest.partition("/")
            return self.grow(pages, cid, generation, lines)
        if what == "body":
            cid, _, line = name.partition("/")
            return self.body(pages, cid, line)
        if what == "files":
            return self.files.get(name) or _plain(404, "The glui view has no such file.")
        return pages.not_found("The node server has no such page.")

    # The wiki.

    def _wiki(self, pages: Pages, what: str, name: str) -> Response:
        """A page of the wiki's in the view, ``w``; its facts, ``facts``, of ``w/PATH``; a
        search's, ``wfound``, of ``=TEXT``; a change's diff, ``wdiff``; or an attachment,
        ``wfile``, of PATH."""
        if self.wiki is None:
            if what == "w":
                return pages.not_found(NO_WIKI)
            return _plain(404, NO_WIKI)
        if what == "w":
            return self._wiki_page(pages, name)
        if what == "facts":
            return _steps(self.wiki.facts(pages, name[2:]))
        if what == "wfound":
            return _steps(self.wiki.found(pages, name[1:] if name.startswith("=") else name))
        if what == "wfile":
            return self.wiki.attachment(pages, name)
        return _steps(self.wiki.diff(name))

    def _wiki_page(self, pages: Pages, name: str) -> Response:
        """A page of the view that opens wiki page ``name``, or the start page for none, in
        a tab of the wiki's, or shows the tab that has it (``data-wopen``); one that can't
        be a page's name isn't found."""
        try:
            path = check_name(name.strip().strip("/") or START_PAGE)
        except WikiError as exc:
            return pages.not_found(str(exc))
        quoted = quote(path.encode("utf-8", "surrogateescape"), safe="/")
        return self._page(pages, f"{path} · wiki", f"{pages.base}/lem/facts/w/{quoted}",
                          plain=WikiView.plain_url(pages, path), more={"wopen": path})

    def wiki_plain(self, pages: Pages, name: str) -> Response:
        """``/TOKEN/w/PATH``: a page of the wiki's, plain; else an attachment; the wiki's
        pages, listed, for none."""
        if self.wiki is None:
            return pages.not_found(NO_WIKI)
        return self.wiki.plain(pages, name)

    # The pages.

    def _page(self, pages: Pages, title: str, facts: str, body: Optional[str] = None, *,
              rows: Optional[str] = None, run: Optional[str] = None,
              grow: Optional[str] = None, stars: Optional[str] = None,
              pins: Optional[str] = None, plain: Optional[str] = None,
              opens: Optional[str] = None, more: Optional[Dict[str, str]] = None) -> Response:
        """A page of the view: the URLs of its facts, its rows before a line, after one and
        around one (``rows``, with ``{way}`` for ``before``, ``after`` or ``around``), its
        runs' items, its bodies, what its log gained since it had ``{lines}`` lines
        (``grow``), where it keeps a star (``stars``) and its panel's pins (``pins``); the
        settings that the server keeps for the view (``store.py``); for its tabs, the URLs
        of the index's facts, of a context's tab (``tab``) and its page, by its number, and
        of the view's first page; the tab that it opens (``opens``), a log's; with the
        node's wiki, what a tab of the wiki's needs: the address of a page of the wiki's,
        with ``{path}``, and the URLs of its facts, of a search's, with ``{text}``, of a
        change's diff, with ``{id}``, and of the store's file of the wiki's tabs, as well as
        a policy that draws images from this server (``WIKI_CSP``); what it loads; and,
        for a browser without script, a link to the same in the plain pages, ``plain``.
        ``more`` gives more of its attributes, each ``data-NAME``."""
        missing = self.files.missing()
        if missing:
            return pages.not_found(f"The glui view needs files that aren't in "
                                   f"{shown_path(self.files.directory)}/: "
                                   f"{', '.join(missing)}; the plain pages, at "
                                   f"{pages.plain}/, need none.")
        files = f"{pages.base}/lem/files/"
        home = f"{h(pages.base)}/"
        lem = f"{home}lem/"
        plain = f"{pages.plain}/" if plain is None else plain
        data = (f' data-facts="{h(facts)}" data-store="{lem}store/session"'
                f' data-index="{lem}facts/" data-tab="{lem}tab/{{id}}"'
                f' data-log="{home}c/{{id}}" data-home="{home}" data-plain="{h(plain)}"'
                + ("" if opens is None else f' data-open="{h(opens)}"'))
        csp = PAGE_CSP
        if self.wiki is not None:
            data += (f' data-wiki="{home}w/{{path}}" data-wfacts="{lem}facts/w/{{path}}"'
                     f' data-wfound="{lem}wfound/={{text}}" data-wdiff="{lem}wdiff/{{id}}"'
                     f' data-wtabs="{lem}store/wiki-tabs"')
            csp = WIKI_CSP
        data += "".join(f' data-{name}="{h(value)}"' for name, value in (more or {}).items())
        if rows is not None:
            data += "".join(f' data-{way}="{h(rows.replace("{way}", way))}"'
                            for way in ("before", "after", "around"))
        data += ("" if run is None else f' data-run="{h(run)}"') + (
            "" if body is None else f' data-body="{h(body)}"') + (
            "" if grow is None else f' data-grow="{h(grow)}"') + (
            "" if stars is None else f' data-stars="{h(stars)}"') + (
            "" if pins is None else f' data-pins="{h(pins)}"')
        return Response(200, (
            f"<!doctype html>\n<html lang=en{data}>\n<head>\n<meta charset=utf-8>\n"
            '<meta name=viewport content="width=device-width, initial-scale=1">\n'
            "<meta name=referrer content=no-referrer>\n"
            f"<title>{h(title)} · node</title>\n"
            + "".join(f'<link rel=stylesheet href="{h(files + name)}">\n' for name in STYLESHEETS)
            + "</head>\n<body>\n"
            + f'<noscript><p>The glui view runs in JavaScript; <a href="{h(plain)}">the plain '
            "pages</a> need none.</p></noscript>\n"
            + "".join(f'<script src="{h(files + name)}"></script>\n' for name in SCRIPTS)
            + "</body>\n</html>\n"), csp=csp)

    def _log_page(self, pages: Pages, cid: str) -> Response:
        context = pages.roots.get(cid)
        if context is None:
            entry = pages.roots.entry(cid)
            if entry is not None and entry.first is not None:  # another number of a root
                return Response(303, location=f"{pages.base}/c/{entry.first}")
            return pages.context(cid, {})  # why there's no such root here
        urls = self._log_urls(pages, context)
        rows = urls["before"].replace("/before/", "/{way}/")
        return self._page(pages, self._title(context), urls["facts"], urls["body"], rows=rows,
                          run=urls["run"], grow=urls["grow"], stars=urls["stars"],
                          pins=urls["pins"], plain=urls["plain"], opens=context.id)

    @staticmethod
    def _log_urls(pages: Pages, context: Context) -> Dict[str, str]:
        """The URLs of root ``context``'s log, as its page names them: its facts, its rows
        before a line, after one and around one, its runs' items, its bodies, what it gained
        since it had ``{lines}`` lines, its stars, its pins, and its plain page."""
        number = quote(context.id)
        try:
            generation = context.refresh().index.generation
        except OSError:
            generation = 0  # its facts say why; growing, it asks again
        lem = f"{pages.base}/lem"
        return {"facts": f"{lem}/facts/c/{number}",
                **{way: f"{lem}/rows/{number}/{way}/{{line}}"
                   for way in ("before", "after", "around")},
                "run": f"{lem}/run/{number}/{{run}}", "body": f"{lem}/body/{number}/{{line}}",
                "grow": f"{lem}/grow/{number}/{generation}/{{lines}}",
                "stars": f"{lem}/stars/{number}", "pins": f"{lem}/pins/{number}",
                "plain": f"{pages.plain}/c/{number}"}

    def tab(self, pages: Pages, cid: str) -> Response:
        """Root ``cid``'s tab, for a page of the view with tabs: its number, its title, and
        the URLs of its log, as its own page names them (``_log_urls``)."""
        context = pages.roots.get(cid)
        if context is None:
            return _plain(404, "There's no such root context here.")
        value = {"id": context.id, "title": safe_text(self._title(context)),
                 **self._log_urls(pages, context)}
        return Response(200, json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                        content_type="application/json", csp=DATA_CSP)

    # The facts.

    def index_facts(self, pages: Pages) -> list:
        """The roots, the last changed first, each with what the plain index shows, and a
        link to its log; a root that can't be read says so in its title."""
        roots = pages.roots
        found = roots.contexts()
        problems = {}
        for context in found:
            try:
                context.refresh()
            except OSError as exc:
                problems[context.id] = str(exc)
        title = roots.problem() or f"Root contexts in {shown_path(roots.path)}/"
        steps: list = [["+", "Page", {"title": safe_text(title)}],
                       ["+", "Nav", {"n": 0, "text": "Plain pages", "to": f"{pages.plain}/"}]]
        absent = len(roots.entries()) - len(found)
        if absent > 0:  # listed on the plain pages, with why
            steps.append(["+", "Nav", {"n": 1, "to": f"{pages.plain}/", "text": (
                "1 isn't where it's registered" if absent == 1
                else f"{absent} aren't where they're registered")}])
        if self.wiki is not None:
            steps.append(["+", "Nav", {"n": 2, "text": "Wiki",
                                       "to": WikiView.view_url(pages)}])
        ordered = sorted(found, key=lambda each: (-each.index.changed, each.number))
        said = self._roots()
        # The tags in use, by name, each with how many of the roots have it.
        tags: Dict[str, int] = {}
        for context in ordered:
            for tag in said.get(context.key, {}).get("tags", []):
                tags[tag] = tags.get(tag, 0) + 1
        steps.extend(["+", "Tag", {"name": tag, "rank": rank, "count": tags[tag]}]
                     for rank, tag in enumerate(sorted(tags)))
        for rank, context in enumerate(ordered):
            problem = problems.get(context.id)
            given = said.get(context.key, {"label": "", "tags": []})
            steps.append(["+", "Context", {
                "id": safe_text(context.label),
                "title": safe_text(f"can't read it: {problem}" if problem
                                   else cut(context.title(), TITLE_CHARS)),
                "model": safe_text(context.model or ""),
                "turns": 0 if problem else len(context.turns()),
                "lines": 0 if problem else len(context),
                "size": "?" if problem else byte_count(context.index.size),
                "changed": "?" if problem else when(context.index.changed),
                "rank": rank, "to": f"{pages.base}/c/{quote(context.id)}",
                "label": safe_text(given["label"]), "tags": " ".join(given["tags"]),
                "keep": "" if self.store is None else
                f"{pages.base}/lem/roots/{quote(context.id)}"}])
            steps.extend(["+", "Tagged", {"id": safe_text(context.label), "tag": tag}]
                         for tag in given["tags"])
            steps.extend(self.activity_facts(context, problem))
        rank = len(ordered)
        for listing in pages.listings():
            remote = self.remote_facts(listing, rank)
            rank = 1 + max(step[2]["rank"] for step in remote if "rank" in step[2])
            steps += remote
        return steps

    @staticmethod
    def remote_facts(listing, rank: int) -> list:
        """A remote node's row in the index, at ``rank``, then its roots, after it, as its own
        index gives them (``remote.listings``), by ids of their own, as ``NAME/ID``, and what
        each is doing; what isn't a root of its, linking through it, isn't shown. A root has
        the label that its node gives it, but neither its tags nor a way to keep them, here,
        until where they're kept is settled (decision 11 of the contexts view's plan). The
        node's row links to its view at ``lem/``, which is its view's index on a node of any
        version: one from before the view took the plain pages' place shows it there, and
        one since sends it on to its place."""
        node = listing.remote
        link_base = getattr(listing, "link_base", node.base)
        roots, busy, gone = listing.roots(), listing.doing(), listing.away()
        host = (node.hello or {}).get("host")
        title = listing.why or (f"{host if isinstance(host, str) else node.name}: "
                                f"{len(roots)} root context{'' if len(roots) == 1 else 's'}")
        steps = [["+", "Node", {"name": node.name, "rank": rank, "title": safe_text(title),
                                "reached": listing.why is None, "to": f"{link_base}/lem/"}]]
        for fields in roots:
            rank += 1
            mine = {name: value for name, value in fields.items() if name not in ("tags", "keep")}
            steps.append(["+", "Context", {**mine, "id": f"{node.name}/{fields['id']}",
                                           "rank": rank, "node": node.name}])
            for relation, found in (("Activity", busy), ("Away", gone)):
                if fields["id"] in found:
                    steps.append(["+", relation, {**found[fields["id"]],
                                                  "id": f"{node.name}/{fields['id']}"}])
        return steps

    @staticmethod
    def activity_facts(context: Context, problem: Optional[str] = None) -> list:
        """What ``context`` is doing, for the dot before it (``doing``): an Activity, by
        its label, gray, with why, for a context that can't be read; and whether its
        user is away, an Away, as its CLI says, or ""."""
        hue, why, owner = (GRAY, f"Unknown: it can't be read: {problem}", None) \
            if problem else doing(context)
        name = safe_text(context.label)
        return [["+", "Activity", {"id": name, "hue": hue, "why": safe_text(why)}],
                ["+", "Away", {"id": name, "text": away(owner)}]]

    @staticmethod
    def workdir_facts(context: Context) -> list:
        """Where ``context`` works, as the CLI that holds its lock says, or the last one
        said: a Workdir, by its label, with the path as the plain pages show one; none
        until a CLI says it."""
        try:
            cwd = (last(context.private) or {}).get("cwd")
        except OSError:
            cwd = None
        return [] if not cwd else [["+", "Workdir", {"id": safe_text(context.label),
                                                   "path": safe_text(shown_path(cwd))}]]

    def log_facts(self, pages: Pages, cid: str) -> Optional[list]:
        """Root ``cid``'s log: its length; its turns (``turn_facts``); and its last rows
        (``chunk``). None if there's no such root here, or its log can't be read."""
        context = pages.roots.get(cid)
        if context is None:
            return None
        try:
            context.refresh()
            number = quote(context.id)
            index = context.index
            with index.lock:
                steps: list = [
                    ["+", "Page", {"title": safe_text(self._title(context)),
                                   "items": f"{pages.plain}/c/{number}?line=",
                                   "turns": f"{pages.plain}/c/{number}?turn=",
                                   "first": 1, "id": safe_text(context.label)}],
                    *self.activity_facts(context),
                    *self.workdir_facts(context),
                    ["+", "Length", {"lines": len(index)}],
                    *(["+", "Stars", {"line": line}] for line in self._stars(context)),
                    *self.pin_facts(pages, context),
                    ["+", "Nav", {"n": 0, "text": "Root contexts", "to": f"{pages.base}/"}],
                    ["+", "Nav", {"n": 1, "text": "Plain pages",
                                  "to": f"{pages.plain}/c/{number}"}]]
                steps.extend(self.turn_facts(context, 0))
                steps.extend(self.chunk(pages, context, *spans(context, len(index) - 1, False)))
        except OSError:
            return None
        if self.wiki is not None:
            self.wiki.link_messages(pages, steps)
        return steps

    def pin_facts(self, pages: Pages, context: Context) -> list:
        """A Pin for each line starred in ``context``'s log, for the page's panel, with its
        turn, tone, label and gist, as an item has them; and for a starred answer, the
        assistant's, one for each of the user's messages before it in its turn, which it
        answers; once for each line, in order. Holds the index's lock."""
        index = context.index
        pinned: Dict[int, int] = {}  # line, from 1: its turn
        for line in self._stars(context):
            if line > len(index):
                continue
            turn = context.turn_of(line - 1)
            pinned[line] = turn
            if index.kind(line - 1) == ("message", "assistant"):
                start = context.turn_range(turn)[0]
                pinned.update((each + 1, turn) for each in range(start, line - 1)
                              if index.kind(each) == ("message", "user"))
        renderer = pages._renderer(context, fold=frozenset())
        steps: list = []
        for line in sorted(pinned):
            fact = item(renderer, line, 0, context.records(line - 1, line)[0][1])
            if fact is not None:
                steps.append(["+", "Pin", {"line": line, "turn": pinned[line],
                                           "tone": fact["tone"], "label": fact["label"],
                                           "gist": fact["gist"]}])
        return steps

    def _stars(self, context: Context) -> List[int]:
        """The lines starred in ``context``'s log, as the store keeps them by its key."""
        return [] if self.store is None else self.store.read("stars").get(context.key, [])

    def _roots(self) -> Dict[str, dict]:
        """Each root's label and tags, as the store keeps them by its key."""
        return {} if self.store is None else self.store.read("roots")

    def _title(self, context: Context) -> str:
        """``context``'s name, as its log's page and tab say it: its label, such as
        ``ui-0 (10)``, and then the label that it's given, if it's given one."""
        given = self._roots().get(context.key, {}).get("label", "")
        return f"{context.label} · {given}" if given else context.label

    def turn_facts(self, context: Context, since: int) -> list:
        """A Turn for each of ``context``'s turns, with how many items it shows and the line
        where it first shows, "The start" for the lines before the first; from the turn
        before the one that line ``since - 1`` (from 0) is in, as the turns that lines
        added from line ``since`` on may change: the last, and those that they start.
        Holds the index's lock."""
        index = context.index

        def shown(start: int, stop: int) -> List[int]:
            return [line for line in range(start, stop) if not hidden(index.kind(line)[0])]

        steps: list = []
        starts = context.turns()
        least = max(0, context.turn_of(since - 1) - 1) if since > 0 else 0
        first = starts[0] if starts else len(index)
        if first > 0 and least == 0:
            lines = shown(0, first)
            steps.append(["+", "Turn", {
                "n": 0, "label": turn_label("The start", len(lines)), "title": "",
                "line": (lines[0] if lines else 0) + 1}])
        for row in context.turn_rows()[max(0, least - 1):]:
            lines = shown(row.start, row.stop)
            steps.append(["+", "Turn", {
                "n": row.number, "label": turn_label(f"Turn {row.number}", len(lines)),
                "title": safe_text(cut(row.label, TITLE_CHARS) or "(no input)"),
                "line": (lines[0] if lines else row.start) + 1}])
        return steps

    def chunk(self, pages: Pages, context: Context, low: int, high: int,
              found: List[Tuple[int, int]]) -> list:
        """The rows ``found`` (``spans``) of ``context``'s log, which cover lines ``low`` to
        ``high - 1``, from 0: a Chunk, those lines from 1; and a Message, with its text,
        whole, up to ``MESSAGE_CUT`` characters; a row alone (Lone), a compaction's or an
        icron wake-up's, with its Item, as a run's items come; or a Run, with what's in
        it, for each row."""
        renderer = pages._renderer(context, cut=MESSAGE_CUT, fold=frozenset())
        index = context.index
        steps: list = [["+", "Chunk", {"first": low + 1, "last": high}]]
        for first, last in found:
            turn = context.turn_of(first)
            alone = first == last and _alone(index.kind(first))
            record = parse(index.read(first, first + 1)[0]) if alone else None
            if record is not None and index.kind(first) in _TALK and not woke(record):
                shown = renderer.shown(record)
                parts, more = ([], 0) if shown is None else body_parts(renderer, shown.parts)
                said = "\n\n".join(text for text, _diff in parts)
                steps.append(["+", "Message", {
                    "line": first + 1, "turn": turn,
                    "tone": "Dim" if shown is None else TONES.get(shown.css, "Dim"),
                    "label": "" if shown is None else safe_text(shown.label),
                    "text": safe_text(said)}])
                if more:
                    steps.append(["+", "Truncated", {
                        "line": first + 1, "label": _more_label(more)}])
            elif record is not None:
                fact = item(renderer, first + 1, first + 1, record)
                if fact is not None:
                    steps.append(["+", "Lone", {"line": first + 1, "turn": turn}])
                    steps.append(["+", "Item", fact])
            else:
                steps.append(["+", "Run", {"line": first + 1, "turn": turn, "last": last + 1,
                                           "text": summary(context, first, last)}])
        return steps

    def rows(self, pages: Pages, cid: str, way: str, text: str) -> Response:
        """Root ``cid``'s rows before line ``text`` (``way`` "before"), after it ("after"),
        or around it ("around"), about ``CHUNK_ROWS`` of them, as ``chunk`` gives them. The
        run that a log ended with, at line ``text``, may go on as the log grows: then the
        rows after it start with that run, whole, and the items of its lines after line
        ``text``, for a page that has it open."""
        context = pages.roots.get(cid)
        if context is None:
            return _plain(404, "There's no such root context here.")
        try:
            context.refresh()
            index = context.index
            with index.lock:
                line = int(text) if _WHOLE.match(text) else -1
                grown = None
                if way == "before" and 1 <= line <= len(index) + 1:
                    found = spans(context, line - 2, False)
                elif way == "around" and 1 <= line <= len(index):
                    found = around(context, line - 1)
                elif way == "after" and 0 <= line <= len(index):
                    back = spans(context, line - 1, False, 1)[2] if line > 0 else []
                    start = back[0][0] if back else line
                    run = back and not (back[0] == (start, start) and _alone(index.kind(start)))
                    ahead = spans(context, start, True, 1)[2] if run else []
                    grown = (start, ahead[0][1]) if ahead and ahead[0][1] >= line else None
                    found = spans(context, start if grown else line, True)
                else:
                    return _plain(404, f"{context.label} has no rows {way[:12]} line {text[:24]}.")
                steps = self.chunk(pages, context, *found)
                if grown is not None:
                    records = context.records(line, grown[1] + 1)
        except OSError as exc:
            return _plain(404, f"{context.label}'s log can't be read: {exc}")
        if grown is not None:
            renderer = pages._renderer(context, fold=frozenset())
            for number, record in records:
                fact = item(renderer, number, grown[0] + 1, record)
                if fact is not None:
                    steps.append(["+", "Item", fact])
        if self.wiki is not None:
            self.wiki.link_messages(pages, steps)
        return _steps(steps)

    def pins(self, pages: Pages, cid: str) -> Response:
        """Root ``cid``'s pins, for its page's panel, as ``pin_facts`` gives them, which a
        page asks for anew once a star changes."""
        context = pages.roots.get(cid)
        if context is None:
            return _plain(404, "There's no such root context here.")
        try:
            context.refresh()
            with context.index.lock:
                return _steps(self.pin_facts(pages, context))
        except OSError as exc:
            return _plain(404, f"{context.label}'s log can't be read: {exc}")

    def grow(self, pages: Pages, cid: str, generation: str, text: str) -> Response:
        """What root ``cid``'s log gained since it had ``text`` lines, for a page from when
        its index was of generation ``generation``: what its context is doing, as it may
        change without a line, in place of what it was doing; and, if it gained lines, its
        length, in place of the last, and the turns that changed (``turn_facts``). A log
        that was indexed anew since, as one replaced or cut short is, can't answer: the
        page must load anew."""
        context = pages.roots.get(cid)
        if context is None:
            return _plain(404, "There's no such root context here.")
        try:
            context.refresh()
            index = context.index
            with index.lock:
                if not (_WHOLE.match(generation) and _WHOLE.match(text)):
                    return _plain(404, f"{context.label} has no length {text[:24]}.")
                lines = int(text)
                if int(generation) != index.generation or lines > len(index):
                    return _plain(409, f"{context.label}'s log was replaced: load its page anew.")
                steps: list = [*self.activity_facts(context), *self.workdir_facts(context)]
                if lines < len(index):
                    steps += [["-", "Length", {"lines": lines}],
                              ["+", "Length", {"lines": len(index)}]]
                    steps.extend(self.turn_facts(context, lines))
        except OSError as exc:
            return _plain(404, f"{context.label}'s log can't be read: {exc}")
        return _steps(steps)

    def run(self, pages: Pages, cid: str, text: str) -> Response:
        """The run of root ``cid``'s log that starts at line ``text``: that its items came,
        and an Item for each of its lines that shows."""
        context = pages.roots.get(cid)
        if context is None:
            return _plain(404, "There's no such root context here.")
        try:
            context.refresh()
            index = context.index
            with index.lock:
                line = int(text) if _LINE.match(text) else 0
                start = line - 1
                back = spans(context, start, False, 1)[2] if 1 <= line <= len(index) else []
                kind = index.kind(start) if back else None
                if not back or back[0][0] != start or _alone(kind) or hidden(kind[0]):
                    return _plain(404, f"{context.label} has no run at line {text[:24]}.")
                first, last = spans(context, start, True, 1)[2][0]
                records = context.records(first, last + 1)
        except OSError as exc:
            return _plain(404, f"{context.label}'s log can't be read: {exc}")
        renderer = pages._renderer(context, fold=frozenset())
        steps: list = [["+", "RunLoaded", {"run": line}]]
        for number, record in records:
            fact = item(renderer, number, line, record)
            if fact is not None:
                steps.append(["+", "Item", fact])
        return _steps(steps)

    def body(self, pages: Pages, cid: str, text: str, *, full: bool = False) -> Response:
        """Line ``text`` (or ``LINE/full``) of root ``cid``: its item's body, as Body
        facts, with a Truncated fact when cut or a FullLoaded fact (and full Message for
        standalone message rows) when ``full`` is requested."""
        context = pages.roots.get(cid)
        if context is None:
            return _plain(404, "There's no such root context here.")
        line_text, sep, tail = text.partition("/")
        if sep:
            if tail != "full":
                return _plain(404, f"{context.label} has no line {text[:24]}.")
            full = True
        try:
            context.refresh()
            with context.index.lock:
                line = int(line_text) if _LINE.match(line_text) else 0
                if not 1 <= line <= len(context):
                    return _plain(404, f"{context.label} has no line {line_text[:24]}.")
                kind = context.index.kind(line - 1)
                turn = context.turn_of(line - 1)
                record = parse(context.index.read(line - 1, line)[0])
                renderer = pages._renderer(
                    context, cut=None if full else CUT, fold=frozenset(),
                )
                self._call_of(renderer, context, line, record)
                shown = renderer.shown(record)
        except OSError as exc:
            return _plain(404, f"{context.label}'s log can't be read: {exc}")
        parts, more = ([], 0) if shown is None else body_parts(renderer, shown.parts)
        if not parts:
            return _plain(404, f"Line {line} of {context.label} has no body.")
        steps: list = [
            ["+", "Body", {"line": line, "part": part, "text": safe_text(body), "diff": diff}]
            for part, (body, diff) in enumerate(parts)
        ]
        if full:
            if kind in _TALK and not woke(record):
                said = "\n\n".join(body for body, _diff in parts)
                steps.append(["+", "Message", {
                    "line": line, "turn": turn,
                    "tone": "Dim" if shown is None else TONES.get(shown.css, "Dim"),
                    "label": "" if shown is None else safe_text(shown.label),
                    "text": safe_text(said)}])
                if self.wiki is not None:
                    self.wiki.link_messages(pages, steps)
            steps.append(["+", "FullLoaded", {"line": line}])
        elif more:
            steps.append(["+", "Truncated", {"line": line, "label": _more_label(more)}])
        return _steps(steps)

    def _call_of(self, renderer: Renderer, context: Context, line: int, record: dict) -> None:
        """A tool's result: its call, shown first to ``renderer``, which shows the result as a
        diff when the call was a git diff. Looks back ``CALL_LINES`` lines at most."""
        call_id = record.get("call_id")
        if record.get("type") != "tool_result" or not isinstance(call_id, str):
            return
        index = context.index
        for before in range(line - 2, max(-1, line - 2 - CALL_LINES), -1):
            if index.kind(before)[0] == "tool_call":
                call = parse(index.read(before, before + 1)[0])
                if call.get("call_id") == call_id:
                    renderer.shown(call)
                    return
