"""The node server's public edge, separate from its pages and local transports.

For now, the certificate keeper is implemented: ``python3 -m
pythia.interaction.node.gateway.acme``. It reads [gateway] and [acme] in the
shared node.ini, renews by DNS-01, and keeps private state. It is a separate
process from the future public listener: that listener must never receive
the Cloudflare token or the ACME account key. No public listener is built yet.
"""
