"""Opt-in diagnostics for resolved model bindings; never resume authority."""

from collections.abc import Mapping
import json
import os
from pathlib import Path
import tempfile

from .model_catalog import (COMPACTION_DEFAULT_FIELDS, ERROR_RETRY_FIELDS, MODEL_TIMEOUT_FIELDS,
                            SAMPLE_PARAM_DEFAULT_FIELDS, ModelBinding, thaw_json)


MAX_DEBUG_MODEL_BINDING_BYTES = 262_144


def debug_model_binding_path(log_path):
    path = Path(log_path)
    return path.with_name(path.name + ".model-binding.json")


def _debug_entry(binding):
    if not isinstance(binding, ModelBinding):
        raise TypeError("debug bindings must be ModelBinding values")
    spec = binding.spec
    return {
        "selector": binding.selector,
        "canonical": None if spec is None else spec.name,
        "source": binding.origin,
        "api_explicit": binding.api_explicit,
        "endpoint": {
            "api": binding.endpoint.api,
            "url": binding.endpoint.url,
            "model": binding.endpoint.model,
            "auth": binding.endpoint.auth,
            # None means the API default (5m on Messages, auto on Responses/Codex,
            # none on Chat Completions). Added without a version change.
            "prefix_caching": binding.endpoint.prefix_caching,
            # The automatic retries (ERROR_RETRY_FIELDS): None is unset, where
            # a class follows error_retries, and error_retries is
            # DEFAULT_ERROR_RETRIES. They replaced rate_limit_retries (now
            # rate_limit_error_retries), without a version change, likewise.
            **{name: getattr(binding.endpoint, name) for name in ERROR_RETRY_FIELDS},
            # None means none, as for every API but Chat Completions. Added
            # without a version change, likewise.
            "token_trace": binding.endpoint.token_trace,
            # The User-Agent header; None means the default, _http.USER_AGENT.
            # Added without a version change, likewise.
            "user_agent": binding.endpoint.user_agent,
            # Gemini Interactions Google Search grounding; None/False means off.
            # Added without a version change, likewise.
            "google_search": binding.endpoint.google_search,
        },
        "limits": {
            name: getattr(binding.limits, name)
            for name in (
                "auto_compaction_context_tokens",
                "max_context_tokens",
                "max_output_tokens",
            )
        },
        # The catalog's per-model values; None means the built-in default.
        "timeouts": {
            name: getattr(binding.timeouts, name) for name in MODEL_TIMEOUT_FIELDS
        },
        # The catalog's compaction settings: the entry's over [compaction].
        # None means the built-in default. Added without a version change.
        "compaction": {
            name: getattr(binding.compaction, name) for name in COMPACTION_DEFAULT_FIELDS
        },
        # The catalog's typed sample params; None sends none. Added without a
        # version change.
        "sample_params": {
            name: getattr(binding.sample_params, name) for name in SAMPLE_PARAM_DEFAULT_FIELDS
        },
        "extra_sample_params": thaw_json(binding.extra_sample_params),
        "responses": (
            None if spec is None or spec.responses is None
            else vars(spec.responses)
        ),
    }


def save_debug_model_bindings(path, bindings):
    """Atomically write diagnostics, returning a safe warning on failure."""
    path = Path(path)
    temporary = None
    try:
        if not isinstance(bindings, Mapping) or any(
            not isinstance(key, str) or not key for key in bindings
        ):
            raise TypeError("debug bindings must be a string-keyed mapping")
        payload = json.dumps(
            {
                # Version 2 renamed request_params to extra_sample_params.
                "version": 2,
                "bindings": {
                    key: _debug_entry(binding)
                    for key, binding in bindings.items()
                },
            },
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        ) + "\n"
        if len(payload.encode("utf-8")) > MAX_DEBUG_MODEL_BINDING_BYTES:
            raise ValueError("debug model-binding snapshot exceeds size limit")
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".model-binding-",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except (OSError, TypeError, ValueError, RecursionError):
        return f"Warning: could not save debug model-binding snapshot: {path}"
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return None


__all__ = ["debug_model_binding_path", "save_debug_model_bindings"]
