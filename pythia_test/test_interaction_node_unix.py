"""The node server on a Unix socket (``--socket``, ``pythia/interaction/node/unix.py``),
and what a first line of protocol 1 may ask for (``stdio.greeting``): answers at once,
and the startup line; for pythia-node, the Rust server (``_pythia_node/``), which may run
as an account of its own."""

from __future__ import annotations

import contextlib
import base64
import io
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from pythia.interaction.node import contexts, server, stdio, unix
from pythia.interaction.node.__main__ import account_uid, build_parser
from pythia.interaction.wiki import Wiki
from pythia_test.test_interaction_node import RUN_NODE, environ, make_workspace

BASE = "/t0ken"


def line(value) -> bytes:
    return json.dumps(value).encode() + b"\n"


def get(rid, path):
    return {"id": rid, "method": "GET", "target": BASE + path, "host": "127.0.0.1"}


class GreetingTests(unittest.TestCase):
    def test_what_a_first_line_may_ask_for(self):
        self.assertEqual(stdio.greeting(line({"node": 1, "base": BASE})),
                         stdio.Greeting(BASE, None, 1, False))
        self.assertEqual(stdio.greeting(line({"node": 1, "base": BASE, "concurrent": 8,
                                              "said": True})),
                         stdio.Greeting(BASE, None, 8, True))
        for value, why in ((0, "concurrent is a number from 1 to 8"),
                           (9, "concurrent is a number from 1 to 8"),
                           (True, "concurrent is a number from 1 to 8"),
                           ("2", "concurrent is a number from 1 to 8")):
            with self.subTest(value=value):
                self.assertEqual(stdio.greeting(line({"node": 1, "base": BASE,
                                                      "concurrent": value})),
                                 stdio.Greeting(None, why))
        self.assertEqual(stdio.greeting(line({"node": 1, "base": BASE, "said": 1})).why,
                         "said is true or false")
        self.assertIsNone(stdio.greeting(line({"node": 1})).base)
        self.assertTrue(stdio.greeting(line({"node": 1, "base": BASE, "binary": True})).binary)
        for value in (1, "true", None):
            self.assertEqual(stdio.greeting(line({"node": 1, "base": BASE,
                                                  "binary": value})).why,
                             "binary is true or false")


class NodeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ws = make_workspace(tempfile.mkdtemp(prefix="node-unix-test-"))
        cls.roots = contexts.Roots(cls.ws.registry)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.ws.tmp)


def ask(sock: socket.socket, first: dict, requests) -> list:
    """The lines that answer ``first`` and ``requests``, closing ``sock`` afterwards."""
    with sock:
        sock.sendall(line(first) + b"".join(line(each) for each in requests))
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as reader:
            return [json.loads(each) for each in reader]


class SessionTests(NodeTest):
    def test_a_slow_request_does_not_block_the_next_and_ids_match(self):
        entered, release = threading.Event(), threading.Event()
        real_answer = stdio.answer
        def answer(app, request, **options):
            if json.loads(request)["id"] == 1:
                entered.set()
                release.wait(5)
            return real_answer(app, request, **options)
        ours, theirs = socket.socketpair()
        ours.settimeout(5)
        session = threading.Thread(target=self._serve, args=(theirs,))
        with mock.patch.object(stdio, "answer", answer), ours:
            session.start()
            try:
                with ours.makefile("rb") as reader:
                    ours.sendall(line({"node": 1, "base": BASE, "concurrent": 2}))
                    self.assertEqual(json.loads(reader.readline())["concurrent"], 2)
                    ours.sendall(line(get(1, "/")) + line(get(2, "/nope")))
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(json.loads(reader.readline())["id"], 2)
                    release.set()
                    self.assertEqual(json.loads(reader.readline())["id"], 1)
                    ours.shutdown(socket.SHUT_WR)
                    self.assertEqual(reader.read(), b"")
            finally:
                release.set()
                ours.shutdown(socket.SHUT_RDWR)
                session.join(5)
        self.assertFalse(session.is_alive())

    def test_binary_wiki_routes_match_direct_responses_including_headers(self):
        with tempfile.TemporaryDirectory(prefix="node-binary-") as temporary:
            wiki = Wiki(Path(temporary) / "wiki")
            wiki.root.mkdir(parents=True)
            for name, data in (("shot.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 24),
                               ("data.bin", bytes(range(256)))):
                (wiki.root / name).write_bytes(data)
            requests = [get(1, "/lem/wfile/shot.png"), get(2, "/lem/wfile/data.bin"),
                        get(3, "/")]
            requests.append({**get(4, "/lem/wfile/shot.png"), "method": "HEAD"})
            requests.append({"id": 5})  # an error is still a negotiated text response
            first = {"node": 1, "base": BASE, "binary": True}
            output = io.BytesIO()
            with mock.patch.dict(os.environ, {"PYTHIA_WIKI": str(wiki.root)}):
                status = stdio.session(self.roots, io.BytesIO(line(first) + b"".join(
                    line(request) for request in requests)), output)
            self.assertEqual(status, 0)
            responses = [json.loads(each) for each in output.getvalue().splitlines()]
            self.assertTrue(responses.pop(0)["binary"])
            app = server.App(self.roots, base=BASE, wiki=wiki)
            try:
                for request, response in zip(requests[:4], responses[:4]):
                    direct = app.respond(request["method"], request["target"], [request["host"]])
                    with self.subTest(request=request):
                        self.assertEqual(response["status"], direct.status)
                        self.assertEqual(response["type"], direct.content_type)
                        self.assertEqual(response["headers"], [list(h) for h in direct.headers])
                        self.assertEqual(response["csp"], direct.csp)
                        self.assertEqual(response["body"], direct.body)
                        raw = response["raw"]
                        self.assertEqual(None if raw is None else base64.b64decode(raw),
                                         direct.raw)
                legacy = stdio.answer(app, line(requests[0]))
                self.assertEqual(legacy["status"], 502)
                self.assertTrue(legacy["body"])
                self.assertNotIn("raw", legacy)
                self.assertEqual(responses[4]["status"], 400)
                self.assertIsNone(responses[4]["raw"])
            finally:
                app.close()

    def test_answers_at_once_each_by_its_id_with_the_startup_line(self):
        ours, theirs = socket.socketpair()
        session = threading.Thread(target=self._serve, args=(theirs,))
        session.start()
        paths = ["/", "/lem/facts/", "/lem/files/lem.js", "", "/nope", "/c/999"] * 2
        lines = ask(ours, {"node": 1, "base": BASE, "concurrent": 4, "said": True},
                    [get(rid, path) for rid, path in enumerate(paths, 1)])
        session.join(10)
        self.assertEqual(lines[0], {"node": 1, "host": mock.ANY, "roots":
                                    len(self.roots.entries()), "concurrent": 4,
                                    "said": "the line"})
        statuses = {each["id"]: each["status"] for each in lines[1:]}
        self.assertEqual(statuses, {rid: (200, 200, 200, 308, 404, 404)[(rid - 1) % 6]
                                    for rid in range(1, len(paths) + 1)})

    def _serve(self, theirs):
        with theirs, theirs.makefile("rb") as reader, theirs.makefile("wb") as writer:
            stdio.session(self.roots, reader, writer, said="the line")

    def test_an_asker_that_goes_away_ends_the_session(self):
        ours, theirs = socket.socketpair()
        ours.sendall(line({"node": 1, "base": BASE, "concurrent": 2}) + line(get(1, "/")))
        ours.close()
        with theirs:
            with theirs.makefile("rb") as reader:
                writer = theirs.makefile("wb")
                try:
                    self.assertEqual(stdio.session(self.roots, reader, writer), 0)
                finally:
                    with contextlib.suppress(OSError):  # what it couldn't send, still buffered
                        writer.close()


class SocketTests(NodeTest):
    def setUp(self):
        self.where = Path(tempfile.mkdtemp(prefix="node-unix-"))
        self.addCleanup(shutil.rmtree, self.where, True)
        self.path = self.where / "run" / "node.sock"

    def serve(self, **given):
        """The node on ``self.path``, in a thread, stopped at the end of the test."""
        ready, stop = threading.Event(), threading.Event()
        thread = threading.Thread(target=unix.serve, args=(self.path, self.roots),
                                  kwargs=dict(say=lambda text: None, ready=ready, stop=stop,
                                              **given))
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(stop.set)
        self.assertTrue(ready.wait(5))
        return stop, thread

    def connect(self) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(self.path))
        self.addCleanup(sock.close)
        return sock

    def mode(self, path) -> int:
        return stat.S_IMODE(os.lstat(path).st_mode)

    def test_this_accounts_alone_by_default(self):
        self.serve()
        self.assertEqual((self.mode(self.path.parent), self.mode(self.path)), (0o700, 0o600))
        lines = ask(self.connect(), {"node": 1, "base": BASE}, [get(1, "/")])
        self.assertEqual([each.get("status") for each in lines], [None, 200])

    def test_another_account_reaches_it_by_its_uid(self):
        self.serve(allowed=[os.getuid() + 1])
        self.assertEqual((self.mode(self.path.parent), self.mode(self.path)), (0o711, 0o666))

    def test_a_peer_of_another_uid_is_closed(self):
        with mock.patch.object(unix, "peer_uid", return_value=os.getuid() + 1):
            self.serve()
            try:
                answered = ask(self.connect(), {"node": 1, "base": BASE}, [get(1, "/")])
            except (ConnectionResetError, BrokenPipeError):  # closed with what it sent unread
                answered = []
            self.assertEqual(answered, [])

    def test_whats_there_already(self):
        self.path.parent.mkdir(mode=0o700)
        self.path.write_text("not a socket")
        with self.assertRaises(unix.Refused) as caught:
            unix.listen(self.path, others=False)
        self.assertEqual(str(caught.exception),
                         f"{self.path} is there, and it isn't a socket of this account's")
        self.path.unlink()
        left = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        left.bind(str(self.path))
        left.close()  # a socket that no node answers on any more
        unix.listen(self.path, others=False).close()
        self.serve()
        with self.assertRaises(unix.Refused) as caught:
            unix.listen(self.path, others=False)
        self.assertEqual(str(caught.exception), f"a node already answers at {self.path}")

    def test_a_directory_that_others_can_write_or_cant_reach(self):
        self.path.parent.mkdir(mode=0o700)
        os.chmod(self.path.parent, 0o777)
        with self.assertRaises(unix.Refused) as caught:
            unix.listen(self.path, others=False)
        self.assertIn("isn't a directory of this account's that no other can write to",
                      str(caught.exception))
        os.chmod(self.path.parent, 0o700)
        with self.assertRaises(unix.Refused) as caught:
            unix.listen(self.path, others=True)
        self.assertIn("can't be reached by another account: make it 0711",
                      str(caught.exception))

    def test_an_old_listener_does_not_remove_a_replacement_socket(self):
        with unix.listen(self.path, others=False):
            status = self.path.stat()
            identity = status.st_dev, status.st_ino
            self.path.unlink()
            with unix.listen(self.path, others=False):
                unix._remove(self.path, identity)
                self.assertTrue(self.path.exists())

    def test_the_socket_goes_when_it_stops(self):
        self.serve()
        self.doCleanups()
        self.assertFalse(os.path.lexists(self.path))

    def test_stopping_closes_idle_connections_before_and_after_the_greeting(self):
        stop, thread = self.serve()
        first, second = self.connect(), self.connect()
        reader = second.makefile("rb")
        self.addCleanup(reader.close)
        second.sendall(line({"node": 1, "base": BASE}))
        self.assertEqual(json.loads(reader.readline())["node"], 1)
        stop.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first.recv(1), b"")
        self.assertEqual(reader.readline(), b"")
        self.assertFalse(self.path.exists())

    def test_shutdown_closes_apps_before_waiting_for_their_concurrent_requests(self):
        entered, closed = threading.Event(), threading.Event()
        class BlockingApp(server.App):
            def respond(self, *args, **kwargs):
                entered.set()
                closed.wait(5)
                return server.plain(200, "done")

            def close(self):
                closed.set()
                super().close()

        with mock.patch.object(stdio, "App", BlockingApp):
            stop, thread = self.serve()
            sock = self.connect()
            with sock.makefile("rb") as reader:
                sock.sendall(line({"node": 1, "base": BASE, "concurrent": 2}))
                reader.readline()
                sock.sendall(line(get(1, "/")))
                self.assertTrue(entered.wait(3))
                stop.set()
                thread.join(3)
                self.assertTrue(closed.is_set())
                self.assertFalse(thread.is_alive())
                self.assertEqual(reader.readline(), b"")

    def test_the_session_limit_and_reuse_of_a_closed_slot(self):
        self.serve()
        clients = [self.connect() for _ in range(unix.MAX_SESSIONS)]
        readers = [client.makefile("rb") for client in clients]
        for client, reader in zip(clients, readers):
            self.addCleanup(reader.close)
            client.sendall(line({"node": 1, "base": BASE}))
            self.assertEqual(json.loads(reader.readline())["node"], 1)
        with self.connect() as excess:
            self.assertEqual(excess.recv(1), b"")
        clients[0].shutdown(socket.SHUT_WR)
        self.assertEqual(readers[0].read(), b"")
        # The EOF above precedes releasing the session slot by only a few instructions.
        deadline = time.monotonic() + 3
        while True:
            try:
                response = ask(self.connect(), {"node": 1, "base": BASE}, [get(1, "/")])
            except (ConnectionResetError, BrokenPipeError):
                response = []
            if response:
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(response[-1]["status"], 200)

    def test_sigterm_takes_away_the_socket_and_closes_an_open_session(self):
        process = subprocess.Popen(
            [sys.executable, "-c", RUN_NODE, "--config", "none", "--socket", str(self.path),
             "--store", "none", "--registry", str(self.ws.registry)],
            env=environ(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        try:
            deadline = time.monotonic() + 5
            while not self.path.exists():
                self.assertIsNone(process.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            with self.connect() as sock, sock.makefile("rb") as reader:
                sock.sendall(line({"node": 1, "base": BASE, "concurrent": 2}))
                self.assertEqual(json.loads(reader.readline())["node"], 1)
                process.send_signal(signal.SIGTERM)
                _out, err = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, err)
                self.assertEqual(reader.readline(), b"")
                self.assertFalse(self.path.exists())
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()


class OptionTests(unittest.TestCase):
    def test_socket_and_allow_user(self):
        self.assertEqual(account_uid("0"), 0)
        self.assertEqual(account_uid("root"), 0)
        parser = build_parser()
        args = parser.parse_args(["--socket", "/s", "--allow-user", "0", "--allow-user",
                                  "root"])
        self.assertEqual((args.socket, args.allow_user), ("/s", [0, 0]))
        for argv in (["--socket", "/s", "--stdio"], ["--socket", "/s", "--list"],
                     ["--allow-user", "no-such-account-of-anyone"]):
            with self.subTest(argv=argv):
                with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
                    parser.parse_args(argv)


if __name__ == "__main__":
    unittest.main()
