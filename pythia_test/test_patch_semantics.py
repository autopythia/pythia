"""Tests for apply_patch matching, parsing, line-ending, binary, and special-file semantics."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pythia.interaction.apply_patch import _UsageError
from pythia.interaction.apply_patch import _argument_patch
from pythia.interaction.local_tools.patch import _apply_patch_text


class ApplyPatchSemanticsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def _apply(self, patch: str) -> str:
        return _apply_patch_text(self.root, patch, enable_workspace=True)

    def _expect_error(self, patch: str) -> str:
        with self.assertRaises(ValueError) as ctx:
            self._apply(patch)
        return str(ctx.exception)

    def test_exact_match_remains_strict_for_trailing_whitespace(self):
        (self.root / "t.py").write_text("x = 1   \n", encoding="utf-8")
        patch = "*** Begin Patch\n*** Update File: t.py\n@@\n-x = 1\n+x = 2\n*** End Patch\n"
        msg = self._expect_error(patch)
        self.assertIn("ends in 3 spaces", msg)
        self.assertEqual((self.root / "t.py").read_text(encoding="utf-8"), "x = 1   \n")

    def test_v4a_accepts_missing_initial_hunk_header(self):
        (self.root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        patch = "*** Begin Patch\n*** Update File: a.txt\n-one\n+ONE\n two\n*** End Patch\n"
        self.assertEqual(self._apply(patch), "M a.txt")
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "ONE\ntwo\n")

        # Non-hunk text before any @@ still fails with a clear message.
        bad = "*** Begin Patch\n*** Update File: a.txt\nnot a hunk line\n*** End Patch\n"
        self.assertIn("comes before any `@@` header", self._expect_error(bad))

    def test_v4a_plus_only_hunks_rejected_unanchored_allowed_when_positioned(self):
        (self.root / "code.py").write_text("def a():\n    pass\n\ndef b():\n    pass\n", encoding="utf-8")

        # Unanchored +-only hunk on a non-empty file is rejected (prevents silent mis-insertion).
        unanchored = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: code.py",
                "@@",
                "+def extra():",
                "+    pass",
                "*** End Patch",
            )
        )
        msg = self._expect_error(unanchored)
        self.assertIn("only `+` lines and no context lines", msg)

        # With *** End of File: appends at EOF.
        append_eof = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: code.py",
                "@@",
                "+",
                "+def c():",
                "+    return 3",
                "*** End of File",
                "*** End Patch",
            )
        )
        self.assertEqual(self._apply(append_eof), "M code.py")
        self.assertTrue((self.root / "code.py").read_text(encoding="utf-8").endswith("def c():\n    return 3\n"))

        # With @@ anchor: inserts right after the anchor line (even at last line).
        anchored = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: code.py",
                "@@ def c():",
                "+    # anchored insert",
                "*** End Patch",
            )
        )
        self.assertEqual(self._apply(anchored), "M code.py")
        self.assertIn("def c():\n    # anchored insert\n    return 3\n", (self.root / "code.py").read_text(encoding="utf-8"))

        # Into an empty file: allowed.
        (self.root / "empty.txt").write_bytes(b"")
        into_empty = "*** Begin Patch\n*** Update File: empty.txt\n@@\n+first\n*** End Patch\n"
        self.assertEqual(self._apply(into_empty), "M empty.txt")
        self.assertEqual((self.root / "empty.txt").read_text(encoding="utf-8"), "first")

    def test_v4a_text_anchor_disambiguates_and_diagnoses(self):
        (self.root / "funcs.py").write_text(
            "def a():\n    return None\n\ndef b():\n    return None\n\nclass Foo(Base):\n    x = 1\n",
            encoding="utf-8",
        )
        # Anchor targets b() rather than a(), and prefix `class Foo` matches `class Foo(Base):`.
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: funcs.py",
                "@@ def b():",
                "-    return None",
                "+    return 2",
                "@@ class Foo",
                "-    x = 1",
                "+    x = 2",
                "*** End Patch",
            )
        )
        self.assertEqual(self._apply(patch), "M funcs.py")
        self.assertEqual(
            (self.root / "funcs.py").read_text(encoding="utf-8"),
            "def a():\n    return None\n\ndef b():\n    return 2\n\nclass Foo(Base):\n    x = 2\n",
        )

        # Anchor repeated as first context line also works.
        repeat = "*** Begin Patch\n*** Update File: funcs.py\n@@ def a():\n def a():\n-    return None\n+    return 1\n*** End Patch\n"
        self.assertEqual(self._apply(repeat), "M funcs.py")
        self.assertIn("def a():\n    return 1\n", (self.root / "funcs.py").read_text(encoding="utf-8"))

        # Missing anchor gives clear message.
        missing_anchor = "*** Begin Patch\n*** Update File: funcs.py\n@@ def nope():\n-    return 1\n+    return 9\n*** End Patch\n"
        self.assertIn("no line of the file reads that", self._expect_error(missing_anchor))

        # Anchor below the expected lines explains ordering.
        before_anchor = "*** Begin Patch\n*** Update File: funcs.py\n@@ def b():\n-    return 1\n+    return 9\n*** End Patch\n"
        self.assertIn("they must come after it", self._expect_error(before_anchor))

        # Out-of-order anchor reports hunk ordering.
        ooo_anchor = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: funcs.py",
                "@@ def b():",
                "-    return 2",
                "+    return 20",
                "@@ def a():",
                "-    return 1",
                "+    return 10",
                "*** End Patch",
            )
        )
        self.assertIn("move this one before hunk 1", self._expect_error(ooo_anchor))

    def test_v4a_unified_range_header_is_hint_not_literal_anchor(self):
        # Gemini emits `@@ -a,b +c,d @@` inside V4A patches; must work and disambiguate.
        (self.root / "dup.py").write_text(
            "def a():\n    return None\n\ndef b():\n    return None\n",
            encoding="utf-8",
        )
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: dup.py",
                "@@ -5,1 +5,1 @@",
                "-    return None",
                "+    return 2",
                "*** End Patch",
            )
        )
        self.assertEqual(self._apply(patch), "M dup.py")
        self.assertEqual(
            (self.root / "dup.py").read_text(encoding="utf-8"),
            "def a():\n    return None\n\ndef b():\n    return 2\n",
        )

    def test_v4a_context_only_positioning_hunk_still_works(self):
        (self.root / "pos.py").write_text("def a():\n    x = 1\n\ndef b():\n    x = 1\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: pos.py",
                "@@",
                " def b():",
                "@@",
                "-    x = 1",
                "+    x = 2",
                "*** End Patch",
            )
        )
        self.assertEqual(self._apply(patch), "M pos.py")
        self.assertEqual(
            (self.root / "pos.py").read_text(encoding="utf-8"),
            "def a():\n    x = 1\n\ndef b():\n    x = 2\n",
        )

    def test_eof_hunk_cannot_overlap_earlier_hunk(self):
        (self.root / "eof.txt").write_text("a\nb\nc\n", encoding="utf-8")
        patch = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: eof.txt",
                "@@",
                " b",
                "-c",
                "+C",
                "@@",
                "-c",
                "+C2",
                "*** End of File",
                "*** End Patch",
            )
        )
        self.assertIn("overlap hunk 1", self._expect_error(patch))

    def test_unified_old_start_disambiguates_and_pure_insert_places_accurately(self):
        (self.root / "u.txt").write_text("x\na\nx\nb\nx\nc\nx\n", encoding="utf-8")
        patch = "--- a/u.txt\n+++ b/u.txt\n@@ -7,1 +7,1 @@\n-x\n+X\n"
        self.assertEqual(self._apply(patch), "M u.txt")
        self.assertEqual((self.root / "u.txt").read_text(encoding="utf-8"), "x\na\nx\nb\nx\nc\nX\n")

        # Pure unified insertion after line 2 (@@ -2,0 +3,1 @@).
        ins = "--- a/u.txt\n+++ b/u.txt\n@@ -2,0 +3,1 @@\n+INSERTED\n"
        self.assertEqual(self._apply(ins), "M u.txt")
        self.assertEqual(
            (self.root / "u.txt").read_text(encoding="utf-8"),
            "x\na\nINSERTED\nx\nb\nx\nc\nX\n",
        )

    def test_unified_hunk_overflow_is_rejected_not_silently_dropped(self):
        (self.root / "o.txt").write_text("a\n", encoding="utf-8")
        patch = "--- a/o.txt\n+++ b/o.txt\n@@ -1,1 +1,1 @@\n-a\n+b\n+c\n"
        msg = self._expect_error(patch)
        self.assertIn("2 lines on the new side (header says 1)", msg)
        self.assertEqual((self.root / "o.txt").read_text(encoding="utf-8"), "a\n")

    def test_crlf_and_form_feed_and_unicode_separators_preserved(self):
        # CRLF preserved when patched with LF patch.
        (self.root / "win.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
        patch = "*** Begin Patch\n*** Update File: win.txt\n@@\n one\n-two\n+TWO\n three\n*** End Patch\n"
        self.assertEqual(self._apply(patch), "M win.txt")
        self.assertEqual((self.root / "win.txt").read_bytes(), b"one\r\nTWO\r\nthree\r\n")

        # LF preserved when patched with CRLF patch.
        (self.root / "unix.txt").write_bytes(b"one\ntwo\n")
        crlf_patch = "*** Begin Patch\r\n*** Update File: unix.txt\r\n@@\r\n-one\r\n+ONE\r\n*** End Patch\r\n"
        self.assertEqual(self._apply(crlf_patch), "M unix.txt")
        self.assertEqual((self.root / "unix.txt").read_bytes(), b"ONE\ntwo\n")

        # Form feed (\x0c) and Unicode U+2028 are not split into newlines.
        (self.root / "ff.py").write_bytes("a = 1\n\x0c\ns = '\u2028'\nb = 2\n".encode("utf-8"))
        ff_patch = "*** Begin Patch\n*** Update File: ff.py\n@@\n-b = 2\n+b = 3\n*** End Patch\n"
        self.assertEqual(self._apply(ff_patch), "M ff.py")
        self.assertEqual((self.root / "ff.py").read_bytes(), "a = 1\n\x0c\ns = '\u2028'\nb = 3\n".encode("utf-8"))

    def test_unified_no_newline_at_end_of_file(self):
        # Add trailing newline.
        (self.root / "n.txt").write_bytes(b"a\nb")
        add_nl = "--- a/n.txt\n+++ b/n.txt\n@@ -1,2 +1,2 @@\n a\n-b\n\\ No newline at end of file\n+b\n"
        self.assertEqual(self._apply(add_nl), "M n.txt")
        self.assertEqual((self.root / "n.txt").read_bytes(), b"a\nb\n")

        # Remove trailing newline.
        rm_nl = "--- a/n.txt\n+++ b/n.txt\n@@ -1,2 +1,2 @@\n a\n-b\n+b\n\\ No newline at end of file\n"
        self.assertEqual(self._apply(rm_nl), "M n.txt")
        self.assertEqual((self.root / "n.txt").read_bytes(), b"a\nb")

        # New file without trailing newline.
        new_no_nl = "--- /dev/null\n+++ b/no_nl.txt\n@@ -0,0 +1 @@\n+hello\n\\ No newline at end of file\n"
        self.assertEqual(self._apply(new_no_nl), "A no_nl.txt")
        self.assertEqual((self.root / "no_nl.txt").read_bytes(), b"hello")

    def test_plain_diff_u_edits_destination_in_place_not_rename(self):
        (self.root / "x.py").write_text("old\n", encoding="utf-8")
        patch = (
            "--- x.py.orig\t2026-12-08 10:00:00 +0000\n"
            "+++ x.py\t2026-12-08 10:00:05 +0000\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        self.assertEqual(self._apply(patch), "M x.py")
        self.assertEqual((self.root / "x.py").read_text(encoding="utf-8"), "new\n")

    def test_git_empty_new_and_deleted_files_and_no_silent_drops(self):
        # Empty new file (including path with spaces) and empty deleted file.
        (self.root / "gone.txt").write_bytes(b"")
        git_empty = "\n".join(
            (
                "diff --git a/empty file.txt b/empty file.txt",
                "new file mode 100644",
                "index 0000000..e69de29",
                "diff --git a/gone.txt b/gone.txt",
                "deleted file mode 100644",
                "index e69de29..0000000",
            )
        )
        self.assertEqual(
            self._apply(git_empty).splitlines(),
            ["A empty file.txt", "D gone.txt"],
        )
        self.assertEqual((self.root / "empty file.txt").read_bytes(), b"")
        self.assertFalse((self.root / "gone.txt").exists())

        # Copy diffs (both pure copy and copy-with-edits) are rejected cleanly.
        (self.root / "src.txt").write_text("hi\n", encoding="utf-8")
        copy_pure = "diff --git a/src.txt b/dst.txt\nsimilarity index 100%\ncopy from src.txt\ncopy to dst.txt\n"
        self.assertIn("git copy diffs are not supported", self._expect_error(copy_pure))
        copy_edit = (
            "diff --git a/src.txt b/dst.txt\nsimilarity index 80%\n"
            "copy from src.txt\ncopy to dst.txt\n--- a/src.txt\n+++ b/dst.txt\n@@ -1 +1 @@\n-hi\n+bye\n"
        )
        self.assertIn("git copy diffs are not supported", self._expect_error(copy_edit))
        self.assertTrue((self.root / "src.txt").exists())

        # Mode-only diff is rejected instead of silently dropped.
        mode_only = "diff --git a/src.txt b/src.txt\nold mode 100644\nnew mode 100755\n"
        self.assertIn("mode-only diffs are not supported", self._expect_error(mode_only))

        # Orphan --- without +++ is rejected instead of silently dropped.
        orphan = "--- a/src.txt\n@@ -1 +1 @@\n-hi\n+bye\n"
        self.assertIn("without a following '+++ ' header", self._expect_error(orphan))

    def test_binary_file_delete_and_hunkless_moves(self):
        payload = b"\x89PNG\r\n\x1a\n\x00\xff\xfe\x80"
        (self.root / "a.bin").write_bytes(payload)
        (self.root / "b.bin").write_bytes(payload)
        (self.root / "c.bin").write_bytes(payload)

        v4a = "\n".join(
            (
                "*** Begin Patch",
                "*** Delete File: a.bin",
                "*** Update File: b.bin",
                "*** Move to: b_moved.bin",
                "*** End Patch",
            )
        )
        self.assertEqual(self._apply(v4a).splitlines(), ["D a.bin", "R b.bin -> b_moved.bin"])
        self.assertFalse((self.root / "a.bin").exists())
        self.assertFalse((self.root / "b.bin").exists())
        self.assertEqual((self.root / "b_moved.bin").read_bytes(), payload)

        git_rename = "diff --git a/c.bin b/c_moved.bin\nsimilarity index 100%\nrename from c.bin\nrename to c_moved.bin\n"
        self.assertEqual(self._apply(git_rename), "R c.bin -> c_moved.bin")
        self.assertFalse((self.root / "c.bin").exists())
        self.assertEqual((self.root / "c_moved.bin").read_bytes(), payload)

    def test_fifo_is_rejected_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unavailable")
        fifo = self.root / "named_pipe"
        os.mkfifo(fifo)
        for patch in (
            "*** Begin Patch\n*** Update File: named_pipe\n@@\n-a\n+b\n*** End Patch\n",
            "*** Begin Patch\n*** Delete File: named_pipe\n*** End Patch\n",
            "*** Begin Patch\n*** Update File: named_pipe\n*** Move to: other\n*** End Patch\n",
        ):
            msg = self._expect_error(patch)
            self.assertIn("regular files", msg)
            self.assertIn("named_pipe", msg)

    def test_move_preserves_executable_file_mode(self):
        script = self.root / "run.sh"
        script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        os.chmod(script, 0o755)
        expected_mode = script.stat().st_mode & 0o7777

        v4a = "*** Begin Patch\n*** Update File: run.sh\n*** Move to: run2.sh\n@@\n-echo hi\n+echo bye\n*** End Patch\n"
        self.assertEqual(self._apply(v4a), "R run.sh -> run2.sh")
        self.assertEqual((self.root / "run2.sh").stat().st_mode & 0o7777, expected_mode)

        git_mv = "diff --git a/run2.sh b/run3.sh\nsimilarity index 100%\nrename from run2.sh\nrename to run3.sh\n"
        self.assertEqual(self._apply(git_mv), "R run2.sh -> run3.sh")
        self.assertEqual((self.root / "run3.sh").stat().st_mode & 0o7777, expected_mode)

    def test_aliased_paths_share_staged_state_and_self_move_works(self):
        real_dir = self.root / "real"
        real_dir.mkdir()
        (real_dir / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        if hasattr(os, "symlink"):
            (self.root / "link").symlink_to(real_dir, target_is_directory=True)
            aliased = "\n".join(
                (
                    "*** Begin Patch",
                    "*** Update File: real/a.txt",
                    "@@",
                    "-one",
                    "+ONE",
                    "*** Update File: link/a.txt",
                    "@@",
                    " ONE",
                    "-two",
                    "+TWO",
                    "*** End Patch",
                )
            )
            self.assertEqual(self._apply(aliased).splitlines(), ["M real/a.txt", "M link/a.txt"])
            self.assertEqual((real_dir / "a.txt").read_text(encoding="utf-8"), "ONE\nTWO\n")

        # Self-move via `./` is recognized as the same file rather than "existing file".
        self_mv = "*** Begin Patch\n*** Update File: real/a.txt\n*** Move to: ./real/a.txt\n@@\n-ONE\n+first\n*** End Patch\n"
        self.assertEqual(self._apply(self_mv), "R real/a.txt -> ./real/a.txt")
        self.assertEqual((real_dir / "a.txt").read_text(encoding="utf-8"), "first\nTWO\n")

        # With workspace policy disabled, `real/../real/a.txt` aliases `real/a.txt`.
        dotdot = "\n".join(
            (
                "*** Begin Patch",
                "*** Update File: real/a.txt",
                "@@",
                "-first",
                "+FIRST",
                "*** Update File: real/../real/a.txt",
                "@@",
                " FIRST",
                "-TWO",
                "+SECOND",
                "*** End Patch",
            )
        )
        _apply_patch_text(self.root, dotdot, enable_workspace=False)
        self.assertEqual((real_dir / "a.txt").read_text(encoding="utf-8"), "FIRST\nSECOND\n")

    def test_trailing_slash_on_file_path_is_rejected(self):
        patch = "*** Begin Patch\n*** Add File: folder/\n+x\n*** End Patch\n"
        self.assertIn("cannot end with '/'", self._expect_error(patch))
        self.assertFalse((self.root / "folder").exists())

    def test_unrecognized_or_orphan_git_diff_block_is_not_silently_dropped(self):
        orphan_in_git = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n@@ -1 +1 @@\n-x\n+y\n"
        self.assertIn("without a following '+++ ' header", self._expect_error(orphan_in_git))

        empty_git = "diff --git a/a.txt b/a.txt\nindex 1111111..2222222 100644\n"
        self.assertIn("no file headers or supported file operation", self._expect_error(empty_git))

    def test_rollback_skips_untouched_files_and_restores_file_replaced_by_dir(self):
        (self.root / "a.txt").write_text("orig_a\n", encoding="utf-8")
        (self.root / "b.txt").write_text("orig_b\n", encoding="utf-8")
        (self.root / "c.txt").write_text("orig_c\n", encoding="utf-8")

        # Untouched c.txt must never have write_bytes called on rollback when b.txt fails.
        written_names = []
        real_write_bytes = Path.write_bytes

        def spy_write(path_self: Path, data: bytes):
            written_names.append(path_self.name)
            if path_self.name == "b.txt" and written_names.count("b.txt") == 1:
                raise OSError(28, "No space left on device")
            return real_write_bytes(path_self, data)

        three = "\n".join(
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
                "*** Update File: c.txt",
                "@@",
                "-orig_c",
                "+new_c",
                "*** End Patch",
            )
        )
        with mock.patch.object(Path, "write_bytes", spy_write):
            msg = self._expect_error(three)
        self.assertIn("No file was changed.", msg)
        self.assertNotIn("c.txt", written_names)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "orig_a\n")

        # Delete file a.txt, create directory a.txt/child.txt, then fail on b.txt -> a.txt restored!
        replace_with_dir = "\n".join(
            (
                "*** Begin Patch",
                "*** Delete File: a.txt",
                "*** Add File: a.txt/child.txt",
                "+child",
                "*** Update File: b.txt",
                "@@",
                "-orig_b",
                "+new_b",
                "*** End Patch",
            )
        )
        b_fails = 0

        def fail_b_once(path_self: Path, data: bytes):
            nonlocal b_fails
            if path_self.name == "b.txt" and b_fails == 0:
                b_fails += 1
                raise OSError(28, "No space left on device")
            return real_write_bytes(path_self, data)

        with mock.patch.object(Path, "write_bytes", fail_b_once):
            msg2 = self._expect_error(replace_with_dir)
        self.assertIn("No file was changed.", msg2)
        self.assertTrue((self.root / "a.txt").is_file())
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "orig_a\n")

    def test_cli_single_line_check_ignores_form_feed(self):
        with self.assertRaises(_UsageError):
            _argument_patch("one\x0ctwo")


if __name__ == "__main__":
    unittest.main()
