# The node gateway's certificate keeper

The gateway belongs to the node server: its code is in `node/gateway/`, and its
settings stay in `~/.pythia/node.ini`. For now only the certificate keeper is
implemented. There is no public HTTP/TLS listener yet. Local node serving, SSH
remotes and the view's store stay in `node/`; they require no gateway settings.

## Configuration and command

```ini
[gateway]
names = public.example.org

[acme]
directory = letsencrypt-staging
agree = yes
cloudflare = ~/.pythia/cloudflare.token
```

The token file must belong to the account running the keeper, with no group or
other permissions (0600 or 0400). The existing `contact`, `profile`, `ca_file`
and `state` settings are unchanged; `node/config.py` documents them, and delegates
the gateway schema to `gateway/config.py`.

```sh
python3 -m pythia.interaction.node.gateway.acme --status
python3 -m pythia.interaction.node.gateway.acme
```

Use `--config FILE` or `PYTHIA_NODE_CONFIG` as for the node. A timer can run the
second command twice a day; `--force` renews early. Only the keeper talks to the
CA and Cloudflare. A future public listener must not hold the Cloudflare token
or the ACME account key, or read this private state directory: deployment of its
limited certificate material is a separate, still unimplemented step.

## Migration from `node/acme/`

- Prefer `[gateway]` to the old `[https]` section. The old spelling is accepted
  as an alias, with the same validation; do not give both.
- Update timers to the command above. The old `python3 -m
  pythia.interaction.node.acme` forwards to it and prints a migration notice.
- Keep the existing state directory: the default is still
  `~/.pythia/node/acme/`, and an explicit `[acme] state` is unchanged. Account
  filenames and the DNS-record marker (`pythia-node acme`) are unchanged, so
  accounts are reused and old challenge records can still be cleaned up.
- A normal run imports a valid legacy flat certificate into the generation
  layout below, without an ACME order or a changed ARI renewal time. `--status`
  reads either layout without changing it. A mismatched legacy key/certificate
  is not reported healthy and is replaced on a normal run.

This source extraction does not edit any installed `node.ini`, timer, token file
or live state. No manual state-directory move is needed.

## Atomic certificate generations

Private state is 0700; files are 0600. `NAME.current` is an atomically replaced
JSON pointer to a private generation directory. Each generation contains
`NAME.key`, `NAME.pem` and `NAME.json` (metadata, including ARI). The keeper
writes and syncs all three before publishing the pointer.

Readers must call `State.certificate(NAME)` **once** and read every file through
that snapshot, rather than resolving the pointer separately for the key and
chain. Stored pairs are checked before being reported healthy. ARI-only updates
atomically replace the snapshot's metadata without changing its key or chain.

Legacy flat files are retained but are no longer updated after migration. Old
generations and interrupted, unpublished generations are retained too, allowing
pinned readers and rollback; automatic garbage collection is not implemented.

## The local transport

`node/unix.py` serves protocol 1 on `--socket PATH`, admitting the node's UID and
explicit `--allow-user` UIDs by Linux peer credentials. Its present clients are
the Rust prototype's probe and the tests; the future gateway can use it without
owning the node's files. This mode currently replaces the loopback HTTP listener;
serving both in one process is separate work. ACME does not use this socket.

Clients negotiate concurrency and optional binary responses in their greeting.
With `"binary": true`, the node echoes that capability and returns raw bodies as
base64 in `raw`, or null for text. A client must check the capability echo; older
nodes ignore unknown greeting fields. Without negotiation, a binary route is
refused with 502 rather than silently returning an empty body. Shutdown closes
existing sessions and their remote processes before removing the socket.
