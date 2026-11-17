"""DER, as the node's certificate needs it: written, the CSR that asks for a certificate
and the PKCS#8 of a P-256 key, as openssl writes it; read, what a certificate says of
itself (its names, dates, serial, key, and its issuer's key ID, for ARI), a CSR (for the
tests' fake CA), and a key that the state keeps; and PEM, around each.
"""

from __future__ import annotations

import base64
import re
from datetime import datetime, timezone
from typing import List, NamedTuple, Optional, Sequence, Tuple

from .p256 import PrivateKey, Signature, public_from_bytes, verify

EC_PUBLIC_KEY = "1.2.840.10045.2.1"
PRIME256V1 = "1.2.840.10045.3.1.7"
ECDSA_SHA256 = "1.2.840.10045.4.3.2"
EXTENSION_REQUEST = "1.2.840.113549.1.9.14"
SUBJECT_ALT_NAME = "2.5.29.17"
AUTHORITY_KEY_ID = "2.5.29.35"
COMMON_NAME = "2.5.4.3"

BOOLEAN, INTEGER, BIT_STRING, OCTET_STRING, OID = 0x01, 0x02, 0x03, 0x04, 0x06
UTF8_STRING, UTC_TIME, GENERALIZED_TIME = 0x0C, 0x17, 0x18
SEQUENCE, SET = 0x30, 0x31
DNS_NAME = 0x82  # a GeneralName's dNSName: [2] IMPLICIT IA5String
KEY_ID = 0x80  # an AuthorityKeyIdentifier's keyIdentifier: [0] IMPLICIT OCTET STRING


class Invalid(ValueError):
    """DER, or PEM, that isn't what it should be; the message says what."""


# Writing.

def _length(size: int) -> bytes:
    if size < 0x80:
        return bytes((size,))
    data = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes((0x80 | len(data),)) + data


def tlv(tag: int, content: bytes) -> bytes:
    return bytes((tag,)) + _length(len(content)) + content


def integer(value: int) -> bytes:
    """A non-negative INTEGER, in its fewest bytes, with a 00 before a high bit."""
    if value < 0:
        raise ValueError("only non-negative integers are written")
    return tlv(INTEGER, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def oid(dotted: str) -> bytes:
    arcs = [int(arc) for arc in dotted.split(".")]
    content = bytearray()
    for arc in [40 * arcs[0] + arcs[1], *arcs[2:]]:
        chunk = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunk.append(0x80 | (arc & 0x7F))
            arc >>= 7
        content.extend(reversed(chunk))
    return tlv(OID, bytes(content))


def sequence(*items: bytes) -> bytes:
    return tlv(SEQUENCE, b"".join(items))


def set_of(*items: bytes) -> bytes:
    return tlv(SET, b"".join(sorted(items)))


def bit_string(data: bytes) -> bytes:
    return tlv(BIT_STRING, b"\x00" + data)


def octet_string(data: bytes) -> bytes:
    return tlv(OCTET_STRING, data)


def explicit(number: int, content: bytes) -> bytes:
    """A context-specific, constructed [number]."""
    return tlv(0xA0 | number, content)


def utc_time(when: datetime) -> bytes:
    """A Time, as RFC 5280 has it: UTCTime through 2049, GeneralizedTime after."""
    when = when.astimezone(timezone.utc)
    if when.year < 2050:
        return tlv(UTC_TIME, when.strftime("%y%m%d%H%M%SZ").encode("ascii"))
    return tlv(GENERALIZED_TIME, when.strftime("%Y%m%d%H%M%SZ").encode("ascii"))


def name(common: Optional[str] = None) -> bytes:
    """A Name: empty, or of one CN."""
    if common is None:
        return sequence()
    return sequence(set_of(sequence(oid(COMMON_NAME), tlv(UTF8_STRING, common.encode()))))


def algorithm_ec() -> bytes:
    return sequence(oid(EC_PUBLIC_KEY), oid(PRIME256V1))


def spki(public: bytes) -> bytes:
    """A P-256 key's SubjectPublicKeyInfo, from its uncompressed form."""
    return sequence(algorithm_ec(), bit_string(public))


def signature(value: Signature) -> bytes:
    """An ECDSA signature as X.509 has it: SEQUENCE { INTEGER r, INTEGER s }."""
    return sequence(integer(value[0]), integer(value[1]))


def dns_names(names: Sequence[str]) -> bytes:
    """A GeneralNames of dNSNames."""
    return sequence(*(tlv(DNS_NAME, each.encode("ascii")) for each in names))


def csr(key: PrivateKey, names: Sequence[str]) -> bytes:
    """A CSR (PKCS#10) for ``names`` with ``key``: no subject, the names as its
    subjectAltName, signed with the key by ECDSA with SHA-256."""
    extensions = sequence(sequence(oid(SUBJECT_ALT_NAME), octet_string(dns_names(names))))
    attributes = explicit(0, sequence(oid(EXTENSION_REQUEST), set_of(extensions)))
    info = sequence(integer(0), name(), spki(key.public_bytes()), attributes)
    return sequence(info, sequence(oid(ECDSA_SHA256)), bit_string(signature(key.sign(info))))


def pkcs8(key: PrivateKey) -> bytes:
    """``key`` as a PrivateKeyInfo, as openssl writes it: an ECPrivateKey of version 1,
    with its public key, and without parameters, which the algorithm names."""
    inner = sequence(integer(1), octet_string(key.secret.to_bytes(32, "big")),
                     explicit(1, bit_string(key.public_bytes())))
    return sequence(integer(0), algorithm_ec(), octet_string(inner))


# Reading.

class Item(NamedTuple):
    """An element: its tag, and its content."""

    tag: int
    content: bytes


def read(data: bytes, at: int = 0) -> Tuple[Item, int]:
    """The element at ``at``, and where the next starts. Raises Invalid."""
    if at + 2 > len(data):
        raise Invalid("DER ends inside an element's header")
    tag, size = data[at], data[at + 1]
    at += 2
    if tag & 0x1F == 0x1F:
        raise Invalid("DER with a tag of more than one byte isn't read here")
    if size & 0x80:
        count = size & 0x7F
        if count == 0 or count > 4 or at + count > len(data):
            raise Invalid("DER with a length that isn't one")
        size = int.from_bytes(data[at:at + count], "big")
        at += count
    if at + size > len(data):
        raise Invalid("DER ends inside an element")
    return Item(tag, data[at:at + size]), at + size


def one(data: bytes, tag: Optional[int] = None) -> Item:
    """The one element that ``data`` is, of ``tag`` if it's given. Raises Invalid."""
    item, end = read(data)
    if end != len(data):
        raise Invalid("DER with bytes after its element")
    if tag is not None and item.tag != tag:
        raise Invalid(f"DER of tag {item.tag:#x} where {tag:#x} was wanted")
    return item


def children(content: bytes) -> List[Item]:
    items, at = [], 0
    while at < len(content):
        item, at = read(content, at)
        items.append(item)
    return items


def oid_text(item: Item) -> str:
    if item.tag != OID or not item.content:
        raise Invalid("an OBJECT IDENTIFIER was wanted")
    arcs, value = [], 0
    for byte in item.content:
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            arcs.append(value)
            value = 0
    first = min(arcs[0] // 40, 2)
    return ".".join(map(str, [first, arcs[0] - 40 * first, *arcs[1:]]))


def integer_value(item: Item) -> int:
    if item.tag != INTEGER or not item.content:
        raise Invalid("an INTEGER was wanted")
    return int.from_bytes(item.content, "big", signed=True)


def bits(item: Item) -> bytes:
    """A BIT STRING's bytes, with no unused bits."""
    if item.tag != BIT_STRING or not item.content or item.content[0] != 0:
        raise Invalid("a BIT STRING of whole bytes was wanted")
    return item.content[1:]


def time_value(item: Item) -> datetime:
    text = item.content.decode("ascii", "replace")
    try:
        if item.tag == UTC_TIME:
            when = datetime.strptime(text, "%y%m%d%H%M%SZ")
        elif item.tag == GENERALIZED_TIME:
            when = datetime.strptime(text, "%Y%m%d%H%M%SZ")
        else:
            raise Invalid("a Time was wanted")
    except ValueError:
        raise Invalid(f"a Time that isn't one: {text[:20]!r}") from None
    return when.replace(tzinfo=timezone.utc)


def ec_public(item: Item) -> bytes:
    """A SubjectPublicKeyInfo's P-256 key, uncompressed. Raises Invalid for another."""
    algorithm, key = children(item.content)
    names = [oid_text(each) for each in children(algorithm.content)]
    if names != [EC_PUBLIC_KEY, PRIME256V1]:
        raise Invalid("a key that isn't P-256's")
    data = bits(key)
    try:
        public_from_bytes(data)
    except ValueError as exc:
        raise Invalid(str(exc)) from None
    return data


def _dns_names(general_names: bytes) -> Tuple[str, ...]:
    return tuple(each.content.decode("ascii", "replace")
                 for each in children(one(general_names, SEQUENCE).content)
                 if each.tag == DNS_NAME)


class Certificate(NamedTuple):
    """What a certificate says of itself."""

    names: Tuple[str, ...]  # its subjectAltName's DNS names
    not_before: datetime
    not_after: datetime
    serial: bytes  # its serial number's content octets, as ARI takes them
    public: bytes  # its P-256 key, uncompressed, or b"" for another
    key_id: Optional[bytes]  # its issuer's key ID (authorityKeyIdentifier)
    der: bytes


def certificate(der: bytes) -> Certificate:
    """A certificate's DER, read. Raises Invalid."""
    tbs = children(one(der, SEQUENCE).content)[0]
    fields = children(tbs.content)
    first = 1 if fields and fields[0].tag == 0xA0 else 0  # its version, if it's given
    serial, validity, key_info = fields[first], fields[first + 3], fields[first + 5]
    if serial.tag != INTEGER:
        raise Invalid("a certificate without a serial number")
    not_before, not_after = (time_value(each) for each in children(validity.content))
    try:
        public = ec_public(key_info)
    except Invalid:
        public = b""
    names: Tuple[str, ...] = ()
    key_id = None
    for field in fields[first + 6:]:
        if field.tag != 0xA3:
            continue
        for extension in children(one(field.content, SEQUENCE).content):
            parts = children(extension.content)
            what, value = oid_text(parts[0]), parts[-1]
            if what == SUBJECT_ALT_NAME:
                names = _dns_names(value.content)
            elif what == AUTHORITY_KEY_ID:
                for each in children(one(value.content, SEQUENCE).content):
                    if each.tag == KEY_ID:
                        key_id = each.content
    return Certificate(names, not_before, not_after, serial.content, public, key_id, der)


class Request(NamedTuple):
    """What a CSR asks for: its names and key, and whether its signature checks."""

    names: Tuple[str, ...]
    public: bytes
    signed: bool


def request(der: bytes) -> Request:
    """A CSR's DER, read, as a CA reads it (the tests' fake). Raises Invalid."""
    info, algorithm, value = children(one(der, SEQUENCE).content)
    fields = children(info.content)
    public = ec_public(fields[2])
    names: Tuple[str, ...] = ()
    if len(fields) > 3 and fields[3].tag == 0xA0:
        for attribute in children(fields[3].content):
            kind, values = children(attribute.content)
            if oid_text(kind) != EXTENSION_REQUEST:
                continue
            for extension in children(children(values.content)[0].content):
                parts = children(extension.content)
                if oid_text(parts[0]) == SUBJECT_ALT_NAME:
                    names = _dns_names(parts[-1].content)
    r, s = (integer_value(each) for each in children(one(bits(value), SEQUENCE).content))
    signed = (oid_text(children(algorithm.content)[0]) == ECDSA_SHA256
              and verify(public_from_bytes(public), tlv(info.tag, info.content), (r, s)))
    return Request(names, public, signed)


def private_key(der: bytes) -> PrivateKey:
    """A P-256 key from its PKCS#8, as openssl or ``pkcs8`` writes it. Raises Invalid."""
    fields = children(one(der, SEQUENCE).content)
    if len(fields) < 3 or integer_value(fields[0]) != 0:
        raise Invalid("a PrivateKeyInfo of version 0 was wanted")
    if [oid_text(each) for each in children(fields[1].content)] != [EC_PUBLIC_KEY, PRIME256V1]:
        raise Invalid("a key that isn't P-256's")
    inner = children(one(fields[2].content, SEQUENCE).content) if fields[2].tag == OCTET_STRING \
        else []
    if len(inner) < 2 or integer_value(inner[0]) != 1 or inner[1].tag != OCTET_STRING:
        raise Invalid("an ECPrivateKey of version 1 was wanted")
    try:
        key = PrivateKey(int.from_bytes(inner[1].content, "big"))
    except ValueError as exc:
        raise Invalid(str(exc)) from None
    for each in inner[2:]:
        if each.tag == 0xA0 and oid_text(one(each.content)) != PRIME256V1:
            raise Invalid("an ECPrivateKey whose parameters aren't P-256's")
        if each.tag == 0xA1 and bits(one(each.content)) != key.public_bytes():
            raise Invalid("an ECPrivateKey whose public key isn't its own")
    return key


# PEM.

_PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----\s*(.*?)\s*-----END \1-----", re.DOTALL)


def pem(label: str, der: bytes) -> str:
    text = base64.b64encode(der).decode("ascii")
    lines = [text[at:at + 64] for at in range(0, len(text), 64)]
    return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"


def pem_blocks(text: str) -> List[Tuple[str, bytes]]:
    """Each PEM block in ``text``: its label and its bytes. Raises Invalid."""
    blocks = []
    for match in _PEM.finditer(text):
        try:
            data = base64.b64decode("".join(match.group(2).split()), validate=True)
        except ValueError:
            raise Invalid(f"a PEM {match.group(1)} that isn't base64") from None
        blocks.append((match.group(1), data))
    return blocks
