"""A run of ``python3 -m pythia.interaction.node.gateway.acme``: the node's certificate, got or
renewed if it's due, else left as it is, with ARI's window asked for again when it's time.

Before the CA hears of it, a run reads the Cloudflare token, finds the zone of each name
among those that the token sees, checks that the token may edit its DNS records there, and
checks the token itself. Then, if the certificate is due: the account, made once; an
order for the names, replacing the certificate there, if any; for each authorization that
isn't valid yet, its dns-01 challenge's TXT record, written through Cloudflare's API, and
waited for at the zone's own name servers; the challenges answered and the authorizations
polled; the TXT records deleted, whatever happened; a new key and its CSR, the order
finalized and polled; and the chain, downloaded, checked, and kept, with its key and
what's known of it.

A certificate is due when there's none, when the one there is from another directory or
has other names, when a third of its lifetime is left, when ARI's window has opened (at a
random time within it, as RFC 9773 asks), or with ``--force``.
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import stat
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

from ... import config
from . import der, dns, jws
from .client import Client, Failure
from .cloudflare import API, EDIT, Cloudflare, Zone, expiring, zone_of
from .p256 import PrivateKey
from .protocol import ALREADY_REPLACED, Acme, Problem, parse_time
from .state import State, label

# A token: one line of these, as Cloudflare's are.
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,200}\Z")
MAX_TOKEN_FILE = 4096
# What an authorization or an order that fails is.
_FAILED = ("invalid", "deactivated", "expired", "revoked")


def read_token(path: str) -> str:
    """The Cloudflare token in file ``path``: a regular file of yours that no one else may
    read or write, of one line. Raises Failure, which never holds the token."""
    try:
        status = os.stat(path)
    except OSError as exc:
        raise Failure(f"the Cloudflare token's file, {path}, can't be read: "
                      f"{exc.strerror or exc}") from None
    if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid():
        raise Failure(f"the Cloudflare token's file, {path}, isn't a file of yours")
    if status.st_mode & 0o077:
        raise Failure(f"the Cloudflare token's file, {path}, can be read or written by "
                      f"others (mode {stat.S_IMODE(status.st_mode):04o}): make it 0600")
    with open(path, "rb") as file:
        data = file.read(MAX_TOKEN_FILE + 1)
    text = data.decode("ascii", "replace").strip()
    if len(data) > MAX_TOKEN_FILE or not _TOKEN.match(text):
        raise Failure(f"the Cloudflare token's file, {path}, doesn't hold a token, on one line")
    return text


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _day(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def cert_id(certificate: der.Certificate) -> Optional[str]:
    """ARI's ID of ``certificate``: its issuer's key ID and its serial (RFC 9773, 4.1)."""
    if not certificate.key_id:
        return None
    return f"{jws.b64(certificate.key_id)}.{jws.b64(certificate.serial)}"


class Run:
    """A run, by ``settings``, which have ``[gateway]`` and ``[acme]``. The rest is for the
    tests' fakes: Cloudflare's API, the name servers' port, how long their records may
    take, the clock, and what's said."""

    def __init__(self, settings: config.Settings, *, client: Optional[Client] = None,
                 api: str = API, dns_port: int = dns.PORT,
                 dns_seconds: float = dns.WAIT_SECONDS,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 say: Callable[[str], None] = print) -> None:
        if settings.gateway is None or settings.acme is None:
            raise Failure("the settings have no [gateway] names, or no [acme]")
        self.names = list(settings.gateway.names)
        self.acme = settings.acme
        self.client = client or Client(settings.acme.ca_file)
        self.api = api
        self.dns_port = dns_port
        self.dns_seconds = dns_seconds
        self.now = now
        self.say = say
        self.state = State(settings.acme.state)
        self.base = self.names[0]  # the certificate's files' name
        self.label = label(settings.acme.directory)

    # What's there.

    def _kept(self) -> Tuple[Optional[dict], Optional[der.Certificate]]:
        """What's known of the certificate there, and the certificate, if it's whole."""
        snapshot = self.state.certificate(self.base)
        meta = snapshot.read_json(f"{self.base}.json")
        chain = snapshot.read(f"{self.base}.pem")
        private = snapshot.read(f"{self.base}.key")
        if meta is None or chain is None or private is None:
            return None, None
        try:
            blocks = [data for kind, data in der.pem_blocks(chain.decode("ascii"))
                      if kind == "CERTIFICATE"]
            keys = der.pem_blocks(private.decode("ascii"))
            if not blocks or len(keys) != 1 or keys[0][0] != "PRIVATE KEY":
                return None, None
            leaf, key = der.certificate(blocks[0]), der.private_key(keys[0][1])
        except (ValueError, IndexError):
            return None, None
        # In particular, reject a legacy pair left mismatched by an interrupted run.
        names = meta.get("names")
        if (leaf.public != key.public_bytes() or not isinstance(names, list)
                or not all(isinstance(name, str) for name in names)
                or sorted(names) != sorted(leaf.names)
                or not isinstance(meta.get("directory"), str)
                or meta.get("serial") != leaf.serial.hex()
                or parse_time(meta.get("not_before")) != leaf.not_before
                or parse_time(meta.get("not_after")) != leaf.not_after
                or not isinstance(meta.get("ari"), (dict, type(None)))):
            return None, None
        return meta, leaf

    def _due(self, meta: Optional[dict], leaf: Optional[der.Certificate],
             force: bool) -> Optional[str]:
        """Why the certificate is due, or None."""
        if meta is None or leaf is None:
            return "there's none yet"
        if meta.get("directory") != self.acme.directory:
            return "the one there is from another CA's directory"
        if sorted(meta.get("names") or []) != sorted(self.names):
            return "the one there has other names"
        if force:
            return "--force"
        now = self.now()
        if now >= leaf.not_after - (leaf.not_after - leaf.not_before) / 3:
            return "a third of its lifetime is left"
        renew_at = parse_time((meta.get("ari") or {}).get("renew_at"))
        if renew_at is not None and now >= renew_at:
            return "the CA's renewal window has opened"
        return None

    def _renewal(self, meta: dict, leaf: der.Certificate) -> datetime:
        """When the certificate there is due, if nothing else makes it so sooner."""
        by_lifetime = leaf.not_after - (leaf.not_after - leaf.not_before) / 3
        renew_at = parse_time((meta.get("ari") or {}).get("renew_at"))
        return min(by_lifetime, renew_at) if renew_at is not None else by_lifetime

    def _ari(self, protocol: Acme, meta: dict, leaf: der.Certificate) -> None:
        """Asks for ARI's window again, if it's time, into ``meta``; a window that changed
        gets a new random time within it."""
        ari = dict(meta.get("ari") or {})
        then = parse_time(ari.get("next"))
        if then is not None and self.now() < then:
            return
        identity = cert_id(leaf)
        if identity is None:
            return
        try:
            found = protocol.renewal_info(identity)
        except Failure as exc:
            self.say(f"the CA's renewal information can't be had: {exc}")
            return
        if found is None:
            return
        start, end, seconds = found
        if (ari.get("start"), ari.get("end")) != (_iso(start), _iso(end)) or \
                "renew_at" not in ari:
            ari["renew_at"] = _iso(start + (end - start) * random.random())
        ari.update(id=identity, start=_iso(start), end=_iso(end), asked=_iso(self.now()),
                   next=_iso(self.now() + timedelta(seconds=seconds)))
        meta["ari"] = ari

    # The run.

    def status(self) -> int:
        """Says how the certificate stands, from the state alone: 0 if there's one, else 1."""
        meta, leaf = self._kept()
        if meta is None or leaf is None:
            self.say(f"no certificate for {', '.join(self.names)} in {self.state.path} yet")
            return 1
        due = self._due(meta, leaf, False)
        self.say(f"certificate for {', '.join(leaf.names)}, from {label(meta['directory'])}: "
                 f"valid from {_day(leaf.not_before)} to {_day(leaf.not_after)}")
        self.say(f"due now: {due}" if due else
                 f"due from {_day(self._renewal(meta, leaf))}")
        return 0

    def run(self, force: bool = False) -> int:
        with self.state.locked():
            meta, leaf = self._kept()
            if meta is not None and leaf is not None and \
                    self.state.certificate(self.base).path == self.state.path:
                # Import a valid flat certificate in place. Account files and ARI's
                # chosen renewal time survive, and no new order is needed.
                self.state.publish_certificate(
                    self.base, self.state.read(f"{self.base}.key"),
                    self.state.read(f"{self.base}.pem"), meta)
            cloudflare = Cloudflare(read_token(self.acme.cloudflare), self.client, self.api)
            zones = self._zones(cloudflare)
            self._check_token(cloudflare, zones)
            self._ranges(cloudflare)
            protocol = Acme(self.acme.directory, self.client)
            due = self._due(meta, leaf, force)
            if due is None and meta is not None and leaf is not None:
                self._ari(protocol, meta, leaf)
                self.state.certificate(self.base).write_json(f"{self.base}.json", meta)
                due = self._due(meta, leaf, force)
                if due is None:
                    self.say(f"certificate for {', '.join(self.names)}: not due until "
                             f"{_day(self._renewal(meta, leaf))}")
                    return 0
            self.say(f"a certificate for {', '.join(self.names)}, from {self.label}: {due}")
            replaces = None
            if meta is not None and leaf is not None and \
                    meta.get("directory") == self.acme.directory:
                replaces = cert_id(leaf)
            self._certificate(protocol, cloudflare, zones, replaces)
            return 0

    def _zones(self, cloudflare: Cloudflare) -> Dict[str, Zone]:
        """Each name's zone, where the token must be able to edit DNS records."""
        seen = cloudflare.zones()
        found: Dict[str, Zone] = {}
        for name in self.names:
            zone = zone_of(name, seen)
            if zone is None:
                raise Failure(f"no zone that the Cloudflare token can see holds {name}")
            if EDIT not in zone.permissions:
                raise Failure(f"the Cloudflare token can't edit DNS records in {zone.name}")
            if not zone.name_servers:
                raise Failure(f"Cloudflare names no name servers for {zone.name}")
            found[name] = zone
        return found

    def _check_token(self, cloudflare: Cloudflare, zones: Dict[str, Zone]) -> None:
        account = next((zone.account for zone in zones.values() if zone.account), None)
        status, expires = cloudflare.verify(account)
        if status != "active":
            raise Failure(f"the Cloudflare token is {status}, not active")
        if expiring(expires, self.now()):
            self.say(f"the Cloudflare token expires on {_day(expires)}: make a new one")

    def _ranges(self, cloudflare: Cloudflare) -> None:
        """Keeps Cloudflare's ranges, for the HTTPS listener's peers; a failure is said."""
        try:
            ranges = cloudflare.ranges()
        except Failure as exc:
            self.say(f"Cloudflare's ranges can't be had: {exc}")
            return
        self.state.write_json("cloudflare-ips.json", {**ranges, "fetched": _iso(self.now())})

    def _account(self, protocol: Acme) -> None:
        """The account at the directory: its key from the state, else made; its URL from
        the state, else from the CA."""
        key_name, info_name = f"account.{self.label}.key", f"account.{self.label}.json"
        data = self.state.read(key_name)
        if data is None:
            if not self.acme.agree:
                raise Failure(f"there's no account at {self.label} yet, and making one needs "
                              "agree = yes in [acme], which agrees to the CA's terms")
            key = PrivateKey.generate()
            self.state.write(key_name, der.pem("PRIVATE KEY", der.pkcs8(key)).encode("ascii"))
        else:
            blocks = der.pem_blocks(data.decode("ascii", "replace"))
            if not blocks or blocks[0][0] != "PRIVATE KEY":
                raise Failure(f"{self.state.path / key_name} isn't a PEM private key")
            key = der.private_key(blocks[0][1])
        info = self.state.read_json(info_name) or {}
        if info.get("directory") == self.acme.directory and isinstance(info.get("url"), str):
            protocol.key, protocol.kid = key, info["url"]
            return
        url, made = protocol.account(key, agree=self.acme.agree, contact=self.acme.contact)
        self.state.write_json(info_name, {
            "directory": self.acme.directory, "url": url, "terms": protocol.terms(),
            "contact": list(self.acme.contact), "created": _iso(self.now())})
        self.say(f"account at {self.label}: {'made, agreeing to ' if made else 'found; its '}"
                 f"terms {protocol.terms() or '(none named)'}")

    def _certificate(self, protocol: Acme, cloudflare: Cloudflare, zones: Dict[str, Zone],
                     replaces: Optional[str]) -> None:
        profile = self.acme.profile
        if profile is not None and profile not in protocol.profiles():
            raise Failure(f"{self.label} has no profile {profile}: it has "
                          f"{', '.join(protocol.profiles()) or 'none'}")
        self._account(protocol)
        try:
            order_url, order = protocol.order(self.names, profile=profile, replaces=replaces)
        except Problem as exc:
            if replaces is None or exc.kind != ALREADY_REPLACED:
                raise
            order_url, order = protocol.order(self.names, profile=profile)
        self.say(f"order for {', '.join(self.names)}: {order.get('status')}")
        self._authorize(protocol, cloudflare, zones, order)
        order = protocol.wait(order_url, ("ready", "valid"), _FAILED, "the order")
        key = PrivateKey.generate()
        if order.get("status") == "ready":
            order = protocol.finalize(order["finalize"], der.csr(key, self.names))
        if order.get("status") != "valid":
            order = protocol.wait(order_url, ("valid",), _FAILED, "the order")
        chain = protocol.download(order["certificate"])
        leaf = self._check(chain, key)
        meta = {"directory": self.acme.directory, "names": self.names, "profile": profile,
                "not_before": _iso(leaf.not_before), "not_after": _iso(leaf.not_after),
                "serial": leaf.serial.hex(), "issued": _iso(self.now()), "ari": None}
        self._ari(protocol, meta, leaf)
        self.state.publish_certificate(
            self.base, der.pem("PRIVATE KEY", der.pkcs8(key)).encode("ascii"),
            chain.encode("ascii"), meta)
        self.say(f"certificate for {', '.join(leaf.names)}: valid from {_day(leaf.not_before)} "
                 f"to {_day(leaf.not_after)}, in {self.state.path}; due from "
                 f"{_day(self._renewal(meta, leaf))}")

    def _authorize(self, protocol: Acme, cloudflare: Cloudflare, zones: Dict[str, Zone],
                   order: dict) -> None:
        """Each of ``order``'s authorizations that isn't valid yet, by its dns-01
        challenge; the challenges' records deleted, whatever happens."""
        thumbprint = jws.thumbprint(protocol.key)
        pending: List[Tuple[str, dict, str, str]] = []  # authorization, challenge, name, value
        for url in order.get("authorizations") or []:
            authorization = protocol.fetch(url)
            name = (authorization.get("identifier") or {}).get("value")
            if authorization.get("status") == "valid":
                self.say(f"{name}: authorized already")
                continue
            if name not in zones:
                raise Failure(f"the CA's order authorizes {name}, which wasn't asked for")
            if authorization.get("status") != "pending":
                raise Failure(f"the authorization for {name} is {authorization.get('status')}")
            challenge = next((each for each in authorization.get("challenges") or []
                              if isinstance(each, dict) and each.get("type") == "dns-01"), None)
            if challenge is None:
                raise Failure(f"the CA offers no dns-01 challenge for {name}")
            value = jws.b64(hashlib.sha256(
                f"{challenge['token']}.{thumbprint}".encode("ascii")).digest())
            pending.append((url, challenge, name, value))
        if not pending:
            return
        made: List[Tuple[Zone, dict]] = []
        try:
            for _url, _challenge, name, value in pending:
                zone, record = zones[name], f"_acme-challenge.{name}"
                for left in cloudflare.ours(zone, record):  # by a run that was stopped
                    cloudflare.delete(zone, left)
                    self.say(f"{record}: a TXT record that a run left was deleted")
                made.append((zone, cloudflare.add_txt(zone, record, value)))
            by_servers: Dict[Tuple[str, ...], Dict[str, str]] = {}
            for _url, _challenge, name, value in pending:
                by_servers.setdefault(zones[name].name_servers, {})[
                    f"_acme-challenge.{name}"] = value
            for servers, records in by_servers.items():
                waited = dns.wait_for(servers, records, port=self.dns_port,
                                      seconds=self.dns_seconds)
                self.say(f"{', '.join(records)}: written, and at {', '.join(servers)} after "
                         f"{waited:.0f} s")
            for _url, challenge, _name, _value in pending:
                protocol.post(challenge["url"], {})
            for url, _challenge, name, _value in pending:
                protocol.wait(url, ("valid",), _FAILED, f"the authorization for {name}")
                self.say(f"{name}: authorized")
        finally:
            for zone, record in made:
                try:
                    cloudflare.delete(zone, record)
                except Failure as exc:
                    self.say(f"{record.get('name')}: its TXT record couldn't be deleted ({exc});"
                             " the next run deletes it")

    def _check(self, chain: str, key: PrivateKey) -> der.Certificate:
        """The chain's first certificate, if it's for the names and the key."""
        blocks = [data for kind, data in der.pem_blocks(chain) if kind == "CERTIFICATE"]
        if not blocks:
            raise Failure("the CA's chain has no certificate")
        leaf = der.certificate(blocks[0])
        if sorted(leaf.names) != sorted(self.names):
            raise Failure(f"the CA's certificate is for {', '.join(leaf.names)}, not the "
                          "names asked for")
        if leaf.public != key.public_bytes():
            raise Failure("the CA's certificate isn't for the key that asked for it")
        return leaf
