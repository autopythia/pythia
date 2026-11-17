"""HTTPS out, for the CA and Cloudflare: one request a connection, by http.client and ssl,
the server's certificate checked against the system's roots, or ``[acme] ca_file``'s.

A host's IPv4 addresses are tried first, each for 5 s at most, then its IPv6 ones: on a
host whose IPv6 doesn't route, as this node's, a client that tries IPv6 first waits
seconds for each connection (Python's urllib, for one). ``http://`` is taken for
127.0.0.1 alone, for the tests' fakes.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
from typing import List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import urlsplit

# What the CA and Cloudflare are told this client is: its program alone, never this host.
AGENT = "pythia-node-acme/1"
CONNECT_SECONDS = 5.0
READ_SECONDS = 30.0
# The most of a response's body that's read: a chain, a directory, a page of records.
MAX_BODY = 1024 * 1024
LOOPBACK = "127.0.0.1"


class Failure(Exception):
    """What went wrong, as the run says it: a sentence, without the token or this host."""


class Response(NamedTuple):
    status: int
    headers: List[Tuple[str, str]]
    body: bytes

    def header(self, name: str) -> Optional[str]:
        """The last header named ``name``, in any case."""
        name = name.lower()
        found = [value for key, value in self.headers if key.lower() == name]
        return found[-1] if found else None

    def json(self) -> object:
        try:
            return json.loads(self.body.decode("utf-8"))
        except ValueError:
            raise Failure(f"an answer of status {self.status} that isn't JSON") from None


def connect(host: str, port: int, seconds: float = CONNECT_SECONDS) -> socket.socket:
    """A TCP connection to ``host``, by its IPv4 addresses first, each tried for
    ``seconds``."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise OSError(f"{host} can't be found: {exc.strerror or exc}") from None
    found.sort(key=lambda each: each[0] != socket.AF_INET)  # stable: IPv4's, then the rest
    last: Optional[OSError] = None
    for family, kind, protocol, _name, address in found:
        sock = socket.socket(family, kind, protocol)
        sock.settimeout(seconds)
        try:
            sock.connect(address)
            return sock
        except OSError as exc:
            last = exc
            sock.close()
    raise OSError(f"{host} can't be reached: {last.strerror or last if last else 'no address'}")


class _HTTPS(http.client.HTTPSConnection):
    def connect(self) -> None:
        sock = connect(self.host, self.port)
        sock.settimeout(self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _HTTP(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = connect(self.host, self.port)
        self.sock.settimeout(self.timeout)


class Client:
    """Requests, each on a connection of its own."""

    def __init__(self, ca_file: Optional[str] = None) -> None:
        self.context = ssl.create_default_context(cafile=ca_file)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2

    def request(self, method: str, url: str, body: Optional[bytes] = None,
                headers: Sequence[Tuple[str, str]] = ()) -> Response:
        """``method`` on ``url``, with ``body`` and ``headers``: its answer, whatever its
        status. Raises Failure when there's none."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme == "https":
            connection: http.client.HTTPConnection = _HTTPS(
                host, parts.port or 443, timeout=READ_SECONDS, context=self.context)
        elif parts.scheme == "http" and host == LOOPBACK:
            connection = _HTTP(host, parts.port or 80, timeout=READ_SECONDS)
        else:
            raise Failure(f"{url[:80]} isn't an https:// URL")
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        sent = {"User-Agent": AGENT, "Connection": "close", "Accept-Encoding": "identity"}
        sent.update(headers)
        try:
            connection.request(method, target, body=body, headers=sent)
            answer = connection.getresponse()
            data = answer.read(MAX_BODY + 1)
            if len(data) > MAX_BODY:
                raise Failure(f"{host} answered with more than {MAX_BODY:,} bytes")
            return Response(answer.status, list(answer.getheaders()), data)
        except (OSError, http.client.HTTPException) as exc:
            raise Failure(f"{host}: {exc}") from None
        finally:
            connection.close()
