#!/usr/bin/env python3
"""A `command` harness that runs gardener's `implement` mode with aider
(https://aider.chat) against an OpenAI-compatible endpoint. See
docs/RECIPES.md for the full recipe and what it does not protect against.

aider is an editor, not a shell agent: it edits files and commits them, and
nothing else. This wrapper does the rest of `implement` itself, so the model
never gets a shell:

1. refuse any mode but `implement`, a dirty clone, or a clone carrying its
   own `.aider.conf.yml` or `.env` (aider loads both from the repo root,
   and either can redirect it to another endpoint or command)
2. probe the endpoint (`GET $OPENAI_API_BASE/models`); unreachable, 5xx, or
   the key rejected: exit 75 with `"blocked": true`
3. create a branch, run `aider --message-file` with the prompt, killed at
   gardener's timeout less a reserve for step 4
4. if aider committed anything: `git push` the branch and `gh pr create`.
   Never `gh pr merge`, whatever `merge_allowed` says

    GARDENER_HARNESS=command
    GARDENER_HARNESS_COMMAND="python3 /path/to/gardener/examples/harnesses/aider_agent.py"
    GARDENER_HARNESS_ALLOW_UNSCOPED=implement
    GARDENER_HARNESS_MODEL=openai/<model your endpoint serves>
    OPENAI_API_BASE=http://your-model-server.example:8000/v1
    OPENAI_API_KEY=...

Optional:

    AIDER_BIN=aider                              # the aider executable
    AIDER_RECIPE_BRANCH_PREFIX=feature/gardener-aider-
    AIDER_RECIPE_RESERVE=180                     # seconds kept back for push + PR
    AIDER_RECIPE_MAX_READ=40                     # conventions files passed as --read
    AIDER_RECIPE_PR_FOOTER=...                   # appended to the PR body

Stdlib-only, like gardener itself.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _recipe_common as rc  # noqa: E402

GARDENER_URL = "https://github.com/Stephenson-Software/gardener"
DEFAULT_RESERVE = 180
DEFAULT_MAX_READ = 40
#: Files aider reads from the repo root that would let a target repo
#: reconfigure the run (endpoint, model, test/lint commands).
REPO_CONFIG_FILES = (".aider.conf.yml", ".env")

#: Flags every run gets. Each one is in aider's documented options
#: (https://aider.chat/docs/config/options.html); why each is set is in
#: docs/RECIPES.md.
FIXED_FLAGS = (
    "--yes-always",
    "--no-suggest-shell-commands",
    "--no-auto-test",
    "--no-gitignore",
    "--no-check-update",
    "--no-show-release-notes",
    "--analytics-disable",
    "--no-show-model-warnings",
    "--no-detect-urls",
    "--no-fancy-input",
    "--no-pretty",
    "--no-stream",
    "--no-restore-chat-history",
)


def read_files(add_dirs: list, limit: int) -> list:
    """Markdown files in the extra directories (the conventions repo), which
    aider can only see when passed as `--read`."""
    found = []
    for d in add_dirs:
        for path in sorted(Path(d).rglob("*.md")):
            if ".git" not in path.parts and path.is_file():
                found.append(str(path))
    return found[:limit]


def build_argv(aider: str, model: str, message_file: str, history_dir: str, reads: list) -> list:
    argv = [aider, "--model", model, "--message-file", message_file, *FIXED_FLAGS,
            "--chat-history-file", os.path.join(history_dir, "chat.history.md"),
            "--input-history-file", os.path.join(history_dir, "input.history")]
    for path in reads:
        argv += ["--read", path]
    return argv


def remove_aider_droppings(cwd: str) -> None:
    """aider keeps a repo-map cache (`.aider.tags.cache.v*`) in the clone.
    Remove untracked `.aider*` paths so the next run starts clean."""
    status = rc.git("status", "--porcelain", "--untracked-files=normal", cwd=cwd).stdout
    for line in status.splitlines():
        if line.startswith("?? ") and line[3:].startswith(".aider"):
            target = os.path.join(cwd, line[3:].rstrip("/"))
            if os.path.isdir(target) and not os.path.islink(target):
                shutil.rmtree(target, ignore_errors=True)
            elif os.path.lexists(target):
                os.remove(target)


def pr_body(commits: list, model: str) -> str:
    lines = ["Changes made by aider for a gardener `implement` run:", ""]
    lines += [f"- {c}" for c in commits]
    lines += [
        "",
        f"The changes were made by aider with the model `{model}`, and this pull request was opened "
        f"by gardener's aider recipe. Nothing here was reviewed by a person before it was opened.",
        "",
        f"This PR description was drafted during a Gardener session ({GARDENER_URL}).",
    ]
    footer = os.environ.get("AIDER_RECIPE_PR_FOOTER", "").strip()
    if footer:
        lines += ["", footer]
    return "\n".join(lines)


def main() -> int:
    prompt = sys.stdin.read()
    cwd = os.getcwd()
    mode = os.environ.get("GARDENER_HARNESS_MODE", "")
    if mode != "implement":
        return rc.finish(f"aider_agent only serves implement mode, not {mode!r}", rc.EXIT_REFUSED)
    model = os.environ.get("GARDENER_HARNESS_MODEL", "").strip()
    base = os.environ.get("OPENAI_API_BASE", "").strip().rstrip("/")
    if not model:
        return rc.finish("no model: set GARDENER_HARNESS_MODEL (or the provider's \"model\")", rc.EXIT_REFUSED)
    if not base:
        return rc.finish("OPENAI_API_BASE is not set", rc.EX_TEMPFAIL)
    if not os.environ.get("OPENAI_API_KEY"):
        return rc.finish("$OPENAI_API_KEY is not set", rc.EX_TEMPFAIL)
    try:
        timeout = rc.int_env("GARDENER_HARNESS_TIMEOUT", 1800)
        reserve = rc.int_env("AIDER_RECIPE_RESERVE", DEFAULT_RESERVE)
        max_read = rc.int_env("AIDER_RECIPE_MAX_READ", DEFAULT_MAX_READ)
    except ValueError as e:
        return rc.finish(f"bad setting: {e}", rc.EXIT_REFUSED)

    aider = shutil.which(os.environ.get("AIDER_BIN", "aider"))
    if aider is None:
        return rc.finish("aider is not installed here (AIDER_BIN / PATH)", rc.EX_TEMPFAIL)
    if shutil.which("gh") is None:
        return rc.finish("gh is not installed here", rc.EX_TEMPFAIL)
    for name in REPO_CONFIG_FILES:
        if os.path.lexists(os.path.join(cwd, name)):
            return rc.finish(
                f"refusing: the clone has its own {name}, which aider would load and which could "
                f"point it at another endpoint or command", rc.EXIT_REFUSED)
    if rc.git("status", "--porcelain", cwd=cwd).stdout.strip():
        return rc.finish("refusing: the clone has uncommitted changes, which aider would commit",
                         rc.EXIT_REFUSED)

    down = rc.probe(f"{base}/models", {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
                    key_env="OPENAI_API_KEY")
    if down:
        return rc.finish(f"model endpoint unavailable: {down}", rc.EX_TEMPFAIL)

    start = rc.git("rev-parse", "HEAD", cwd=cwd).stdout.strip()
    branch = os.environ.get("AIDER_RECIPE_BRANCH_PREFIX", "feature/gardener-aider-") + time.strftime(
        "%Y%m%d-%H%M%S", time.gmtime())
    switched = rc.git("switch", "-c", branch, cwd=cwd)
    if switched.returncode != 0:
        return rc.finish(f"could not create branch {branch}: {switched.stderr.strip()}", rc.EXIT_FAILED)

    spec = rc.load_spec()
    with tempfile.TemporaryDirectory(prefix="gardener-aider-") as tmp:
        message_file = os.path.join(tmp, "prompt.md")
        with open(message_file, "w", encoding="utf-8") as f:
            f.write(prompt)
        argv = build_argv(aider, model, message_file, tmp, read_files(spec.get("add_dirs") or [], max_read))
        budget = rc.agent_budget(timeout, reserve)
        run = rc.run_agent(argv, cwd=cwd, env=dict(os.environ), stdin_text=None, timeout=budget)
    remove_aider_droppings(cwd)

    session = f"aider:{branch}"
    if run.timed_out:
        return rc.finish(f"aider timed out after {budget}s\n\n{rc.tail(run.output)}", rc.EXIT_FAILED, session)
    if run.returncode != 0:
        return rc.finish(f"aider exited {run.returncode}\n\n{rc.tail(run.output)}", rc.EXIT_FAILED, session)
    commits = rc.git("log", "--format=%s", f"{start}..HEAD", cwd=cwd).stdout.splitlines()
    if not commits:
        # aider exits 0 after --message even when its model call failed, so
        # "no commits" can't be told apart from "nothing to do". Fail it.
        return rc.finish(f"aider made no commits\n\n{rc.tail(run.output)}", rc.EXIT_FAILED, session)

    pushed = rc.git("push", "-u", "origin", branch, cwd=cwd)
    if pushed.returncode != 0:
        return rc.finish(f"git push failed: {pushed.stderr.strip()}\n\n{rc.tail(run.output)}",
                         rc.EXIT_FAILED, session)
    created = rc.run_agent(
        ["gh", "pr", "create", "--head", branch, "--title", commits[-1], "--body", pr_body(commits, model)],
        cwd=cwd, env=dict(os.environ), stdin_text=None, timeout=120,
    )
    if created.returncode != 0:
        return rc.finish(f"gh pr create failed: {created.output.strip()}", rc.EXIT_FAILED, session)
    url = created.output.strip().splitlines()[-1] if created.output.strip() else ""
    summary = f"GARDENER_SUMMARY: aider made {len(commits)} commit(s) on {branch}; opened {url}"
    return rc.finish(f"{rc.tail(run.output)}\n\n{summary}", rc.EXIT_OK, session)


if __name__ == "__main__":
    sys.exit(main())
