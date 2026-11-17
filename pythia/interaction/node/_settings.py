"""Small shared validators for node.ini's node, remote and gateway sections."""

from pathlib import Path
from typing import Dict, Sequence

OFF = "none"


class Invalid(ValueError):
    """Why the settings can't be read: where, and what's wrong there."""


def known(values: Dict[str, str], keys: Sequence[str], where: str) -> None:
    for key in values:
        if key not in keys:
            raise Invalid(f"{where} has no {key}: its keys are {listed(keys)}")


def listed(names: Sequence[str]) -> str:
    """``a``, ``a and b``, or ``a, b and c``."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def here(value: str, where: str, home: Path, *, off: bool = False) -> str:
    """A path on this node, from ``home`` if it's relative; or none, if it may be."""
    if off and value == OFF:
        return OFF
    if not value or "\n" in value:
        raise Invalid(f"{where}: give a path, on one line{', or none' if off else ''}")
    if value == "~" or value.startswith("~/"):
        return str(home / value[2:])
    try:
        path = Path(value).expanduser()
    except RuntimeError:  # ~user, of no such user
        raise Invalid(f"{where}: {value!r} names no home directory") from None
    return str(path if path.is_absolute() else home / path)
