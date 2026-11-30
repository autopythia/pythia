"""Offline tests for the HTTP/1.1-over-TCP node protocol, /v1/ Data API, HTTP remotes,
and the Edge proxy variant of the node server (no external network, Cloudflare, or ACME
API calls)."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from pythia.interaction.node import config, contexts, edge, http_client, remote, server, view
from pythia.interaction.node.gateway.acme.state import State as AcmeState
from pythia.interaction.node.pages import Response
from pythia.interaction.node.store import Store
from pythia.interaction.node.wikiview import FILE_CSP, SVG_CSP
from pythia.interaction.wiki import Wiki
from pythia_test.test_interaction_node import TOKEN, make_workspace, request

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
API_TOKEN = "api_secret_token_0123456789abcdef"
REMOTE_TOKEN = "remote_secret_token_0123456789abc"
EDGE_SECRET = "edge_secret_path_0123456789abcdef"


def _write_token(path: Path, value: str, mode: int = 0o600) -> Path:
    path.write_text(value + "\n", encoding="ascii")
    os.chmod(path, mode)
    return path


def _start_server(srv: server.Server) -> threading.Thread:
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return thread


def _stop_server(srv: server.Server, app) -> None:
    srv.shutdown()
    srv.server_close()
    app.close()


class HttpClientAndTokenTests(unittest.TestCase):
    def test_validate_base(self):
        for good in ("/t", "/tok_123", "/a/b/c/d/e/f/g/h", "/tok/n/gpu-1.box"):
            self.assertEqual(http_client.validate_base(good), good, good)
        for bad in (None, "", "no-slash", "/", "/tok/", "/..", "/a/..", "/a/./b",
                    "/a//b", "/a b", "/a/b/c/d/e/f/g/h/i", "/" + "a" * 260):
            self.assertIsNone(http_client.validate_base(bad), repr(bad))

    def test_validate_upstream_url_cleartext_guard(self):
        t1 = http_client.validate_upstream_url("http://127.0.0.1:8765/")
        self.assertEqual((t1.scheme, t1.host, t1.port, t1.is_loopback, t1.base_url),
                         ("http", "127.0.0.1", 8765, True, "http://127.0.0.1:8765"))
        t2 = http_client.validate_upstream_url("http://[::1]:8765")
        self.assertEqual((t2.netloc, t2.is_loopback), ("[::1]:8765", True))
        t3 = http_client.validate_upstream_url("https://box.internal:8443")
        self.assertEqual((t3.scheme, t3.is_loopback, t3.base_url),
                         ("https", False, "https://box.internal:8443"))
        with self.assertRaises(ValueError):
            http_client.validate_upstream_url("http://10.0.0.5:8765")
        t4 = http_client.validate_upstream_url("http://10.0.0.5:8765",
                                               allow_insecure_http=True)
        self.assertEqual(t4.base_url, "http://10.0.0.5:8765")
        for bad in ("ftp://127.0.0.1:8765", "http://u:p@127.0.0.1:8765",
                    "http://127.0.0.1:8765/path", "http://127.0.0.1:8765?q=1",
                    "http://127.0.0.1:0", "not a url"):
            with self.assertRaises(ValueError, msg=bad):
                http_client.validate_upstream_url(bad)

    def test_read_token_file_permissions_and_create(self):
        with tempfile.TemporaryDirectory(prefix="node-tok-") as td:
            root = Path(td)
            created = root / "sub" / "api.token"
            tok = http_client.read_token_file(created, create=True)
            self.assertGreaterEqual(len(tok), 32)
            self.assertEqual(stat.S_IMODE(os.stat(created).st_mode), 0o600)
            self.assertEqual(http_client.read_token_file(created), tok)
            # Group-readable (0640) is permitted for cross-UID edge; world-readable or
            # group-writable is refused.
            os.chmod(created, 0o640)
            self.assertEqual(http_client.read_token_file(created), tok)
            for bad_mode in (0o644, 0o660, 0o666):
                os.chmod(created, bad_mode)
                with self.assertRaises(http_client.TokenError):
                    http_client.read_token_file(created)
            os.chmod(created, 0o600)
            for bad_text in ("short\n", "line1_0123456789abcd\nline2_0123456789abcd\n",
                             "bad space 0123456789abcd\n"):
                created.write_text(bad_text, encoding="ascii")
                with self.assertRaises(http_client.TokenError):
                    http_client.read_token_file(created)


class NodeHttpProtocolAndApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ws = make_workspace(tempfile.mkdtemp(prefix="node-http-v1-"))
        cls.store_dir = cls.ws.tmp / "store"
        cls.wiki_dir = cls.ws.tmp / "wiki"
        cls.wiki_dir.mkdir()
        (cls.wiki_dir / "Index.md").write_text("# Home\n\nSee [[shot.png]] and [[pic.svg]].\n",
                                               encoding="utf-8")
        (cls.wiki_dir / "shot.png").write_bytes(PNG_BYTES)
        (cls.wiki_dir / "pic.svg").write_bytes(SVG_BYTES)
        cls.app = server.App(
            contexts.Roots(cls.ws.registry), TOKEN, store=Store(cls.store_dir),
            wiki=Wiki(cls.wiki_dir), api_token=API_TOKEN, said="6 root contexts.",
        )
        cls.srv = server.Server(cls.app, 0)
        cls.port = cls.srv.server_port
        _start_server(cls.srv)

    @classmethod
    def tearDownClass(cls):
        _stop_server(cls.srv, cls.app)
        shutil.rmtree(cls.ws.tmp)

    def _raw_send(self, payload: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(payload)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)

    def test_strict_http11_keep_alive_and_smuggling_guards(self):
        # Multiple requests reuse a single HTTP/1.1 connection cleanly.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            for _ in range(3):
                conn.request("GET", f"/{TOKEN}/lem/facts/",
                             headers={"Host": f"127.0.0.1:{self.port}"})
                resp = conn.getresponse()
                data = resp.read()
                self.assertEqual((resp.version, resp.status), (11, 200))
                self.assertTrue(json.loads(data))
                self.assertIsNotNone(conn.sock)
        finally:
            conn.close()
        # Transfer-Encoding rejected with 400 + Connection: close.
        raw = self._raw_send(
            f"POST /{TOKEN}/lem/store/session HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n".encode("ascii")
        )
        self.assertTrue(raw.startswith(b"HTTP/1.1 400 "), raw[:80])
        self.assertIn(b"Connection: close\r\n", raw)
        # Duplicate Content-Length rejected with 400 + Connection: close.
        raw = self._raw_send(
            f"POST /{TOKEN}/lem/store/session HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}".encode("ascii")
        )
        self.assertTrue(raw.startswith(b"HTTP/1.1 400 "), raw[:80])
        self.assertIn(b"Connection: close\r\n", raw)
        # GET with non-zero body rejected with 400.
        raw = self._raw_send(
            f"GET /{TOKEN}/ HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Content-Length: 5\r\n\r\nhello".encode("ascii")
        )
        self.assertTrue(raw.startswith(b"HTTP/1.1 400 "), raw[:80])

    def test_v1_data_api_auth_reads_writes_and_binary_wiki(self):
        # Missing or bad Bearer -> 401.
        status, hdrs, _ = request(self.port, "/v1/health")
        self.assertEqual((status, hdrs.get("www-authenticate")), (401, "Bearer"))
        status, _, _ = request(self.port, "/v1/health",
                               headers=[("Authorization", "Bearer wrong-token-value")])
        self.assertEqual(status, 401)
        # Without api_token configured, /v1/health stays 404.
        plain_app = server.App(contexts.Roots(self.ws.registry), TOKEN)
        self.assertEqual(plain_app.respond("GET", "/v1/health", ["127.0.0.1"]).status, 404)

        auth = [("Authorization", f"Bearer {API_TOKEN}")]
        # /v1/health
        status, _, body = request(self.port, "/v1/health", headers=auth)
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertEqual(health["protocol"], http_client.PROTOCOL_NAME)
        self.assertEqual(health["role"], "node")
        self.assertTrue(health["wiki"])
        self.assertEqual(health["said"], "6 root contexts.")
        # /v1/contexts (base-path-free)
        status, _, body = request(self.port, "/v1/contexts", headers=auth)
        self.assertEqual(status, 200)
        ctxs = json.loads(body)
        self.assertEqual(ctxs["protocol"], http_client.PROTOCOL_NAME)
        ids = {row["id"] for row in ctxs["roots"]}
        self.assertIn("1", ids)
        self.assertNotIn(TOKEN, body.decode("utf-8"))
        # Context facts, tab, pins, stars & meta writes.
        self.assertEqual(request(self.port, "/v1/contexts/1/facts", headers=auth)[0], 200)
        self.assertEqual(request(self.port, "/v1/contexts/1/tab", headers=auth)[0], 200)
        self.assertEqual(request(self.port, "/v1/contexts/1/pins", headers=auth)[0], 200)
        self.assertEqual(request(self.port, "/v1/contexts/1/rows/after/0", headers=auth)[0], 200)
        st_post = request(
            self.port, "/v1/contexts/1/stars", method="POST",
            headers=[*auth, ("Content-Type", "application/json")],
            body=json.dumps({"line": 2, "on": True}).encode("utf-8"),
        )
        self.assertEqual(st_post[0], 204)
        status, _, stars_body = request(self.port, "/v1/contexts/1/stars", headers=auth)
        self.assertEqual((status, json.loads(stars_body)["stars"]), (200, [2]))
        meta_post = request(
            self.port, "/v1/contexts/1/meta", method="POST",
            headers=[*auth, ("Content-Type", "application/json")],
            body=json.dumps({"label": "v1-label", "tags": ["gpu"]}).encode("utf-8"),
        )
        self.assertEqual(meta_post[0], 204)
        ctxs2 = json.loads(request(self.port, "/v1/contexts", headers=auth)[2])
        row1 = next(r for r in ctxs2["roots"] if r["id"] == "1")
        self.assertEqual((row1["label"], row1["tags"]), ("v1-label", ["gpu"]))
        # Wiki pages & raw binary attachments (no base64).
        self.assertEqual(request(self.port, "/v1/wiki/pages", headers=auth)[0], 200)
        self.assertEqual(request(self.port, "/v1/wiki/pages/Index", headers=auth)[0], 200)
        self.assertEqual(request(self.port, "/v1/wiki/search?q=Home", headers=auth)[0], 200)
        status, hdrs, raw_png = request(self.port, "/v1/wiki/files/shot.png", headers=auth)
        self.assertEqual((status, hdrs["content-type"], hdrs["content-security-policy"], raw_png),
                         (200, "image/png", FILE_CSP, PNG_BYTES))
        status, hdrs, raw_svg = request(self.port, "/v1/wiki/files/pic.svg", headers=auth)
        self.assertEqual((status, hdrs["content-type"], hdrs["content-security-policy"], raw_svg),
                         (200, "image/svg+xml", SVG_CSP, SVG_BYTES))

    def test_x_pythia_base_coexists_with_direct_browser_token(self):
        # Direct browser token works.
        status, _, direct = request(self.port, f"/{TOKEN}/")
        self.assertEqual(status, 200)
        self.assertIn(f'data-home="/{TOKEN}/"'.encode(), direct)
        # Bearer + X-Pythia-Base renders under the edge base path instead.
        hdrs = [("Authorization", f"Bearer {API_TOKEN}"),
                (http_client.BASE_HEADER, f"/{EDGE_SECRET}")]
        status, _, proxied = request(self.port, "/", headers=hdrs)
        self.assertEqual(status, 200)
        self.assertIn(f'data-home="/{EDGE_SECRET}/"'.encode(), proxied)
        self.assertNotIn(TOKEN.encode(), proxied)
        # Redirects use X-Pythia-Base.
        status, rhdrs, _ = request(self.port, "/lem", headers=hdrs)
        self.assertEqual((status, rhdrs["location"]), (308, f"/{EDGE_SECRET}/"))
        # Invalid X-Pythia-Base rejected with 400.
        bad = [("Authorization", f"Bearer {API_TOKEN}"),
               (http_client.BASE_HEADER, "/../escape")]
        self.assertEqual(request(self.port, "/", headers=bad)[0], 400)
        # Unauthenticated X-Pythia-Base ignored -> 404.
        self.assertEqual(
            request(self.port, "/", headers=[(http_client.BASE_HEADER, f"/{EDGE_SECRET}")])[0],
            404,
        )


class HttpRemoteAndMultiHopEdgeTests(unittest.TestCase):
    """Full 3-hop offline TCP stack: Browser -> Edge Server -> Hub Node -> HTTP Remote Node."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="node-multihop-"))
        cls.ws_remote = make_workspace(str(cls.tmp / "remote-ws"))
        cls.ws_hub = make_workspace(str(cls.tmp / "hub-ws"))
        cls.remote_store = cls.tmp / "remote-store"
        cls.hub_store = cls.tmp / "hub-store"
        cls.remote_wiki = cls.tmp / "remote-wiki"
        cls.remote_wiki.mkdir()
        (cls.remote_wiki / "Index.md").write_text("# Remote Wiki\n", encoding="utf-8")
        (cls.remote_wiki / "shot.png").write_bytes(PNG_BYTES)
        (cls.remote_wiki / "pic.svg").write_bytes(SVG_BYTES)

        cls.remote_token_file = _write_token(cls.tmp / "remote.token", REMOTE_TOKEN)
        cls.hub_token_file = _write_token(cls.tmp / "hub.token", API_TOKEN)

        cls.remote_app = server.App(
            contexts.Roots(cls.ws_remote.registry), "rem_browser_tok_0123456789abcdef",
            store=Store(cls.remote_store), wiki=Wiki(cls.remote_wiki),
            api_token=REMOTE_TOKEN, said="remote ready.",
        )
        cls.remote_srv = server.Server(cls.remote_app, 0)
        _start_server(cls.remote_srv)

        way = remote.Way(
            "worker", (), 15.0,
            url=f"http://127.0.0.1:{cls.remote_srv.server_port}",
            token_file=str(cls.remote_token_file),
        )
        cls.hub_app = server.App(
            contexts.Roots(cls.ws_hub.registry), TOKEN, store=Store(cls.hub_store),
            remotes=[way], api_token=API_TOKEN, said="hub ready.",
        )
        cls.hub_srv = server.Server(cls.hub_app, 0)
        _start_server(cls.hub_srv)

        cls.static_dir = cls.tmp / "static"
        cls.static_dir.mkdir()
        (cls.static_dir / "index.html").write_text("<h1>autopythia landing</h1>", encoding="utf-8")
        (cls.static_dir / "site.css").write_text("body{margin:0}", encoding="utf-8")
        (cls.static_dir / ".env").write_text("SECRET=1", encoding="utf-8")
        (cls.static_dir / "bad.py").write_text("print(1)", encoding="utf-8")
        outside = cls.tmp / "outside.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        os.symlink(outside, cls.static_dir / "link.txt")

        cls.edge_app = edge.EdgeApp(
            f"http://127.0.0.1:{cls.hub_srv.server_port}",
            upstream_token=API_TOKEN, secret=EDGE_SECRET,
            static_dir=cls.static_dir,
        )
        cls.edge_srv = server.Server(cls.edge_app, 0)
        cls.edge_port = cls.edge_srv.server_port
        _start_server(cls.edge_srv)

    @classmethod
    def tearDownClass(cls):
        _stop_server(cls.edge_srv, cls.edge_app)
        _stop_server(cls.hub_srv, cls.hub_app)
        _stop_server(cls.remote_srv, cls.remote_app)
        shutil.rmtree(cls.tmp)

    def test_three_hop_index_pages_binary_attachments_and_posts(self):
        # Secret path redirect and index through Edge -> Hub -> HTTP Remote.
        status, hdrs, _ = request(self.edge_port, f"/{EDGE_SECRET}")
        self.assertEqual((status, hdrs["location"]), (308, f"/{EDGE_SECRET}/"))

        status, _, html = request(self.edge_port, f"/{EDGE_SECRET}/")
        self.assertEqual(status, 200)
        self.assertIn(f'data-home="/{EDGE_SECRET}/"'.encode(), html)
        self.assertNotIn(TOKEN.encode(), html)

        status, _, facts_raw = request(self.edge_port, f"/{EDGE_SECRET}/lem/facts/")
        self.assertEqual(status, 200)
        facts = json.loads(facts_raw)
        node_rows = [step[2] for step in facts if step[:2] == ["+", "Node"]]
        self.assertEqual(len(node_rows), 1)
        self.assertTrue(node_rows[0]["reached"])
        self.assertEqual(node_rows[0]["to"], f"/{EDGE_SECRET}/n/worker/lem/")
        remote_ctxs = [step[2] for step in facts
                       if step[:2] == ["+", "Context"] and step[2].get("node") == "worker"]
        self.assertTrue(remote_ctxs)
        self.assertTrue(all(row["to"].startswith(f"/{EDGE_SECRET}/n/worker/c/")
                            for row in remote_ctxs))
        self.assertNotIn(TOKEN, facts_raw.decode("utf-8"))

        # Binary wiki attachments travel natively over 3 hops with exact bytes and CSP.
        status, hdrs, png = request(self.edge_port, f"/{EDGE_SECRET}/n/worker/lem/wfile/shot.png")
        self.assertEqual((status, hdrs["content-type"], hdrs["content-security-policy"], png),
                         (200, "image/png", FILE_CSP, PNG_BYTES))
        status, hdrs, svg = request(self.edge_port, f"/{EDGE_SECRET}/n/worker/lem/wfile/pic.svg")
        self.assertEqual((status, hdrs["content-type"], hdrs["content-security-policy"], svg),
                         (200, "image/svg+xml", SVG_CSP, SVG_BYTES))

        # Remote wiki HTML page gets WIKI_CSP over HTTP remote.
        status, hdrs, _ = request(self.edge_port, f"/{EDGE_SECRET}/n/worker/w/Index")
        self.assertEqual((status, hdrs["content-security-policy"]), (200, view.WIKI_CSP))

        # POST to Hub store AND POST to Remote store through Edge.
        origin = f"http://127.0.0.1:{self.edge_port}"
        post_hdrs = [("Origin", origin), (server.STORE_HEADER, "1"),
                     ("Content-Type", "application/json")]
        self.assertEqual(request(self.edge_port, f"/{EDGE_SECRET}/lem/store/session",
                                 method="POST", headers=post_hdrs,
                                 body=b'{"theme":"dark"}')[0], 204)
        self.assertEqual(
            json.loads(request(self.edge_port, f"/{EDGE_SECRET}/lem/store/session")[2]),
            {"theme": "dark"},
        )
        self.assertEqual(request(self.edge_port, f"/{EDGE_SECRET}/n/worker/lem/store/session",
                                 method="POST", headers=post_hdrs,
                                 body=b'{"theme":"light"}')[0], 204)
        self.assertEqual(
            json.loads(request(self.edge_port, f"/{EDGE_SECRET}/n/worker/lem/store/session")[2]),
            {"theme": "light"},
        )

        # Gzip passthrough on large page (>64 KB).
        status, hdrs, gz = request(
            self.edge_port, f"/{EDGE_SECRET}/legacy/c/1?turn=2",
            headers=[("Accept-Encoding", "gzip")],
        )
        self.assertEqual(status, 200)
        if hdrs.get("content-encoding") == "gzip":
            self.assertIn(b"<h1>", gzip.decompress(gz))

    def test_static_landing_pages_and_traversal_defense(self):
        status, hdrs, body = request(self.edge_port, "/")
        self.assertEqual((status, hdrs["content-type"], hdrs["content-security-policy"]),
                         (200, "text/html; charset=utf-8", edge.STATIC_CSP))
        self.assertIn(b"autopythia landing", body)
        status, hdrs, body = request(self.edge_port, "/site.css")
        self.assertEqual((status, hdrs["content-type"], body),
                         (200, "text/css; charset=utf-8", b"body{margin:0}"))
        self.assertEqual(request(self.edge_port, "/", method="POST", body=b"{}")[0], 405)
        for bad in ("/.env", "/bad.py", "/link.txt", "/../outside.txt", "/%2e%2e/outside.txt"):
            status, _, body = request(self.edge_port, bad)
            self.assertEqual(status, 404, bad)
            self.assertNotIn(b"OUTSIDE", body)
            self.assertNotIn(b"SECRET=1", body)

    def test_edge_boundary_strips_cookies_and_forged_headers_and_blocks_bad_redirects(self):
        seen = []

        class StubUpstream:
            def respond_http(self, req: server.HttpRequest) -> Response:
                seen.append(req)
                if req.target == "/open-redirect":
                    return Response(302, location="https://evil.example/phish")
                if req.target == "/escape-redirect":
                    return Response(302, location=f"/{EDGE_SECRET}/../other")
                return Response(200, "ok", content_type="text/plain")

        stub_srv = server.Server(StubUpstream(), 0)
        _start_server(stub_srv)
        proxy_app = edge.EdgeApp(
            f"http://127.0.0.1:{stub_srv.server_port}",
            upstream_token=API_TOKEN, secret=EDGE_SECRET,
            public_hosts=("console.example.test",), behind_tls=True,
        )
        proxy_srv = server.Server(proxy_app, 0)
        _start_server(proxy_srv)
        try:
            # Wrong Host -> 403.
            self.assertEqual(
                request(proxy_srv.server_port, f"/{EDGE_SECRET}/ok",
                        hosts=["evil.example.test"])[0],
                403,
            )
            # Valid Host with forged cookies/auth/proxy headers -> stripped before upstream!
            status, _, body = request(
                proxy_srv.server_port, f"/{EDGE_SECRET}/ok",
                hosts=["console.example.test:8443"],
                headers=[
                    ("Cookie", "CF_Authorization=super-secret-jwt"),
                    ("Authorization", "Bearer attacker-token"),
                    (http_client.BASE_HEADER, "/forged"),
                    (http_client.FORWARDED_PROTO_HEADER, "http"),
                    (http_client.FORWARDED_HOST_HEADER, "evil.example"),
                ],
            )
            self.assertEqual((status, body), (200, b"ok"))
            self.assertEqual(len(seen), 1)
            got = seen[0]
            self.assertEqual(got.header_values("Cookie"), [])
            self.assertEqual(got.header_values("Authorization"), [f"Bearer {API_TOKEN}"])
            self.assertEqual(got.header_values(http_client.BASE_HEADER), [f"/{EDGE_SECRET}"])
            self.assertEqual(got.header_values(http_client.FORWARDED_PROTO_HEADER), ["https"])
            self.assertEqual(got.header_values(http_client.FORWARDED_HOST_HEADER),
                             ["console.example.test:8443"])
            # POST requires https:// Origin when behind_tls=True.
            self.assertEqual(
                request(proxy_srv.server_port, f"/{EDGE_SECRET}/lem/store/session",
                        method="POST", hosts=["console.example.test"],
                        headers=[("Origin", "http://console.example.test"),
                                 (server.STORE_HEADER, "1"),
                                 ("Content-Type", "application/json")],
                        body=b"{}")[0],
                403,
            )
            self.assertEqual(
                request(proxy_srv.server_port, f"/{EDGE_SECRET}/lem/store/session",
                        method="POST", hosts=["console.example.test"],
                        headers=[("Origin", "https://console.example.test"),
                                 (server.STORE_HEADER, "1"),
                                 ("Content-Type", "application/json")],
                        body=b"{}")[0],
                200,
            )
            # Disallowed upstream redirects blocked with 502.
            for bad_path in ("/open-redirect", "/escape-redirect"):
                status, _, _ = request(proxy_srv.server_port, f"/{EDGE_SECRET}{bad_path}",
                                       hosts=["console.example.test"])
                self.assertEqual(status, 502, bad_path)
        finally:
            proxy_srv.shutdown()
            proxy_srv.server_close()
            proxy_app.close()
            stub_srv.shutdown()
            stub_srv.server_close()

    def test_peer_cidr_allowlist_and_unreachable_upstream(self):
        with tempfile.TemporaryDirectory(prefix="edge-cidr-") as td:
            cf_file = Path(td) / "cidrs.json"
            cf_file.write_text(json.dumps({"ipv4": ["10.0.0.0/8"], "ipv6": ["::2/128"]}),
                               encoding="utf-8")
            nets = edge.load_allowed_cidrs(cidrs_file=cf_file)
            pred = edge.build_peer_allowlist(nets)
            assert pred is not None
            self.assertTrue(pred("10.1.2.3"))
            self.assertTrue(pred("::ffff:10.1.2.3"))
            self.assertFalse(pred("127.0.0.1"))
            # Server configured with 10.0.0.0/8 drops loopback TCP connections immediately.
            blocked_srv = server.Server(self.edge_app, 0, peer_allowed=pred)
            _start_server(blocked_srv)
            try:
                with socket.create_connection(("127.0.0.1", blocked_srv.server_port),
                                              timeout=5) as sock:
                    sock.settimeout(5)
                    self.assertEqual(sock.recv(1), b"")
            finally:
                blocked_srv.shutdown()
                blocked_srv.server_close()
        # Unreachable upstream returns opaque 502 without leaking upstream token.
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            dead_port = unused.getsockname()[1]
        dead_app = edge.EdgeApp(f"http://127.0.0.1:{dead_port}", upstream_token=API_TOKEN,
                                secret=EDGE_SECRET, timeout=2.0)
        try:
            resp = dead_app.respond_http(server.HttpRequest(
                "GET", f"/{EDGE_SECRET}/", ("127.0.0.1",), (), (), False, None, None,
            ))
            self.assertEqual(resp.status, 502)
            self.assertNotIn(API_TOKEN, resp.body)
        finally:
            dead_app.close()


@unittest.skipUnless(shutil.which("openssl"), "openssl CLI needed to generate temp test cert")
class OfflineTlsEdgeTests(unittest.TestCase):
    """Local loopback TLS 1.3 test using a temporary self-signed certificate (zero network)."""

    def test_tls13_edge_from_pem_and_acme_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="edge-tls-") as td:
            tmp = Path(td)
            cert = tmp / "server.pem"
            key = tmp / "server.key"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec",
                 "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                 "-keyout", str(key), "-out", str(cert), "-days", "1",
                 "-subj", "/CN=localhost",
                 "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            # Also publish into an atomic ACME generation snapshot and verify loader reads it.
            acme_dir = tmp / "acme"
            st = AcmeState(acme_dir)
            st.publish_certificate("localhost", key.read_bytes(), cert.read_bytes(),
                                   {"names": ["localhost"]})
            ctx_acme = edge.build_tls_context(acme_state=acme_dir, acme_name="localhost")
            self.assertEqual(ctx_acme.minimum_version, ssl.TLSVersion.TLSv1_3)

            ws = make_workspace(str(tmp / "ws"))
            store_dir = tmp / "store"
            node_app = server.App(contexts.Roots(ws.registry), TOKEN, store=Store(store_dir),
                                  api_token=API_TOKEN)
            node_srv = server.Server(node_app, 0)
            _start_server(node_srv)
            edge_app = edge.EdgeApp(f"http://127.0.0.1:{node_srv.server_port}",
                                    upstream_token=API_TOKEN, secret=EDGE_SECRET)
            tls_srv = server.Server(edge_app, 0, ssl_context=ctx_acme)
            _start_server(tls_srv)
            try:
                client_ctx = ssl.create_default_context(cafile=str(cert))
                conn = http.client.HTTPSConnection("127.0.0.1", tls_srv.server_port,
                                                   timeout=10, context=client_ctx)
                try:
                    conn.request("GET", f"/{EDGE_SECRET}/",
                                 headers={"Host": f"127.0.0.1:{tls_srv.server_port}"})
                    resp = conn.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(conn.sock.version(), "TLSv1.3")
                    self.assertIn(f'data-home="/{EDGE_SECRET}/"'.encode(), body)
                    # HTTPS POST succeeds with https:// Origin!
                    conn.request(
                        "POST", f"/{EDGE_SECRET}/lem/store/session",
                        body=b'{"theme":"dark"}',
                        headers={
                            "Host": f"127.0.0.1:{tls_srv.server_port}",
                            "Origin": f"https://127.0.0.1:{tls_srv.server_port}",
                            server.STORE_HEADER: "1",
                            "Content-Type": "application/json",
                        },
                    )
                    resp2 = conn.getresponse()
                    resp2.read()
                    self.assertEqual(resp2.status, 204)
                finally:
                    conn.close()
            finally:
                _stop_server(tls_srv, edge_app)
                _stop_server(node_srv, node_app)


class ConfigHttpAndEdgeTests(unittest.TestCase):
    HOME = Path("/home/u")

    def test_parse_node_token_file_http_remote_and_edge(self):
        text = """
[node]
port = 8765
token_file = ~/.pythia/node/api.token

[remote gpu-1]
url = http://127.0.0.1:18765
token_file = ~/.pythia/tokens/gpu-1.token
timeout = 12

[remote cloud-tls]
url = https://box.internal:8443
token_file = /etc/pythia/box.token
ca_file = ~/ca.pem

[edge]
bind = 127.0.0.1
port = 8443
upstream = http://127.0.0.1:8765
upstream_token_file = ~/.pythia/node/api.token
secret_file = ~/.pythia/edge/secret.token
static_dir = ~/site
public_hosts = autopythia.cloud console.autopythia.cloud:8443
behind_tls = yes
allow_cidrs = 127.0.0.1/32 10.0.0.0/8
timeout = 20
max_requests = 32
"""
        s = config.parse(text, "node.ini", home=self.HOME)
        self.assertEqual(s.token_file, "/home/u/.pythia/node/api.token")
        self.assertEqual(len(s.remotes), 2)
        self.assertEqual(s.remotes[0], remote.Way(
            "gpu-1", (), 12.0, "http://127.0.0.1:18765", "/home/u/.pythia/tokens/gpu-1.token",
            None, False,
        ))
        self.assertEqual(s.remotes[1], remote.Way(
            "cloud-tls", (), remote.TIMEOUT, "https://box.internal:8443", "/etc/pythia/box.token",
            "/home/u/ca.pem", False,
        ))
        assert s.edge is not None
        self.assertEqual(s.edge.bind, "127.0.0.1")
        self.assertEqual(s.edge.port, 8443)
        self.assertEqual(s.edge.upstream, "http://127.0.0.1:8765")
        self.assertEqual(s.edge.upstream_token_file, "/home/u/.pythia/node/api.token")
        self.assertEqual(s.edge.secret_file, "/home/u/.pythia/edge/secret.token")
        self.assertEqual(s.edge.static_dir, "/home/u/site")
        self.assertEqual(s.edge.public_hosts,
                         ("autopythia.cloud", "console.autopythia.cloud:8443"))
        self.assertTrue(s.edge.behind_tls)
        self.assertEqual(s.edge.allow_cidrs, ("127.0.0.1/32", "10.0.0.0/8"))
        self.assertEqual((s.edge.timeout, s.edge.max_requests), (20.0, 32))

    def test_invalid_http_remote_and_edge_settings(self):
        for bad in (
            "[remote a]\nurl = http://127.0.0.1:8765\n",  # missing token_file
            "[remote a]\ntoken_file = ~/t\n",  # missing url
            "[remote a]\nurl = http://10.0.0.2:8765\ntoken_file = ~/t\n",  # insecure http
            "[remote a]\nurl = http://127.0.0.1:8765\ntoken_file = ~/t\nhost = x\n",
            "[edge]\nupstream = http://10.0.0.2:8765\n",
            "[edge]\nallow_cidrs = not-a-cidr\n",
            "[edge]\nmax_requests = 0\n",
            "[edge]\nbehind_tls = maybe\n",
            "[edge]\n[edge]\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(config.Invalid):
                config.parse(bad, "t.ini", home=self.HOME)


class PoolRecoveryAndCliSmokeTests(unittest.TestCase):
    def test_http_pool_recovers_from_stale_idle_socket_and_remote_data_api(self):
        with tempfile.TemporaryDirectory(prefix="pool-rec-") as td:
            tmp = Path(td)
            ws = make_workspace(str(tmp / "ws"))
            tok_file = _write_token(tmp / "api.token", API_TOKEN)
            app = server.App(contexts.Roots(ws.registry), TOKEN, store=Store(tmp / "store"),
                             api_token=API_TOKEN, said="pool test.")
            srv = server.Server(app, 0, request_timeout=0.35)
            _start_server(srv)
            hr = remote.HttpRemote("box", f"http://127.0.0.1:{srv.server_port}",
                                   f"/{TOKEN}/n/box", token_file=str(tok_file))
            try:
                h1 = hr.health()
                self.assertIsNotNone(h1)
                self.assertEqual(h1["protocol"], http_client.PROTOCOL_NAME)
                self.assertEqual(h1["said"], "pool test.")
                c1 = hr.contexts()
                self.assertIsNotNone(c1)
                self.assertTrue(any(r["id"] == "1" for r in c1["roots"]))
                # Force the server to close the idle keep-alive socket while pool still thinks
                # it is warm (idle_ttl=4.0 > server request_timeout=0.35), then verify seamless
                # transparent single-retry recovery.
                time.sleep(0.55)
                h2 = hr.health()
                self.assertIsNotNone(h2)
                self.assertEqual(h2["protocol"], http_client.PROTOCOL_NAME)
            finally:
                hr.close()
                _stop_server(srv, app)

    def test_cli_node_and_edge_entrypoints_end_to_end_offline(self):
        with tempfile.TemporaryDirectory(prefix="node-edge-cli-") as td:
            tmp = Path(td)
            ws = make_workspace(str(tmp / "ws"))
            tok_file = tmp / "node.token"
            sec_file = tmp / "edge.secret"
            env = {**os.environ, "PYTHIA_REGISTRY": "none", "PYTHIA_NODE_CONFIG": "none"}
            node_proc = subprocess.Popen(
                [sys.executable, "-m", "pythia.interaction.node",
                 "--registry", str(ws.registry), "--store", str(tmp / "store"),
                 "--port", "0", "--token-file", str(tok_file)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            edge_proc = None
            try:
                node_port = None
                node_lines = []
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    line = node_proc.stdout.readline()
                    if not line:
                        break
                    node_lines.append(line)
                    if "internal HTTP API: http://127.0.0.1:" in line:
                        node_port = int(line.split("http://127.0.0.1:", 1)[1].split("/", 1)[0])
                        break
                self.assertIsNotNone(node_port, "".join(node_lines))
                api_tok = http_client.read_token_file(tok_file)
                self.assertNotIn(api_tok, "".join(node_lines))

                edge_proc = subprocess.Popen(
                    [sys.executable, "-m", "pythia.interaction.node.edge",
                     "--config", "none", "--port", "0",
                     "--upstream", f"http://127.0.0.1:{node_port}",
                     "--upstream-token-file", str(tok_file),
                     "--secret-file", str(sec_file)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                )
                edge_port = None
                edge_lines = []
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    line = edge_proc.stdout.readline()
                    if not line:
                        break
                    edge_lines.append(line)
                    if "listening (HTTP/1.1) on 127.0.0.1:" in line:
                        edge_port = int(line.split("127.0.0.1:", 1)[1].split(" ", 1)[0])
                        break
                self.assertIsNotNone(edge_port, "".join(edge_lines))
                secret = http_client.read_token_file(sec_file)
                edge_out = "".join(edge_lines)
                self.assertNotIn(api_tok, edge_out)
                self.assertNotIn(secret, edge_out)

                status, _, body = request(edge_port, f"/{secret}/")
                self.assertEqual(status, 200)
                self.assertIn(f'data-home="/{secret}/"'.encode(), body)
                self.assertEqual(request(edge_port, "/wrong/")[0], 404)
            finally:
                for proc in (edge_proc, node_proc):
                    if proc is not None and proc.poll() is None:
                        proc.send_signal(signal.SIGTERM)
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                    if proc is not None:
                        for stream in (proc.stdout, proc.stderr):
                            if stream is not None:
                                stream.close()


if __name__ == "__main__":
    unittest.main()
