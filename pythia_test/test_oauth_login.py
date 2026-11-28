from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
import os
from pathlib import Path
import queue
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlencode, urlsplit

from pythia.interaction import CodexAuthUnavailable
from pythia.interaction import CodexResponsesModel
from pythia.interaction import ModelConfigurationError
from pythia.interaction import load_codex_credentials
from pythia.interaction import _oauth_login
from pythia.interaction import codex_oauth_login
from pythia.interaction._account_http import AccountServiceError
from pythia.interaction.model_catalog import BUILTIN_MODEL_CATALOG
from pythia.interaction.node.gateway.acme import jws, p256
import base64


class OAuthSharedPrimitivesTests(unittest.TestCase):
    def test_codex_auth_unavailable_is_login_unavailable(self):
        self.assertTrue(issubclass(CodexAuthUnavailable, _oauth_login.LoginUnavailable))
        self.assertIsInstance(CodexAuthUnavailable("missing"), _oauth_login.LoginUnavailable)

    def test_pkce_and_secret(self):
        verifier, challenge = _oauth_login.pkce()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotIn("=", challenge)
        self.assertNotEqual(_oauth_login.secret(), _oauth_login.secret())

    def test_env_validation_never_echoes_values(self):
        bad_secret = "SECRET WITH SPACE"
        with self.assertRaises(_oauth_login.OAuthConfigError) as caught:
            _oauth_login.validate_client_secret(bad_secret, "PYTHIA_TEST_SECRET")
        self.assertIn("PYTHIA_TEST_SECRET", str(caught.exception))
        self.assertNotIn(bad_secret, str(caught.exception))

        for bad_url in (
            "http://example.com/token",
            "https://user:pass@example.com/token",
            "https://example.com/token?x=1",
            "https://example.com/token#frag",
            "https://example.com/token?x=1#frag",
            "https:///path",
            "https://example.com/has space",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(_oauth_login.OAuthConfigError) as caught:
                    _oauth_login.validate_https_url(bad_url, "PYTHIA_TEST_URL")
                self.assertIn("PYTHIA_TEST_URL", str(caught.exception))
                self.assertNotIn(bad_url, str(caught.exception))

        self.assertEqual(
            _oauth_login.validate_https_url(
                "https://auth.example.com/tenant/",
                "PYTHIA_TEST_URL",
                strip_trailing_slash=True,
            ),
            "https://auth.example.com/tenant",
        )

    def test_read_env_setting_treats_unset_empty_and_spaces_as_default(self):
        for env in ({}, {"VAR": ""}, {"VAR": "   \t  "}):
            setting = _oauth_login.read_env_setting(
                "VAR",
                default="fallback",
                validator=_oauth_login.validate_client_id,
                environ=env,
            )
            self.assertEqual((setting.value, setting.source), ("fallback", "default"))
            self.assertEqual(setting.describe(), "fallback (default)")

            unset = _oauth_login.read_env_setting(
                "VAR",
                default=None,
                validator=_oauth_login.validate_client_id,
                environ=env,
            )
            self.assertEqual((unset.value, unset.source), (None, "unset"))
            self.assertEqual(unset.describe(), "unset (VAR)")

        secret_setting = _oauth_login.read_env_setting(
            "SECRET_VAR",
            default=None,
            validator=_oauth_login.validate_client_secret,
            secret=True,
            environ={"SECRET_VAR": "SUPER_SECRET_VALUE"},
        )
        self.assertEqual(secret_setting.value, "SUPER_SECRET_VALUE")
        self.assertEqual(secret_setting.describe(), "set (SECRET_VAR)")
        self.assertNotIn("SUPER_SECRET_VALUE", secret_setting.describe())
        self.assertNotIn("SUPER_SECRET_VALUE", repr(secret_setting))

    def test_wait_for_code_checks_host_path_state_second_callback_and_error(self):
        state = "state-token-123"
        notices: queue.Queue[str] = queue.Queue()
        cancel = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                _oauth_login.wait_for_code,
                port=0,
                path="/cb",
                state=state,
                authorize_url=lambda redirect_uri: f"https://idp.test/auth?{urlencode({'redirect_uri': redirect_uri})}",
                notify=notices.put,
                cancel=cancel,
                timeout_seconds=10,
            )
            url = notices.get(timeout=2).splitlines()[-1]
            redirect_uri = urlsplit(url).query.split("=", 1)[1]
            from urllib.parse import unquote
            parsed = urlsplit(unquote(redirect_uri))
            port = parsed.port

            def send(path_str: str, host: str) -> tuple[int, str]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    conn.putrequest("GET", path_str, skip_host=True)
                    conn.putheader("Host", host)
                    conn.endheaders()
                    resp = conn.getresponse()
                    return resp.status, resp.read().decode("utf-8")
                finally:
                    conn.close()

            # Wrong host, wrong path, wrong state are rejected without ending the flow.
            self.assertEqual(send(f"/cb?code=abc&state={state}", f"localhost:{port}")[0], 400)
            self.assertEqual(send(f"/wrong?code=abc&state={state}", f"127.0.0.1:{port}")[0], 400)
            self.assertEqual(send("/cb?code=abc&state=wrong", f"127.0.0.1:{port}")[0], 400)
            # Valid callback completes the flow.
            self.assertEqual(send(f"/cb?code=auth-code-9&state={state}", f"127.0.0.1:{port}")[0], 200)
            code, returned_redirect = future.result(timeout=3)
        self.assertEqual(code, "auth-code-9")
        self.assertEqual(returned_redirect, f"http://127.0.0.1:{port}/cb")

    def test_code_from_address_validates_redirect_state_and_errors(self):
        redirect_uri = "http://127.0.0.1:1458/oauth2callback"
        state = "expected-state"
        self.assertEqual(
            _oauth_login.code_from_address(
                f"  {redirect_uri}?code=code-123&state={state}  ",
                redirect_uri=redirect_uri,
                state=state,
            ),
            "code-123",
        )
        for bad in (
            "",
            "http://127.0.0.1:1458/oauth2callback?code=c&state=wrong",
            "http://127.0.0.1:9999/oauth2callback?code=c&state=expected-state",
            "http://localhost:1458/oauth2callback?code=c&state=expected-state",
            "https://127.0.0.1:1458/oauth2callback?code=c&state=expected-state",
            "http://127.0.0.1:1458/other?code=c&state=expected-state",
            "http://127.0.0.1:1458/oauth2callback?state=expected-state",
            "http://127.0.0.1:1458/oauth2callback?code=a&code=b&state=expected-state",
            f"http://127.0.0.1:1458/oauth2callback?code=secret\n&state={state}",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(AccountServiceError) as caught:
                    _oauth_login.code_from_address(bad, redirect_uri=redirect_uri, state=state)
                self.assertNotIn("expected-state", str(caught.exception))
                self.assertNotIn("secret", str(caught.exception))

        with self.assertRaisesRegex(AccountServiceError, "declined"):
            _oauth_login.code_from_address(
                f"{redirect_uri}?error=access_denied&state={state}",
                redirect_uri=redirect_uri,
                state=state,
            )

    def test_write_private_json_sets_mode_and_preserves_existing_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "credentials.json"
            _oauth_login.write_private_json(target, {"token": "first"})
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"token": "first"})

            with mock.patch.object(os, "replace", side_effect=OSError("SECRET_IN_ERR")):
                with self.assertRaises(AccountServiceError) as caught:
                    _oauth_login.write_private_json(target, {"token": "second"})
            self.assertNotIn("SECRET_IN_ERR", str(caught.exception))
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"token": "first"})
            # Temp file cleaned up.
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_locked_serializes_concurrent_writers(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "creds.json"
            events: list[str] = []
            entered = threading.Event()

            def holder():
                with _oauth_login.locked(target):
                    events.append("holder-enter")
                    entered.set()
                    time.sleep(0.15)
                    events.append("holder-exit")

            def waiter():
                entered.wait(timeout=2)
                with _oauth_login.locked(target):
                    events.append("waiter-enter")

            t1 = threading.Thread(target=holder)
            t2 = threading.Thread(target=waiter)
            t1.start()
            t2.start()
            t1.join(timeout=3)
            t2.join(timeout=3)
            self.assertEqual(events, ["holder-enter", "holder-exit", "waiter-enter"])
            self.assertTrue(Path(f"{target}.lock").exists())

    def test_dpop_proof_verifies_with_p256_and_roundtrips_jwk(self):
        key = _oauth_login.generate_dpop_key()
        stored = _oauth_login.dpop_key_to_jwk(key)
        self.assertEqual(set(stored.keys()), {"kty", "crv", "x", "y", "d"})
        reloaded = _oauth_login.dpop_key_from_jwk(stored)
        self.assertEqual(reloaded.public, key.public)
        self.assertEqual(reloaded.secret, key.secret)

        proof = _oauth_login.dpop_proof(
            reloaded,
            "POST",
            "https://oauth2.googleapis.com/token",
            nonce="server-nonce",
            jti="fixed-jti",
            now=1700000000,
        )
        head_b64, body_b64, sig_b64 = proof.split(".")
        header = json.loads(jws.unb64(head_b64))
        payload = json.loads(jws.unb64(body_b64))
        signature = jws.unb64(sig_b64)
        self.assertEqual(header["typ"], "dpop+jwt")
        self.assertEqual(header["alg"], "ES256")
        self.assertEqual(set(header["jwk"].keys()), {"kty", "crv", "x", "y"})
        self.assertNotIn("d", header["jwk"])
        self.assertEqual(
            payload,
            {
                "htm": "POST",
                "htu": "https://oauth2.googleapis.com/token",
                "iat": 1700000000,
                "jti": "fixed-jti",
                "nonce": "server-nonce",
            },
        )
        self.assertEqual(len(signature), 2 * p256.SIZE)
        r = int.from_bytes(signature[: p256.SIZE], "big")
        s = int.from_bytes(signature[p256.SIZE :], "big")
        self.assertTrue(p256.verify(key.public, f"{head_b64}.{body_b64}".encode("ascii"), (r, s)))

        # Tampered JWK public coordinate is rejected.
        bad = {**stored, "x": jws.b64(b"\x00" * 32)}
        with self.assertRaises(ValueError):
            _oauth_login.dpop_key_from_jwk(bad)


def _codex_id_token(account_id: str = "acct-1") -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode("ascii")
    payload = base64.urlsafe_b64encode(
        json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": account_id}}).encode()
    ).rstrip(b"=").decode("ascii")
    return f"{header}.{payload}.sig"


class _JsonResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, n: int = -1) -> bytes:
        return self._raw if n < 0 else self._raw[:n]

    def close(self) -> None:
        pass


class CodexEnvAndProvenanceTests(unittest.TestCase):
    def test_codex_env_defaults_and_overrides(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            client = codex_oauth_login.client_from_environment()
            self.assertEqual(client.client_id, codex_oauth_login._CLIENT_ID)
            self.assertEqual(client.issuer, codex_oauth_login._ISSUER)
            self.assertEqual(client.originator, codex_oauth_login._ORIGINATOR)

        env = {
            codex_oauth_login.ENV_CLIENT_ID: "app_custom_client",
            codex_oauth_login.ENV_ISSUER: "https://idp.example.test/auth/",
            codex_oauth_login.ENV_ORIGINATOR: "custom_origin",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            client = codex_oauth_login.client_from_environment()
            self.assertEqual(client.client_id, "app_custom_client")
            self.assertEqual(client.issuer, "https://idp.example.test/auth")
            self.assertEqual(client.originator, "custom_origin")

    def test_codex_invalid_env_fails_before_loading_missing_auth_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            binding = BUILTIN_MODEL_CATALOG.bind("codex", "codex-gpt-6-astra")
            from dataclasses import replace
            binding = replace(binding, endpoint=replace(binding.endpoint, auth_file=str(missing)))
            with mock.patch.dict(
                os.environ,
                {codex_oauth_login.ENV_ISSUER: "http://insecure.example.test"},
                clear=True,
            ):
                with self.assertRaises(ModelConfigurationError) as caught:
                    CodexResponsesModel(binding=binding)
            self.assertNotIsInstance(caught.exception, _oauth_login.LoginUnavailable)
            self.assertIn(codex_oauth_login.ENV_ISSUER, str(caught.exception))
            self.assertNotIn("insecure.example.test", str(caught.exception))

    def test_codex_paste_login_writes_provenance_and_refresh_follows_recorded_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "auth.json"
            requests = []

            def opener(request, *, timeout):
                requests.append((request.full_url, request.data.decode("utf-8"), timeout))
                return _JsonResponse(
                    {
                        "access_token": "tok-access-1",
                        "refresh_token": "tok-refresh-1",
                        "id_token": _codex_id_token("acct-99"),
                    }
                )

            notices: list[str] = []
            env_login = {
                codex_oauth_login.ENV_CLIENT_ID: "app_one",
                codex_oauth_login.ENV_ISSUER: "https://issuer-one.example.test",
                codex_oauth_login.ENV_ORIGINATOR: "orig_one",
            }

            def fake_paste(prompt_text: str) -> str:
                self.assertIn("Paste", prompt_text)
                auth_url = notices[-1].splitlines()[-1]
                from urllib.parse import parse_qs
                q = parse_qs(urlsplit(auth_url).query)
                self.assertEqual(q["client_id"], ["app_one"])
                self.assertEqual(q["originator"], ["orig_one"])
                self.assertTrue(auth_url.startswith("https://issuer-one.example.test/oauth/authorize?"))
                return f"{q['redirect_uri'][0]}?code=code-abc&state={q['state'][0]}"

            with mock.patch.dict(os.environ, env_login, clear=True):
                codex_oauth_login.login(
                    auth_file,
                    notify=notices.append,
                    cancel=threading.Event(),
                    callback_port=1457,
                    paste=fake_paste,
                    opener=opener,
                )

            saved = json.loads(auth_file.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["tokens"]["oauth_provenance"],
                {"issuer": "https://issuer-one.example.test", "client_id": "app_one"},
            )
            self.assertEqual(requests[0][0], "https://issuer-one.example.test/oauth/token")

            # Change env vars to a different client/issuer: refresh MUST still use recorded provenance!
            refresh_requests = []

            def refresh_opener(request, *, timeout):
                refresh_requests.append((request.full_url, json.loads(request.data.decode("utf-8"))))
                return _JsonResponse({"access_token": "tok-access-2"})

            env_later = {
                codex_oauth_login.ENV_CLIENT_ID: "app_two",
                codex_oauth_login.ENV_ISSUER: "https://issuer-two.example.test",
            }
            with mock.patch.dict(os.environ, env_later, clear=True):
                creds = load_codex_credentials(auth_file=auth_file)
                refreshed = codex_oauth_login.refresh_codex_credentials(creds, opener=refresh_opener)
                self.assertEqual(refreshed.auth.access_token, "tok-access-2")
                self.assertEqual(
                    refreshed.oauth_provenance,
                    _oauth_login.OAuthProvenance("https://issuer-one.example.test", "app_one"),
                )
            self.assertEqual(refresh_requests[0][0], "https://issuer-one.example.test/oauth/token")
            self.assertEqual(refresh_requests[0][1]["client_id"], "app_one")

            # --status reports both configured and recorded without exposing tokens.
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, env_later, clear=True):
                rc = codex_oauth_login.main(["--auth-file", str(auth_file), "--status"], stdout=stdout, stderr=stderr)
            self.assertEqual(rc, 0, stderr.getvalue())
            output = stdout.getvalue()
            self.assertIn("configured.client_id: app_two (PYTHIA_CODEX_OAUTH_CLIENT_ID)", output)
            self.assertIn("recorded.client_id: app_one", output)
            self.assertIn("recorded.issuer: https://issuer-one.example.test", output)
            self.assertNotIn("tok-access-2", output)
            self.assertNotIn("tok-refresh-1", output)

            # --logout removes the file.
            stdout2 = io.StringIO()
            rc2 = codex_oauth_login.main(["--auth-file", str(auth_file), "--logout"], stdout=stdout2, stderr=stderr)
            self.assertEqual(rc2, 0)
            self.assertFalse(auth_file.exists())

    def test_codex_malformed_provenance_is_rejected_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "auth.json"
            auth_file.write_text(
                json.dumps(
                    {
                        "auth_mode": "chatgpt",
                        "tokens": {
                            "access_token": "tok",
                            "refresh_token": "ref",
                            "account_id": "acct",
                            "oauth_provenance": {"issuer": "http://bad.test", "client_id": "app"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(CodexAuthUnavailable):
                load_codex_credentials(auth_file=auth_file)


if __name__ == "__main__":
    unittest.main()
