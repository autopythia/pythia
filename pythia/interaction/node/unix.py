"""The node server on a Unix socket (``--socket PATH``): protocol 1, as on its standard
streams (``stdio.py``), for a server on this machine that asks for its pages, such as
the node's gateway, which may run as an account of its own. The Rust prototype's
``pythia-node probe`` is a client too. Each connection is a session of its own, from its
first line, with the remote nodes that the settings name; and a connection is admitted
only by its peer's UID, as the kernel gives it (``SO_PEERCRED``): this account's, or one
that ``--allow-user`` names, as claude-relay's broker admits its client.

The socket's directory is made if it isn't there: 0700, or 0711 when another account is
admitted, which can then reach the socket without listing the directory. One that's
there must be this account's, and writable by no other. The socket is 0600, or 0666 when
another account is admitted, since its peer's UID is what admits it. A socket that a
node left behind is replaced; one that a node answers on is refused. Linux alone.
"""

from __future__ import annotations

import os
import socket
import stat
import struct
import threading
from pathlib import Path
from typing import Callable, Collection, Dict, Optional, Sequence, Tuple

from . import stdio
from .contexts import Roots
from .server import App
from .store import Store
from .styles import DEFAULT_STYLE, Styles

# The most sessions at once: pythia-node keeps one, and starts another as one ends.
MAX_SESSIONS = 4
# How often the listener looks for a stop between connections, in seconds.
POLL_SECONDS = 0.2


class Refused(Exception):
    """Why the node won't answer at a path; the message says why."""


def peer_uid(connection: socket.socket) -> int:
    """The UID of the process at the other end of ``connection``, as the kernel gives it."""
    data = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", data)
    return uid


def listen(path: Path, others: bool) -> socket.socket:
    """A listening socket at ``path``, its directory made or checked, as the module says;
    ``others``, whether another account is admitted. Raises Refused."""
    if not hasattr(socket, "SO_PEERCRED"):
        raise Refused("this system gives no peer's UID (SO_PEERCRED), which admits a peer")
    directory = path.parent
    if not directory.exists():
        try:
            directory.mkdir(mode=0o711 if others else 0o700)
        except OSError as exc:
            raise Refused(f"{directory} can't be made: {exc.strerror or exc}") from None
        os.chmod(directory, 0o711 if others else 0o700)  # whatever the umask took away
    status = os.stat(directory)
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() \
            or status.st_mode & 0o022:
        raise Refused(f"{directory} isn't a directory of this account's that no other can "
                      "write to")
    if others and status.st_mode & 0o001 == 0:
        raise Refused(f"{directory} can't be reached by another account: make it 0711")
    if os.path.lexists(path):
        found = os.lstat(path)
        if not stat.S_ISSOCK(found.st_mode) or found.st_uid != os.getuid():
            raise Refused(f"{path} is there, and it isn't a socket of this account's")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            try:
                probe.connect(str(path))
            except (ConnectionRefusedError, FileNotFoundError):
                os.unlink(path)  # a node that ended left it
            else:
                raise Refused(f"a node already answers at {path}")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        os.chmod(path, 0o666 if others else 0o600)
        listener.listen(MAX_SESSIONS)
    except OSError:
        listener.close()
        raise
    return listener


def serve(path: Path, roots: Roots, *, allowed: Collection[int] = (),
          store: Optional[Store] = None, style: str = DEFAULT_STYLE,
          styles: Optional[Styles] = None, remotes: Sequence[Sequence] = (),
          said: Optional[str] = None, say: Callable[[str], None] = print,
          ready: Optional[threading.Event] = None,
          stop: Optional[threading.Event] = None) -> int:
    """Answers sessions at ``path`` until it's stopped, for this account's UID and
    ``allowed``'s: by ``stop``, if it's given, or by Ctrl-C; ``ready`` is set once it
    listens. Raises Refused."""
    uids = {os.getuid(), *allowed}
    listener = listen(path, others=bool(uids - {os.getuid()}))
    status = path.stat()
    identity = status.st_dev, status.st_ino
    listener.settimeout(POLL_SECONDS)
    slots = threading.BoundedSemaphore(MAX_SESSIONS)
    sessions: Dict[socket.socket, threading.Thread] = {}
    apps: Dict[socket.socket, App] = {}
    lock = threading.Lock()
    stopping = threading.Event()

    def run(connection: socket.socket) -> None:
        def opened(app: App) -> None:
            with lock:
                apps[connection] = app
            # Covers an app created just after the shutdown took its snapshot.
            if stopping.is_set():
                app.close()

        try:
            with connection, connection.makefile("rb") as reader, \
                    connection.makefile("wb") as writer:
                stdio.session(roots, reader, writer, store=store, style=style,
                              styles=styles, remotes=remotes, said=said, opened=opened)
        except OSError:
            pass  # the asker went away
        finally:
            with lock:
                sessions.pop(connection, None)
                apps.pop(connection, None)
            slots.release()

    try:
        say(f"protocol 1 at {path}, for UID {', '.join(map(str, sorted(uids)))}")
        if ready is not None:
            ready.set()
        while stop is None or not stop.is_set():
            try:
                connection, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return 0
            connection.settimeout(None)
            try:
                admitted = peer_uid(connection) in uids
            except OSError:
                admitted = False
            if not admitted or not slots.acquire(blocking=False):
                connection.close()
                continue
            thread = threading.Thread(target=run, args=(connection,), daemon=True,
                                      name="node unix session")
            with lock:
                sessions[connection] = thread
            try:
                thread.start()
            except BaseException:
                with lock:
                    sessions.pop(connection, None)
                connection.close()
                slots.release()
                raise
        return 0
    finally:
        listener.close()
        stopping.set()
        try:
            with lock:
                active, opened_apps = list(sessions.items()), list(apps.values())
            # Wake blocked readers/writers first. Close remotes before joining a
            # concurrent session, which otherwise waits for their request timeouts.
            for connection, _thread in active:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            for app in opened_apps:
                app.close()
            for _connection, thread in active:
                thread.join()
        finally:
            _remove(path, identity)


def _remove(path: Path, identity: Tuple[int, int]) -> None:
    """Takes away this listener's socket, not a newer listener at the same path."""
    try:
        found = os.lstat(path)
        if (stat.S_ISSOCK(found.st_mode) and found.st_uid == os.getuid()
                and (found.st_dev, found.st_ino) == identity):
            os.unlink(path)
    except OSError:
        pass
