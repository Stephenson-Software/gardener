"""Shared plumbing for the coding-agent recipes in this directory
(aider_agent.py, goose_agent.py). See docs/RECIPES.md.

Each recipe is a `command` harness (docs/HARNESSES.md): gardener runs it in
the target clone with the prompt on stdin and the mode, spec, model and
timeout in the environment, and reads one JSON object from its stdout.

Exit codes every recipe uses:

    0   the agent ran to completion
    1   the agent ran and failed, or ran out of time
    2   refused before starting: a mode the recipe doesn't serve, a missing
        setting, or a clone it won't run in
    75  EX_TEMPFAIL: the agent or its model endpoint isn't available on this
        device right now. The JSON says `"blocked": true`, so an overnight
        batch stops instead of failing every repo, and a routed run moves to
        its next provider (`tempfail`)

Stdlib-only, like gardener itself. Python puts this file's directory on
`sys.path` when a recipe runs as a script, which is how they import it.
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EX_TEMPFAIL = 75

#: Seconds an endpoint probe may take before the endpoint counts as down.
PROBE_TIMEOUT = 10
#: How much of the run's output is kept in the result (the tail).
RESULT_TAIL_CHARS = 6000


def emit(result: str, *, is_error: bool, session_id: Optional[str] = None, blocked: bool = False) -> None:
    """Print the one JSON object gardener reads (docs/HARNESSES.md, "Output").
    No cost: the recipes can't know what a run cost, and gardener records a
    missing `total_cost_usd` as unknown."""
    print(json.dumps({
        "result": result,
        "is_error": is_error,
        "blocked": blocked,
        "session_id": session_id,
        "permission_denials": [],
    }))


def finish(result: str, code: int, session_id: Optional[str] = None) -> int:
    """Emit the result for exit `code` and return the code."""
    emit(result, is_error=code != EXIT_OK, session_id=session_id, blocked=code == EX_TEMPFAIL)
    return code


def int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    value = int(raw)  # a malformed value is a ValueError, reported as a refusal
    if value <= 0:
        raise ValueError(f"{name} must be a positive whole number, got {raw!r}")
    return value


def load_spec() -> dict:
    """GARDENER_HARNESS_SPEC as a dict ({} when unset or not an object)."""
    try:
        spec = json.loads(os.environ.get("GARDENER_HARNESS_SPEC", "") or "{}")
    except json.JSONDecodeError:
        return {}
    return spec if isinstance(spec, dict) else {}


def agent_budget(timeout: int, reserve: int) -> int:
    """Seconds the agent itself may run: gardener's timeout less time kept
    back for the recipe's own work afterwards, so the recipe can still
    report before gardener kills it. The reserve never takes more than a
    quarter of a short timeout."""
    return max(1, timeout - min(reserve, timeout // 4))


def probe(url: str, headers: Optional[dict] = None, key_env: str = "") -> Optional[str]:
    """None if `url` answers, else why it's unavailable. Any HTTP answer
    counts as up, except 401/403 when `key_env` names the key that was sent
    (the key was rejected, which a retry won't fix) and 5xx (the server is
    up but can't serve)."""
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT):
            return None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) and key_env:
            return f"{url} rejected the key in ${key_env} (HTTP {e.code})"
        if e.code >= 500:
            return f"{url} answered HTTP {e.code}"
        return None
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        return f"{url} is unreachable: {reason}"


@dataclass
class AgentRun:
    returncode: Optional[int]  # None: killed at the deadline
    output: str  # stdout and stderr, interleaved

    @property
    def timed_out(self) -> bool:
        return self.returncode is None


def run_agent(argv: list, *, cwd: str, env: dict, stdin_text: Optional[str], timeout: int) -> AgentRun:
    """Run the agent CLI in its own process group, killing the whole group
    at `timeout` (an agent's shell commands are its children)."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(stdin_text, timeout=timeout)
        return AgentRun(proc.returncode, out or "")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        out, _ = proc.communicate()
        return AgentRun(None, out or "")


def git(*args: str, cwd: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)


def tree_state(cwd: str) -> str:
    """HEAD plus `git status --porcelain`: what gardener itself compares for
    a report run (dispatch._tree_snapshot)."""
    head = git("rev-parse", "HEAD", cwd=cwd).stdout
    status = git("status", "--porcelain", cwd=cwd).stdout
    return head + status


def tail(text: str, limit: int = RESULT_TAIL_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else "...\n" + text[-limit:]


def gh_prefixes(spec: dict) -> list:
    """The `gh` subcommands the spec pre-approves, as word lists:
    `Bash(gh pr create *)` -> ["pr", "create"], `Bash(gh issue *)` ->
    ["issue"]. A pattern with a wildcard inside a word is skipped, so it
    never widens into something broader than it says."""
    prefixes = []
    for pattern in spec.get("allowed_tools") or []:
        if not (isinstance(pattern, str) and pattern.startswith("Bash(gh ") and pattern.endswith(")")):
            continue
        words = pattern[len("Bash(gh "):-1].split()
        if words and words[-1] == "*":
            words = words[:-1]
        if words and not any("*" in w for w in words):
            prefixes.append(words)
    return prefixes


GH_SHIM = """#!{python}
# Written by gardener's {recipe} recipe for one run. It lets through only the
# `gh` subcommands GARDENER_HARNESS_SPEC pre-approves. The agent can get past
# it (by calling {real_gh} directly, or the API with curl), so it is a check
# on an agent that follows its instructions, not a boundary.
import os, sys
ALLOWED = {prefixes!r}
args = sys.argv[1:]
if any(args[:len(p)] == p for p in ALLOWED):
    os.execv({real_gh!r}, [{real_gh!r}] + args)
sys.stderr.write("gh " + " ".join(args) + ": not allowed in this gardener run "
                 "(allowed: " + ", ".join("gh " + " ".join(p) for p in ALLOWED) + ")\\n")
sys.exit(1)
"""


def write_gh_shim(directory: str, real_gh: str, prefixes: list, recipe: str) -> str:
    """Write a `gh` shim into `directory` (to be put first on the agent's
    PATH) and return its path."""
    path = os.path.join(directory, "gh")
    with open(path, "w", encoding="utf-8") as f:
        f.write(GH_SHIM.format(python=sys.executable, recipe=recipe, real_gh=real_gh, prefixes=prefixes))
    os.chmod(path, 0o755)
    return path


def describe_spec(mode: str, spec: dict) -> str:
    """The spec restated as instructions for an agent that can't enforce it."""
    allowed = ", ".join(shlex.quote(p) for p in spec.get("allowed_tools") or []) or "(none)"
    merge = "may" if spec.get("merge_allowed") else "must NOT"
    return (
        f"You are running unattended for gardener in `{mode}` mode. No human will answer "
        f"questions or approve anything: do not ask, decide or stop. Stay inside this scope, "
        f"which gardener would enforce on Claude Code and is trusting you to keep here: "
        f"tools {', '.join(spec.get('tools') or []) or '(none)'}; shell commands only matching "
        f"{allowed}. You {merge} merge a pull request. Work only in the current directory"
        + (f" and read-only in {', '.join(spec.get('add_dirs') or [])}" if spec.get("add_dirs") else "")
        + "."
    )
