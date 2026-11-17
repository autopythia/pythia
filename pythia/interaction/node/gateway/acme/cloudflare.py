"""Cloudflare's API, as the node's certificate needs it: the zones that the token can see,
and its permissions there; the token's own check; Cloudflare's address ranges, for the
HTTPS listener's peers; and the TXT records of DNS-01's challenges.

The only records that it writes are TXT records under ``_acme-challenge.``, each with the
comment ``MARK``, and the only ones that it deletes are those, so that no bug of its can
put an address of this host, or its name, in DNS. The token goes in a request's
Authorization header alone, never in what's said.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import quote, urlencode

from .client import Client, Failure

API = "https://api.cloudflare.com/client/v4"
# The comment of every record that it writes, by which a later run finds what an earlier one
# left: the same for every node, so that it names none.
MARK = "pythia-node acme"
PREFIX = "_acme-challenge."
EDIT = "#dns_records:edit"
TTL = 60
PAGE = 50
# How long before the token's expiry a run says so.
WARN_DAYS = 30


class Zone(NamedTuple):
    id: str
    name: str
    name_servers: Tuple[str, ...]
    account: Optional[str]
    permissions: Tuple[str, ...]


def zone_of(name: str, zones: Sequence[Zone]) -> Optional[Zone]:
    """The zone that holds ``name``: the longest that it's in."""
    held = [zone for zone in zones if name == zone.name or name.endswith("." + zone.name)]
    return max(held, key=lambda zone: len(zone.name), default=None)


def _is_ours(record: dict) -> bool:
    return (record.get("type") == "TXT" and record.get("comment") == MARK
            and str(record.get("name", "")).startswith(PREFIX))


def txt_value(content: str) -> str:
    """A TXT record's content as Cloudflare gives it, without the quotes around it."""
    content = content.strip()
    if len(content) >= 2 and content[0] == content[-1] == '"':
        return content[1:-1]
    return content


class Cloudflare:
    def __init__(self, token: str, client: Client, api: str = API) -> None:
        self._token = token
        self.client = client
        self.api = api.rstrip("/")

    def __repr__(self) -> str:  # never the token
        return f"Cloudflare({self.api})"

    def _call(self, method: str, path: str, body: Optional[dict] = None,
              query: Optional[dict] = None) -> Tuple[object, dict]:
        url = self.api + path + (f"?{urlencode(query)}" if query else "")
        headers = [("Authorization", f"Bearer {self._token}")]
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers.append(("Content-Type", "application/json"))
        answer = self.client.request(method, url, data, headers)
        value = answer.json()
        if not isinstance(value, dict) or not value.get("success"):
            errors = value.get("errors") if isinstance(value, dict) else None
            said = "; ".join(f"{each.get('message')} ({each.get('code')})"
                             for each in errors or [] if isinstance(each, dict))
            raise Failure(f"Cloudflare's API refused {method} {path}: "
                          f"{said or f'status {answer.status}'}")
        return value.get("result"), value.get("result_info") or {}

    def zones(self) -> List[Zone]:
        """The zones that the token can see, each with the permissions that it has there."""
        found: List[Zone] = []
        page = 1
        while True:
            result, info = self._call("GET", "/zones", query={"per_page": PAGE, "page": page})
            for each in result if isinstance(result, list) else []:
                account = each.get("account") or {}
                found.append(Zone(str(each.get("id")), str(each.get("name")),
                                  tuple(each.get("name_servers") or ()),
                                  account.get("id") if isinstance(account, dict) else None,
                                  tuple(each.get("permissions") or ())))
            if page >= int(info.get("total_pages") or 1):
                return found
            page += 1

    def verify(self, account: Optional[str]) -> Tuple[str, Optional[datetime]]:
        """The token's status, and when it expires, if it does: as a user's token, else as
        ``account``'s."""
        try:
            result, _info = self._call("GET", "/user/tokens/verify")
        except Failure:
            if account is None:
                raise
            result, _info = self._call("GET", f"/accounts/{quote(account)}/tokens/verify")
        status = str(result.get("status")) if isinstance(result, dict) else "unknown"
        expires = result.get("expires_on") if isinstance(result, dict) else None
        when = None
        if isinstance(expires, str):
            try:
                when = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            except ValueError:
                when = None
        return status, when

    def ranges(self) -> Dict[str, List[str]]:
        """Cloudflare's address ranges, from which it reaches an origin."""
        result, _info = self._call("GET", "/ips")
        if not isinstance(result, dict):
            raise Failure("Cloudflare's ranges aren't what they should be")
        return {"ipv4": list(result.get("ipv4_cidrs") or []),
                "ipv6": list(result.get("ipv6_cidrs") or [])}

    def add_txt(self, zone: Zone, name: str, value: str) -> dict:
        """A TXT record of ``value`` at ``name``, which is under ``_acme-challenge.``, with
        the comment ``MARK``: the record, as Cloudflare made it."""
        if not name.startswith(PREFIX):
            raise Failure(f"{name} isn't a challenge's name, so no record is written there")
        result, _info = self._call("POST", f"/zones/{quote(zone.id)}/dns_records", {
            "type": "TXT", "name": name, "content": f'"{value}"', "ttl": TTL,
            "comment": MARK})
        if not isinstance(result, dict) or not _is_ours(result):
            # Without its comment, no later run would know it as one of ours: it goes now.
            if isinstance(result, dict) and result.get("id") and result.get("name") == name \
                    and result.get("type") == "TXT":
                self._call("DELETE", f"/zones/{quote(zone.id)}/dns_records/"
                           f"{quote(str(result['id']))}")
            raise Failure(f"Cloudflare made a record at {name} that isn't the one asked for "
                          "(a TXT record, with its comment), so it was deleted")
        return result

    def ours(self, zone: Zone, name: str) -> List[dict]:
        """The TXT records at ``name`` that a run made: those with the comment ``MARK``."""
        result, _info = self._call("GET", f"/zones/{quote(zone.id)}/dns_records",
                                   query={"type": "TXT", "name": name, "per_page": 100})
        return [each for each in result if isinstance(each, dict) and _is_ours(each)] \
            if isinstance(result, list) else []

    def delete(self, zone: Zone, record: dict) -> None:
        """Deletes ``record``, which is one that a run made, and no other."""
        if not _is_ours(record):
            raise Failure(f"the record at {record.get('name')} isn't one that a run made, "
                          "so it stays")
        self._call("DELETE", f"/zones/{quote(zone.id)}/dns_records/{quote(str(record['id']))}")


def expiring(when: Optional[datetime], now: datetime) -> bool:
    return when is not None and (when - now).total_seconds() < WARN_DAYS * 86400


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
