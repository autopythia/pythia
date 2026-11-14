"""The wiki (pythia/interaction/wiki.py): where it is, its pages and their links, and
changes to it, from one process or several."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from pythia.interaction import wiki as wiki_module
from pythia.interaction.wiki import Conflict, NoPage, Wiki, WikiError, check_name, file_type
from pythia.interaction.wiki import front_matter, parse_links, revision_of, wiki_help, wiki_path

_ROOT = Path(__file__).resolve().parents[1]


class _WikiCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.wiki = Wiki(self.tmp / "wiki")

    def put(self, name, text):
        """A file of the wiki's, as an editor would write it."""
        path = self.wiki.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def text(self, page):
        return (self.wiki.root / f"{page}.md").read_text(encoding="utf-8")


class WhereTests(unittest.TestCase):
    def test_the_option_then_the_environment_then_the_default(self):
        home = Path.home() / ".pythia" / "wiki"
        with mock.patch.dict(os.environ):
            os.environ.pop("PYTHIA_WIKI", None)
            self.assertEqual(wiki_path(), home)
            self.assertEqual(wiki_path("/srv/notes"), Path("/srv/notes"))
            self.assertIsNone(wiki_path(" none "))
            self.assertEqual(wiki_path("notes"), Path.cwd() / "notes")  # from the launch directory
            os.environ["PYTHIA_WIKI"] = "~/notes"
            self.assertEqual(wiki_path(), Path.home() / "notes")
            self.assertEqual(wiki_path("/srv/notes"), Path("/srv/notes"))
            os.environ["PYTHIA_WIKI"] = "none"
            self.assertIsNone(wiki_path())
            os.environ["PYTHIA_WIKI"] = " "
            self.assertEqual(wiki_path(), home)

    def test_a_name_is_a_path_of_parts_within_the_wiki(self):
        for given, name in (("Index", "Index"), ("Projects/Pythia.md", "Projects/Pythia"),
                            (" /Projects/Pythia/ ", "Projects/Pythia"),
                            ("v1.2 notes", "v1.2 notes"), ("Café", "Café")):
            self.assertEqual(check_name(given), name)
        for given in ("", "  ", ".md", "..", "a/../b", "a//b", ".obsidian/x", "a/.hidden",
                      "a /b", "trailing.", "a:b", "a#b", "a|b", "[x]", "a^b", "a\\b", "a\nb",
                      "x" * 1025, "y" * 253 + "/z", 5, None):
            with self.subTest(given=given):
                with self.assertRaises(WikiError):
                    check_name(given)
        self.assertEqual(check_name("Notes.md", "folder"), "Notes.md")  # a folder's isn't cut


class ReadTests(_WikiCase):
    def test_an_empty_wiki_has_nothing_until_a_write_makes_it(self):
        self.assertEqual((self.wiki.pages(), self.wiki.tree()), ([], []))
        with self.assertRaisesRegex(NoPage, "has no pages yet"):
            self.wiki.read("Index")
        self.assertFalse(self.wiki.root.exists())  # reading made nothing
        page = self.wiki.write("Index", "# Home\n")
        self.assertEqual(stat.S_IMODE(os.stat(self.wiki.root).st_mode), 0o700)
        self.assertEqual((page.name, page.text, page.size, page.revision, str(page)),
                         ("Index", "# Home\n", 7, revision_of(b"# Home\n"), "# Home\n"))
        self.assertEqual(self.wiki.read("Index.md"), page)
        self.assertRegex(repr(page), r"\A<page 'Index', revision [0-9a-f]{12}, 7 bytes, "
                                     r"changed \d{4}-\d\d-\d\d \d\d:\d\d>\Z")

    def test_a_listing_has_folders_then_pages_and_files_without_hidden_names(self):
        for name in ("Index.md", "b.md", "a.png", "v1.2 notes.md", "Projects/Pythia.md",
                     ".obsidian/app.json", ".hidden.md", "Projects/.draft.md"):
            self.put(name, "x")
        self.assertEqual([(entry.name, entry.kind, entry.size) for entry in self.wiki.pages()],
                         [("Projects", "folder", 1), ("Index", "page", 1), ("a.png", "file", 1),
                          ("b", "page", 1), ("v1.2 notes", "page", 1)])
        self.assertEqual([entry.name for entry in self.wiki.pages("/Projects/")],
                         ["Projects/Pythia"])
        self.assertEqual([entry.name for entry in self.wiki.tree()],
                         ["Index", "Projects/Pythia", "a.png", "b", "v1.2 notes"])
        with self.assertRaisesRegex(WikiError, "there's no folder 'Nope'"):
            self.wiki.pages("Nope")
        with self.assertRaisesRegex(WikiError, "'Index.md' isn't a folder"):
            self.wiki.pages("Index.md")

    def test_links_that_lead_out_of_the_wiki_are_left_alone(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "Secret.md").write_text("secret")
        self.put("Index.md", "x")
        os.symlink(outside, self.wiki.root / "Out")
        os.symlink(outside / "Secret.md", self.wiki.root / "Secret.md")
        os.symlink(self.wiki.root / "Index.md", self.wiki.root / "Home.md")  # within: read
        self.assertEqual([entry.name for entry in self.wiki.tree()], ["Home", "Index"])
        self.assertEqual([entry.name for entry in self.wiki.pages()], ["Home", "Index"])
        for name in ("Out/Secret", "Secret"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(WikiError, "leads out of the wiki"):
                    self.wiki.read(name)
                with self.assertRaisesRegex(WikiError, "leads out of the wiki"):
                    self.wiki.write(name, "changed")
        with self.assertRaisesRegex(WikiError, "leads out of the wiki"):
            self.wiki.write("Out/New", "x")
        with self.assertRaisesRegex(WikiError, "leads out of the wiki"):
            self.wiki.pages("Out")
        self.assertEqual(sorted(os.listdir(outside)), ["Secret.md"])
        self.assertEqual((outside / "Secret.md").read_text(), "secret")
        # A link within is read, but not written through: a write would replace the link.
        self.assertEqual(self.wiki.read("Home").text, "x")
        with self.assertRaisesRegex(WikiError, "it's a link"):
            self.wiki.write("Home", "y")

    def test_a_page_too_big_or_not_utf_8(self):
        self.put("Big.md", "x" * (wiki_module.MAX_PAGE_BYTES + 1))
        with self.assertRaisesRegex(WikiError, "1,048,577 bytes, more than 1,048,576"):
            self.wiki.read("Big")
        with self.assertRaisesRegex(WikiError, "would be 1,048,577 bytes"):
            self.wiki.write("New", "x" * (wiki_module.MAX_PAGE_BYTES + 1))
        (self.wiki.root / "Latin.md").write_bytes(b"caf\xe9 [[Index]]\n")
        self.assertEqual(self.wiki.read("Latin").text, "caf\ufffd [[Index]]\n")
        with self.assertRaisesRegex(WikiError, "isn't UTF-8 text; write it whole instead"):
            self.wiki.edit("Latin", "caf", "cafe")
        self.wiki.write("Latin", "café\n")
        self.assertEqual(self.text("Latin"), "café\n")
        with self.assertRaisesRegex(WikiError, "without lone surrogates"):
            self.wiki.write("Odd", "\ud800")
        with self.assertRaisesRegex(WikiError, "must be text, not int"):
            self.wiki.write("Odd", 5)

    def test_a_page_that_isnt_there_names_one_that_it_may_mean(self):
        self.put("Projects/Pythia.md", "x")
        self.put("Index.md", "x")
        for name, said in (("Pythia", "; did you mean 'Projects/Pythia'?"),
                           ("pythia", "; did you mean 'Projects/Pythia'?"),
                           ("Areas/Pythai", "; did you mean 'Projects/Pythia'?"),
                           ("Zebra", "there's no page 'Zebra'")):
            with self.subTest(name=name):
                with self.assertRaises(NoPage) as caught:
                    self.wiki.read(name)
                self.assertTrue(str(caught.exception).endswith(said), str(caught.exception))


class LinkTests(_WikiCase):
    def test_links_as_obsidian_and_markdown_write_them_and_none_in_code(self):
        text = textwrap.dedent("""\
            See [[Pythia]], [[Projects/Pythia|the project]] and [[Pythia#Goals]].
            ![[shot.png]] and [notes](Notes/Today.md#Plan "title") and ![alt](img/a%20b.png).
            [[context:feat-1 (12)#L657]], [[context:12#turn-3|turn 3]], [log](context:12#L9).
            Not links: [web](https://example.com), [here](#Goals), `[[code]]`, ``[x](y.md)``.
            ```
            [[fenced]]
            ```
            | a | [[Pythia\\|in a table]] |
            """)
        found = parse_links(text)
        self.assertEqual([(link.kind, link.embed, link.target, link.heading, link.label,
                           link.context, link.line, link.turn) for link in found], [
            ("wiki", False, "Pythia", "", "", None, None, None),
            ("wiki", False, "Projects/Pythia", "", "the project", None, None, None),
            ("wiki", False, "Pythia", "Goals", "", None, None, None),
            ("wiki", True, "shot.png", "", "", None, None, None),
            ("markdown", False, "Notes/Today.md", "Plan", "notes", None, None, None),
            ("markdown", True, "img/a b.png", "", "alt", None, None, None),
            ("wiki", False, "context:feat-1 (12)#L657", "L657", "", "feat-1 (12)", 657, None),
            ("wiki", False, "context:12#turn-3", "turn-3", "turn 3", "12", None, 3),
            ("markdown", False, "context:12#L9", "L9", "log", "12", 9, None),
            ("wiki", False, "Pythia", "", "in a table", None, None, None)])
        self.assertEqual(text[found[0].start:found[0].end], "[[Pythia]]")
        self.assertEqual(text[found[4].start:found[4].end], '[notes](Notes/Today.md#Plan "title")')

    def test_front_matter_gives_a_title_tags_and_aliases(self):
        text = textwrap.dedent("""\
            ---
            title: "Pythia, the project"
            tags: [pythia, '#node']
            aliases:
              - Pythia project
              - PP
            other: ignored
            ---
            # Body
            """)
        self.assertEqual(front_matter(text), {"title": "Pythia, the project",
                                              "tags": ["pythia", "node"],
                                              "aliases": ["Pythia project", "PP"]})
        self.assertEqual(front_matter("---\ntags: a, #b c\nalias: One, Two words\n---\n"),
                         {"tags": ["a", "b", "c"], "aliases": ["One", "Two words"]})
        for text in ("# No front matter\n", "---\ntitle: never closed\n", "", "--- \n---\n"):
            with self.subTest(text=text):
                self.assertEqual(front_matter(text), {})

    def test_a_link_finds_its_page_as_obsidian_does(self):
        for name in ("Index.md", "Pythia.md", "Projects/Pythia.md", "Projects/Plan.md",
                     "Areas/Plan.md", "Areas/Notes/Today.md", "Areas/shot.png"):
            self.put(name, "x")
        for target, source, page in (
                ("Pythia", "Index", "Pythia"),
                ("Pythia", "Projects/Plan", "Projects/Pythia"),  # its own folder's, first
                ("Plan", "Index", "Areas/Plan"),  # of several, the one nearest the top, by name
                ("Projects/Pythia", "Areas/Plan", "Projects/Pythia"),  # a path, from the top
                ("Notes/Today", "Areas/Plan", "Areas/Notes/Today"),  # then from its folder
                ("Notes/Today", "Index", "Areas/Notes/Today"),  # then a path's end
                ("Today", "Index", "Areas/Notes/Today"),  # a name alone, anywhere
                ("today", "Index", "Areas/Notes/Today"),  # then without its case
                ("../Plan", "Areas/Notes/Today", "Areas/Plan"),  # from its folder alone
                ("./Plan", "Areas/Notes/Today", None),
                ("../../Index", "Areas/Notes/Today", "Index"),
                ("../../../Index", "Areas/Notes/Today", None),  # out of the wiki
                ("Pythia.md", "Projects/Plan", "Projects/Pythia"),
                ("Nothing", "Index", None), ("shot.png", "Index", None)):  # a file isn't a page
            with self.subTest(target=target, source=source):
                self.assertEqual(self.wiki.resolve(target, source), page)

    def test_a_pages_links_resolved_and_the_pages_that_link_to_it(self):
        self.put("Index.md", "[[Pythia]] [[Missing]] ![[shot.png]] [n](Areas/Notes.md) "
                             "[[context:12#L3]] [up](../Out.md)")
        self.put("Pythia.md", "Back to [[Index]].")
        self.put("Areas/Notes.md", "Up: [home](../Index.md#Top)")
        self.put("Areas/shot.png", "png")
        links = self.wiki.links("Index")
        self.assertEqual([(each.link.target, each.page, each.file) for each in links.out], [
            ("Pythia", "Pythia", None), ("Missing", None, None),
            ("shot.png", None, "Areas/shot.png"), ("Areas/Notes.md", "Areas/Notes", None),
            ("context:12#L3", None, None), ("../Out.md", None, None)])
        self.assertEqual((links.out[4].link.context, links.out[4].link.line), ("12", 3))
        self.assertEqual(links.back, ("Areas/Notes", "Pythia"))
        self.assertEqual(self.wiki.links("Pythia").back, ("Index",))
        self.assertEqual([repr(each) for each in links.out[:3]],
                         ["<link 'Pythia': page 'Pythia'>", "<link 'Missing': nothing>",
                          "<link 'shot.png': file 'Areas/shot.png'>"])


class ChangeTests(_WikiCase):
    def test_a_write_with_its_base_refuses_a_change_made_meanwhile(self):
        first = self.wiki.write("Plan", "one\n")
        second = self.wiki.write("Plan", "two\n", base=first.revision)
        self.assertEqual(self.text("Plan"), "two\n")
        self.wiki.write("Plan", "three\n", base=second.revision[:8])  # its start will do
        third = revision_of(b"three\n")
        with self.assertRaises(Conflict) as caught:
            self.wiki.write("Plan", "lost\n", base=second.revision)
        self.assertEqual(str(caught.exception),
                         f"page 'Plan' changed since revision {second.revision[:12]}: it's at "
                         f"{third[:12]} now. Read it again, then write.")
        self.put("Plan.md", "an editor's\n")  # a change from outside, too
        with self.assertRaises(Conflict):
            self.wiki.write("Plan", "lost\n", base=third)
        (self.wiki.root / "Plan.md").unlink()
        with self.assertRaisesRegex(Conflict, "is gone since revision"):
            self.wiki.write("Plan", "lost\n", base=third)
        self.assertFalse((self.wiki.root / "Plan.md").exists())
        for base in ("abc", "x" * 12, 7):
            with self.assertRaisesRegex(WikiError, "base must be a page's revision"):
                self.wiki.write("Plan", "lost\n", base=base)

    def test_edit_and_append(self):
        self.wiki.write("Plan", "- a\n- b\n- a\n")
        with self.assertRaisesRegex(WikiError, "holds that text 2 times"):
            self.wiki.edit("Plan", "- a", "- c")
        with self.assertRaisesRegex(WikiError, "doesn't hold that text"):
            self.wiki.edit("Plan", "- z", "- c")
        self.wiki.edit("Plan", "- b\n", "- B\n")
        self.assertEqual(self.text("Plan"), "- a\n- B\n- a\n")
        with self.assertRaises(NoPage):
            self.wiki.edit("Nothing", "a", "b")
        self.wiki.append("Log", "first")
        self.wiki.append("Log", "second\n")
        self.wiki.append("Log", "third")
        self.assertEqual(self.text("Log"), "first\nsecond\nthird")

    def test_a_move_rewrites_the_links_that_it_would_break(self):
        self.put("Index.md", "[[Pythia]], [[Projects/Pythia#Goals|goals]], ![[Projects/Pythia]], "
                             "[md](Projects/Pythia.md#Goals), [[Other]], `[[Projects/Pythia]]`\n")
        self.put("Projects/Pythia.md", "Up: [home](../Index.md), [[Index]], ![[shot.png]]\n")
        self.put("Projects/shot.png", "png")
        self.put("Other.md", "x\n")
        self.assertEqual(self.wiki.move("Projects/Pythia", "Areas/Deep/Pythia"),
                         ["Areas/Deep/Pythia", "Index"])
        # A name alone still finds it; a path is the new one; code isn't a link.
        self.assertEqual(self.text("Index"),
                         "[[Pythia]], [[Areas/Deep/Pythia#Goals|goals]], ![[Areas/Deep/Pythia]], "
                         "[md](Areas/Deep/Pythia.md#Goals), [[Other]], `[[Projects/Pythia]]`\n")
        # Its own links lead from its new folder.
        self.assertEqual(self.text("Areas/Deep/Pythia"),
                         "Up: [home](../../Index.md), [[Index]], ![[shot.png]]\n")
        self.assertFalse((self.wiki.root / "Projects" / "Pythia.md").exists())
        self.assertEqual(self.wiki.links("Areas/Deep/Pythia").back, ("Index",))
        with self.assertRaisesRegex(WikiError, "there's a page 'Other' already"):
            self.wiki.move("Index", "Other")
        with self.assertRaisesRegex(WikiError, "has that name already"):
            self.wiki.move("Other", "Other.md")
        with self.assertRaises(NoPage):
            self.wiki.move("Projects/Pythia", "Elsewhere")

    def test_a_delete_moves_the_page_to_the_trash(self):
        self.wiki.write("Projects/Plan", "one")
        self.assertEqual(self.wiki.delete("Projects/Plan"), ".trash/Projects/Plan.md")
        self.wiki.write("Projects/Plan", "two")
        self.assertEqual(self.wiki.delete("Projects/Plan.md"), ".trash/Projects/Plan 2.md")
        self.assertEqual((self.wiki.root / ".trash/Projects/Plan 2.md").read_text(), "two")
        with self.assertRaises(NoPage):
            self.wiki.read("Projects/Plan")
        with self.assertRaises(NoPage):
            self.wiki.delete("Projects/Plan")
        self.assertEqual(self.wiki.tree(), [])  # the trash is hidden

    def test_a_change_replaces_the_file_whole_and_keeps_its_mode(self):
        path = self.put("Plan.md", "one\n")
        os.chmod(path, 0o640)
        inode = os.stat(path).st_ino
        self.wiki.write("Plan", "two\n")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
        self.assertNotEqual(os.stat(path).st_ino, inode)  # a new file, renamed into place
        self.wiki.write("Fresh", "x")
        self.assertEqual(stat.S_IMODE(os.stat(self.wiki.root / "Fresh.md").st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(self.wiki.root)), [".lock", "Fresh.md", "Plan.md"])

    def test_two_processes_appending_at_once_lose_nothing(self):
        here = self.tmp / "signals"
        here.mkdir()
        script = ("import os, sys, time\n"
                  "from pythia.interaction.wiki import Wiki\n"
                  "wiki, who, count, here = Wiki(sys.argv[1]), sys.argv[2], int(sys.argv[3]), "
                  "sys.argv[4]\n"
                  "open(os.path.join(here, 'ready-' + who), 'w').close()\n"
                  "while not os.path.exists(os.path.join(here, 'go')):\n"
                  "    time.sleep(0.002)\n"
                  "for i in range(count):\n"
                  "    wiki.append('Log', f'{who} {i}')\n")
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(
            [str(_ROOT), *filter(None, [os.environ.get("PYTHONPATH")])])}
        count = 40
        children = [subprocess.Popen([sys.executable, "-c", script, str(self.wiki.root), who,
                                      str(count), str(here)], env=environment)
                    for who in ("a", "b")]
        try:
            deadline = time.monotonic() + 30
            while len(os.listdir(here)) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            (here / "go").touch()
            for child in children:
                self.assertEqual(child.wait(timeout=60), 0)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        self.assertEqual(sorted(self.text("Log").splitlines()),
                         sorted(f"{who} {i}" for who in "ab" for i in range(count)))


class SearchTests(_WikiCase):
    def test_names_first_then_lines_without_regard_to_case(self):
        self.put("Index.md", "# Home\nPythia is here.\nnothing\n")
        self.put("Projects/Pythia.md", "# PYTHIA\n" + "x" * 300 + " pythia\n")
        found = self.wiki.search("pythia")
        self.assertEqual([(match.page, match.line) for match in found],
                         [("Projects/Pythia", 0), ("Index", 2), ("Projects/Pythia", 1),
                          ("Projects/Pythia", 2)])
        self.assertEqual(found[1].text, "Pythia is here.")
        self.assertEqual(len(found[3].text), wiki_module.MATCH_CHARS)
        self.assertTrue(found[3].text.endswith("\u2026"))
        self.assertEqual(repr(found[1]), "<Index:2: Pythia is here.>")
        self.assertEqual(len(self.wiki.search("PYTHIA", limit=2)), 2)
        for bad in ("", "  ", None):
            with self.assertRaisesRegex(WikiError, "needs some text"):
                self.wiki.search(bad)
        with self.assertRaisesRegex(WikiError, "positive integer"):
            self.wiki.search("x", limit=0)


class AttachmentTests(unittest.TestCase):
    def test_an_attachments_type_by_its_first_bytes(self):
        for head, name, kind in ((b"\x89PNG\r\n\x1a\nrest", "a.bin", "image/png"),
                                 (b"\xff\xd8\xff\xe0", "a.jpg", "image/jpeg"),
                                 (b"GIF89a", "a.gif", "image/gif"),
                                 (b"RIFF\0\0\0\0WEBPVP8 ", "a.webp", "image/webp"),
                                 (b"<?xml version='1.0'?>\n<svg xmlns='x'>", "a.SVG",
                                  "image/svg+xml"),
                                 (b"<svg>", "a.txt", "application/octet-stream"),
                                 (b"not a png", "a.png", "application/octet-stream")):
            with self.subTest(name=name):
                self.assertEqual(file_type(head, name), kind)


class HelpTests(_WikiCase):
    def test_help_says_where_it_is_each_method_and_this_contexts_link(self):
        text = wiki_help(self.wiki)
        self.assertIn(f"in {self.wiki.root}/,", text)
        methods = [name for name, value in vars(Wiki).items()
                   if callable(value) and not name.startswith("_") and not isinstance(value, type)]
        self.assertEqual(len(methods), 11)
        for name in methods:
            with self.subTest(name=name):
                self.assertIn(f"wiki.{name}(", text)
        self.assertIn("text field", text)
        self.assertNotIn("Your context", text)
        self.wiki.me = "feat-1 (12)"
        self.assertIn("Your context, in a link: [[context:feat-1 (12)]].", wiki_help(self.wiki))
        self.assertIs(self.wiki.Conflict, Conflict)  # code catches wiki.Conflict


if __name__ == "__main__":
    unittest.main()
