#!/usr/bin/env python3
"""hfget: download files from a Hugging Face Hub model, dataset or Space repository.

Standard library only (Python 3.8 or newer): no huggingface_hub, Git, Git LFS or Xet client.

    python3 -m pythia.tools.hfget OWNER/MODEL --file config.json --out ./model
    python3 -m pythia.tools.hfget OWNER/DATASET --repo-type dataset --include 'data/*.parquet' --dry-run
    python3 -m pythia.tools.hfget https://huggingface.co/datasets/OWNER/DATASET --out ./data

How a download works:

1. The revision (default main) is resolved once to a commit, and every later request names that
   commit, so a branch that moves during the download cannot mix files from two commits.
2. The file list, with each file's size and hash, comes from the Hub's tree API (its paths-info
   API for --file), filtered by --include / --exclude.
3. Each file is streamed into OUT/.hfget/incomplete/ and, after an interruption, resumed with a
   Range request: bytes are appended only to a 206 response that starts where the partial file
   ends, and a 200 response restarts the file. The result is checked against the listed size and
   hash (SHA-256 for LFS/Xet files, the git blob SHA-1 for the others) before it is moved into
   place. OUT/.hfget/manifest.jsonl records verified files, so a repeated run skips them.
4. The token (--token-file or HF_TOKEN) is sent to the Hub's own origin only, never to the
   storage hosts that large files redirect to, and signed storage URLs are never printed.

Large files are fetched over plain HTTPS through the Hub's redirects; there is no Xet chunk
deduplication, so they download at ordinary HTTP speed.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import fnmatch
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import random
import re
import socket
import ssl
import stat
import string
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl
except ImportError:  # Windows: no lock against a second hfget writing into the same directory
    fcntl = None

__version__ = "0.1.0"

DEFAULT_ENDPOINT = "https://huggingface.co"
REPO_TYPES = ("model", "dataset", "space")
URL_PREFIXES = {"model": "", "dataset": "datasets/", "space": "spaces/"}
STATE_DIR = ".hfget"
CHUNK_SIZE = 1 << 20
MAX_REDIRECTS = 10
PATHS_INFO_BATCH = 100
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRY_BASE_DELAY = 1.0  # seconds, doubled per retry, with jitter
RETRY_MAX_DELAY = 60.0
RETRY_AFTER_MAX = 300.0
PROGRESS_INTERVAL = 15.0
CONNECT_STAGGER = 0.25  # seconds before racing the next address (RFC 8305 "Happy Eyeballs")
NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")


class HfgetError(Exception):
    """An error reported to the user in one line, without a traceback."""


class TransientError(HfgetError):
    """A network failure worth retrying: a dropped connection, a timeout, a short read."""


class IntegrityError(HfgetError):
    """Bytes that do not match the size or hash the Hub lists for the file."""


class Cancelled(HfgetError):
    """The run was interrupted."""


class HTTPStatusError(HfgetError):
    def __init__(self, status, url, detail="", retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"HTTP {status} from {url}" + (f": {detail}" if detail else ""))


def redact(url):
    """The URL without its query and fragment: signed storage URLs carry credentials there."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def origin(url):
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    return parts.scheme.lower(), (parts.hostname or "").lower(), port or {"http": 80, "https": 443}.get(parts.scheme)


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def human(size):
    size = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def next_link(header):
    """The rel="next" target of a Link header (the Hub paginates like GitHub), or None."""
    for match in re.finditer(r"<([^>]*)>([^<]*)", header or ""):
        rel = re.search(r';\s*rel\s*=\s*"?([^";,]*)"?', match.group(2))
        if rel and "next" in rel.group(1).split():
            return match.group(1)
    return None


def _retry_after_seconds(value):
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    return None if when is None else max(0.0, when.timestamp() - time.time())


def _error_detail(err):
    """The Hub's reason for an error status: X-Error-Code/-Message headers, or the JSON body's 'error'."""
    code = err.headers.get("X-Error-Code")
    message = err.headers.get("X-Error-Message")
    if not message:
        try:
            body = err.read(4096) or b""
        except (OSError, http.client.HTTPException):
            body = b""
        try:
            message = json.loads(body).get("error")
        except (ValueError, AttributeError):
            text = body.decode("utf-8", "replace").strip()
            message = text.splitlines()[0][:200] if text else ""
    return ", ".join(str(part) for part in (code, message) if part)


def _sha1():
    try:
        return hashlib.sha1(usedforsecurity=False)
    except TypeError:  # Python 3.8
        return hashlib.sha1()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand every redirect back to Hub.open, which decides where it may go and with which headers."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _interleave(infos):
    """Addresses alternating between families, first family first (RFC 8305, section 4)."""
    families = {}
    for info in infos:
        families.setdefault(info[0], []).append(info)
    lists = list(families.values())
    return [lst[i] for i in range(max(map(len, lists))) for lst in lists if i < len(lst)]


def connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """socket.create_connection, but racing the host's addresses 0.25 s apart instead of trying them
    one by one, so a host whose IPv6 has no route connects over IPv4 at once rather than after
    every IPv6 address has timed out."""
    host, port = address[0], address[1]
    infos = _interleave(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
    if len(infos) <= 1:
        return socket.create_connection(address, timeout, source_address)
    results = queue.Queue()

    def attempt(info):
        family, kind, proto, _, sockaddr = info
        sock = socket.socket(family, kind, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
        except OSError as err:
            sock.close()
            results.put((None, err))
        else:
            results.put((sock, None))

    started = pending = 0
    errors = []
    while True:
        if started < len(infos):
            threading.Thread(target=attempt, args=(infos[started],), daemon=True).start()
            started += 1
            pending += 1
        try:
            sock, err = results.get(timeout=CONNECT_STAGGER if started < len(infos) else None)
        except queue.Empty:
            continue
        pending -= 1
        if sock is not None:
            break
        errors.append(err)
        if not pending and started == len(infos):
            raise errors[0]

    def close_late_winners(count):
        for _ in range(count):
            late, _err = results.get()
            if late is not None:
                late.close()

    if pending:
        threading.Thread(target=close_late_winners, args=(pending,), daemon=True).start()
    return sock


class _HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect


class _HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        kwargs = {"context": self._context}
        if hasattr(self, "_check_hostname"):  # Python < 3.12
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(_HTTPSConnection, req, **kwargs)


class Hub:
    """HTTP access to one Hub endpoint: manual redirects, retries, and the token for its origin only."""

    def __init__(self, endpoint=DEFAULT_ENDPOINT, token=None, timeout=60.0, retries=5, log=None, stop=None):
        self.endpoint = endpoint.rstrip("/")
        self.origin = origin(self.endpoint)
        if self.origin[0] not in ("http", "https") or not self.origin[1]:
            raise HfgetError(f"bad endpoint {endpoint!r}: expected an http(s) URL")
        if token and self.origin[0] != "https" and not is_loopback(self.origin[1]):
            raise HfgetError(f"refusing to send the token to {self.endpoint} over plain http")
        self.token = token
        self.timeout = timeout
        self.retries = retries
        self.log = log or (lambda message: None)
        self.stop = stop or threading.Event()
        self.user_agent = f"hfget/{__version__} (Python {sys.version_info[0]}.{sys.version_info[1]}; urllib)"
        self._opener = urllib.request.build_opener(_NoRedirect(), _HTTPHandler(), _HTTPSHandler())

    def headers_for(self, url, extra=None):
        headers = {"User-Agent": self.user_agent}
        headers.update(extra or {})
        if self.token and origin(url) == self.origin:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def open(self, url, method="GET", headers=None, data=None):
        """One request, following redirects by hand.

        Returns (response, commit): a 2xx response to read and close, and the X-Repo-Commit header
        the Hub sent on the way, if any. Raises HTTPStatusError for other statuses and
        TransientError for network failures.
        """
        commit = None
        for _ in range(MAX_REDIRECTS + 1):
            request = urllib.request.Request(url, data=data, method=method, headers=self.headers_for(url, headers))
            try:
                response = self._opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as err:
                if origin(url) == self.origin:
                    commit = err.headers.get("X-Repo-Commit") or commit
                location = err.headers.get("Location")
                if err.code in REDIRECT_STATUSES and location:
                    err.close()
                    location = urllib.parse.quote(location.strip(), safe=string.punctuation, encoding="iso-8859-1")
                    target = urllib.parse.urljoin(url, location)
                    self._check_redirect(target)
                    if err.code == 303 or (err.code in (301, 302) and method not in ("GET", "HEAD")):
                        method, data = "GET", None
                    url = target
                    continue
                detail = _error_detail(err)
                retry_after = err.headers.get("Retry-After")
                err.close()
                raise HTTPStatusError(err.code, redact(url), detail, retry_after) from None
            except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
                reason = getattr(err, "reason", err)
                if isinstance(reason, ssl.SSLCertVerificationError):
                    raise HfgetError(f"{redact(url)}: {reason}") from None
                raise TransientError(f"{redact(url)}: {reason}") from None
            if origin(url) == self.origin:
                commit = response.headers.get("X-Repo-Commit") or commit
            return response, commit
        raise HfgetError(f"more than {MAX_REDIRECTS} redirects from {redact(url)}")

    def _check_redirect(self, target):
        scheme = urllib.parse.urlsplit(target).scheme.lower()
        if scheme == "https" or (scheme == "http" and self.origin[0] == "http"):
            return
        raise HfgetError(f"refusing a redirect to {redact(target)}: only https is followed")

    def retrying(self, what, func):
        """Call func, retrying network failures and statuses 408, 429 and 5xx with backoff."""
        attempt = 0
        while True:
            if self.stop.is_set():
                raise Cancelled("interrupted")
            try:
                return func()
            except (TransientError, HTTPStatusError) as err:
                if isinstance(err, HTTPStatusError) and err.status not in RETRY_STATUSES:
                    raise
                if attempt >= self.retries:
                    raise
                delay = _retry_after_seconds(getattr(err, "retry_after", None))
                if delay is None:
                    delay = min(RETRY_MAX_DELAY, RETRY_BASE_DELAY * 2**attempt) * random.uniform(0.5, 1.0)
                delay = min(delay, RETRY_AFTER_MAX)
                attempt += 1
                self.log(f"{what}: {err}; retry {attempt}/{self.retries} in {delay:.1f}s")
                if self.stop.wait(delay):
                    raise Cancelled("interrupted") from None

    def get_json(self, url, data=None):
        """GET (or POST form data to) a Hub API URL. Returns (decoded JSON, Link header)."""

        def once():
            method = "GET" if data is None else "POST"
            response, _ = self.open(url, method=method, headers={"Accept": "application/json"}, data=data)
            with response:
                try:
                    body = response.read()
                except (http.client.HTTPException, OSError) as err:
                    raise TransientError(f"{redact(url)}: {err}") from None
                link = response.headers.get("Link")
            try:
                return json.loads(body), link
            except ValueError:
                raise HfgetError(f"{redact(url)}: the response is not JSON") from None

        return self.retrying(redact(url), once)


class Repo:
    """One repository on the Hub: revision, listings and file URLs."""

    def __init__(self, hub, repo_id, repo_type="model"):
        self.hub = hub
        self.repo_id = repo_id
        self.repo_type = repo_type
        self.api = f"{hub.endpoint}/api/{repo_type}s/{repo_id}"

    def describe(self, err):
        """The error, with a hint for the usual reasons the Hub refuses a request."""
        if not isinstance(err, HTTPStatusError) or err.status not in (401, 403, 404):
            return err
        if err.status == 403:
            hint = "a gated repository needs its terms accepted on the Hub, and that account's token"
        elif "RevisionNotFound" in str(err) or "EntryNotFound" in str(err):
            hint = ""
        else:  # the Hub answers 401 rather than 404 for a repository it will not admit exists
            hint = f"is it really a {self.repo_type}? see --repo-type"
            if not self.hub.token:
                hint += "; a private or gated repository needs --token-file or HF_TOKEN"
        return HfgetError(f"{self.repo_type} {self.repo_id}: {err}" + (f" ({hint})" if hint else ""))

    def resolve(self, revision):
        """The commit that a branch, tag or commit names."""
        try:
            info, _ = self.hub.get_json(f"{self.api}/revision/{urllib.parse.quote(revision, safe='')}")
        except HTTPStatusError as err:
            raise self.describe(err) from None
        sha = info.get("sha") if isinstance(info, dict) else None
        if not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
            raise HfgetError(f"the Hub returned no commit for revision {revision!r}")
        return sha

    def list_files(self, commit):
        """Every file at the commit, as the tree API lists it (path, size, oid, lfs)."""
        url = f"{self.api}/tree/{commit}?recursive=true"
        entries, seen = [], set()
        while url:
            if url in seen:
                raise HfgetError("the tree listing's pagination loops")
            seen.add(url)
            try:
                page, link = self.hub.get_json(url)
            except HTTPStatusError as err:
                raise self.describe(err) from None
            if not isinstance(page, list):
                raise HfgetError("unexpected tree listing from the Hub")
            entries.extend(entry for entry in page if isinstance(entry, dict))
            following = next_link(link)
            url = urllib.parse.urljoin(url, following) if following else None
        return [entry for entry in entries if entry.get("type") == "file"]

    def paths_info(self, commit, paths):
        """The listing entries of the given paths, which must all be files at the commit."""
        found = {}
        for start in range(0, len(paths), PATHS_INFO_BATCH):
            batch = paths[start:start + PATHS_INFO_BATCH]
            form = urllib.parse.urlencode([("paths", path) for path in batch] + [("expand", "false")])
            try:
                result, _ = self.hub.get_json(f"{self.api}/paths-info/{commit}", data=form.encode("utf-8"))
            except HTTPStatusError as err:
                raise self.describe(err) from None
            for entry in result if isinstance(result, list) else []:
                if isinstance(entry, dict) and entry.get("path") in batch:
                    found[entry["path"]] = entry
        missing = [path for path in paths if found.get(path, {}).get("type") != "file"]
        if missing:
            raise HfgetError(f"no such file at commit {commit[:12]}: {', '.join(missing)}")
        return [found[path] for path in paths]

    def file_url(self, commit, path):
        prefix = URL_PREFIXES[self.repo_type]
        return f"{self.hub.endpoint}/{prefix}{self.repo_id}/resolve/{commit}/{urllib.parse.quote(path, safe='/')}"


class Item:
    """A file to fetch: its repository path, size, and the hash to check (algo, hex digest)."""

    __slots__ = ("path", "size", "algo", "digest")

    def __init__(self, path, size, algo, digest):
        self.path, self.size, self.algo, self.digest = path, size, algo, digest

    @classmethod
    def from_entry(cls, entry):
        path, lfs = entry.get("path"), entry.get("lfs")
        try:
            if lfs:
                size, algo, digest = int(lfs["size"]), "sha256", str(lfs["oid"]).lower()
            else:  # a plain git blob: its oid is the hash of "blob <size>\0" + content
                size, digest = int(entry["size"]), str(entry["oid"]).lower()
                algo = {40: "git-sha1", 64: "git-sha256"}.get(len(digest))
        except (KeyError, TypeError, ValueError):
            algo = None
        if (not isinstance(path, str) or algo is None or size < 0 or not re.fullmatch(r"[0-9a-f]+", digest)
                or (algo == "sha256" and len(digest) != 64)):
            raise HfgetError(f"the Hub listed {path!r} without a usable size and hash")
        return cls(path, size, algo, digest)

    def hasher(self):
        if self.algo == "sha256":
            return hashlib.sha256()
        hasher = _sha1() if self.algo == "git-sha1" else hashlib.sha256()
        hasher.update(b"blob %d\0" % self.size)
        return hasher


def check_path(path):
    """Reject repository paths that are absolute, climb out with '..', or would land in .hfget/."""
    parts = path.split("/")
    bad = (not path or "\0" in path or any(part in ("", ".", "..") for part in parts) or parts[0] == STATE_DIR
           or (os.sep != "/" and ("\\" in path or ":" in path)))
    if bad:
        raise HfgetError(f"unsafe path in the repository listing: {path!r}")
    return parts


def check_inside(root, path):
    """Fail if path, once symlinks are resolved, is not inside root (itself a resolved path)."""
    real = os.path.realpath(path)
    if real != root and os.path.commonpath([root, real]) != root:
        raise HfgetError(f"{path} resolves to {real}, outside {root}")


def check_ancestors(root, target):
    """check_inside for the nearest existing directory above target, before anything is created."""
    existing = os.path.dirname(target)
    while not os.path.lexists(existing):
        existing = os.path.dirname(existing)
    check_inside(root, existing)


def hash_file(path, item, hasher=None):
    hasher = hasher or item.hasher()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(CHUNK_SIZE), b""):
            hasher.update(chunk)
    return hasher


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _check_content_range(value, offset, size):
    match = re.fullmatch(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*", value or "")
    if (not match or int(match.group(1)) != offset or int(match.group(2)) != size - 1
            or match.group(3) not in ("*", str(size))):
        raise IntegrityError(f"a resumed download answered with Content-Range {value!r} for bytes {offset}-{size - 1}")


class State:
    """OUT/.hfget/: the manifest of verified files, partial downloads, and a lock."""

    def __init__(self, root):
        self.root = os.path.join(root, STATE_DIR)
        self.incomplete = os.path.join(self.root, "incomplete")
        self.manifest = os.path.join(self.root, "manifest.jsonl")
        self.entries = {}
        self._lock = threading.Lock()
        self._lockfile = self._log = None
        self._parts = {}

    def open(self):
        os.makedirs(self.incomplete, exist_ok=True)
        if fcntl is not None:
            self._lockfile = open(os.path.join(self.root, "lock"), "a")
            try:
                fcntl.flock(self._lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self._lockfile.close()
                raise HfgetError(f"another hfget is writing into {os.path.dirname(self.root)}") from None
        try:
            with open(self.manifest, encoding="utf-8") as file:
                for line in file:
                    try:
                        entry = json.loads(line)
                    except ValueError:  # a line cut short by a crash
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                        self.entries[entry["path"]] = entry
        except FileNotFoundError:
            pass
        for name in os.listdir(self.incomplete):
            self._parts.setdefault(name.split(".")[0], []).append(name)
        self._log = open(self.manifest, "a", encoding="utf-8")

    def close(self):
        """Rewrite the manifest with one line per file, and release the lock."""
        if self._log is not None:
            self._log.close()
            temporary = self.manifest + ".tmp"
            with open(temporary, "w", encoding="utf-8") as file:
                for path in sorted(self.entries):
                    file.write(json.dumps(self.entries[path], sort_keys=True) + "\n")
            os.replace(temporary, self.manifest)
            self._log = None
        if self._lockfile is not None:
            self._lockfile.close()
            self._lockfile = None

    def part(self, item):
        """The partial file for item. Partial files of the same path with other content are removed."""
        key = hashlib.sha256(item.path.encode("utf-8", "surrogateescape")).hexdigest()[:16]
        name = f"{key}.{item.digest[:16]}.part"
        for stale in self._parts.pop(key, []):
            if stale != name:
                _remove(os.path.join(self.incomplete, stale))
        return os.path.join(self.incomplete, name)

    def verified(self, item, st):
        entry = self.entries.get(item.path) or {}
        return (entry.get("algo") == item.algo and entry.get("digest") == item.digest
                and entry.get("size") == item.size == st.st_size and entry.get("mtime_ns") == st.st_mtime_ns)

    def record(self, item, commit, target):
        entry = {"path": item.path, "size": item.size, "algo": item.algo, "digest": item.digest,
                 "commit": commit, "mtime_ns": os.stat(target).st_mtime_ns}
        with self._lock:
            self.entries[item.path] = entry
            self._log.write(json.dumps(entry, sort_keys=True) + "\n")
            self._log.flush()


class Progress:
    """Per-file lines and, while bytes flow, a periodic total on stderr."""

    def __init__(self, items, log):
        self.total_files = len(items)
        self.total_bytes = sum(item.size for item in items)
        self.log = log
        self.received = self.files = 0
        self.counts = {}
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._ticker = threading.Thread(target=self._tick, daemon=True)
        self._ticker.start()

    def add(self, count):
        with self._lock:
            self.received += count

    def done(self, item, outcome):
        with self._lock:
            self.files += 1
            self.counts[outcome] = self.counts.get(outcome, 0) + 1
            number = self.files
        self.log(f"[{number}/{self.total_files}] {outcome:<10} {human(item.size):>10}  {item.path}")

    def rate(self):
        return self.received / max(time.monotonic() - self.started, 1e-6)

    def _tick(self):
        last = 0
        while not self._finished.wait(PROGRESS_INTERVAL):
            with self._lock:
                received, files = self.received, self.files
            if received != last:
                last = received
                self.log(f"{files}/{self.total_files} files done, {human(received)} received, "
                         f"{human(self.rate())}/s")

    def finish(self):
        self._finished.set()


def download(repo, commit, item, part, progress, stop):
    """Fetch item into part, resuming what is there; return once part holds verified content."""
    url = repo.file_url(commit, item.path)
    resumed = [False]

    def attempt():
        exists = os.path.exists(part)
        offset = os.path.getsize(part) if exists else 0
        if offset > item.size:
            _remove(part)
            exists, offset = False, 0
        hasher = hash_file(part, item) if offset else item.hasher()
        if exists and offset == item.size:
            if hasher.hexdigest() == item.digest:
                return  # complete from an earlier run
            _remove(part)
            offset, hasher = 0, item.hasher()
        resumed[0] = offset > 0
        try:
            response, served = repo.hub.open(url, headers={"Range": f"bytes={offset}-"} if offset else None)
        except HTTPStatusError as err:
            if err.status == 416 and offset:  # our partial file does not fit the file: start over
                _remove(part)
                raise TransientError(f"{item.path}: range not satisfiable; restarting") from None
            raise
        with response:
            if served and served != commit:
                raise HfgetError(f"{item.path}: the Hub served commit {served} for a request pinned to {commit}")
            if offset and response.status == 206:
                _check_content_range(response.headers.get("Content-Range"), offset, item.size)
                mode = "ab"
            elif response.status == 200:  # a full body, also when the server ignored our Range
                offset, hasher, mode = 0, item.hasher(), "wb"
            else:
                raise HfgetError(f"{item.path}: unexpected HTTP {response.status} from {redact(response.url)}")
            length = response.headers.get("Content-Length")
            if length and length.strip().isdigit() and int(length) != item.size - offset:
                raise IntegrityError(f"{item.path}: the server sends {int(length)} bytes, "
                                     f"expected {item.size - offset}")
            received = offset
            with open(part, mode) as file:
                while True:
                    if stop.is_set():
                        raise Cancelled("interrupted")
                    try:
                        chunk = response.read(CHUNK_SIZE)
                    except (http.client.HTTPException, OSError) as err:
                        raise TransientError(f"{item.path}: {err!r} after {received} of {item.size} bytes") from None
                    if not chunk:
                        break
                    if received + len(chunk) > item.size:
                        raise IntegrityError(f"{item.path}: more than the listed {item.size} bytes")
                    file.write(chunk)
                    hasher.update(chunk)
                    received += len(chunk)
                    progress.add(len(chunk))
        if received < item.size:
            raise TransientError(f"{item.path}: connection closed after {received} of {item.size} bytes")
        if hasher.hexdigest() != item.digest:
            raise IntegrityError(f"{item.path}: {item.algo} is {hasher.hexdigest()}, the Hub lists {item.digest}")

    restarted = False
    while True:
        try:
            return repo.hub.retrying(item.path, attempt)
        except IntegrityError:
            _remove(part)
            if not resumed[0] or restarted:
                raise
            restarted = True  # the bad bytes may be an old partial file's: one fresh download
            repo.hub.log(f"{item.path}: resumed file failed its check; downloading it again from the start")


def fetch(repo, commit, item, root, state, progress, stop, verify=False):
    """Make root/<item.path> hold the item's verified content. Returns what was done."""
    target = os.path.join(root, *item.path.split("/"))
    check_ancestors(root, target)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    if st is not None and stat.S_ISDIR(st.st_mode):
        raise HfgetError(f"{item.path}: a directory is in the way")
    if st is not None and stat.S_ISREG(st.st_mode) and st.st_size == item.size:
        if not verify and state.verified(item, st):
            return "present"
        if hash_file(target, item).hexdigest() == item.digest:
            state.record(item, commit, target)
            return "verified"
    part = state.part(item)
    download(repo, commit, item, part, progress, stop)
    check_ancestors(root, target)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    check_inside(root, os.path.dirname(target))
    os.replace(part, target)
    state.record(item, commit, target)
    return "downloaded"


def selected(path, include, exclude):
    """fnmatch-style filtering as in huggingface_hub: '*' also matches '/', and 'dir/' means 'dir/*'."""
    def matches(patterns):
        return any(fnmatch.fnmatchcase(path, pattern + "*" if pattern.endswith("/") else pattern)
                   for pattern in patterns)
    return (not include or matches(include)) and not matches(exclude)


def parse_repo(text, repo_type, endpoint):
    """(repo_type, repo_id, revision or None) from OWNER/NAME or a Hub URL of the repository."""
    revision = None
    if "://" in text:
        if origin(text) != origin(endpoint):
            raise HfgetError(f"{text} is not on {endpoint} (see --endpoint)")
        segments = [urllib.parse.unquote(segment) for segment in urllib.parse.urlsplit(text).path.split("/") if segment]
        kind = "model"
        if segments and segments[0] in ("datasets", "spaces"):
            kind = segments.pop(0)[:-1]
        if repo_type and repo_type != kind:
            raise HfgetError(f"--repo-type {repo_type} contradicts the URL, which names a {kind}")
        repo_type = kind
        rest = segments[2:]
        segments = segments[:2]
        if len(rest) == 2 and rest[0] == "tree":
            revision = rest[1]
        elif rest:
            raise HfgetError(f"expected a repository URL, optionally ending in /tree/REVISION: {text}")
        text = "/".join(segments)
    parts = text.split("/")
    if not 1 <= len(parts) <= 2 or not all(NAME_RE.fullmatch(part) and part not in (".", "..") for part in parts):
        raise HfgetError(f"bad repository id {text!r}: expected OWNER/NAME")
    return repo_type or "model", text, revision


def read_token(token_file, use_env=True):
    """The token from token_file, else from HF_TOKEN (or HUGGING_FACE_HUB_TOKEN); None without one."""
    if token_file:
        try:
            with open(token_file, encoding="utf-8") as file:
                token = file.read().strip()
        except OSError as err:
            raise HfgetError(f"cannot read the token file {token_file}: {err.strerror}") from None
        if not token:
            raise HfgetError(f"the token file {token_file} is empty")
    elif use_env:
        token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip() or None
    else:
        token = None
    if token and not re.fullmatch(r"[\x21-\x7e]+", token):
        raise HfgetError("the token contains spaces or non-ASCII characters")
    return token


def build_parser():
    parser = argparse.ArgumentParser(
        prog="hfget",
        description="Download files of one revision of a Hugging Face Hub model, dataset or Space. "
                    "Standard library only.")
    parser.add_argument("repo", help="OWNER/NAME, or the repository's Hub URL "
                                     "(https://huggingface.co/datasets/OWNER/NAME[/tree/REVISION])")
    parser.add_argument("--repo-type", choices=REPO_TYPES,
                        help="model (the default), dataset or space; a URL implies it")
    parser.add_argument("--revision", help="branch, tag or commit (default: main, or the URL's /tree/REVISION)")
    parser.add_argument("--file", action="append", default=[], metavar="PATH",
                        help="download exactly this file (repeatable); skips the full listing")
    parser.add_argument("--include", action="append", default=[], metavar="GLOB",
                        help="only paths matching this pattern (repeatable; '*' also matches '/')")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="skip paths matching this pattern (repeatable)")
    parser.add_argument("--out", metavar="DIR", help="output directory (default: ./NAME)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the commit and the selected files with sizes; download nothing")
    parser.add_argument("--token-file", metavar="PATH", help="read the Hub token from this file "
                                                             "(default: HF_TOKEN, if set)")
    parser.add_argument("--no-token", action="store_true", help="send no token, even if HF_TOKEN is set")
    parser.add_argument("--endpoint", help=f"Hub URL (default: HF_ENDPOINT or {DEFAULT_ENDPOINT})")
    parser.add_argument("--workers", type=int, default=8, help="files downloaded at once (default: 8)")
    parser.add_argument("--retries", type=int, default=5, help="retries per request (default: 5)")
    parser.add_argument("--timeout", type=float, default=60.0, help="socket timeout in seconds (default: 60)")
    parser.add_argument("--verify", action="store_true",
                        help="re-hash files already present instead of trusting the manifest")
    parser.add_argument("-q", "--quiet", action="store_true", help="print nothing but errors and the result")
    parser.add_argument("--version", action="version", version=f"hfget {__version__}")
    return parser


def run(args, log, stop, error=None):
    error = error or log
    if args.file and (args.include or args.exclude):
        raise HfgetError("--file cannot be combined with --include or --exclude")
    if args.no_token and args.token_file:
        raise HfgetError("--no-token cannot be combined with --token-file")
    if args.workers < 1 or args.retries < 0 or args.timeout <= 0:
        raise HfgetError("--workers must be at least 1, --retries at least 0, --timeout positive")
    endpoint = (args.endpoint or os.environ.get("HF_ENDPOINT") or DEFAULT_ENDPOINT).rstrip("/")
    repo_type, repo_id, url_revision = parse_repo(args.repo, args.repo_type, endpoint)
    revision = args.revision or url_revision or "main"
    hub = Hub(endpoint, read_token(args.token_file, use_env=not args.no_token), args.timeout, args.retries, log, stop)
    repo = Repo(hub, repo_id, repo_type)

    commit = repo.resolve(revision)
    if args.file:
        entries = repo.paths_info(commit, list(dict.fromkeys(args.file)))
    else:
        entries = [entry for entry in repo.list_files(commit)
                   if selected(entry.get("path", ""), args.include, args.exclude)]
    items = sorted((Item.from_entry(entry) for entry in entries), key=lambda item: item.path)
    for item in items:
        check_path(item.path)
    total = sum(item.size for item in items)
    at = commit if revision == commit else f"{revision} = {commit}"
    summary = f"{repo_type} {repo_id}, {at}: {len(items)} files, {human(total)}"
    if args.dry_run:
        print(summary)
        for item in items:
            print(f"{item.size:>15,}  {item.path}")
        return 0
    if not items:
        raise HfgetError(f"{repo_type} {repo_id}: no file matches at {commit[:12]}")

    out = args.out or repo_id.split("/")[-1]
    os.makedirs(out, exist_ok=True)
    root = os.path.realpath(out)
    state = State(root)
    state.open()
    log(f"{summary} -> {out}")
    progress = Progress(items, log)
    failures, futures = [], {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(args.workers, len(items)))
    try:
        for item in items:
            futures[pool.submit(fetch, repo, commit, item, root, state, progress, stop, args.verify)] = item
        for future in concurrent.futures.as_completed(futures):
            item = futures[future]
            try:
                progress.done(item, future.result())
            except (HfgetError, OSError) as err:
                if not isinstance(err, Cancelled):
                    failures.append(item)
                    error(f"failed: {item.path}: {err}")
    except BaseException:
        stop.set()
        for future in futures:
            future.cancel()
        raise
    finally:
        pool.shutdown(wait=True)
        progress.finish()
        state.close()
    elapsed = time.monotonic() - progress.started
    outcome = ", ".join(f"{count} {name}" for name, count in sorted(progress.counts.items())) or "none"
    log(f"{len(items) - len(failures)}/{len(items)} files in place ({outcome}); "
        f"{human(progress.received)} received in {elapsed:.1f}s")
    if failures:
        error(f"{len(failures)} of {len(items)} files failed; run again to retry them (partial files are kept)")
        return 1
    print(root)
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    stop = threading.Event()

    def log(message):
        if not args.quiet:
            print(f"hfget: {message}", file=sys.stderr, flush=True)

    def error(message):
        print(f"hfget: {message}", file=sys.stderr, flush=True)

    try:
        return run(args, log, stop, error)
    except KeyboardInterrupt:
        stop.set()
        print("hfget: interrupted; partial files stay in OUT/.hfget/incomplete for the next run", file=sys.stderr)
        return 130
    except (HfgetError, OSError) as err:
        print(f"hfget: error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
