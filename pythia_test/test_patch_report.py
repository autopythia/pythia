"""Unit and end-to-end tests for apply_patch failure diagnostics and messages."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pythia.interaction import Environment
from pythia.interaction import ToolCall
from pythia.interaction import create_apply_patch_tool
from pythia.interaction.local_tools import _patch_report as report
from pythia.interaction.local_tools.patch import _apply_patch_text


def _call(environment: Environment, arguments: dict) -> tuple[bool, str]:
    result = environment.execute_tool_calls(
        (ToolCall(name="apply_patch", call_id="c1", arguments_json=json.dumps(arguments)),)
    )
    item = result.items[0]
    return item.success, item.output


class PatchReportUnitTests(unittest.TestCase):
    def test_window_before_start_of_file_does_not_print_line_zero(self):
        view = report.FileView(["alpha", "beta", "gamma"])
        facts = report.HunkFacts(
            path="t.py",
            number=1,
            count=1,
            first_line=3,
            last_line=7,
            expected=((4, "extra_top"), (5, "alpha"), (6, "beta")),
            written=("extra_top", "alpha", "BETA"),
            added=("BETA",),
            changes=True,
        )
        msg = report.compose([report.hunk_failure(view, facts, (), 0)])
        self.assertIn("(before the start of the file)", msg)
        self.assertNotIn("file line 0", msg)
        self.assertNotIn("(past the end of the file)", msg)

    def test_window_past_end_of_file_notes_end(self):
        view = report.FileView(["alpha", "beta"])
        facts = report.HunkFacts(
            path="t.py",
            number=1,
            count=1,
            first_line=3,
            last_line=7,
            expected=((4, "alpha"), (5, "beta"), (6, "extra_bottom")),
            written=("alpha", "beta", "EXTRA"),
            added=("EXTRA",),
            changes=True,
        )
        msg = report.compose([report.hunk_failure(view, facts, (), 0)])
        self.assertIn("file line 3", msg)
        self.assertIn("(past the end of the file)", msg)

    def test_whitespace_only_line_is_not_double_reported(self):
        found = report.cause("patch line 4", "", "file line 1", "   ")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.kind, "whitespace")
        self.assertEqual(found.detail, "file line 1 has 3 spaces while patch line 4 is empty")
        self.assertNotIn("ends in", found.detail)
        self.assertNotIn("starts with", found.detail)

    def test_empty_expected_guard(self):
        view = report.FileView(["a"])
        facts = report.HunkFacts(
            path="t.py",
            number=1,
            count=1,
            first_line=3,
            last_line=4,
            expected=(),
            written=("b",),
            added=("b",),
            changes=True,
        )
        msg = report.compose([report.hunk_failure(view, facts, (), 0)])
        self.assertIn("no expected context lines", msg)

    def test_long_line_windows_around_first_difference_with_caret(self):
        prefix = "a" * 100
        suffix = "z" * 100
        lines = report.pair("patch line 4", f"{prefix}X{suffix}", "file line 9", f"{prefix}Y{suffix}")
        self.assertEqual(len(lines), 3)
        self.assertIn("…", lines[0])
        self.assertIn("…", lines[1])
        caret_col = lines[2].index("^")
        self.assertEqual(lines[0][caret_col], "X")
        self.assertEqual(lines[1][caret_col], "Y")
        self.assertIn("column 101", lines[2])

    def test_tab_before_difference_omits_caret_but_keeps_column(self):
        lines = report.pair("patch line 4", "\tx = 1", "file line 2", "\tx = 2")
        self.assertEqual(len(lines), 3)
        self.assertNotIn("^", lines[2])
        self.assertIn("column 6", lines[2])

    def test_compose_caps_detailed_and_summarized(self):
        problems = [
            report.Problem(
                lines=(f"unable to apply hunk {i} of 15 to a.py (patch line {i}): detail",),
                summary=f"Also unable to apply hunk {i} of 15 to a.py (patch line {i}).",
                path="a.py",
                hunk=i,
                first_line=i,
                last_line=i,
            )
            for i in range(1, 16)
        ]
        msg = report.compose(problems)
        # 3 detailed + 7 summarized + 1 "…and N more."
        self.assertIn("unable to apply hunk 3 of 15", msg)
        self.assertIn("Also unable to apply hunk 4 of 15", msg)
        self.assertIn("Also unable to apply hunk 10 of 15", msg)
        self.assertNotIn("hunk 11 of 15", msg)
        self.assertIn("…and 5 more.", msg)


class ApplyPatchDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def _apply_expect_error(self, patch: str) -> str:
        with self.assertRaises(ValueError) as ctx:
            _apply_patch_text(self.root, patch, enable_workspace=True)
        return str(ctx.exception)

    def test_gemini_1_near_miss_regression(self):
        lines = [f"line_{i}" for i in range(1, 618)]
        lines.extend(
            [
                "        cases = (",
                '            ("responses", "gpt-5", "https://api.openai.com/v1/responses",',
                '             "bearer"),',
                '            ("messages", "claude-fable-5", "https://api.anthropic.com/v1/messages",',
                '             "x-api-key"),',
                '            ("messages", "claude-opus-5-5", "https://api.anthropic.com/v1/messages",',
                '             "x-api-key"),',
                '            ("gemini", "gemini-4", "https://generativelanguage.googleapis.com",',
                '             "api-key"),',
                "        )",
            ]
        )
        (self.root / "test_auto.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: test_auto.py",
                "@@",
                "         cases = (",
                '             ("responses", "gpt-5", "https://api.openai.com/v1/responses",',
                '              "bearer"),',
                '             ("messages", "claude-fable-5", "https://api.anthropic.com/v1/messages",',
                '              "x-api-key"),',
                '-            ("messages", "claude-opus-5.5", "https://api.anthropic.com/v1/messages",',
                '+            ("messages", "claude-opus-6", "https://api.anthropic.com/v1/messages",',
                '              "x-api-key"),',
                '             ("gemini", "gemini-4", "https://generativelanguage.googleapis.com",',
                '              "api-key"),',
                "         )",
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(patch)
        self.assertIn("unable to apply hunk 1 of 1 to test_auto.py (patch lines 3–14)", msg)
        self.assertIn("9 of the 10 lines it expects match file lines 618–627", msg)
        self.assertIn("shown between backticks:", msg)
        self.assertIn("patch line 9", msg)
        self.assertIn("file line 623", msg)
        self.assertIn("^ column 40", msg)
        self.assertTrue(msg.endswith(report.PATCH_ENDING))

    def test_escaped_quotes_and_consecutive_single_and_multi_line_grouping(self):
        (self.root / "seq.py").write_text(
            "\n".join(
                (
                    'a = "one"',
                    'b = "two"',
                    "keep1",
                    'c = "three"',
                    "keep2",
                    'd = "four"',
                )
            )
            + "\n",
            encoding="utf-8",
        )
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: seq.py",
                "@@",
                ' a = \\"one\\"',
                '-b = \\"two\\"',
                '+b = "TWO"',
                "@@",
                '-c = \\"three\\"',
                '+c = "THREE"',
                "@@",
                '-d = \\"four\\"',
                '+d = "FOUR"',
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(patch)
        self.assertIn("All 2 differ only by backslash escapes", msg)
        self.assertIn('the patch has `\\"` where the file has `"`', msg)
        # Hunks 2 and 3 (each 1 differing line with the same escape cause) group under hunk 1.
        self.assertIn("Hunks 2–3 (patch lines 7–12) fail the same way.", msg)
        self.assertTrue(msg.endswith(report.PATCH_ENDING))

    def test_whitespace_trailing_tabs_and_interior_nbsp(self):
        (self.root / "ws.py").write_text("x = 1   \n\ty = 2\na\u00a0b\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: ws.py",
                "@@",
                "-x = 1",
                "+x = 10",
                "@@",
                "-    y = 2",
                "+    y = 20",
                "@@",
                "-a b",
                "+a c",
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(patch)
        self.assertIn("file line 1 ends in 3 spaces that patch line 4 lacks", msg)
        self.assertIn("file line 2 starts with a tab, patch line 7 with 4 spaces", msg)
        self.assertIn("no-break space (U+00A0)", msg)

    def test_look_alikes_bom_and_curly_quote(self):
        (self.root / "u.txt").write_text("\ufeffhello\nwon\u2019t\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: u.txt",
                "@@",
                "-hello",
                "+hi",
                "@@",
                "-won't",
                "+will",
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(patch)
        self.assertIn("byte order mark (U+FEFF)", msg)
        self.assertIn("U+2019", msg)

    def test_out_of_order_and_overlapping_hunks(self):
        (self.root / "order.py").write_text("a\nb\nc\nd\ne\n", encoding="utf-8")
        out_of_order = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: order.py",
                "@@",
                "-d",
                "+D",
                "@@",
                "-a",
                "+A",
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(out_of_order)
        self.assertIn("above hunk 1 (file line 4)", msg)
        self.assertIn("move this one before hunk 1", msg)

        overlap = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: order.py",
                "@@",
                " a",
                "-b",
                "+B",
                " c",
                "@@",
                " c",
                "-d",
                "+D",
                "*** End Patch",
            )
        )
        msg2 = self._apply_expect_error(overlap)
        self.assertIn("overlap hunk 1 (file lines 1–3)", msg2)
        self.assertIn("merge them into one", msg2)

    def test_already_applied_and_eof_mismatch_and_shifted_lines(self):
        (self.root / "m.py").write_text("one\ntwo\nthree\nfour\nfive\n", encoding="utf-8")
        already = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: m.py",
                "@@",
                " one",
                "-TWO",
                "+two",
                " three",
                "*** End Patch",
            )
        )
        self.assertIn("already made; leave this hunk out", self._apply_expect_error(already))

        eof_bad = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: m.py",
                "@@",
                "-two",
                "+TWO",
                "*** End of File",
                "*** End Patch",
            )
        )
        eof_msg = self._apply_expect_error(eof_bad)
        self.assertIn("*** End of File (patch line 6) says they end the file", eof_msg)
        self.assertIn("5 lines", eof_msg)

        extra_line = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: m.py",
                "@@",
                " one",
                " two",
                " EXTRA",
                "-three",
                "+THREE",
                " four",
                "*** End Patch",
            )
        )
        self.assertIn("Patch line 6 is extra: leave it out", self._apply_expect_error(extra_line))

        missing_line = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: m.py",
                "@@",
                " one",
                " two",
                "-four",
                "+FOUR",
                " five",
                "*** End Patch",
            )
        )
        self.assertIn("leaves out file line 3: add it", self._apply_expect_error(missing_line))

    def test_multi_file_errors_reported_together(self):
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        (self.root / "b.txt").write_text("two\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: a.txt",
                "@@",
                "-wrong_a",
                "+x",
                "*** Update File: b.txt",
                "@@",
                "-wrong_b",
                "+y",
                "*** Update File: c.txt",
                "@@",
                "-z",
                "+Z",
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(patch)
        self.assertIn("unable to apply hunk 1 of 1 to a.txt", msg)
        self.assertIn("unable to apply hunk 1 of 1 to b.txt", msg)
        self.assertIn("cannot access missing file: c.txt", msg)

    def test_missing_plus_whole_file_slice_and_empty_line(self):
        whole = "\n".join(("*** Begin Patch", "*** Add File: new.py", "a = 1", "b = 2", "*** End Patch"))
        msg = self._apply_expect_error(whole)
        self.assertIn("none of these 2 lines do", msg)
        self.assertIn("patch line 3 | `a = 1`", msg)

        part = "\n".join(
            ("*** Begin Patch", "*** Add File: new.py", "+a = 1", "b = 2", "c = 3", "+d = 4", "*** End Patch")
        )
        msg2 = self._apply_expect_error(part)
        self.assertIn("patch lines 4–5 (2 lines) don't", msg2)
        self.assertIn("patch line 4 | `b = 2`", msg2)

        empty = "\n".join(("*** Begin Patch", "*** Add File: new.py", "+a = 1", "", "+b = 2", "*** End Patch"))
        msg3 = self._apply_expect_error(empty)
        self.assertIn("this line is empty", msg3)
        self.assertIn("patch line 4 | ``", msg3)

    def test_empty_update_hunk_notes_preceding_context_only_hunk(self):
        (self.root / "r.md").write_text("hello\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: r.md",
                "@@",
                " hello",
                "@@",
                "*** End Patch",
            )
        )
        msg = self._apply_expect_error(patch)
        self.assertIn("patch line 5: the `@@` in *** Update File: r.md starts an empty hunk", msg)
        self.assertIn("Hunk 1 (patch lines 3–4) has no `+` or `-` lines either", msg)

    def test_trailing_after_end_patch_and_space_prefixed_context_line_preserved(self):
        (self.root / "doc.txt").write_text("before\n*** End Patch\n", encoding="utf-8")
        # Valid space-prefixed context line matching "*** End Patch" MUST still work!
        valid = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: doc.txt",
                "@@",
                "-before",
                "+after",
                " *** End Patch",
                "*** End Patch",
            )
        )
        self.assertEqual(_apply_patch_text(self.root, valid, enable_workspace=True), "M doc.txt")
        self.assertEqual((self.root / "doc.txt").read_text(encoding="utf-8"), "after\n*** End Patch\n")

        # Trailing blank lines after *** End Patch are ignored; non-blank trailing content fails clearly.
        blank = "*** Begin Patch\n*** Add File: a.txt\n+hi\n*** End Patch\n\n"
        self.assertEqual(_apply_patch_text(self.root, blank, enable_workspace=True), "A a.txt")
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "hi\n")

        fence = "*** Begin Patch\n*** Update File: doc.txt\n@@\n-after\n+x\n*** End Patch\n```\n"
        self.assertIn("patch line 7: unexpected code fence after '*** End Patch'", self._apply_expect_error(fence))

        extra = "*** Begin Patch\n*** Delete File: doc.txt\n*** End Patch\n*** Begin Patch\n"
        extra_msg = self._apply_expect_error(extra)
        self.assertIn("patch line 4: unexpected line after '*** End Patch'", extra_msg)
        self.assertIn("`*** Begin Patch`", extra_msg)

    def test_parse_hints_begin_patch_indented_delete_body_and_unified_counts(self):
        missing_begin = "*** Update File: a.txt\n@@\n-a\n+b\n*** End Patch\n"
        self.assertIn("a V4A patch must start with '*** Begin Patch'", self._apply_expect_error(missing_begin))

        fenced = "```diff\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\n```\n"
        self.assertIn("patch line 2: '*** Begin Patch' must be the first line", self._apply_expect_error(fenced))

        one_line = "*** Begin Patch\\n*** Add File: a.txt\\n+x\\n*** End Patch"
        self.assertIn("literal `\\n`", self._apply_expect_error(one_line))

        indented = "*** Begin Patch\n    *** Add File: a.txt\n+x\n*** End Patch\n"
        self.assertIn("Remove the leading indentation", self._apply_expect_error(indented))

        delete_body = "*** Begin Patch\n*** Delete File: a.txt\n-old\n*** End Patch\n"
        self.assertIn("'*** Delete File' takes no body lines", self._apply_expect_error(delete_body))

        bad_counts = "\n".join(
            (
                "--- a/a.txt",
                "+++ b/a.txt",
                "@@ -1,3 +1,2 @@",
                " a",
                "+b",
                "+c",
                "+d",
                " e",
            )
        )
        count_msg = self._apply_expect_error(bad_counts)
        self.assertIn("hunk 1 of a.txt (patch line 3, `@@ -1,3 +1,2 @@`)", count_msg)
        self.assertIn("5 lines on the new side (header says 2)", count_msg)
        self.assertIn("V4A form", count_msg)

        quoted = '--- "a/caf\\303\\251.txt"\n+++ "b/caf\\303\\251.txt"\n@@ -1 +1 @@\n-a\n+b\n'
        self.assertIn("quoted unified diff path", self._apply_expect_error(quoted))

    def test_paths_arguments_encoding_and_commit_rollback(self):
        (self.root / "patch.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "sub").mkdir()

        # Missing file suggests sibling + Add File.
        missing = "*** Begin Patch\n*** Update File: patches.py\n@@\n-x\n+y\n*** End Patch\n"
        msg = self._apply_expect_error(missing)
        self.assertIn("cannot access missing file: patches.py.", msg)
        self.assertIn("Did you mean patch.py?", msg)
        self.assertIn("use *** Add File", msg)

        # Adding an existing directory names it as a directory.
        add_dir = "*** Begin Patch\n*** Add File: sub\n+hi\n*** End Patch\n"
        self.assertIn("existing directory", self._apply_expect_error(add_dir))

        # Workspace escape names the workspace root.
        esc = "*** Begin Patch\n*** Add File: ../out.txt\n+x\n*** End Patch\n"
        esc_msg = self._apply_expect_error(esc)
        self.assertIn("escapes workspace", esc_msg)
        self.assertIn(str(self.root), esc_msg)

        # Unpaired surrogate caught up front with exact line.
        surrogate = "*** Begin Patch\n*** Add File: bad.txt\n+ok\n+\ud800\n*** End Patch\n"
        sur_msg = self._apply_expect_error(surrogate)
        self.assertIn("patch line 4 contains U+D800", sur_msg)
        self.assertIn("unpaired surrogate", sur_msg)

        # NUL byte in path.
        nul = "*** Begin Patch\n*** Add File: a\x00b.txt\n+x\n*** End Patch\n"
        self.assertIn("patch line 2: the path contains a NUL character", self._apply_expect_error(nul))

        # Wrong argument name (`input` instead of `patch`).
        env = Environment((create_apply_patch_tool(self.root),))
        ok, out = _call(env, {"input": "*** Begin Patch\n*** End Patch"})
        self.assertFalse(ok)
        self.assertIn("apply_patch's argument is patch; this call had input.", out)

        # Path traversing a regular file fails clearly AND cleans up newly created directories.
        traverse = "\n".join(
            (
                "*** Begin Patch",
                "*** Add File: new/deep/first.txt",
                "+hello",
                "*** Add File: patch.py/child.txt",
                "+bad",
                "*** End Patch",
            )
        )
        trav_msg = self._apply_expect_error(traverse)
        self.assertIn("cannot write patch.py/child.txt: patch.py is a file, not a directory.", trav_msg)
        self.assertTrue(trav_msg.endswith(report.PLAIN_ENDING))
        self.assertFalse((self.root / "new").exists())

        # Failed rollback must NOT claim "No file was changed" and must list unrestored files.
        (self.root / "a.txt").write_text("orig_a\n", encoding="utf-8")
        (self.root / "b.txt").write_text("orig_b\n", encoding="utf-8")
        two_file = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: a.txt",
                "@@",
                "-orig_a",
                "+new_a",
                "*** Update File: b.txt",
                "@@",
                "-orig_b",
                "+new_b",
                "*** End Patch",
            )
        )
        real_write_bytes = Path.write_bytes
        a_writes = 0
        b_writes = 0

        def flaky_write_bytes(path_self: Path, data: bytes):
            nonlocal a_writes, b_writes
            if path_self.name == "b.txt":
                b_writes += 1
                if b_writes == 1:
                    raise OSError(28, "No space left on device")
            if path_self.name == "a.txt":
                a_writes += 1
                if a_writes == 2:
                    raise OSError(13, "Permission denied")
            return real_write_bytes(path_self, data)

        with mock.patch.object(Path, "write_bytes", flaky_write_bytes):
            rb_msg = self._apply_expect_error(two_file)
        self.assertIn("writing b.txt failed: No space left on device.", rb_msg)
        self.assertIn("Rollback could not restore: a.txt (Permission denied)", rb_msg)
        self.assertNotIn("No file was changed", rb_msg)


if __name__ == "__main__":
    unittest.main()
