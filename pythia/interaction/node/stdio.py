"""The node server on its standard streams (``--stdio``): its pages as lines of JSON, for a
node server elsewhere that reaches this node by ssh (``--remote``), with no port and no
token, so that ssh's own login is the only way in.

The first line in says the protocol, ``PROTOCOL``, and the base path that the pages' links
start with, such as ``/TOKEN/n/NAME``, so that they lead back through the server that
asks: ``{"node": 1, "base": BASE}``. It's answered with ``{"node": 1, "host": HOSTNAME,
"roots": N}``, or with ``{"node": 1, "error": WHY}``, and the end. Each line after is a
request, ``{"id": ID, "method": METHOD, "target": TARGET, "host": HOST}``: the request
line's path, as http.server gives it, and the Host header, as the server that asks got
them; with a POST's ``origins``, ``marked``, ``type`` and ``body``, in base64, or null if
it was too long to read (``App.respond``). Each is answered with a line, in order:
``{"id": ID, "status": STATUS, "type": TYPE, "body": BODY, "location": LOCATION,
"headers": [[NAME, VALUE], ...], "csp": CSP}``, with an ``id`` of null for a line that
isn't a request. The end of the input is the end. What goes wrong goes to standard
error.

An asker may ask for more in its first line, which a node of before didn't know and
passed over: ``"concurrent": N``, from 1 to ``MAX_CONCURRENT``, lets the node answer up
to N requests at once, each as it's done, by its id, in any order, as the HTTP server
answers on its threads; and ``"said": true``, the line that the HTTP server starts with,
such as how many roots there are. The answer to the first line then holds
``"concurrent": N`` and ``"said": LINE``. ``"binary": true`` also negotiates raw
responses: the greeting echoes it, and each response has ``"raw": BASE64`` for bytes
or null for text. Clients must check that echo before relying on binary support.
Without negotiation a binary route returns 502, never an empty successful body.
A session's protocol is the same on a Unix socket (``unix.py``), each connection a
session of its own (``session``).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import socket
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import BinaryIO, Callable, NamedTuple, Optional, Sequence, Tuple

from .contexts import Roots
from .pages import Response
from .remote import PROTOCOL
from .server import MAX_TARGET, App, plain
from .store import MAX_BYTES, Store
from .styles import DEFAULT_STYLE, Styles

# A request's line at most: its target, and a POST's body in base64.
MAX_LINE = 2 * MAX_TARGET + 2 * MAX_BYTES
# A base: a path of a few segments, each of characters that need no quoting in a URL, but
# not dots alone, which a browser would take away.
BASE = re.compile(r"(?:/(?!\.+(?:/|\Z))[A-Za-z0-9_.~-]+){1,8}\Z")
MAX_BASE = 256
# The most requests that a node answers at once, for an asker that asks for that.
MAX_CONCURRENT = 8


def serve(roots: Roots, *, store: Optional[Store] = None, style: str = DEFAULT_STYLE,
          styles: Optional[Styles] = None, stdin: Optional[BinaryIO] = None,
          stdout: Optional[BinaryIO] = None, said: Optional[str] = None) -> int:
    """Answers requests from ``stdin`` on ``stdout`` until ``stdin`` ends: 0 then, or 1 if
    its first line isn't one that this node takes. ``said`` is the line that a first line
    may ask for."""
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    return session(roots, stdin, stdout, store=store, style=style, styles=styles, said=said)


def session(roots: Roots, reader: BinaryIO, writer: BinaryIO, *,
            store: Optional[Store] = None, style: str = DEFAULT_STYLE,
            styles: Optional[Styles] = None, remotes: Sequence[Sequence] = (),
            said: Optional[str] = None,
            opened: Optional[Callable[[App], None]] = None) -> int:
    """A session of protocol 1: requests from ``reader``, answered on ``writer``, each
    line whole, until ``reader`` ends, or ``writer`` does: 0 then, or 1 if the first line
    isn't one that this node takes. ``remotes`` are the session's remote nodes (Way's
    fields), as the HTTP server's are; ``said``, the line that a first line may ask
    for. ``opened`` registers the app with a listener that closes sessions on shutdown."""
    lock = threading.Lock()

    def send(value: dict) -> None:
        data = json.dumps(value).encode("ascii") + b"\n"
        with lock:
            writer.write(data)
            writer.flush()

    first = greeting(_line(reader))
    if first.base is None:
        send({"node": PROTOCOL, "error": first.why})
        print(f"node: {first.why}", file=sys.stderr)
        return 1
    app = App(roots, style=style, styles=styles, store=store, base=first.base, remotes=remotes)
    try:
        if opened is not None:
            opened(app)
        said_first = {"node": PROTOCOL, "host": socket.gethostname(),
                      "roots": len(roots.entries())}
        if first.concurrent > 1:
            said_first["concurrent"] = first.concurrent
        if first.said:
            said_first["said"] = said or ""
        if first.binary:
            said_first["binary"] = True
        send(said_first)
        if first.concurrent == 1:
            while True:
                line = _line(reader)
                if line is None:
                    return 0
                send(answer(app, line, binary=first.binary))
        # At most N at once; one more bounded line may wait for a slot.
        slots = threading.BoundedSemaphore(first.concurrent)

        def work(line: bytes) -> None:
            try:
                send(answer(app, line, binary=first.binary))
            except (OSError, ValueError):  # the asker went away
                pass
            finally:
                slots.release()

        with ThreadPoolExecutor(max_workers=first.concurrent,
                                thread_name_prefix="node session") as pool:
            while True:
                line = _line(reader)
                if line is None:
                    return 0
                slots.acquire()
                pool.submit(work, line)
    except (OSError, ValueError):  # the asker went away
        return 0
    finally:
        app.close()


def _line(stdin: BinaryIO) -> Optional[bytes]:
    """The next line, without its end; b"" in place of one longer than MAX_LINE, which is
    read to its end; or None at the end of the input."""
    line = stdin.readline(MAX_LINE + 1)
    if not line:
        return None
    if line.endswith(b"\n"):
        return line[:-1]
    if len(line) <= MAX_LINE:
        return line  # the last line, without an end
    while line and not line.endswith(b"\n"):
        line = stdin.readline(MAX_LINE + 1)
    return b""


def hello(line: Optional[bytes]) -> Tuple[Optional[str], Optional[str]]:
    """The base that a first line gives, and None; or None, and why it isn't one that this
    node takes."""
    try:
        first = json.loads(line or b"")
    except ValueError:
        first = None
    if not isinstance(first, dict) or "node" not in first:
        return None, "the first line isn't a node's: it says {\"node\": 1, \"base\": BASE}"
    if first["node"] != PROTOCOL:
        return None, (f"this node speaks protocol {PROTOCOL}, not "
                      f"{json.dumps(first['node'])[:20]}")
    base = first.get("base")
    if not isinstance(base, str) or len(base) > MAX_BASE or not BASE.match(base):
        return None, "the base isn't a path, such as /TOKEN/n/NAME"
    return base, None


class Greeting(NamedTuple):
    """What a first line says: its base, or None and why not; and what it asks for."""

    base: Optional[str]
    why: Optional[str] = None
    concurrent: int = 1
    said: bool = False
    binary: bool = False


def greeting(line: Optional[bytes]) -> Greeting:
    """A first line's base, as ``hello`` takes it, and what more it asks for."""
    base, why = hello(line)
    if base is None:
        return Greeting(None, why)
    first = json.loads(line or b"")
    concurrent = first.get("concurrent", 1)
    if type(concurrent) is not int or not 1 <= concurrent <= MAX_CONCURRENT:
        return Greeting(None, f"concurrent is a number from 1 to {MAX_CONCURRENT}")
    said = first.get("said", False)
    if not isinstance(said, bool):
        return Greeting(None, "said is true or false")
    binary = first.get("binary", False)
    if not isinstance(binary, bool):
        return Greeting(None, "binary is true or false")
    return Greeting(base, None, concurrent, said, binary)


def answer(app: App, line: bytes, *, binary: bool = False) -> dict:
    """The answer to a request's line."""
    try:
        request = json.loads(line)
    except ValueError:
        request = None
    rid = request.get("id") if isinstance(request, dict) else None
    if type(rid) is not int:
        return _answered(None, plain(400, "The line isn't a request: it's JSON, with an id."),
                         binary=binary)
    method, target, host = (request.get(name) for name in ("method", "target", "host"))
    origins = request.get("origins", [])
    content_type = request.get("type")
    if (not all(isinstance(value, str) for value in (method, target, host))
            or not isinstance(origins, list)
            or not all(isinstance(origin, str) for origin in origins)
            or not isinstance(request.get("marked", False), bool)
            or not isinstance(content_type, (str, type(None)))):
        return _answered(rid, plain(400, "The request's fields aren't what a request has."),
                         binary=binary)
    body = request.get("body")
    if body is not None:
        try:
            body = base64.b64decode(body, validate=True) if isinstance(body, str) else None
        except (ValueError, binascii.Error):
            body = None
        if body is None:
            return _answered(rid, plain(400, "The request's body isn't in base64."),
                             binary=binary)
    try:
        response = app.respond(method, target, [host], origins=origins,
                               marked=request.get("marked", False),
                               content_type=content_type, body=body)
    except Exception as exc:
        print("node: a page failed:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        response = plain(500, "The node server failed on this page: "
                         f"{type(exc).__name__}: {exc}")
    return _answered(rid, response, binary=binary)


def _answered(rid: Optional[int], response: Response, *, binary: bool = False) -> dict:
    if response.raw is not None and not binary:
        response = plain(502, "This page needs binary responses: ask for binary in the "
                         "first line, and check that the node supports it.")
    value = {"id": rid, "status": response.status, "type": response.content_type,
             "body": response.body, "location": response.location,
             "headers": [list(header) for header in response.headers], "csp": response.csp}
    if binary:
        value["raw"] = (None if response.raw is None
                        else base64.b64encode(response.raw).decode("ascii"))
    return value
