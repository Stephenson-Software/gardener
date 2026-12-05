"""Tests for `gardener/endpoint.py`: the environment Claude Code is started with
when it is pointed at an Anthropic-compatible endpoint, and the checks that
refuse a run before it could fall back to the subscription login. Pure: no
`claude`, no network.
"""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from gardener import dispatch
from gardener.endpoint import (
    DEFAULT_MAX_RETRIES, MAX_RETRIES_VAR, AnthropicEndpoint, INHERITED_DROPPED, MAIN_MODEL_VARS, SMALL_MODEL_VARS,
    base_url_problem, env_name_problem,
)

KEY = "sk-test-not-a-real-key"
AMBIENT = {
    "PATH": "/usr/bin", "HOME": "/home/op", "GARDENER_STATE_DIR": "/state",
    "MY_ENDPOINT_KEY": KEY,
    # Everything below would pick other credentials, another backend or another model.
    "ANTHROPIC_API_KEY": "ambient-api-key", "ANTHROPIC_AUTH_TOKEN": "ambient-token",
    "ANTHROPIC_BASE_URL": "https://elsewhere.test", "ANTHROPIC_MODEL": "ambient-model",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ambient-small", "ANTHROPIC_CUSTOM_HEADERS": "X-Other: 1",
    "CLAUDE_CODE_OAUTH_TOKEN": "ambient-oauth", "CLAUDE_CODE_USE_BEDROCK": "1",
    "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR": "3",
}


def endpoint(**kw):
    base = dict(base_url="http://gpu-host:8080", api_key_env="MY_ENDPOINT_KEY", model="local-coder",
                context_tokens=65536)
    base.update(kw)
    return AnthropicEndpoint(**base)


class ChildEnvTests(unittest.TestCase):
    def test_sets_base_url_key_models_and_window(self):
        env = endpoint().child_env(AMBIENT)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://gpu-host:8080")
        self.assertEqual(env["ANTHROPIC_API_KEY"], KEY)
        for var in MAIN_MODEL_VARS + SMALL_MODEL_VARS:
            self.assertEqual(env[var], "local-coder", var)       # no request asks for a Claude model id
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "65536")

    def test_keeps_the_rest_of_the_environment(self):
        env = endpoint().child_env(AMBIENT)
        self.assertEqual((env["PATH"], env["HOME"], env["GARDENER_STATE_DIR"]), ("/usr/bin", "/home/op", "/state"))

    def test_drops_every_other_credential_and_backend_selector(self):
        env = endpoint().child_env(AMBIENT)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)          # would win over ANTHROPIC_API_KEY
        self.assertNotIn("ANTHROPIC_CUSTOM_HEADERS", env)
        for var in INHERITED_DROPPED - {"CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_MAX_CONTEXT_TOKENS"}:
            self.assertNotIn(var, env)
        self.assertNotIn("ambient", " ".join(env.values()))

    def test_bearer_sends_the_key_as_auth_token_only(self):
        env = endpoint(auth_header="bearer").child_env(AMBIENT)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], KEY)
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_small_model_and_no_model(self):
        env = endpoint(small_model="local-small").child_env(AMBIENT)
        self.assertEqual((env["ANTHROPIC_MODEL"], env["ANTHROPIC_DEFAULT_HAIKU_MODEL"]), ("local-coder", "local-small"))
        env = endpoint(model=None, context_tokens=None).child_env(AMBIENT)
        for var in MAIN_MODEL_VARS + SMALL_MODEL_VARS + ("CLAUDE_CODE_MAX_CONTEXT_TOKENS",):
            self.assertNotIn(var, env)                          # Claude Code's own defaults (the Anthropic API)

    def test_missing_key_is_refused_without_falling_back(self):
        for value in (None, "", "   "):
            ambient = dict(AMBIENT)
            if value is None:
                ambient.pop("MY_ENDPOINT_KEY")
            else:
                ambient["MY_ENDPOINT_KEY"] = value
            with self.subTest(value=value):
                problem = endpoint().readiness_problem(ambient)
                self.assertIn("$MY_ENDPOINT_KEY is not set", problem)
                with self.assertRaises(ValueError):
                    endpoint().child_env(ambient)

    def test_claude_codes_own_retries_are_capped_unless_the_operator_set_them(self):
        self.assertEqual(endpoint().child_env(AMBIENT)[MAX_RETRIES_VAR], str(DEFAULT_MAX_RETRIES))
        self.assertEqual(endpoint().child_env({**AMBIENT, MAX_RETRIES_VAR: "7"})[MAX_RETRIES_VAR], "7")

    def test_the_key_never_appears_in_repr_describe_or_errors(self):
        ep = endpoint()
        self.assertNotIn(KEY, repr(ep))
        self.assertNotIn(KEY, ep.describe())
        self.assertIn("$MY_ENDPOINT_KEY", ep.describe())
        bad = endpoint(base_url="ftp://x").readiness_problem(AMBIENT)
        self.assertNotIn(KEY, bad)


class ValidationTests(unittest.TestCase):
    def test_base_urls(self):
        good = ["https://api.anthropic.com", "http://localhost:8080", "http://gpu-host:4000/", "https://proxy.test/anthropic"]
        for url in good:
            with self.subTest(url=url):
                self.assertIsNone(base_url_problem(url))
        bad = {
            "": "non-empty", None: "non-empty", "gpu-host:8080": "http", "ftp://gpu-host": "http",
            "http://": "host", "http://user:pw@gpu-host": "credentials", "http://gpu-host?key=1": "query",
            "http://gpu-host:8080/v1": "/v1", "http://gpu-host:8080/v1/": "/v1", "http://gpu-host:99999": "valid URL",
        }
        for url, why in bad.items():
            with self.subTest(url=url):
                self.assertIn(why, base_url_problem(url))

    def test_api_key_env_is_a_name_not_a_key(self):
        self.assertIsNone(env_name_problem("LLAMA_SERVER_KEY"))
        for value in ("", "sk-ant-api03-abc", "has space", "1STARTS_WITH_DIGIT", None, 3):
            with self.subTest(value=value):
                problem = env_name_problem(value)
                self.assertIn("NAME of an environment variable", problem)
                if isinstance(value, str) and value:
                    self.assertNotIn(value, problem)


# What Claude Code 2.1 printed against a localhost stub answering every request with 401
# `authentication_error`, once its own retries ran out: exit 1 and an `is_error` envelope.
REJECTED = {
    "x-api-key": "Invalid API key \u00b7 Fix external API key",
    "bearer": "Not logged in \u00b7 Please run /login",
}


def rejected(text):
    return subprocess.CompletedProcess(
        args=["claude"], returncode=1, stderr="",
        stdout=json.dumps({"result": text, "is_error": True, "total_cost_usd": 0.0}),
    )


@patch("gardener.dispatch.start_transcript_watcher")
@patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
@patch("gardener.dispatch._run_in_process_group")
class RejectedKeyTests(unittest.TestCase):
    """A rejected endpoint key ends the dispatch at once (no auth retry, no sleep) as a
    `blocked` result whose reason names the key's variable. The subscription keeps its retries."""

    def setUp(self):
        self.slept = []
        env = patch.dict("os.environ", {"MY_ENDPOINT_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)

    def run_claude(self, **kw):
        return dispatch.run_claude(dispatch.Mode.REPORT, "p", Path("/tmp"), auth_backoff_seconds=(30, 120, 300),
                                   sleep_fn=self.slept.append, **kw)

    def test_a_rejected_key_is_final_and_blocked_at_once(self, mock_run, _which, _watch):
        for header, text in REJECTED.items():
            with self.subTest(auth_header=header):
                mock_run.reset_mock()
                mock_run.return_value = rejected(text)
                res = self.run_claude(endpoint=endpoint(auth_header=header))
                self.assertEqual(mock_run.call_count, 1)
                self.assertEqual(self.slept, [])
                self.assertTrue(res.auth_failed)
                self.assertTrue(res.blocked)
                self.assertFalse(res.ok)
                self.assertIn("$MY_ENDPOINT_KEY", res.failure_reason)
                self.assertIn("http://gpu-host:8080", res.failure_reason)
                self.assertNotIn(KEY, res.failure_reason + repr(res))

    def test_the_subscription_still_retries_auth_failures(self, mock_run, _which, _watch):
        mock_run.return_value = rejected(REJECTED["bearer"])
        res = self.run_claude()
        self.assertEqual(mock_run.call_count, 4)
        self.assertEqual(self.slept, [30, 120, 300])
        self.assertTrue(res.auth_failed)
        self.assertEqual(res.failure_reason, "")

    def test_other_endpoint_failures_are_untouched(self, mock_run, _which, _watch):
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude"], returncode=1, stderr="",
            stdout=json.dumps({"result": "tests failed: 3 assertions", "is_error": True}))
        res = self.run_claude(endpoint=endpoint())
        self.assertEqual((mock_run.call_count, self.slept), (1, []))
        self.assertFalse(res.blocked)
        self.assertEqual(res.failure_reason, "")


if __name__ == "__main__":
    unittest.main()
