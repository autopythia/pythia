from __future__ import annotations

import json
import unittest

from pythia.interaction import BUILTIN_MODEL_CATALOG
from pythia.interaction import CONFIG_KEYS
from pythia.interaction import CompactionSettings
from pythia.interaction import ConfigError
from pythia.interaction import DEFAULT_REQUEST_TIMEOUT_SECONDS
from pythia.interaction import InteractionConfig
from pythia.interaction import InteractionConfigSnapshot
from pythia.interaction import MAX_TIMEOUT_SECONDS
from pythia.interaction import ModelConfigurationError
from pythia.interaction import SampleParams
from pythia.interaction import cli
from pythia.interaction import demo
from pythia.interaction.runtime_config import COMPACTION_KEYS
from pythia.interaction.runtime_config import parse_config_literal
from pythia.interaction.runtime_config import resolve_compaction_mode


class InteractionConfigTests(unittest.TestCase):
    def test_with_compaction_takes_the_compaction_settings_alone(self):
        # As a turn's config takes the session's at each of its compaction
        # points (loop.TurnHost.compaction_config): those, and nothing else.
        turn = InteractionConfigSnapshot(max_output_tokens=7)
        live = InteractionConfigSnapshot(
            max_output_tokens=99, enable_auto_compaction=False,
            auto_compaction_context_tokens=100, compaction_mode="coldstart",
            compaction_pi_keep_recent_tokens=0, compaction_pi_max_output_tokens=512,
            compaction_coldstart_reboot=True)
        merged = turn.with_compaction(live)
        self.assertEqual({key: getattr(merged, key) for key in COMPACTION_KEYS},
                         {key: getattr(live, key) for key in COMPACTION_KEYS})
        self.assertEqual(merged.max_output_tokens, 7)
        # The same settings: the turn's own snapshot.
        self.assertIs(turn.with_compaction(InteractionConfigSnapshot(max_output_tokens=99)), turn)
        self.assertLessEqual(set(COMPACTION_KEYS), set(CONFIG_KEYS))

    def test_output_limit_uses_the_explicit_shared_name(self):
        self.assertIn("max_output_tokens", CONFIG_KEYS)
        self.assertNotIn("max_tokens", CONFIG_KEYS)
        self.assertTrue(hasattr(SampleParams(), "max_output_tokens"))
        self.assertFalse(hasattr(SampleParams(), "max_tokens"))
        self.assertTrue(
            hasattr(InteractionConfigSnapshot(), "max_output_tokens")
        )
        self.assertFalse(hasattr(InteractionConfigSnapshot(), "max_tokens"))

    def test_defaults_and_python_and_json_dumps_are_stable(self):
        config = InteractionConfig()

        # A bare config binds the unresolved mode to pi.
        self.assertEqual(
            config.snapshot(), InteractionConfigSnapshot(compaction_mode="pi"),
        )
        self.assertEqual(
            config.render(json_output=False),
            "\n".join((
                "enable_workspace = True",
                "max_samples = None",
                "max_output_tokens = None",
                "timeouts_request_seconds = None",
                "endpoint_prefix_caching = None",
                "endpoint_error_retries = None",
                "endpoint_rate_limit_error_retries = None",
                "endpoint_timeout_error_retries = None",
                "endpoint_refusal_error_retries = None",
                "endpoint_auth_error_retries = None",
                "endpoint_token_trace = None",
                "enable_auto_compaction = True",
                "auto_compaction_context_tokens = None",
                "max_context_tokens = None",
                "compaction_mode = 'pi'",
                "compaction_pi_keep_recent_tokens = 20000",
                "compaction_pi_max_output_tokens = None",
                "compaction_coldstart_reboot = False",
                "save_log_reasoning = 'nil'",
                "display_assistant = 'markdown'",
                "tool_approval_auto_seconds = None",
                "tool_approval_ui_countdown_seconds = None",
                "extra_sample_params = {}",
            )),
        )
        rendered_json = config.render(json_output=True)
        defaults = {
            "enable_workspace": True,
            "max_samples": None,
            "max_output_tokens": None,
            "timeouts_request_seconds": None,
            "endpoint_prefix_caching": None,
            "endpoint_error_retries": None,
            "endpoint_rate_limit_error_retries": None,
            "endpoint_timeout_error_retries": None,
            "endpoint_refusal_error_retries": None,
            "endpoint_auth_error_retries": None,
            "endpoint_token_trace": None,
            "enable_auto_compaction": True,
            "auto_compaction_context_tokens": None,
            "max_context_tokens": None,
            "compaction_mode": "pi",
            "compaction_pi_keep_recent_tokens": 20000,
            "compaction_pi_max_output_tokens": None,
            "compaction_coldstart_reboot": False,
            "save_log_reasoning": "nil",
            "display_assistant": "markdown",
            "tool_approval_auto_seconds": None,
            "tool_approval_ui_countdown_seconds": None,
            "extra_sample_params": {},
        }
        self.assertEqual(json.loads(rendered_json), {**defaults, "__init__": defaults})
        self.assertEqual(list(json.loads(rendered_json)), ["__init__", *CONFIG_KEYS])
        self.assertEqual(
            config.render("max_output_tokens", json_output=False),
            "max_output_tokens = None",
        )
        self.assertEqual(
            config.render("max_output_tokens", json_output=True),
            '{\n  "__init__": {\n    "max_output_tokens": null\n  },\n'
            '  "max_output_tokens": null\n}',
        )

    def test_initial_values_render_as_comments_and_json_defaults(self):
        config = InteractionConfig(
            InteractionConfigSnapshot(auto_compaction_context_tokens=100),
            initial=InteractionConfigSnapshot(
                auto_compaction_context_tokens=500_000,
            ),
        )
        self.assertEqual(
            config.render(json_output=False),
            "\n".join((
                "enable_workspace = True",
                "max_samples = None",
                "max_output_tokens = None",
                "timeouts_request_seconds = None",
                "endpoint_prefix_caching = None",
                "endpoint_error_retries = None",
                "endpoint_rate_limit_error_retries = None",
                "endpoint_timeout_error_retries = None",
                "endpoint_refusal_error_retries = None",
                "endpoint_auth_error_retries = None",
                "endpoint_token_trace = None",
                "enable_auto_compaction = True",
                "# init: auto_compaction_context_tokens = 500000",
                "auto_compaction_context_tokens = 100",
                "max_context_tokens = None",
                "compaction_mode = 'pi'",
                "compaction_pi_keep_recent_tokens = 20000",
                "compaction_pi_max_output_tokens = None",
                "compaction_coldstart_reboot = False",
                "save_log_reasoning = 'nil'",
                "display_assistant = 'markdown'",
                "tool_approval_auto_seconds = None",
                "tool_approval_ui_countdown_seconds = None",
                "extra_sample_params = {}",
            )),
        )
        payload = json.loads(config.render(json_output=True))
        self.assertEqual(payload["auto_compaction_context_tokens"], 100)
        self.assertEqual(payload["__init__"]["auto_compaction_context_tokens"], 500_000)

        config.set("auto_compaction_context_tokens", 500_000)
        self.assertNotIn("# init:", config.render(json_output=False))

    def test_namespace_values_seed_process_state(self):
        args = cli._build_parser().parse_args([
            "--enable-workspace=False",
            "--enable-auto-compaction=False",
            "--max-samples", "3",
            "--max-output-tokens", "2048",
            "--auto-compaction-context-tokens", "500000",
            "--max-context-tokens", "1000000",
            "--compaction-pi-keep-recent-tokens", "0",
            "--compaction-pi-max-output-tokens", "4096",
            "--compaction-coldstart-reboot",
            "--save-log-reasoning", "assistant",
        ])

        config = InteractionConfig.from_namespace(args)

        self.assertEqual(config.values(), {
            "enable_workspace": False,
            "max_samples": 3,
            "max_output_tokens": 2048,
            "timeouts_request_seconds": DEFAULT_REQUEST_TIMEOUT_SECONDS,
            "endpoint_prefix_caching": "none",  # the default route is Chat Completions
            "endpoint_error_retries": 7,
            "endpoint_rate_limit_error_retries": None,  # each follows endpoint_error_retries
            "endpoint_timeout_error_retries": None,
            "endpoint_refusal_error_retries": None,
            "endpoint_auth_error_retries": None,
            "endpoint_token_trace": "none",  # the default route is Chat Completions
            "enable_auto_compaction": False,
            "auto_compaction_context_tokens": 500000,
            "max_context_tokens": 1000000,
            "compaction_mode": "coldstart,warmpi:2",
            "compaction_pi_keep_recent_tokens": 0,
            "compaction_pi_max_output_tokens": 4096,
            "compaction_coldstart_reboot": True,
            "save_log_reasoning": "assistant",
            "display_assistant": "markdown",
            "tool_approval_auto_seconds": None,
            "tool_approval_ui_countdown_seconds": None,
            "extra_sample_params": {},
        })
        self.assertEqual(
            config.snapshot().compaction_settings(),
            CompactionSettings(mode="coldstart,warmpi:2", keep_recent_tokens=0,
                               max_output_tokens=4096),
        )
        self.assertEqual(
            config.snapshot().sample_params(),
            SampleParams(
                max_output_tokens=2048,
                prefix_caching="none",
                enable_auto_compaction=False,
                auto_compaction_context_tokens=500000,
                request_timeout_seconds=DEFAULT_REQUEST_TIMEOUT_SECONDS,
            ),
        )

    def test_request_timeout_is_live_and_null_restores_the_default(self):
        args = cli._build_parser().parse_args(["--timeouts-request-seconds", "60"])
        config = InteractionConfig.from_namespace(args)
        self.assertEqual(config.get("timeouts_request_seconds"), 60.0)
        self.assertEqual(config.set("timeouts_request_seconds", 90.5), 90.5)
        self.assertEqual(config.snapshot().sample_params().request_timeout_seconds, 90.5)
        self.assertEqual(
            config.render("timeouts_request_seconds", json_output=False),
            "# init: timeouts_request_seconds = 60.0\ntimeouts_request_seconds = 90.5",
        )
        # null stores the catalog value or default, not the launch value;
        # reset restores the launch value.
        self.assertEqual(config.set("timeouts_request_seconds", None), DEFAULT_REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(config.reset("timeouts_request_seconds").timeouts_request_seconds, 60.0)
        for value in (0, -1, True, "600", float("inf"), float("nan"),
                      MAX_TIMEOUT_SECONDS + 1, 1e12):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                config.set("timeouts_request_seconds", value)
        self.assertEqual(config.get("timeouts_request_seconds"), 60.0)
        self.assertEqual(config.set("timeouts_request_seconds", MAX_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS)
        self.assertIsInstance(config.set("timeouts_request_seconds", 600), float)
        # Without a bound fallback, None leaves each endpoint's own timeout.
        self.assertIsNone(InteractionConfig().get("timeouts_request_seconds"))
        self.assertIsNone(InteractionConfig().snapshot().sample_params().request_timeout_seconds)

    def test_request_timeout_does_not_apply_to_claude_relay(self):
        relay = ["--endpoint-api", "claude-relay", "--model", "claude-opus-5-5"]
        config = InteractionConfig.from_namespace(cli._build_parser().parse_args(relay))
        self.assertIsNone(config.get("timeouts_request_seconds"))
        self.assertIsNone(config.snapshot().sample_params().request_timeout_seconds)
        self.assertIsNone(config.set("timeouts_request_seconds", None))
        with self.assertRaisesRegex(ConfigError, "does not apply to Claude Relay"):
            config.set("timeouts_request_seconds", 600)
        self.assertIsNone(config.get("timeouts_request_seconds"))
        with self.assertRaisesRegex(ConfigError, "does not apply to Claude Relay"):
            InteractionConfig.from_namespace(cli._build_parser().parse_args(
                [*relay, "--timeouts-request-seconds", "60"]))

    def test_context_limit_keys_validate_and_stay_independent(self):
        for key in ("auto_compaction_context_tokens", "max_context_tokens"):
            self.assertIsNone(parse_config_literal(key, "null"))
            self.assertEqual(parse_config_literal(key, "123"), 123)
            for bad in ("0", "-1", "1.5", "True", "x"):
                with self.subTest(key=key, bad=bad):
                    with self.assertRaises(ConfigError):
                        parse_config_literal(key, bad)

        config = InteractionConfig()
        self.assertEqual(config.snapshot().sample_params(), SampleParams(enable_auto_compaction=True))
        config.set("auto_compaction_context_tokens", 500000)
        self.assertEqual(
            config.snapshot().sample_params(),
            SampleParams(auto_compaction_context_tokens=500000, enable_auto_compaction=True),
        )
        # max_context_tokens is informational: no auto<=max gate.
        config.set("max_context_tokens", 1000)
        self.assertEqual(config.get("auto_compaction_context_tokens"), 500000)
        self.assertEqual(config.get("max_context_tokens"), 1000)
        config.set("auto_compaction_context_tokens", None)
        self.assertEqual(config.snapshot().sample_params(), SampleParams(enable_auto_compaction=True))

    def test_compaction_keys_validate_and_resolve_null(self):
        self.assertEqual(parse_config_literal("compaction_pi_keep_recent_tokens", "0"), 0)
        self.assertIsNone(parse_config_literal("compaction_pi_keep_recent_tokens", "null"))
        self.assertEqual(parse_config_literal("compaction_pi_max_output_tokens", "77"), 77)
        self.assertIsNone(parse_config_literal("compaction_pi_max_output_tokens", "None"))
        for key, bad in (
            ("compaction_pi_keep_recent_tokens", "-1"),
            ("compaction_pi_keep_recent_tokens", "True"),
            ("compaction_pi_keep_recent_tokens", "1.5"),
            ("compaction_pi_max_output_tokens", "0"),
            ("compaction_pi_max_output_tokens", "False"),
        ):
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(ConfigError) as raised:
                    parse_config_literal(key, bad)
                self.assertNotIn(bad, str(raised.exception))

        config = InteractionConfig()
        self.assertEqual(config.set("compaction_pi_keep_recent_tokens", 0), 0)
        self.assertEqual(config.snapshot().compaction_settings().keep_recent_tokens, 0)
        # null restores the default, rather than storing None.
        self.assertEqual(config.set("compaction_pi_keep_recent_tokens", None), 20_000)
        self.assertEqual(config.get("compaction_pi_keep_recent_tokens"), 20_000)
        self.assertEqual(config.set("compaction_pi_max_output_tokens", 99), 99)
        self.assertEqual(config.snapshot().compaction_settings().max_output_tokens, 99)
        self.assertIsNone(config.set("compaction_pi_max_output_tokens", None))
        # Summary budgets never change the sampling projection.
        self.assertEqual(config.snapshot().sample_params(), SampleParams(enable_auto_compaction=True))
        with self.assertRaises(ConfigError):
            config.set("compaction_pi_keep_recent_tokens", -1)
        with self.assertRaises(ConfigError):
            InteractionConfigSnapshot(compaction_pi_max_output_tokens=0)

    def test_compaction_mode_is_a_live_sequence(self):
        config = InteractionConfig()
        self.assertEqual(config.get("compaction_mode"), "pi")
        for text, value in (("pi", "pi"), (" pi : 2 , coldstart ", "pi:2,coldstart"),
                            ("legacydefault:1", "legacydefault"), ("null", None)):
            with self.subTest(text=text):
                self.assertEqual(parse_config_literal("compaction_mode", text), value)
        self.assertEqual(config.set("compaction_mode", "pi:2,coldstart"), "pi:2,coldstart")
        self.assertEqual(config.render("compaction_mode", json_output=False),
                         "# init: compaction_mode = 'pi'\ncompaction_mode = 'pi:2,coldstart'")
        self.assertEqual(config.snapshot().compaction_settings().methods,
                         (("pi", 2), ("coldstart", 1)))
        self.assertEqual(config.set("compaction_mode", None), "pi")
        # Methods may follow coldstart, which fails when its save can't be used.
        self.assertEqual(parse_config_literal("compaction_mode", "coldstart,pi"), "coldstart,pi")
        for bad in ("remote", "pi:0", "pi:10", ""):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config_literal("compaction_mode", bad)
        with self.assertRaisesRegex(ConfigError, "unknown method 'remote'"):
            InteractionConfigSnapshot(compaction_mode="remote")

    def test_save_log_reasoning_takes_one_of_its_two_words(self):
        for text in ("nil", "assistant", " assistant "):
            with self.subTest(text=text):
                self.assertEqual(parse_config_literal("save_log_reasoning", text), text.strip())
        # Not null, which other keys take: nil is a value of its own.
        for text in ("null", "None", "Assistant", '"assistant"', "true", "1", "summary", ""):
            with self.subTest(text=text), self.assertRaisesRegex(
                    ConfigError, "^save_log_reasoning requires nil or assistant[.]$"):
                parse_config_literal("save_log_reasoning", text)
        config = InteractionConfig()
        self.assertEqual(config.get("save_log_reasoning"), "nil")
        self.assertEqual(config.set("save_log_reasoning", "assistant"), "assistant")
        for value in (None, True, "Nil"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                config.set("save_log_reasoning", value)
        self.assertEqual(config.render("save_log_reasoning", json_output=False),
                         "# init: save_log_reasoning = 'nil'\nsave_log_reasoning = 'assistant'")
        self.assertEqual(config.reset("save_log_reasoning").save_log_reasoning, "nil")
        with self.assertRaises(ConfigError):
            InteractionConfigSnapshot(save_log_reasoning="summary")
        # Only the CLI has the option, and a save log; other namespaces get nil.
        self.assertEqual(InteractionConfig.from_namespace(
            demo._build_parser().parse_args([])).get("save_log_reasoning"), "nil")
        self.assertFalse(hasattr(demo._build_parser().parse_args([]), "save_log_reasoning"))

    def test_compaction_mode_resolves_per_route(self):
        catalog = BUILTIN_MODEL_CATALOG
        official = catalog.bind("codex", "codex-gpt-6-astra")
        meta = catalog.bind("codex", "muse-spark-1.3")
        custom = catalog.bind(
            "codex", "codex-gpt-6-astra",
            endpoint_url="https://example.test/v1/responses",
            endpoint_auth="none",
        )
        claude = catalog.bind("messages", "claude-opus-5.5")
        local = catalog.bind("chat-completions", "local")
        self.assertTrue(official.supports_remote_compaction)
        # Unset: coldstart, then the route's method up to twice.
        for binding, default in (
            (official, "coldstart,warmpi:2"), (meta, "coldstart,warmpi:2"),
            (custom, "coldstart,warmpi:2"), (claude, "coldstart,warmpi:2"),
            (local, "coldstart,warmpi:2"),
        ):
            with self.subTest(binding=binding.selector, url=binding.endpoint.url):
                self.assertEqual(resolve_compaction_mode(binding), default)
                self.assertEqual(resolve_compaction_mode(binding, "pi"), "pi")
        for binding in (official, claude):
            self.assertEqual(resolve_compaction_mode(binding, "provider"), "provider")
        for binding in (meta, custom, local):
            with self.subTest(binding=binding.selector, url=binding.endpoint.url):
                with self.assertRaisesRegex(ConfigError, "no provider compaction"):
                    resolve_compaction_mode(binding, "provider")
        with self.assertRaises(ConfigError):
            resolve_compaction_mode(official, "remote")

    def test_namespace_resolves_the_mode_and_applies_the_minimum_only_to_provider(self):
        for argv, mode in (
            (["--endpoint-api", "codex", "--model", "codex-gpt-6-astra"], "coldstart,warmpi:2"),
            (["--endpoint-api", "codex", "--model", "codex-gpt-6-astra",
              "--compaction-mode", "pi"], "pi"),
            (["--endpoint-api", "messages", "--model", "claude-fable-5.1"], "coldstart,warmpi:2"),
            (["--endpoint-api", "messages", "--model", "claude-fable-5.1",
              "--compaction-mode", "provider"], "provider"),
        ):
            with self.subTest(argv=argv):
                config = InteractionConfig.from_namespace(cli._build_parser().parse_args(argv))
                self.assertEqual(config.get("compaction_mode"), mode)
                self.assertEqual(config.snapshot().compaction_settings().mode, mode)
        pi = InteractionConfig.from_namespace(cli._build_parser().parse_args([
            "--endpoint-api", "messages", "--model", "claude-fable-5.1",
            "--auto-compaction-context-tokens", "20000",
        ]))
        self.assertEqual(pi.get("auto_compaction_context_tokens"), 20_000)
        self.assertEqual(pi.set("auto_compaction_context_tokens", 1_000), 1_000)
        with self.assertRaisesRegex(ConfigError, "at least 50000"):
            InteractionConfig.from_namespace(cli._build_parser().parse_args([
                "--endpoint-api", "messages", "--model", "claude-fable-5.1",
                "--compaction-mode", "provider", "--auto-compaction-context-tokens", "20000",
            ]))
        with self.assertRaisesRegex(ConfigError, "no provider compaction"):
            InteractionConfig.from_namespace(cli._build_parser().parse_args([
                "--endpoint-api", "chat-completions", "--compaction-mode", "provider",
            ]))

    def test_messages_uses_catalog_fallback_and_explicit_precedence(self):
        catalogued = cli._build_parser().parse_args([
            "--endpoint-api", "messages",
            "--model", "claude-fable-5.1",
        ])
        config = InteractionConfig.from_namespace(catalogued)
        self.assertEqual(config.get("max_output_tokens"), 128_000)

        explicit = cli._build_parser().parse_args([
            "--endpoint-api", "messages",
            "--model", "claude-fable-5.1",
            "--max-output-tokens", "100",
        ])
        config = InteractionConfig.from_namespace(explicit)
        self.assertEqual(config.get("max_output_tokens"), 100)
        config.set("max_output_tokens", None)
        self.assertEqual(config.get("max_output_tokens"), 128_000)

    def test_uncatalogued_messages_requires_explicit_output_limit(self):
        missing = cli._build_parser().parse_args([
            "--endpoint-api", "messages",
            "--model", "model",
        ])
        with self.assertRaisesRegex(
            ModelConfigurationError,
            "model catalog",
        ):
            InteractionConfig.from_namespace(missing)

        explicit = cli._build_parser().parse_args([
            "--endpoint-api", "messages",
            "--model", "model",
            "--max-output-tokens", "100",
        ])
        config = InteractionConfig.from_namespace(explicit)
        self.assertEqual(config.get("max_output_tokens"), 100)
        with self.assertRaisesRegex(ConfigError, "required for this Messages"):
            config.set("max_output_tokens", None)

    def test_json_and_python_literals_are_typed_per_key(self):
        for literal, expected in (
            ("true", True),
            ("True", True),
            ("false", False),
            ("False", False),
        ):
            with self.subTest(literal=literal):
                self.assertIs(
                    parse_config_literal("enable_workspace", literal),
                    expected,
                )
        for literal in ("null", "None"):
            with self.subTest(literal=literal):
                self.assertIsNone(parse_config_literal("max_output_tokens", literal))
        self.assertEqual(parse_config_literal("max_samples", "+12"), 12)
        # Seconds also take plain decimals; integers become float seconds.
        for literal, expected in (("600", 600.0), ("90.5", 90.5), ("+1.25", 1.25)):
            with self.subTest(literal=literal):
                value = parse_config_literal("timeouts_request_seconds", literal)
                self.assertEqual(value, expected)
                self.assertIsInstance(value, float)
        self.assertIsNone(parse_config_literal("timeouts_request_seconds", "null"))

        for key, literal in (
            ("enable_workspace", "None"),
            ("enable_workspace", "1"),
            ("max_output_tokens", "True"),
            ("max_output_tokens", "0"),
            ("max_output_tokens", "1.5"),
            ("max_samples", "-1"),
            ("max_samples", "2.5"),
            ("timeouts_request_seconds", "1e3"),
            ("timeouts_request_seconds", "Infinity"),
            ("timeouts_request_seconds", "nan"),
            ("timeouts_request_seconds", ".5"),
            ("timeouts_request_seconds", "-7"),
            ("timeouts_request_seconds", "86401"),
            ("timeouts_request_seconds", "true"),
        ):
            with self.subTest(key=key, literal=literal):
                with self.assertRaises(ConfigError) as raised:
                    parse_config_literal(key, literal)
                self.assertNotIn(literal, str(raised.exception))

    def test_set_validates_before_callback_and_is_atomic_on_callback_failure(self):
        updates = []
        config = InteractionConfig(on_enable_workspace=updates.append)

        self.assertIs(config.set("enable_workspace", False), False)
        self.assertEqual(updates, [False])
        self.assertIs(config.get("enable_workspace"), False)
        config.set("max_output_tokens", 100)
        self.assertEqual(config.get("max_output_tokens"), 100)
        config.set("max_output_tokens", None)
        self.assertIsNone(config.get("max_output_tokens"))

        failed = InteractionConfig(
            on_enable_workspace=lambda value: (_ for _ in ()).throw(
                RuntimeError("apply failed")
            )
        )
        with self.assertRaisesRegex(RuntimeError, "apply failed"):
            failed.set("enable_workspace", False)
        self.assertIs(failed.get("enable_workspace"), True)

    def test_sample_params_preserve_startup_defaults_and_runtime_override(self):
        config = InteractionConfig()
        self.assertEqual(config.snapshot().sample_params(), SampleParams(enable_auto_compaction=True))

        config.set("max_output_tokens", 99)
        self.assertEqual(
            config.snapshot().sample_params(),
            SampleParams(max_output_tokens=99, enable_auto_compaction=True),
        )
        config.set("max_output_tokens", None)
        self.assertEqual(config.snapshot().sample_params(), SampleParams(enable_auto_compaction=True))

        config.set("enable_auto_compaction", False)
        self.assertEqual(
            config.snapshot().sample_params(),
            SampleParams(enable_auto_compaction=False),
        )
        config.set("enable_auto_compaction", True)
        self.assertEqual(
            config.snapshot().sample_params(),
            SampleParams(enable_auto_compaction=True),
        )


if __name__ == "__main__":
    unittest.main()
