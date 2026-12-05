#!/usr/bin/env python3
"""A `command` harness that runs gardener's write modes (`implement`,
`file-issue`, `tend`) with goose (https://github.com/aaif-goose/goose)
against an OpenAI- or Anthropic-compatible endpoint. See docs/RECIPES.md
for the full recipe and, above all, what it does not protect against.

goose is a general agent with a shell. Nothing here can confine that shell
the way Claude Code's `--allowedTools` confines a gardener run, so this
wrapper only does what a wrapper can:

1. refuse `report` and `create-dev-loop` (use Claude Code or
   ollama_report_agent.py for report)
2. check the provider is configured and its host answers; if not, exit 75
   with `"blocked": true`
3. for `tend`, inline the `/<slug>-dev-loop` command text with gardener's
   own `dev_loop.inline_command` (goose has no slash commands)
4. run `goose run --no-session -q -i -` with the prompt on stdin, the spec
   restated as `--system` instructions, and a `gh` shim first on PATH that
   lets through only the `gh` subcommands the spec allows. Both are
   instructions and a speed bump, not a boundary: the shell can reach the
   real `gh`, `curl` or anything else on the machine
5. for `file-issue`, fail the run if the clone changed (the mode has no
   file-write tools on Claude Code)

    GARDENER_HARNESS=command
    GARDENER_HARNESS_COMMAND="python3 /path/to/gardener/examples/harnesses/goose_agent.py"
    GARDENER_HARNESS_ALLOW_UNSCOPED=implement,file-issue   # and tend, if you accept it
    GARDENER_HARNESS_MODEL=<model your endpoint serves>
    GOOSE_PROVIDER=openai          # OpenAI-compatible: OPENAI_HOST, OPENAI_BASE_PATH, OPENAI_API_KEY
    OPENAI_HOST=http://your-model-server.example:8000
    OPENAI_API_KEY=...
    # or GOOSE_PROVIDER=anthropic with ANTHROPIC_HOST and ANTHROPIC_API_KEY

Optional:

    GOOSE_BIN=goose                # the goose executable
    GOOSE_RECIPE_MAX_TURNS=300     # passed as --max-turns
    GOOSE_RECIPE_RESERVE=30        # seconds kept back to report before gardener's timeout

Stdlib-only, like gardener itself.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _recipe_common as rc  # noqa: E402

SERVED_MODES = ("implement", "file-issue", "tend")
#: GOOSE_PROVIDER -> (host variable, default host, key variable). From
#: goose's provider table (documentation/docs/getting-started/providers.md).
PROVIDERS = {
    "openai": ("OPENAI_HOST", "https://api.openai.com", "OPENAI_API_KEY"),
    "anthropic": ("ANTHROPIC_HOST", "https://api.anthropic.com", "ANTHROPIC_API_KEY"),
}
DEFAULT_MAX_TURNS = 300
DEFAULT_RESERVE = 30


def build_argv(goose: str, provider: str, model: str, system: str, max_turns: int) -> list:
    return [goose, "run", "--no-session", "--quiet", "--output-format", "text",
            "--provider", provider, "--model", model,
            "--with-builtin", "developer",
            "--max-turns", str(max_turns),
            "--system", system,
            "--instructions", "-"]


def build_env(shim_dir: str) -> dict:
    env = dict(os.environ)
    # The approve modes wait for a person at a prompt; a headless run has
    # none, so it would sit there until gardener's timeout.
    env["GOOSE_MODE"] = "auto"
    env.setdefault("GOOSE_TELEMETRY_ENABLED", "false")
    env["PATH"] = shim_dir + os.pathsep + env.get("PATH", "")
    return env


def inline_dev_loop(prompt: str, cwd: str) -> str:
    """The tend prompt with its `/<slug>-dev-loop` line replaced by the
    command's text, exactly as gardener's lean Claude Code path does it."""
    from gardener import dev_loop  # gardener's own package: the recipe runs where gardener does

    return dev_loop.inline_command(prompt, cwd)


def main() -> int:
    prompt = sys.stdin.read()
    cwd = os.getcwd()
    mode = os.environ.get("GARDENER_HARNESS_MODE", "")
    if mode not in SERVED_MODES:
        return rc.finish(f"goose_agent serves {', '.join(SERVED_MODES)}, not {mode!r}", rc.EXIT_REFUSED)
    model = os.environ.get("GARDENER_HARNESS_MODEL", "").strip() or os.environ.get("GOOSE_MODEL", "").strip()
    if not model:
        return rc.finish("no model: set GARDENER_HARNESS_MODEL (or GOOSE_MODEL)", rc.EXIT_REFUSED)
    provider = os.environ.get("GOOSE_PROVIDER", "").strip()
    if provider not in PROVIDERS:
        return rc.finish(f"GOOSE_PROVIDER must be one of {', '.join(PROVIDERS)}, not {provider!r}",
                         rc.EXIT_REFUSED)
    host_env, default_host, key_env = PROVIDERS[provider]
    if not os.environ.get(key_env):
        return rc.finish(f"${key_env} is not set", rc.EX_TEMPFAIL)
    try:
        timeout = rc.int_env("GARDENER_HARNESS_TIMEOUT", 1800)
        max_turns = rc.int_env("GOOSE_RECIPE_MAX_TURNS", DEFAULT_MAX_TURNS)
        reserve = rc.int_env("GOOSE_RECIPE_RESERVE", DEFAULT_RESERVE)
    except ValueError as e:
        return rc.finish(f"bad setting: {e}", rc.EXIT_REFUSED)

    goose = shutil.which(os.environ.get("GOOSE_BIN", "goose"))
    if goose is None:
        return rc.finish("goose is not installed here (GOOSE_BIN / PATH)", rc.EX_TEMPFAIL)
    real_gh = shutil.which("gh")
    if real_gh is None:
        return rc.finish("gh is not installed here", rc.EX_TEMPFAIL)

    if mode == "tend":
        try:
            prompt = inline_dev_loop(prompt, cwd)
        except ImportError:
            return rc.finish("tend needs gardener importable here, to inline the dev-loop command",
                             rc.EXIT_REFUSED)
        except Exception as e:  # dev_loop.CommandNotFoundError, kept generic so the import stays lazy
            return rc.finish(f"cannot inline the dev-loop command: {e}", rc.EXIT_REFUSED)

    host = os.environ.get(host_env, "").strip().rstrip("/") or default_host
    down = rc.probe(host)
    if down:
        return rc.finish(f"model endpoint unavailable: {down}", rc.EX_TEMPFAIL)

    spec = rc.load_spec()
    before = rc.tree_state(cwd) if mode == "file-issue" else None
    with tempfile.TemporaryDirectory(prefix="gardener-goose-") as shim_dir:
        rc.write_gh_shim(shim_dir, real_gh, rc.gh_prefixes(spec), "goose")
        argv = build_argv(goose, provider, model, rc.describe_spec(mode, spec), max_turns)
        budget = rc.agent_budget(timeout, reserve)
        run = rc.run_agent(argv, cwd=cwd, env=build_env(shim_dir), stdin_text=prompt, timeout=budget)

    session = f"goose:{provider}:{model}"
    if run.timed_out:
        return rc.finish(f"goose timed out after {budget}s\n\n{rc.tail(run.output)}", rc.EXIT_FAILED, session)
    if run.returncode != 0:
        return rc.finish(f"goose exited {run.returncode}\n\n{rc.tail(run.output)}", rc.EXIT_FAILED, session)
    if before is not None and rc.tree_state(cwd) != before:
        return rc.finish("file-issue run changed the clone (HEAD or working tree)\n\n"
                         + rc.tail(run.output), rc.EXIT_FAILED, session)
    return rc.finish(rc.tail(run.output), rc.EXIT_OK, session)


if __name__ == "__main__":
    sys.exit(main())
