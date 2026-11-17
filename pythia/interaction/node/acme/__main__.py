"""Compatibility entry point for timers installed before the gateway extraction."""

import sys

from ..gateway.acme.__main__ import main


if __name__ == "__main__":
    print("acme: the command has moved to python3 -m "
          "pythia.interaction.node.gateway.acme; update this timer.", file=sys.stderr)
    sys.exit(main())
