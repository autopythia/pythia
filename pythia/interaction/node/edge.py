"""``python3 -m pythia.interaction.node.edge``: proxy variant of the node server.

Shares the strict HTTP/1.1 TCP server core (``server.Server``, ``server.Handler``,
``server.HttpRequest``, security headers and framing guards) and pooled HTTP/1.1 client
(``http_client.HttpPool``) with ``pythia.interaction.node``, specializing it as a
boundary reverse proxy in front of a node or console server.

This module only loads local files (tokens, optional static landing assets, optional
local PEM certificates or ACME generation snapshots, and optional local CIDR JSON files);
it never contacts Cloudflare, Let's Encrypt, or any external API.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import re
import signal
import ssl
import stat
import sys
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import unquote, urlsplit

from .._cli_editor import safe_text
from . import config
from .contexts import shown_path
from .gateway.acme.state import State as AcmeState
from .http_client import (BASE_HEADER, DEFAULT_TIMEOUT, FORWARDED_HOST_HEADER,
                          FORWARDED_PROTO_HEADER, HttpPool, TokenError, UpstreamProtocolError,
                          UpstreamTimeout, UpstreamUnreachable, build_client_ssl_context,
                          read_token_file, validate_upstream_url)
from .pages import Response
from .server import (ADDRESS, CSP, LOOPBACK_HOST, MAX_BYTES, MAX_REQUESTS, MAX_TARGET,
                     STORE_HEADER, HttpRequest, Server, accepts_gzip, new_token, plain)

PROG = "python3 -m pythia.interaction.node.edge"
DEFAULT_HTTP_PORT = 8766
DEFAULT_TLS_PORT = 8443
MAX_STATIC_BYTES = 8 * 1024 * 1024
MAX_CIDRS_FILE = 256 * 1024

STATIC_CSP = ("default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
              "font-src 'self'; script-src 'self'; base-uri 'none'; form-action 'none'; "
              "frame-ancestors 'none'")
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}
# Upstream response headers safe to forward to browsers (case-insensitive).
UPSTREAM_RESPONSE_HEADERS = frozenset((
    "allow",
    "cache-control",
    "content-disposition",
    "content-encoding",
    "content-security-policy",
    "referrer-policy",
    "vary",
    "x-content-type-options",
    "x-frame-options",
))
_PORT_RE = re.compile(r"[0-9]{1,5}\Z")

Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def _split_host_port(value: str) -> Optional[Tuple[str, Optional[int]]]:
    """Parse a Host header ``host[:port]`` into ``(lower_host, port_or_None)``."""
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 2:
            return None
        host = text[1:end].lower()
        rest = text[end + 1:]
        if not rest:
            return host, None
        if not rest.startswith(":") or not _PORT_RE.match(rest[1:]):
            return None
        port = int(rest[1:])
        return (host, port) if 1 <= port <= 65535 else None
    if ":" in text:
        host, sep, raw_port = text.rpartition(":")
        if not host or ":" in host or not _PORT_RE.match(raw_port):
            return None
        port = int(raw_port)
        return (host.lower(), port) if 1 <= port <= 65535 else None
    return text.lower(), None


def load_allowed_cidrs(cidrs: Sequence[str] = (),
                       cidrs_file: Optional[Path] = None) -> List[Network]:
    """Parse local CIDR strings and/or a local JSON file (list or ``{ipv4, ipv6}``)."""
    raw: List[str] = list(cidrs)
    if cidrs_file is not None:
        path = Path(cidrs_file)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"cannot read CIDRs file {path}: {exc}") from None
        if len(data) > MAX_CIDRS_FILE:
            raise ValueError(f"CIDRs file {path} exceeds {MAX_CIDRS_FILE:,} bytes")
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"CIDRs file {path} is not valid JSON: {exc}") from None
        if isinstance(parsed, list):
            raw.extend(str(item) for item in parsed)
        elif isinstance(parsed, dict):
            for key in ("ipv4", "ipv6", "cidrs"):
                items = parsed.get(key)
                if items is not None:
                    if not isinstance(items, list):
                        raise ValueError(f"CIDRs file {path}: {key!r} must be a list")
                    raw.extend(str(item) for item in items)
        else:
            raise ValueError(f"CIDRs file {path} must be a JSON list or object")
    networks: List[Network] = []
    for item in raw:
        text = item.strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            raise ValueError(f"invalid IP or CIDR: {text!r}") from None
    return networks


def build_peer_allowlist(networks: Sequence[Network]) -> Optional[Callable[[str], bool]]:
    """Return a peer-IP predicate for ``server.Server(..., peer_allowed=...)``, or None."""
    nets = tuple(networks)
    if not nets:
        return None

    def allowed(peer_ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(peer_ip)
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in nets)

    return allowed


def build_tls_context(*, cert_file: Optional[Path] = None, key_file: Optional[Path] = None,
                      acme_state: Optional[Path] = None,
                      acme_name: Optional[str] = None) -> ssl.SSLContext:
    """Load a local TLS 1.3 server context from PEM files or an atomic ACME snapshot.

    Performs local file I/O only; never contacts any CA or external API.
    """
    if acme_state is not None or acme_name is not None:
        if cert_file is not None or key_file is not None:
            raise ValueError("give either --cert/--key or --acme-state/--acme-name, not both")
        if acme_state is None or not acme_name:
            raise ValueError("give both --acme-state and --acme-name")
        # Call certificate() once to pin one atomic generation snapshot.
        snapshot = AcmeState(acme_state).certificate(acme_name)
        cert_path = snapshot.path / f"{acme_name}.pem"
        key_path = snapshot.path / f"{acme_name}.key"
    else:
        if cert_file is None or key_file is None:
            raise ValueError("give both --cert and --key for TLS")
        cert_path, key_path = Path(cert_file), Path(key_file)
    for label, path in (("certificate", cert_path), ("private key", key_path)):
        if not path.is_file():
            raise ValueError(f"{label} file not found: {path}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.options |= getattr(ssl, "OP_NO_COMPRESSION", 0)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


class EdgeApp:
    """Proxy variant of the node server app, served by ``server.Server`` + ``server.Handler``.

    - Validates ``Host`` strictly (explicit ``public_hosts`` or loopback-only by default).
    - Matches ``/{secret}/...`` in constant time, strips ``/{secret}``, and forwards over
      HTTP/1.1 TCP (``HttpPool``) with ``Authorization: Bearer``, ``X-Pythia-Base``,
      ``X-Forwarded-Proto``, and ``X-Forwarded-Host``.
    - Strips ``Cookie``, ``Authorization``, ``X-Pythia-Base``, and ``X-Forwarded-*`` from
      browser requests so edge credentials (such as ``CF_Authorization``) never reach the
      backend.
    - Enforces defense-in-depth ``Origin`` + ``X-Pythia-View`` + JSON checks on ``POST``.
    - Optionally serves unauthenticated static landing files at ``/`` from ``static_dir``.
    """

    def __init__(self, upstream_url: str, *, upstream_token: str,
                 secret: Optional[str] = None,
                 public_hosts: Sequence[str] = (),
                 static_dir: Optional[Path] = None,
                 behind_tls: bool = False,
                 allow_insecure_http: bool = False,
                 ca_file: Optional[str] = None,
                 timeout: float = DEFAULT_TIMEOUT,
                 pool_size: int = 4) -> None:
        self.target = validate_upstream_url(upstream_url,
                                            allow_insecure_http=allow_insecure_http)
        self.secret = secret or new_token()
        self.base = f"/{self.secret}"
        self._base = self.base.encode("latin-1", "replace")
        self.behind_tls = behind_tls
        self.static_dir = Path(static_dir).resolve() if static_dir is not None else None
        self._allowed_hosts: List[Tuple[str, Optional[int]]] = []
        for host in public_hosts:
            parsed = _split_host_port(host)
            if parsed is None:
                raise ValueError(f"invalid public host: {host!r}")
            self._allowed_hosts.append(parsed)
        ssl_ctx = build_client_ssl_context(ca_file) if self.target.scheme == "https" else None
        self._pool = HttpPool(
            self.target, token=upstream_token, timeout=timeout,
            pool_size=pool_size, ssl_context=ssl_ctx,
        )

    @property
    def path(self) -> str:
        return f"{self.base}/"

    def close(self) -> None:
        self._pool.close()

    def _host_allowed(self, hosts: Sequence[str]) -> Optional[str]:
        if len(hosts) != 1:
            return None
        raw = hosts[0].strip()
        if not self._allowed_hosts:
            return raw if LOOPBACK_HOST.match(raw) else None
        parsed = _split_host_port(raw)
        if parsed is None:
            return None
        req_host, req_port = parsed
        for allowed_host, allowed_port in self._allowed_hosts:
            if req_host == allowed_host and (allowed_port is None or req_port == allowed_port):
                return raw
        return None

    def respond_http(self, req: HttpRequest) -> Response:
        """Handle an external HTTP/1.1 request passed from shared ``server.Handler``."""
        host = self._host_allowed(req.hosts)
        if host is None:
            return plain(403, "Host not allowed.")
        if len(req.target) > MAX_TARGET:
            return plain(414, "The URL is too long.")
        parts = urlsplit(req.target)
        if parts.scheme or parts.netloc or not parts.path.startswith("/"):
            return plain(404, "Not found.")
        segments = parts.path.split("/", 2)
        given = f"/{segments[1]}" if len(segments) >= 2 and not segments[0] else ""
        if hmac.compare_digest(given.encode("latin-1", "replace"), self._base):
            if len(segments) < 3:
                if req.method in ("GET", "HEAD"):
                    return Response(308, location=self.path)
                return plain(405, "The edge server accepts GET, HEAD and POST only.",
                             (("Allow", "GET, HEAD, POST"),))
            upstream_target = "/" + segments[2] + (f"?{parts.query}" if parts.query else "")
            return self._proxy(req, host, upstream_target)
        if self.static_dir is not None:
            return self._serve_static(req, parts.path)
        return plain(404, "Not found.")

    def _proxy(self, req: HttpRequest, host: str, upstream_target: str) -> Response:
        if req.method not in ("GET", "HEAD", "POST"):
            return plain(405, "The edge server accepts GET, HEAD and POST only.",
                         (("Allow", "GET, HEAD, POST"),))
        proto = "https" if (req.scheme == "https" or self.behind_tls) else "http"
        if req.method == "POST":
            expected_origin = f"{proto}://{host}".lower()
            if len(req.origins) != 1 or req.origins[0].strip().lower() != expected_origin:
                return plain(403, "POST requests must match the edge origin.")
            if not req.marked:
                return plain(403, f"POST requests require {STORE_HEADER}.")
            if (req.content_type or "").split(";", 1)[0].strip().lower() != "application/json":
                return plain(415, "POST requests require JSON.")
            if req.body is None or len(req.body) > MAX_BYTES:
                return plain(413, f"POST body exceeds {MAX_BYTES:,} bytes.")
        accept_enc = ", ".join(req.header_values("Accept-Encoding"))
        out_headers: List[Tuple[str, str]] = [
            (BASE_HEADER, self.base),
            (FORWARDED_PROTO_HEADER, proto),
            (FORWARDED_HOST_HEADER, host),
            ("Accept-Encoding", "gzip" if accepts_gzip(accept_enc) else "identity"),
        ]
        if req.method == "POST":
            out_headers.append(("Origin", req.origins[0].strip()))
            out_headers.append((STORE_HEADER, "1"))
            out_headers.append(("Content-Type", "application/json"))
        try:
            resp = self._pool.request(
                req.method, upstream_target, headers=out_headers,
                body=req.body if req.method == "POST" else None,
            )
        except UpstreamTimeout:
            return plain(504, "The upstream server did not answer in time.")
        except (UpstreamUnreachable, UpstreamProtocolError):
            return plain(502, "The upstream server cannot be reached.")
        if resp.location is not None:
            loc = resp.location
            loc_parts = urlsplit(loc)
            within = (not loc_parts.scheme and not loc_parts.netloc
                      and ".." not in loc_parts.path.split("/")
                      and (loc == self.base
                           or (loc + "?").startswith((f"{self.base}/", f"{self.base}?"))))
            if not within:
                return plain(502, "The upstream server returned a disallowed redirect.")
        kept_headers: List[Tuple[str, str]] = []
        raw_content_type = resp.content_type
        for name, value in resp.headers:
            low = name.lower()
            if low == "content-type":
                raw_content_type = value
            elif low in UPSTREAM_RESPONSE_HEADERS:
                kept_headers.append((name, value))
        return Response(
            resp.status, content_type=raw_content_type, location=resp.location,
            headers=kept_headers, csp=resp.csp or CSP, raw=resp.body,
        )

    def _serve_static(self, req: HttpRequest, raw_path: str) -> Response:
        if req.method not in ("GET", "HEAD"):
            return plain(405, "Static pages accept GET and HEAD only.", (("Allow", "GET, HEAD"),))
        assert self.static_dir is not None
        decoded = unquote(raw_path)
        if "\x00" in decoded or "\\" in decoded:
            return plain(404, "Not found.")
        rel = decoded.lstrip("/")
        if not rel or decoded.endswith("/"):
            rel = (rel + "index.html") if rel else "index.html"
        parts = [seg for seg in rel.split("/") if seg]
        if not parts or any(seg in (".", "..") or seg.startswith(".") for seg in parts):
            return plain(404, "Not found.")
        candidate = self.static_dir.joinpath(*parts)
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return plain(404, "Not found.")
        try:
            resolved.relative_to(self.static_dir)
        except ValueError:
            return plain(404, "Not found.")
        try:
            st = os.stat(resolved)
        except OSError:
            return plain(404, "Not found.")
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_STATIC_BYTES:
            return plain(404, "Not found.")
        content_type = STATIC_TYPES.get(resolved.suffix.lower())
        if content_type is None:
            return plain(404, "Not found.")
        try:
            data = resolved.read_bytes()
        except OSError:
            return plain(404, "Not found.")
        return Response(200, content_type=content_type, raw=data, csp=STATIC_CSP)


def _say(text: str) -> None:
    print(f"edge: {safe_text(text)}", flush=True)


def _error(text: str) -> None:
    print(f"edge: {safe_text(text)}", file=sys.stderr, flush=True)


def _port_number(text: str) -> int:
    try:
        port = int(text, 10)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a port: give 0 to 65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=("Edge proxy variant of the node server: terminates optional local TLS 1.3 "
                     "and secret-path routing, forwarding over HTTP/1.1 TCP to a node or console "
                     "backend."),
    )
    parser.add_argument("--config", metavar="FILE", default=None, help=(
        f"node.ini path (or 'none'; default: ${config.ENV}, else ~/.pythia/node.ini)"))
    parser.add_argument("--bind", metavar="ADDR", default=None, help=(
        f"address to bind (default: [edge] bind, else {ADDRESS})"))
    parser.add_argument("--port", metavar="N", type=_port_number, default=None, help=(
        f"port to listen on; 0 picks a free port (default: {DEFAULT_TLS_PORT} with TLS, "
        f"else {DEFAULT_HTTP_PORT})"))
    parser.add_argument("--upstream", metavar="URL", default=None, help=(
        "upstream node/console origin URL (e.g. http://127.0.0.1:8765)"))
    parser.add_argument("--upstream-token-file", metavar="FILE", default=None, help=(
        "private token file for Authorization: Bearer to the upstream server"))
    parser.add_argument("--secret-file", metavar="FILE", default=None, help=(
        "private file holding the persistent edge secret base path (created 0600 if missing); "
        "ephemeral random secret if omitted"))
    parser.add_argument("--static-dir", metavar="DIR", default=None, help=(
        "optional directory of unauthenticated static landing pages served at /"))
    parser.add_argument("--public-host", metavar="HOST", action="append", default=[], help=(
        "allowed Host header (name or name:port); repeatable; defaults to [edge] public_hosts, "
        "else [gateway] names, else loopback only"))
    parser.add_argument("--behind-tls", action="store_true", default=None, help=(
        "treat browser Origin scheme as https even when listening plain HTTP locally"))
    parser.add_argument("--cert", metavar="FILE", default=None, help=(
        "local TLS certificate chain PEM file (enables TLS 1.3)"))
    parser.add_argument("--key", metavar="FILE", default=None, help=(
        "local TLS private key PEM file (with --cert)"))
    parser.add_argument("--acme-state", metavar="DIR", default=None, help=(
        "local ACME state directory to read an atomic certificate snapshot from (offline only)"))
    parser.add_argument("--acme-name", metavar="NAME", default=None, help=(
        "certificate name inside --acme-state"))
    parser.add_argument("--allow-cidr", metavar="CIDR", action="append", default=[], help=(
        "restrict peer TCP connections to CIDR (repeatable; offline check before TLS)"))
    parser.add_argument("--allow-cidrs-file", metavar="FILE", default=None, help=(
        "local JSON file of allowed peer CIDRs (list or {ipv4, ipv6})"))
    parser.add_argument("--ca-file", metavar="FILE", default=None, help=(
        "CA PEM bundle for https:// upstreams"))
    parser.add_argument("--allow-insecure-http", action="store_true", default=None, help=(
        "allow plain http:// upstream to non-loopback hosts (for private networks)"))
    parser.add_argument("--timeout", metavar="SECONDS", type=float, default=None, help=(
        f"upstream request timeout in seconds (default: {DEFAULT_TIMEOUT:g})"))
    parser.add_argument("--max-requests", metavar="N", type=int, default=None, help=(
        f"maximum concurrent client connections (default: {MAX_REQUESTS})"))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = config.read(args.config)
    except config.Invalid as exc:
        _error(f"{exc}.")
        return 2
    es = settings.edge or config.EdgeSettings()
    upstream = args.upstream or es.upstream
    if not upstream:
        _error("give --upstream URL (or [edge] upstream in node.ini).")
        return 2
    upstream_token_file = args.upstream_token_file or es.upstream_token_file
    if not upstream_token_file:
        _error("give --upstream-token-file FILE (or [edge] upstream_token_file in node.ini).")
        return 2
    try:
        upstream_token = read_token_file(Path(upstream_token_file).expanduser().absolute())
    except TokenError as exc:
        _error(f"{exc}.")
        return 1
    secret_file = args.secret_file or es.secret_file
    secret: Optional[str] = None
    secret_path: Optional[Path] = None
    if secret_file:
        secret_path = Path(secret_file).expanduser().absolute()
        try:
            secret = read_token_file(secret_path, create=True)
        except TokenError as exc:
            _error(f"{exc}.")
            return 1
    cert = args.cert or es.cert
    key = args.key or es.key
    acme_state = args.acme_state or es.acme_state
    acme_name = args.acme_name or es.acme_name
    ssl_context: Optional[ssl.SSLContext] = None
    if any((cert, key, acme_state, acme_name)):
        try:
            ssl_context = build_tls_context(
                cert_file=Path(cert).expanduser().absolute() if cert else None,
                key_file=Path(key).expanduser().absolute() if key else None,
                acme_state=Path(acme_state).expanduser().absolute() if acme_state else None,
                acme_name=acme_name,
            )
        except (ValueError, ssl.SSLError, OSError) as exc:
            _error(f"TLS configuration failed: {exc}.")
            return 1
    cidrs_file = args.allow_cidrs_file or es.allow_cidrs_file
    try:
        networks = load_allowed_cidrs(
            [*es.allow_cidrs, *args.allow_cidr],
            Path(cidrs_file).expanduser().absolute() if cidrs_file else None,
        )
    except ValueError as exc:
        _error(f"{exc}.")
        return 2
    public_hosts: Sequence[str] = (
        tuple(args.public_host) if args.public_host
        else (es.public_hosts if es.public_hosts
              else (settings.gateway.names if settings.gateway is not None else ()))
    )
    static_opt = args.static_dir or es.static_dir
    static_dir = Path(static_opt).expanduser().absolute() if static_opt else None
    if static_dir is not None and not static_dir.is_dir():
        _error(f"static directory not found: {shown_path(static_dir)}.")
        return 1
    behind_tls = es.behind_tls if args.behind_tls is None else bool(args.behind_tls)
    allow_insecure = (es.allow_insecure_http if args.allow_insecure_http is None
                      else bool(args.allow_insecure_http))
    ca_opt = args.ca_file or es.ca_file
    ca_file = str(Path(ca_opt).expanduser().absolute()) if ca_opt else None
    timeout = (args.timeout if args.timeout is not None
               else (es.timeout if es.timeout is not None else DEFAULT_TIMEOUT))
    max_requests = (args.max_requests if args.max_requests is not None
                    else (es.max_requests if es.max_requests is not None else MAX_REQUESTS))
    if not 1 <= max_requests <= config.MAX_EDGE_REQUESTS:
        _error(f"--max-requests must be 1 to {config.MAX_EDGE_REQUESTS}.")
        return 2
    bind_host = args.bind or es.bind or ADDRESS
    default_port = DEFAULT_TLS_PORT if ssl_context is not None else DEFAULT_HTTP_PORT
    port = next(each for each in (args.port, es.port, default_port) if each is not None)
    try:
        app = EdgeApp(
            upstream, upstream_token=upstream_token, secret=secret,
            public_hosts=public_hosts, static_dir=static_dir, behind_tls=behind_tls,
            allow_insecure_http=allow_insecure, ca_file=ca_file, timeout=timeout,
        )
    except ValueError as exc:
        _error(f"{exc}.")
        return 2
    try:
        srv = Server(
            app, port, host=bind_host, max_requests=max_requests,
            ssl_context=ssl_context, peer_allowed=build_peer_allowlist(networks),
        )
    except OSError as exc:
        app.close()
        _error(f"can't serve on {bind_host}:{port}: {exc}.")
        return 1
    previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        with srv:
            if settings.path is not None:
                _say(f"settings: {shown_path(settings.path)}")
            mode = "TLS 1.3" if ssl_context is not None else "HTTP/1.1"
            _say(f"listening ({mode}) on {bind_host}:{srv.server_port} -> {app.target.base_url}")
            if secret_path is not None:
                _say(f"secret path file: {shown_path(secret_path)}")
            else:
                _say(srv.url)
            if public_hosts:
                _say(f"public hosts: {', '.join(public_hosts)}")
            if static_dir is not None:
                _say(f"static landing dir: {shown_path(static_dir)}")
            if networks:
                _say(f"peer CIDR allowlist: {len(networks)} range(s)")
            try:
                srv.serve_forever()
            except (KeyboardInterrupt, SystemExit):
                pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
