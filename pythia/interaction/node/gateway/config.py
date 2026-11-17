"""The gateway's sections of the shared node.ini: [gateway] names and [acme].

The node's parser dispatches here; no ACME client or listener is imported by it.
[https] remains an alias of [gateway] for settings written before the extraction.
The private state default stays ~/.pythia/node/acme so accounts are not recreated.
"""

import re
import socket
from pathlib import Path
from typing import Dict, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from .._settings import Invalid, here, known

GATEWAY_KEYS = ("names",)
ACME_KEYS = ("directory", "agree", "cloudflare", "contact", "profile", "ca_file", "state")
# The directories that [acme] directory names, by their names.
DIRECTORIES = {
    "letsencrypt": "https://acme-v02.api.letsencrypt.org/directory",
    "letsencrypt-staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
}
MAX_NAMES = 10
MAX_NAME = 253
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_MAILTO = re.compile(r"mailto:[^\s@,;]+@[^\s@,;]+\Z")


class Gateway(NamedTuple):
    """``[gateway]``: the node gateway's public names."""

    names: Tuple[str, ...]


class Acme(NamedTuple):
    """``[acme]``: how the certificate is got, its paths as this node's."""

    directory: str  # the directory's URL
    cloudflare: str  # the token's file
    state: str
    agree: bool = False
    contact: Tuple[str, ...] = ()
    profile: Optional[str] = None
    ca_file: Optional[str] = None


def gateway(values: Dict[str, str], where: str, hostname: Optional[str] = None) -> Gateway:
    """[gateway]'s settings: the certificate's names, none holding ``hostname``."""
    known(values, GATEWAY_KEYS, where)
    if "names" not in values:
        raise Invalid(f"{where}: give names = NAME ..., the names of the gateway's certificate")
    return Gateway(_names(values["names"], f"{where} names",
                          socket.gethostname() if hostname is None else hostname))


def _names(value: str, where: str, hostname: str) -> Tuple[str, ...]:
    names = value.split()
    if not names:
        raise Invalid(f"{where}: give a name, or up to {MAX_NAMES}")
    if len(names) > MAX_NAMES:
        raise Invalid(f"{where}: give {MAX_NAMES} names at most")
    # This machine's name, which no label may hold: its first part, as a hostname has it.
    short = hostname.strip().lower().split(".")[0]
    for at, name in enumerate(names):
        problem = _name_problem(name)
        if problem is not None:
            raise Invalid(f"{where}: {name[:80]!r} {problem}")
        if short and any(short in label for label in name.split(".")):
            raise Invalid(f"{where}: {name!r} holds this machine's hostname, which stays "
                          "out of DNS: give a name without it")
        if name in names[:at]:
            raise Invalid(f"{where}: {name} is given twice")
    return tuple(names)


def _name_problem(name: str) -> Optional[str]:
    """Why ``name`` isn't a name that the certificate takes, or None."""
    if not name.isascii():
        return "isn't ASCII: give an IDN by its xn-- form"
    if name != name.lower():
        return "isn't in lowercase"
    if name.startswith("*"):
        return "is a wildcard, which the gateway's certificate doesn't take"
    if name.endswith("."):
        return "ends with a dot: give it without"
    if len(name) > MAX_NAME:
        return f"is longer than {MAX_NAME} characters"
    labels = name.split(".")
    if len(labels) < 2:
        return "isn't a domain's name, of two labels or more"
    for label in labels:
        if not _LABEL.match(label):
            return (f"has a label, {label[:70]!r}, that isn't 1 to 63 letters, digits and "
                    "'-', from a letter or a digit to one")
    if labels[-1].isdigit():
        return "is an address, not a name"
    return None


def acme(values: Dict[str, str], where: str, home: Path) -> Acme:
    """[acme]'s settings."""
    known(values, ACME_KEYS, where)
    for key, what in (("directory", "letsencrypt, letsencrypt-staging or a directory's "
                                    "https:// URL"),
                      ("cloudflare", "the file of a Cloudflare API token")):
        if key not in values:
            raise Invalid(f"{where}: give {key} = ..., {what}")
    agree = values.get("agree")
    if agree is not None and agree != "yes":
        raise Invalid(f"{where} agree: give yes, which agrees to the CA's terms")
    contact = tuple(values.get("contact", "").split())
    for each in contact:
        if not _MAILTO.match(each):
            raise Invalid(f"{where} contact: {each[:80]!r} isn't a mailto:ADDRESS")
    profile = values.get("profile")
    if profile is not None and not _PROFILE.match(profile):
        raise Invalid(f"{where} profile: {profile[:80]!r} isn't a profile's name")
    return Acme(
        directory=_directory(values["directory"], f"{where} directory"),
        cloudflare=here(values["cloudflare"], f"{where} cloudflare", home),
        state=(here(values["state"], f"{where} state", home) if "state" in values
               else str(home / ".pythia" / "node" / "acme")),
        agree=agree == "yes", contact=contact, profile=profile,
        ca_file=(here(values["ca_file"], f"{where} ca_file", home) if "ca_file" in values
                 else None))


def _directory(value: str, where: str) -> str:
    """A directory's URL: one that the settings name, or one given, by https://, or by
    http:// on 127.0.0.1."""
    if value in DIRECTORIES:
        return DIRECTORIES[value]
    try:
        parts = urlsplit(value)
        port = parts.port  # force malformed port syntax to be rejected here
        if (parts.scheme == "https" and parts.hostname) or (
                parts.scheme == "http" and parts.hostname == "127.0.0.1"):
            if (not any(char.isspace() for char in value) and not parts.username
                    and not parts.password and not parts.fragment
                    and (port is None or 1 <= port <= 65535)):
                return value
    except ValueError:
        pass
    raise Invalid(f"{where}: {value[:80]!r}: give {', '.join(DIRECTORIES)}, or the "
                  "https:// URL of a CA's directory")
