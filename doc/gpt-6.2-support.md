# GPT-6.2 Astra and Sol

For these built-in GPT presets, `--model` alone selects the endpoint and credentials:

| `--model` selector | Endpoint | Credentials |
| --- | --- | --- |
| `gpt-6.2-astra`, `gpt-6.2-sol` | `https://api.openai.com/v1/responses` | `OPENAI_API_KEY` |
| `codex-gpt-6.2-astra`, `codex-gpt-6.2-sol` | `https://chatgpt.com/backend-api/codex/responses` | Codex login |

The bare GPT-6.2 names used to be aliases for Codex. **To keep using your Codex
login, use the prefixed selector.** Pythia does not switch accounts or routes
if the selected credential is missing or rejected.

Both routes offer `-low`, `-medium`, `-high`, `-xhigh`, and `-max`. For example:

```sh
python3 -m pythia.interaction.cli --model gpt-6.2-astra-max
python3 -m pythia.interaction.cli --model codex-gpt-6.2-sol-medium
```

Both routes send `gpt-6.2-astra` or `gpt-6.2-sol` as the wire model. The suffix
sets `reasoning.effort`; without one, Pythia omits the field and leaves the
default to that endpoint. GPT-6 presets request automatic reasoning summaries
and low text verbosity.

## Other GPT presets

The same routing applies to the following built-ins. Each has a plain selector,
a `-medium` preset and a `-max` preset on **both** routes:

- `gpt-5.6-sol`
- `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`
- `gpt-6.1-sol`, `gpt-6.1-terra`

For example, `gpt-6.1-terra-medium` uses the API key, while
`codex-gpt-6.1-terra-medium` uses Codex login. These are explicit catalog
entries, not a wildcard rule for unknown `gpt-*` model names.

## Metadata and policy

The authenticated Codex catalog (`GET https://chatgpt.com/backend-api/codex/models?client_version=0.255.0`)
was checked on 2026-11-17. It listed both GPT-6.2 models, each with a default effort of `low`
and the five single-agent efforts above. It also lists `ultra`,
described as automatic task delegation: that multi-agent mode remains outside
Pythia's presets, just as for the earlier GPT-6 models.

OpenAI's public model pages for [GPT-6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra)
and [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)
both list `v1/responses` as supported. Each older public preset likewise links
to its model page in its catalog `source`. API access depends on the key;
a successful Codex request does not verify public API access.

The Codex catalog reports default context windows of 272,000 for Astra and 500,000 for
Sol, and a maximum context window of 872,000 for each. Pythia deliberately retains
its existing GPT-6 context/output **policy override**: auto-compaction at 872,000,
maximum-context metadata of 1,000,000, and maximum-output metadata of 128,000.
These are Pythia policy values, not newly verified native output ceilings, and
the informational ceilings are not sent as API request parameters. Summaries
and verbosity likewise remain Pythia request preferences.
