# GPT-6.2 Astra and Sol

Built-in Codex selectors:

- `codex-gpt-6.2-astra`, also `gpt-6.2-astra`;
- `codex-gpt-6.2-sol`, also `gpt-6.2-sol`.

Both spellings accept `-low`, `-medium`, `-high`, `-xhigh`, and `-max`.
Each bare spelling is an alias of the corresponding Codex preset, not a second
API route. An explicit generic Responses or Chat Completions API remains
pass-through, as before. For example:

```sh
python3 -m pythia.interaction.cli --model gpt-6.2-astra-max
python3 -m pythia.interaction.cli --model codex-gpt-6.2-sol-medium
```

The wire models are always `gpt-6.2-astra` and `gpt-6.2-sol`, without the effort
suffix. Requests use the existing Codex login, automatic reasoning summaries and
low text verbosity. Plain selectors leave effort unset; the backend's current
default for both is `low`. Explicit `-low` pins that value.

## Metadata and policy

Checked the official `https://chatgpt.com/backend-api/codex/models` endpoint on
2026-11-17 (a read-only metadata request, not an inference request). It lists
both models and the five single-agent efforts above. It also lists `ultra`,
described as automatic task delegation: that multi-agent mode remains outside
Pythia's presets, just as for the earlier GPT-6 models.

The service reports default context windows of 272,000 for Astra and 500,000 for
Sol, and a maximum context window of 872,000 for each. Pythia deliberately retains
its existing GPT-6 context/output **policy override**: auto-compaction at 872,000,
maximum-context metadata of 1,000,000, and maximum-output metadata of 128,000.
These are Pythia policy values, not newly verified native output ceilings, and
the informational ceilings are not sent as API request parameters. Summaries
and verbosity likewise remain Pythia request preferences.
