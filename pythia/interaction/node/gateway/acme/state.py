"""What the node's certificate keeps, in ``[acme] state``, ``~/.pythia/node/acme/`` by
default: a directory that only you can read (0700), each file 0600, each written whole,
through a temporary file that then takes its place, so that a crash leaves the old file or
the new; and ``.lock``, which a run holds, so that two don't overlap.

- ``account.LABEL.key`` and ``account.LABEL.json``: the account at a CA's directory, its
  key (P-256, PKCS#8, PEM) and what's known of it (its directory, URL, terms, contact and
  when it was made); LABEL is the directory's name in the settings, such as
  ``letsencrypt-staging``, or ``url-`` and a hash of its URL.
- ``NAME.current``: an atomic JSON pointer to a private generation directory containing
  ``NAME.key``, ``NAME.pem`` and ``NAME.json``: the key, chain and metadata. Readers call
  ``certificate(NAME)`` once and use that snapshot for all three files. Renewal builds
  and syncs the entire generation before publishing the pointer. ARI-only metadata
  updates replace the snapshot's JSON without changing its key or chain.
- Older flat ``NAME.key``, ``NAME.pem`` and ``NAME.json`` are read when no pointer exists.
  A normal run imports a valid pair without reissuing it; --status changes nothing.
  Old and unpublished generations are retained, so pinned readers survive renewal and
  an interrupted publication never deletes a possibly published generation.
- ``cloudflare-ips.json``: Cloudflare's address ranges, for the HTTPS listener's peers.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Iterator, Optional

from ..config import DIRECTORIES
from .client import Failure

LOCK = ".lock"
MAX_FILE = 1024 * 1024


def label(directory: str) -> str:
    """A directory's label, in the state's names: its name in the settings, or a hash."""
    for name, url in DIRECTORIES.items():
        if url == directory:
            return name
    return "url-" + hashlib.sha256(directory.encode("utf-8")).hexdigest()[:12]


class State:
    def __init__(self, path) -> None:
        self.path = Path(path)

    def ensure(self) -> None:
        """Makes the directory, 0700, or narrows it to that; refuses one of another user."""
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        status = os.stat(self.path)
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
            raise Failure(f"{self.path} isn't a directory of yours")
        if status.st_mode & 0o077:
            os.chmod(self.path, 0o700)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """The state's lock, held for a run; Failure if another run holds it."""
        self.ensure()
        handle = os.open(self.path / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure(f"another run holds {self.path / LOCK}") from None
            yield
        finally:
            os.close(handle)

    def read(self, name: str) -> Optional[bytes]:
        try:
            with open(self.path / name, "rb") as file:
                data = file.read(MAX_FILE + 1)
        except FileNotFoundError:
            return None
        if len(data) > MAX_FILE:
            raise Failure(f"{self.path / name} is longer than {MAX_FILE:,} bytes")
        return data

    def read_json(self, name: str) -> Optional[dict]:
        data = self.read(name)
        if data is None:
            return None
        try:
            value = json.loads(data.decode("utf-8"))
        except ValueError:
            raise Failure(f"{self.path / name} isn't JSON") from None
        if not isinstance(value, dict):
            raise Failure(f"{self.path / name} isn't a JSON object")
        return value

    def certificate(self, name: str) -> "State":
        """Pin a certificate generation, or the legacy flat layout if not yet migrated.

        A listener must resolve this once, not once per file: a renewal may publish a
        new pointer between its reads. The state directory is private to the keeper;
        this is not a deployment API for the public listener's account.
        """
        current = self.read_json(f"{name}.current")
        if current is None:
            return self
        generation = current.get("generation")
        if (not isinstance(generation, str) or not generation.startswith(f".{name}-")
                or Path(generation).name != generation):
            raise Failure(f"{self.path / (name + '.current')} isn't a certificate pointer")
        path = self.path / generation
        try:
            status = path.lstat()
        except OSError as exc:
            raise Failure(f"the certificate generation can't be read: {exc.strerror}") from None
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
            raise Failure(f"{path} isn't a certificate directory of yours")
        return State(path)

    def publish_certificate(self, name: str, key: bytes, chain: bytes, meta: dict) -> "State":
        """Publish a complete generation, with the run's lock held by the caller.

        On failure, an unpublished directory may remain, but no partial certificate
        becomes current. Keep it even on an exception from publishing the pointer:
        replacement may have succeeded just before an interrupt was delivered.
        """
        self.ensure()
        snapshot = State(tempfile.mkdtemp(prefix=f".{name}-", dir=self.path))
        snapshot.write(f"{name}.key", key)
        snapshot.write(f"{name}.pem", chain)
        snapshot.write_json(f"{name}.json", meta)
        self.write_json(f"{name}.current", {"generation": snapshot.path.name})
        return snapshot

    def write(self, name: str, data: bytes) -> None:
        """Replaces file ``name`` with ``data``, 0600, through a temporary file."""
        self.ensure()
        handle, temporary = tempfile.mkstemp(prefix=f".{name}.", dir=self.path)  # 0600
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path / name)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        with contextlib.suppress(OSError):
            directory = os.open(self.path, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def write_json(self, name: str, value: dict) -> None:
        self.write(name, (json.dumps(value, indent=1, sort_keys=True) + "\n").encode("utf-8"))
