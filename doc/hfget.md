# Download files from the Hugging Face Hub

Run `python3 -m pythia.tools.hfget` from the checkout or with Pythia installed.
It downloads files from a model, dataset, or Space into an ordinary directory;
it does not load models, execute repository code, or require a Pythia session.
The downloader uses only the Python standard library: no `huggingface_hub`,
Git, Git LFS, or Xet client.

```sh
# Fetch one file from a model (the default repo type).
python3 -m pythia.tools.hfget openai-community/gpt2 --file config.json --out ./gpt2

# List the commit, paths and sizes first. Remove --dry-run to download.
python3 -m pythia.tools.hfget HuggingFaceSwarms/SmolTalkBench --repo-type dataset \
    --include 'gold/*.parquet' --out ./SmolTalkBench --dry-run
```

Without a filter it downloads **all** files at the chosen revision. Use
`--file` for exact paths (repeatable), or `--include` and `--exclude` for
shell-style patterns. A Hub repository URL can supply the type and revision,
e.g. `https://huggingface.co/datasets/OWNER/NAME/tree/TAG`. `--revision` takes
a branch, tag, or commit; the default is `main`. See `--help` for all options.

**Resume and verify.** Each run resolves the revision once. New files are
streamed to `OUT/.hfget/incomplete/` and checked against the size and hash in
the Hub listing before being moved into place. Re-run with the same `--out`
to resume partial files; use a commit ID if the branch might have moved.
`OUT/.hfget/manifest.jsonl` lets a repeat run skip verified files whose size
and mtime still match. Use `--verify` to re-hash them instead. The state format
is the same as the standalone `hfget.py`; no migration is needed. Use an
output directory you control. Success prints its path on stdout; progress and
errors go to stderr.

**Authentication.** Set `HF_TOKEN` (or `HUGGING_FACE_HUB_TOKEN`) or use
`--token-file PATH` for private or gated repositories. `--no-token` forces an
anonymous download. Only set `--endpoint` or `HF_ENDPOINT` to a Hub you trust:
the token goes to that origin, not to another origin on a storage redirect.
Use HTTPS except for loopback testing.

**Source and tests.** Imported from the 2026-11-18 research tool
`../research/hfget/hfget.py`, version 0.1.0 (source SHA-256
`d074f1124c46a8ff5f61d59ba330c93c4ecb21e5ce066e15d2016df1d726807d`).
No sibling checkout is needed at runtime. The separate Parquet-to-JSONL
converter is not part of hfget. To run the offline tests against a loopback
Hub and storage host:

```sh
python3 -m unittest pythia_test.test_hfget
```
