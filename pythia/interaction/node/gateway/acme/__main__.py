"""``python3 -m pythia.interaction.node.gateway.acme``: the node's certificate, got or renewed if
it's due, by the settings' ``[gateway]`` and ``[acme]`` (``config.py``). A timer runs it
twice a day, and you, by hand: ``--status`` says how the certificate stands, from what's
kept alone, and ``--force`` renews one that isn't due.

Each line that it says starts with ``acme:``. It exits with 0; 1 when it fails, or
``--status`` finds no certificate; 2 for settings that aren't right.
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from ... import config
from ...contexts import shown_path
from .client import Failure
from .run import Run

PROG = "python3 -m pythia.interaction.node.gateway.acme"


def say(text: str) -> None:
    print(f"acme: {text}", flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description=(
        "Get the node's certificate, or renew it if it's due, from the ACME CA that "
        "node.ini's [acme] names, for [gateway] names, by DNS-01 challenges written through "
        "Cloudflare's DNS API."), epilog=(
        "pythia/interaction/node/config.py says what [gateway] and [acme] take, and "
        "pythia/interaction/node/gateway/acme/ what a run does."))
    parser.add_argument("--config", metavar="FILE", default=None, help=(
        f"the settings to read, in place of ~/.pythia/node.ini (default: ${config.ENV}, "
        "else ~/.pythia/node.ini)"))
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--force", action="store_true", help=(
        "renew the certificate even if it isn't due"))
    what.add_argument("--status", action="store_true", help=(
        "say how the certificate stands, from what's kept alone, and change nothing"))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = config.read(args.config)
    except config.Invalid as exc:
        say(f"{exc}.")
        return 2
    where = shown_path(settings.path) if settings.path else "node.ini"
    missing = [section for section, value in (("[gateway] names", settings.gateway),
                                              ("[acme]", settings.acme)) if value is None]
    if missing:
        say(f"{where} has no {' and no '.join(missing)}: pythia/interaction/node/config.py "
            "says what they take.")
        return 2
    try:
        run = Run(settings, say=say)
        return run.status() if args.status else run.run(force=args.force)
    except Failure as exc:
        say(f"{str(exc).rstrip('.')}.")
        return 1
    except KeyboardInterrupt:
        say("stopped.")
        return 130
    except OSError as exc:
        say(f"the private state or token can't be read or written: {exc.strerror or exc}.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
