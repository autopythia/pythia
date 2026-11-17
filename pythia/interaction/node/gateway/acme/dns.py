"""TXT queries to a zone's own name servers, over UDP, and TCP for an answer that UDP cut
short: whether a challenge's record is there yet, before the CA is asked to look, since
the CA's validation of a name fails for good at a record that isn't there.

A name server is asked by its IPv4 addresses, as this node's IPv6 doesn't route.
"""

from __future__ import annotations

import secrets
import socket
import struct
import time
from typing import Dict, List, Sequence, Tuple

from .client import Failure

TXT = 16
IN = 1
PORT = 53
QUERY_SECONDS = 3.0
# How long the records may take to show at every name server, and how often they're asked.
WAIT_SECONDS = 120.0
INTERVAL_SECONDS = 2.0


def encode_name(name: str) -> bytes:
    labels = name.rstrip(".").split(".")
    if any(not label or len(label) > 63 for label in labels):
        raise ValueError(f"{name!r} isn't a domain name")
    return b"".join(bytes((len(label),)) + label.encode("ascii") for label in labels) + b"\0"


def question(ident: int, name: str, kind: int = TXT) -> bytes:
    """A query's packet: one question, without recursion, as an authority is asked."""
    return struct.pack(">HHHHHH", ident, 0, 1, 0, 0, 0) + encode_name(name) + \
        struct.pack(">HH", kind, IN)


def _name(data: bytes, at: int) -> Tuple[str, int]:
    """The name at ``at``, through compression's pointers, and where what follows it
    starts."""
    labels: List[str] = []
    end = -1
    for _ in range(128):  # a loop of pointers ends here
        if at >= len(data):
            raise ValueError("a name past the packet's end")
        size = data[at]
        if size & 0xC0 == 0xC0:
            if at + 1 >= len(data):
                raise ValueError("a pointer past the packet's end")
            if end < 0:
                end = at + 2
            at = ((size & 0x3F) << 8) | data[at + 1]
            continue
        if size == 0:
            return ".".join(labels), (end if end >= 0 else at + 1)
        if size > 63 or at + 1 + size > len(data):
            raise ValueError("a label past the packet's end, or of more than 63 bytes")
        labels.append(data[at + 1:at + 1 + size].decode("ascii", "replace"))
        at += 1 + size
    raise ValueError("a name of too many pointers")


def answers(data: bytes, ident: int, name: str) -> Tuple[int, bool, List[str]]:
    """A response's code, whether it was cut short, and the text of each TXT record of
    ``name`` that it answers with, its strings joined. Raises ValueError."""
    if len(data) < 12:
        raise ValueError("a packet shorter than its header")
    got, flags, questions, count = struct.unpack(">HHHH", data[:8])
    if got != ident or not flags & 0x8000:
        raise ValueError("a packet that doesn't answer the question")
    # A truncated packet need not contain whole questions or resource records.
    # Its matching header is enough to retry over TCP; never parse the cut body.
    if flags & 0x0200:
        return flags & 0xF, True, []
    at = 12
    for _ in range(questions):
        _skipped, at = _name(data, at)
        if at + 4 > len(data):
            raise ValueError("a question past the packet's end")
        at += 4
    texts = []
    for _ in range(count):
        owner, at = _name(data, at)
        if at + 10 > len(data):
            raise ValueError("a record's header past the packet's end")
        kind, klass, _ttl, size = struct.unpack(">HHIH", data[at:at + 10])
        at += 10
        if at + size > len(data):
            raise ValueError("a record's data past the packet's end")
        rdata = data[at:at + size]
        at += size
        if kind != TXT or klass != IN or owner.lower().rstrip(".") != name.lower().rstrip("."):
            continue
        strings, cursor = [], 0
        while cursor < len(rdata):
            length = rdata[cursor]
            if cursor + 1 + length > len(rdata):
                raise ValueError("a TXT string past its record's end")
            strings.append(rdata[cursor + 1:cursor + 1 + length])
            cursor += 1 + length
        texts.append(b"".join(strings).decode("ascii", "replace"))
    return flags & 0xF, bool(flags & 0x0200), texts


def query(server: str, name: str, port: int = PORT,
          seconds: float = QUERY_SECONDS) -> Tuple[int, List[str]]:
    """``server``'s answer to a TXT query for ``name``: its code and texts. Raises
    OSError, or ValueError for an answer that isn't one."""
    ident = secrets.randbits(16)
    packet = question(ident, name)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(seconds)
        sock.connect((server, port))
        sock.send(packet)
        deadline = time.monotonic() + seconds
        while True:
            sock.settimeout(max(0.01, deadline - time.monotonic()))
            data = sock.recv(4096)
            try:
                code, cut, texts = answers(data, ident, name)
                break
            except ValueError:
                if time.monotonic() >= deadline:
                    raise
    if not cut:
        return code, texts
    with socket.create_connection((server, port), timeout=seconds) as sock:
        sock.sendall(struct.pack(">H", len(packet)) + packet)
        size = struct.unpack(">H", _exactly(sock, 2))[0]
        code, _cut, texts = answers(_exactly(sock, size), ident, name)
        if _cut:
            raise ValueError("a truncated answer over TCP")
    return code, texts


def _exactly(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError("the connection ended inside an answer")
        data += chunk
    return data


def ipv4_addresses(host: str) -> List[str]:
    try:
        found = socket.getaddrinfo(host, PORT, socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return []
    return sorted({each[4][0] for each in found})


def wait_for(servers: Sequence[str], records: Dict[str, str], *, port: int = PORT,
             seconds: float = WAIT_SECONDS, interval: float = INTERVAL_SECONDS) -> float:
    """Waits until every name server in ``servers`` answers each of ``records``, a TXT
    record's name and its value, by one of its IPv4 addresses at least; how long that
    took. Raises Failure after ``seconds``."""
    started = time.monotonic()
    addresses = {server: ipv4_addresses(server) for server in servers}
    for server, found in addresses.items():
        if not found:
            raise Failure(f"the name server {server} has no IPv4 address")
    missing = {(server, name) for server in servers for name in records}
    while True:
        for server, name in sorted(missing):
            for address in addresses[server]:
                try:
                    _code, texts = query(address, name, port)
                except (OSError, ValueError):
                    continue
                if records[name] in texts:
                    missing.discard((server, name))
                    break
        waited = time.monotonic() - started
        if not missing:
            return waited
        if waited >= seconds:
            lacking = ", ".join(sorted({f"{name} at {server}" for server, name in missing}))
            raise Failure(f"after {seconds:g} s, the name servers don't all answer with the "
                          f"challenge's records: {lacking}")
        time.sleep(interval)
