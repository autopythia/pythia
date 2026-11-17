"""ACME (RFC 8555), as a client of one CA's directory: its nonces, an account's signed
requests, with a ``badNonce`` tried again once; an order, its authorizations, polls, and
its certificate; and ARI, the CA's renewal information (RFC 9773).
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Collection, Dict, List, Optional, Sequence, Tuple

from . import jws
from .client import Client, Failure, Response
from .p256 import PrivateKey

ERROR = "urn:ietf:params:acme:error:"
BAD_NONCE = ERROR + "badNonce"
ALREADY_REPLACED = ERROR + "alreadyReplaced"
JOSE = "application/jose+json"
PEM_CHAIN = "application/pem-certificate-chain"
# How long a poll waits for an authorization or an order, and how long between its asks.
POLL_SECONDS = 180.0
WAIT_SECONDS = 2.0
MAX_WAIT_SECONDS = 30.0
# How long ARI's answer holds, unless its Retry-After says: as Let's Encrypt asks.
ARI_SECONDS = 6 * 3600.0


class Problem(Failure):
    """A CA's problem document (RFC 7807), as a sentence."""

    def __init__(self, status: int, kind: str, detail: str, sub: Sequence[str] = ()) -> None:
        self.status, self.kind, self.detail = status, kind, detail
        short = kind[len(ERROR):] if kind.startswith(ERROR) else kind or "an error"
        more = "".join(f"; {each}" for each in sub)
        super().__init__(f"the CA refused ({short}, status {status}): "
                         f"{detail.rstrip('.') or 'it says no more'}{more}")


def problem(answer: Response) -> Problem:
    try:
        value = answer.json()
    except Failure:
        value = None
    if not isinstance(value, dict):
        return Problem(answer.status, "", answer.body[:200].decode("utf-8", "replace"))
    sub = [f"{(each.get('identifier') or {}).get('value', '?')}: {each.get('detail', '')}"
           for each in value.get("subproblems") or [] if isinstance(each, dict)]
    return Problem(answer.status, str(value.get("type", "")), str(value.get("detail", "")),
                   sub)


def seconds_after(answer: Response, default: float, *, low: float = 1.0,
                  high: float = MAX_WAIT_SECONDS) -> float:
    """What Retry-After says, in seconds, from ``low`` to ``high``; else ``default``."""
    value = (answer.header("Retry-After") or "").strip()
    seconds: Optional[float] = None
    if value.isdigit():
        seconds = float(value)
    elif value:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            seconds = None
    return default if seconds is None else min(max(seconds, low), high)


def parse_time(text: object) -> Optional[datetime]:
    """An RFC 3339 time, as ACME's JSON has it; None for what isn't one."""
    if not isinstance(text, str):
        return None
    # Split the fraction from the zone before shortening it for Python 3.9/3.10.
    # Gathering every digit after '.' also gathers the offset and loses its sign.
    found = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:\.([0-9]+))?([Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", text.strip())
    if found is None:
        return None
    head, fraction, zone = found.groups()
    text = head.upper() + (f".{(fraction + '000000')[:6]}" if fraction else "")
    text += "+00:00" if zone.lower() == "z" else zone
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when


class Acme:
    """A client of the CA whose directory is at ``url``."""

    def __init__(self, url: str, client: Client) -> None:
        self.url = url
        self.client = client
        self.key: Optional[PrivateKey] = None
        self.kid: Optional[str] = None  # the account's URL, once it's known
        self._directory: Optional[dict] = None
        self._nonce: Optional[str] = None

    def directory(self) -> dict:
        if self._directory is None:
            answer = self.client.request("GET", self.url)
            value = answer.json() if answer.status == 200 else None
            if not isinstance(value, dict) or not all(
                    isinstance(value.get(key), str) for key in ("newNonce", "newAccount",
                                                                "newOrder")):
                raise Failure(f"{self.url} isn't an ACME directory (status {answer.status})")
            self._directory = value
        return self._directory

    def meta(self) -> dict:
        meta = self.directory().get("meta")
        return meta if isinstance(meta, dict) else {}

    def terms(self) -> Optional[str]:
        terms = self.meta().get("termsOfService")
        return terms if isinstance(terms, str) else None

    def profiles(self) -> List[str]:
        profiles = self.meta().get("profiles")
        return sorted(profiles) if isinstance(profiles, dict) else []

    def _fresh_nonce(self) -> str:
        url = self.directory()["newNonce"]
        for method in ("HEAD", "GET"):
            nonce = self.client.request(method, url).header("Replay-Nonce")
            if nonce:
                return nonce
        raise Failure("the CA gives no nonce")

    def post(self, url: str, payload: Optional[object], *,
             accept: Optional[str] = None) -> Response:
        """A signed request, by the account's key: ``payload``, or None for a POST-as-GET.
        Raises Problem for the CA's refusal; a ``badNonce`` is tried again once."""
        if self.key is None:
            raise Failure("no account key to sign with")
        for attempt in range(2):
            nonce = self._nonce or self._fresh_nonce()
            self._nonce = None
            body = jws.sign(self.key, url, nonce, payload, self.kid)
            headers = [("Content-Type", JOSE)] + ([("Accept", accept)] if accept else [])
            answer = self.client.request("POST", url, body, headers)
            self._nonce = answer.header("Replay-Nonce")
            if answer.status < 400:
                return answer
            refused = problem(answer)
            if refused.kind != BAD_NONCE or attempt:
                raise refused
        raise AssertionError("unreachable")

    def fetch(self, url: str) -> dict:
        """An object, by a POST-as-GET."""
        value = self.post(url, None).json()
        if not isinstance(value, dict):
            raise Failure(f"the CA's answer at {url} isn't an object")
        return value

    def account(self, key: PrivateKey, *, agree: bool,
                contact: Sequence[str] = ()) -> Tuple[str, bool]:
        """The account of ``key``: made, agreeing to the terms, if ``agree``, else found;
        its URL, and whether it was made now."""
        self.key, self.kid = key, None
        payload: Dict[str, object] = {"onlyReturnExisting": True}
        if agree:
            payload = {"termsOfServiceAgreed": True}
            if contact:
                payload["contact"] = list(contact)
        answer = self.post(self.directory()["newAccount"], payload)
        url = answer.header("Location")
        if not url:
            raise Failure("the CA named no account")
        self.kid = url
        return url, answer.status == 201

    def order(self, names: Sequence[str], *, profile: Optional[str] = None,
              replaces: Optional[str] = None) -> Tuple[str, dict]:
        """A new order for ``names``: its URL, and the order."""
        payload: Dict[str, object] = {
            "identifiers": [{"type": "dns", "value": name} for name in names]}
        if profile is not None:
            payload["profile"] = profile
        if replaces is not None:
            payload["replaces"] = replaces
        answer = self.post(self.directory()["newOrder"], payload)
        url, value = answer.header("Location"), answer.json()
        if not url or not isinstance(value, dict):
            raise Failure("the CA's order has no URL")
        return url, value

    def wait(self, url: str, done: Collection[str], failed: Collection[str],
             what: str) -> dict:
        """Polls the object at ``url`` until its status is one of ``done``; raises Failure
        for one of ``failed``, or after ``POLL_SECONDS``."""
        deadline = time.monotonic() + POLL_SECONDS
        while True:
            answer = self.post(url, None)
            value = answer.json()
            status = value.get("status") if isinstance(value, dict) else None
            if status in done:
                return value
            if status in failed:
                raise Failure(f"{what} is {status}: {_why(value)}")
            if time.monotonic() >= deadline:
                raise Failure(f"{what} is still {status} after {POLL_SECONDS:g} s")
            time.sleep(seconds_after(answer, WAIT_SECONDS))

    def finalize(self, url: str, csr: bytes) -> dict:
        value = self.post(url, {"csr": jws.b64(csr)}).json()
        if not isinstance(value, dict):
            raise Failure("the CA's answer to the CSR isn't an order")
        return value

    def download(self, url: str) -> str:
        answer = self.post(url, None, accept=PEM_CHAIN)
        return answer.body.decode("ascii", "replace")

    def renewal_info(self, cert_id: str) -> Optional[Tuple[datetime, datetime, float]]:
        """ARI's window for the certificate ``cert_id`` names, and how many seconds until
        it's asked again; None if the CA has no renewal information."""
        url = self.directory().get("renewalInfo")
        if not isinstance(url, str):
            return None
        answer = self.client.request("GET", url.rstrip("/") + "/" + cert_id)
        if answer.status != 200:
            raise problem(answer)
        value = answer.json()
        window = value.get("suggestedWindow") if isinstance(value, dict) else None
        start = parse_time(window.get("start")) if isinstance(window, dict) else None
        end = parse_time(window.get("end")) if isinstance(window, dict) else None
        if start is None or end is None or end < start:
            raise Failure("the CA's renewal information has no window")
        return start, end, seconds_after(answer, ARI_SECONDS, low=60.0, high=86400.0)


def _why(value: object) -> str:
    """Why an authorization or an order failed, by its challenges' errors or its own."""
    if not isinstance(value, dict):
        return "the CA says no more"
    errors = [each.get("error") for each in value.get("challenges") or []
              if isinstance(each, dict) and isinstance(each.get("error"), dict)]
    if isinstance(value.get("error"), dict):
        errors.append(value["error"])
    said = [str(error.get("detail") or error.get("type") or "") for error in errors]
    return "; ".join(each.rstrip(".") for each in said if each) or "the CA says no more"
