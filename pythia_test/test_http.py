"""RFC 8305 Happy Eyeballs TCP connects and HTTP handlers."""

from __future__ import annotations

import errno
import http.server
import selectors
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from pythia.interaction import _account_http, _http
from pythia.interaction._http import (
    create_connection,
    http_handlers,
    interleave_addresses,
)
from pythia.interaction._request_gate import (
    RequestGate,
    cancellable_urlopen,
    uncancellable,
)
from pythia.interaction.model import ModelCancelled


def _addr_info(family: int, host: str, port: int = 443):
    sockaddr = (host, port, 0, 0) if family == socket.AF_INET6 else (host, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


def _make_stalled_listener():
    """Return (listener, filler, addr) whose next connect hangs, or None if unsupported."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(0)
    filler = socket.create_connection(listener.getsockname())
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.15)
    try:
        probe.connect(listener.getsockname())
        probe.close()
        filler.close()
        listener.close()
        return None
    except TimeoutError:
        probe.close()
        return listener, filler, listener.getsockname()
    except OSError:
        probe.close()
        filler.close()
        listener.close()
        return None


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeSocket:
    """Deterministic fake socket driven by a fake selector and clock."""

    def __init__(self, family: int, kind: int, proto: int, *, rules, clock: _FakeClock, log: list) -> None:
        self.family = family
        self.kind = kind
        self.proto = proto
        self._rules = rules
        self._clock = clock
        self._log = log
        self.closed = False
        self.blocking = True
        self.timeout = None
        self.bound = None
        self.peer = None
        self.ready_at: float | None = None
        self.result_errno = 0

    def bind(self, address) -> None:
        if isinstance(address, tuple) and address and ":" in address[0] and self.family == socket.AF_INET:
            raise OSError(errno.EINVAL, "family mismatch")
        if isinstance(address, tuple) and address and "." in address[0] and self.family == socket.AF_INET6:
            raise OSError(errno.EINVAL, "family mismatch")
        self.bound = address

    def setblocking(self, flag: bool) -> None:
        self.blocking = flag

    def settimeout(self, timeout) -> None:
        self.timeout = timeout
        self.blocking = timeout != 0

    def gettimeout(self):
        return self.timeout

    def connect_ex(self, sockaddr) -> int:
        self.peer = sockaddr
        self._log.append((self._clock.now, self.family, sockaddr[0]))
        rule = self._rules[sockaddr[0]]
        mode = rule["mode"]
        if mode == "immediate_ok":
            return 0
        if mode == "immediate_err":
            return rule["errno"]
        if mode == "raise":
            raise rule["exc"]
        if mode == "async_ok":
            self.ready_at = self._clock.now + rule["delay"]
            self.result_errno = 0
            return errno.EINPROGRESS
        if mode == "async_err":
            self.ready_at = self._clock.now + rule["delay"]
            self.result_errno = rule["errno"]
            return errno.EINPROGRESS
        if mode == "hang":
            self.ready_at = None
            return errno.EINPROGRESS
        raise AssertionError(f"unknown mode {mode!r}")

    def getsockopt(self, level: int, optname: int) -> int:
        assert level == socket.SOL_SOCKET and optname == socket.SO_ERROR
        return self.result_errno

    def close(self) -> None:
        self.closed = True


class _FakeKey:
    def __init__(self, fileobj, data) -> None:
        self.fileobj = fileobj
        self.data = data


class _FakeSelector:
    """Deterministic selector paired with _FakeSocket and _FakeClock."""

    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self._registered: dict[_FakeSocket, _FakeKey] = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._registered.clear()
        return False

    def register(self, fileobj, events, data=None):
        key = _FakeKey(fileobj, data)
        self._registered[fileobj] = key
        return key

    def unregister(self, fileobj):
        return self._registered.pop(fileobj)

    def select(self, timeout=None):
        next_ready = None
        for sock in self._registered:
            if sock.ready_at is not None:
                if next_ready is None or sock.ready_at < next_ready:
                    next_ready = sock.ready_at
        if timeout is None:
            if next_ready is None:
                return []
            if next_ready > self._clock.now:
                self._clock.now = next_ready
        else:
            target = self._clock.now + max(0.0, timeout)
            if next_ready is not None and next_ready <= target:
                if next_ready > self._clock.now:
                    self._clock.now = next_ready
            else:
                self._clock.now = target
        ready = [
            (key, selectors.EVENT_WRITE)
            for sock, key in list(self._registered.items())
            if sock.ready_at is not None and sock.ready_at <= self._clock.now + 1e-9
        ]
        return ready


class InterleaveAddressesTests(unittest.TestCase):
    def test_interleaves_dual_stack_preserving_relative_order(self):
        v6 = [_addr_info(socket.AF_INET6, f"2001:db8::{i}") for i in range(3)]
        v4 = [_addr_info(socket.AF_INET, f"198.51.100.{i}") for i in range(2)]
        got = interleave_addresses(v6 + v4)
        self.assertEqual(got, [v6[0], v4[0], v6[1], v4[1], v6[2]])

    def test_moves_preferred_family_first(self):
        v6 = [_addr_info(socket.AF_INET6, f"2001:db8::{i}") for i in range(3)]
        v4 = [_addr_info(socket.AF_INET, f"198.51.100.{i}") for i in range(2)]
        got = interleave_addresses(v6 + v4, preferred_family=socket.AF_INET)
        self.assertEqual(got, [v4[0], v6[0], v4[1], v6[1], v6[2]])

    def test_single_family_and_empty_unchanged(self):
        v4 = [_addr_info(socket.AF_INET, f"198.51.100.{i}") for i in range(3)]
        self.assertEqual(interleave_addresses(v4), v4)
        self.assertEqual(interleave_addresses(v4, preferred_family=socket.AF_INET6), v4)
        self.assertEqual(interleave_addresses([]), [])


class HappyEyeballsDeterministicTests(unittest.TestCase):
    def setUp(self) -> None:
        _http._clear_preferred_family()
        self.addCleanup(_http._clear_preferred_family)

    def _run_fake(self, infos, rules, *, clock=None, **kwargs):
        clock = clock or _FakeClock()
        created: list[_FakeSocket] = []
        log: list[tuple[float, int, str]] = []

        def make_socket(family, kind, proto):
            sock = _FakeSocket(family, kind, proto, rules=rules, clock=clock, log=log)
            created.append(sock)
            return sock

        with (
            mock.patch.object(_http.socket, "getaddrinfo", return_value=infos),
            mock.patch.object(_http.socket, "socket", side_effect=make_socket),
            mock.patch.object(_http.selectors, "DefaultSelector", side_effect=lambda: _FakeSelector(clock)),
            mock.patch.object(_http.time, "monotonic", side_effect=clock),
        ):
            result = create_connection(("api.example.com", 443), **kwargs)
        return result, created, log, clock

    def test_broken_ipv6_falls_back_to_ipv4_after_delay_and_closes_losers(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET6, "2001:db8::2"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
            _addr_info(socket.AF_INET, "198.51.100.2"),
        ]
        rules = {
            "2001:db8::1": {"mode": "async_err", "delay": 3.0, "errno": errno.EHOSTUNREACH},
            "2001:db8::2": {"mode": "async_err", "delay": 3.0, "errno": errno.EHOSTUNREACH},
            "198.51.100.1": {"mode": "async_ok", "delay": 0.03},
            "198.51.100.2": {"mode": "async_ok", "delay": 0.03},
        }
        opened, closed = [], []
        winner, created, log, clock = self._run_fake(
            infos,
            rules,
            timeout=10.0,
            happy_eyeballs_delay=0.25,
            on_socket=opened.append,
            on_close=closed.append,
            use_family_cache=False,
        )
        self.assertEqual(winner.peer[0], "198.51.100.1")
        self.assertEqual(winner.gettimeout(), 10.0)
        self.assertFalse(winner.closed)
        self.assertAlmostEqual(clock.now - 1000.0, 0.28, places=4)
        # Started v6 first at t=0, then v4 at t=0.25; never touched second v6/v4.
        self.assertEqual([(round(t - 1000.0, 3), ip) for t, _fam, ip in log], [
            (0.0, "2001:db8::1"),
            (0.25, "198.51.100.1"),
        ])
        # Losing IPv6 socket was closed and unregistered via on_close.
        self.assertEqual(len(created), 2)
        self.assertTrue(created[0].closed)
        self.assertEqual(opened, created)
        self.assertEqual(closed, [created[0]])

    def test_working_ipv6_wins_without_opening_ipv4(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        rules = {
            "2001:db8::1": {"mode": "async_ok", "delay": 0.04},
            "198.51.100.1": {"mode": "async_ok", "delay": 0.02},
        }
        winner, created, log, clock = self._run_fake(
            infos, rules, timeout=5.0, happy_eyeballs_delay=0.25, use_family_cache=False,
        )
        self.assertEqual(winner.peer[0], "2001:db8::1")
        self.assertEqual(len(created), 1)
        self.assertEqual([ip for _t, _fam, ip in log], ["2001:db8::1"])
        self.assertAlmostEqual(clock.now - 1000.0, 0.04, places=4)

    def test_immediate_failure_moves_to_next_address_without_stagger_delay(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        rules = {
            "2001:db8::1": {"mode": "immediate_err", "errno": errno.ENETUNREACH},
            "198.51.100.1": {"mode": "async_ok", "delay": 0.02},
        }
        winner, created, log, clock = self._run_fake(
            infos, rules, timeout=5.0, happy_eyeballs_delay=2.0, use_family_cache=False,
        )
        self.assertEqual(winner.peer[0], "198.51.100.1")
        self.assertTrue(created[0].closed)
        self.assertEqual([(round(t - 1000.0, 3), ip) for t, _fam, ip in log], [
            (0.0, "2001:db8::1"),
            (0.0, "198.51.100.1"),
        ])
        self.assertAlmostEqual(clock.now - 1000.0, 0.02, places=4)

    def test_async_failure_when_no_other_pending_starts_next_immediately(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        rules = {
            "2001:db8::1": {"mode": "async_err", "delay": 0.02, "errno": errno.ECONNREFUSED},
            "198.51.100.1": {"mode": "async_ok", "delay": 0.03},
        }
        winner, _created, log, clock = self._run_fake(
            infos, rules, timeout=5.0, happy_eyeballs_delay=2.0, use_family_cache=False,
        )
        self.assertEqual(winner.peer[0], "198.51.100.1")
        self.assertAlmostEqual(clock.now - 1000.0, 0.05, places=4)
        self.assertEqual([ip for _t, _fam, ip in log], ["2001:db8::1", "198.51.100.1"])

    def test_timeout_closes_all_pending_sockets(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        rules = {
            "2001:db8::1": {"mode": "hang"},
            "198.51.100.1": {"mode": "hang"},
        }
        clock = _FakeClock()
        created: list[_FakeSocket] = []
        closed: list[_FakeSocket] = []

        def make_socket(family, kind, proto):
            sock = _FakeSocket(family, kind, proto, rules=rules, clock=clock, log=[])
            created.append(sock)
            return sock

        with (
            mock.patch.object(_http.socket, "getaddrinfo", return_value=infos),
            mock.patch.object(_http.socket, "socket", side_effect=make_socket),
            mock.patch.object(_http.selectors, "DefaultSelector", side_effect=lambda: _FakeSelector(clock)),
            mock.patch.object(_http.time, "monotonic", side_effect=clock),
        ):
            with self.assertRaises(TimeoutError):
                create_connection(
                    ("api.example.com", 443),
                    timeout=0.6,
                    happy_eyeballs_delay=0.25,
                    on_close=closed.append,
                    use_family_cache=False,
                )
        self.assertEqual(len(created), 2)
        self.assertTrue(all(sock.closed for sock in created))
        self.assertEqual(set(closed), set(created))

    def test_all_failed_raises_last_oserror(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        rules = {
            "2001:db8::1": {"mode": "immediate_err", "errno": errno.EHOSTUNREACH},
            "198.51.100.1": {"mode": "immediate_err", "errno": errno.ECONNREFUSED},
        }
        with self.assertRaises(OSError) as caught:
            self._run_fake(infos, rules, timeout=5.0, use_family_cache=False)
        self.assertEqual(caught.exception.errno, errno.ECONNREFUSED)

    def test_source_address_family_mismatch_falls_through(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        rules = {
            "2001:db8::1": {"mode": "immediate_ok"},
            "198.51.100.1": {"mode": "immediate_ok"},
        }
        winner, created, _log, _clock = self._run_fake(
            infos, rules, timeout=5.0, source_address=("198.51.100.9", 0), use_family_cache=False,
        )
        self.assertEqual(winner.peer[0], "198.51.100.1")
        self.assertEqual(winner.bound, ("198.51.100.9", 0))
        self.assertTrue(created[0].closed)

    def test_empty_getaddrinfo_and_invalid_arguments(self):
        with mock.patch.object(_http.socket, "getaddrinfo", return_value=[]):
            with self.assertRaises(OSError):
                create_connection(("empty.example.com", 443), timeout=1.0)
        with self.assertRaises(ValueError):
            create_connection(("api.example.com", 443), timeout=-1.0)
        with self.assertRaises(ValueError):
            create_connection(("api.example.com", 443), timeout=1.0, happy_eyeballs_delay=-0.1)

    def test_family_preference_cache_and_ttl_recovery(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        clock = _FakeClock(1000.0)
        broken_v6_rules = {
            "2001:db8::1": {"mode": "hang"},
            "198.51.100.1": {"mode": "async_ok", "delay": 0.02},
        }
        # First call: IPv6 hangs -> IPv4 wins after 0.25s and is cached.
        winner1, _c1, log1, _ = self._run_fake(
            infos, broken_v6_rules, clock=clock, timeout=5.0, happy_eyeballs_delay=0.25,
        )
        self.assertEqual(winner1.peer[0], "198.51.100.1")
        self.assertEqual([ip for _t, _f, ip in log1], ["2001:db8::1", "198.51.100.1"])

        # Second call within TTL: IPv4 tried first immediately, IPv6 never opened.
        t_before = clock.now
        winner2, _c2, log2, _ = self._run_fake(
            infos, broken_v6_rules, clock=clock, timeout=5.0, happy_eyeballs_delay=0.25,
        )
        self.assertEqual(winner2.peer[0], "198.51.100.1")
        self.assertEqual([ip for _t, _f, ip in log2], ["198.51.100.1"])
        self.assertAlmostEqual(clock.now - t_before, 0.02, places=4)

        # After TTL expires and IPv6 recovers, OS order (IPv6 first) wins again.
        clock.advance(_http._FAMILY_PREFERENCE_TTL_SECONDS + 1.0)
        working_v6_rules = {
            "2001:db8::1": {"mode": "async_ok", "delay": 0.02},
            "198.51.100.1": {"mode": "async_ok", "delay": 0.02},
        }
        winner3, _c3, log3, _ = self._run_fake(
            infos, working_v6_rules, clock=clock, timeout=5.0, happy_eyeballs_delay=0.25,
        )
        self.assertEqual(winner3.peer[0], "2001:db8::1")
        self.assertEqual([ip for _t, _f, ip in log3], ["2001:db8::1"])
        self.assertIsNone(_http._get_preferred_family(clock.now))

    def test_cached_preference_clears_when_os_first_family_wins_before_ttl(self):
        infos = [
            _addr_info(socket.AF_INET6, "2001:db8::1"),
            _addr_info(socket.AF_INET, "198.51.100.1"),
        ]
        clock = _FakeClock(1000.0)
        _http._record_preferred_family(socket.AF_INET, clock.now)
        rules = {
            "198.51.100.1": {"mode": "immediate_err", "errno": errno.ECONNREFUSED},
            "2001:db8::1": {"mode": "async_ok", "delay": 0.02},
        }
        winner, _created, log, _ = self._run_fake(
            infos, rules, clock=clock, timeout=5.0, happy_eyeballs_delay=0.25,
        )
        self.assertEqual(winner.peer[0], "2001:db8::1")
        self.assertEqual([ip for _t, _f, ip in log], ["198.51.100.1", "2001:db8::1"])
        self.assertIsNone(_http._get_preferred_family(clock.now))

    def test_loopback_never_populates_family_cache(self):
        infos = [
            _addr_info(socket.AF_INET6, "::1", 8080),
            _addr_info(socket.AF_INET, "127.0.0.1", 8080),
        ]
        clock = _FakeClock(1000.0)
        rules = {
            "::1": {"mode": "immediate_err", "errno": errno.ECONNREFUSED},
            "127.0.0.1": {"mode": "immediate_ok"},
        }
        winner, _created, _log, _ = self._run_fake(infos, rules, clock=clock, timeout=5.0)
        self.assertEqual(winner.peer[0], "127.0.0.1")
        self.assertIsNone(_http._get_preferred_family(clock.now))


class HappyEyeballsLiveLoopbackTests(unittest.TestCase):
    """Real loopback sockets verifying kernel connect_ex, SO_ERROR, handlers, and cancellation."""

    def setUp(self) -> None:
        _http._clear_preferred_family()
        self.addCleanup(_http._clear_preferred_family)

    def test_immediate_fallback_past_refused_port_to_live_listener(self):
        closed_port = _unused_loopback_port()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        self.addCleanup(listener.close)
        live_port = listener.getsockname()[1]

        infos = [
            _addr_info(socket.AF_INET, "127.0.0.1", closed_port),
            _addr_info(socket.AF_INET, "127.0.0.1", live_port),
        ]
        t0 = time.monotonic()
        with mock.patch.object(_http.socket, "getaddrinfo", return_value=infos):
            client = create_connection(("localhost", live_port), timeout=5.0, happy_eyeballs_delay=3.0)
        elapsed = time.monotonic() - t0
        self.addCleanup(client.close)
        server, _ = listener.accept()
        self.addCleanup(server.close)
        self.assertEqual(client.getpeername(), ("127.0.0.1", live_port))
        self.assertEqual(client.gettimeout(), 5.0)
        self.assertLess(elapsed, 1.0)

    def test_stalled_first_address_falls_back_to_live_second_listener(self):
        stalled = _make_stalled_listener()
        if stalled is None:
            self.skipTest("a connect to a full accept queue does not hang here")
        stalled_listener, filler, stalled_addr = stalled
        self.addCleanup(stalled_listener.close)
        self.addCleanup(filler.close)

        live_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        live_listener.bind(("127.0.0.1", 0))
        live_listener.listen(4)
        self.addCleanup(live_listener.close)
        live_addr = live_listener.getsockname()

        infos = [
            _addr_info(socket.AF_INET, stalled_addr[0], stalled_addr[1]),
            _addr_info(socket.AF_INET, live_addr[0], live_addr[1]),
        ]
        opened: list[socket.socket] = []
        closed: list[socket.socket] = []
        t0 = time.monotonic()
        with mock.patch.object(_http.socket, "getaddrinfo", return_value=infos):
            client = create_connection(
                ("dual.local", live_addr[1]),
                timeout=10.0,
                happy_eyeballs_delay=0.05,
                on_socket=opened.append,
                on_close=closed.append,
            )
        elapsed = time.monotonic() - t0
        self.addCleanup(client.close)
        server, _ = live_listener.accept()
        self.addCleanup(server.close)

        self.assertEqual(client.getpeername(), live_addr)
        self.assertEqual(client.gettimeout(), 10.0)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(opened), 2)
        self.assertEqual(len(closed), 1)
        self.assertNotIn(client, closed)

    def test_cancel_mid_stalled_race_closes_all_pending_sockets(self):
        stalled = _make_stalled_listener()
        if stalled is None:
            self.skipTest("a connect to a full accept queue does not hang here")
        stalled_listener, filler, stalled_addr = stalled
        self.addCleanup(stalled_listener.close)
        self.addCleanup(filler.close)

        infos = [
            _addr_info(socket.AF_INET, stalled_addr[0], stalled_addr[1]),
            _addr_info(socket.AF_INET, stalled_addr[0], stalled_addr[1]),
        ]
        gate = RequestGate(provider="test", label="Test")
        box: dict[str, object] = {}

        def worker():
            try:
                with gate.call():
                    with mock.patch.object(_http.socket, "getaddrinfo", return_value=infos):
                        cancellable_urlopen(
                            urllib.request.Request(f"http://127.0.0.1:{stalled_addr[1]}/"),
                            timeout=10,
                        )
            except BaseException as exc:
                box["error"] = exc
            finally:
                box["ended"] = time.monotonic()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.15)
        cancelled = time.monotonic()
        gate.retire()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(box["ended"] - cancelled, 1.0)
        self.assertIsInstance(box.get("error"), ModelCancelled)
        self.assertIsInstance(box["error"].__cause__, urllib.error.URLError)

    def test_default_account_opener_and_cancellable_urlopen_use_happy_eyeballs(self):
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                    return
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        closed_port = _unused_loopback_port()
        infos = [
            _addr_info(socket.AF_INET, "127.0.0.1", closed_port),
            _addr_info(socket.AF_INET, "127.0.0.1", port),
        ]

        # default_account_opener uses Happy Eyeballs AND still refuses redirects.
        opener = _account_http.default_account_opener()
        with mock.patch.object(_http.socket, "getaddrinfo", return_value=infos):
            with opener(urllib.request.Request(f"http://127.0.0.1:{port}/ok"), timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b'{"ok": true}')
            with self.assertRaises(urllib.error.HTTPError) as redirected:
                opener(urllib.request.Request(f"http://127.0.0.1:{port}/redirect"), timeout=5)
            self.assertEqual(redirected.exception.code, 302)
            redirected.exception.close()

        # cancellable_urlopen outside a call and inside uncancellable() uses Happy Eyeballs.
        with mock.patch.object(_http.socket, "getaddrinfo", return_value=infos):
            with uncancellable():
                with cancellable_urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/ok"), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b'{"ok": true}')

        # http_handlers exposes HTTP (and HTTPS when ssl is available).
        handlers = http_handlers()
        self.assertTrue(any(isinstance(h, urllib.request.HTTPHandler) for h in handlers))


if __name__ == "__main__":
    unittest.main()
