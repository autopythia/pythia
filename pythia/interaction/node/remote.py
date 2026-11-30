"""The node server's remotes (each ``[remote NAME]`` of node.ini, ``config.py``, and
``--remote``): other nodes, each reached by a command that runs a node server there on
its standard streams (``stdio.py``), as ssh does, whose pages the local server answers
``/TOKEN/n/NAME/...`` with (``server.py``).

By default, ssh reaches a remote, logging in by a key or an agent alone
(``ssh_command``), and runs its node server there, with pythia where pythia's installer
links it, as the installer's own commands run pythia (``node_words``). ``--remote HOST``
reaches HOST so; ``--remote NAME=COMMAND`` by COMMAND, split into words as a shell
splits them, as node.ini's ``command`` does, for a node that's reached otherwise, or one
tried on this node. A remote's process starts at its first request, and again after it
ends, once in ``RETRY`` seconds at most, and it ends with the local server, as its input
does. A request that it doesn't answer in ``TIMEOUT`` seconds gets 504, and the process
ends, to start again; one while it can't be reached gets 502, which says why, by what it
said last on its standard error. The index asks every remote for its roots at once
(``listings``), and waits ``LISTING_WAIT`` seconds at most; a remote that's slow goes
on, unless a request has waited ``TIMEOUT`` seconds for it, as one of a connection that
stalled does.
"""

from __future__ import annotations

import base64
import collections
import itertools
import json
import math
import queue
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Deque, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

from .activity import GRAY, GREEN, ORANGE, RED, YELLOW
from .http_client import (BASE_HEADER, FORWARDED_HOST_HEADER, FORWARDED_PROTO_HEADER,
                          PROTOCOL_NAME, HttpPool, TokenError, UpstreamProtocolError,
                          UpstreamTimeout, UpstreamUnreachable, build_client_ssl_context,
                          read_token_file, validate_upstream_url)
from .pages import Response

# The protocol of a node on its standard streams, which its first line says.
PROTOCOL = 1
# What reaches a remote node by default: ssh, in batch mode, which logs in by a key or an
# agent alone, never by a password that it would wait for; and, there, its Python, with
# pythia where pythia's installer (install.py -e) links its checkout, from the home
# directory, where ssh starts; which runs the node server as the installer's commands
# run pythia, without the launch directory on sys.path, whose files could shadow imports.
SSH = ("ssh", "-o", "BatchMode=yes")
PYTHIA = ".pythia/lib/pythia-dev"
PYTHON = ("python3",)
RUN = ('import sys; sys.path[:] = [p for p in sys.path if p]; import runpy; '
       'runpy.run_module("pythia.interaction.node", run_name="__main__", alter_sys=True)')
# A node's name, which its pages' paths hold: as a host's, with no user and no port.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\Z")
TIMEOUT = 30.0
RETRY = 5.0
LISTING_WAIT = 5.0
# An answer's line at most: the longest of a log's pages, with room to spare.
MAX_ANSWER = 64 * 1024 * 1024
# The lines of its standard error that a remote's failure can say.
SAID = 20
# What a remote whose Python doesn't find pythia says, and what to do about it.
NO_PYTHIA = "No module named 'pythia'"
FIND_PYTHIA = ("there, Python doesn't find pythia: install it there with pythia's "
               "install.py -e, or say where it is, as pythia = DIR in the remote's section "
               "of node.ini, with python = COMMAND for another Python")
# A remote's root, as its view's index gives it, and what it's doing: each field's type;
# and the fields that a root may have too, as a node of a later version gives them.
ROOT = {"id": str, "title": str, "model": str, "turns": int, "lines": int, "size": str,
        "changed": str, "rank": int, "to": str}
ROOT_TOO = {"label": str, "tags": str, "keep": str}
DOING = {"id": str, "hue": str, "why": str}
AWAY = {"id": str, "text": str}
HUES = frozenset((GRAY, GREEN, YELLOW, ORANGE, RED))


class Way(NamedTuple):
    """A remote node, as the server reaches it: its name, the command that does, and how
    long a request waits for it (``Remote``), or an HTTP/HTTPS origin URL and token file
    (``HttpRemote``)."""

    name: str
    argv: Sequence[str] = ()
    timeout: float = TIMEOUT
    url: Optional[str] = None
    token_file: Optional[str] = None
    ca_file: Optional[str] = None
    allow_insecure_http: bool = False


def node_words(pythia: str = PYTHIA, python: Sequence[str] = PYTHON,
               registry: Optional[str] = None) -> List[str]:
    """The words of the command that runs a node server on a remote's standard streams,
    each quoted for the remote's shell, which ssh hands them to, joined: by ``python``,
    with ``pythia`` on PYTHONPATH, unless it's empty, and for ``registry``, if given."""
    words = ["env", "PYTHONPATH=" + shlex.quote(pythia)] if pythia else []
    words += [*map(shlex.quote, python), "-c", shlex.quote(RUN), "--stdio"]
    if registry is not None:
        words += ["--registry", shlex.quote(registry)]
    return words


def ssh_command(host: str, *, user: Optional[str] = None, port: Optional[int] = None,
                identity: Optional[str] = None, options: Sequence[str] = (),
                pythia: str = PYTHIA, python: Sequence[str] = PYTHON,
                registry: Optional[str] = None) -> List[str]:
    """The command that reaches a remote node at ``host`` by ssh, with ``-l user``, ``-p
    port``, ``-i identity`` and ``options``, as given, and runs its node server there
    (``node_words``)."""
    argv = list(SSH)
    if user is not None:
        argv += ["-l", user]
    if port is not None:
        argv += ["-p", str(port)]
    if identity is not None:
        argv += ["-i", identity]
    return [*argv, *options, host, *node_words(pythia, python, registry)]


def parse(text: str) -> Way:
    """A ``--remote``'s value, as the node's name and the command that reaches it.
    Raises ValueError, which says why it isn't one."""
    name, given, command = text.partition("=")
    if not NAME.match(name):
        raise ValueError(f"{name!r} isn't a node's name: letters, digits, '.', '_' and '-', "
                         "from a letter or a digit; for a host that isn't, give "
                         "NAME=COMMAND")
    if not given:
        return Way(name, ssh_command(name))
    argv = shlex.split(command)
    if not argv:
        raise ValueError(f"{name}'s command is empty")
    return Way(name, argv)


def _plain(status: int, text: str) -> Response:
    return Response(status, text + "\n", content_type="text/plain")


class Remote:
    """A remote node, named ``name``, reached by ``argv``, whose pages start with ``base``,
    which it's given."""

    def __init__(self, name: str, argv: Sequence[str], base: str, *,
                 timeout: float = TIMEOUT, retry: float = RETRY) -> None:
        self.name = name
        self.argv = list(argv)
        self.base = base
        self.timeout = timeout
        self.retry = retry
        # What it said first, its host's name and how many roots it has, once it has;
        # and why it can't be reached, if it can't.
        self.hello: Optional[dict] = None
        self.why: Optional[str] = None
        # Its lock, for what follows; and another, for its process's input, a line at a
        # time, which a reader never waits for, so that answers keep coming.
        self._lock = threading.Lock()
        self._writing = threading.Lock()
        self._process: Optional[subprocess.Popen] = None
        self._started = -math.inf
        self._closed = False
        self._ids = itertools.count(1)
        # The requests that wait for an answer, by id; and when each request that isn't
        # answered yet was sent, whether it's waited for or not.
        self._waiting: Dict[int, "queue.Queue[Response]"] = {}
        self._sent: Dict[int, float] = {}

    def request(self, method: str, target: str, host: str, *, origins: Sequence[str] = (),
                marked: bool = False, content_type: Optional[str] = None,
                body: Optional[bytes] = None, wait: Optional[float] = None) -> Response:
        """Its answer to a request, as App.respond takes one, or why there's none. With
        ``wait`` shorter than its timeout, it waits that long at most, and leaves the
        process running, unless a request has waited its timeout for it."""
        answer: "queue.Queue[Response]" = queue.Queue(maxsize=1)
        with self._lock:
            if self._closed:
                return self._unreachable("the server is stopping")
            if self._process is None:
                left = self._started + self.retry - time.monotonic()
                if left > 0:
                    return self._unreachable(f"{self.why}; it's tried again in "
                                             f"{math.ceil(left)} s")
                if not self._start():
                    return self._unreachable(self.why)
            process = self._process
            rid = next(self._ids)
            self._waiting[rid] = answer
            self._sent[rid] = time.monotonic()
        request = {"id": rid, "method": method, "target": target, "host": host}
        if method == "POST":
            request.update(origins=list(origins), marked=marked, type=content_type,
                           body=None if body is None else base64.b64encode(body).decode())
        with self._writing:
            try:
                process.stdin.write(json.dumps(request).encode("ascii") + b"\n")
                process.stdin.flush()
            except (OSError, ValueError):  # it ended, and its reader will say why
                pass
        waits = self.timeout if wait is None else min(wait, self.timeout)
        try:
            return answer.get(timeout=waits)
        except queue.Empty:
            with self._lock:
                self._waiting.pop(rid, None)
                oldest = min(self._sent.values(), default=math.inf) \
                    if self._process is process else math.inf
            if time.monotonic() - oldest >= self.timeout:
                self._end(process, f"it didn't answer in {self.timeout:g} s", stuck=True)
                return _plain(504, f"The remote node {self.name} didn't answer in "
                              f"{self.timeout:g} s; it's started again for the next request.")
            return _plain(504, f"The remote node {self.name} didn't answer in {waits:g} s.")

    def close(self) -> None:
        """Ends its process, if it runs, by the end of its input, else by a signal."""
        with self._lock:
            self._closed = True
            process = self._process
        if process is not None:
            self._end(process, "the server is stopping")

    def _unreachable(self, why: Optional[str]) -> Response:
        return _plain(502, f"The remote node {self.name} can't be reached: {why}.")

    def _start(self) -> bool:
        """Starts its process, with its lock held: whether it started."""
        self._started = time.monotonic()
        self.hello = None
        try:
            process = subprocess.Popen(self.argv, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
        except OSError as exc:
            self.why = f"its command couldn't start: {exc}"
            return False
        self._process = process
        self.why = None
        said: Deque[str] = collections.deque(maxlen=SAID)
        errors = threading.Thread(target=self._read_errors, args=(process, said), daemon=True,
                                  name=f"node remote {self.name} errors")
        errors.start()
        threading.Thread(target=self._read, args=(process, errors, said), daemon=True,
                         name=f"node remote {self.name}").start()
        try:
            process.stdin.write(json.dumps({"node": PROTOCOL, "base": self.base})
                                .encode("ascii") + b"\n")
            process.stdin.flush()
        except OSError:
            pass  # it ended, and its reader will say why
        return True

    def _read(self, process: subprocess.Popen, errors: threading.Thread,
              said: Deque[str]) -> None:
        """Hands each answer that the process gives to its request, until it ends."""
        why = None
        try:
            first = process.stdout.readline(MAX_ANSWER + 1)
            hello = _json(first)
            if not first:
                pass  # it ended, and what it said last says why
            elif not isinstance(hello, dict) or hello.get("node") != PROTOCOL:
                why = "it didn't answer as a node does"
            elif "error" in hello:
                why = f"it refused: {hello['error']}"
            else:
                with self._lock:
                    if self._process is process:
                        self.hello = hello
                while why is None:
                    line = process.stdout.readline(MAX_ANSWER + 1)
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        why = f"an answer was longer than {MAX_ANSWER:,} bytes"
                        break
                    value = _json(line)
                    rid = value.get("id") if isinstance(value, dict) else None
                    with self._lock:
                        if type(rid) is int and self._process is process:
                            self._sent.pop(rid, None)
                        waiting = self._waiting.pop(rid, None) if type(rid) is int else None
                    if waiting is not None:
                        waiting.put(_answer(self.name, value))
        except (OSError, ValueError):
            pass
        self._end(process, why, errors, said)
        process.stdout.close()

    @staticmethod
    def _read_errors(process: subprocess.Popen, said: Deque[str]) -> None:
        try:
            for line in process.stderr:
                text = line.decode("utf-8", "replace").strip()
                if text:
                    said.append(text)
        except (OSError, ValueError):
            pass
        process.stderr.close()

    def _end(self, process: subprocess.Popen, why: Optional[str],
             errors: Optional[threading.Thread] = None,
             said: Optional[Deque[str]] = None, stuck: bool = False) -> None:
        """Ends ``process``, if it's still the one that runs, for ``why``, else for what it
        said last, at once if it's ``stuck``; and answers the requests that wait for it."""
        with self._lock:
            if self._process is not process:
                return
            self._process = None
            self.why = why or "it ended"
            waiting, self._waiting, self._sent = self._waiting, {}, {}
        # The end of its input ends it; unless it's stuck, or a line waits to go in, as it
        # does to a process that reads no more, which a signal ends.
        if stuck:
            process.kill()
        if not self._writing.acquire(timeout=0.5):
            process.kill()
            self._writing.acquire()
        try:
            process.stdin.close()
        except OSError:
            pass
        finally:
            self._writing.release()
        try:
            status = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            status = process.wait()
        if errors is not None:
            errors.join(timeout=1)
        if why is None:
            # Its last word, as a clause of why: without the period that ends it, if any.
            last = said[-1].rstrip(". ") if said else ""
            why = f"it ended, with status {status}: {last or 'it said nothing'}"
            if NO_PYTHIA in last:
                why += f"; {FIND_PYTHIA}"
        self.why = why
        for answer in waiting.values():
            answer.put(self._unreachable(why))


_TEXT_TYPES = frozenset(("text/html", "text/plain", "application/json",
                         "text/javascript", "text/css"))
_FORWARD_RESPONSE_HEADERS = frozenset(("allow", "content-disposition"))


class HttpRemote:
    """A remote node reached by HTTP/1.1 over TCP (local loopback, ``ssh -L``, ``ssh -R``,
    or ``https://``), authenticated with ``Authorization: Bearer`` from ``token_file``."""

    def __init__(self, name: str, url: str, base: str, *,
                 token_file: Optional[str] = None, token: Optional[str] = None,
                 ca_file: Optional[str] = None, allow_insecure_http: bool = False,
                 timeout: float = TIMEOUT, retry: float = RETRY) -> None:
        self.name = name
        self.url = url
        self.base = base
        self.token_file = token_file
        self._explicit_token = token
        self.ca_file = ca_file
        self.allow_insecure_http = allow_insecure_http
        self.timeout = timeout
        self.retry = retry
        self.hello: Optional[dict] = None
        self.why: Optional[str] = None
        self._target = validate_upstream_url(url, allow_insecure_http=allow_insecure_http)
        self._ssl_context = (build_client_ssl_context(ca_file)
                             if self._target.scheme == "https" else None)
        self._lock = threading.Lock()
        self._pool: Optional[HttpPool] = None
        self._closed = False

    def _get_pool(self) -> HttpPool:
        with self._lock:
            if self._closed:
                raise UpstreamUnreachable("the server is stopping")
            if self._pool is not None:
                return self._pool
            if self._explicit_token is not None:
                token = self._explicit_token
            elif self.token_file is not None:
                token = read_token_file(Path(self.token_file))
            else:
                raise TokenError("no token_file configured for HTTP remote")
            pool = HttpPool(
                self._target, token=token, timeout=self.timeout,
                max_bytes=MAX_ANSWER, ssl_context=self._ssl_context,
            )
            self._pool = pool
            return pool

    def _reset_pool(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()

    def _unreachable(self, why: Optional[str]) -> Response:
        return _plain(502, f"The remote node {self.name} can't be reached: {why}.")

    def health(self, *, wait: Optional[float] = None) -> Optional[dict]:
        """Probe ``GET /v1/health`` on the remote node and cache the result in ``self.hello``."""
        waits = self.timeout if wait is None else min(wait, self.timeout)
        try:
            pool = self._get_pool()
            resp = pool.request("GET", "/v1/health", timeout=waits)
        except (TokenError, UpstreamUnreachable, UpstreamTimeout, UpstreamProtocolError) as exc:
            self.why = str(exc)
            return None
        if resp.status != 200:
            if resp.status == 401:
                self._reset_pool()
            self.why = f"health returned HTTP {resp.status}"
            return None
        data = _json(resp.body)
        if not isinstance(data, dict) or data.get("protocol") != PROTOCOL_NAME:
            self.why = "it didn't answer as a pythia-http/1 node"
            return None
        self.hello = data
        self.why = None
        return data

    def contexts(self, *, wait: Optional[float] = None) -> Optional[dict]:
        """Fetch base-path-free ``GET /v1/contexts`` JSON from the remote node."""
        waits = self.timeout if wait is None else min(wait, self.timeout)
        try:
            pool = self._get_pool()
            resp = pool.request("GET", "/v1/contexts", timeout=waits)
        except (TokenError, UpstreamUnreachable, UpstreamTimeout, UpstreamProtocolError) as exc:
            self.why = str(exc)
            return None
        if resp.status != 200:
            if resp.status == 401:
                self._reset_pool()
            self.why = f"contexts returned HTTP {resp.status}"
            return None
        data = _json(resp.body)
        if not isinstance(data, dict):
            self.why = "contexts returned non-object JSON"
            return None
        self.why = None
        return data

    def request(self, method: str, target: str, host: str, *, origins: Sequence[str] = (),
                marked: bool = False, content_type: Optional[str] = None,
                body: Optional[bytes] = None, wait: Optional[float] = None,
                base: Optional[str] = None, forwarded_proto: Optional[str] = None,
                forwarded_host: Optional[str] = None) -> Response:
        effective_base = self.base if base is None else base
        if target == effective_base or target.startswith(effective_base + "?"):
            return Response(308, location=f"{effective_base}/")
        if not target.startswith(effective_base + "/"):
            return _plain(404, "Not found.")
        upstream_target = target[len(effective_base):]
        headers: List[Tuple[str, str]] = [(BASE_HEADER, effective_base)]
        if method == "POST":
            for origin in origins:
                headers.append(("Origin", origin))
            if marked:
                headers.append(("X-Pythia-View", "1"))
            if content_type is not None:
                headers.append(("Content-Type", content_type))
            headers.append((FORWARDED_PROTO_HEADER, forwarded_proto or "http"))
            headers.append((FORWARDED_HOST_HEADER, forwarded_host or host))
        waits = self.timeout if wait is None else min(wait, self.timeout)
        try:
            pool = self._get_pool()
            resp = pool.request(method, upstream_target, headers=headers, body=body,
                                timeout=waits)
        except TokenError as exc:
            self.why = str(exc)
            return self._unreachable(str(exc))
        except UpstreamTimeout:
            return _plain(504, f"The remote node {self.name} didn't answer in {waits:g} s.")
        except (UpstreamUnreachable, UpstreamProtocolError) as exc:
            self.why = str(exc)
            return self._unreachable(str(exc))
        if resp.status == 401:
            self._reset_pool()
        kept_headers = [(k, v) for k, v in resp.headers
                        if k.lower() in _FORWARD_RESPONSE_HEADERS]
        disposition = next((v for k, v in kept_headers
                            if k.lower() == "content-disposition"), "")
        is_text = (resp.content_type in _TEXT_TYPES
                   and not disposition.lower().startswith("attachment"))
        if is_text:
            return Response(resp.status, resp.body.decode("utf-8", "replace"),
                            content_type=resp.content_type, location=resp.location,
                            headers=kept_headers, csp=resp.csp)
        return Response(resp.status, content_type=resp.content_type, location=resp.location,
                        headers=kept_headers, csp=resp.csp, raw=resp.body)


def make_remote(way: Way, base: str) -> Union[Remote, HttpRemote]:
    """Build either an ``HttpRemote`` (TCP HTTP/1.1) or legacy stdio ``Remote`` from ``way``."""
    if way.url is not None:
        return HttpRemote(
            way.name, way.url, base, token_file=way.token_file, ca_file=way.ca_file,
            allow_insecure_http=way.allow_insecure_http, timeout=way.timeout,
        )
    return Remote(way.name, way.argv, base, timeout=way.timeout)


class Listing(NamedTuple):
    """What a remote node's view's index says of its roots (``view.py``): its steps, or
    why it says nothing."""

    remote: Union[Remote, HttpRemote]
    steps: list
    why: Optional[str]
    base: Optional[str] = None

    @property
    def link_base(self) -> str:
        return self.remote.base if self.base is None else self.base

    def _facts(self, name: str, types: Dict[str, type],
               too: Optional[Dict[str, type]] = None) -> List[dict]:
        """The fields of each fact of relation ``name`` that has those of ``types``, and may
        have those of ``too``, each of its type."""
        kinds = {**(too or {}), **types}
        found = []
        for step in self.steps:
            if (isinstance(step, list) and len(step) == 3 and step[:2] == ["+", name]
                    and isinstance(step[2], dict) and types.keys() <= step[2].keys()
                    and step[2].keys() <= kinds.keys()
                    and all(type(step[2][field]) is kinds[field] for field in step[2])):
                found.append(step[2])
        return found

    def roots(self) -> List[dict]:
        """Its roots, as its index gives them, in its order, each once: the fields of each
        Context that's of their types, and links to a page of its own: its log in its view,
        at ``c/N`` past its base, or at ``lem/c/N`` on a node from before the view took
        the plain pages' place."""
        roots: Dict[str, dict] = {}
        logs = (f"{self.link_base}/c/", f"{self.link_base}/lem/c/")
        for fields in sorted(self._facts("Context", ROOT, ROOT_TOO),
                             key=lambda each: each["rank"]):
            if fields["to"].startswith(logs):
                roots.setdefault(fields["id"], fields)
        return list(roots.values())

    def doing(self) -> Dict[str, dict]:
        """What each of its roots is doing, by its id: the fields of its Activity."""
        return {fields["id"]: fields for fields in self._facts("Activity", DOING)
                if fields["hue"] in HUES}

    def away(self) -> Dict[str, dict]:
        """Whether the user of each of its roots is away, by its id: the fields of its
        Away, which a node of an earlier version doesn't give."""
        return {fields["id"]: fields for fields in self._facts("Away", AWAY)}


def listings(remotes: Sequence[Union[Remote, HttpRemote]], wait: float = LISTING_WAIT, *,
             base_for: Optional[Callable[[Union[Remote, HttpRemote]], str]] = None
             ) -> List[Listing]:
    """Each remote's listing, asked for at once, in their order."""
    found: List[Optional[Listing]] = [None] * len(remotes)

    def ask(at: int, remote: Union[Remote, HttpRemote]) -> None:
        link_base = (base_for(remote) if base_for is not None and isinstance(remote, HttpRemote)
                     else remote.base)
        try:
            if isinstance(remote, HttpRemote):
                if remote.hello is None:
                    remote.health(wait=wait)
                answer = remote.request("GET", f"{link_base}/lem/facts/", "127.0.0.1",
                                        wait=wait, base=link_base)
            else:
                answer = remote.request("GET", f"{remote.base}/lem/facts/", "127.0.0.1",
                                        wait=wait)
        except Exception as exc:  # a bug of its, which shouldn't take the index with it
            found[at] = Listing(remote, [], f"The remote node {remote.name} couldn't be asked: "
                                f"{type(exc).__name__}: {exc}", link_base)
            return
        steps = _json(answer.body.encode("utf-8", "replace")) if answer.status == 200 else None
        why = None if isinstance(steps, list) else (
            answer.body.strip() if answer.status != 200 else
            f"The remote node {remote.name} answered with what isn't an index.")
        found[at] = Listing(remote, steps if why is None else [], why, link_base)

    threads = [threading.Thread(target=ask, args=(at, remote), daemon=True)
               for at, remote in enumerate(remotes)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [listing for listing in found if listing is not None]


def _json(line: bytes) -> object:
    try:
        return json.loads(line) if line else None
    except ValueError:
        return None


def _answer(name: str, value: dict) -> Response:
    """An answer's line as a response; or, if it isn't one, a 502 that says so."""
    status, body, kind = value.get("status"), value.get("body"), value.get("type")
    location, headers, csp = value.get("location"), value.get("headers", []), value.get("csp")
    if (type(status) is not int or not 100 <= status <= 599 or not isinstance(body, str)
            or not isinstance(kind, str) or not isinstance(location, (str, type(None)))
            or not isinstance(csp, (str, type(None))) or not isinstance(headers, list)
            or not all(isinstance(header, list) and len(header) == 2
                       and all(isinstance(part, str) for part in header)
                       for header in headers)):
        return _plain(502, f"The remote node {name} answered with a line that isn't an "
                      "answer.")
    return Response(status, body, content_type=kind, location=location,
                    headers=[tuple(header) for header in headers], csp=csp)
