"""Tests for pythia.tools.hfget against two loopback servers: a fake Hub, and a fake storage
host on another origin where the Hub redirects LFS/Xet files. Run from the checkout:

    python3 -m unittest pythia_test.test_hfget
"""
import contextlib
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from pythia.tools import hfget

REPO = "org/data"
TOKEN = "hf_test_token_0123456789"
COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def git_oid(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Fake:
    """What the two servers serve, the faults they inject, and what they saw."""

    def __init__(self):
        self.repo_type = "dataset"
        self.commits = {}  # commit -> {path: (content, is_lfs)}
        self.branches = {}
        self.blobs = {}  # sha256 -> content, for the storage host
        self.requests = []
        self.lock = threading.Lock()
        self.page_size = 2
        self.after_revision = None  # called after each revision lookup
        self.fail = {}  # URL path -> [(status, headers)] to answer first, once each
        self.cut_after = {}  # blob key -> bytes to send before dropping the connection (once)
        self.ignore_range = False
        self.corrupt = set()  # blob keys served with one byte flipped
        self.served = {}  # blob key -> body bytes sent
        self.extra_entries = []
        self.commit_header = None  # X-Repo-Commit to send instead of the requested commit
        self.storage_port = None

    def add_commit(self, commit, files):
        self.commits[commit] = files
        for content, lfs in files.values():
            if lfs:
                self.blobs[sha256(content)] = content

    def entries(self, commit):
        files, dirs, out = self.commits[commit], set(), []
        for path, (content, lfs) in sorted(files.items()):
            parts = path.split("/")
            dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
            entry = {"type": "file", "oid": git_oid(content), "size": len(content), "path": path}
            if lfs:
                pointer = (f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha256(content)}\n"
                           f"size {len(content)}\n").encode()
                entry.update(oid=git_oid(pointer), lfs={"oid": sha256(content), "size": len(content),
                                                        "pointerSize": len(pointer)})
            out.append(entry)
        directories = [{"type": "directory", "oid": "0" * 40, "size": 0, "path": d} for d in sorted(dirs)]
        return directories + out + self.extra_entries

    def requests_to(self, server, fragment=""):
        return [r for r in self.requests if r["server"] == server and fragment in r["path"]]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def fake(self):
        return self.server.fake

    def record(self):
        with self.fake.lock:
            self.fake.requests.append({"server": self.server.name, "method": self.command, "path": self.path,
                                       "auth": self.headers.get("Authorization"),
                                       "range": self.headers.get("Range")})

    def reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, obj, status=200, headers=()):
        self.reply(status, json.dumps(obj).encode(), [("Content-Type", "application/json")] + list(headers))

    def injected(self):
        path = urllib.parse.urlsplit(self.path).path
        with self.fake.lock:
            pending = self.fake.fail.get(path)
            if not pending:
                return False
            status, headers = pending.pop(0)
        self.reply(status, b'{"error": "injected"}', list(headers.items()))
        return True

    def send_content(self, content, key):
        fake, start = self.fake, 0
        requested = self.headers.get("Range")
        if requested and not fake.ignore_range:
            start = int(re.fullmatch(r"bytes=(\d+)-", requested).group(1))
            if start >= len(content):
                return self.reply(416, headers=[("Content-Range", f"bytes */{len(content)}")])
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(content) - 1}/{len(content)}")
        else:
            self.send_response(200)
        body = content[start:]
        if key in fake.corrupt and body:
            body = bytes([body[0] ^ 1]) + body[1:]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with fake.lock:
            cut = fake.cut_after.pop(key, None)
        if cut is not None and cut < len(body):
            body = body[:cut]  # then the connection closes short of Content-Length
        self.wfile.write(body)
        with fake.lock:
            fake.served[key] = fake.served.get(key, 0) + len(body)

    def do_GET(self):
        self.record()
        if self.injected():
            return
        url = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(url.path)
        if self.server.name == "storage":
            content = self.fake.blobs.get(path.rsplit("/", 1)[-1])
            if content is None or "X-Amz-Signature=sekrit" not in url.query:
                return self.reply(403)
            return self.send_content(content, path.rsplit("/", 1)[-1])
        api = f"/api/{self.fake.repo_type}s/{REPO}"
        if path.startswith(api + "/revision/"):
            revision = path[len(api + "/revision/"):]
            commit = self.fake.branches.get(revision, revision if revision in self.fake.commits else None)
            if commit is None:
                return self.reply_json({"error": "Invalid rev id"}, 404, [("X-Error-Code", "RevisionNotFound")])
            self.reply_json({"id": REPO, "sha": commit})
            if self.fake.after_revision:
                self.fake.after_revision()
            return
        if path.startswith(api + "/tree/"):
            commit = path[len(api + "/tree/"):]
            entries = self.fake.entries(commit)
            cursor = int(urllib.parse.parse_qs(url.query).get("cursor", ["0"])[0])
            headers = []
            if cursor + self.fake.page_size < len(entries):
                following = f"{api}/tree/{commit}?recursive=true&cursor={cursor + self.fake.page_size}"
                headers.append(("Link", f'<http://127.0.0.1:{self.server.server_port}{following}>; rel="next"'))
            return self.reply_json(entries[cursor:cursor + self.fake.page_size], 200, headers)
        prefix = "" if self.fake.repo_type == "model" else f"/{self.fake.repo_type}s"
        resolve = f"{prefix}/{REPO}/resolve/"
        cache = f"/api/resolve-cache/{self.fake.repo_type}s/{REPO}/"
        if path.startswith(resolve):
            commit, _, file_path = path[len(resolve):].partition("/")
            files = self.fake.commits.get(commit, {})
            if file_path not in files:
                return self.reply_json({"error": "Entry not found"}, 404, [("X-Error-Code", "EntryNotFound")])
            content, lfs = files[file_path]
            if lfs:  # to another origin, as huggingface.co redirects to its CDN
                status = 302
                location = (f"http://127.0.0.1:{self.fake.storage_port}/blob/{sha256(content)}"
                            "?X-Amz-Signature=sekrit")
            else:  # relative, to the same origin, as huggingface.co does for small files
                status = 307
                location = f"{cache}{commit}/{urllib.parse.quote(file_path)}?etag=1"
            return self.reply(status, headers=[("Location", location),
                                               ("X-Repo-Commit", self.fake.commit_header or commit)])
        if path.startswith(cache):
            commit, _, file_path = path[len(cache):].partition("/")
            return self.send_content(self.fake.commits[commit][file_path][0], "git:" + file_path)
        self.reply_json({"error": "no route"}, 404)

    def do_POST(self):
        self.record()
        if self.injected():
            return
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        prefix = f"/api/{self.fake.repo_type}s/{REPO}/paths-info/"
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        if not path.startswith(prefix) or form.get("expand") != ["false"]:
            return self.reply_json({"error": "no route"}, 404)
        wanted = set(form.get("paths", []))
        self.reply_json([e for e in self.fake.entries(path[len(prefix):]) if e["path"] in wanted])


class Servers:
    def __init__(self):
        self.fake = Fake()
        self.hub = self._start("hub")
        self.storage = self._start("storage")
        self.fake.storage_port = self.storage.server_port
        self.endpoint = f"http://127.0.0.1:{self.hub.server_port}"

    def _start(self, name):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.name, server.fake = name, self.fake
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return server

    def close(self):
        for server in (self.hub, self.storage):
            server.shutdown()
            server.server_close()


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.servers = Servers()
        self.addCleanup(self.servers.close)
        self.fake = self.servers.fake
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.out = os.path.join(self.tmp, "out")
        self.token_file = os.path.join(self.tmp, "token")
        with open(self.token_file, "w") as file:
            file.write(TOKEN + "\n")
        for patch in (mock.patch.object(hfget, "RETRY_BASE_DELAY", 0.001),
                      mock.patch.dict(os.environ, {"HF_TOKEN": "", "HUGGING_FACE_HUB_TOKEN": "", "HF_ENDPOINT": "",
                                                   "no_proxy": "127.0.0.1,localhost"})):
            patch.start()
            self.addCleanup(patch.stop)
        self.big = os.urandom(300_000)
        self.files_a = {"README.md": (b"# dataset A\n", False), "empty.txt": (b"", False),
                        "data/big.bin": (self.big, True), "data/small.parquet": (b"PAR1 a PAR1", True),
                        "notes/a b#c.txt": (b"odd name\n", False)}
        self.files_b = {"README.md": (b"# dataset B, changed\n", False), "data/big.bin": (os.urandom(1000), True)}
        self.fake.add_commit(COMMIT_A, self.files_a)
        self.fake.add_commit(COMMIT_B, self.files_b)
        self.fake.branches["main"] = COMMIT_A

    def hfget(self, *args, token=True):
        argv = [REPO, "--repo-type", "dataset", "--endpoint", self.servers.endpoint, "--out", self.out]
        argv += list(args) + (["--token-file", self.token_file] if token else [])
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = hfget.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def read(self, path):
        with open(os.path.join(self.out, path), "rb") as file:
            return file.read()

    def assert_files(self, files):
        for path, (content, _) in files.items():
            self.assertEqual(self.read(path), content, path)

    def part_files(self):
        directory = os.path.join(self.out, ".hfget", "incomplete")
        return [os.path.join(directory, name) for name in os.listdir(directory)]

    def test_dry_run_lists_selected_files_and_downloads_nothing(self):
        code, out, err = self.hfget("--include", "data/", "--exclude", "*.parquet", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(f"main = {COMMIT_A}: 1 files", out)
        self.assertIn("300,000  data/big.bin", out)
        self.assertNotIn("small.parquet", out)
        self.assertEqual(self.fake.requests_to("hub", "/resolve/"), [])
        self.assertFalse(os.path.exists(self.out))

    def test_module_cli_downloads_a_model_without_site_packages(self):
        self.fake.repo_type = "model"
        result = subprocess.run(
            [sys.executable, "-E", "-S", "-m", "pythia.tools.hfget", REPO, "--endpoint", self.servers.endpoint,
             "--file", "README.md", "--out", self.out, "--no-token", "--quiet"],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), os.path.realpath(self.out))
        self.assertEqual(self.read("README.md"), self.files_a["README.md"][0])
        self.assertTrue(self.fake.requests_to("hub", f"/{REPO}/resolve/{COMMIT_A}/README.md"))

    def test_download_verifies_every_file_and_keeps_the_token_on_the_hub(self):
        code, out, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), os.path.realpath(self.out))
        self.assert_files(self.files_a)
        with open(os.path.join(self.out, ".hfget", "manifest.jsonl")) as file:
            manifest = {entry["path"]: entry for entry in map(json.loads, file)}
        self.assertEqual(set(manifest), set(self.files_a))
        self.assertEqual(manifest["data/big.bin"]["digest"], sha256(self.big))
        self.assertEqual(manifest["README.md"]["algo"], "git-sha1")
        self.assertEqual(self.part_files(), [])
        # The token reaches every Hub request, including the same-origin resolve-cache redirect...
        hub = self.fake.requests_to("hub")
        self.assertTrue(hub and all(r["auth"] == f"Bearer {TOKEN}" for r in hub))
        self.assertTrue(self.fake.requests_to("hub", "/api/resolve-cache/"))
        # ...but never the storage host, and signed URLs are not printed.
        storage = self.fake.requests_to("storage")
        self.assertEqual(len(storage), 2)
        self.assertTrue(all(r["auth"] is None for r in storage))
        self.assertNotIn("sekrit", err)
        self.assertNotIn(TOKEN, err + out)

    def test_anonymous_download_sends_no_token(self):
        code, _, err = self.hfget(token=False)
        self.assertEqual(code, 0, err)
        self.assertTrue(all(r["auth"] is None for r in self.fake.requests))

    def test_branch_moving_during_the_download_does_not_mix_commits(self):
        self.fake.after_revision = lambda: self.fake.branches.__setitem__("main", COMMIT_B)
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.branches["main"], COMMIT_B)
        self.assert_files(self.files_a)
        pinned = [r["path"] for r in self.fake.requests_to("hub") if "/revision/" not in r["path"]]
        self.assertTrue(pinned and all(COMMIT_A in path and COMMIT_B not in path for path in pinned))

    def test_dropped_connection_resumes_without_duplicating_bytes(self):
        key = sha256(self.big)
        self.fake.cut_after[key] = 100_000
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read("data/big.bin"), self.big)
        self.assertEqual(self.fake.served[key], len(self.big))
        self.assertEqual([r["range"] for r in self.fake.requests_to("storage", key)], [None, "bytes=100000-"])

    def test_partial_file_from_an_interrupted_run_is_resumed(self):
        key = sha256(self.big)
        self.fake.cut_after[key] = 100_000
        code, _, err = self.hfget("--retries", "0")
        self.assertEqual(code, 1)
        self.assertIn("failed: data/big.bin", err)
        self.assertFalse(os.path.exists(os.path.join(self.out, "data/big.bin")))
        self.assertEqual([os.path.getsize(p) for p in self.part_files()], [100_000])
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read("data/big.bin"), self.big)
        self.assertEqual(self.fake.served[key], len(self.big))
        self.assertEqual(self.part_files(), [])

    def test_server_ignoring_range_restarts_the_file(self):
        key = sha256(self.big)
        self.fake.cut_after[key] = 100_000
        self.assertEqual(self.hfget("--retries", "0")[0], 1)
        self.fake.ignore_range = True
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read("data/big.bin"), self.big)
        self.assertEqual(self.fake.served[key], 100_000 + len(self.big))

    def test_corrupt_partial_file_is_downloaded_again_from_the_start(self):
        key = sha256(self.big)
        self.fake.cut_after[key] = 100_000
        self.assertEqual(self.hfget("--retries", "0")[0], 1)
        [part] = self.part_files()
        with open(part, "r+b") as file:
            file.write(b"garbage")
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertIn("downloading it again from the start", err)
        self.assertEqual(self.read("data/big.bin"), self.big)

    def test_corrupt_download_is_never_published(self):
        self.fake.corrupt.add(sha256(self.big))
        code, _, err = self.hfget()
        self.assertEqual(code, 1)
        self.assertIn(f"data/big.bin: sha256 is", err)
        self.assertFalse(os.path.exists(os.path.join(self.out, "data/big.bin")))
        self.assertEqual(self.part_files(), [])
        self.assertEqual(self.read("README.md"), self.files_a["README.md"][0])

    def test_rate_limit_and_server_errors_are_retried(self):
        resolve = f"/datasets/{REPO}/resolve/{COMMIT_A}/README.md"
        self.fake.fail[resolve] = [(429, {"Retry-After": "0"})]
        self.fake.fail[f"/api/datasets/{REPO}/tree/{COMMIT_A}"] = [(503, {})]
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.fake.requests_to("hub", resolve)), 2)
        self.assertIn("HTTP 429", err)
        self.assert_files(self.files_a)

    def test_client_errors_are_not_retried(self):
        code, _, err = self.hfget("--revision", "nope")
        self.assertEqual(code, 1)
        self.assertIn("RevisionNotFound", err)
        self.assertEqual(len(self.fake.requests_to("hub", "/revision/")), 1)

    def test_repeat_run_downloads_nothing_and_changed_files_are_replaced(self):
        self.assertEqual(self.hfget()[0], 0)
        before = len(self.fake.requests)
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertEqual([r for r in self.fake.requests[before:] if "/resolve/" in r["path"]], [])
        self.assertIn("5 present", err)
        with open(os.path.join(self.out, "README.md"), "wb") as file:  # same size, other bytes
            file.write(b"# dataset X\n")
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertIn("1 downloaded, 4 present", err)
        self.assert_files(self.files_a)

    def test_unknown_files_of_the_right_content_are_adopted(self):
        os.makedirs(os.path.join(self.out, "data"))
        with open(os.path.join(self.out, "data/big.bin"), "wb") as file:
            file.write(self.big)
        code, _, err = self.hfget()
        self.assertEqual(code, 0, err)
        self.assertIn("1 verified", err)
        self.assertEqual(self.fake.requests_to("storage", sha256(self.big)), [])

    def test_unsafe_paths_are_refused_before_any_download(self):
        for path in ("../evil.txt", "/etc/evil", "data/../../evil", ".hfget/manifest.jsonl", "a//b"):
            self.fake.extra_entries = [{"type": "file", "oid": git_oid(b"x"), "size": 1, "path": path}]
            code, _, err = self.hfget()
            self.assertEqual(code, 1, path)
            self.assertIn("unsafe path", err)
        self.assertEqual(self.fake.requests_to("hub", "/resolve/"), [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.txt")))

    def test_symlink_leading_out_of_the_output_directory_is_refused(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        os.makedirs(self.out)
        os.symlink(outside, os.path.join(self.out, "data"))
        code, _, err = self.hfget()
        self.assertEqual(code, 1)
        self.assertIn("outside", err)
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(self.read("README.md"), self.files_a["README.md"][0])

    def test_file_mode_fetches_exactly_the_named_files(self):
        code, _, err = self.hfget("--file", "data/big.bin", "--file", "notes/a b#c.txt")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read("notes/a b#c.txt"), b"odd name\n")
        self.assertFalse(os.path.exists(os.path.join(self.out, "README.md")))
        self.assertEqual(self.fake.requests_to("hub", "/tree/"), [])
        code, _, err = self.hfget("--file", "missing.txt")
        self.assertEqual(code, 1)
        self.assertIn("no such file at commit", err)

    def test_a_response_from_another_commit_is_rejected(self):
        self.fake.commit_header = COMMIT_B
        code, _, err = self.hfget("--file", "README.md")
        self.assertEqual(code, 1)
        self.assertIn("served commit", err)
        self.assertFalse(os.path.exists(os.path.join(self.out, "README.md")))


class UnitTest(unittest.TestCase):
    def test_next_link(self):
        header = '<https://h/api?cursor=2>; rel="next", <https://h/api?cursor=0>; rel="prev"'
        self.assertEqual(hfget.next_link(header), "https://h/api?cursor=2")
        self.assertIsNone(hfget.next_link('<https://h/api>; rel="prev"'))
        self.assertIsNone(hfget.next_link(None))

    def test_parse_repo(self):
        hub = "https://huggingface.co"
        self.assertEqual(hfget.parse_repo("o/n", None, hub), ("model", "o/n", None))
        self.assertEqual(hfget.parse_repo("o/n", "dataset", hub), ("dataset", "o/n", None))
        self.assertEqual(hfget.parse_repo(f"{hub}/datasets/o/n", None, hub), ("dataset", "o/n", None))
        self.assertEqual(hfget.parse_repo(f"{hub}/spaces/o/n/tree/refs%2Fpr%2F1", None, hub),
                         ("space", "o/n", "refs/pr/1"))
        for bad in ("o/n/x", "../n", "o/n n", f"{hub}/datasets/o/n/blob/main/x", "https://example.com/o/n"):
            with self.assertRaises(hfget.HfgetError, msg=bad):
                hfget.parse_repo(bad, None, hub)
        with self.assertRaises(hfget.HfgetError):
            hfget.parse_repo(f"{hub}/datasets/o/n", "model", hub)

    def test_selected(self):
        self.assertTrue(hfget.selected("data/x/y.parquet", ["data/*.parquet"], []))  # '*' crosses '/'
        self.assertTrue(hfget.selected("data/x", ["data/"], []))
        self.assertFalse(hfget.selected("data/x", ["data/"], ["*x"]))
        self.assertTrue(hfget.selected("anything", [], []))

    def test_token_never_goes_out_over_plain_http(self):
        with self.assertRaises(hfget.HfgetError):
            hfget.Hub("http://example.com", token="t")
        hfget.Hub("http://127.0.0.1:1", token="t")
        hfget.Hub("http://example.com")

    def test_no_redirect_downgrade_from_https(self):
        hub = hfget.Hub("https://huggingface.co")
        hub._check_redirect("https://cdn.example/x")
        with self.assertRaises(hfget.HfgetError):
            hub._check_redirect("http://cdn.example/x")
        with self.assertRaises(hfget.HfgetError):
            hub._check_redirect("file:///etc/passwd")

    def test_authorization_only_for_the_hub_origin(self):
        hub = hfget.Hub("https://huggingface.co", token="t")
        self.assertEqual(hub.headers_for("https://huggingface.co/api/x")["Authorization"], "Bearer t")
        self.assertEqual(hub.headers_for("https://HuggingFace.co:443/x")["Authorization"], "Bearer t")
        for url in ("https://cdn.hf.co/x", "http://huggingface.co/x", "https://huggingface.co:8443/x",
                    "https://huggingface.co.evil.example/x"):
            self.assertNotIn("Authorization", hub.headers_for(url), url)

    def test_redact(self):
        self.assertEqual(hfget.redact("https://cdn/x/y?X-Amz-Signature=s#f"), "https://cdn/x/y")

    def test_connect_races_past_an_unreachable_address(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        self.addCleanup(server.close)
        port = server.getsockname()[1]
        blackhole = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))  # TEST-NET-1
        loopback = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))
        with mock.patch.object(socket, "getaddrinfo", return_value=[blackhole, loopback]):
            started = time.monotonic()
            sock = hfget.connect(("example.invalid", port), timeout=10)
        self.addCleanup(sock.close)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(sock.getpeername()[0], "127.0.0.1")

    def test_interleave_alternates_families(self):
        infos = [(socket.AF_INET6, 1, 0, "", ("::1", 1, 0, 0))] * 3 + [(socket.AF_INET, 1, 0, "", ("h", 1))] * 2
        self.assertEqual([info[0] for info in hfget._interleave(infos)],
                         [socket.AF_INET6, socket.AF_INET, socket.AF_INET6, socket.AF_INET, socket.AF_INET6])


if __name__ == "__main__":
    unittest.main()
