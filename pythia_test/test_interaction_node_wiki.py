"""The node's wiki in its server (pythia/interaction/node/wikiview.py): a page's facts for
the glui view, which its program takes, with its links resolved to pages, files and the
node's roots, its backlinks, and its history, each change with its call's line; the
tree and the recent changes; a search, and a change's diff; the view's pages, which open
the wiki's pages in tabs of their own, whose links go there, and to a line of a log, as
the view's script follows them; the wiki's tabs that the view keeps; plain pages, and
attachments, by their first bytes, under their policies, through the server as they
are; and a node without a wiki."""

from __future__ import annotations

import functools
import html
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from pythia.interaction.display import _format_byte_count as byte_count
from pythia.interaction.node import contexts, server, view, wikiview
from pythia.interaction.node.contexts import shown_path
from pythia.interaction.node.pages import when
from pythia.interaction.node.store import Invalid, Store
from pythia.interaction.registry import Registry
from pythia.interaction.wiki import Wiki
from pythia_test.test_interaction_node import (BOUNDARY, KEY_A, KEY_B, KEY_E, TOKEN, init,
                                               message, request, step_problems, work,
                                               write_log)

BASE = f"/{TOKEN}"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24
# The times of the wiki's changes, one each.
T = [1_763_100_000.0 + 60 * index for index in range(20)]
INDEX = ("---\ntitle: Home\ntags: [a, b]\n---\n# Home\n"
         "[[Plan]], [[Nope]], [[context:feat-1 (2)#L3]], [[context:1]], [[context:solo#turn-1]],\n"
         "[[context:context_a1a1a1a1]], [[context:feat-1]], "
         "[[context:nobody]], [[context:sim/x]],\n"
         "[[context:solo#top]], ![[shot.png]], [the plan](Notes/Plan.md), and `[[Not a link]]`.\n")
PLAN_1 = "# Plan\nBack to [[Index]].\n"
PLAN_2 = "# Plan\nBack to [[Index]], twice.\n"


@functools.lru_cache(maxsize=None)
def _program() -> dict:
    """The wiki's program, compiled, as the view's pages fetch it."""
    return json.loads((view.UI_DIRECTORY / "web" / "compiled" / "wiki.json").read_text())


class _WikiCase(unittest.TestCase):
    """A node of three roots, feat-1 (1), whose log made call w1, feat-1 (2), another
    save of that name, and solo (3); and a wiki, whose Index and Notes/Plan feat-1 (1)
    wrote by call w1, and whose Notes/Plan the host wrote again; with an image."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="node-wiki-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.registry = self.tmp / "registry"
        for key, folder, name in ((KEY_A, "a", "feat-1"), (KEY_B, "b", "feat-1"),
                                  (KEY_E, "c", "solo")):
            log = self.tmp / folder / f"{name}._private" / "context.jsonl"
            write_log(log, [init(key), message("user", "One."), BOUNDARY, *work("w1")])
            write_log(self.tmp / folder / f"{name}.jsonl", [init(key)])
            Registry(self.registry).register(key, log.parent)
        self.wiki = Wiki(self.tmp / "wiki")
        moments = iter(T)
        self.wiki.clock = lambda: next(moments)
        self.wiki.author = {"context": KEY_A, "name": "feat-1", "number": 1}
        self.wiki.origin = lambda: {"kind": "main", "call": "w1"}
        self.wiki.write("Index", INDEX)
        self.wiki.write("Notes/Plan", PLAN_1)
        self.wiki.author, self.wiki.origin = {}, None
        self.wiki.write("Notes/Plan", PLAN_2)
        (self.wiki.root / "Notes" / "shot.png").write_bytes(PNG)
        self.app = self.node(Wiki(self.wiki.root))

    def node(self, wiki):
        return server.App(contexts.Roots(self.registry), TOKEN, wiki=wiki)

    def get(self, path, app=None):
        return (app or self.app).respond("GET", f"{BASE}/{path}", ["127.0.0.1"])

    def steps(self, path, app=None):
        """A path's facts, which the wiki's program takes."""
        response = self.get(path, app)
        self.assertEqual((response.status, response.content_type), (200, "application/json"),
                         response.body[:300])
        found = json.loads(response.body)
        self.assertEqual(step_problems(_program(), found), [], path)
        return found

    @staticmethod
    def facts(steps, name):
        return [fields for _, rel, fields in steps if rel == name]


class SessionLinkTests(_WikiCase):
    def test_formatted_messages_get_their_nodes_wiki_targets_once_per_chunk(self):
        base = f"{BASE}/n/other"
        app = server.App(contexts.Roots(self.registry), base=base, wiki=self.wiki)
        log = self.tmp / "a" / "feat-1._private" / "context.jsonl"
        words = ("[[Plan|the plan]], ![[shot.png]], [[context:2#L3]], [[Absent]], "
                 "`[[inline]]`, [site](https://example.org)\n```\n[[fenced]]\n```")
        write_log(log, [init(KEY_A), message("user", "[[Plan]]"), BOUNDARY,
                        message("assistant", words), message("assistant", "[[Notes/Plan]]")])

        def messages(app, route):
            response = app.respond("GET", f"{app.base}/lem/{route}", ["127.0.0.1"])
            self.assertEqual(response.status, 200)
            return self.facts(json.loads(response.body), "Message")

        with mock.patch.object(self.wiki, "tree", wraps=self.wiki.tree) as tree:
            user, first, second = messages(app, "facts/c/1")
            tree.assert_called_once_with()
        self.assertNotIn("links", user)  # shown verbatim
        self.assertEqual(first["text"], words)
        self.assertEqual(json.loads(first["links"]), {
            "Plan": base + "/w/Notes/Plan", "shot.png": base + "/lem/wfile/Notes/shot.png",
            "context:2#L3": base + "/c/2#L3", "Absent": "there's no page or file 'Absent' in the wiki"})
        self.assertEqual(json.loads(second["links"]), {"Notes/Plan": base + "/w/Notes/Plan"})
        self.assertEqual(messages(app, "rows/1/after/3"), [first, second])
        for fact in messages(self.node(None), "facts/c/1"):
            self.assertNotIn("links", fact)

        write_log(log, [init(KEY_A), message("user", "[[Plan]]"), BOUNDARY,
                        message("assistant", "Only `[[code]]`."), message("assistant", "No links.")])
        with mock.patch.object(self.wiki, "tree", side_effect=AssertionError("needless wiki scan")):
            for fact in messages(app, "facts/c/1"):
                self.assertNotIn("links", fact)


class PageTests(_WikiCase):
    def test_its_text_without_its_front_matter_and_its_links_resolved(self):
        steps = self.steps("lem/facts/w/")
        page, = self.facts(steps, "Page")
        self.assertEqual((page["title"], page["name"]), ("Index · wiki", "Index"))
        self.assertEqual(page["text"], INDEX[INDEX.index("# Home"):])
        self.assertEqual(json.loads(page["links"]), {
            "Plan": f"{BASE}/w/Notes/Plan",
            "Nope": "there's no page or file 'Nope' in the wiki",
            "context:feat-1 (2)#L3": f"{BASE}/c/2#L3",  # by its label, at a line
            "context:1": f"{BASE}/c/1",  # by its number
            "context:solo#turn-1": f"{BASE}/c/3#turn-1",  # by its name, at a turn
            "context:context_a1a1a1a1": f"{BASE}/c/1",  # by its key's start
            "context:feat-1": "'feat-1' names 2 root contexts here: feat-1 (1), feat-1 (2)",
            "context:nobody": "no root context here is named 'nobody'",
            "context:sim/x": "'sim/x' names a remote node's context, which a link can't reach "
                             "yet",
            "context:solo#top": "#top isn't a place in solo (3)'s log: a link names a line as "
                                "#L12, or a turn as #turn-3",
            "shot.png": f"{BASE}/lem/wfile/Notes/shot.png",
            "Notes/Plan.md": f"{BASE}/w/Notes/Plan",
        })  # and none in code
        self.assertEqual(self.facts(steps, "Front"), [{"n": 0, "text": "title: Home"},
                                                     {"n": 1, "text": "tags: a, b"}])
        self.assertEqual(self.facts(steps, "Back"),
                         [{"n": 0, "name": "Notes/Plan", "to": f"{BASE}/w/Notes/Plan"}])
        self.assertEqual(self.facts(steps, "Nav"), [
            {"n": 0, "text": "Contexts", "to": f"{BASE}/"},
            {"n": 1, "text": "Plain page", "to": f"{BASE}/legacy/w/Index"}])
        self.assertEqual(self.facts(steps, "Missing"), [])

    def test_when_and_by_whom_it_changed_and_its_history_each_change_with_its_call(self):
        self.assertEqual(self.facts(self.steps("lem/facts/w/Index"), "Changed"), [
            {"text": f"changed {when(T[0])} by feat-1 (1)",
             "call": "its call, line 4 of feat-1 (1)", "to": f"{BASE}/c/1#L4"}])
        plan = self.steps("lem/facts/w/Notes/Plan")
        self.assertEqual(self.facts(plan, "Changed"),
                         [{"text": f"changed {when(T[2])} by the host", "call": "", "to": ""}])
        revs = self.facts(plan, "Rev")
        self.assertEqual([(rev["n"], rev["label"], rev["text"]) for rev in revs], [
            (1, f"{when(T[2])} write", f"by the host; {byte_count(len(PLAN_2))}"),
            (0, f"{when(T[1])} write", f"by feat-1 (1); {byte_count(len(PLAN_1))}")])
        self.assertEqual(self.facts(plan, "RevCall"), [
            {"n": 0, "text": "its call, line 4 of feat-1 (1)", "to": f"{BASE}/c/1#L4"}])
        before, after = revs[0]["id"].split("-")
        self.assertEqual(revs[1]["id"], f"none-{before}")
        self.assertEqual(self.facts(self.steps(f"lem/wdiff/{revs[0]['id']}"), "Diff"), [
            {"id": revs[0]["id"], "diff": True,
             "text": f"--- {before[:12]}\n+++ {after[:12]}\n@@ -1,2 +1,2 @@\n # Plan\n"
                     "-Back to [[Index]].\n+Back to [[Index]], twice."}])
        (self.wiki.root / "Index.md").write_text("# Home\nBy hand.\n")  # its last, by a call
        outside, = self.facts(self.steps("lem/facts/w/Index"), "Changed")
        self.assertRegex(outside["text"], r"\Achanged [0-9: -]+, outside the wiki: its history "
                                          r"doesn't have this change yet\Z")
        self.assertEqual((outside["call"], outside["to"]), ("", ""))

    def test_the_tree_by_folders_the_page_shown_and_the_recent_changes(self):
        self.wiki.write("Old", "x")
        self.wiki.delete("Old")
        steps = self.steps("lem/facts/w/Notes/Plan")
        pad = "\u00a0" * 4
        tree = self.facts(steps, "Tree")
        self.assertEqual([(row["path"], row["parent"], row["rank"], row["pad"], row["text"],
                           row["folder"], row["to"]) for row in tree], [
            ("Index.md", "", 0, "", "Index", False, f"{BASE}/w/Index"),
            ("Notes", "", 1, "", "Notes", True, ""),
            ("Notes/Plan.md", "Notes", 2, pad, "Plan", False, f"{BASE}/w/Notes/Plan"),
            ("Notes/shot.png", "Notes", 3, pad, "shot.png", False, f"{BASE}/lem/wfile/Notes/shot.png")])
        self.assertEqual(tree[3]["tip"][:len("32 B, changed ")], "32 B, changed ")
        self.assertEqual(tree[1]["tip"], "")
        self.assertEqual(self.facts(steps, "Here"), [{"path": "Notes/Plan.md"}])
        rows = [(row["n"], row["text"], row["to"]) for row in self.facts(steps, "Recent")]
        self.assertEqual(rows, [
            (0, f"{when(T[4])} delete Old, by the host", ""),
            (1, f"{when(T[3])} write Old, by the host", ""),  # gone
            (2, f"{when(T[2])} write Notes/Plan, by the host", f"{BASE}/w/Notes/Plan"),
            (3, f"{when(T[1])} write Notes/Plan, by feat-1 (1)", f"{BASE}/w/Notes/Plan"),
            (4, f"{when(T[0])} write Index, by feat-1 (1)", f"{BASE}/w/Index")])
        self.wiki.move("Notes/Plan", "Archive/Plan")
        recent = [(row["text"], row["to"]) for row in self.facts(self.steps("lem/facts/w/"),
                                                                   "Recent")]
        self.assertEqual(recent[:2], [
            (f"{when(T[5])} edit Index, by the host", f"{BASE}/w/Index"),  # its link
            (f"{when(T[5])} move Notes/Plan → Archive/Plan, by the host",
             f"{BASE}/w/Archive/Plan")])
        moved = self.facts(self.steps("lem/facts/w/Archive/Plan"), "Rev")
        self.assertEqual([rev["label"].split()[-1] for rev in moved], ["move", "write", "write"])
        self.assertEqual(moved[0]["text"], "by the host, from Notes/Plan to Archive/Plan; "
                         + byte_count(len(PLAN_2)))

    def test_a_page_that_isn_t_there_says_why(self):
        steps = self.steps("lem/facts/w/Notes/Plann")
        self.assertEqual(self.facts(steps, "Missing"),
                         [{"why": "there's no page 'Notes/Plann'; did you mean 'Notes/Plan'?"}])
        self.assertEqual(self.facts(steps, "Page"), [
            {"title": "Notes/Plann · wiki", "name": "Notes/Plann", "text": "", "links": ""}])
        self.assertEqual([nav["text"] for nav in self.facts(steps, "Nav")], ["Contexts", "Index"])
        self.assertEqual((self.facts(steps, "Here"), self.facts(steps, "Rev")), ([], []))
        hidden, = self.facts(self.steps("lem/facts/w/.trash/x"), "Missing")
        self.assertIn("'.trash/x' isn't a page's name", hidden["why"])
        empty = self.tmp / "empty"
        steps = self.steps("lem/facts/w/", self.node(Wiki(empty)))
        self.assertEqual(self.facts(steps, "Missing"), [
            {"why": f"There's no page Index yet: it's the start page of the wiki, "
                    f"{shown_path(empty)}/Index.md."}])
        self.assertEqual((self.facts(steps, "Tree"), self.facts(steps, "Recent")), ([], []))

    def test_the_view_s_page_opens_a_tab_of_the_wiki_s_and_each_page_names_what_one_needs(self):
        lem = f"{BASE}/lem/"
        wiki = (f'data-wiki="{BASE}/w/{{path}}" data-wfacts="{lem}facts/w/{{path}}" '
                f'data-wfound="{lem}wfound/={{text}}" data-wdiff="{lem}wdiff/{{id}}" '
                f'data-wtabs="{lem}store/wiki-tabs"')
        response = self.get("w/Notes/Plan.md/")  # a page's name, as a link may write it
        self.assertEqual((response.status, response.csp), (200, view.WIKI_CSP))
        self.assertIn(" img-src 'self' data:;", view.WIKI_CSP)
        tag = re.search(r"<html[^>]*>", response.body).group()
        self.assertIn(f'data-facts="{lem}facts/w/Notes/Plan" data-store="{lem}store/session" '
                      f'data-index="{lem}facts/" data-tab="{lem}tab/{{id}}" ', tag)  # with tabs
        self.assertTrue(tag.endswith(f' {wiki} data-wopen="Notes/Plan">'), tag)
        self.assertIn("<title>Notes/Plan · wiki · node</title>", response.body)
        self.assertIn(f'<a href="{BASE}/legacy/w/Notes/Plan">the plain pages</a>', response.body)
        self.assertIn(' data-wopen="Index">', self.get("w/").body)  # the start page
        for path in ("", "c/1"):  # every page of the view, which may show the wiki's
            page = self.get(path)
            self.assertEqual((page.status, page.csp), (200, view.WIKI_CSP))
            self.assertIn(f" {wiki}", page.body)
            self.assertNotIn("data-wopen", page.body)
        bad = self.get("w/a:b")
        self.assertEqual(bad.status, 404)
        self.assertIn("'a:b' isn't a page's name: it may not hold ':'", html.unescape(bad.body))
        program = self.get("lem/files/compiled/wiki.json")
        self.assertEqual((program.status, json.loads(program.body)), (200, _program()))


class SearchAndDiffTests(_WikiCase):
    def test_a_search_finds_names_then_lines_and_takes_any_text(self):
        lines = INDEX.split("\n")
        steps = self.steps("lem/wfound/=plan")
        found = [(row["n"], row["text"], row["to"]) for row in self.facts(steps, "Found")]
        self.assertEqual(found, [
            (0, "Notes/Plan", f"{BASE}/w/Notes/Plan"),
            (1, f"Index:6: {lines[5]}", f"{BASE}/w/Index"),
            (2, f"Index:8: {lines[7]}", f"{BASE}/w/Index"),
            (3, "Notes/Plan:1: # Plan", f"{BASE}/w/Notes/Plan")])
        self.assertEqual(self.facts(steps, "FoundAll"), [{"query": "plan", "count": 4}])
        for path, query in (("lem/wfound/=a%2F..%20b", "a/.. b"), ("lem/wfound/=", ""),
                            ("lem/wfound/=..", "..")):
            with self.subTest(query=query):
                self.assertEqual(self.steps(path), [["+", "FoundAll", {"query": query,
                                                                       "count": 0}]])

    def test_a_change_s_diff_or_why_not(self):
        gone = "0" * 64
        for change, why in (("bad", "that isn't a change's revisions"),
                            (f"none-{gone}",
                             "revision 000000000000 isn't kept: its blob is gone")):
            with self.subTest(change=change):
                self.assertEqual(self.steps(f"lem/wdiff/{change}"),
                                 [["+", "DiffFailed", {"id": change, "why": why}]])
        self.assertEqual(self.steps("lem/wdiff/none-none"), [
            ["+", "Diff", {"id": "none-none", "text": "Its text didn't change.", "diff": False}]])


class PlainTests(_WikiCase):
    def test_a_page_s_plain_page_and_the_wiki_s_list(self):
        self.wiki.write("Odd", "<script>alert(1)</script>\n")
        response = self.get("legacy/w/Odd")
        self.assertEqual((response.status, response.content_type, response.csp),
                         (200, "text/html", None))  # the plain pages' policy: no script
        self.assertIn("<pre>&lt;script&gt;alert(1)&lt;/script&gt;\n</pre>", response.body)
        self.assertIn(f'<a href="{BASE}/w/Odd">In the glui view</a>', response.body)
        listing = self.get("legacy/w/").body
        for path in ("Index", "Notes/Plan", "Odd"):
            self.assertIn(f'<a href="{BASE}/legacy/w/{path}">{path}</a>', listing)
        self.assertIn(f'<a href="{BASE}/lem/wfile/Notes/shot.png">Notes/shot.png</a>', listing)
        self.assertIn(f'<a href="{BASE}/w/Index">in the glui view</a>', listing)

    def test_an_attachment_by_its_first_bytes_under_a_policy_that_runs_nothing(self):
        root = self.wiki.root
        (root / "fake.png").write_bytes(b"not a png at all")
        (root / "pic.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg">'
                                      "<script>alert(1)</script></svg>")
        (root / "Café notes.txt").write_text("hi")
        (self.tmp / "outside.png").write_bytes(PNG)
        (root / "out.png").symlink_to(self.tmp / "outside.png")
        shot = self.get("lem/wfile/Notes/shot.png")
        self.assertEqual((shot.status, shot.content_type, shot.raw, shot.csp, shot.headers),
                         (200, "image/png", PNG, wikiview.FILE_CSP, ()))
        svg = self.get("lem/wfile/pic.svg")
        self.assertEqual((svg.content_type, svg.csp), ("image/svg+xml", wikiview.SVG_CSP))
        self.assertIn("; sandbox;", svg.csp)
        for name, quoted in (("fake.png", "fake.png"),
                             ("Café notes.txt", "Caf%C3%A9%20notes.txt")):
            with self.subTest(name=name):
                response = self.get(f"lem/wfile/{quoted}")
                self.assertEqual((response.status, response.content_type, response.csp),
                                 (200, "application/octet-stream", wikiview.FILE_CSP))
                self.assertEqual(response.headers, (
                    ("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}"),))
        for path, why in (("out.png", "There's no page or file 'out.png' in the wiki."),
                          ("Notes", "There's no page or file 'Notes' in the wiki."),
                          ("none.png", "There's no page or file 'none.png' in the wiki."),
                          (".history/x", "'.history/x' isn't a file's name")):
            with self.subTest(path=path):
                response = self.get(f"lem/wfile/{path}")
                self.assertEqual(response.status, 404)
                self.assertIn(why, html.unescape(response.body))
        with mock.patch.object(wikiview, "MAX_FILE_BYTES", 10):
            response = self.get("lem/wfile/Notes/shot.png")
        self.assertEqual(response.status, 404)
        self.assertIn("'Notes/shot.png' is 32 B, more than the 10 B that the wiki sends.",
                      html.unescape(response.body))
        # The plain route still sends one where no page has its name, as it did before
        # attachments had a route of their own.
        legacy = self.get("legacy/w/Notes/shot.png")
        self.assertEqual((legacy.status, legacy.content_type, legacy.raw, legacy.csp),
                         (200, "image/png", PNG, wikiview.FILE_CSP))

    def test_an_attachment_goes_through_the_server_as_it_is(self):
        big = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 400  # more than gzip's threshold
        (self.wiki.root / "big.png").write_bytes(big)
        live = server.Server(self.app, 0)
        threading.Thread(target=live.serve_forever, daemon=True).start()
        self.addCleanup(live.server_close)
        self.addCleanup(live.shutdown)
        status, headers, body = request(live.server_port, f"{BASE}/lem/wfile/big.png",
                                        headers=[("Accept-Encoding", "gzip")])
        self.assertEqual((status, body, headers["content-type"]), (200, big, "image/png"))
        self.assertNotIn("content-encoding", headers)
        self.assertEqual((headers["content-security-policy"], headers["x-content-type-options"]),
                         (wikiview.FILE_CSP, "nosniff"))
        status, headers, body = request(live.server_port, f"{BASE}/lem/wfile/big.png",
                                        method="HEAD")
        self.assertEqual((status, headers["content-length"], body), (200, str(len(big)), b""))
        status, headers, _ = request(live.server_port, f"{BASE}/legacy/w/Notes/Plan")
        self.assertEqual((status, headers["content-type"]), (200, "text/html; charset=utf-8"))


class WikiTabsTests(unittest.TestCase):
    """The wiki's tabs that the view has open, each with its page and its history, in a
    file of the store's own, which a page of the view replaces whole (store.py)."""

    OWN = {"origins": ["http://127.0.0.1:8765"], "marked": True,
           "content_type": "application/json"}
    TABS = {"w1": {"page": "Index", "back": [], "forward": []},
            "w3": {"page": "Notes/Plan", "back": ["Index", "Projects/Pythia"],
                   "forward": ["Odd"]}}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="node-wiki-tabs-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.store = Store(self.tmp / "node")
        self.app = server.App(contexts.Roots(self.tmp / "registry"), TOKEN, store=self.store)

    def post(self, body):
        return self.app.respond("POST", f"{BASE}/lem/store/wiki-tabs", ["127.0.0.1:8765"],
                                body=body, **self.OWN)

    def test_kept_whole_and_read_back(self):
        self.assertEqual(self.post(json.dumps(self.TABS).encode()).status, 204)
        response = self.app.respond("GET", f"{BASE}/lem/store/wiki-tabs", ["127.0.0.1:8765"])
        self.assertEqual((response.status, json.loads(response.body)), (200, self.TABS))
        self.assertEqual(self.post(b'{"w2": {"page": "Odd", "back": [], "forward": []}}').status,
                         204)  # replaced whole
        self.assertEqual(self.store.read("wiki-tabs"),
                         {"w2": {"page": "Odd", "back": [], "forward": []}})
        self.assertEqual(sorted(os.listdir(self.tmp / "node")), [".lock", "wiki-tabs.json"])

    def test_what_it_refuses(self):
        self.store.write("wiki-tabs", self.TABS)
        tab = {"page": "Index", "back": [], "forward": []}
        names = "w1's pages aren't names, with 50 back and 50 forward at most"
        for value, why in (([], "the wiki's tabs aren't an object"),
                           ({f"w{n}": tab for n in range(1, 18)},
                            "there are more than 16 of the wiki's tabs"),
                           ({"w0": tab}, "'w0' isn't a wiki tab's word"),
                           ({"1": tab}, "'1' isn't a wiki tab's word"),
                           ({"w1": {"page": "Index"}}, 'a wiki tab is {"page": NAME, '),
                           ({"w1": dict(tab, more=1)}, 'a wiki tab is {"page": NAME, '),
                           ({"w1": dict(tab, page="")}, names),
                           ({"w1": dict(tab, page="a\nb")}, names),
                           ({"w1": dict(tab, page="x" * 1025)}, names),
                           ({"w1": dict(tab, back=["P"] * 51)}, names),
                           ({"w1": dict(tab, forward=[1])}, names),
                           ({"w1": dict(tab, back="Index")}, names)):
            with self.subTest(why=why), self.assertRaisesRegex(Invalid, re.escape(why)):
                self.store.write("wiki-tabs", value)
        self.assertEqual(self.store.read("wiki-tabs"), self.TABS)
        self.assertEqual(self.store.write("wiki-tabs", {"w1": dict(tab, back=["P"] * 50)}),
                         None)  # as many as a tab keeps
        response = self.post(b'{"w1": 1}')
        self.assertEqual((response.status, response.body),
                         (400, "The view's store doesn't keep that: a wiki tab is "
                               '{"page": NAME, "back": [NAME, ...], "forward": [NAME, ...]}\n'))


class NoWikiTests(_WikiCase):
    def test_a_node_without_a_wiki_says_so_and_finds_it_as_the_cli_does(self):
        bare = self.node(None)
        page = self.get("w/", bare)
        self.assertEqual(page.status, 404)
        self.assertIn(view.NO_WIKI, html.unescape(page.body))
        for path in ("lem/facts/w/", "lem/wfound/=x", "lem/wdiff/none-none", "lem/wfile/x"):
            with self.subTest(path=path):
                response = self.get(path, bare)
                self.assertEqual((response.status, response.content_type, response.body),
                                 (404, "text/plain", view.NO_WIKI + "\n"))
        self.assertEqual(self.get("legacy/w/Index", bare).status, 404)

        def navs(app):
            return [fields for _, rel, fields in json.loads(self.get("lem/facts/", app).body)
                    if rel == "Nav"]

        self.assertIn({"n": 2, "text": "Wiki", "to": f"{BASE}/w/Index"}, navs(self.app))
        self.assertNotIn("Wiki", [nav["text"] for nav in navs(bare)])
        index = self.get("", bare)  # no tab of the wiki's, nor its images
        self.assertEqual((index.status, index.csp), (200, view.PAGE_CSP))
        self.assertNotIn("data-w", index.body)
        roots = contexts.Roots(self.registry)
        with mock.patch.dict(os.environ, {"PYTHIA_WIKI": str(self.wiki.root)}):
            self.assertEqual(self.get("lem/facts/w/", server.App(roots, TOKEN)).status, 200)
        with mock.patch.dict(os.environ, {"PYTHIA_WIKI": "none"}):
            self.assertEqual(self.get("lem/facts/w/", server.App(roots, TOKEN)).status, 404)
        with self.assertRaisesRegex(TypeError, "wiki must be a Wiki or None, not str"):
            server.App(roots, TOKEN, wiki=str(self.wiki.root))


# Runs a page of the wiki's in a JavaScript shell, after lem.js, glem.js, glui.js, the
# stand-in DOM, contexts.js and NODE: its facts, as contexts.start shows them; then a
# search, which Return sends, and what it found; then a change, opened, and its diff.
# Prints NODE and what showed, and what it said went wrong, as JSON.
WIKI_RUN = """
(function () {
  "use strict";
  function out(text) {
    if (typeof print === "function" && typeof window === "undefined") {
      print(text);
    } else {
      console.log(text);
    }
  }
  var doc = new standInDom.Document();
  var waiting = new Map();
  var wrong = [];
  var shown = contexts.start({
    root: doc.createElement("div"), program: NODE.program, facts: "facts",
    found: "found/{text}", diff: "diff/{id}",
    get: function (url, done) { waiting.set(url, done); },
    status: function (text, bad) { if (bad) { wrong.push(text); } }
  });
  function answer(url, value) {
    var done = waiting.get(url);
    if (done === undefined) {
      wrong.push("nothing asked for " + url);
      return;
    }
    done(null, value);
  }
  answer("facts", NODE.facts);
  shown.send(["Edited", ["SearchField"], NODE.query]);
  shown.send(["Find"]);
  answer("found/" + encodeURIComponent(NODE.query), NODE.found);
  shown.send(["Toggled", ["RevBox", NODE.rev], true]);
  answer("diff/" + NODE.id, NODE.diff);
  function count(name) {
    var prog = shown.runtime.prog.lem;
    return shown.runtime.lem.relFacts(prog.rel(name)).length;
  }
  out("NODE " + JSON.stringify({ wrong: wrong, prose: count("Prose"), entries: count("Entry"),
                                 codes: count("Code"), found: count("Found"),
                                 rows: count("Row") }));
})();
"""


# Runs a page of the view in a JavaScript shell, after lem.js, glem.js, glui.js, the
# stand-in DOM, contexts.js and NODE, the page's attributes and the server's answers, by
# URL: its tabs, as contexts.tabs shows them, the wiki's start page in a tab of its own,
# as the page says; then, in it, a click on a link to a line of a context's log, which
# opens the log's tab there; then a link in the log back to the wiki, and a link to another
# page. Prints what went wrong, what the page asked for, the log's tab, and the wiki's
# tab's page and its history, as JSON.
WIKI_TABS_RUN = """
(function () {
  "use strict";
  function out(text) {
    if (typeof print === "function" && typeof window === "undefined") {
      print(text);
    } else {
      console.log(text);
    }
  }
  var doc = new standInDom.Document();
  var holder = doc.createElement("div");
  var queue = [];
  var asked = [];
  var wrong = [];
  function get(url, done) {
    asked.push(url);
    queue.push(function () {
      var value = NODE.answers[url];
      if (value === undefined) {
        done("404 Not Found", null);
      } else {
        done(null, value);
      }
    });
  }
  function settle() {
    while (queue.length > 0) {
      queue.shift()();
    }
  }
  function linkTo(e, href) {
    if (e.nodeType === 1 && e.localName === "a" && e.getAttribute("href") === href) {
      return e;
    }
    for (var i = 0; i < e.childNodes.length; i++) {
      var found = linkTo(e.childNodes[i], href);
      if (found !== null) {
        return found;
      }
    }
    return null;
  }
  function click(href, label) {
    var link = linkTo(tabs.shown().root, href);
    if (link === null) {
      wrong.push("no link to " + href);
      return;
    }
    if (label && link.textContent !== label) { wrong.push("link label: " + link.textContent); }
    doc.fire(link, "click");
    settle();
  }
  var page = NODE.page;
  var none = function () {};
  var tabs = contexts.tabs({
    holder: holder, strip: doc.createElement("div"), program: NODE.program,
    strip_program: NODE.strip, wiki_program: NODE.wiki, index: page.index, tab: page.tab,
    log: page.log, home: page.home, wiki: page.wiki, wfacts: page.wfacts,
    wfound: page.wfound, wdiff: page.wdiff, wopen: page.wopen, open: null, jump: null,
    kept: { tabs: [], tab: "0" }, get: get,
    post: function (url, value, done) { done(null); },
    status: function (text, bad) { if (bad) { wrong.push(text); } },
    settings: function () {
      return { opening: false, aside: false, formatting: true,
               sections: { starred: true, turns: true } };
    },
    keep_tabs: none, keep_wiki: none, at: function () { return null; }, keep_place: none,
    title: none, address: none, push: none, showing: none,
    top: function () { return 0; }, go: none, end: none,
    keep: function (root, update) { update(); }
  });
  settle();
  click(NODE.line);
  var log = tabs.shown().n;
  click(NODE.start, "home from the log");
  click(NODE.plan);
  var wiki = tabs.shown();
  out("NODE " + JSON.stringify({ wrong: wrong, asked: asked, log: log, page: wiki.page,
                                 back: wiki.back }));
})();
"""


@unittest.skipUnless(os.environ.get("PYTHIA_NODE_JS"), "PYTHIA_NODE_JS names no JavaScript shell")
class WikiInJavaScriptTests(_WikiCase):
    def test_the_program_takes_a_page_a_search_and_a_diff(self):
        facts = self.steps("lem/facts/w/Notes/Plan")
        rev = next(fields for fields in self.facts(facts, "Rev") if fields["n"] == 1)
        node = {"program": _program(), "facts": facts, "query": "plan",
                "found": self.steps("lem/wfound/=plan"), "rev": 1, "id": rev["id"],
                "diff": self.steps(f"lem/wdiff/{rev['id']}")}
        scripts = ("src/lem/lem.js", "src/glem/glem.js", "src/glui/glui.js",
                   "tools/stand_in_dom.js", "web/contexts.js")
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run.js"
            run.write_text("".join((view.UI_DIRECTORY / name).read_text() for name in scripts)
                           + f"var NODE = {json.dumps(node)};\n" + WIKI_RUN)
            done = subprocess.run([*shlex.split(os.environ["PYTHIA_NODE_JS"]), str(run)],
                                  capture_output=True, text=True, timeout=600)
        said = [line for line in (done.stdout + done.stderr).splitlines()
                if line.startswith("NODE ")]
        self.assertEqual(len(said), 1, done.stdout + done.stderr)
        trees = len(self.facts(facts, "Tree"))  # a row each, and the title's and the crumbs'
        self.assertEqual(json.loads(said[0][len("NODE "):]), {
            "wrong": [], "prose": 1, "entries": 2, "codes": 1, "found": 4, "rows": trees + 2})

    def test_a_tab_of_the_wiki_s_follows_its_links_at_the_server_s_addresses(self):
        with (self.tmp / "b" / "feat-1._private" / "context.jsonl").open("a") as f:
            f.write(json.dumps(message("assistant", "See [[Index|home from the log]].")) + "\n")
        tag = re.search(r"<html[^>]*>", self.get("w/").body).group()
        page = {name: html.unescape(value)
                for name, value in re.findall(r' data-([a-z]+)="([^"]*)"', tag)}
        asked = ["lem/facts/", "lem/facts/w/Index", "lem/tab/2", "lem/facts/c/2",
                 "lem/rows/2/around/3", "lem/facts/w/Index", "lem/facts/w/Notes/Plan"]
        compiled = view.UI_DIRECTORY / "web" / "compiled"
        node = {"page": page, "wiki": _program(),
                "program": json.loads((compiled / "contexts.json").read_text()),
                "strip": json.loads((compiled / "tabs.json").read_text()),
                "answers": {f"{BASE}/{path}": json.loads(self.get(path).body)
                            for path in asked},
                "line": f"{BASE}/c/2#L3", "start": f"{BASE}/w/Index", "plan": f"{BASE}/w/Notes/Plan"}
        scripts = ("src/lem/lem.js", "src/glem/glem.js", "src/glui/glui.js",
                   "tools/stand_in_dom.js", "web/contexts.js")
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run.js"
            run.write_text("".join((view.UI_DIRECTORY / name).read_text() for name in scripts)
                           + f"var NODE = {json.dumps(node)};\n" + WIKI_TABS_RUN)
            done = subprocess.run([*shlex.split(os.environ["PYTHIA_NODE_JS"]), str(run)],
                                  capture_output=True, text=True, timeout=600)
        said = [line for line in (done.stdout + done.stderr).splitlines()
                if line.startswith("NODE ")]
        self.assertEqual(len(said), 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(said[0][len("NODE "):]), {
            "wrong": [], "asked": [f"{BASE}/{path}" for path in asked], "log": 2,
            "page": "Notes/Plan", "back": ["Index"]})


if __name__ == "__main__":
    unittest.main()
