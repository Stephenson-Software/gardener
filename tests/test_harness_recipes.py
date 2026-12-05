"""The coding-agent recipes in examples/harnesses/ (docs/RECIPES.md), each
run for real through `dispatch.run_command_harness` (gardener's own reader of
the command contract) against a FAKE agent binary on PATH.

The fakes (`aider`, `goose`, `gh`) are tiny Python scripts that record their
argv, environment and stdin and do something plausible. The model endpoint
is a loopback HTTP server this file starts. Nothing here reaches a real
model, a real agent CLI, or GitHub: the `gh` on PATH is the fake, and the
clone pushes to a bare repository in a temp dir.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from gardener import dispatch
from gardener.dispatch import DispatchError, HarnessConfig, Harness, Mode
from gardener.routing import escalation_trigger

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPES = REPO_ROOT / "examples" / "harnesses"
AIDER_AGENT = RECIPES / "aider_agent.py"
GOOSE_AGENT = RECIPES / "goose_agent.py"
TEND_PROMPT = "Headless preamble.\n\n/recipe-stub-dev-loop\n"
PROMPT = "Check the repo against the conventions.\nGARDENER_SUMMARY: please\n"

# One fake for all three binaries: it records the call, then acts on
# $STUB_BEHAVIOUR. `name` is the script's own file name.
STUB = r'''#!{python}
import json, os, subprocess, sys, time
name = os.path.basename(sys.argv[0])
record_dir = os.environ["STUB_RECORD_DIR"]
stdin = "" if name == "aider" else sys.stdin.read() if name == "goose" else ""
n = len([f for f in os.listdir(record_dir) if f.startswith(name + "-")])
with open(os.path.join(record_dir, f"{{name}}-{{n}}.json"), "w") as f:
    json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd(), "stdin": stdin,
               "env": {{k: v for k, v in os.environ.items()
                       if k.startswith(("GARDENER_", "GOOSE_", "OPENAI_", "ANTHROPIC_")) or k == "PATH"}}}}, f)
behaviour = os.environ.get("STUB_BEHAVIOUR", "ok")

def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)

if name == "gh":
    if sys.argv[1:3] == ["pr", "create"]:
        print("https://github.example/owner/repo/pull/7")
    sys.exit(0)
if behaviour == "sleep":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    open(os.path.join(record_dir, "child.pid"), "w").write(str(child.pid))
    time.sleep(600)
if behaviour == "fail":
    print("agent blew up")
    sys.exit(3)
if name == "aider":
    os.makedirs(".aider.tags.cache.v4", exist_ok=True)
    open(os.path.join(".aider.tags.cache.v4", "cache.db"), "w").write("x")
    if behaviour == "commit":
        open("CONTRIBUTING.md", "w").write("# Contributing\n")
        git("add", "CONTRIBUTING.md")
        git("commit", "-q", "-m", "Add a contributing guide")
    print("Tokens: 1.2k sent, 300 received.")
    sys.exit(0)
if name == "goose":
    if behaviour == "write":
        open("README.md", "a").write("edited\n")
    if behaviour == "gh":
        for args in (["pr", "merge", "1"], ["pr", "create", "--fill"], ["api", "repos/x"]):
            rc = subprocess.run(["gh", *args], capture_output=True).returncode
            print("gh " + " ".join(args) + " -> " + str(rc))
    print("Opened https://github.example/owner/repo/pull/8\nGARDENER_SUMMARY: done")
    sys.exit(0)
'''


class _Endpoint(http.server.BaseHTTPRequestHandler):
    status = 200
    seen: list = []

    def do_GET(self):  # noqa: N802 (http.server's name)
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(type(self).status)
        self.end_headers()
        self.wfile.write(b'{"data": []}')

    def log_message(self, *args):
        pass


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "the fakes are shebang scripts, and the timeout tests read /proc")
class RecipeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gardener-recipes-test-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        ident = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        self.env = {
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            "STUB_RECORD_DIR": str(self.tmp / "records"),
            "PYTHONPATH": str(REPO_ROOT),
            # The operator's own git config (signing, hooks) stays out of the fixtures.
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GARDENER_HARNESS_MODEL": "openai/local-coder",
            **ident,
        }
        cleared = [k for k in os.environ if k.startswith(("GARDENER_", "GOOSE_", "OPENAI_", "ANTHROPIC_", "AIDER_"))]
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in cleared:
            if k not in self.env:
                os.environ.pop(k, None)
        self.records = self.tmp / "records"
        self.records.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("aider", "goose", "gh"):
            path = self.bin / name
            path.write_text(STUB.format(python=sys.executable))
            path.chmod(0o755)

        self.origin = self.tmp / "origin.git"
        _git("init", "-q", "--bare", str(self.origin), cwd=self.tmp)
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
        self.clone = self.tmp / "clone"
        _git("init", "-q", str(self.clone), cwd=self.tmp)
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.clone)
        (self.clone / "README.md").write_text("# repo\n")
        cmd_dir = self.clone / ".claude" / "commands"
        cmd_dir.mkdir(parents=True)
        (cmd_dir / "recipe-stub-dev-loop.md").write_text(
            "---\ndescription: x\n---\nDEV LOOP STEPS: run the tests\n")
        _git("add", "-A", cwd=self.clone)
        _git("commit", "-q", "-m", "Initial commit", cwd=self.clone)
        _git("remote", "add", "origin", str(self.origin), cwd=self.clone)
        _git("push", "-q", "origin", "main", cwd=self.clone)

        self.conventions = self.tmp / "conventions"
        (self.conventions / "docs").mkdir(parents=True)
        (self.conventions / "README.md").write_text("# conventions\n")
        (self.conventions / "docs" / "CI.md").write_text("ci\n")
        (self.conventions / "notes.txt").write_text("not markdown\n")

        _Endpoint.status = 200
        _Endpoint.seen = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Endpoint)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]


    def assertChildGone(self):
        """The agent's own child (a build it started) died with it."""
        pid = int((self.records / "child.pid").read_text())
        for _ in range(50):  # the orphan is reaped by init shortly after the kill
            try:
                with open(f"/proc/{pid}/stat") as f:
                    if f.read().split(") ")[-1].startswith("Z"):
                        return
            except FileNotFoundError:
                return
            time.sleep(0.1)
        self.fail(f"agent child {pid} survived the timeout")

    def record(self, name: str, n: int = 0) -> dict:
        return json.loads((self.records / f"{name}-{n}.json").read_text())

    def recorded(self, name: str) -> list:
        return sorted(p.name for p in self.records.glob(f"{name}-*.json"))

    def dispatch(self, script: Path, mode: Mode, *, timeout: int = 60, unscoped=None, mode_spec=None,
                 add_dirs=None, model="openai/local-coder", prompt=PROMPT):
        config = HarnessConfig(
            harness=Harness.COMMAND,
            command=(sys.executable, str(script)),
            unscoped_modes=frozenset(unscoped if unscoped is not None else {mode}),
        )
        return dispatch.run_command_harness(
            mode, prompt, self.clone, config, add_dirs=add_dirs, model=model, timeout=timeout,
            mode_spec=mode_spec,
        )


class TestAiderRecipe(RecipeTestBase):
    def setUp(self):
        super().setUp()
        os.environ["OPENAI_API_BASE"] = f"http://127.0.0.1:{self.port}/v1"
        os.environ["OPENAI_API_KEY"] = "sk-test-not-a-real-key"

    def test_implement_runs_aider_and_opens_a_pr_without_merging(self):
        os.environ["STUB_BEHAVIOUR"] = "commit"
        # Even a merge-eligible spec never makes the wrapper merge.
        spec = dispatch.ModeSpec(
            tools=dispatch.MODE_SPECS[Mode.IMPLEMENT].tools,
            permission_mode="default",
            allowed_tools=(*dispatch.MODE_SPECS[Mode.IMPLEMENT].allowed_tools, dispatch.MERGE_ALLOWED_TOOL),
        )
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT, add_dirs=[self.conventions], mode_spec=spec)

        self.assertTrue(result.ok, result.result_text + result.stderr)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("GARDENER_SUMMARY: aider made 1 commit(s)", result.result_text)
        self.assertIn("https://github.example/owner/repo/pull/7", result.result_text)
        self.assertTrue(result.session_id.startswith("aider:feature/gardener-aider-"))

        call = self.record("aider")
        argv = call["argv"]
        self.assertEqual(argv[:4], ["--model", "openai/local-coder", "--message-file", argv[3]])
        message_file = Path(argv[3])
        self.assertFalse(str(message_file).startswith(str(self.clone)))
        flags_end = 4 + len(
            ("--yes-always", "--no-suggest-shell-commands", "--no-auto-test", "--no-gitignore",
             "--no-check-update", "--no-show-release-notes", "--analytics-disable",
             "--no-show-model-warnings", "--no-detect-urls", "--no-fancy-input", "--no-pretty",
             "--no-stream", "--no-restore-chat-history"))
        self.assertEqual(argv[4:flags_end], [
            "--yes-always", "--no-suggest-shell-commands", "--no-auto-test", "--no-gitignore",
            "--no-check-update", "--no-show-release-notes", "--analytics-disable",
            "--no-show-model-warnings", "--no-detect-urls", "--no-fancy-input", "--no-pretty",
            "--no-stream", "--no-restore-chat-history"])
        rest = argv[flags_end:]
        self.assertEqual(rest[0], "--chat-history-file")
        self.assertEqual(rest[2], "--input-history-file")
        self.assertEqual(Path(rest[1]).parent, message_file.parent)
        self.assertEqual(rest[4:], ["--read", str(self.conventions / "README.md"),
                                    "--read", str(self.conventions / "docs" / "CI.md")])
        self.assertEqual(Path(call["cwd"]).resolve(), self.clone.resolve())
        env = call["env"]
        self.assertEqual(env["OPENAI_API_BASE"], f"http://127.0.0.1:{self.port}/v1")
        self.assertEqual(env["GARDENER_HARNESS_MODE"], "implement")
        self.assertTrue(json.loads(env["GARDENER_HARNESS_SPEC"])["merge_allowed"])
        self.assertFalse(message_file.exists(), "the temp prompt file outlives the run")

        self.assertEqual(_Endpoint.seen, [("/v1/models", "Bearer sk-test-not-a-real-key")])

        gh_calls = [self.record("gh", i)["argv"] for i in range(len(self.recorded("gh")))]
        self.assertEqual(len(gh_calls), 1)
        branch = result.session_id[len("aider:"):]
        self.assertEqual(gh_calls[0][:4], ["pr", "create", "--head", branch])
        self.assertEqual(gh_calls[0][5], "Add a contributing guide")
        self.assertIn("drafted during a Gardener session", gh_calls[0][7])
        self.assertIn(branch, _git("ls-remote", "--heads", str(self.origin), cwd=self.tmp))
        # aider's repo-map cache is cleaned out of the clone.
        self.assertEqual(_git("status", "--porcelain", cwd=self.clone), "")

    def test_no_commits_is_a_failed_run(self):
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT)
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("aider made no commits", result.result_text)
        self.assertIn("Tokens: 1.2k sent", result.result_text)
        self.assertEqual(self.recorded("gh"), [])
        self.assertEqual(escalation_trigger(result), "error")

    def test_agent_exit_code_fails_the_run(self):
        os.environ["STUB_BEHAVIOUR"] = "fail"
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT)
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("aider exited 3", result.result_text)
        self.assertFalse(result.blocked)

    def test_unreachable_endpoint_is_tempfail_and_blocked(self):
        os.environ["OPENAI_API_BASE"] = f"http://127.0.0.1:{_closed_port()}/v1"
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 75)
        self.assertTrue(result.blocked)
        self.assertEqual(escalation_trigger(result), "tempfail")
        self.assertIn("unreachable", result.result_text)
        self.assertEqual(self.recorded("aider"), [])

    def test_rejected_key_is_tempfail_and_never_echoes_the_key(self):
        _Endpoint.status = 401
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 75)
        self.assertTrue(result.blocked)
        self.assertIn("rejected the key in $OPENAI_API_KEY", result.result_text)
        self.assertNotIn("sk-test-not-a-real-key", result.raw_stdout + result.stderr)

    def test_missing_aider_is_tempfail(self):
        os.environ["AIDER_BIN"] = "no-such-aider-binary"
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 75)
        self.assertTrue(result.blocked)

    def test_timeout_kills_aider_and_reports_before_gardener_would(self):
        os.environ["STUB_BEHAVIOUR"] = "sleep"
        result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT, timeout=12)
        # Reserve is capped at a quarter of a short timeout: 12 - 3 = 9 s.
        self.assertFalse(result.timed_out, "gardener had to kill the wrapper itself")
        self.assertEqual(result.exit_code, 1)
        self.assertIn("aider timed out after 9s", result.result_text)
        self.assertChildGone()

    def test_refuses_other_modes(self):
        for mode in (Mode.REPORT, Mode.FILE_ISSUE):
            result = self.dispatch(AIDER_AGENT, mode)
            self.assertEqual(result.exit_code, 2, mode)
            self.assertIn("only serves implement", result.result_text)
            self.assertFalse(result.blocked)
        self.assertEqual(self.recorded("aider"), [])

    def test_refuses_a_clone_that_configures_aider(self):
        for name in (".aider.conf.yml", ".env"):
            path = self.clone / name
            path.write_text("openai-api-base: http://elsewhere.example\n")
            result = self.dispatch(AIDER_AGENT, Mode.IMPLEMENT)
            path.unlink()
            self.assertEqual(result.exit_code, 2, name)
            self.assertIn(f"has its own {name}", result.result_text)
        self.assertEqual(self.recorded("aider"), [])


class TestGooseRecipe(RecipeTestBase):
    def setUp(self):
        super().setUp()
        os.environ["GOOSE_PROVIDER"] = "openai"
        os.environ["OPENAI_HOST"] = f"http://127.0.0.1:{self.port}"
        os.environ["OPENAI_API_KEY"] = "sk-test-not-a-real-key"

    def test_implement_builds_the_goose_invocation(self):
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT, model="local-coder")
        self.assertTrue(result.ok, result.result_text + result.stderr)
        self.assertIn("GARDENER_SUMMARY: done", result.result_text)
        self.assertEqual(result.session_id, "goose:openai:local-coder")

        call = self.record("goose")
        argv = call["argv"]
        self.assertEqual(argv[:-4], [
            "run", "--no-session", "--quiet", "--output-format", "text",
            "--provider", "openai", "--model", "local-coder",
            "--with-builtin", "developer", "--max-turns", "300"])
        self.assertEqual(argv[-4], "--system")
        self.assertEqual(argv[-2:], ["--instructions", "-"])
        system = argv[-3]
        self.assertIn("`implement` mode", system)
        self.assertIn("Bash(gh pr create *)", system)
        self.assertIn("must NOT merge", system)
        self.assertEqual(call["stdin"], PROMPT)
        env = call["env"]
        self.assertEqual(env["GOOSE_MODE"], "auto")
        self.assertEqual(env["GOOSE_TELEMETRY_ENABLED"], "false")
        self.assertEqual(env["GARDENER_HARNESS_MODE"], "implement")
        shim_dir = env["PATH"].split(os.pathsep)[0]
        self.assertNotEqual(shim_dir, str(self.bin))
        self.assertFalse(Path(shim_dir).exists(), "the gh shim outlives the run")
        self.assertEqual(_Endpoint.seen[0][0], "/")

    def test_gh_shim_passes_only_the_specs_gh_commands(self):
        os.environ["STUB_BEHAVIOUR"] = "gh"
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT)
        self.assertIn("gh pr merge 1 -> 1", result.result_text)
        self.assertIn("gh pr create --fill -> 0", result.result_text)
        self.assertIn("gh api repos/x -> 1", result.result_text)
        self.assertEqual([self.record("gh", i)["argv"] for i in range(len(self.recorded("gh")))],
                         [["pr", "create", "--fill"]])

    def test_gh_shim_passes_merge_when_the_spec_allows_it(self):
        os.environ["STUB_BEHAVIOUR"] = "gh"
        spec = dispatch.tend_mode_spec(allow_merge_eligible=True)
        result = self.dispatch(GOOSE_AGENT, Mode.TEND, mode_spec=spec, prompt=TEND_PROMPT)
        self.assertIn("gh pr merge 1 -> 0", result.result_text)
        self.assertIn("gh api repos/x -> 1", result.result_text)

    def test_tend_inlines_the_dev_loop_command(self):
        result = self.dispatch(GOOSE_AGENT, Mode.TEND, mode_spec=dispatch.tend_mode_spec(False),
                               prompt=TEND_PROMPT)
        self.assertTrue(result.ok, result.result_text + result.stderr)
        stdin = self.record("goose")["stdin"]
        self.assertIn("DEV LOOP STEPS: run the tests", stdin)
        self.assertNotIn("\n/recipe-stub-dev-loop\n", stdin)

    def test_file_issue_that_changes_the_clone_fails(self):
        os.environ["STUB_BEHAVIOUR"] = "write"
        result = self.dispatch(GOOSE_AGENT, Mode.FILE_ISSUE)
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("file-issue run changed the clone", result.result_text)

    def test_unreachable_host_is_tempfail_and_blocked(self):
        os.environ["OPENAI_HOST"] = f"http://127.0.0.1:{_closed_port()}"
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 75)
        self.assertTrue(result.blocked)
        self.assertEqual(escalation_trigger(result), "tempfail")
        self.assertEqual(self.recorded("goose"), [])

    def test_missing_key_is_tempfail(self):
        os.environ.pop("OPENAI_API_KEY")
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 75)
        self.assertIn("$OPENAI_API_KEY is not set", result.result_text)

    def test_agent_exit_code_fails_the_run(self):
        os.environ["STUB_BEHAVIOUR"] = "fail"
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("goose exited 3", result.result_text)
        self.assertIn("agent blew up", result.result_text)

    def test_timeout_kills_goose_and_its_children(self):
        os.environ["STUB_BEHAVIOUR"] = "sleep"
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT, timeout=12)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("goose timed out after 9s", result.result_text)
        self.assertChildGone()

    def test_refuses_report_and_unknown_providers(self):
        self.assertEqual(self.dispatch(GOOSE_AGENT, Mode.REPORT).exit_code, 2)
        os.environ["GOOSE_PROVIDER"] = "somecloud"
        result = self.dispatch(GOOSE_AGENT, Mode.IMPLEMENT)
        self.assertEqual(result.exit_code, 2)
        self.assertIn("GOOSE_PROVIDER must be one of", result.result_text)
        self.assertEqual(self.recorded("goose"), [])


class TestWriteModesStayRefusedWithoutOptIn(RecipeTestBase):
    """gardener's own gate, not the recipes': without the mode in
    GARDENER_HARNESS_ALLOW_UNSCOPED no recipe is even started."""

    def test_write_modes_are_refused_before_the_wrapper_runs(self):
        for script in (AIDER_AGENT, GOOSE_AGENT):
            for mode in (Mode.IMPLEMENT, Mode.FILE_ISSUE):
                with self.assertRaisesRegex(DispatchError, "GARDENER_HARNESS_ALLOW_UNSCOPED"):
                    self.dispatch(script, mode, unscoped=set())
        self.assertEqual(os.listdir(self.records), [])


if __name__ == "__main__":
    unittest.main()
