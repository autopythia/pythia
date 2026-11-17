"""The node's certificate (``pythia/interaction/node/gateway/acme/``): ECDSA by RFC 6979's own
vectors, and against openssl where it's installed; DER, the CSR and the keys, as openssl
reads and writes them; JWS; DNS's packets; the settings' schema; the token's file; and
whole runs against a fake CA, a fake Cloudflare and a fake name server, on 127.0.0.1."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import struct
import sys
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from pythia.interaction.node import config
from pythia.interaction.node.gateway.acme import client, cloudflare, der, dns, jws, p256, protocol, run, state
from pythia.interaction.node.gateway.acme.__main__ import main

OPENSSL = shutil.which("openssl")
# RFC 6979, A.2.5: P-256's key, and its signatures with SHA-256.
X = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
UX = 0x60FED4BA255A9D31C961EB74C6356D68C049B8923B61FA6CE669622E60F29FB6
UY = 0x7903FE1008B8BC99A41AE9E95628BC64F2F1B20C2D7E9F5177A3C294D4462299
VECTORS = {
    b"sample": (0xA6E3C57DD01ABE90086538398355DD4C3B17AA873382B0F24D6129493D8AAD60,
                0xEFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716,
                0xF7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8),
    b"test": (0xD16B6AE827F17175E040871A1C7EC3500192C4C92677336EC2537ACAEE0008E0,
              0xF1ABB023518351CD71D881567B1EA663ED3EFCF6C5132B354F28D3B0B7D38367,
              0x019F4113742A2B14BD25926B49C649155F267E60D3814B4C0CC84250E46F0083),
}
NAME = "acme-test.example.test"
TOKEN = "t0ken_for-the-fake-cloudflare-0123456789"


def openssl(*args: str, cwd: Path, data: Optional[bytes] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["openssl", *args], input=data, capture_output=True, cwd=cwd)


class P256Tests(unittest.TestCase):
    def test_the_curve(self):
        self.assertTrue(p256.on_curve(p256.G))
        self.assertIsNone(p256.multiply(p256.N))
        self.assertEqual(p256.multiply(p256.N - 1), (p256.G[0], p256.P - p256.G[1]))
        self.assertEqual(p256.multiply(5), p256._add(p256.multiply(2), p256.multiply(3)))

    def test_rfc_6979s_vectors(self):
        key = p256.PrivateKey(X)
        self.assertEqual(key.public, (UX, UY))
        for message, (k, r, s) in VECTORS.items():
            with self.subTest(message=message):
                self.assertEqual(next(p256.nonces(X, hashlib.sha256(message).digest())), k)
                self.assertEqual(key.sign(message), (r, s))

    def test_blinding_changes_nothing_but_time(self):
        for _ in range(5):
            self.assertEqual(p256.multiply(X), (UX, UY))

    def test_a_signature_checks_and_a_changed_one_doesnt(self):
        key = p256.PrivateKey.generate()
        r, s = key.sign(b"message")
        self.assertTrue(p256.verify(key.public, b"message", (r, s)))
        self.assertFalse(p256.verify(key.public, b"messagE", (r, s)))
        self.assertFalse(p256.verify(key.public, b"message", (r, s ^ 1)))
        self.assertFalse(p256.verify(key.public, b"message", (0, s)))
        with self.assertRaises(ValueError):
            p256.PrivateKey(p256.N)
        self.assertNotIn(hex(key.secret)[2:], repr(key))

    @unittest.skipUnless(OPENSSL, "openssl isn't installed")
    def test_openssl_checks_ours_and_we_check_openssls(self):
        where = Path(tempfile.mkdtemp(prefix="acme-p256-"))
        self.addCleanup(shutil.rmtree, where, True)
        key = p256.PrivateKey.generate()
        (where / "key.pem").write_text(der.pem("PRIVATE KEY", der.pkcs8(key)))
        (where / "public.pem").write_text(der.pem("PUBLIC KEY", der.spki(key.public_bytes())))
        (where / "message").write_bytes(b"a message")
        (where / "ours.der").write_bytes(der.signature(key.sign(b"a message")))
        checked = openssl("dgst", "-sha256", "-verify", "public.pem", "-signature", "ours.der",
                          "message", cwd=where)
        self.assertIn(b"Verified OK", checked.stdout)
        openssl("dgst", "-sha256", "-sign", "key.pem", "-out", "theirs.der", "message", cwd=where)
        item = der.one((where / "theirs.der").read_bytes(), der.SEQUENCE)
        r, s = (der.integer_value(each) for each in der.children(item.content))
        self.assertTrue(p256.verify(key.public, b"a message", (r, s)))


class DerTests(unittest.TestCase):
    def setUp(self):
        self.where = Path(tempfile.mkdtemp(prefix="acme-der-"))
        self.addCleanup(shutil.rmtree, self.where, True)

    def test_integers_and_oids(self):
        self.assertEqual(der.integer(0), b"\x02\x01\x00")
        self.assertEqual(der.integer(127), b"\x02\x01\x7f")
        self.assertEqual(der.integer(128), b"\x02\x02\x00\x80")
        self.assertEqual(der.integer(256), b"\x02\x02\x01\x00")
        self.assertEqual(der.oid(der.EC_PUBLIC_KEY), bytes.fromhex("06072a8648ce3d0201"))
        self.assertEqual(der.oid_text(der.one(der.oid(der.PRIME256V1))), der.PRIME256V1)
        self.assertEqual(der.tlv(4, b"x" * 200)[:3], b"\x04\x81\xc8")

    def test_a_key_round_trips(self):
        key = p256.PrivateKey.generate()
        again = der.private_key(der.pkcs8(key))
        self.assertEqual((again.secret, again.public), (key.secret, key.public))
        with self.assertRaises(der.Invalid):
            der.private_key(der.pkcs8(key)[:-1])

    @unittest.skipUnless(OPENSSL, "openssl isn't installed")
    def test_keys_as_openssl_writes_them(self):
        key = p256.PrivateKey.generate()
        (self.where / "ours.pem").write_text(der.pem("PRIVATE KEY", der.pkcs8(key)))
        checked = openssl("pkey", "-in", "ours.pem", "-check", "-noout", cwd=self.where)
        self.assertIn(b"Key is valid", checked.stdout + checked.stderr)
        again = openssl("pkey", "-in", "ours.pem", cwd=self.where).stdout.decode()
        self.assertEqual(der.pem_blocks(again), [("PRIVATE KEY", der.pkcs8(key))])
        openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out",
                "theirs.pem", cwd=self.where)
        (_kind, data), = der.pem_blocks((self.where / "theirs.pem").read_text())
        self.assertEqual(der.pkcs8(der.private_key(data)), data)

    @unittest.skipUnless(OPENSSL, "openssl isn't installed")
    def test_a_csr_that_openssl_checks(self):
        key = p256.PrivateKey.generate()
        names = [NAME, "b.example.test"]
        data = der.csr(key, names)
        (self.where / "csr.pem").write_text(der.pem("CERTIFICATE REQUEST", data))
        checked = openssl("req", "-in", "csr.pem", "-noout", "-verify", cwd=self.where)
        self.assertIn(b"verify OK", checked.stdout + checked.stderr)
        text = openssl("req", "-in", "csr.pem", "-noout", "-text", cwd=self.where).stdout
        self.assertIn(f"DNS:{NAME}, DNS:b.example.test".encode(), text)
        self.assertEqual(der.request(data), der.Request(tuple(names), key.public_bytes(), True))

    @unittest.skipUnless(OPENSSL, "openssl isn't installed")
    def test_what_a_certificate_of_openssls_says(self):
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                "-keyout", "key.pem", "-subj", "/CN=t", "-days", "10", "-addext",
                f"subjectAltName=DNS:{NAME},DNS:b.example.test", "-out", "cert.pem",
                cwd=self.where)
        said = openssl("x509", "-in", "cert.pem", "-noout", "-serial", "-ext",
                       "authorityKeyIdentifier", cwd=self.where).stdout.decode()
        (_kind, data), = der.pem_blocks((self.where / "cert.pem").read_text())
        certificate = der.certificate(data)
        self.assertEqual(certificate.names, (NAME, "b.example.test"))
        self.assertEqual(int.from_bytes(certificate.serial, "big"),
                         int(said.split("serial=")[1].split()[0], 16))
        self.assertEqual((certificate.not_after - certificate.not_before).days, 10)
        key_id = "".join(said.split("Authority Key Identifier:")[1].split()[:1])
        self.assertEqual(certificate.key_id.hex(), key_id.replace(":", "").lower())
        (_kind, key), = der.pem_blocks((self.where / "key.pem").read_text())
        self.assertEqual(certificate.public, der.private_key(key).public_bytes())


class JwsTests(unittest.TestCase):
    def test_a_request_signed_by_its_jwk_then_by_its_account(self):
        key = p256.PrivateKey(X)
        body = json.loads(jws.sign(key, "https://ca.test/new", "n0nce", {"a": 1}))
        head = json.loads(jws.unb64(body["protected"]))
        self.assertEqual(head, {"alg": "ES256", "nonce": "n0nce", "url": "https://ca.test/new",
                                "jwk": jws.jwk(key)})
        self.assertEqual(json.loads(jws.unb64(body["payload"])), {"a": 1})
        signature = jws.unb64(body["signature"])
        self.assertEqual(len(signature), 64)
        self.assertTrue(p256.verify(key.public, f"{body['protected']}.{body['payload']}".encode(),
                                    (int.from_bytes(signature[:32], "big"),
                                     int.from_bytes(signature[32:], "big"))))
        body = json.loads(jws.sign(key, "https://ca.test/x", "n1", None, kid="https://ca.test/a"))
        self.assertEqual(body["payload"], "")
        self.assertEqual(json.loads(jws.unb64(body["protected"]))["kid"], "https://ca.test/a")

    def test_the_thumbprint_hashes_the_jwks_members_in_order(self):
        key = p256.PrivateKey(X)
        members = jws.jwk(key)
        text = (f'{{"crv":"P-256","kty":"EC","x":"{members["x"]}",'
                f'"y":"{members["y"]}"}}').encode()
        self.assertEqual(jws.thumbprint(key), jws.b64(hashlib.sha256(text).digest()))


def dns_answer(query: bytes, texts: List[str], *, cut: bool = False) -> bytes:
    """An authority's answer to ``query``: ``texts`` as TXT records of its name."""
    end = 12
    while query[end]:
        end += 1 + query[end]
    end += 5
    flags = 0x8400 | (0x0200 if cut else 0)
    header = query[:2] + struct.pack(">HHHHH", flags, 1, 0 if cut else len(texts), 0, 0)
    records = b"" if cut else b"".join(
        b"\xc0\x0c" + struct.pack(">HHIH", dns.TXT, dns.IN, 60, len(text) + 1)
        + bytes((len(text),)) + text.encode() for text in texts)
    return header + query[12:end] + records


class FakeNameServer:
    """A name server on 127.0.0.1, over UDP and TCP, that answers TXT queries by
    ``texts(name)``; over UDP, cut short, with ``cut``."""

    def __init__(self, texts, cut=False) -> None:
        self.texts, self.cut = texts, cut
        # A port free for both: TCP's, then UDP's of the same number, else another.
        for _ in range(50):
            self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.tcp.bind(("127.0.0.1", 0))
            self.port = self.tcp.getsockname()[1]
            self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                self.udp.bind(("127.0.0.1", self.port))
                break
            except OSError:
                self.udp.close()
                self.tcp.close()
        else:
            raise OSError("no port is free for both TCP and UDP")
        self.tcp.listen()
        for target in (self._serve_udp, self._serve_tcp):
            threading.Thread(target=target, daemon=True).start()

    def _name(self, query: bytes) -> str:
        return dns._name(query, 12)[0]

    def _serve_udp(self) -> None:
        while True:
            try:
                query, peer = self.udp.recvfrom(4096)
            except OSError:
                return
            texts = self.texts(self._name(query))
            reply = dns_answer(query, texts, cut=bool(self.cut))
            if self.cut == "partial":
                reply = bytearray(dns_answer(query, texts))
                reply[2] |= 0x02
                reply = bytes(reply[:len(query) + 2])  # advertised record cut mid-header
            self.udp.sendto(reply, peer)

    def _serve_tcp(self) -> None:
        while True:
            try:
                connection, _peer = self.tcp.accept()
            except OSError:
                return
            with connection:
                size = struct.unpack(">H", dns._exactly(connection, 2))[0]
                query = dns._exactly(connection, size)
                reply = dns_answer(query, self.texts(self._name(query)))
                connection.sendall(struct.pack(">H", len(reply)) + reply)

    def close(self) -> None:
        self.udp.close()
        self.tcp.close()


class DnsTests(unittest.TestCase):
    def test_a_cut_record_asks_for_tcp_before_parsing_its_body(self):
        name = "_acme-challenge.a.example.test"
        question = dns.question(0x1234, name)
        reply = bytearray(dns_answer(question, ["proof"]))
        reply[2] |= 0x02
        for end in (12, len(question), len(question) + 2, len(reply) - 1):
            with self.subTest(end=end):
                self.assertEqual(dns.answers(bytes(reply[:end]), 0x1234, name),
                                 (0, True, []))

    def test_incomplete_records_raise_value_error_not_struct_error(self):
        name = "_acme-challenge.a.example.test"
        reply = dns_answer(dns.question(0x1234, name), ["proof"])
        for end in range(len(reply)):
            with self.subTest(end=end), self.assertRaises(ValueError):
                dns.answers(reply[:end], 0x1234, name)
        # The record's length fits, but its TXT string claims more bytes than it has.
        broken = reply[:-6] + b"\x40proof"
        with self.assertRaises(ValueError):
            dns.answers(broken, 0x1234, name)

    def test_a_question_and_an_answer_with_pointers(self):
        query = dns.question(0x1234, "_acme-challenge.a.example.test")
        self.assertEqual(query[:12], bytes.fromhex("123400000001000000000000"))
        self.assertEqual(query[12:], b"\x0f_acme-challenge\x01a\x07example\x04test\x00"
                         b"\x00\x10\x00\x01")
        answer = dns_answer(query, ["one", "two"])
        self.assertEqual(dns.answers(answer, 0x1234, "_acme-challenge.a.example.test"),
                         (0, False, ["one", "two"]))
        self.assertEqual(dns.answers(answer, 0x1234, "other.example.test")[2], [])
        with self.assertRaises(ValueError):
            dns.answers(answer, 0x4321, "_acme-challenge.a.example.test")

    def test_a_query_over_udp_and_over_tcp_when_it_was_cut_short(self):
        for cut in (False, True, "partial"):
            with self.subTest(cut=cut):
                server = FakeNameServer(lambda name: [f"value of {name}"], cut=cut)
                try:
                    self.assertEqual(dns.query("127.0.0.1", "x.example.test", server.port),
                                     (0, ["value of x.example.test"]))
                finally:
                    server.close()

    def test_wait_for_says_which_record_is_missing(self):
        server = FakeNameServer(lambda name: [])
        try:
            with self.assertRaises(client.Failure) as caught:
                dns.wait_for(["127.0.0.1"], {"_acme-challenge.x.example.test": "v"},
                             port=server.port, seconds=0.2, interval=0.1)
            self.assertIn("_acme-challenge.x.example.test at 127.0.0.1", str(caught.exception))
        finally:
            server.close()


class ClientTests(unittest.TestCase):
    def test_ipv4_first(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        found = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", port, 0, 0)),
                 (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        tried = []
        real = socket.socket

        class Watched(real):
            def connect(self, address):
                tried.append(address[0])
                return super().connect(address)

        with mock.patch.object(client.socket, "getaddrinfo", return_value=found), \
                mock.patch.object(client.socket, "socket", Watched):
            client.connect("ca.example.test", port).close()
        listener.close()
        self.assertEqual(tried, ["127.0.0.1"])

    def test_only_https_but_on_127_0_0_1(self):
        with self.assertRaises(client.Failure):
            client.Client().request("GET", "http://example.test/")


class TimeTests(unittest.TestCase):
    def test_fractions_are_shortened_without_consuming_the_zone(self):
        for zone in ("Z", "+00:00", "+05:30", "-07:00"):
            for fraction in ("", ".1", ".123", ".123456", ".123456789"):
                with self.subTest(zone=zone, fraction=fraction):
                    text = "2026-11-12T15:30:00" + fraction + zone
                    normalized = (fraction[:7] + "000000")[:7] if fraction else ""
                    expected = datetime.fromisoformat(
                        "2026-11-12T15:30:00" + normalized + zone.replace("Z", "+00:00"))
                    self.assertEqual(protocol.parse_time(text), expected)
        self.assertEqual(protocol.parse_time("2026-11-12t15:30:00.1z"),
                         datetime(2026, 11, 12, 15, 30, 0, 100000, timezone.utc))

    def test_invalid_times_do_not_become_naive_or_lose_their_zone(self):
        for text in (None, 123, "", "2026-11-12T15:30:00", "2026-11-12",
                     "2026-11-12T15:30:00.+05:30", "2026-11-12T15:30:00.1+25:00",
                     "2026-11-12T15:30:00.1+05:99"):
            with self.subTest(text=text):
                self.assertIsNone(protocol.parse_time(text))


class CertificateStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="acme-generations-")
        self.addCleanup(self.tmp.cleanup)
        self.state = state.State(Path(self.tmp.name) / "state")

    def test_an_interrupted_first_publication_exposes_no_certificate(self):
        write = state.State.write
        def interrupted(store, name, data):
            if name == f"{NAME}.current":
                raise KeyboardInterrupt
            write(store, name, data)
        with self.state.locked(), mock.patch.object(state.State, "write", interrupted), \
                self.assertRaises(KeyboardInterrupt):
            self.state.publish_certificate(NAME, b"key", b"chain", {"serial": 1})
        snapshot = self.state.certificate(NAME)
        self.assertEqual(snapshot.path, self.state.path)
        for suffix in ("key", "pem", "json"):
            self.assertIsNone(snapshot.read(f"{NAME}.{suffix}"))

    def test_publication_is_atomic_at_every_file_boundary(self):
        with self.state.locked():
            old = self.state.publish_certificate(NAME, b"key0", b"chain0", {"serial": 0})
            write = state.State.write
            for stop_at in (f"{NAME}.key", f"{NAME}.pem", f"{NAME}.json", f"{NAME}.current"):
                def interrupted(store, name, data):
                    if name == stop_at:
                        raise KeyboardInterrupt
                    write(store, name, data)
                with self.subTest(stop_at=stop_at), \
                        mock.patch.object(state.State, "write", interrupted), \
                        self.assertRaises(KeyboardInterrupt):
                    self.state.publish_certificate(NAME, b"key1", b"chain1", {"serial": 1})
                current = self.state.certificate(NAME)
                self.assertEqual(current.path, old.path)
                self.assertEqual(current.read(f"{NAME}.key"), b"key0")
                self.assertEqual(current.read(f"{NAME}.pem"), b"chain0")
                self.assertEqual(current.read_json(f"{NAME}.json"), {"serial": 0})

    def test_pinned_readers_and_an_interrupt_after_publication_keep_complete_pairs(self):
        with self.state.locked():
            old = self.state.publish_certificate(NAME, b"key0", b"chain0", {"serial": 0})
            write = state.State.write
            def interrupted(store, name, data):
                write(store, name, data)
                if name == f"{NAME}.current":
                    raise KeyboardInterrupt
            with mock.patch.object(state.State, "write", interrupted), \
                    self.assertRaises(KeyboardInterrupt):
                self.state.publish_certificate(NAME, b"key1", b"chain1", {"serial": 1})
            current = self.state.certificate(NAME)
            self.assertNotEqual(current.path, old.path)
            for snapshot, number in ((old, 0), (current, 1)):
                self.assertEqual(snapshot.read(f"{NAME}.key"), f"key{number}".encode())
                self.assertEqual(snapshot.read(f"{NAME}.pem"), f"chain{number}".encode())
                self.assertEqual(snapshot.read_json(f"{NAME}.json"), {"serial": number})

    def test_bad_pointers_and_symlink_generations_are_refused(self):
        for generation in (None, "../outside", "/outside", f".{NAME}-x/../y"):
            self.state.write_json(f"{NAME}.current", {"generation": generation})
            with self.subTest(generation=generation), self.assertRaises(client.Failure):
                self.state.certificate(NAME)
        (self.state.path / f".{NAME}-link").symlink_to(self.tmp.name, target_is_directory=True)
        self.state.write_json(f"{NAME}.current", {"generation": f".{NAME}-link"})
        with self.assertRaises(client.Failure):
            self.state.certificate(NAME)


class TokenTests(unittest.TestCase):
    def test_a_token_file_of_yours_that_no_one_else_reads(self):
        where = Path(tempfile.mkdtemp(prefix="acme-token-"))
        self.addCleanup(shutil.rmtree, where, True)
        path = where / "token"
        path.write_text(TOKEN + "\n")
        os.chmod(path, 0o600)
        self.assertEqual(run.read_token(str(path)), TOKEN)
        os.chmod(path, 0o640)
        with self.assertRaises(client.Failure) as caught:
            run.read_token(str(path))
        self.assertIn("(mode 0640): make it 0600", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        os.chmod(path, 0o600)
        path.write_text("two words\n")
        with self.assertRaises(client.Failure):
            run.read_token(str(path))
        with self.assertRaises(client.Failure):
            run.read_token(str(where / "missing"))


class Http(ThreadingHTTPServer):
    daemon_threads = True


def serve(answer) -> Http:
    """A server on 127.0.0.1 whose requests ``answer(method, path, headers, body)``
    answers with (status, headers, body)."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self):
            size = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(size) if size else b""
            status, headers, data = answer(self.command, self.path, self.headers, body)
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = do_HEAD = do_POST = do_DELETE = _answer

    server = Http(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _json(status: int, value: object, *headers) -> tuple:
    return status, [("Content-Type", "application/json"), *headers], json.dumps(value).encode()


class FakeCloudflare:
    """Cloudflare's API, for one zone, ``example.test``, whose name server is the fake's."""

    def __init__(self, permissions=("#dns_records:edit", "#dns_records:read", "#zone:read")):
        self.permissions = list(permissions)
        self.comments = True  # whether a record keeps its comment
        self.records: Dict[str, dict] = {}
        self.made: List[dict] = []
        self.deleted: List[str] = []
        self.lock = threading.Lock()
        self.server = serve(self.answer)
        self.api = f"http://127.0.0.1:{self.server.server_port}/client/v4"

    def texts(self, name: str) -> List[str]:
        with self.lock:
            return [cloudflare.txt_value(record["content"]) for record in self.records.values()
                    if record["name"] == name and record["type"] == "TXT"]

    def answer(self, method, path, headers, body):
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return _json(403, {"success": False, "errors": [{"code": 9109,
                                                             "message": "Unauthorized"}]})
        parts = urlsplit(path)
        route, query = parts.path[len("/client/v4"):], parse_qs(parts.query)
        ok = lambda result: _json(200, {"success": True, "result": result,  # noqa: E731
                                        "result_info": {"total_pages": 1}})
        if route == "/zones":
            return ok([{"id": "z1", "name": "example.test", "name_servers": ["127.0.0.1"],
                        "account": {"id": "a1"}, "permissions": self.permissions}])
        if route == "/user/tokens/verify":
            return _json(401, {"success": False, "errors": [{"code": 1000,
                                                             "message": "Invalid API Token"}]})
        if route == "/accounts/a1/tokens/verify":
            return ok({"status": "active", "expires_on": "2099-01-01T00:00:00Z"})
        if route == "/ips":
            return ok({"ipv4_cidrs": ["198.51.100.0/24"], "ipv6_cidrs": ["2001:db8::/32"]})
        if route == "/zones/z1/dns_records" and method == "POST":
            value = json.loads(body)
            if not self.comments:
                value["comment"] = None
            with self.lock:
                record = {**value, "id": f"r{len(self.made) + 1}", "proxied": False}
                self.records[record["id"]] = record
                self.made.append(record)
            return ok(record)
        if route == "/zones/z1/dns_records" and method == "GET":
            with self.lock:
                return ok([record for record in self.records.values()
                           if record["name"] == query["name"][0]
                           and record["type"] == query["type"][0]])
        if route.startswith("/zones/z1/dns_records/") and method == "DELETE":
            rid = route.rsplit("/", 1)[1]
            with self.lock:
                self.records.pop(rid)
                self.deleted.append(rid)
            return ok({"id": rid})
        return _json(404, {"success": False, "errors": [{"code": 7003, "message": route}]})


def problem(status: int, kind: str, detail: str, nonce: str) -> tuple:
    return status, [("Content-Type", "application/problem+json"), ("Replay-Nonce", nonce)], \
        json.dumps({"type": "urn:ietf:params:acme:error:" + kind, "detail": detail}).encode()


class FakeCA:
    """An ACME CA that checks every request's JWS and nonce, validates a dns-01 challenge
    by the fake Cloudflare's records, and issues certificates of ``lifetime``."""

    def __init__(self, records) -> None:
        self.records = records  # name: its TXT texts
        self.key = p256.PrivateKey.generate()
        self.key_id = os.urandom(20)
        self.lock = threading.Lock()
        self.nonces: set = set()
        self.accounts: Dict[str, dict] = {}
        self.orders: Dict[str, dict] = {}
        self.authorizations: Dict[str, dict] = {}
        self.bad_nonces = 0  # requests to refuse with badNonce, from the next
        self.replaced: List[Optional[str]] = []
        self.issued: List[bytes] = []
        self.lifetime = timedelta(days=90)
        self.window: Optional[tuple] = None  # ARI's, else 60 to 62 days on
        self.server = serve(self.answer)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def nonce(self) -> str:
        value = jws.b64(os.urandom(12))
        self.nonces.add(value)
        return value

    def answer(self, method, path, headers, body):
        with self.lock:
            return self._answer(method, path, body)

    def _answer(self, method, path, body):
        base = self.base
        if path == "/dir":
            return _json(200, {"newNonce": base + "/nonce", "newAccount": base + "/account",
                               "newOrder": base + "/order", "renewalInfo": base + "/ari",
                               "meta": {"termsOfService": base + "/terms",
                                        "profiles": {"classic": "", "tlsserver": ""}}})
        if path == "/nonce":
            return 200, [("Replay-Nonce", self.nonce())], b""
        if path.startswith("/ari/"):
            now = datetime.now(timezone.utc)
            start, end = self.window or (now + timedelta(days=60), now + timedelta(days=62))
            return _json(200, {"suggestedWindow": {"start": run._iso(start),
                                                   "end": run._iso(end)}},
                         ("Retry-After", "21600"))
        fresh = self.nonce()
        request = json.loads(body)
        head = json.loads(jws.unb64(request["protected"]))
        if head.get("url") != base + path or head.get("alg") != "ES256":
            return problem(400, "malformed", "the url or alg isn't this request's", fresh)
        if self.bad_nonces > 0 or head.get("nonce") not in self.nonces:
            self.bad_nonces = max(0, self.bad_nonces - 1)
            return problem(400, "badNonce", "that nonce isn't one of ours", fresh)
        self.nonces.discard(head["nonce"])
        jwk = head["jwk"] if "jwk" in head else self.accounts.get(head.get("kid"))
        if jwk is None:
            return problem(400, "accountDoesNotExist", "no such account", fresh)
        public = p256.public_from_bytes(b"\x04" + jws.unb64(jwk["x"]) + jws.unb64(jwk["y"]))
        signature = jws.unb64(request["signature"])
        if not p256.verify(public, f"{request['protected']}.{request['payload']}".encode(),
                           (int.from_bytes(signature[:32], "big"),
                            int.from_bytes(signature[32:], "big"))):
            return problem(400, "malformed", "the signature doesn't check", fresh)
        payload = json.loads(jws.unb64(request["payload"])) if request["payload"] else None
        ok = lambda value, *more: _json(200, value, ("Replay-Nonce", fresh), *more)  # noqa
        if path == "/account":
            url = base + "/account/" + _thumbprint(jwk)[:16]
            if url in self.accounts:
                return ok({"status": "valid"}, ("Location", url))
            if not (payload or {}).get("termsOfServiceAgreed"):
                return problem(400, "accountDoesNotExist", "no such account", fresh)
            self.accounts[url] = jwk
            status, headers, data = ok({"status": "valid"}, ("Location", url))
            return 201, headers, data
        if path == "/order":
            self.replaced.append(payload.get("replaces"))
            number = str(len(self.orders) + 1)
            names = [each["value"] for each in payload["identifiers"]]
            links = []
            for name in names:
                key = f"{number}-{name}"
                self.authorizations[key] = {
                    "status": "pending", "identifier": {"type": "dns", "value": name},
                    "challenges": [{"type": "http-01", "url": f"{base}/challenge/{key}/h",
                                    "token": "h"},
                                   {"type": "dns-01", "url": f"{base}/challenge/{key}",
                                    "token": jws.b64(os.urandom(16)), "status": "pending"}],
                    "jwk": jwk}
                links.append(f"{base}/authz/{key}")
            self.orders[number] = {"status": "pending", "names": names, "authorizations": links,
                                   "finalize": f"{base}/finalize/{number}"}
            status, headers, data = ok(self._order(number),
                                       ("Location", f"{base}/orders/{number}"))
            return 201, headers, data
        if path.startswith("/authz/"):
            value = dict(self.authorizations[path[len("/authz/"):]])
            value.pop("jwk")
            return ok(value)
        if path.startswith("/challenge/"):
            authorization = self.authorizations[path[len("/challenge/"):]]
            challenge = authorization["challenges"][1]
            name = authorization["identifier"]["value"]
            expected = jws.b64(hashlib.sha256(
                f"{challenge['token']}.{_thumbprint(authorization['jwk'])}".encode()).digest())
            found = self.records(f"_acme-challenge.{name}")
            authorization["status"] = "valid" if expected in found else "invalid"
            challenge["status"] = authorization["status"]
            if authorization["status"] == "invalid":
                challenge["error"] = {"type": "urn:ietf:params:acme:error:unauthorized",
                                      "detail": f"no TXT record of the challenge at {name}"}
            return ok(challenge)
        if path.startswith("/orders/"):
            return ok(self._order(path[len("/orders/"):]))
        if path.startswith("/finalize/"):
            number = path[len("/finalize/"):]
            asked = der.request(jws.unb64(payload["csr"]))
            order = self.orders[number]
            if not asked.signed or sorted(asked.names) != sorted(order["names"]):
                return problem(400, "badCSR", "the CSR isn't the order's", fresh)
            leaf = self._issue(asked.public, order["names"])
            self.issued.append(leaf)
            order["chain"] = der.pem("CERTIFICATE", leaf) + der.pem("CERTIFICATE",
                                                                    self._issue_root())
            order["status"] = "valid"
            return ok(self._order(number))
        if path.startswith("/certificate/"):
            chain = self.orders[path[len("/certificate/"):]]["chain"]
            return 200, [("Content-Type", "application/pem-certificate-chain"),
                         ("Replay-Nonce", fresh)], chain.encode()
        return problem(404, "malformed", "no such resource", fresh)

    def _order(self, number: str) -> dict:
        order = self.orders[number]
        statuses = {self.authorizations[link.rsplit("/", 1)[1]]["status"]
                    for link in order["authorizations"]}
        if order["status"] == "pending" and statuses == {"valid"}:
            order["status"] = "ready"
        elif "invalid" in statuses:
            order["status"] = "invalid"
        value = {key: order[key] for key in ("status", "authorizations", "finalize")}
        if order["status"] == "valid":
            value["certificate"] = f"{self.base}/certificate/{number}"
        return value

    def _issue(self, public: bytes, names: List[str]) -> bytes:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        aki = der.sequence(der.oid(der.AUTHORITY_KEY_ID),
                           der.octet_string(der.sequence(der.tlv(der.KEY_ID, self.key_id))))
        san = der.sequence(der.oid(der.SUBJECT_ALT_NAME), der.octet_string(der.dns_names(names)))
        tbs = der.sequence(
            der.explicit(0, der.integer(2)), der.integer(int.from_bytes(os.urandom(16), "big")),
            der.sequence(der.oid(der.ECDSA_SHA256)), der.name("Fake CA"),
            der.sequence(der.utc_time(now - timedelta(hours=1)),
                         der.utc_time(now - timedelta(hours=1) + self.lifetime)),
            der.name(), der.spki(public), der.explicit(3, der.sequence(san, aki)))
        return der.sequence(tbs, der.sequence(der.oid(der.ECDSA_SHA256)),
                            der.bit_string(der.signature(self.key.sign(tbs))))

    def _issue_root(self) -> bytes:
        return self._issue(self.key.public_bytes(), ["fake-ca.example.test"])


def _thumbprint(jwk: dict) -> str:
    text = json.dumps({key: jwk[key] for key in ("crv", "kty", "x", "y")}, sort_keys=True,
                      separators=(",", ":"))
    return jws.b64(hashlib.sha256(text.encode()).digest())


class RunTests(unittest.TestCase):
    """Whole runs, against the fakes."""

    def setUp(self):
        self.where = Path(tempfile.mkdtemp(prefix="acme-run-"))
        self.addCleanup(shutil.rmtree, self.where, True)
        self.cloudflare = FakeCloudflare()
        self.ca = FakeCA(self.cloudflare.texts)
        self.names = FakeNameServer(self.cloudflare.texts)
        self.token = self.where / "token"
        self.token.write_text(TOKEN + "\n")
        os.chmod(self.token, 0o600)
        self.state = self.where / "state"
        self.said: List[str] = []

    def tearDown(self):
        for server in (self.cloudflare.server, self.ca.server):
            server.shutdown()
            server.server_close()
        self.names.close()

    def settings(self, extra: str = "", names: str = NAME) -> config.Settings:
        return config.parse(
            f"[gateway]\nnames = {names}\n[acme]\ndirectory = {self.ca.base}/dir\nagree = yes\n"
            f"cloudflare = {self.token}\nstate = {self.state}\n{extra}", "t.ini", self.where,
            hostname="box-7")

    def run_once(self, *, force: bool = False, later: timedelta = timedelta(0),
                 settings: Optional[config.Settings] = None) -> int:
        def now():
            return datetime.now(timezone.utc) + later
        return run.Run(settings or self.settings(), api=self.cloudflare.api,
                       dns_port=self.names.port, dns_seconds=2.0, now=now,
                       say=self.said.append).run(force=force)

    def certificate_path(self, name: str = NAME) -> Path:
        return state.State(self.state).certificate(name).path

    def kept(self, name: str = NAME) -> der.Certificate:
        chain = (self.certificate_path(name) / f"{name}.pem").read_text()
        return der.certificate(der.pem_blocks(chain)[0][1])

    def test_a_certificate_got_kept_and_its_records_deleted(self):
        self.assertEqual(self.run_once(), 0)
        leaf = self.kept()
        self.assertEqual(leaf.names, (NAME,))
        (_kind, key), = der.pem_blocks((self.certificate_path() / f"{NAME}.key").read_text())
        self.assertEqual(der.private_key(key).public_bytes(), leaf.public)
        for name in (f"{NAME}.key", f"{NAME}.pem", f"{NAME}.json", "account.url-"
                     + hashlib.sha256(f"{self.ca.base}/dir".encode()).hexdigest()[:12]
                     + ".key", "cloudflare-ips.json"):
            with self.subTest(name=name):
                directory = (self.certificate_path() if name.startswith(NAME + ".")
                             else self.state)
                self.assertEqual(os.stat(directory / name).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.state).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.certificate_path()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.state / f"{NAME}.current").st_mode & 0o777, 0o600)
        made, = self.cloudflare.made
        self.assertEqual((made["type"], made["name"], made["comment"], made["ttl"]),
                         ("TXT", f"_acme-challenge.{NAME}", cloudflare.MARK, 60))
        self.assertTrue(made["content"].startswith('"') and made["content"].endswith('"'))
        self.assertEqual(self.cloudflare.records, {})
        meta = json.loads((self.certificate_path() / f"{NAME}.json").read_text())
        self.assertEqual(meta["names"], [NAME])
        self.assertEqual(meta["ari"]["id"], run.cert_id(leaf))
        self.assertEqual(self.ca.replaced, [None])
        self.assertIn(f"{NAME}: authorized", self.said)
        ranges = json.loads((self.state / "cloudflare-ips.json").read_text())
        self.assertEqual(ranges["ipv4"], ["198.51.100.0/24"])

    def test_nothing_is_done_until_its_due_then_it_replaces_the_one_there(self):
        self.run_once()
        first = self.kept()
        self.said.clear()
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.kept().der, first.der)
        self.assertTrue(self.said[-1].startswith(f"certificate for {NAME}: not due until "))
        self.assertEqual(self.run_once(force=True), 0)
        self.assertNotEqual(self.kept().der, first.der)
        self.assertEqual(self.ca.replaced, [None, run.cert_id(first)])
        self.assertEqual(len(self.ca.accounts), 1)

    def legacy_layout(self):
        """Turn this test's issued state into the old flat layout, retaining accounts."""
        kept = state.State(self.state)
        snapshot = kept.certificate(NAME)
        for suffix in ("key", "pem", "json"):
            kept.write(f"{NAME}.{suffix}", snapshot.read(f"{NAME}.{suffix}"))
        (self.state / f"{NAME}.current").unlink()

    def test_legacy_state_is_imported_without_reissuing_or_changing_the_account(self):
        self.run_once()
        self.legacy_layout()
        before = self.kept()
        ari = json.loads((self.state / f"{NAME}.json").read_text())["ari"]
        accounts = {path.name: path.read_bytes() for path in self.state.glob("account.*")}
        runner = run.Run(self.settings(), say=self.said.append)
        self.assertEqual(runner.status(), 0)
        self.assertFalse((self.state / f"{NAME}.current").exists())  # status is read-only
        self.assertEqual(self.run_once(), 0)
        self.assertNotEqual(self.certificate_path(), self.state)
        self.assertEqual(self.kept().der, before.der)
        self.assertEqual(len(self.ca.issued), 1)
        self.assertEqual(len(self.ca.accounts), 1)
        self.assertEqual({name: (self.state / name).read_bytes() for name in accounts}, accounts)
        self.assertEqual(json.loads((self.certificate_path() / f"{NAME}.json").read_text())
                         ["ari"], ari)

    def test_a_mismatched_legacy_pair_is_not_reported_healthy_and_is_replaced(self):
        self.run_once()
        self.legacy_layout()
        key = p256.PrivateKey.generate()
        state.State(self.state).write(f"{NAME}.key", der.pem("PRIVATE KEY", der.pkcs8(key))
                                     .encode("ascii"))
        runner = run.Run(self.settings(), say=self.said.append)
        self.assertEqual(runner._kept(), (None, None))
        self.assertEqual(runner.status(), 1)
        self.assertEqual(self.run_once(), 0)
        self.assertNotEqual(runner._kept(), (None, None))
        self.assertEqual(len(self.ca.issued), 2)

    def test_legacy_metadata_from_another_certificate_is_not_reported_healthy(self):
        self.run_once()
        self.legacy_layout()
        kept = state.State(self.state)
        meta = kept.read_json(f"{NAME}.json")
        meta["serial"] = "00"
        kept.write_json(f"{NAME}.json", meta)
        runner = run.Run(self.settings(), say=self.said.append)
        self.assertEqual(runner._kept(), (None, None))
        self.assertEqual(runner.status(), 1)

    def test_interrupted_forced_renewal_leaves_the_old_pair_and_metadata_usable(self):
        self.run_once()
        old_path, old_leaf = self.certificate_path(), self.kept()
        write = state.State.write
        def interrupted(store, name, data):
            if name == f"{NAME}.pem":
                raise OSError("interrupted before chain write")
            write(store, name, data)
        with mock.patch.object(state.State, "write", interrupted), self.assertRaises(OSError):
            self.run_once(force=True)
        self.assertEqual(self.certificate_path(), old_path)
        runner = run.Run(self.settings(), say=self.said.append)
        meta, leaf = runner._kept()
        self.assertEqual(leaf.der, old_leaf.der)
        self.assertIsNone(runner._due(meta, leaf, False))
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(len(self.ca.issued), 2)  # no third order to repair partial state
        self.assertEqual(self.cloudflare.records, {})

    def test_the_legacy_command_forwards_to_the_gateway_command(self):
        from pythia.interaction.node.acme.__main__ import main as legacy
        self.assertIs(legacy, main)
        done = subprocess.run([sys.executable, "-m", "pythia.interaction.node.acme",
                               "--config", "none", "--status"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn("pythia.interaction.node.gateway.acme", done.stderr)
        self.assertIn("has no [gateway] names and no [acme]", done.stdout)

    def test_a_third_of_its_lifetime_left(self):
        self.ca.lifetime = timedelta(days=3)
        self.run_once()
        first = self.kept()
        self.run_once(later=timedelta(days=1))
        self.assertEqual(self.kept().der, first.der)
        self.run_once(later=timedelta(days=2, hours=1))
        self.assertNotEqual(self.kept().der, first.der)

    def test_aris_window_once_its_asked_again(self):
        self.run_once()
        first = self.kept()
        now = datetime.now(timezone.utc)
        self.ca.window = (now - timedelta(hours=2), now - timedelta(hours=1))
        self.run_once(later=timedelta(hours=1))  # ARI said to ask again in 6 hours
        self.assertEqual(self.kept().der, first.der)
        self.run_once(later=timedelta(hours=7))
        self.assertNotEqual(self.kept().der, first.der)
        self.assertTrue(any("renewal window has opened" in line for line in self.said))

    def test_a_bad_nonce_is_tried_again_once(self):
        self.ca.bad_nonces = 1
        self.assertEqual(self.run_once(), 0)
        self.ca.bad_nonces = 2
        with self.assertRaises(client.Failure) as caught:
            self.run_once(force=True)
        self.assertIn("badNonce", str(caught.exception))

    def test_a_token_that_cant_edit_the_zone_fails_before_the_ca_hears_of_it(self):
        self.cloudflare.permissions = ["#zone:read", "#dns_records:read"]
        with self.assertRaises(client.Failure) as caught:
            self.run_once()
        self.assertEqual(str(caught.exception),
                         "the Cloudflare token can't edit DNS records in example.test")
        self.assertEqual((self.ca.accounts, self.cloudflare.made), ({}, []))

    def test_a_name_in_no_zone_of_the_tokens(self):
        with self.assertRaises(client.Failure) as caught:
            self.run_once(settings=self.settings(names="a.example.org"))
        self.assertEqual(str(caught.exception),
                         "no zone that the Cloudflare token can see holds a.example.org")

    def test_a_failed_challenge_leaves_no_record(self):
        real = self.cloudflare.texts
        self.ca.records = lambda name: []  # the CA sees no record
        with self.assertRaises(client.Failure) as caught:
            self.run_once()
        self.assertIn(f"the authorization for {NAME} is invalid: no TXT record of the "
                      f"challenge at {NAME}", str(caught.exception))
        self.assertEqual(self.cloudflare.records, {})
        self.assertEqual(len(self.cloudflare.deleted), 1)
        self.assertFalse((self.state / f"{NAME}.pem").exists())
        self.assertFalse((self.state / f"{NAME}.current").exists())
        self.ca.records = real
        self.assertEqual(self.run_once(), 0)

    def test_a_record_made_without_its_comment_is_deleted_at_once(self):
        self.cloudflare.comments = False
        with self.assertRaises(client.Failure) as caught:
            self.run_once()
        self.assertIn("isn't the one asked for (a TXT record, with its comment), so it was "
                      "deleted", str(caught.exception))
        self.assertEqual((self.cloudflare.records, self.cloudflare.deleted), ({}, ["r1"]))

    def test_a_record_that_a_stopped_run_left_is_deleted_by_the_next(self):
        with mock.patch.object(dns, "wait_for", side_effect=KeyboardInterrupt):
            with mock.patch.object(cloudflare.Cloudflare, "delete"):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_once()
        self.assertEqual(len(self.cloudflare.records), 1)
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.cloudflare.records, {})
        self.assertIn(f"_acme-challenge.{NAME}: a TXT record that a run left was deleted",
                      self.said)

    def test_no_account_without_agreeing(self):
        settings = config.parse(
            f"[gateway]\nnames = {NAME}\n[acme]\ndirectory = {self.ca.base}/dir\n"
            f"cloudflare = {self.token}\nstate = {self.state}\n", "t.ini", self.where,
            hostname="box-7")
        with self.assertRaises(client.Failure) as caught:
            self.run_once(settings=settings)
        self.assertIn("making one needs agree = yes in [acme]", str(caught.exception))
        self.assertEqual(self.cloudflare.made, [])

    def test_a_profile_that_the_ca_doesnt_have(self):
        with self.assertRaises(client.Failure) as caught:
            self.run_once(settings=self.settings("profile = shortlived\n"))
        self.assertIn("has no profile shortlived: it has classic, tlsserver",
                      str(caught.exception))

    def test_one_run_at_a_time(self):
        kept = state.State(self.state)
        with kept.locked():
            with self.assertRaises(client.Failure) as caught:
                self.run_once()
        self.assertIn("another run holds", str(caught.exception))

    def test_the_command_and_its_status(self):
        ini = self.where / "node.ini"
        ini.write_text(f"[gateway]\nnames = {NAME}\n[acme]\ndirectory = {self.ca.base}/dir\n"
                       f"agree = yes\ncloudflare = {self.token}\nstate = {self.state}\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config", str(ini), "--status"]), 1)
        self.assertIn(f"acme: no certificate for {NAME} in {self.state} yet", out.getvalue())
        self.run_once()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config", str(ini), "--status"]), 0)
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith(f"acme: certificate for {NAME}, from url-"))
        self.assertTrue(lines[1].startswith("acme: due from "))
        out = io.StringIO()
        ini.write_text("[acme]\nfoo = 1\n")
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config", str(ini)]), 2)
        self.assertIn("[acme] has no foo", out.getvalue())


if __name__ == "__main__":
    unittest.main()
