"""The node's certificate, from an ACME CA such as Let's Encrypt, by DNS-01 challenges
written through Cloudflare's DNS API: ``python3 -m pythia.interaction.node.gateway.acme``
(``__main__.py``), which a timer runs twice a day, and which gets a certificate when
there's none or it's due, and else does nothing (``run.py``).

What it needs is in the node's settings, ``~/.pythia/node.ini`` (``../../config.py`` and ``../config.py``):
``[gateway] names``, the certificate's names; and ``[acme]``, the CA's directory, your
agreement to its terms, and the file of a Cloudflare API token that can read each name's
zone and edit its DNS records. What it keeps is in ``[acme] state``,
``~/.pythia/node/acme/`` by default (``state.py``): the account's key, the certificate,
its key, and what's known of them, kept private to the keeper, not shared with the
public listener. ``../README.md`` describes migration and atomic certificate generations.

It uses the standard library alone: HTTPS by http.client and ssl, IPv4's addresses first
(``client.py``); ECDSA on P-256 in Python's integers, with RFC 6979's nonces and blinding,
since the standard library has no public-key cryptography (``p256.py``); DER, for the CSR,
the keys and what a certificate says (``der.py``); JWS (``jws.py``); ACME itself and ARI
(``protocol.py``); Cloudflare's API (``cloudflare.py``); and TXT queries to a zone's own
name servers, to see a challenge's record before the CA does (``dns.py``).

This machine's addresses and its hostname are never put in DNS: the only records that it
writes are TXT records under ``_acme-challenge.``, each with the same comment, which it
deletes; and the settings refuse a name that holds the hostname.
"""
