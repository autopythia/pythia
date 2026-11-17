"""ECDSA on NIST P-256 with SHA-256 (ES256), in Python's integers: the ACME account's
signatures and the certificate's CSR, since the standard library has no public-key
cryptography.

A signature's nonce comes from the key and the message alone, by RFC 6979, so that no
randomness can fail it; and each signature is checked before it's returned, so that no
wrong one is ever sent. Python's integers aren't constant-time, so a scalar
multiplication works on the scalar plus a random multiple of the group's order, by a
Montgomery ladder over a fixed number of bits, and an inversion on its value times a
random factor: the result is the same, and its timing doesn't follow the key or the nonce
(blinding). Random sleeps wouldn't do as much: averaging takes them away. It signs a few
requests a run, and a CSR a renewal, on this host.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Iterator, Optional, Tuple

# The curve, y^2 = x^3 + Ax + B over the integers mod P, and its base point G, of prime order
# N, which every point but infinity has (SEC 2, FIPS 186-4).
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)
# The bytes of a coordinate, a scalar, and each half of a signature.
SIZE = 32
# The random multiple of N that a scalar is blinded by, in bits.
BLIND_BITS = 64
# The ladder's steps: every bit that a blinded scalar can have.
_STEPS = N.bit_length() + BLIND_BITS + 1

# A point: its coordinates, or None, the point at infinity.
Point = Optional[Tuple[int, int]]
Signature = Tuple[int, int]  # (r, s)


def on_curve(point: Point) -> bool:
    if point is None:
        return True
    x, y = point
    return 0 <= x < P and 0 <= y < P and (y * y - x * x * x - A * x - B) % P == 0


def _add(one: Point, other: Point) -> Point:
    if one is None:
        return other
    if other is None:
        return one
    (x1, y1), (x2, y2) = one, other
    if x1 == x2:
        return None if (y1 + y2) % P == 0 else _double(one)
    slope = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (slope * slope - x1 - x2) % P
    return x3, (slope * (x1 - x3) - y1) % P


def _double(point: Point) -> Point:
    if point is None or point[1] == 0:
        return None
    x, y = point
    slope = (3 * x * x + A) * pow(2 * y, -1, P) % P
    x3 = (slope * slope - 2 * x) % P
    return x3, (slope * (x - x3) - y) % P


def multiply(scalar: int, point: Point = G) -> Point:
    """``scalar`` times ``point``: by a Montgomery ladder over every bit of the scalar plus a
    random multiple of N, which adds nothing to the result, so that the ladder's steps are
    the same in number for every scalar, and their values don't follow it."""
    blinded = scalar % N + N * (1 + secrets.randbits(BLIND_BITS))
    low, high = None, point  # high is low plus point, throughout
    for bit in range(_STEPS, -1, -1):
        if (blinded >> bit) & 1:
            low, high = _add(low, high), _double(high)
        else:
            low, high = _double(low), _add(low, high)
    return low


def _inverse(value: int) -> int:
    """``value``'s inverse mod N, through ``value`` times a random factor, so that the
    inversion's time doesn't follow ``value``."""
    factor = 1 + secrets.randbelow(N - 1)
    return pow(value * factor % N, -1, N) * factor % N


def _digest(message: bytes) -> bytes:
    return hashlib.sha256(message).digest()


def nonces(secret: int, digest: bytes) -> Iterator[int]:
    """RFC 6979's nonces (section 3.2) for key ``secret`` and a message's SHA-256
    ``digest``, by HMAC-SHA-256, in order: the first, then the next for each that a
    signature couldn't use."""
    def mac(key: bytes, data: bytes) -> bytes:
        return hmac.new(key, data, hashlib.sha256).digest()

    private = secret.to_bytes(SIZE, "big")
    message = (int.from_bytes(digest, "big") % N).to_bytes(SIZE, "big")
    value, key = b"\x01" * 32, b"\x00" * 32
    key = mac(key, value + b"\x00" + private + message)
    value = mac(key, value)
    key = mac(key, value + b"\x01" + private + message)
    value = mac(key, value)
    while True:
        value = mac(key, value)  # one block is all of a P-256 scalar's 256 bits
        candidate = int.from_bytes(value, "big")
        if 1 <= candidate < N:
            yield candidate
        key = mac(key, value + b"\x00")
        value = mac(key, value)


def public_from_bytes(data: bytes) -> Tuple[int, int]:
    """A public key, from its uncompressed form: 04, then x and y, 32 bytes each."""
    if len(data) != 1 + 2 * SIZE or data[0] != 4:
        raise ValueError("a P-256 public key is 65 bytes, from 04")
    point = (int.from_bytes(data[1:1 + SIZE], "big"), int.from_bytes(data[1 + SIZE:], "big"))
    if not on_curve(point):
        raise ValueError("the point isn't on P-256")
    return point


def public_bytes(point: Tuple[int, int]) -> bytes:
    """A public key's uncompressed form: 04, then x and y, 32 bytes each."""
    return b"\x04" + point[0].to_bytes(SIZE, "big") + point[1].to_bytes(SIZE, "big")


def verify(public: Point, message: bytes, signature: Signature) -> bool:
    """Whether ``signature`` is ``public``'s on ``message``, by ECDSA with SHA-256."""
    r, s = signature
    if public is None or not on_curve(public) or not (1 <= r < N and 1 <= s < N):
        return False
    z = int.from_bytes(_digest(message), "big")
    w = pow(s, -1, N)
    point = _add(multiply(z * w % N), multiply(r * w % N, public))
    return point is not None and point[0] % N == r


class PrivateKey:
    """A P-256 key: its secret, from 1 to N - 1, and its public point."""

    def __init__(self, secret: int) -> None:
        if not 1 <= secret < N:
            raise ValueError("a P-256 key's secret is from 1 to N - 1")
        self.secret = secret
        self.public = multiply(secret)

    @classmethod
    def generate(cls) -> "PrivateKey":
        return cls(1 + secrets.randbelow(N - 1))

    def public_bytes(self) -> bytes:
        return public_bytes(self.public)

    def sign(self, message: bytes) -> Signature:
        """An ECDSA signature on ``message``, with SHA-256, checked before it's returned."""
        digest = _digest(message)
        z = int.from_bytes(digest, "big")
        for k in nonces(self.secret, digest):
            r = multiply(k)[0] % N
            if r == 0:
                continue
            s = _inverse(k) * (z + r * self.secret) % N
            if s == 0:
                continue
            if not verify(self.public, message, (r, s)):
                raise RuntimeError("a P-256 signature didn't check, so it isn't used")
            return r, s
        raise AssertionError("unreachable: RFC 6979's nonces never end")

    def __repr__(self) -> str:  # never the secret
        return f"PrivateKey(public={self.public_bytes().hex()[:18]}...)"
