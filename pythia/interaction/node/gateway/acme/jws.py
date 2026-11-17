"""JWS, as ACME has it (RFC 8555, section 6.2): flattened JSON, ES256, its protected header
with the request's nonce and URL, and the account's key by its JWK (RFC 7517) until the
account has a URL, then by that URL (its ``kid``); and the JWK's thumbprint (RFC 7638),
which a challenge's key authorization ends with.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Optional

from .p256 import SIZE, PrivateKey


def b64(data: bytes) -> str:
    """base64url, without padding (RFC 7515, section 2)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def jwk(key: PrivateKey) -> dict:
    """The JWK of ``key``'s public part: exactly the members that a thumbprint takes."""
    x, y = key.public
    return {"crv": "P-256", "kty": "EC", "x": b64(x.to_bytes(SIZE, "big")),
            "y": b64(y.to_bytes(SIZE, "big"))}


def thumbprint(key: PrivateKey) -> str:
    """RFC 7638's thumbprint of ``key``'s JWK: SHA-256 of its members, in order, without
    spaces."""
    return b64(hashlib.sha256(_json(jwk(key))).digest())


def sign(key: PrivateKey, url: str, nonce: str, payload: Optional[object],
         kid: Optional[str] = None) -> bytes:
    """A request's body: ``payload`` as JSON, or an empty payload for None (a POST-as-GET),
    signed with ``key`` for ``url`` and ``nonce``, naming the key by ``kid``, the account's
    URL, if it's given, else by its JWK."""
    protected = {"alg": "ES256", "nonce": nonce, "url": url}
    if kid is None:
        protected["jwk"] = jwk(key)
    else:
        protected["kid"] = kid
    head = b64(_json(protected))
    body = "" if payload is None else b64(_json(payload))
    r, s = key.sign(f"{head}.{body}".encode("ascii"))
    signature = b64(r.to_bytes(SIZE, "big") + s.to_bytes(SIZE, "big"))
    return _json({"protected": head, "payload": body, "signature": signature})
