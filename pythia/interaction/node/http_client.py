"""Shared HTTP/1.1-over-TCP protocol helpers and pooled client for node & edge servers.

Used by both:
- the edge proxy (``edge.py``) forwarding browser traffic over loopback TCP to a node or
  console backend with ``Authorization: Bearer`` and ``X-Pythia-Base``; and
- HTTP remote node clients (``remote.py``) reaching machine-local node servers over TCP
  (local loopback, ``ssh -L``, ``ssh -R``, or ``https://``).
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import queue
import re
import secrets
import socket
import ssl
import stat
import threading
import time
from pathlib import Path
from typing import Iterable, List, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

PROTOCOL_NAME = "pythia-http/1"
BASE_HEADER = "X-Pythia-Base"
FORWARDED_PROTO_HEADER = "X-Forwarded-Proto"
FORWARDED_HOST_HEADER = "X-Forwarded-Host"

# Safe root-relative base path: 1..8 unquoted path segments, none solely dots.
BASE_RE = re.compile(r"(?:/(?!\.+(?:/|\Z))[A-Za-z0-9_.~-]+){1,8}\Z")
MAX_BASE = 256
# Token format: URL-safe single-line secret (at least 16 chars, at most 256).
TOKEN_RE = re.compile(r"[A-Za-z0-9._~-]{16,256}\Z")
TOKEN_BYTES = 32
MAX_TOKEN_FILE = 4096

# Default response body cap matching remote.MAX_ANSWER.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
DEFAULT_POOL_SIZE = 4
DEFAULT_TIMEOUT = 30.0
# Discard idle keep-alive sockets proactively before the server's 5 s idle timeout.
DEFAULT_IDLE_TTL = 4.0

_HEADER_BAD = re.compile(r"[\r\n\x00]")


class TokenError(ValueError):
    """A token file couldn't be read, created, or validated safely."""


class UpstreamError(Exception):
    """Base error for HTTP upstream calls."""


class UpstreamUnreachable(UpstreamError):
    """TCP connection or upstream socket failed."""


class UpstreamTimeout(UpstreamError):
    """Upstream did not respond within the timeout."""


class UpstreamProtocolError(UpstreamError):
    """Upstream returned malformed or oversized HTTP framing."""


class UpstreamTarget(NamedTuple):
    """Validated HTTP/HTTPS upstream endpoint (origin only, no path)."""

    scheme: str
    host: str
    port: int
    netloc: str
    is_loopback: bool

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.netloc}"


class UpstreamResponse(NamedTuple):
    """Bounded HTTP response from an upstream node or backend."""

    status: int
    headers: Tuple[Tuple[str, str], ...]
    body: bytes
    content_type: str
    location: Optional[str] = None
    csp: Optional[str] = None


def validate_base(base: Optional[str]) -> Optional[str]:
    """Return ``base`` if it is a safe root-relative path prefix (e.g. ``/TOKEN``), else None."""
    if not isinstance(base, str) or len(base) > MAX_BASE or not BASE_RE.match(base):
        return None
    return base


def is_loopback_host(host: str) -> bool:
    """Whether ``host`` (without brackets or port) names loopback."""
    text = host.strip().lower()
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def validate_upstream_url(url: str, *, allow_insecure_http: bool = False) -> UpstreamTarget:
    """Parse and validate an upstream origin URL (``http://host[:port]`` or ``https://...``).

    Plain ``http://`` is restricted to loopback hosts unless ``allow_insecure_http=True``.
    Raises ``ValueError`` if invalid or disallowed.
    """
    text = url.strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError("upstream URL must be a single non-empty URL without whitespace")
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"upstream URL {url!r} must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("upstream URL must not include userinfo; use token_file instead")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("upstream URL must be an origin only (scheme://host[:port])")
    host = parts.hostname
    if not host:
        raise ValueError(f"upstream URL {url!r} has no host")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"upstream URL {url!r} has an invalid port") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    if not 1 <= port <= 65535:
        raise ValueError(f"upstream URL {url!r} port must be 1 to 65535")
    loopback = is_loopback_host(host)
    if scheme == "http" and not loopback and not allow_insecure_http:
        raise ValueError(
            f"plain http:// upstream {url!r} is restricted to loopback hosts; use https:// "
            "or set allow_insecure_http"
        )
    host_fmt = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    netloc = host_fmt if port == default_port else f"{host_fmt}:{port}"
    return UpstreamTarget(scheme, host, port, netloc, loopback)


def read_token_file(path: Path, *, create: bool = False) -> str:
    """Read (or atomically create with mode 0600) a private single-line secret token file.

    Refuses non-regular files, world-accessible files (mode & 0o007), and group/world-writable
    files (mode & 0o022). Allows 0600/0400 (single account) and 0640/0440 (shared group).
    Raises ``TokenError`` on any permission, I/O, or format failure.
    """
    target = Path(path)
    if create and not os.path.lexists(target):
        parent = target.parent
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise TokenError(f"cannot create token directory {parent}: {exc}") from None
        token = secrets.token_urlsafe(TOKEN_BYTES)
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            pass  # Created concurrently; fall through and read/validate it.
        except OSError as exc:
            raise TokenError(f"cannot create token file {target}: {exc}") from None
        else:
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write((token + "\n").encode("ascii"))
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                try:
                    os.unlink(target)
                except OSError:
                    pass
                raise TokenError(f"cannot write token file {target}: {exc}") from None
            return token
    try:
        st = os.stat(target)
    except OSError as exc:
        raise TokenError(f"cannot read token file {target}: {exc}") from None
    if not stat.S_ISREG(st.st_mode):
        raise TokenError(f"token file {target} is not a regular file")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o007:
        raise TokenError(f"token file {target} is accessible by other users (mode {mode:04o}); "
                         "chmod 600")
    if mode & 0o022:
        raise TokenError(f"token file {target} is writable by group or others (mode {mode:04o}); "
                         "chmod 600")
    try:
        with open(target, "rb") as handle:
            raw = handle.read(MAX_TOKEN_FILE + 1)
    except OSError as exc:
        raise TokenError(f"cannot read token file {target}: {exc}") from None
    if len(raw) > MAX_TOKEN_FILE:
        raise TokenError(f"token file {target} is too large")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise TokenError(f"token file {target} must be ASCII text") from None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or not TOKEN_RE.match(lines[0]):
        raise TokenError(
            f"token file {target} must hold a single URL-safe token of 16 to 256 characters"
        )
    return lines[0]


def build_client_ssl_context(ca_file: Optional[str] = None) -> ssl.SSLContext:
    """Build a strict client TLS context (TLS 1.2+ with hostname verification)."""
    ctx = ssl.create_default_context(cafile=ca_file)
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _check_header_token(text: str, label: str) -> str:
    if _HEADER_BAD.search(text):
        raise UpstreamProtocolError(f"invalid control character in {label}")
    return text


def _content_type_base(value: Optional[str]) -> str:
    return (value or "application/octet-stream").split(";", 1)[0].strip().lower()


def _response_closes(response: http.client.HTTPResponse) -> bool:
    conn = (response.getheader("Connection") or "").lower()
    tokens = {part.strip() for part in conn.split(",") if part.strip()}
    if "close" in tokens:
        return True
    if response.version < 11 and "keep-alive" not in tokens:
        return True
    return bool(getattr(response, "will_close", False))


class HttpPool:
    """Thread-safe HTTP/1.1 keep-alive connection pool to one validated upstream target."""

    def __init__(self, target: UpstreamTarget, *, token: Optional[str] = None,
                 timeout: float = DEFAULT_TIMEOUT, pool_size: int = DEFAULT_POOL_SIZE,
                 idle_ttl: float = DEFAULT_IDLE_TTL, max_bytes: int = MAX_RESPONSE_BYTES,
                 ssl_context: Optional[ssl.SSLContext] = None) -> None:
        self.target = target
        self._token = token
        self.timeout = timeout
        self.pool_size = max(1, pool_size)
        self.idle_ttl = max(0.0, idle_ttl)
        self.max_bytes = max_bytes
        self._ssl_context = (ssl_context if ssl_context is not None else
                             (build_client_ssl_context() if target.scheme == "https" else None))
        self._idle: "queue.LifoQueue[Tuple[http.client.HTTPConnection, float]]" = (
            queue.LifoQueue(maxsize=self.pool_size)
        )
        self._lock = threading.Lock()
        self._closed = False

    def _open(self, timeout: float) -> http.client.HTTPConnection:
        if self.target.scheme == "https":
            return http.client.HTTPSConnection(
                self.target.host, self.target.port, timeout=timeout,
                context=self._ssl_context,
            )
        return http.client.HTTPConnection(self.target.host, self.target.port, timeout=timeout)

    def _checkout(self, timeout: float) -> Tuple[http.client.HTTPConnection, bool]:
        """Return ``(connection, reused)``."""
        with self._lock:
            if self._closed:
                raise UpstreamUnreachable("the upstream client is closed")
        now = time.monotonic()
        while True:
            try:
                conn, used_at = self._idle.get_nowait()
            except queue.Empty:
                return self._open(timeout), False
            if conn.sock is None or (now - used_at) > self.idle_ttl:
                self._close_conn(conn)
                continue
            conn.timeout = timeout
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    self._close_conn(conn)
                    continue
            return conn, True

    def _checkin(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            closed = self._closed
        if closed or conn.sock is None:
            self._close_conn(conn)
            return
        try:
            self._idle.put_nowait((conn, time.monotonic()))
        except queue.Full:
            self._close_conn(conn)

    @staticmethod
    def _close_conn(conn: http.client.HTTPConnection) -> None:
        try:
            conn.close()
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
        while True:
            try:
                conn, _ = self._idle.get_nowait()
            except queue.Empty:
                return
            self._close_conn(conn)

    def request(self, method: str, target: str, *,
                headers: Iterable[Tuple[str, str]] = (),
                body: Optional[bytes] = None,
                timeout: Optional[float] = None) -> UpstreamResponse:
        """Execute one HTTP/1.1 request against the upstream and return a bounded response."""
        _check_header_token(method, "method")
        _check_header_token(target, "target")
        clean_headers: List[Tuple[str, str]] = []
        has_accept_encoding = False
        for name, value in headers:
            _check_header_token(name, "header name")
            _check_header_token(value, "header value")
            low = name.lower()
            if low in ("host", "authorization", "connection", "content-length",
                       "transfer-encoding"):
                continue
            if low == "accept-encoding":
                has_accept_encoding = True
            clean_headers.append((name, value))
        req_timeout = self.timeout if timeout is None else timeout
        can_retry_stale = method in ("GET", "HEAD") or body is None
        attempt = 0
        while True:
            attempt += 1
            conn, reused = self._checkout(req_timeout)
            keep = False
            try:
                conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", self.target.netloc)
                conn.putheader("Connection", "keep-alive")
                if self._token is not None:
                    conn.putheader("Authorization", f"Bearer {self._token}")
                if not has_accept_encoding:
                    conn.putheader("Accept-Encoding", "identity")
                for name, value in clean_headers:
                    conn.putheader(name, value)
                if body is not None:
                    conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body)
                resp = conn.getresponse()
                if method == "HEAD":
                    raw_body = b""
                    resp.read()
                else:
                    raw_body = resp.read(self.max_bytes + 1)
                    if len(raw_body) > self.max_bytes:
                        raise UpstreamProtocolError(
                            f"upstream response exceeded {self.max_bytes:,} bytes"
                        )
                resp_headers = tuple(resp.getheaders())
                keep = not _response_closes(resp)
                return UpstreamResponse(
                    status=resp.status,
                    headers=resp_headers,
                    body=raw_body,
                    content_type=_content_type_base(resp.getheader("Content-Type")),
                    location=resp.getheader("Location"),
                    csp=resp.getheader("Content-Security-Policy"),
                )
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError) as exc:
                self._close_conn(conn)
                if reused and can_retry_stale and attempt == 1:
                    continue
                raise UpstreamUnreachable(str(exc) or type(exc).__name__) from None
            except (socket.timeout, TimeoutError):
                self._close_conn(conn)
                raise UpstreamTimeout(f"no response within {req_timeout:g} s") from None
            except http.client.HTTPException as exc:
                self._close_conn(conn)
                raise UpstreamProtocolError(str(exc) or type(exc).__name__) from None
            except OSError as exc:
                self._close_conn(conn)
                raise UpstreamUnreachable(str(exc) or type(exc).__name__) from None
            finally:
                if keep:
                    self._checkin(conn)
                else:
                    self._close_conn(conn)
