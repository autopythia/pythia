"""Shared HTTP identity and RFC 8305 Happy Eyeballs connections."""

from __future__ import annotations

import errno
import http.client
import ipaddress
import os
import selectors
import socket
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


# The default User-Agent. A model's requests send it unless the model's
# endpoint has its own (the model catalog's endpoint.user_agent, or
# --endpoint-user-agent), and the account requests always do. It names Pythia,
# with pyproject.toml's version, rather than urllib's default
# (Python-urllib/3.11): Cloudflare's browser-signature check refuses that one
# with error 1010 at some endpoints, such as Tinker's.
USER_AGENT = "pythia/0.1.0.dev0"

# RFC 8305 §5 recommended Connection Attempt Delay (250 ms).
DEFAULT_HAPPY_EYEBALLS_DELAY = 0.25
_FAMILY_PREFERENCE_TTL_SECONDS = 300.0
_CANCEL_POLL_INTERVAL_SECONDS = 0.05
_MAX_CONCURRENT_ATTEMPTS = 16
_IN_PROGRESS_ERRNOS = frozenset(
    code
    for name in ("EINPROGRESS", "EWOULDBLOCK", "WSAEWOULDBLOCK")
    if (code := getattr(errno, name, None)) is not None
)

_FAMILY_LOCK = threading.Lock()
_PREFERRED_FAMILY: Optional[int] = None
_PREFERRED_FAMILY_UNTIL: float = 0.0


def user_agent_for(endpoint) -> str:
    """The User-Agent of a model's requests: its EndpointSpec's, else USER_AGENT."""
    return endpoint.user_agent or USER_AGENT


def _get_preferred_family(now: float) -> Optional[int]:
    with _FAMILY_LOCK:
        if _PREFERRED_FAMILY is not None and now < _PREFERRED_FAMILY_UNTIL:
            return _PREFERRED_FAMILY
        return None


def _record_preferred_family(family: int, now: float) -> None:
    global _PREFERRED_FAMILY, _PREFERRED_FAMILY_UNTIL
    with _FAMILY_LOCK:
        _PREFERRED_FAMILY = family
        _PREFERRED_FAMILY_UNTIL = now + _FAMILY_PREFERENCE_TTL_SECONDS


def _clear_preferred_family() -> None:
    global _PREFERRED_FAMILY, _PREFERRED_FAMILY_UNTIL
    with _FAMILY_LOCK:
        _PREFERRED_FAMILY = None
        _PREFERRED_FAMILY_UNTIL = 0.0


def _is_loopback_address(sockaddr: Any) -> bool:
    if not isinstance(sockaddr, tuple) or not sockaddr:
        return False
    host = sockaddr[0]
    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def interleave_addresses(
    infos: Sequence[Tuple[Any, ...]],
    *,
    preferred_family: Optional[int] = None,
) -> List[Tuple[Any, ...]]:
    """Interleave ``getaddrinfo`` entries across address families (RFC 8305 §4).

    Preserves relative order within each family and the OS-reported family
    order, moving ``preferred_family`` first when present.
    """
    groups: Dict[int, List[Tuple[Any, ...]]] = {}
    for info in infos:
        groups.setdefault(info[0], []).append(info)
    if len(groups) <= 1:
        return list(infos)
    ordered_families = list(groups.keys())
    if preferred_family is not None and preferred_family in groups:
        ordered_families.remove(preferred_family)
        ordered_families.insert(0, preferred_family)
    lists = [groups[family] for family in ordered_families]
    max_len = max(len(items) for items in lists)
    return [
        items[index]
        for index in range(max_len)
        for items in lists
        if index < len(items)
    ]


def create_connection(
    address: Tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: Optional[Tuple[str, int]] = None,
    *,
    happy_eyeballs_delay: float = DEFAULT_HAPPY_EYEBALLS_DELAY,
    on_socket: Optional[Callable[[socket.socket], None]] = None,
    on_close: Optional[Callable[[socket.socket], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    use_family_cache: bool = True,
) -> socket.socket:
    """Drop-in ``socket.create_connection`` using RFC 8305 Happy Eyeballs.

    Interleaves address families and starts staggered non-blocking TCP connects
    using ``selectors`` (no extra threads) so broken or blackholed IPv6 falls
    back to IPv4 after ``happy_eyeballs_delay`` instead of stalling on every
    ``AAAA`` record.
    """
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        effective_timeout = socket.getdefaulttimeout()
    else:
        effective_timeout = timeout
    if effective_timeout is not None and effective_timeout < 0:
        raise ValueError("Timeout value out of range")
    if happy_eyeballs_delay < 0:
        raise ValueError("happy_eyeballs_delay must be non-negative")
    if is_cancelled is not None and is_cancelled():
        raise ConnectionAbortedError("Request cancelled")

    host, port = address
    raw_infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not raw_infos:
        raise OSError("getaddrinfo returns an empty list")
    if is_cancelled is not None and is_cancelled():
        raise ConnectionAbortedError("Request cancelled")

    has_multiple_families = len({info[0] for info in raw_infos}) > 1
    cached_preference = (
        _get_preferred_family(time.monotonic())
        if (use_family_cache and has_multiple_families)
        else None
    )
    infos = interleave_addresses(raw_infos, preferred_family=cached_preference)
    deadline = None if effective_timeout is None else (time.monotonic() + effective_timeout)

    pending: Dict[socket.socket, Tuple[int, Any]] = {}
    next_index = 0
    next_attempt_at: Optional[float] = None
    last_error: Optional[OSError] = None
    winner: Optional[socket.socket] = None
    winner_info: Optional[Tuple[int, Any]] = None

    with selectors.DefaultSelector() as selector:

        def _close_socket(sock: socket.socket) -> None:
            try:
                selector.unregister(sock)
            except (KeyError, ValueError):
                pass
            pending.pop(sock, None)
            try:
                sock.close()
            finally:
                if on_close is not None:
                    on_close(sock)

        def _start_next() -> Tuple[Optional[socket.socket], Optional[Tuple[int, Any]]]:
            nonlocal next_index, last_error
            while next_index < len(infos):
                if is_cancelled is not None and is_cancelled():
                    raise ConnectionAbortedError("Request cancelled")
                family, kind, proto, _canon, sockaddr = infos[next_index]
                next_index += 1
                sock: Optional[socket.socket] = None
                registered = False
                try:
                    sock = socket.socket(family, kind, proto)
                    if source_address:
                        sock.bind(source_address)
                    if on_socket is not None:
                        on_socket(sock)
                        registered = True
                    sock.setblocking(False)
                    err = sock.connect_ex(sockaddr)
                except OSError as exc:
                    last_error = exc
                    if sock is not None:
                        try:
                            sock.close()
                        finally:
                            if registered and on_close is not None:
                                on_close(sock)
                    if is_cancelled is not None and is_cancelled():
                        raise ConnectionAbortedError("Request cancelled") from exc
                    continue
                if err == 0:
                    return sock, (family, sockaddr)
                if err in _IN_PROGRESS_ERRNOS:
                    selector.register(sock, selectors.EVENT_WRITE, (family, sockaddr))
                    pending[sock] = (family, sockaddr)
                    return None, None
                last_error = OSError(err, os.strerror(err))
                try:
                    sock.close()
                finally:
                    if registered and on_close is not None:
                        on_close(sock)
            return None, None

        try:
            winner, winner_info = _start_next()
            if winner is None and pending and next_index < len(infos):
                next_attempt_at = time.monotonic() + happy_eyeballs_delay

            while winner is None and (pending or next_index < len(infos)):
                if is_cancelled is not None and is_cancelled():
                    raise ConnectionAbortedError("Request cancelled")
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    raise TimeoutError("timed out")
                if not pending:
                    winner, winner_info = _start_next()
                    if winner is not None:
                        break
                    if pending and next_index < len(infos):
                        next_attempt_at = time.monotonic() + happy_eyeballs_delay
                    continue
                can_start_more = (
                    next_index < len(infos)
                    and len(pending) < _MAX_CONCURRENT_ATTEMPTS
                )
                if can_start_more and (next_attempt_at is None or now >= next_attempt_at):
                    winner, winner_info = _start_next()
                    if winner is not None:
                        break
                    next_attempt_at = (
                        time.monotonic() + happy_eyeballs_delay
                        if next_index < len(infos)
                        else None
                    )
                    continue

                waits: List[float] = []
                if deadline is not None:
                    waits.append(max(0.0, deadline - now))
                if can_start_more and next_attempt_at is not None:
                    waits.append(max(0.0, next_attempt_at - now))
                if is_cancelled is not None:
                    waits.append(_CANCEL_POLL_INTERVAL_SECONDS)
                select_timeout = min(waits) if waits else None

                events = selector.select(select_timeout)
                if is_cancelled is not None and is_cancelled():
                    raise ConnectionAbortedError("Request cancelled")
                for key, _mask in events:
                    sock = key.fileobj
                    info = key.data
                    try:
                        so_error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    except OSError as exc:
                        last_error = exc
                        _close_socket(sock)
                        continue
                    if so_error == 0:
                        try:
                            selector.unregister(sock)
                        except (KeyError, ValueError):
                            pass
                        pending.pop(sock, None)
                        winner = sock
                        winner_info = info
                        break
                    last_error = OSError(so_error, os.strerror(so_error))
                    _close_socket(sock)
        finally:
            for sock in list(pending):
                _close_socket(sock)

    if winner is None:
        if last_error is not None:
            raise last_error
        raise OSError("getaddrinfo returns an empty list")

    try:
        winner.settimeout(effective_timeout)
        if is_cancelled is not None and is_cancelled():
            raise ConnectionAbortedError("Request cancelled")
    except BaseException:
        try:
            winner.close()
        finally:
            if on_close is not None:
                on_close(winner)
        raise

    if use_family_cache and has_multiple_families and winner_info is not None:
        winner_family, winner_sockaddr = winner_info
        if not _is_loopback_address(winner_sockaddr):
            os_first_family = raw_infos[0][0]
            if winner_family != os_first_family:
                if cached_preference != winner_family:
                    _record_preferred_family(winner_family, time.monotonic())
            elif cached_preference is not None:
                _clear_preferred_family()

    return winner


class _HTTPConnection(http.client.HTTPConnection):
    """An HTTP connection using Happy Eyeballs :func:`create_connection`."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = create_connection


class _HTTPHandler(urllib.request.HTTPHandler):
    def do_open(self, http_class, req, **http_conn_args):
        return super().do_open(_HTTPConnection, req, **http_conn_args)


if hasattr(http.client, "HTTPSConnection") and hasattr(urllib.request, "HTTPSHandler"):

    class _HTTPSConnection(http.client.HTTPSConnection):
        """An HTTPS connection using Happy Eyeballs :func:`create_connection`."""

        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._create_connection = create_connection

    class _HTTPSHandler(urllib.request.HTTPSHandler):
        def do_open(self, http_class, req, **http_conn_args):
            return super().do_open(_HTTPSConnection, req, **http_conn_args)

else:  # Python without ssl: plain HTTP only, as urllib's own opener
    _HTTPSHandler = None


def http_handlers(context=None) -> List[urllib.request.BaseHandler]:
    """Return ``urllib.request`` HTTP/HTTPS handlers backed by Happy Eyeballs."""
    handlers: List[urllib.request.BaseHandler] = [_HTTPHandler()]
    if _HTTPSHandler is not None:
        handlers.append(_HTTPSHandler(context=context))
    return handlers


__all__ = [
    "DEFAULT_HAPPY_EYEBALLS_DELAY",
    "USER_AGENT",
    "create_connection",
    "http_handlers",
    "interleave_addresses",
    "user_agent_for",
]
