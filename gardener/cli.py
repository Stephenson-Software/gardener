"""argparse-based CLI: `gardener align`, `gardener tend`,
`gardener allowlist`, `gardener garden`, `gardener overnight`,
`gardener ps`, `gardener stop`, `gardener kill`, `gardener status`,
`gardener tail-transcript`, `gardener dashboard`, and `gardener update`.

This module is pure orchestration — it validates input, prepares the
target repo and conventions checkouts, builds the prompt, calls
`dispatch.run_agent`, and records the outcome. All judgment about what's
actually wrong with a repo (or what to actually change) happens inside the
dispatched Claude run, not here. `tend`'s own safety mechanics (which tools
exist, which get pre-approved, the headless-dispatch prompt preamble) live
in `dispatch.py` and `dev_loop.py`, not here either — see those modules'
docstrings.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from string import Template
from typing import Callable, List, Optional

from gardener import (
    conventions, dashboard, dev_loop, doctor, garden, heartbeat, hub, merge_allowlist, notify,
    broken, overnight, parpt, quota, reach, repo_lock, run_log, selfupdate, sessions, state, transcript, usage,
    outside_text,
)
from gardener.routing import (
    BUDGET_EXHAUSTED, AssumeHealthy, DispatchReadiness, RoutingService, default_routing_path,
)
from gardener.dispatch import (
    AUTH_RETRY_BACKOFF_SECONDS,
    ALIGN_TIMEOUT_ENV,
    DEFAULT_TIMEOUT_SECONDS,
    TEND_DEFAULT_TIMEOUT_SECONDS,
    TEND_TIMEOUT_ENV,
    DispatchError,
    Harness,
    HarnessConfig,
    Mode,
    is_device_global_failure,
    looks_like_auth_failure,
    looks_like_network_failure,
    looks_like_subscription_unavailable,
    looks_like_usage_limit,
    check_harness_ready,
    check_routing_ready,
    agent_signal_guard,
    load_harness_config,
    load_routing,
    routing_base as dispatch_routing_base,
    run_agent,
    tend_mode_spec,
)

# The repo half deliberately allows a leading dot: GitHub's org-level meta
# repos are named `.github` (and `.allstar`, `.devcontainer`), and a garden
# that spans whole orgs has to be able to name them — `gardener garden add
# --repo kingdom-community/.github` was rejected outright before this.
# `.` and `..` alone stay rejected (a repo can't be named either, and they
# are the two names that would mean something unwanted as the repo half of
# the `owner__name` cache-clone directory). The owner half stays strict:
# GitHub owners can't begin with a dot, and keeping the first character
# alphanumeric is what rejects `--upload-pack=x/y` and `/leading-slash`.
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/(?!\.\.?$)[A-Za-z0-9.][A-Za-z0-9._-]*$")
DEVICE_NAME_RE = re.compile(r"[\w.-]+(?: [\w.-]+)*")

# Per-command timeouts for the cache-clone refresh in
# `clone_or_refresh_target_repo`. The fetch/checkout steps are
# network/index-bound and short; `git clean` is bound by how fast this
# device can unlink a large number of files, which is a different order of
# magnitude — see PRESERVED_DEPENDENCY_DIRS below for the real failure that
# separated these two.
REFRESH_TIMEOUT_SECONDS = 60
CLEAN_TIMEOUT_SECONDS = 300

# Directories `git clean -ffdx` is told to leave alone during a refresh.
#
# These are dependency caches: large, expensive to recreate, never part of
# the repo's source, and — unlike a build output directory — not something
# a stale copy of can meaningfully corrupt the next run's results. Build
# outputs (`build/`, `target/`, `dist/`) are deliberately NOT listed; those
# still get cleaned, since a stale one leaking into a later run is exactly
# what the `-x` clean is here to prevent.
#
# Grounded in a real, repeating failure: Dans-Plugins/dansplugins-dot-com
# failed every single overnight run with `Command '['git', 'clean',
# '-fdx']' timed out after 60 seconds` — its cache clone carries a 190MB
# `node_modules` (194MB of a 194MB checkout), and unlinking that many files
# on this device's proot filesystem does not finish in 60s. Preserving it
# fixes the timeout and, as a bonus, saves the dispatched run from
# reinstalling the same dependencies on every single tend.
#
# `-e` patterns are still honored when `-x` is passed (`-x` discards the
# *standard* ignore rules, not the ones given explicitly with `-e`), which
# is what makes this work without giving up the rest of the clean.
PRESERVED_DEPENDENCY_DIRS = ("node_modules", ".venv", "venv", ".gradle")


def repo_arg(value: str) -> str:
    """argparse `type=` for every `--repo` that names a repo gardener will
    act on (`align`, `tend`, `allowlist add`, `garden add`), so a typo is
    rejected as a normal usage error at parse time rather than hours later
    in an unattended `overnight` run — or, for the allow-list, never: an
    entry that can't match is a repo the operator believes is
    merge-authorized while `merge_eligible()` silently returns False.

    Deliberately not applied to `allowlist remove` / `garden remove`:
    removing an entry that is *already* malformed (hand-edited into the
    JSON, or added before this validation existed) has to stay possible.
    `clone_or_refresh_target_repo`'s own check stays as the backstop for
    callers that never go through argparse — `cmd_overnight`'s synthetic
    Namespace in `_dispatch_one_for_overnight`, and a hand-edited
    `garden.json`."""
    if not REPO_RE.match(value):
        raise argparse.ArgumentTypeError(f"must look like owner/name, got: {value!r}")
    return value


def positive_seconds(value: str) -> int:
    """argparse `type=` for every `--timeout`. The same rule
    `load_harness_config` already applies to `GARDENER_ALIGN_TIMEOUT` /
    `GARDENER_TEND_TIMEOUT`, which the flag overrides: without it a `0` or
    negative value reached `communicate(timeout=...)`, which expired at
    once, so a typo was recorded and alerted as a timed-out run (and
    `overnight`'s `or` fallback turned `0` silently into the default)."""
    try:
        seconds = int(value)
    except ValueError:
        seconds = 0
    if seconds <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive whole number of seconds, got: {value!r}")
    return seconds


def positive_hours(value: str) -> float:
    """argparse `type=` for `overnight --hours`. A zero or negative budget
    can tend nothing, yet `--strategy parpt` still spent real scoring
    dispatches before the batch loop's budget check noticed; `nan` slipped
    past `has_time_for_another_repo`'s `<= 0` check and stopped after one
    batch. `not hours > 0` rejects all three; `inf` stays accepted."""
    try:
        hours = float(value)
    except ValueError:
        hours = 0.0
    if not hours > 0:
        raise argparse.ArgumentTypeError(f"must be a positive number of hours, got: {value!r}")
    return hours


def city_hours(value: str) -> float:
    """argparse `type=` for `hub city-still --hours`: 0 < hours <= 1440
    (60 nights, the most Fleet City reads back)."""
    hours = positive_hours(value)
    if hours > 1440:
        raise argparse.ArgumentTypeError(f"must be at most 1440 (60 days), got {value!r}")
    return hours


CITY_MAX_PIXELS = 4096


def _city_pixels(value: str, smallest: int) -> int:
    try:
        pixels = int(value)
    except ValueError:
        pixels = 0
    if not smallest <= pixels <= CITY_MAX_PIXELS:
        raise argparse.ArgumentTypeError(
            f"must be a whole number of pixels from {smallest} to {CITY_MAX_PIXELS}, got: {value!r}"
        )
    return pixels


def city_width(value: str) -> int:
    """argparse `type=` for `hub city-still --width`: 320-4096 pixels.
    This was `choices=range(320, 4097)`, and argparse's invalid-choice
    error lists every choice, so `--width 5000` printed some 22 KB of
    numbers instead of the range."""
    return _city_pixels(value, 320)


def city_height(value: str) -> int:
    """argparse `type=` for `hub city-still --height`: 180-4096 pixels,
    for the same reason as `city_width`."""
    return _city_pixels(value, 180)


def digest_hours(value: str) -> float:
    """argparse `type=` for `hub digest --hours`. `positive_hours` plus a
    window `hub.digest`'s date arithmetic can actually compute: `inf` (fine
    as an overnight budget) or a huge finite value raised a traceback from
    `now - timedelta(...)`, and `0`/negative posted "no runs in the last
    -5 h". The extra day mirrors the slack `digest` subtracts itself."""
    hours = positive_hours(value)
    try:
        datetime.now(timezone.utc) - timedelta(hours=hours, days=1)
    except OverflowError:
        raise argparse.ArgumentTypeError(f"is too large a window to summarize, got: {value!r}")
    return hours


def positive_count(value: str) -> int:
    """argparse `type=` for `status --limit` and `score --limit`. SQLite
    reads a negative `LIMIT` as no limit at all, so `status --limit -1`
    printed the whole local history while `--all-devices` sent the same
    value to the hub, which clamps it to 1; and `--limit 0` printed "no
    runs recorded yet" over a history that had runs in it. `score --limit`
    with `0` or a negative value scored nothing, then reported that every
    garden repo had a fresh Parpt score."""
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive whole number, got: {value!r}")
    return count


def concurrency_arg(value: str) -> int:
    """argparse `type=` for `overnight --concurrency`. `cmd_overnight`
    clamped `0` or a negative value to 1, so a typo silently ran a
    sequential night instead of the batching asked for. The clamp stays as
    the backstop for a synthetic Namespace that never went through
    argparse; this only turns the typo into a usage error."""
    try:
        return positive_count(value)
    except argparse.ArgumentTypeError:
        raise argparse.ArgumentTypeError(
            f"must be a positive whole number of repos (1 for sequential), got: {value!r}"
        )


def non_negative_count(value: str) -> int:
    """argparse `type=` for `overnight --rescore-limit` and
    `--broken-first-limit`, where `0` documentedly turns the step off. A
    negative value turned it off too — `repos_needing_score` clamps the
    slice to 0 and the broken-first step runs only when the limit is
    `> 0` — so `-5` meant "off" while reading like a count."""
    try:
        count = int(value)
    except ValueError:
        count = -1
    if count < 0:
        raise argparse.ArgumentTypeError(f"must be a whole number, 0 or more, got: {value!r}")
    return count


def stale_days_arg(value: str) -> int:
    """argparse `type=` for `score --stale-days`. A value too large for
    `parpt.repos_needing_score`'s `now - timedelta(days=...)` raised an
    `OverflowError` traceback, and a negative one put the cutoff in the
    future, so every scored repo read as stale and was re-scored with a
    real dispatch. `0` stays accepted: it re-scores everything already
    scored, a deliberate choice rather than a typo."""
    try:
        days = int(value)
    except ValueError:
        days = -1
    if days < 0:
        raise argparse.ArgumentTypeError(f"must be a whole number of days, 0 or more, got: {value!r}")
    try:
        datetime.now(timezone.utc) - timedelta(days=days)
    except OverflowError:
        raise argparse.ArgumentTypeError(f"is too many days to compute a cutoff from, got: {value!r}")
    return days


def grace_seconds(value: str) -> float:
    """argparse `type=` for `stop -t/--time`: a finite number of seconds, 0
    or more. `sessions.stop` waits until `monotonic() + timeout`, so `nan`
    never waited and SIGKILLed at once, and `inf` never escalated — a
    `stop` on a session ignoring SIGTERM hung forever. A negative value was
    clamped to 0, an immediate SIGKILL, which is the opposite of what
    `docker stop -t -1` (wait indefinitely) means. `0` stays accepted:
    SIGTERM then SIGKILL straight away is a deliberate choice."""
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not 0 <= seconds < float("inf"):
        raise argparse.ArgumentTypeError(f"must be a finite number of seconds, 0 or more, got: {value!r}")
    return seconds


def port_arg(value: str) -> int:
    """argparse `type=` for `dashboard --port` and `hub serve --port`. A
    port outside 0-65535 makes `socket.bind` raise `OverflowError`, which
    `dashboard.find_free_port` (catching only `OSError`) let escape as a
    traceback; and `0` bound an OS-chosen port while both servers printed
    `http://127.0.0.1:0`, a URL that reaches nothing."""
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"must be a port number from 1 to 65535, got: {value!r}")
    return port


def device_name_arg(value: str) -> str:
    """argparse `type=` for `hub token --device`, whose value is printed
    into a `name:digest` entry to paste, inside quotes, into the
    comma-separated `GARDENER_HUB_DEVICE_TOKENS`. A comma splits that entry
    and an empty or blank name leaves it `:digest`;
    `hub.ServerAuth.from_env` refuses either, so one bad paste kept the hub
    from starting for every device. An apostrophe ends the quotes in
    `docs/HUB.md`'s `export` and `docker run` lines, and a trailing space
    made `box ` a second device beside `box`. So this allows only what is
    safe at every step rather than listing what isn't. It checks only names
    being minted: `from_env` keeps accepting whatever it did, so a hub's
    existing entries still load."""
    if not DEVICE_NAME_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"must be letters, digits, '.', '_' or '-', with single spaces between words, got: {value!r}"
        )
    return value


PROMPT_TEMPLATE_PATH = Path(__file__).parent / "prompts" / "align_repo.md.tmpl"

# The conventions repo may be private while the target is public: a run
# once told to cite "the conventions doc(s) by URL" put the repo's name into
# public pull requests and issues, which later runs then quoted.
CONVENTIONS_PRIVACY_REQUIREMENT = (
    "Never name the conventions repo, or give its URL or local path, in a "
    "branch name, commit message, pull request or issue: it may be private "
    "while this repo is public. Call it \"the engineering conventions\" and "
    "cite its documents by file name only (for example "
    "`docs/README_STRUCTURE.md`)."
)

MODE_INSTRUCTIONS = {
    Mode.REPORT: """4. Report the gap checklist only. You do NOT have file-write or shell
   tools available in this session — that is enforced at the tool level,
   not just by these instructions — so there is nothing further to
   authorize or refuse. Do not attempt to open a PR or an issue.""",
    Mode.IMPLEMENT: f"""4. You are authorized to implement the identified gaps directly in this
   checked-out repository, following ITS OWN conventions (language, build
   tool, test framework) rather than copying the conventions repo's literal
   examples. Concretely:
   - Create a branch named per COMMIT_PR_CONVENTIONS.md's prefix
     convention (feature/... or fix/...).
   - Make the minimal changes needed to close the gaps found in step 2.
     Do not refactor existing code or alter application behavior.
   - Commit using this repo's own established commit style if it has one,
     otherwise the imperative-mood/no-trailing-period convention from
     COMMIT_PR_CONVENTIONS.md. Only add a Co-Authored-By trailer if this
     repo's own history already uses that convention.
   - Push the branch and open a pull request (`gh pr create`) summarizing
     the gaps closed, referencing the conventions doc(s) by file name
     instead of restating their rules in the PR body.
   - {CONVENTIONS_PRIVACY_REQUIREMENT}
   - {dev_loop.ATTRIBUTION_REQUIREMENT}
   - Only `git *` and `gh pr create/edit/view/list/diff/checks` commands
     are available to you; nothing
     else is pre-approved and there is no human available in this session
     to approve anything further. Do not merge the PR.""",
    Mode.FILE_ISSUE: f"""4. You are authorized to open exactly ONE GitHub issue in this repo
   (`gh issue create`) summarizing every gap found in step 2, scoped so a
   *-dev-loop skill in this repo (if one exists) can pick it up next
   cycle. Do not implement any fix yourself — you have no file-write
   tools available in this session, only `gh issue *` commands are
   pre-approved. Do not open more than one issue.
   - {CONVENTIONS_PRIVACY_REQUIREMENT}
   - {dev_loop.ATTRIBUTION_REQUIREMENT}""",
}


def default_repos_cache_dir() -> Path:
    import os

    override = os.environ.get("GARDENER_CACHE_DIR")
    base = Path(override) if override else Path.home() / ".cache" / "gardener"
    return base / "repos"


def _run(argv: list[str], cwd: Optional[Path] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout
    )


def _default_branch_name(repo: str) -> str:
    res = _run(
        ["gh", "repo", "view", repo, "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"],
        timeout=30,
    )
    branch = (res.stdout or "").strip()
    if res.returncode != 0 or not branch:
        raise RuntimeError(f"could not determine default branch for {repo}: {res.stderr.strip()}")
    return branch


def clone_or_refresh_target_repo(repo: str, cache_dir: Path, refresh: bool = True) -> Path:
    """Read-only checkout of the target repo, via `gh repo clone` (so it
    picks up the same auth `gh` already has, private repos included). A
    refresh hard-resets to origin's default branch first — defense in
    depth so a leftover local mutation from a hypothetical earlier
    implement/tend-mode run never leaks into a later report-mode gap read.

    Always lands on the repo's real default branch (via `gh repo view
    --json defaultBranchRef`), not whatever branch happened to be checked
    out — a real bug found while testing `gardener tend` for real
    (2026-07-18): a previous `tend` run had left the cache clone checked
    out on a feature branch it pushed (`test-cli-output-file-coverage`);
    the next run's refresh tried `git reset --hard
    origin/test-cli-output-file-coverage`, which failed outright because
    the preceding `git fetch --depth 1 origin` (no refspec) doesn't
    reliably bring down a non-default branch's ref for a shallow clone.
    Fetching and checking out the actual default branch by name every time
    sidesteps this rather than trusting whatever ref HEAD happened to be
    on from a previous run."""
    if not REPO_RE.match(repo):
        raise ValueError(f"--repo must look like owner/name, got: {repo!r}")
    if shutil.which("gh") is None:
        raise RuntimeError("`gh` not found on PATH — install the GitHub CLI first")

    dest = cached_clone_path(repo, cache_dir)
    if not (dest / ".git").is_dir():
        cache_dir.mkdir(parents=True, exist_ok=True)
        res = _run(["gh", "repo", "clone", repo, str(dest), "--", "--depth", "1"], timeout=180)
        if res.returncode != 0:
            raise RuntimeError(f"gh repo clone {repo} failed: {res.stderr.strip()}")
    elif refresh:
        origin = _run(["git", "remote", "get-url", "origin"], cwd=dest, timeout=15)
        if repo not in (origin.stdout or ""):
            raise RuntimeError(
                f"cache dir {dest} exists but its origin doesn't match {repo} — refusing to reuse it"
            )
        default_branch = _default_branch_name(repo)
        # -ff, not -f: a single -f makes `git clean` skip any untracked
        # directory that is itself a git repo (or contains one), so the
        # reference clones a dev-loop run leaves behind (`.pv-*/`, `.ref-*/`)
        # survived every refresh and accumulated one tend at a time.
        clean_cmd = ["git", "clean", "-ffdx"]
        for keep in PRESERVED_DEPENDENCY_DIRS:
            clean_cmd += ["-e", keep]
        for cmd, cmd_timeout in (
            (["git", "fetch", "--depth", "1", "origin", default_branch], REFRESH_TIMEOUT_SECONDS),
            # -B (create-or-reset) rather than plain checkout: correctly
            # lands on a clean copy of the default branch regardless of
            # what was checked out before (a different branch, a detached
            # HEAD, or the default branch itself but stale/dirty).
            (
                ["git", "checkout", "-B", default_branch, f"origin/{default_branch}"],
                REFRESH_TIMEOUT_SECONDS,
            ),
            (clean_cmd, CLEAN_TIMEOUT_SECONDS),
        ):
            res = _run(cmd, cwd=dest, timeout=cmd_timeout)
            if res.returncode != 0:
                raise RuntimeError(f"refresh of {dest} failed at `{' '.join(cmd)}`: {res.stderr.strip()}")
    return dest


def current_branch(repo_dir: Path) -> str:
    res = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, timeout=15)
    return res.stdout.strip() or "main"


def _latest_completed_tend(repo: str, db_path: Optional[Path]) -> Optional[datetime]:
    """The newest successful `tend` of `repo` that `find_orphaned_pr` can
    see: this device's run history and, with a hub configured, the hub's,
    whichever is LATER. Only a later hand-off hides a PR, so taking the
    earlier would let another device's hand-off through as an orphan.

    Local comes first and is enough on its own. The hub is one request
    bounded by `hub.REQUEST_TIMEOUT_SECONDS`; any failure there is one NOTE
    and the local answer, never a failed tend."""
    try:
        local = state.latest_success_at(repo, Mode.TEND.value, db_path=db_path)
    except (sqlite3.Error, OSError) as e:
        print(f"gardener: NOTE — could not read run history for {repo} (non-fatal): {e}",
              file=sys.stderr)
        local = None
    remote = None
    try:
        config = hub.load_config((db_path or state.default_db_path()).parent)
        if config is not None:
            remote = hub.fetch_latest_success(config, repo, Mode.TEND.value)
    except Exception as e:  # noqa: BLE001 - the hub is an enhancement, never a precondition
        print(f"gardener: NOTE — could not ask the hub about {repo}'s runs, using this "
              f"device's history only (non-fatal): {e}", file=sys.stderr)
    return max((when for when in (local, remote) if when is not None), default=None)


def find_orphaned_pr(
    repo: str, timeout: int = 30, db_path: Optional[Path] = None
) -> Optional[dev_loop.OrphanedPR]:
    """Look for an open PR on `repo` that carries `dev_loop.ORPHAN_MARKER`
    in its body — i.e. one opened by a previous `tend` dispatch that never
    got to record a completed `state.Run` (this device killing the whole
    `gardener overnight` process mid-dispatch is the expected cause, see
    overnight.py's resume-cursor caveat).

    The marker alone can't tell that apart from a PR a run *deliberately*
    left open — handed off for a human's merge or manual verification — so
    a marked PR created before `repo`'s newest successful `tend` in the run
    history is not an orphan: that run either opened it or was already
    handed it, and finished. Without this, every later dispatch was told
    the hand-off was interrupted work and spent its whole run re-deriving
    the same decision (issue #164). A timed-out or errored `tend` doesn't
    count, since that is exactly the interruption this exists to recover
    from. With a hub configured (RFC 0007) the history is every device's,
    so a PR another device handed off isn't picked up here either; see
    `_latest_completed_tend`. An unreadable db or hub just narrows or
    disables the filter rather than failing the check.

    Best-effort: any `gh` failure
    (not authenticated, network hiccup, malformed JSON) is treated the same
    as "no orphan found" rather than raised, since this check must never be
    the reason a normal `tend` dispatch fails outright — it's an
    enhancement over a fresh dispatch, not a precondition for one.

    If more than one open PR carries the marker (e.g. two interrupted runs
    in a row before either could be continued), the most recently created
    one wins — sorted explicitly here rather than trusting `gh pr list`'s
    own default ordering, so this stays deterministic and testable.
    """
    if shutil.which("gh") is None:
        return None
    try:
        res = _run(
            ["gh", "pr", "list", "--repo", repo, "--state", "open",
             "--json", "number,headRefName,body,createdAt,isCrossRepository", "--limit", "50"],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"gardener: NOTE — could not check for orphaned PRs on {repo} (non-fatal): "
              f"{e}", file=sys.stderr)
        return None
    if res.returncode != 0:
        print(f"gardener: NOTE — could not check for orphaned PRs on {repo} (non-fatal): "
              f"{res.stderr.strip()}", file=sys.stderr)
        return None
    try:
        prs = json.loads(res.stdout or "[]")
    except json.JSONDecodeError:
        return None
    # The marker is public text, so anyone can paste it into a PR from a fork.
    # Only a branch in `repo` itself needed push access to create.
    candidates = [
        pr for pr in prs
        if dev_loop.ORPHAN_MARKER in (pr.get("body") or "") and pr.get("isCrossRepository") is False
    ]
    if candidates:
        completed_at = _latest_completed_tend(repo, db_path)
        if completed_at is not None:
            candidates = [
                pr for pr in candidates
                if (created := state._parse_timestamp(pr.get("createdAt"))) is None
                or created > completed_at
            ]
    if not candidates:
        return None
    candidates.sort(key=lambda pr: pr.get("createdAt", ""), reverse=True)
    newest = candidates[0]
    return dev_loop.OrphanedPR(number=newest["number"], head_branch=newest["headRefName"])


def fetch_open_issue_count(repo: str, timeout: int = 30) -> Optional[int]:
    """One repo's open-issue count, via `gh issue list --state open --json
    number -q length` — the actual `gh`-calling side of the `issue-count`
    overnight strategy (see `overnight.py`'s `order_by_issue_count`, which
    takes the result as an already-fetched mapping rather than calling this
    itself, so that function stays unit-testable without `gh`).

    Best-effort, same posture as `find_orphaned_pr`: any `gh` failure (not
    authenticated, network hiccup, timeout, malformed output) returns `None`
    rather than raising — one repo's fetch failing must not abort ordering
    the rest of the garden; `order_by_issue_count` treats a `None`/missing
    entry as count 0 (lowest priority), not a crash."""
    if shutil.which("gh") is None:
        return None
    try:
        res = _run(
            ["gh", "issue", "list", "--repo", repo, "--state", "open",
             "--json", "number", "-q", "length"],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0:
        return None
    try:
        return int((res.stdout or "").strip())
    except ValueError:
        return None


def fetch_issue_counts(garden: list[str], timeout: int = 30) -> dict[str, int]:
    """Every garden repo's open-issue count, one `gh` call per repo. Issue
    #6 also floats a batched GraphQL query as an alternative to N sequential
    `gh` calls — skipped here since gardener's garden is meant to stay a
    small, hand-curated, opt-in list (see `garden.py`'s module docstring),
    not something growing large enough for N sequential `gh` calls once per
    `overnight` run to matter; revisit if that assumption stops holding.

    Repos whose fetch fails are simply omitted from the returned mapping —
    `order_by_issue_count` treats a missing entry as priority 0, so one
    repo's `gh` hiccup deprioritizes it this run rather than aborting the
    whole ordering."""
    counts: dict[str, int] = {}
    for repo in garden:
        count = fetch_open_issue_count(repo, timeout=timeout)
        if count is not None:
            counts[repo] = count
    return counts


def fetch_score_facts(repo: str, timeout: int = 30) -> dict:
    """The GitHub facts a Parpt scoring run is handed up front (report mode
    has no shell, so it can't run `gh` itself). Best-effort like
    `fetch_open_issue_count`: whatever can't be fetched is simply left out,
    and the prompt says so."""
    facts: dict = {}
    if shutil.which("gh") is None:
        return facts
    try:
        res = _run(
            ["gh", "repo", "view", repo, "--json",
             "description,stargazerCount,forkCount,pushedAt,isArchived,primaryLanguage"],
            timeout=timeout,
        )
        if res.returncode == 0:
            data = json.loads(res.stdout or "{}")
            facts["description"] = data.get("description") or "(none)"
            facts["stars"] = data.get("stargazerCount")
            facts["forks"] = data.get("forkCount")
            facts["last push"] = data.get("pushedAt")
            facts["archived"] = data.get("isArchived")
            facts["primary language"] = (data.get("primaryLanguage") or {}).get("name")
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass
    issues = fetch_open_issue_count(repo, timeout=timeout)
    if issues is not None:
        facts["open issues"] = issues
    return {k: v for k, v in facts.items() if v is not None}


def score_repo(
    repo: str,
    model: Optional[str] = None,
    timeout: int = parpt.DEFAULT_SCORE_TIMEOUT_SECONDS,
    scores_path: Optional[Path] = None,
    harness_config: Optional[HarnessConfig] = None,
    usage_facts: Optional[dict] = None,
) -> parpt.ScoreOutcome:
    """Score one repo with the Parpt questionnaire and store the result.

    Dispatched in `report` mode — the existing read-only spec (Read/Grep/
    Glob, plan permission mode), so scoring adds no new tool surface to the
    safety model. Never raises: a failed score leaves the repo's previous
    record (or its absence) in place, and the parpt ordering already treats
    an unscored repo as lowest priority."""
    try:
        with repo_lock.repo_lock(repo):
            target_dir = clone_or_refresh_target_repo(repo, default_repos_cache_dir())
            priorities = parpt.load_priorities()
            prompt = parpt.build_score_prompt(
                repo, fetch_score_facts(repo), priorities, (usage_facts or {}).get(repo),
            )
            result = run_agent(
                mode=Mode.REPORT,
                prompt=prompt,
                cwd=target_dir,
                model=model,
                timeout=timeout,
                harness_config=harness_config,
                repo=repo,
            )
    except repo_lock.RepoLockedError as e:
        return parpt.ScoreOutcome(repo, False, f"skipped: {e}")
    except (DispatchError, RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as e:
        return parpt.ScoreOutcome(repo, False, f"error: {e}")
    if not result.ok:
        return parpt.ScoreOutcome(
            repo, False, f"scoring run failed: {result.failure_reason or result.stderr or 'no output'}"
        )
    try:
        parsed = parpt.parse_score_reply(result.result_text)
    except parpt.ScoreParseError as e:
        return parpt.ScoreOutcome(repo, False, f"unusable reply: {e}")
    record = {
        **parsed,
        "scored_at": state.now_iso(),
        "cost_usd": result.cost_usd,
        "session_id": result.session_id,
        "priorities_digest": parpt.priorities_digest(priorities),
    }
    try:
        parpt.save_score(repo, record, path=scores_path)
    except OSError as e:
        return parpt.ScoreOutcome(repo, False, f"could not save score: {e}")
    s = parsed["scores"]
    return parpt.ScoreOutcome(
        repo, True,
        f"RICE {parpt.rice(s):.1f} (R{s['reach']} I{s['impact']} C{s['confidence']} "
        f"E{s['ease']} effort {s['effort']})",
        record,
    )


def refresh_parpt_scores(
    garden_list: list[str],
    limit: int,
    model: Optional[str] = None,
    stale_days: int = parpt.DEFAULT_STALE_DAYS,
    scores_path: Optional[Path] = None,
) -> dict[str, dict]:
    """Score up to `limit` never-scored/stale garden repos, then return
    every stored record — what `--strategy parpt` orders by."""
    records = parpt.load_scores(scores_path)
    todo = parpt.repos_needing_score(
        garden_list, records, limit, stale_days=stale_days,
        digest=parpt.priorities_digest(parpt.load_priorities()),
    )
    if todo:
        print(f"gardener: overnight: scoring {len(todo)} repo(s) with Parpt "
              f"(never scored, older than {stale_days} days, or scored under "
              f"different priorities)...", file=sys.stderr)
    usage_facts = reach.fetch_usage_facts(garden_list) if todo else {}
    for repo in todo:
        outcome = score_repo(repo, model=model, scores_path=scores_path, usage_facts=usage_facts)
        print(f"gardener: parpt score {repo}: {outcome.message}", file=sys.stderr)
    return parpt.load_scores(scores_path)


def score_listing(garden_list: list[str], records: dict, stats: dict) -> dict:
    """`score --list --json`: every garden repo in RICE order, with its
    rank among the scored ones (None if unscored) and when it was last
    tended. Read by the fleet dashboard, so the keys are a contract."""
    rows = []
    rank = 0
    for repo in parpt.order_by_parpt_score(sorted(set(garden_list)), records):
        record = records.get(repo) or {}
        scores = record.get("scores") or {}
        rice = parpt.rice(scores)
        if rice is not None:
            rank += 1
        tended = stats.get(repo)
        rows.append({
            "repo": repo,
            "rank": rank if rice is not None else None,
            "rice": rice,
            "ice": parpt.ice(scores) if rice is not None else None,
            "scoredAt": record.get("scored_at") or None,
            "lastTended": tended.last_run if tended else None,
            "lastOutcome": tended.last_outcome if tended else None,
        })
    return {"generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "repos": rows}


def cmd_score(args: argparse.Namespace) -> int:
    """`gardener score` — (re)score repos with Parpt, or list the scores."""
    scores_path = getattr(args, "scores_file", None)
    if args.json and not args.list:
        print("gardener: score: --json only applies with --list", file=sys.stderr)
        return 2
    if args.list and args.json:
        print(json.dumps(score_listing(
            garden.list_garden(path=getattr(args, "garden_file", None)),
            parpt.load_scores(scores_path), state.repo_stats(),
        ), indent=2))
        return 0
    if args.list:
        records = parpt.load_scores(scores_path)
        garden_list = garden.list_garden(path=getattr(args, "garden_file", None))
        for repo in parpt.order_by_parpt_score(sorted(set(garden_list) | set(records)), records):
            record = records.get(repo)
            r = parpt.rice((record or {}).get("scores") or {})
            when = (record or {}).get("scored_at", "")
            print(f"{'-' if r is None else f'{r:6.1f}':>6}  {repo}  {when}")
        return 0
    if args.repo:
        repos = list(args.repo)
    else:
        garden_list = garden.list_garden(path=getattr(args, "garden_file", None))
        limit = len(garden_list) if args.all else args.limit
        repos = parpt.repos_needing_score(
            garden_list, parpt.load_scores(scores_path), limit, stale_days=args.stale_days,
            digest=parpt.priorities_digest(parpt.load_priorities()),
        )
        if not repos:
            print("gardener: every garden repo has a fresh Parpt score", file=sys.stderr)
            return 0
    # Matched against the whole garden, not just this run's repos, so a
    # trace program name that two garden repos share stays unmatched.
    usage_facts = reach.fetch_usage_facts(sorted(
        set(repos) | set(garden.list_garden(path=getattr(args, "garden_file", None)))))
    failed = 0
    for repo in repos:
        print(f"gardener: scoring {repo} with Parpt...", file=sys.stderr)
        outcome = score_repo(repo, model=args.model, timeout=args.timeout,
                             scores_path=scores_path, usage_facts=usage_facts)
        print(f"gardener: {repo}: {outcome.message}", file=sys.stderr)
        failed += not outcome.ok
    print(f"gardener: Parpt projects file: {parpt.default_parpt_projects_path(scores_path)}",
          file=sys.stderr)
    return 1 if failed else 0


def build_prompt(
    mode: Mode,
    repo: str,
    target_cwd: Path,
    conventions_dir: Path,
    default_branch: str,
    conventions_url: str,
) -> str:
    template = Template(PROMPT_TEMPLATE_PATH.read_text())
    return template.substitute(
        repo=repo,
        target_cwd=str(target_cwd),
        conventions_dir=str(conventions_dir),
        conventions_url=conventions_url,
        default_branch=default_branch,
        mode_instructions=MODE_INSTRUCTIONS[mode],
    )


SUMMARY_RE = re.compile(r"GARDENER_SUMMARY:\s*(.+)")


def extract_gap_summary(result_text: str) -> str:
    m = SUMMARY_RE.search(result_text)
    if m:
        return m.group(1).strip()
    # Claude didn't follow the requested footer format exactly — fall back
    # to a truncated excerpt rather than losing the outcome entirely.
    stripped = result_text.strip()
    return (stripped[:200] + "…") if len(stripped) > 200 else stripped


# How many distinct denials the two dispatch paths print before collapsing
# the rest into a count. A dispatched run that is structurally unable to do
# its job can produce dozens of near-identical denials; the point of the
# printout is to let an operator recognise *which* actions were blocked at a
# glance, and the first few distinct ones already do that.
DENIAL_PRINT_LIMIT = 10
# Cap on one rendered denial (tool name and detail together, before the
# `gardener:   denied: ` prefix), for the same reason — a denied Bash call
# can carry a heredoc-sized command.
DENIAL_MAX_CHARS = 160
# Keys tried, in order, when rendering a denial's `tool_input`. These are
# the argument names gardener's own allowed-tool patterns actually scope on
# (`Bash(git *)`, `Read`/`Edit`/`Write` paths), so hitting one produces the
# part of the call an operator needs to see. Anything else falls back to the
# whole input — the structure comes straight from `claude`'s JSON output,
# which gardener does not own, so nothing here may assume a shape.
DENIAL_DETAIL_KEYS = ("command", "file_path", "path", "pattern", "url")
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def _denial_detail(tool_input: object) -> str:
    """The most informative single string available for one denial's
    `tool_input`, or "" when there is nothing worth printing."""
    if isinstance(tool_input, dict):
        for key in DENIAL_DETAIL_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return value
        if not tool_input:
            return ""
        try:
            return json.dumps(tool_input, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return str(tool_input)
    if tool_input is None:
        return ""
    return str(tool_input)


def format_denial(denial: object) -> str:
    """Render one `permission_denials` entry as a single log-safe line.

    Entries come straight from `claude`'s `--output-format json` output
    (see dispatch.py's module docstring), whose structure gardener does not
    control — every branch here degrades to `str()` rather than assuming
    keys. Newlines are collapsed too, so a multi-line denied command can't
    emit a second log line that `dashboard.py`'s progress regexes would
    then try to read as gardener's own narration.
    """
    if isinstance(denial, dict) and isinstance(denial.get("tool_name"), str) and denial["tool_name"]:
        tool = denial["tool_name"]
        detail = _denial_detail(denial.get("tool_input"))
        rendered = f"{tool}({detail})" if detail else tool
    else:
        rendered = str(denial)
    rendered = _WHITESPACE_RUN_RE.sub(" ", rendered).strip()
    if len(rendered) > DENIAL_MAX_CHARS:
        rendered = rendered[:DENIAL_MAX_CHARS] + "…"
    return rendered


def denial_report_lines(denials: list, limit: int = DENIAL_PRINT_LIMIT) -> list[str]:
    """The stderr lines summarising a run's denials — deduplicated, capped,
    and each prefixed so they read as gardener's own narration without
    colliding with `dashboard.py`'s `^gardener: tending`/`^gardener:
    finished tending` markers."""
    distinct: list[str] = []
    seen: set[str] = set()  # Membership set, not `in distinct` — a run that
    # loops on a blocked call can produce thousands of entries, and this is
    # on the path of every dispatch that had any denial at all.
    for denial in denials:
        rendered = format_denial(denial)
        if rendered not in seen:
            seen.add(rendered)
            distinct.append(rendered)
    lines = [f"gardener:   denied: {rendered}" for rendered in distinct[:limit]]
    remaining = len(distinct) - limit
    if remaining > 0:
        lines.append(f"gardener:   denied: … and {remaining} more distinct denial(s)")
    return lines


def _print_denials(denials: list, subject: str) -> None:
    """Print the denials, then the NOTE that refers to them. The NOTE used
    to say "see denials above" with nothing above it (issue #99) — these
    two are printed together so that stays true."""
    for line in denial_report_lines(denials):
        print(line, file=sys.stderr)
    print(
        f"gardener: NOTE — {subject} attempted action(s) outside this mode's "
        "pre-approved scope and they were blocked (see denials above)",
        file=sys.stderr,
    )


def _provenance(result) -> dict:
    """The run-record fields for which routing provider produced `result`
    (`DispatchResult.provider`/`escalated_from`); both None when routing
    was off, so an unrouted row is exactly what it always was."""
    provider = getattr(result, "provider", None)
    escalated = getattr(result, "escalated_from", ())
    return {
        "provider": provider if isinstance(provider, str) else None,
        "escalated_from": ",".join(escalated) or None if isinstance(escalated, (tuple, list)) else None,
    }


def _token_fields(result) -> dict:
    """The run-record token counts from `result` (`DispatchResult`'s
    `input_tokens` & co.), None for any the harness didn't report. Read
    defensively like `_provenance`, for the same stand-in results."""
    out = {}
    for name in state.TOKEN_COLUMNS:
        value = getattr(result, name, None)
        out[name] = value if isinstance(value, int) and not isinstance(value, bool) else None
    return out


def format_tokens(n: Optional[int]) -> str:
    """`1234567` -> `1.23M`, `5400` -> `5.4k`, None -> `?`."""
    if n is None:
        return "?"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _usage_summary(result) -> str:
    """`, tokens=12.3k in/1.2k out (cache 400.0k read, 8.0k written)` for the
    `done in` line, or "" when the harness reported no usage."""
    t = _token_fields(result)
    if all(v is None for v in t.values()):
        return ""
    return (f", tokens={format_tokens(t['input_tokens'])} in/{format_tokens(t['output_tokens'])} out "
            f"(cache {format_tokens(t['cache_read_tokens'])} read, "
            f"{format_tokens(t['cache_write_tokens'])} written)")


def _provenance_line(run: state.Run) -> str:
    """`provider: x (escalated from y:tempfail)`, or "" for an unrouted run."""
    if not run.provider:
        return ""
    line = f"provider: {run.provider}"
    if run.escalated_from:
        line += f" (escalated from {run.escalated_from})"
    return line


def _notify_run(run: state.Run) -> None:
    """Fire an outcome notification for a recorded run. Thin by design —
    this only turns an already-recorded `state.Run` into a (title,
    message, level) tuple and hands it to a `Notifier`; the actual
    alerting mechanics live in notify.py.

    Deliberately generic across whatever `mode` value is present, not just
    the ones defined in this file: outcome "error" is always ERROR, mode
    "report" (Mode.REPORT.value) is always the routine/informational case,
    and anything else is treated as an authorized mutation worth flagging
    distinctly — this covers any future mode (e.g. a `tend` subcommand)
    that also calls `state.record_run(...)` and then this same helper,
    without this function needing to know that mode's specifics.
    """
    if run.outcome == "error":
        level = notify.Level.ERROR
        title = f"gardener {run.mode}: FAILED — {run.repo}"
    elif run.mode == Mode.REPORT.value:
        level = notify.Level.INFO
        title = f"gardener {run.mode}: {run.repo}"
    else:
        # Any non-report, non-error outcome means this mode was authorized
        # to actually mutate something (branch/commit/PR, issue, ...) —
        # stand this out from a routine report-only run rather than
        # blending it in.
        level = notify.Level.WARNING
        title = f"gardener {run.mode}: MUTATION — {run.repo}"

    message = run.gap_summary or "(no summary)"
    provenance = _provenance_line(run)
    if provenance:
        message += "\n\n" + provenance
    try:
        notify.default_notifier().notify(title, message, level)
    except Exception as e:  # noqa: BLE001 - alerting must never break the run it reports on
        print(f"gardener: notification failed (non-fatal): {e}", file=sys.stderr)


def _safe_record_run(run: state.Run, db_path: Optional[Path]) -> None:
    """state.record_run, without ever raising — mirrors _notify_run's own
    "alerting must never break the run it reports on" stance, extended to
    the record step itself. Without this, a state.record_run failure (e.g.
    sqlite3.OperationalError, or an OSError creating
    ~/.local/state/gardener/) raw-crashes the whole process merely for
    trying to record a dispatch that already completed — see issue #9."""
    try:
        state.record_run(run, db_path=db_path)
    except Exception as e:  # noqa: BLE001 - recording must never break the run it reports on
        print(f"gardener: state.record_run failed (non-fatal): {e}", file=sys.stderr)
        return
    # Local first, then the copy: with a hub configured (RFC 0007), the
    # outbox goes out now. A no-op without one, and never raises.
    hub.push_after_record(db_path)


def _record_and_notify(run: state.Run, db_path: Optional[Path], notify_run: bool = True) -> None:
    """Record a completed run and notify its outcome, without ever raising.
    `notify_run=False` records it without the per-run alert (see
    `_quiet_device_global`)."""
    _safe_record_run(run, db_path)
    if notify_run:
        _notify_run(run)


def _quiet_device_global(args: argparse.Namespace, failed_text: str, blocked: bool = False) -> bool:
    """Whether to hold back a failed tend's own FAILED alert because the
    failure is device-wide and the caller will send one alert for the whole
    batch instead.

    Only `cmd_overnight` opts in (it sets `quiet_device_global` on the
    synthetic Namespace it builds); a `gardener tend` run by hand still
    alerts, since there the per-run alert is the only one. Without this, a
    usage window or subscription that ran out mid-night still sent one
    FAILED alert per repo in the batch before the abort — and when the
    failure went unclassified, one per repo in the garden (231 on
    2026-11-18)."""
    if not getattr(args, "quiet_device_global", False):
        return False
    return blocked or is_device_global_failure(failed_text)


def cmd_align(args: argparse.Namespace) -> int:
    if args.implement and args.file_issue:
        print("error: --implement and --file-issue are mutually exclusive", file=sys.stderr)
        return 2

    mode = Mode.IMPLEMENT if args.implement else Mode.FILE_ISSUE if args.file_issue else Mode.REPORT

    # Resolved before the lock and before any progress output: an
    # unconfigured conventions repo is a setup error, and printing
    # "aligning X against ..." first would imply a run had started.
    try:
        conventions_url = conventions.resolve_url(args.conventions_repo)
    except conventions.ConventionsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    try:
        harness_config = load_harness_config()
    except DispatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.timeout is None:
        args.timeout = harness_config.timeout_for(mode)

    print(f"gardener: aligning {args.repo} against {conventions_url} (mode={mode.value})", file=sys.stderr)
    if mode is Mode.REPORT:
        print("gardener: report-only — the run must leave the target clone unmodified", file=sys.stderr)

    try:
        with repo_lock.repo_lock(args.repo):
            conv = conventions.ensure_conventions(
                refresh=not args.no_refresh_conventions, url=conventions_url,
                subdir=conventions.resolve_subdir(getattr(args, "conventions_subdir", None)),
            )
            print(f"gardener: conventions checked out at {conv.path}", file=sys.stderr)

            target_dir = clone_or_refresh_target_repo(
                args.repo, default_repos_cache_dir(), refresh=not args.no_refresh_target
            )
            print(f"gardener: {args.repo} checked out at {target_dir}", file=sys.stderr)

            branch = current_branch(target_dir)
            prompt = build_prompt(
                mode, args.repo, target_dir, conv.path, branch, conventions_url
            )

            print("gardener: dispatching the agent (this can take a while)...", file=sys.stderr)
            result = run_agent(
                mode=mode,
                prompt=prompt,
                cwd=target_dir,
                add_dirs=[conv.path],
                model=args.model,
                timeout=args.timeout,
                harness_config=harness_config,
                repo=args.repo,
            )
    except repo_lock.RepoLockedError as e:
        # Neither recorded nor alerted — see `_run_tend_dispatch`'s handler
        # for the same exception, which explains why a held lock is a skip
        # and not a failure. The nonzero exit is kept: the caller asked for
        # an alignment and none happened.
        print(f"gardener: {e}", file=sys.stderr)
        return 1
    except (DispatchError, RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as e:
        print(f"gardener: error: {e}", file=sys.stderr)
        failed_run = state.Run(
            repo=args.repo,
            mode=mode.value,
            outcome="error",
            timestamp=state.now_iso(),
            gap_summary=str(e),
        )
        _record_and_notify(failed_run, args.state_db)
        return 1

    outcome = "error" if not result.ok else mode.value
    if result.failure_reason:
        gap_summary = result.failure_reason
    else:
        gap_summary = extract_gap_summary(result.result_text) if result.result_text else (result.stderr or "no output")

    completed_run = state.Run(
        repo=args.repo,
        mode=mode.value,
        outcome=outcome,
        timestamp=state.now_iso(),
        gap_summary=gap_summary,
        exit_code=result.exit_code,
        duration_ms=result.duration_ms,
        cost_usd=result.cost_usd,
        claude_session_id=result.session_id,
        **_provenance(result),
        **_token_fields(result),
    )
    _record_and_notify(completed_run, args.state_db)

    print(result.result_text or "(no output)")
    print("", file=sys.stderr)
    print(
        f"gardener: done in {result.duration_ms}ms, "
        f"cost=${result.cost_usd if result.cost_usd is not None else '?'}"
        f"{_usage_summary(result)}, "
        f"denials={len(result.permission_denials)}, ok={result.ok}",
        file=sys.stderr,
    )
    if result.failure_reason:
        print(f"gardener: failed: {result.failure_reason}", file=sys.stderr)
    if result.permission_denials:
        _print_denials(result.permission_denials, "Claude")
    if result.timed_out:
        print(f"gardener: timed out after {args.timeout}s", file=sys.stderr)
        return 1
    return 0 if result.ok else 1


def merge_eligible(repo: str, allow_merge_flag: bool, allowlist_path: Optional[Path] = None) -> bool:
    """The single place `--allow-merge` and the allow-list are combined.
    Both must hold — see dispatch.py's tend_mode_spec() and its module
    docstring's "Merge allow-list" section for how this feeds the actual
    structural gate (whether Bash(gh pr merge *) is ever added to the
    dispatched session's --allowedTools)."""
    return allow_merge_flag and merge_allowlist.is_allowed(repo, path=allowlist_path)


@dataclass
class TendResult:
    """What one `_dispatch_tend` call actually produced, returned as
    structured data instead of the printed-stdout capture `cmd_overnight`
    used to rely on (`io.StringIO()` + `contextlib.redirect_stdout` —
    process-global, not thread-safe, and the actual blocker to dispatching
    more than one repo's `tend` concurrently — see issue #15). `dispatched`
    is False for the two paths that return before the real tend dispatch
    ever runs (a setup exception, or a failed create-dev-loop bootstrap) —
    `cmd_tend` uses it to skip printing a result/timing summary for those,
    matching its exact original behavior. `locked` is the third
    `dispatched=False` path, and the only one that is not a failure — see
    `_run_tend_dispatch`'s `RepoLockedError` handler."""

    exit_code: int
    dispatched: bool = True
    # True when another gardener process held this repo's per-repo lock, so
    # the tend was skipped before any clone or dispatch. Carried as its own
    # flag rather than as an errored `run`, because `cmd_overnight` must
    # treat it as "not attempted" (retry it, don't alert on it) — the
    # opposite of what an error means there.
    locked: bool = False
    ok: bool = False
    result_text: str = ""
    run: Optional[state.Run] = None
    duration_ms: Optional[int] = None
    cost_usd: Optional[float] = None
    permission_denials: list = field(default_factory=list)
    timed_out: bool = False
    # Propagated straight from `DispatchResult.auth_failed` — see its
    # comment there and `cmd_overnight`, which stops the whole batch on it.
    auth_failed: bool = False
    # Propagated straight from `DispatchResult.blocked` — the broader
    # device-global signal `cmd_overnight` actually aborts on.
    blocked: bool = False


def _dispatch_tend(args: argparse.Namespace) -> TendResult:
    """The actual clone/dispatch/record/notify work behind `gardener tend`.
    Split out from `cmd_tend` (a thin CLI wrapper around this) so a caller
    that wants the dispatched result — namely `cmd_overnight`, which may
    call this from a worker thread when `--concurrency` > 1 — gets it as a
    plain return value, not by intercepting stdout.

    Brackets the work with a matched pair of repo-naming stderr lines —
    `gardener: tending <repo> ...` on the way in and `gardener: finished
    tending <repo>` on the way out — which is what `dashboard.py`'s
    `parse_in_progress` reads to decide what is still in flight. The
    closing line is in a `finally` on purpose: `_run_tend_dispatch` has
    four separate return paths (setup exception, repo already locked,
    failed create-dev-loop bootstrap, normal completion) and the dashboard
    used to have no marker at all for the first three, so it inferred
    completion from `notify.py`'s Discord-success line instead — which an
    operator with no webhook configured never prints, leaving every repo
    the log ever started stuck in "Currently tending" forever (issue #51).
    Both lines name the repo so a `--concurrency 2` log, where two
    dispatches interleave, stays attributable to a human reading it too."""
    print(f"gardener: tending {args.repo} (allow_merge={args.allow_merge})", file=sys.stderr)
    try:
        return _run_tend_dispatch(args)
    finally:
        print(f"gardener: finished tending {args.repo}", file=sys.stderr)


def _run_tend_dispatch(args: argparse.Namespace) -> TendResult:
    """`_dispatch_tend`'s body — see it for why the two are separate."""
    try:
        # Inside the try: a misconfigured harness is recorded and alerted
        # like any other failed tend, not raised out of the batch.
        harness_config = load_harness_config()
        if getattr(args, "timeout", None) is None:
            args.timeout = harness_config.tend_timeout
        with repo_lock.repo_lock(args.repo):
            target_dir = clone_or_refresh_target_repo(
                args.repo, default_repos_cache_dir(), refresh=not args.no_refresh_target
            )
            print(f"gardener: {args.repo} checked out at {target_dir}", file=sys.stderr)
            branch = current_branch(target_dir)

            orphaned_pr = find_orphaned_pr(args.repo, db_path=args.state_db)
            if orphaned_pr is not None:
                print(
                    f"gardener: found orphaned PR #{orphaned_pr.number} (branch "
                    f"{orphaned_pr.head_branch!r}) on {args.repo} — this run will continue "
                    "it instead of starting fresh",
                    file=sys.stderr,
                )

            slug = dev_loop.skill_slug(args.repo)
            if not dev_loop.has_dev_loop_skill(slug):
                print(
                    f"gardener: no existing /{slug} skill — dispatching create-dev-loop first",
                    file=sys.stderr,
                )
                create_prompt = dev_loop.build_create_dev_loop_prompt(args.repo, slug, target_dir)
                create_result = run_agent(
                    mode=Mode.CREATE_DEV_LOOP,
                    prompt=create_prompt,
                    cwd=target_dir,
                    # Symmetric with align's add_dirs=[conv.path]: this dispatch's
                    # whole job is reading/writing exactly these two directories
                    # (see dev_loop.py's LOCAL_SKILLS_DIR/COMMANDS_DIR and
                    # dispatch.py's module docstring finding #3) — without this,
                    # Read/Bash(mkdir *)/Bash(ls *) etc. are sandboxed out of both
                    # dirs even though Write itself isn't, so a first attempt that
                    # leaves any partial state (skill file written, symlink not
                    # yet created) has no recovery path on retry: the dispatched
                    # session can't even read what's in its way. Confirmed as the
                    # root cause of a real failed run (dmccoystephenson/gardener,
                    # 2026-07-18) — see this repo's git history for the transcript
                    # comparison against that same overnight run's other,
                    # successful dev-loop dispatch, which had no stale artifact
                    # blocking it.
                    add_dirs=[dev_loop.LOCAL_SKILLS_DIR, dev_loop.COMMANDS_DIR],
                    model=args.model,
                    timeout=harness_config.create_dev_loop_timeout,
                    harness_config=harness_config,
                    repo=args.repo,
                )
                # gh repo create is never in this mode's allowed_tools (a
                # deliberate, higher-risk-class exclusion — see
                # dispatch.py's MODE_SPECS[Mode.CREATE_DEV_LOOP]), so
                # create-dev-loop's own Step 6 ("Create a private GitHub repo
                # for the skill") always gets structurally skipped here. Check
                # this live rather than assuming, per dev_loop.step6_unreachable's
                # own docstring — see issue #12.
                step6_gap = create_result.ok and dev_loop.step6_unreachable()
                create_run = state.Run(
                    repo=args.repo,
                    mode=Mode.CREATE_DEV_LOOP.value,
                    outcome=state.ERROR_OUTCOME
                    if not create_result.ok
                    else (
                        state.CREATED_INCOMPLETE_OUTCOME if step6_gap else state.CREATED_OUTCOME
                    ),
                    timestamp=state.now_iso(),
                    gap_summary=extract_gap_summary(create_result.result_text)
                    if create_result.result_text
                    else (create_result.stderr or "no output"),
                    exit_code=create_result.exit_code,
                    duration_ms=create_result.duration_ms,
                    cost_usd=create_result.cost_usd,
                    claude_session_id=create_result.session_id,
                    **_provenance(create_result),
                    **_token_fields(create_result),
                )
                _safe_record_run(create_run, args.state_db)
                if not create_result.ok or not dev_loop.has_dev_loop_skill(slug):
                    print(
                        f"gardener: error: create-dev-loop dispatch did not produce a usable "
                        f"/{slug} skill (ok={create_result.ok}, "
                        f"exists={dev_loop.has_dev_loop_skill(slug)}) — not proceeding to tend",
                        file=sys.stderr,
                    )
                    # This dispatch's own outcome is already recorded above with
                    # its real mode ("create-dev-loop"); notify with that same
                    # outcome rather than fabricating a separate "tend" failure,
                    # since the tend dispatch itself never ran.
                    _notify_run(create_run)
                    return TendResult(exit_code=1, dispatched=False, run=create_run)
                if step6_gap:
                    print(
                        f"gardener: WARNING — /{slug} skill created, but create-dev-loop's "
                        "Step 6 (GitHub repo + issue tracker) was skipped — `gh repo create` "
                        "is outside this dispatch's allowed tools (see CLAUDE.md's dispatch "
                        "safety model). This skill's own dev-loop cycle has nowhere to file "
                        "self-audit findings until a human completes create-dev-loop's Step 6 "
                        f"manually (create a private GitHub repo for /{slug} and point it there).",
                        file=sys.stderr,
                    )
                    _notify_run(create_run)
                else:
                    print(f"gardener: /{slug} skill created", file=sys.stderr)
            else:
                print(f"gardener: found existing /{slug} skill", file=sys.stderr)

            eligible = merge_eligible(args.repo, args.allow_merge)
            if args.allow_merge and not eligible:
                print(
                    f"gardener: NOTE — --allow-merge was passed but {args.repo} is not in the "
                    "merge allow-list (see `gardener allowlist add`) — merge stays disabled this run",
                    file=sys.stderr,
                )
            trusted = outside_text.fetch_trusted(args.repo)
            if trusted is None:
                print(
                    f"gardener: could not establish who wrote {args.repo}'s open issues and "
                    "PRs, so this run gets none of them and merge is off",
                    file=sys.stderr,
                )
                eligible = False
                orphaned_pr = None
            elif orphaned_pr is not None and orphaned_pr.number not in {p.number for p in trusted.prs}:
                orphaned_pr = None
            print(f"gardener: dispatching /{slug} (merge_eligible={eligible})...", file=sys.stderr)

            tend_prompt = dev_loop.build_tend_prompt(
                args.repo, slug, target_dir, branch, eligible,
                orphaned_pr=orphaned_pr, trusted=trusted,
            )
            result = run_agent(
                mode=Mode.TEND,
                prompt=tend_prompt,
                cwd=target_dir,
                model=args.model,
                timeout=args.timeout,
                mode_spec=tend_mode_spec(eligible),
                harness_config=harness_config,
                repo=args.repo,
            )
    except repo_lock.RepoLockedError as e:
        # A held lock is the exclusion mechanism working as designed (see
        # repo_lock.py's module docstring: a skip-this-run condition, not a
        # wait), so it is neither recorded as a run nor alerted. It used to
        # be both — recorded as `outcome="error"`, which `_notify_run` turns
        # into a `FAILED` Discord alert — and two `overnight` runs that
        # overlapped on 2026-09-05 fired exactly that false alarm for a repo
        # the other run then tended successfully five minutes later (issue
        # #152). Nothing was attempted here, so there is nothing to record:
        # the stderr line is the whole of the history, and `locked=True` is
        # what `cmd_overnight` reads to leave the repo for the next run
        # rather than marking it attempted.
        print(f"gardener: {e}", file=sys.stderr)
        return TendResult(exit_code=1, dispatched=False, locked=True)
    except (DispatchError, RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as e:
        print(f"gardener: error: {e}", file=sys.stderr)
        failed_run = state.Run(
            repo=args.repo,
            mode=Mode.TEND.value,
            outcome="error",
            timestamp=state.now_iso(),
            gap_summary=str(e),
        )
        _record_and_notify(
            failed_run, args.state_db, notify_run=not _quiet_device_global(args, str(e))
        )
        return TendResult(exit_code=1, dispatched=False, run=failed_run)

    outcome = "error" if not result.ok else Mode.TEND.value
    gap_summary = extract_gap_summary(result.result_text) if result.result_text else (result.stderr or "no output")

    completed_run = state.Run(
        repo=args.repo,
        mode=Mode.TEND.value,
        outcome=outcome,
        timestamp=state.now_iso(),
        gap_summary=gap_summary,
        exit_code=result.exit_code,
        duration_ms=result.duration_ms,
        cost_usd=result.cost_usd,
        claude_session_id=result.session_id,
        **_provenance(result),
        **_token_fields(result),
    )
    _record_and_notify(
        completed_run,
        args.state_db,
        notify_run=result.ok or not _quiet_device_global(args, gap_summary, bool(result.blocked)),
    )

    # Printed here (stderr), not left to cmd_tend's wrapper, so this summary
    # line still shows up in `gardener overnight`'s log too — cmd_overnight
    # calls _dispatch_tend directly, bypassing cmd_tend entirely (see
    # TendResult's docstring), so a print living only in cmd_tend would
    # silently never fire for the overnight path. Confirmed missing for
    # real during --concurrency testing (2026-07-18): all three repos in
    # that batch completed and were correctly recorded/classified, but
    # overnight's log never showed a "done in Xms" line for any of them.
    print("", file=sys.stderr)
    print(
        f"gardener: done in {result.duration_ms}ms, "
        f"cost=${result.cost_usd if result.cost_usd is not None else '?'}"
        f"{_usage_summary(result)}, "
        f"denials={len(result.permission_denials)}, ok={result.ok}",
        file=sys.stderr,
    )
    if result.permission_denials:
        _print_denials(result.permission_denials, "the dispatched run")
    if result.timed_out:
        print(f"gardener: timed out after {args.timeout}s", file=sys.stderr)

    exit_code = 1 if (not result.ok or result.timed_out) else 0
    return TendResult(
        exit_code=exit_code,
        ok=result.ok,
        result_text=result.result_text or "",
        run=completed_run,
        duration_ms=result.duration_ms,
        cost_usd=result.cost_usd,
        permission_denials=result.permission_denials,
        timed_out=result.timed_out,
        auth_failed=result.auth_failed,
        blocked=result.blocked,
    )


def cmd_tend(args: argparse.Namespace) -> int:
    """`gardener tend`'s CLI entry point — dispatches via `_dispatch_tend`
    (which already prints the "done in Xms" stderr summary itself — see its
    body — so both direct CLI use and `cmd_overnight` get it) and prints
    the dispatched result text to stdout, then returns the exit code.
    Prints nothing beyond `_dispatch_tend`'s own stderr progress lines when
    the dispatch never actually ran (`dispatched=False` — a setup error, a
    failed create-dev-loop bootstrap, or a held per-repo lock), matching
    this function's original behavior before the `TendResult` split."""
    result = _dispatch_tend(args)
    if not result.dispatched:
        return result.exit_code
    print(result.result_text or "(no output)")
    return result.exit_code


def _notify_membership(
    list_name: str, verb: str, repo: str, list_repos: Callable[[], List[str]], level: notify.Level
) -> None:
    """Alert on a change to one of the two opt-in safety lists (issue #154).

    Called by `cmd_garden` and `cmd_allowlist` only when the mutation
    actually changed the list: `garden.add`/`merge_allowlist.add` (and
    their `remove`s) return False for a no-op, and an "already present"
    alert is noise.

    This is a deliberate exception to the stance `_notify_self_update`
    records, that a command typed by hand needs no alert because its
    output already reaches the person who typed it. These two lists are
    safety gates rather than preferences: `garden add` enrols a repo in
    unattended overnight dispatch, and `allowlist add` lets those
    unattended runs merge into it. The audience for this alert is not
    the person at the keyboard but anyone else watching the channel, and
    the record of which device changed a gate and when. The callers pick
    the level: allow-list `add` is WARNING because it widens what an
    unattended run may do; every other change is INFO.

    Mirrors `_notify_run`'s shape and never raises: the list write is the
    real work, and it must not be reported as failed because a webhook
    did. `list_repos` re-reads the list for the new size inside the same
    try, so even a failed re-read only costs the alert.
    """
    try:
        size = len(list_repos())
        noun = "repo" if size == 1 else "repos"
        preposition = "to" if verb == "added" else "from"
        title = f"gardener {list_name}: {verb} {repo}"
        message = f"{repo} was {verb} {preposition} the {list_name}.\n\n{list_name} size: {size} {noun}"
        notify.default_notifier().notify(title, message, level)
    except Exception as e:  # noqa: BLE001 - alerting must never break the change it reports on
        print(f"gardener: notification failed (non-fatal): {e}", file=sys.stderr)


def cmd_allowlist(args: argparse.Namespace) -> int:
    path = args.allowlist_path
    if args.allowlist_action == "list":
        repos = merge_allowlist.list_allowed(path=path)
        if not repos:
            print("merge allow-list is empty")
            return 0
        for r in repos:
            print(r)
        return 0
    if args.allowlist_action == "add":
        added = merge_allowlist.add(args.repo, path=path)
        print(f"{'added' if added else 'already present'}: {args.repo}")
        if added:
            _notify_membership(
                "merge allow-list",
                "added",
                args.repo,
                lambda: merge_allowlist.list_allowed(path=path),
                notify.Level.WARNING,
            )
        return 0
    if args.allowlist_action == "remove":
        removed = merge_allowlist.remove(args.repo, path=path)
        print(f"{'removed' if removed else 'was not present'}: {args.repo}")
        if removed:
            _notify_membership(
                "merge allow-list",
                "removed",
                args.repo,
                lambda: merge_allowlist.list_allowed(path=path),
                notify.Level.INFO,
            )
        return 0
    raise AssertionError(f"unreachable allowlist_action: {args.allowlist_action}")


def cmd_garden(args: argparse.Namespace) -> int:
    """Structurally identical to cmd_allowlist above, over garden.py instead
    of merge_allowlist.py — two independent opt-in lists, same shape, kept
    as separate small functions rather than parameterized into one so each
    stays a direct, obvious mapping onto its own module."""
    path = args.garden_file
    if args.garden_action == "list":
        repos = garden.list_garden(path=path)
        if not repos:
            print("garden is empty")
            return 0
        for r in repos:
            print(r)
        return 0
    if args.garden_action == "add":
        added = garden.add(args.repo, path=path)
        print(f"{'added' if added else 'already present'}: {args.repo}")
        if added:
            _notify_membership("garden", "added", args.repo, lambda: garden.list_garden(path=path), notify.Level.INFO)
        return 0
    if args.garden_action == "remove":
        removed = garden.remove(args.repo, path=path)
        print(f"{'removed' if removed else 'was not present'}: {args.repo}")
        if removed:
            _notify_membership("garden", "removed", args.repo, lambda: garden.list_garden(path=path), notify.Level.INFO)
        return 0
    raise AssertionError(f"unreachable garden_action: {args.garden_action}")


def _dispatch_one_for_overnight(repo: str, args: argparse.Namespace) -> overnight.RepoOutcome:
    """One repo's `tend --allow-merge` dispatch on `cmd_overnight`'s behalf,
    called either directly (concurrency=1) or from a `ThreadPoolExecutor`
    worker thread (concurrency>1 — see `cmd_overnight`). Never raises: one
    repo's crash must not abort the batch or leave a `Future` holding an
    unhandled exception, so it's caught here and turned into an errored
    `RepoOutcome` the same way the pre-concurrency sequential loop did."""
    tend_args = argparse.Namespace(
        repo=repo,
        allow_merge=True,
        model=args.model,
        timeout=getattr(args, "timeout", None),
        no_refresh_target=False,
        state_db=args.state_db,
        # One alert for a device-wide failure, from cmd_overnight, rather
        # than one FAILED alert per repo it hits.
        quiet_device_global=True,
    )
    try:
        result = _dispatch_tend(tend_args)
    except Exception as e:  # noqa: BLE001 - one repo's crash must not abort the batch
        print(f"gardener: overnight: {repo} raised an unexpected error: {e}", file=sys.stderr)
        # Classified from the exception text because this path is the *only*
        # place a GitHub outage can surface: `_dispatch_tend` resolves the
        # default branch and clones before it ever invokes `claude`, and both
        # steps raise RuntimeError on failure (see `_default_branch`/clone).
        # There is no DispatchResult here to carry a `blocked` flag, and
        # leaving it False is exactly what let 17 recorded runs march the
        # whole garden through an unreachable api.github.com.
        return overnight.RepoOutcome(
            repo=repo,
            errored=True,
            gap_summary=str(e),
            blocked=is_device_global_failure(str(e)),
        )
    if result.locked:
        # No `run` to classify — nothing was attempted (see
        # `_run_tend_dispatch`'s `RepoLockedError` handler). Handed up as
        # its own kind of outcome so `persist_cursor` leaves the repo for
        # the next run and the batch summary doesn't count it as an error.
        return overnight.RepoOutcome(
            repo=repo,
            locked=True,
            gap_summary="skipped — its per-repo lock was held by another gardener process",
        )
    outcome = overnight.classify_outcome(repo, result.run, result.result_text)
    outcome.blocked = result.blocked
    if not outcome.blocked and outcome.errored:
        # A failure recorded as a normal errored run rather than raised —
        # `_dispatch_tend` catches some setup failures itself and reports
        # them through `state.Run.gap_summary`, which is then all we have to
        # classify from.
        outcome.blocked = is_device_global_failure(outcome.gap_summary)
    return outcome


def _blocking_reason(outcomes: list) -> tuple:
    """`(what went wrong, what the operator should do)` for the first
    blocked repo in `outcomes`, so the abort message and its notification
    name the real cause instead of always saying "could not authenticate".

    Worth the branching: these three demand genuinely different actions —
    logging `claude` back in, waiting out a quota reset, and checking the
    network are not interchangeable, and an operator told the wrong one
    wastes the rest of the night acting on it. Falls back to generic
    wording if a repo is flagged by a marker set that grows past these
    three, rather than asserting a reason it can't actually support."""
    text = next((o.gap_summary or "" for o in outcomes if o.blocked), "")
    return _reason_for_text(text)


def _reason_for_text(text: str) -> tuple:
    """`_blocking_reason` for one failure's text (also used for the
    pre-flight probe's, which has no `RepoOutcome`)."""
    if looks_like_subscription_unavailable(text, ""):
        return (
            "the Claude subscription can't be used (billing)",
            "Pay or renew at https://claude.ai/settings/billing, then re-run "
            "`gardener overnight` — no wait will fix this one.",
        )
    if looks_like_usage_limit(text, ""):
        return (
            "the usage/session limit is exhausted",
            "Wait for the reset time named in the message above, then re-run "
            "`gardener overnight` — credentials are fine, there is simply no quota left.",
        )
    if looks_like_network_failure(text, ""):
        return (
            "GitHub was unreachable",
            "Check this device's connectivity and https://githubstatus.com, then re-run "
            "`gardener overnight`.",
        )
    if BUDGET_EXHAUSTED in text:
        return (
            "every routing provider that could take the run is out of budget",
            "Wait for the budget window named above to roll over, or raise that provider's "
            "`budget` in routing.json, then re-run `gardener overnight`.",
        )
    if looks_like_auth_failure(text, ""):
        return (
            f"the dispatched run could not authenticate "
            f"(after {len(AUTH_RETRY_BACKOFF_SECONDS)} retries)",
            "Re-run `gardener overnight` once credentials work again — `claude` may just "
            "need a fresh login.",
        )
    return (
        "a device-wide failure blocked the batch",
        "Resolve the condition reported above, then re-run `gardener overnight`.",
    )


def _first_blocked_index(outcomes: list) -> int:
    """Position of the first device-globally-blocked repo in `outcomes`,
    which is maintained in the same order as this run's `order` list (batches
    are dispatched in order and each batch's outcomes are re-sorted back into
    `repo_batch` order — see `cmd_overnight`), so this doubles as the number
    of repos the round-robin resume cursor may safely advance by. Returns
    `len(outcomes)` if nothing was blocked, i.e. "advance past all of them",
    matching the non-abort path."""
    for i, outcome in enumerate(outcomes):
        if outcome.blocked:
            return i
    return len(outcomes)


def cached_clone_path(repo: str, cache_dir: Optional[Path] = None) -> Path:
    """Where `clone_or_refresh_target_repo` keeps `repo`'s clone."""
    return (cache_dir or default_repos_cache_dir()) / repo.replace("/", "__")


def _plan_providers(routing, order: list[str]) -> dict[str, Optional[str]]:
    """Each repo's likely first provider for a `tend`, from its cached clone
    (`RoutingService.first_choice`), for `overnight.batch_repos_by_provider`."""
    service = RoutingService(routing)
    return {repo: service.first_choice(Mode.TEND, repo, cached_clone_path(repo)) for repo in order}


def _provider_caps(routing) -> dict[str, int]:
    return {name: p.concurrency for name, p in routing.providers.items()}


def _notify_quietly(title: str, message: str, level) -> None:
    """Send one alert; never raises."""
    try:
        notify.default_notifier().notify(title, message, level)
    except Exception as e:  # noqa: BLE001 - alerting must never break the run it reports on
        print(f"gardener: overnight: notification failed (non-fatal): {e}", file=sys.stderr)


def _wait_for_usage_reset(
    text: str,
    remaining_budget_seconds: float,
    tend_timeout: float,
    sleep_fn=time.sleep,
    now_fn=None,
) -> Optional[float]:
    """Sleep until the usage window named in `text` resets, when that still
    leaves room for at least one tend. Returns the seconds slept, or None
    without sleeping when waiting isn't possible (not a usage limit, no
    readable reset time, or the reset is too late for tonight's budget).

    Sends one PAUSED alert before it sleeps, so a quiet Discord channel
    during the wait reads as "waiting", not as "stuck"."""
    now = (now_fn or (lambda: datetime.now().astimezone()))()
    wait = quota.seconds_to_wait(text, now, remaining_budget_seconds, tend_timeout)
    if wait is None:
        return None
    resume_at = (now + timedelta(seconds=wait)).strftime("%H:%M %Z").strip()
    print(
        f"gardener: overnight: usage limit reached — waiting {wait / 60:.0f} min for the "
        f"reset (resuming about {resume_at})",
        file=sys.stderr,
    )
    _notify_quietly(
        "gardener overnight: PAUSED — usage limit reached",
        f"Waiting for the reset; resuming about {resume_at}. No repos are being tended "
        "until then.",
        notify.Level.WARNING,
    )
    sleep_fn(wait)
    return wait


def _overnight_preflight(
    args: argparse.Namespace,
    harness_config,
    routing,
    budget_seconds: float,
    tend_timeout: float,
    probe_fn=None,
    sleep_fn=time.sleep,
    now_fn=None,
) -> tuple:
    """`(go ahead?, seconds spent waiting)` before the night's first
    dispatch.

    One tiny read-only call finds out whether Claude can be used at all, so
    an exhausted usage window, an unusable subscription or a broken login
    costs one probe and one alert instead of a failed tend and a FAILED
    alert per repo (231 of them on 2026-11-18). A usage limit with a
    readable reset time that fits the budget is waited out and probed once
    more. A probe that fails for any other reason (a timeout, say) lets the
    night go ahead: a flaky probe must not cost the garden a night, and the
    batch loop still aborts on a real device-wide failure.

    Skipped with `--no-preflight`, with a routing file (routing has its own
    provider health checks and escalation), and on a non-Claude harness."""
    if not getattr(args, "preflight", True):
        return True, 0.0
    if routing is not None or harness_config.harness is not Harness.CLAUDE_CODE:
        return True, 0.0
    probe_fn = probe_fn or (lambda: quota.probe(harness_config, model=args.model))
    result = probe_fn()
    if result.ok or not result.blocked:
        if not result.ok:
            print(
                f"gardener: overnight: pre-flight probe failed, going ahead anyway: "
                f"{result.text[:300]}",
                file=sys.stderr,
            )
        return True, 0.0
    print(f"gardener: overnight: pre-flight: {result.text[:500]}", file=sys.stderr)
    waited = _wait_for_usage_reset(
        result.text, budget_seconds, tend_timeout, sleep_fn=sleep_fn, now_fn=now_fn
    )
    if waited is not None:
        again = probe_fn()
        if again.ok or not again.blocked:
            return True, waited
        result = again
    reason, recovery = _reason_for_text(result.text)
    print(
        f"gardener: overnight: not starting — {reason}. {recovery}",
        file=sys.stderr,
    )
    _notify_quietly(
        f"gardener overnight: SKIPPED — {reason}",
        f"Nothing was dispatched tonight and the resume cursor is unchanged. {recovery}\n\n"
        f"{result.text[:500]}",
        notify.Level.ERROR,
    )
    return False, waited or 0.0


def _tokens_recorded_since(since: datetime, db_path: Optional[Path] = None) -> int:
    """Counted tokens (`state.COUNTED_TOKENS_SQL`) of every run recorded at
    or after `since`, for `overnight --max-tokens`. A run with no usage
    reported counts 0. Never raises: an unreadable store reads as 0 rather
    than ending the night — the time budget still bounds it."""
    try:
        return sum(r.counted_tokens or 0 for r in state.runs_since(since, db_path=db_path))
    except (OSError, sqlite3.Error) as e:
        print(f"gardener: overnight: could not read token usage (non-fatal): {e}", file=sys.stderr)
        return 0


def cmd_overnight(args: argparse.Namespace) -> int:
    """Tend every repo in the garden, one after another, within an overall
    time budget — the "tend to my garden while I sleep" entry point. See
    overnight.py's module docstring for the budget/rotation/resume design;
    this function is just the real-time, real-dispatch composition of it.

    Dispatches `tend --repo <repo> --allow-merge` **in-process** by calling
    `_dispatch_tend` directly with a synthetic argparse.Namespace, rather
    than shelling out to `gardener` as a subprocess of itself — reuses
    `_dispatch_tend`'s entire existing implementation (clone/refresh, skill
    bootstrap, the merge-eligibility gate, state.record_run, and
    `_notify_run`) unchanged for each repo. `--allow-merge` is passed
    unconditionally and is safe to: merge_eligible() (unchanged) still
    requires the repo to also be on the separate merge allow-list before
    `gh pr merge` is ever reachable in the dispatched session (see
    garden.py's module docstring) — being in the garden alone never
    authorizes a merge.

    Dispatches in batches of `args.concurrency` repos (default
    `overnight.DEFAULT_OVERNIGHT_CONCURRENCY`; pass 1 for strictly
    sequential dispatch) via `_dispatch_one_for_overnight`,
    run concurrently within a batch on a `ThreadPoolExecutor` when
    `concurrency > 1` — see that function's docstring and `overnight.py`'s
    `batch_repos` for why this is safe now that `_dispatch_tend` returns a
    `TendResult` instead of `cmd_overnight` needing to capture stdout.

    `args.strategy` (default `overnight.DEFAULT_OVERNIGHT_STRATEGY`, see
    `overnight.Strategy` and its
    module docstring's "Repo-selection strategies and the resume cursor"
    section) picks this run's ordering function and, correspondingly, which
    half of the resume-cursor file it reads/writes: `round-robin` uses
    `read_cursor`/`write_cursor` (a bare index, unchanged from before this
    flag existed); `issue-count`/`random` use `read_attempted`/
    `write_attempted` (repo names) plus `resume_order`/`next_attempted`
    instead, since neither of those two strategies' orderings are stable
    across runs — a bare index would silently resume at the wrong repo.

    Before any of that, fast-forwards gardener's own checkout to
    `origin/<current-branch>` (see `selfupdate.py`'s module docstring),
    unless `--no-self-update` was given. This is the one setup step that
    can never abort the run: `selfupdate.self_update` already never raises
    (a dirty tree, detached HEAD, diverged branch, or a `git` failure all
    come back as a non-error status/result to log), and this call is
    wrapped in `try`/`except Exception` on top of that only as
    belt-and-suspenders — an unattended overnight run failing outright
    because its own self-update step hit something unexpected would be a
    worse outcome than just skipping it and tending the garden with
    whatever code is already on disk.

    That tolerance is exactly why the outcome is also alerted, not just
    logged: any skip means this run is tending with code that may be
    behind `origin`, and on an unattended box a stderr line saying so is
    read by nobody. `_notify_self_update` fires a WARNING for every skip
    and an ERROR for a self-update failure, and stays silent on the
    routine up-to-date/updated path.
    """
    if getattr(args, "self_update", True):
        try:
            update_result = selfupdate.self_update()
            print(_self_update_log_line(update_result), file=sys.stderr)
            _notify_self_update(update_result)
        except Exception as e:  # noqa: BLE001 - must never abort the overnight run
            print(f"gardener: self-update: unexpected error (non-fatal): {e}", file=sys.stderr)
            # The belt-and-suspenders path alerts too: something unexpected
            # enough to escape `self_update` (which is written never to
            # raise) is exactly the case least likely to be noticed.
            _notify_self_update(
                selfupdate.UpdateResult(
                    selfupdate.UpdateStatus.ERROR, f"unexpected error: {e}"
                )
            )

    # A harness that can't dispatch `tend` at all (missing binary, or the
    # `command` harness without its unscoped opt-in) would otherwise fail
    # every garden repo one by one, each recorded and alerted as that repo's
    # failure. Same setup-failure shape as the unreadable garden below.
    # With a routing file the global harness is only the base the providers
    # are built on, so the check is "can any provider trusted with tend run
    # it" instead — and an invalid routing file stops the batch here too.
    try:
        harness_config = load_harness_config()
        routing = load_routing()
        if routing is None:
            check_harness_ready(Mode.TEND, harness_config)
        else:
            check_routing_ready(Mode.TEND, routing, harness_config)
    except DispatchError as e:
        print(f"gardener: overnight: error: {e}", file=sys.stderr)
        try:
            notify.default_notifier().notify(
                "gardener overnight: FAILED — agent harness not ready", str(e), notify.Level.ERROR
            )
        except Exception as notify_err:  # noqa: BLE001 - the alert must never mask the original error
            print(f"gardener: overnight: notification failed (non-fatal): {notify_err}", file=sys.stderr)
        return 1

    # One repo's ceiling: `--timeout`, else GARDENER_TEND_TIMEOUT, else
    # TEND_DEFAULT_TIMEOUT_SECONDS. Resolved once here so the headroom check
    # below and every dispatched tend use the same number.
    tend_timeout = getattr(args, "timeout", None) or harness_config.tend_timeout
    args.timeout = tend_timeout

    try:
        garden_list = garden.list_garden(path=args.garden_file)
    except ValueError as e:
        # A corrupted garden.json (e.g. a torn write from this device
        # killing a prior process mid-write — see garden.py's _save) must
        # not crash the whole unattended batch with a raw traceback; every
        # other cmd_overnight failure path is caught and alerted (see the
        # batch summary notification below), this is the setup-failure
        # equivalent for the one thing that happens before any per-repo
        # dispatch begins.
        print(f"gardener: overnight: error: {e}", file=sys.stderr)
        try:
            notify.default_notifier().notify(
                "gardener overnight: FAILED — could not read garden", str(e), notify.Level.ERROR
            )
        except Exception as notify_err:  # noqa: BLE001 - the alert must never mask the original error
            print(f"gardener: overnight: notification failed (non-fatal): {notify_err}", file=sys.stderr)
        return 1
    if not garden_list:
        print(
            "gardener: garden is empty — nothing to tend overnight "
            "(see `gardener garden add --repo owner/name`)",
            file=sys.stderr,
        )
        return 0

    budget_seconds = args.hours * 3600

    # Before parpt scoring and every tend: is Claude usable at all tonight?
    go_ahead, waited = _overnight_preflight(
        args, harness_config, routing, budget_seconds, tend_timeout
    )
    if not go_ahead:
        return 0
    budget_seconds = max(0.0, budget_seconds - waited)

    cursor_path = args.cursor_file or overnight.default_cursor_path()
    strategy = overnight.Strategy(
        getattr(args, "strategy", None) or overnight.DEFAULT_OVERNIGHT_STRATEGY.value
    )

    start_index: Optional[int] = None
    attempted_before: list[str] = []
    cycle_reset = False
    # The current cycle's leftovers this run starts with, under issue-count/
    # random; the rest of `order` after them begins the next cycle.
    carried: list[str] = []
    if strategy is overnight.Strategy.ROUND_ROBIN:
        start_index = overnight.read_cursor(path=cursor_path) % len(garden_list)
        order = overnight.repos_to_attempt(garden_list, start_index)
        print(
            f"gardener: overnight starting — {len(garden_list)} repo(s) in garden, "
            f"strategy={strategy.value}, budget={args.hours}h, "
            f"resuming at index {start_index} ({order[0]})",
            file=sys.stderr,
        )
    else:
        if strategy is overnight.Strategy.ISSUE_COUNT:
            print(f"gardener: overnight: fetching open-issue counts for {len(garden_list)} repo(s)...",
                  file=sys.stderr)
            counts = fetch_issue_counts(garden_list)
            full_order = overnight.order_by_issue_count(garden_list, counts)
        elif strategy is overnight.Strategy.PARPT:
            # Scoring comes out of the same night's budget as the tends.
            scoring_started = time.monotonic()
            records = refresh_parpt_scores(
                garden_list,
                limit=getattr(args, "rescore_limit", parpt.DEFAULT_RESCORE_LIMIT),
                model=args.model,
            )
            budget_seconds = max(0.0, budget_seconds - (time.monotonic() - scoring_started))
            full_order = parpt.order_by_parpt_score(garden_list, records)
        else:
            seed = getattr(args, "random_seed", None)
            rng = random.Random(seed) if seed is not None else None
            full_order = overnight.random_order(garden_list, rng=rng)
        attempted_before = overnight.read_attempted(path=cursor_path)
        order, cycle_reset = overnight.resume_order(full_order, attempted_before)
        if not cycle_reset:
            carried = order
            order = overnight.continue_into_next_cycle(carried, full_order, cycle_reset)
        broken_limit = getattr(args, "broken_first_limit", broken.DEFAULT_BROKEN_FIRST_LIMIT)
        if strategy is overnight.Strategy.PARPT and broken_limit > 0:
            # Also out of tonight's budget, like the scoring above.
            check_started = time.monotonic()
            now = datetime.now(timezone.utc)
            found = broken.fetch_broken(garden_list, now)
            stats = state.repo_stats()
            order, jumped = broken.broken_first(
                order, full_order, found,
                {repo: s.last_run for repo, s in stats.items()}, now, limit=broken_limit,
            )
            budget_seconds = max(0.0, budget_seconds - (time.monotonic() - check_started))
            for repo in jumped:
                print(f"gardener: overnight: broken first: {repo} ({found[repo]})", file=sys.stderr)
        print(
            f"gardener: overnight starting — {len(garden_list)} repo(s) in garden, "
            f"strategy={strategy.value}, budget={args.hours}h, "
            + (
                "starting a fresh cycle (every repo already attempted last cycle)"
                if cycle_reset
                else f"{len(attempted_before)} repo(s) already attempted this cycle, "
                f"{len(carried)} left before the next cycle begins"
            ),
            file=sys.stderr,
        )

    # An absent attribute (a synthetic Namespace, not the real parser) falls
    # back to the default; an explicit 0/negative is still clamped to 1
    # rather than silently widening to the default. The real parser rejects
    # those at parse time (`concurrency_arg`), so the clamp only ever sees
    # a synthetic Namespace.
    requested_concurrency = getattr(args, "concurrency", None)
    if requested_concurrency is None:
        requested_concurrency = overnight.DEFAULT_OVERNIGHT_CONCURRENCY
    concurrency = max(1, requested_concurrency)
    outcomes: list[overnight.RepoOutcome] = []
    start_time = time.monotonic()
    attempted = 0
    aborted_on_block = False

    def persist_cursor() -> None:
        """Write the resume cursor for everything attempted so far.

        Called after *every* batch, not once at the end of the run, because
        on this device a long `overnight` run is more likely to be killed
        mid-garden (Android kills every background process when UserLand is
        swiped away — see `~/.claude/CLAUDE.md`) than to reach the end of
        its loop. A cursor written only after the loop is a cursor that
        exists mainly for the runs that didn't need it: the 2026-07-25 run
        tended 6 repos, was killed, and the next run started the cycle over
        from zero because none of those 6 had ever been persisted (issue
        #42). Writing per batch is what makes docs/OVERNIGHT.md's "a run
        that gets interrupted partway through the garden doesn't lose
        progress on the repos it already finished" actually true.

        Both branches are computed from the accumulated `outcomes`/
        `attempted` rather than just this batch's, so this is idempotent —
        calling it again after the loop rewrites the same values. The
        blocked-abort rule is unchanged and simply applies as of whatever
        has been attempted at call time.

        Never raises. This is bookkeeping about a tend that has already
        finished, and it sits between the two other post-tend bookkeeping
        steps — `_safe_record_run` and `_notify_run` — that were already
        guarded the same way. On 2026-09-05 all three hit the same
        transient `ENOSYS` from the sandbox filesystem within one second;
        the two guarded ones logged and moved on, this one raised, and a
        six-hour budget ended after one repo with ten candidates never
        dispatched (issue #155). The cost of a lost cursor write is a repo
        possibly re-attempted next cycle, which is nothing next to the rest
        of the night.
        """
        try:
            if strategy is overnight.Strategy.ROUND_ROBIN:
                # On a blocked abort, advance only as far as the LAST repo
                # that got a real attempt before the first blocked one — a
                # bare index can't express "skip the middle one", so anything
                # at or after the first blocked repo is left to be
                # re-attempted next run. With concurrency > 1 that can mean
                # re-tending a repo later in the same batch that did succeed;
                # re-tending is idempotent enough (it's just another cycle)
                # and far cheaper than silently skipping a repo. The same
                # bare-index limit means a lock-skipped repo IS advanced
                # past here (it comes round again next cycle, like any other
                # repo the index has passed) — only the name-keyed branch
                # below can single it out.
                advanced = _first_blocked_index(outcomes) if aborted_on_block else attempted
                overnight.write_cursor((start_index + advanced) % len(garden_list), path=cursor_path)
            else:
                # Here the cursor is a set of repo names rather than a
                # position, so it can be precise: drop exactly the blocked
                # and lock-skipped repos — neither got a real attempt — and
                # keep every genuinely-attempted one, whatever order they
                # ran in.
                newly_attempted = [
                    outcome.repo for outcome in outcomes if not (outcome.blocked or outcome.locked)
                ]
                overnight.write_attempted(
                    overnight.next_attempted(attempted_before, cycle_reset, newly_attempted, carried),
                    path=cursor_path,
                )
        except OSError as e:
            print(
                f"gardener: overnight: cursor write failed (non-fatal): {e} — the repos "
                "attempted so far this run may be re-attempted next cycle",
                file=sys.stderr,
            )

    announced_next_cycle = False
    if routing is not None and concurrency > 1:
        batches = overnight.batch_repos_by_provider(
            order, concurrency, _plan_providers(routing, order), _provider_caps(routing),
        )
    else:
        batches = overnight.batch_repos(order, concurrency)
    pending_batches = list(batches)
    waited_for_reset = False
    max_runs = getattr(args, "max_runs", None)
    max_tokens = getattr(args, "max_tokens", None)
    # Whole seconds, like the `state.now_iso()` timestamps it is compared
    # with: a run recorded in this same second must count.
    run_started_at = datetime.now(timezone.utc).replace(microsecond=0)
    while pending_batches:
        repo_batch = pending_batches.pop(0)
        # `--max-runs`/`--max-tokens`: caps on starting another batch, checked
        # before the time budget (overnight.cap_stop_reason). Neither set is
        # no check at all.
        dispatched = sum(1 for outcome in outcomes if not outcome.locked)
        tokens_used = _tokens_recorded_since(run_started_at, args.state_db) if max_tokens is not None else 0
        cap_reason = overnight.cap_stop_reason(dispatched, tokens_used, max_runs, max_tokens)
        if cap_reason:
            print(f"gardener: overnight stopping — {cap_reason}", file=sys.stderr)
            break
        repo_batch = overnight.cap_batch(repo_batch, dispatched, max_runs)
        elapsed = time.monotonic() - start_time
        # Checked once per batch, not once per repo: a batch's own
        # wall-clock time is bounded by one repo's tend timeout
        # (everything inside it runs in parallel, not stacked), so the
        # existing "elapsed + one repo's timeout <= budget" headroom check
        # is still the right test here — see overnight.batch_repos.
        if not overnight.has_time_for_another_repo(
            elapsed, budget_seconds, tend_timeout, attempted
        ):
            print(
                f"gardener: overnight stopping — insufficient budget remaining for "
                f"another repo ({budget_seconds - elapsed:.0f}s left, "
                f"need {tend_timeout}s headroom)",
                file=sys.stderr,
            )
            break

        if carried and not announced_next_cycle and any(repo not in carried for repo in repo_batch):
            announced_next_cycle = True
            print(
                "gardener: overnight: the current cycle's remaining repo(s) have been "
                "dispatched — continuing into the next cycle",
                file=sys.stderr,
            )
        progress = (
            f"{attempted + 1}/{len(order)}" if len(repo_batch) == 1
            else f"{attempted + 1}-{attempted + len(repo_batch)}/{len(order)}"
        )
        print(
            f"gardener: overnight dispatching tend for {', '.join(repo_batch)} "
            f"({progress} candidates this run"
            + (f", concurrency={len(repo_batch)}" if len(repo_batch) > 1 else "")
            + ")...",
            file=sys.stderr,
        )
        if len(repo_batch) == 1:
            # No thread pool at all for the concurrency=1 path —
            # byte-for-byte the same call sequence overnight has always made.
            batch_outcomes = [_dispatch_one_for_overnight(repo_batch[0], args)]
        else:
            with ThreadPoolExecutor(max_workers=len(repo_batch)) as pool:
                futures = {
                    pool.submit(_dispatch_one_for_overnight, repo, args): repo
                    for repo in repo_batch
                }
                results_by_repo = {futures[f]: f.result() for f in as_completed(futures)}
            # Preserve repo_batch's order in `outcomes`, not completion order,
            # so the batch summary's per-repo list stays deterministic.
            batch_outcomes = [results_by_repo[repo] for repo in repo_batch]
        outcomes.extend(batch_outcomes)
        attempted += len(repo_batch)
        aborted_on_block = any(outcome.blocked for outcome in batch_outcomes)

        # Persisted here, before the abort branch below acts on it, because
        # `persist_cursor` reads `aborted_on_block` to decide how far the
        # cursor may advance — writing first and classifying after would
        # advance it straight past the repos that just failed to
        # authenticate, which is the exact 2026-07-24 failure #38 fixed.
        persist_cursor()

        # A blocked failure is global to this device, not specific to the
        # repo that hit it: every remaining repo in the garden is about to
        # fail the same way, in seconds, for free. Stop the run instead of
        # marching the whole garden through a condition none of them can
        # survive. Each of the three classes has done exactly that here: a
        # ~20-minute credential blip burned 12 of 15 repos on 2026-07-24; an
        # exhausted usage window burned 20 of 32 in four minutes on
        # 2026-07-25 and 15 more on 2026-07-20; an unreachable
        # api.github.com burned 17 across 2026-07-21 and 2026-07-25 — every
        # one with the cursor advanced past it, leaving the garden untended
        # until the next night.
        if aborted_on_block and not waited_for_reset:
            # An exhausted usage window names its reset time. When that
            # still leaves room for a tend, wait it out (once per night)
            # and re-attempt the repos that hit it, instead of losing the
            # rest of the night. Anything else — or a second limit — aborts
            # exactly as before.
            text = next((o.gap_summary or "" for o in batch_outcomes if o.blocked), "")
            remaining = budget_seconds - (time.monotonic() - start_time)
            if _wait_for_usage_reset(text, remaining, tend_timeout) is not None:
                waited_for_reset = True
                blocked_repos = [o.repo for o in batch_outcomes if o.blocked]
                outcomes[:] = [o for o in outcomes if not o.blocked]
                attempted -= len(blocked_repos)
                aborted_on_block = False
                pending_batches.insert(0, blocked_repos)
                continue

        if aborted_on_block:
            reason, recovery = _blocking_reason(batch_outcomes)
            print(
                f"gardener: overnight aborting — {reason}. "
                "Not advancing the resume cursor past the affected repo(s), so they are "
                f"re-attempted rather than skipped. {recovery}",
                file=sys.stderr,
            )
            break

    # Rewrites what the last batch already persisted, except in the one case
    # the loop never reached a batch at all (an empty garden order, or no
    # budget headroom even for the first repo) — there the cursor still needs
    # its no-op refresh to preserve the pre-per-batch-persistence behavior.
    persist_cursor()

    elapsed_total = time.monotonic() - start_time
    skipped = len(order) - attempted
    summary = overnight.build_batch_summary(outcomes, elapsed_total, skipped)
    print(f"gardener: overnight done — {summary.message}", file=sys.stderr)
    if aborted_on_block:
        # One alert, not two: the ABORTED title names the one thing an
        # operator has to act on, and the batch summary rides along in its
        # body (on its own it reads as a pile of ordinary per-repo errors).
        # The blocked repos' own FAILED alerts were held back in
        # `_dispatch_tend` (see `_quiet_device_global`).
        reason, recovery = _blocking_reason(outcomes)
        try:
            notify.default_notifier().notify(
                f"gardener overnight: ABORTED — {reason}",
                f"{skipped} repo(s) left untended and the resume cursor was held back so they "
                f"aren't skipped. {recovery}\n\n{summary.message}",
                notify.Level.ERROR,
            )
        except Exception as e:  # noqa: BLE001 - the alert must never fail the run it reports on
            print(f"gardener: overnight abort notification failed (non-fatal): {e}", file=sys.stderr)
    else:
        try:
            notify.default_notifier().notify(summary.title, summary.message, summary.level)
        except Exception as e:  # noqa: BLE001 - the batch summary alert must never fail the run it reports on
            print(f"gardener: overnight summary notification failed (non-fatal): {e}", file=sys.stderr)

    return 0


def _self_update_log_line(result: selfupdate.UpdateResult) -> str:
    return f"gardener: self-update: {result.message}"


# Which self-update outcomes are worth waking someone up for. Every
# SKIPPED_* status means the same operationally-important thing — the run
# about to happen is tending the garden with whatever code is already on
# disk, which may be behind `origin` — and a skip is only ever *logged* to
# stderr, so an unattended run can go on silently using stale code for as
# long as nobody reads the logs. UP_TO_DATE/UPDATED/UPDATE_AVAILABLE are
# deliberately absent: the routine path must stay silent, or a nightly
# alert becomes noise that gets muted, taking the real warnings with it.
_SELF_UPDATE_ALERT_LEVELS = {
    selfupdate.UpdateStatus.SKIPPED_NO_GIT: notify.Level.WARNING,
    selfupdate.UpdateStatus.SKIPPED_DIRTY: notify.Level.WARNING,
    selfupdate.UpdateStatus.SKIPPED_DETACHED: notify.Level.WARNING,
    selfupdate.UpdateStatus.SKIPPED_NO_UPSTREAM: notify.Level.WARNING,
    selfupdate.UpdateStatus.SKIPPED_NOT_FAST_FORWARD: notify.Level.WARNING,
    selfupdate.UpdateStatus.ERROR: notify.Level.ERROR,
}


def _notify_self_update(result: selfupdate.UpdateResult) -> None:
    """Alert on a self-update outcome that left `cmd_overnight` running
    code it couldn't confirm is current. Mirrors `_notify_run`'s stance
    exactly — this only maps an `UpdateResult` to a (title, message,
    level) tuple and hands it to a `Notifier`, and never raises, because
    alerting must never break the run it reports on.

    Scoped to the unattended `overnight` path on purpose: `gardener
    update` run by hand already prints the same outcome to a human who is
    watching, and firing a Discord alert at someone for a command they
    just typed is noise, not visibility. The one deliberate exception is
    a change to the garden or the merge allow-list, which are safety
    gates rather than preferences; see `_notify_membership`.
    """
    level = _SELF_UPDATE_ALERT_LEVELS.get(result.status)
    if level is None:
        return

    if level is notify.Level.ERROR:
        title = "gardener overnight: self-update FAILED"
    else:
        title = "gardener overnight: self-update SKIPPED — tending with stale code"

    message = result.message
    if result.old_sha and result.new_sha:
        message = f"{message}\n\nlocal: {result.old_sha[:9]}\norigin: {result.new_sha[:9]}"

    try:
        notify.default_notifier().notify(title, message, level)
    except Exception as e:  # noqa: BLE001 - alerting must never break the run it reports on
        print(f"gardener: self-update: notification failed (non-fatal): {e}", file=sys.stderr)


def cmd_update(args: argparse.Namespace) -> int:
    """Fast-forward gardener's own checkout to `origin/<current-branch>`
    (see `selfupdate.py`'s module docstring for exactly what "safe to" means
    — a dirty tree, detached HEAD, or diverged branch all skip rather than
    force anything). `--check` fetches and reports whether an update is
    available without applying it. Returns 1 only for `UpdateStatus.ERROR`
    — every skip status is a normal, expected outcome (e.g. this checkout
    has local changes), not a CLI failure."""
    result = selfupdate.self_update(check_only=args.check)
    print(_self_update_log_line(result))
    return 1 if result.status is selfupdate.UpdateStatus.ERROR else 0


#: Prefix printed for each severity. Plain ASCII on purpose — this is read
#: over SSH and in a phone terminal as often as in a real one.
_DOCTOR_MARKS = {
    doctor.Severity.OK: "  ok  ",
    doctor.Severity.WARN: " warn ",
    doctor.Severity.ERROR: " ERROR",
    doctor.Severity.SKIPPED: " skip ",
}


def _print_doctor_finding(finding: doctor.Finding) -> None:
    subject = f"{finding.check}: {finding.repo}" if finding.repo else finding.check
    print(f"[{_DOCTOR_MARKS[finding.severity]}] {subject}: {finding.message}")
    if finding.fix:
        print(f"           fix: {finding.fix}")


def cmd_doctor(args: argparse.Namespace) -> int:
    """Read-only health check over gardener's own local state — see
    `doctor.py`'s module docstring for what each check exists to catch and
    why none of them repair anything.

    Exit status is the point of this command being scriptable: `1` for any
    ERROR (something will fail on the next run), `0` otherwise. A WARN or a
    SKIPPED check is not a failure — `doctor` running on a phone with no
    signal skips every `gh` check and must still exit `0`."""
    report = doctor.run_checks(
        cache_dir=args.cache_dir or default_repos_cache_dir(),
        state_dir=args.state_dir or state.default_state_dir(),
        garden_repos=garden.list_garden(path=args.garden_file),
        allowlist_repos=merge_allowlist.list_allowed(path=args.allowlist_path),
        offline=args.offline,
    )

    shown = report.findings if args.verbose else report.problems
    for finding in shown:
        _print_doctor_finding(finding)

    problems = report.problems
    errors = [f for f in problems if f.severity is doctor.Severity.ERROR]
    if not problems:
        checked = len(report.findings)
        print(f"no problems found ({checked} check(s) ran)")
    else:
        if not args.verbose:
            print()
        print(
            f"{len(problems)} problem(s): {len(errors)} error(s), "
            f"{len(problems) - len(errors)} warning(s)"
        )
    return 1 if errors else 0


def cmd_status(args: argparse.Namespace) -> int:
    all_devices = getattr(args, "all_devices", False)
    if all_devices:
        config = hub.load_config()
        if config is None:
            print(f"error: --all-devices needs a hub; set {hub.URL_ENV}", file=sys.stderr)
            return 2
        try:
            runs = hub.fetch_runs(config, repo=args.repo, limit=args.limit)
        except hub.HubError as e:
            print(f"error: could not read the hub: {e}", file=sys.stderr)
            return 1
    else:
        runs = state.list_runs(db_path=args.state_db, repo=args.repo, limit=args.limit)
    if not runs:
        if args.repo:
            # An empty filtered result is not an empty history: list_runs
            # matches the recorded owner/name exactly, case included, and
            # GitHub's names are case-insensitive.
            print(f"no runs recorded for {args.repo!r} "
                  "(--repo matches the owner/name a run was recorded under exactly, case included)")
        else:
            print("no runs recorded yet")
        return 0
    device_col = f"{'device':<14} " if all_devices else ""
    # Only when some listed run was routed: with routing off the table is
    # exactly what it always was.
    routed = any(r.provider for r in runs)
    provider_col = f"{'provider':<14} " if routed else ""
    # Likewise only when some listed run reported token usage.
    counted = any(r.counted_tokens is not None for r in runs)
    tokens_col = f"{'tokens':>8} " if counted else ""
    header = (f"{'timestamp':<20} {device_col}{'repo':<32} {'mode':<11} {'outcome':<10} "
              f"{provider_col}{tokens_col}summary")
    print(header)
    print("-" * len(header))
    for r in runs:
        summary = (r.gap_summary or "").replace("\n", " ")
        if len(summary) > 60:
            summary = summary[:57] + "..."
        device = f"{(r.device or '—'):<14} " if all_devices else ""
        provider = ""
        if routed:
            name = (r.provider or "—") + ("*" if r.escalated_from else "")
            provider = f"{name:<14} "
        tokens = f"{format_tokens(r.counted_tokens) if r.counted_tokens is not None else '—':>8} " if counted else ""
        print(f"{r.timestamp:<20} {device}{r.repo:<32} {r.mode:<11} {r.outcome:<10} {provider}{tokens}{summary}")
    if routed and any(r.escalated_from for r in runs):
        print("* escalated to this provider after an earlier one failed")
    return 0


def cmd_route(args: argparse.Namespace) -> int:
    """`gardener route` — explain where a run for one repo would go, from
    its cached clone (`RoutingService.explain`, with the same readiness and health
    checks a real dispatch makes). Read-only: never clones, refreshes or
    dispatches anything, so a repo gardener has never cloned is an error
    pointing at `--path` rather than a surprise clone."""
    try:
        routing = load_routing(args.routing_file)
    except DispatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if routing is None:
        where = args.routing_file or default_routing_path()
        print(f"no routing file at {where}: routing is off, every run uses the single configured "
              "harness (see docs/HARNESSES.md's \"Provider routing\")")
        return 0
    path = args.path or cached_clone_path(args.repo)
    if not path.is_dir():
        print(f"error: no clone of {args.repo} at {path}; run `gardener align --repo {args.repo}` "
              "once, or pass --path to any checkout of it", file=sys.stderr)
        return 2
    mode = Mode(args.mode)
    try:
        base = load_harness_config()
        readiness = None if args.no_ready else DispatchReadiness(dispatch_routing_base(base))
    except DispatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    service = RoutingService(routing)
    if args.no_health:
        service.health = AssumeHealthy()
    print(service.explain(mode, args.repo, path, readiness=readiness))
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    """`gardener eval <provider>` — run `provider_eval`'s graded tasks against one routing
    provider and write the evidence file. Refuses a provider that costs anything (a
    subscription's quota or a metered bill) without `--spend-quota`, and never writes
    `routing.json`: it prints what the evidence supports and the operator decides."""
    from gardener import __version__, provider_eval
    from gardener.routing import DispatchRunner

    try:
        routing = load_routing(args.routing_file)
    except DispatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if routing is None:
        where = args.routing_file or default_routing_path()
        print(f"error: no routing file at {where}; `gardener eval` evaluates a provider named in one "
              "(see docs/EVAL.md)", file=sys.stderr)
        return 2
    provider = routing.providers.get(args.provider)
    if provider is None:
        print(f"error: no provider {args.provider!r} in the routing file (it has: "
              f"{', '.join(sorted(routing.providers))})", file=sys.stderr)
        return 2
    if provider.cost != "free" and not args.spend_quota:
        print(f"error: {provider.name} is a {provider.cost} provider, and an eval runs up to "
              f"{len(provider_eval.TASKS)} real agent tasks on it. Re-run with --spend-quota to spend "
              "that.", file=sys.stderr)
        return 2
    if args.keep is not None and args.keep.exists() and any(args.keep.iterdir()):
        print(f"error: --keep directory {args.keep} is not empty", file=sys.stderr)
        return 2
    try:
        base = dispatch_routing_base(load_harness_config())
    except DispatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    service = RoutingService(provider_eval.eval_config(routing, provider))
    if args.no_health:
        service.health = AssumeHealthy()
    readiness = DispatchReadiness(base, service.kinds)
    print(f"eval {provider.name} ({provider.kind}{', ' + provider.model if provider.model else ''}; "
          f"{provider.cost}), gardener {__version__}")

    def progress(outcome):
        for line in provider_eval.describe_task(outcome):
            print(line, flush=True)

    evidence = provider_eval.run_eval(provider, service, DispatchRunner(), base, readiness,
                                      keep_dir=args.keep, progress=progress)
    path = provider_eval.write_evidence(evidence, state.default_state_dir())
    print(f"evidence: {path}")
    if args.keep is not None:
        print(f"sandboxes kept under {args.keep}")
    for line in provider_eval.suggestion_lines(evidence):
        print(line)
    return 0 if evidence.complete else 1


def cmd_hub_serve(args: argparse.Namespace) -> int:
    data_dir = args.data_dir or state.default_state_dir() / "hub"
    return hub.serve(host=args.host, port=args.port, data_dir=data_dir)


def cmd_hub_sync(args: argparse.Namespace) -> int:
    """Drain this device's whole outbox to the hub, with no deadline: the
    backfill after configuring a device, and the manual retry after an
    outage. Safe to repeat — the hub ignores runs it already holds."""
    config = hub.load_config()
    if config is None:
        print(f"error: no hub configured; set {hub.URL_ENV} and {hub.TOKEN_ENV}", file=sys.stderr)
        return 2
    result = hub.push_pending(config, db_path=args.state_db, deadline_seconds=None)
    print(f"pushed {result.pushed} run(s); {result.remaining} still queued")
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
        return 1
    return 0


def cmd_hub_status(args: argparse.Namespace) -> int:
    """This device's side of the hub: whether one is configured, how much
    of the history is still waiting to be pushed, and whether the hub holds
    exactly what this device has pushed. The last part is one request
    (`hub.REQUEST_TIMEOUT_SECONDS`); with no signal it says so and the
    local lines still answer. Exits 1 on a mismatch, so it can be scripted
    as the per-device count check RFC 0007 gates the orphaned-PR check on."""
    config = hub.load_config()
    count, oldest = state.pending_push_summary(db_path=args.state_db)
    if config is None:
        print(f"no hub configured ({hub.URL_ENV} unset): run history is local only")
        return 0
    print(f"hub:    {config.url}")
    print(f"device: {notify.load_device_name()} (locally; the hub names runs after the token)")
    print(f"heartbeat: every {config.heartbeat_seconds} s while dispatching"
          if config.heartbeat_seconds > 0 else f"heartbeat: off ({hub.HEARTBEAT_ENV}=0)")
    if not config.token:
        print(f"error: {hub.TOKEN_ENV} is not set, so nothing can be pushed", file=sys.stderr)
        return 1
    print(f"queued: {count} run(s) not yet pushed" + (f", oldest {oldest}" if oldest else ""))
    try:
        answer = hub.fetch_devices(config)
    except hub.HubError as e:
        print(f"on hub: unknown, the hub could not be asked ({e})")
        return 0
    me = answer.get("you")
    held = next(
        (d.get("runs", 0) for d in answer.get("devices", []) if d.get("device") == me), 0
    )
    pushed = state.count_runs(db_path=args.state_db) - count
    if held == pushed:
        print(f"on hub: {held} run(s) as {me!r}, matching the {pushed} pushed from here")
        return 0
    print(f"on hub: {held} run(s) as {me!r}, but {pushed} were pushed from here: MISMATCH")
    return 1


def cmd_hub_devices(args: argparse.Namespace) -> int:
    """Every device in a hub's store: run count, newest run, how long it has
    been quiet, and its latest session. Reads the store directly, so it runs
    where the hub does (`docker exec gardener-hub gardener hub devices`),
    which is what the gateway's watchdog calls."""
    data_dir = args.data_dir or state.default_state_dir() / "hub"
    summaries = hub.device_summaries(data_dir / "gardener.sqlite3")
    if args.json:
        print(json.dumps({"devices": summaries, "quiet_after_seconds": hub.QUIET_AFTER_SECONDS}))
        return 0
    if not summaries:
        print("no device has pushed to this hub yet")
        return 0
    for d in summaries:
        session = d["last_session"]
        flags = [f for f, on in (("QUIET", d["quiet"]), ("ALL-ERRORS", session["all_errors"])) if on]
        print(f"{d['device']}: {d['runs']} run(s), last {d['last_run_at'] or 'never'}; "
              f"latest session {session['runs']} run(s), {session['errors']} error(s)"
              + (f"  [{', '.join(flags)}]" if flags else ""))
    return 0


def cmd_hub_digest(args: argparse.Namespace) -> int:
    """A plain-text summary of the last `--hours` across every device in a
    hub's store, for a once-a-day post (the gateway's digest timer)."""
    data_dir = args.data_dir or state.default_state_dir() / "hub"
    print(hub.digest(data_dir / "gardener.sqlite3", hours=args.hours))
    return 0


def cmd_hub_city_still(args: argparse.Namespace) -> int:
    """Fleet City (RFC 0026) drawn headless to a PNG, for the gateway's
    digest timer to attach to the owner's private digest. Exits 0 with the
    PNG written, 2 when Strata's binding or library is missing or isn't the
    pinned release, 1 when rendering fails."""
    from gardener import fleetcity, fleetweather

    data_dir = args.data_dir or state.default_state_dir() / "hub"
    db_path = data_dir / "gardener.sqlite3"
    city = fleetcity.build_city(
        db_path,
        snapshot=fleetcity.load_snapshot(data_dir),
        garden_repos=hub.union_device_lists(db_path)["garden"],
        nights=max(1, int(args.hours // 24) + 1),
    )
    weather = None
    if args.weather_sample is not None:
        try:
            weather = fleetweather.parse_sample(json.loads(args.weather_sample.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError) as exc:
            print(f"gardener hub city-still: --weather-sample: {exc}", file=sys.stderr)
            return 2
    else:
        forecaster = fleetweather.Forecaster(fleetweather.Config.from_env(os.environ))
        if forecaster.config.enabled:
            weather, status = forecaster.sample(data_dir)
            if weather is None:
                print(f"gardener hub city-still: no weather: {status}", file=sys.stderr)
    try:
        result = fleetcity.render_still(city, args.out, width=args.width, height=args.height, hours=args.hours,
                                        lib_path=args.strata_lib, binding_dir=args.strata_python,
                                        weather=weather)
    except fleetcity.StillUnavailable as exc:
        print(f"gardener hub city-still: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - one line for the timer's log, never a traceback
        print(f"gardener hub city-still: rendering failed: {exc!r}", file=sys.stderr)
        return 1
    lit = result["lit"]
    print(f"Fleet City: {result['repos']} repos; last {args.hours:g} h: {lit['ok']} tended, "
          f"{lit['created']} created, {lit['error']} errored")
    if result.get("weather"):
        print(fleetweather.describe_summary(result["weather"]))
    return 0


def cmd_hub_token(args: argparse.Namespace) -> int:
    """Mint a device token. The token goes in that device's hub.env; only
    the digest line goes on the hub, so the hub never holds a usable one."""
    token = hub.mint_token()
    print(f"device token (put in {args.device}'s hub.env as {hub.TOKEN_ENV}=…):")
    print(f"  {token}")
    print(f"hub entry (append to {hub.DEVICE_TOKENS_ENV}, comma-separated):")
    print(f"  {args.device}:{hub.token_digest(token)}")
    return 0


def cmd_tail_transcript(args: argparse.Namespace) -> int:
    """Pretty-print a Claude Code session transcript (`.jsonl`) — the same
    file `align`/`tend`/`overnight` now print the path to via `gardener:
    session transcript: ...` shortly after dispatch starts (see
    `dispatch.py`'s "Live transcript visibility" section and
    `transcript.py`). Standalone from the rest of gardener's dispatch flow
    deliberately: it only ever reads a file, so it's safe to point at a
    transcript from a still-in-progress dispatch (`-f`/`--follow`) or one
    that already finished."""
    return transcript.print_transcript(args.path, follow=args.follow)


def _session_activity(session: sessions.Session) -> str:
    """What a live session is working on right now, read back out of its own
    run log via the same parser the dashboard uses
    (`dashboard.parse_in_progress`) — reusing that rather than adding a
    second bookkeeping channel, so the writing and reading halves can't
    drift apart. Best-effort: a missing or unreadable log just means no
    detail, never an error."""
    if session.log_path is None:
        return ""
    try:
        in_flight = dashboard.parse_in_progress(dashboard.tail_lines(session.log_path))
    except OSError:
        return ""
    if not in_flight:
        return ""
    return "tending " + ", ".join(in_flight)


def _ps_sessions(args: argparse.Namespace) -> list[sessions.Session]:
    return sessions.list_sessions(
        state_dir=getattr(args, "state_dir", None),
        include_exited=getattr(args, "all", False),
    )


def cmd_ps(args: argparse.Namespace) -> int:
    """List gardener's dispatching sessions — `docker ps` for a garden.

    Only live sessions by default; `-a`/`--all` includes recently exited
    ones (see `sessions.py` on why "live" is a lock probe rather than a pid
    check). `-q`/`--quiet` prints bare ids, so `gardener stop $(gardener ps
    -q)` works the way the docker equivalent does."""
    found = _ps_sessions(args)
    if args.quiet:
        for session in found:
            print(session.short_id)
        return 0
    if not found:
        print(
            "no gardener sessions running"
            if not args.all
            else "no gardener sessions recorded yet"
        )
        return 0
    # STARTED is age-since-start, not runtime, so it stays honest for an
    # exited session too — the same split `docker ps` makes between its
    # CREATED and STATUS columns.
    header = f"{'SESSION':<10} {'COMMAND':<10} {'TARGET':<34} {'PID':<8} {'STARTED':<8} STATUS"
    print(header)
    print("-" * len(header))
    for session in found:
        status = "running" if session.running else "exited"
        if session.running:
            activity = _session_activity(session)
            if activity:
                status = f"running ({activity})"
        target = session.target
        if len(target) > 34:
            target = target[:31] + "..."
        print(
            f"{session.short_id:<10} {session.command:<10} {target:<34} "
            f"{session.pid:<8} {sessions.format_age(session.age_seconds()):<8} {status}"
        )
    return 0


def _targets_to_signal(args: argparse.Namespace) -> tuple[list[sessions.Session], int]:
    """The sessions `stop`/`kill` should act on, plus the exit code to use
    if that list is empty. `--all` over an empty garden of sessions is a
    no-op worth reporting, not a failure; a named session that doesn't
    exist is a failure."""
    if not args.session and not args.all:
        print(
            "gardener: name a session to act on (see `gardener ps`), or pass "
            "--all to act on every running session",
            file=sys.stderr,
        )
        return [], 2
    live = sessions.list_sessions(state_dir=getattr(args, "state_dir", None))
    if args.all:
        if not live:
            print("no gardener sessions running — nothing to stop")
        return live, 0
    resolved: list[sessions.Session] = []
    for ident in args.session:
        try:
            resolved.append(sessions.resolve(ident, live))
        except sessions.SessionLookupError as e:
            print(f"gardener: {e}", file=sys.stderr)
            return [], 1
    return resolved, 0


def _report_stop(result: sessions.StopResult) -> None:
    session = result.session
    what = f"{session.short_id} ({session.command} {session.target}, pid {session.pid})"
    if not result.stopped:
        print(
            f"gardener: {what} is still running after being signalled — it may be "
            "stuck in an uninterruptible state; check `gardener ps` and, if it "
            "persists, kill it by pid",
            file=sys.stderr,
        )
        return
    extra = ""
    if len(result.signalled) > 1:
        extra = f" (and {len(result.signalled) - 1} child process(es))"
    if result.escalated:
        extra += " — escalated to SIGKILL after the grace period"
    print(f"stopped {what}{extra}")


def cmd_stop(args: argparse.Namespace) -> int:
    """Stop one or more running sessions gracefully — `docker stop`.

    SIGTERM to the session's whole process tree (the dispatched `claude`
    and anything it spawned, not just gardener itself — see `sessions.py`),
    then SIGKILL for whatever is still alive after `--time` seconds."""
    targets, code = _targets_to_signal(args)
    if not targets:
        return code
    failed = False
    for session in targets:
        result = sessions.stop(session, timeout=args.time)
        _report_stop(result)
        failed = failed or not result.stopped
    return 1 if failed else 0


def cmd_kill(args: argparse.Namespace) -> int:
    """Signal one or more running sessions immediately — `docker kill`.

    No grace period and no escalation: `--signal` (default SIGKILL) is sent
    to the session's process tree once. Prefer `gardener stop` unless a
    session is already wedged — an overnight run killed outright still
    keeps the resume cursor it persisted per batch, but loses whatever the
    in-flight `claude` dispatch was doing."""
    targets, code = _targets_to_signal(args)
    if not targets:
        return code
    try:
        sig = _parse_signal(args.signal)
    except ValueError as e:
        print(f"gardener: {e}", file=sys.stderr)
        return 1
    failed = False
    for session in targets:
        result = sessions.stop(session, sig=sig, escalate=False)
        _report_stop(result)
        failed = failed or not result.stopped
    return 1 if failed else 0


def _parse_signal(name: str) -> int:
    """`KILL`, `SIGKILL`, `9` — all three spellings `docker kill --signal`
    accepts.

    Only real, deliverable signals. A bare number used to be returned
    unchecked, and a name was looked up with `getattr` on the whole
    `signal` module: `0` (also reachable as `_DFL`/`_BLOCK`) is the
    liveness probe, which delivers nothing, and an out-of-range number made
    `os.kill` fail with `EINVAL`, which `sessions._signal_pids` skips. Both
    left the session running and `kill` reporting it as possibly stuck in
    an uninterruptible state."""
    raw = str(name).strip()
    if raw.isdigit():
        number = int(raw)
        if number in signal.valid_signals():
            return number
    else:
        candidate = raw.upper()
        if not candidate.startswith("SIG"):
            candidate = "SIG" + candidate
        try:
            return int(signal.Signals[candidate])
        except KeyError:
            pass
    raise ValueError(
        f"unknown signal '{name}' — pass a name like KILL/TERM/INT or a "
        "number like 9"
    )


def signal_arg(value: str) -> str:
    """argparse `type=` for `kill -s/--signal`, so a bad signal is a usage
    error even when no session matches (`cmd_kill` resolves its targets
    first). Returns `value` unchanged; `cmd_kill` keeps calling
    `_parse_signal` itself, the backstop for a Namespace built without
    argparse."""
    try:
        _parse_signal(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return value


def cmd_dashboard(args: argparse.Namespace) -> int:
    port = dashboard.find_free_port(preferred=args.port)
    if port != args.port:
        print(
            f"gardener: port {args.port} is already in use — serving on {port} instead",
            file=sys.stderr,
        )
    dashboard.run_server(port=port, state_dir=args.state_dir)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gardener",
        description="Dispatch Claude Code against a fleet of repos: audit one against your "
                    "engineering conventions, or make real progress via each repo's own dev-loop skill.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    align = sub.add_parser("align", help="Audit (and optionally fix) a target repo's alignment gaps")
    align.add_argument("--repo", required=True, type=repo_arg, help="owner/name of the target GitHub repo")
    group = align.add_mutually_exclusive_group()
    group.add_argument(
        "--implement", action="store_true",
        help="Authorize Claude to implement fixes in the target repo (branch, commit, PR)",
    )
    group.add_argument(
        "--file-issue", action="store_true",
        help="Authorize Claude to open one scoped GitHub issue summarizing the gaps",
    )
    align.add_argument("--model", default=None, help="Model override passed to the agent harness (default $GARDENER_HARNESS_MODEL)")
    align.add_argument(
        "--timeout", type=positive_seconds, default=None,
        help=f"Seconds to wait for the dispatched agent run (default ${ALIGN_TIMEOUT_ENV} "
             f"or {DEFAULT_TIMEOUT_SECONDS})",
    )
    align.add_argument(
        "--conventions-repo", default=None, metavar="GIT_URL",
        help="Git URL of the conventions repo to audit against "
             f"(default: ${conventions.CONVENTIONS_URL_ENV}; required, no built-in default)",
    )
    align.add_argument(
        "--conventions-subdir", default=None, metavar="PATH",
        help="Subdirectory of the conventions repo to use as its root, with the same required "
             f"layout (default: ${conventions.CONVENTIONS_SUBDIR_ENV}, else the repo root). "
             "For a compact rubric a budgeted harness can take whole; see docs/HARNESSES.md.",
    )
    align.add_argument(
        "--no-refresh-conventions", action="store_true",
        help="Reuse the cached conventions checkout as-is instead of fetching latest",
    )
    align.add_argument(
        "--no-refresh-target", action="store_true",
        help="Reuse a cached target-repo checkout as-is instead of fetching latest",
    )
    align.add_argument("--state-db", type=Path, default=None, help=argparse.SUPPRESS)
    # `log_name` marks a subcommand as one whose stderr narration is worth
    # persisting to a run log — see `main`. Only the dispatching commands
    # set it; `status`/`dashboard`/`allowlist`/`garden` print a result and
    # exit, and would just litter the logs dir with near-empty files.
    align.set_defaults(func=cmd_align, log_name="align")

    tend = sub.add_parser(
        "tend",
        help="Dispatch a target repo's own *-dev-loop skill (generating one first if needed)",
    )
    tend.add_argument("--repo", required=True, type=repo_arg, help="owner/name of the target GitHub repo")
    tend.add_argument(
        "--allow-merge", action="store_true",
        help="Permit `gh pr merge` this run — still requires --repo be in the merge allow-list "
             "(see `gardener allowlist add`); either condition alone is not enough",
    )
    tend.add_argument("--model", default=None, help="Model override passed to the agent harness (default $GARDENER_HARNESS_MODEL)")
    tend.add_argument(
        "--timeout", type=positive_seconds, default=None,
        help=f"Seconds to wait for the dispatched tend run (default ${TEND_TIMEOUT_ENV} "
             f"or {TEND_DEFAULT_TIMEOUT_SECONDS})",
    )
    tend.add_argument(
        "--no-refresh-target", action="store_true",
        help="Reuse a cached target-repo checkout as-is instead of fetching latest",
    )
    tend.add_argument("--state-db", type=Path, default=None, help=argparse.SUPPRESS)
    tend.set_defaults(func=cmd_tend, log_name="tend")

    allowlist = sub.add_parser("allowlist", help="Manage the tend --allow-merge repo allow-list")
    allowlist_sub = allowlist.add_subparsers(dest="allowlist_action", required=True)

    allowlist_list = allowlist_sub.add_parser("list", help="Print every allow-listed repo")
    allowlist_list.add_argument("--allowlist-path", dest="allowlist_path", type=Path, default=None, help=argparse.SUPPRESS)
    allowlist_list.set_defaults(func=cmd_allowlist)

    allowlist_add = allowlist_sub.add_parser("add", help="Add a repo to the allow-list")
    allowlist_add.add_argument("--repo", required=True, type=repo_arg, help="owner/name of the repo to allow")
    allowlist_add.add_argument("--allowlist-path", dest="allowlist_path", type=Path, default=None, help=argparse.SUPPRESS)
    allowlist_add.set_defaults(func=cmd_allowlist)

    allowlist_remove = allowlist_sub.add_parser("remove", help="Remove a repo from the allow-list")
    allowlist_remove.add_argument("--repo", required=True, help="owner/name of the repo to remove")
    allowlist_remove.add_argument("--allowlist-path", dest="allowlist_path", type=Path, default=None, help=argparse.SUPPRESS)
    allowlist_remove.set_defaults(func=cmd_allowlist)

    garden_parser = sub.add_parser(
        "garden", help="Manage the opt-in list of repos `gardener overnight` tends"
    )
    garden_sub = garden_parser.add_subparsers(dest="garden_action", required=True)

    garden_list = garden_sub.add_parser("list", help="Print every repo in the garden")
    garden_list.add_argument("--garden-file", dest="garden_file", type=Path, default=None, help=argparse.SUPPRESS)
    garden_list.set_defaults(func=cmd_garden)

    garden_add = garden_sub.add_parser("add", help="Add a repo to the garden")
    garden_add.add_argument("--repo", required=True, type=repo_arg, help="owner/name of the repo to tend overnight")
    garden_add.add_argument("--garden-file", dest="garden_file", type=Path, default=None, help=argparse.SUPPRESS)
    garden_add.set_defaults(func=cmd_garden)

    garden_remove = garden_sub.add_parser("remove", help="Remove a repo from the garden")
    garden_remove.add_argument("--repo", required=True, help="owner/name of the repo to remove")
    garden_remove.add_argument("--garden-file", dest="garden_file", type=Path, default=None, help=argparse.SUPPRESS)
    garden_remove.set_defaults(func=cmd_garden)

    overnight_parser = sub.add_parser(
        "overnight",
        help="Tend every repo in the garden, one after another, within a time budget",
    )
    overnight_parser.add_argument(
        "--hours", type=positive_hours, default=overnight.DEFAULT_OVERNIGHT_HOURS,
        help=f"Overall time budget in hours (default {overnight.DEFAULT_OVERNIGHT_HOURS})",
    )
    overnight_parser.add_argument("--model", default=None, help="Model override passed through to each dispatched tend run")
    overnight_parser.add_argument(
        "--timeout", type=positive_seconds, default=None,
        help=f"Seconds each dispatched tend run may take, also used as the budget headroom "
             f"(default ${TEND_TIMEOUT_ENV} or {TEND_DEFAULT_TIMEOUT_SECONDS})",
    )
    overnight_parser.add_argument(
        "--concurrency", type=concurrency_arg, default=overnight.DEFAULT_OVERNIGHT_CONCURRENCY,
        help=f"How many repos to tend at once (default "
             f"{overnight.DEFAULT_OVERNIGHT_CONCURRENCY}). Each one dispatches a "
             "`claude -p` session simultaneously via separate OS "
             "processes/threads — mind this device's real CPU/RAM limits before "
             "raising it further for an unattended run; pass 1 for strictly "
             "sequential dispatch.",
    )
    overnight_parser.add_argument(
        "--strategy", choices=[s.value for s in overnight.Strategy],
        default=overnight.DEFAULT_OVERNIGHT_STRATEGY.value,
        help=f"Repo selection order for this run (default "
             f"{overnight.DEFAULT_OVERNIGHT_STRATEGY.value}). random reshuffles the "
             "garden fresh every run. round-robin rotates the alphabetically-sorted "
             "garden from where the last run left off. issue-count sorts descending "
             "by each repo's live open-GitHub-issue count (one `gh` call per garden "
             "repo). parpt sorts descending by each repo's Parpt RICE score, which "
             "gardener generates itself (scoring up to --rescore-limit unscored/stale "
             "repos first, out of the same budget). issue-count/random/parpt resume "
             "by repo name rather than list "
             "position, since their ordering isn't stable across runs — this keeps "
             "the same every-repo-per-cycle guarantee round-robin has; see "
             "docs/OVERNIGHT.md.",
    )
    overnight_parser.add_argument(
        "--no-self-update", dest="self_update", action="store_false", default=True,
        help="Skip fast-forwarding gardener's own checkout to origin before this run "
             "(on by default — see docs/OVERNIGHT.md's 'Self-update' section)",
    )
    overnight_parser.add_argument(
        "--no-preflight", dest="preflight", action="store_false", default=True,
        help="Skip the one tiny Claude call made before the run to learn whether the "
             "subscription can be used right now (on by default — see docs/OVERNIGHT.md's "
             "'Usage limits' section)",
    )
    overnight_parser.add_argument(
        "--max-runs", dest="max_runs", type=positive_count, default=None,
        help="Stop starting new repos once this many have been dispatched this run "
             "(default: no cap; the time budget still applies)",
    )
    overnight_parser.add_argument(
        "--max-tokens", dest="max_tokens", type=positive_count, default=None,
        help="Stop starting new repos once every run recorded on this device since this "
             "overnight began dispatching has used this many tokens between them, including "
             "a manual tend running alongside it (input + output + cache writes; default: "
             "no cap). A batch already started finishes, so this can be overshot by one batch",
    )
    overnight_parser.add_argument("--garden-file", dest="garden_file", type=Path, default=None, help=argparse.SUPPRESS)
    overnight_parser.add_argument("--cursor-file", dest="cursor_file", type=Path, default=None, help=argparse.SUPPRESS)
    overnight_parser.add_argument("--state-db", type=Path, default=None, help=argparse.SUPPRESS)
    overnight_parser.add_argument(
        "--broken-first-limit", type=non_negative_count, default=broken.DEFAULT_BROKEN_FIRST_LIMIT,
        help=(f"With --strategy parpt, how many repos with red CI or a held release "
              f"go first tonight, ahead of RICE and the cycle (default "
              f"{broken.DEFAULT_BROKEN_FIRST_LIMIT}; 0 turns it off)"),
    )
    overnight_parser.add_argument(
        "--rescore-limit", type=non_negative_count, default=parpt.DEFAULT_RESCORE_LIMIT,
        help=f"With --strategy parpt: how many never-scored or stale repos to score "
             f"before ordering (default {parpt.DEFAULT_RESCORE_LIMIT}; 0 = order by the "
             f"scores already stored)",
    )
    overnight_parser.add_argument("--random-seed", type=int, default=None, help=argparse.SUPPRESS)
    overnight_parser.set_defaults(func=cmd_overnight, log_name="overnight")

    score_parser = sub.add_parser(
        "score",
        help="Score repos with Parpt (read-only dispatch) for `overnight --strategy parpt`",
    )
    score_parser.add_argument(
        "--repo", type=repo_arg, action="append",
        help="Score this repo (repeatable). Default: never-scored/stale garden repos",
    )
    score_parser.add_argument(
        "--all", action="store_true",
        help="Score every never-scored/stale garden repo, not just --limit of them",
    )
    score_parser.add_argument(
        "--limit", type=positive_count, default=parpt.DEFAULT_RESCORE_LIMIT,
        help=f"How many garden repos to score (default {parpt.DEFAULT_RESCORE_LIMIT})",
    )
    score_parser.add_argument(
        "--stale-days", type=stale_days_arg, default=parpt.DEFAULT_STALE_DAYS,
        help=f"Re-score a repo whose score is older than this (default {parpt.DEFAULT_STALE_DAYS})",
    )
    score_parser.add_argument(
        "--list", action="store_true",
        help="Print the stored scores, highest RICE first, instead of scoring",
    )
    score_parser.add_argument(
        "--json", action="store_true",
        help="With --list, print the garden's scores and last-tended times as JSON",
    )
    score_parser.add_argument("--model", default=None, help="Model for the scoring runs")
    score_parser.add_argument(
        "--timeout", type=positive_seconds, default=parpt.DEFAULT_SCORE_TIMEOUT_SECONDS,
        help=f"Per-repo scoring timeout in seconds (default {parpt.DEFAULT_SCORE_TIMEOUT_SECONDS})",
    )
    score_parser.add_argument("--garden-file", type=Path, default=None, help=argparse.SUPPRESS)
    score_parser.add_argument("--scores-file", type=Path, default=None, help=argparse.SUPPRESS)
    score_parser.set_defaults(func=cmd_score, log_name="score")

    ps_parser = sub.add_parser(
        "ps", help="List gardener's running dispatching sessions (align/tend/overnight/score/eval)"
    )
    ps_parser.add_argument(
        "-a", "--all", action="store_true",
        help="Also show sessions that have already finished",
    )
    ps_parser.add_argument(
        "-q", "--quiet", action="store_true",
        help="Print only session ids (pairs with `gardener stop $(gardener ps -q)`)",
    )
    ps_parser.add_argument("--state-dir", type=Path, default=None, help=argparse.SUPPRESS)
    ps_parser.set_defaults(func=cmd_ps)

    stop_parser = sub.add_parser(
        "stop",
        help="Gracefully stop a running session and everything it dispatched",
    )
    stop_parser.add_argument(
        "session", nargs="*",
        help="Session id (or a unique prefix of one), or the session's target repo. "
             "See `gardener ps`",
    )
    stop_parser.add_argument(
        "--all", action="store_true", help="Stop every running session",
    )
    stop_parser.add_argument(
        "-t", "--time", type=grace_seconds, default=sessions.DEFAULT_STOP_TIMEOUT_SECONDS,
        help="Seconds to wait after SIGTERM before escalating to SIGKILL "
             f"(default {sessions.DEFAULT_STOP_TIMEOUT_SECONDS:g})",
    )
    stop_parser.add_argument("--state-dir", type=Path, default=None, help=argparse.SUPPRESS)
    stop_parser.set_defaults(func=cmd_stop)

    kill_parser = sub.add_parser(
        "kill",
        help="Signal a running session immediately, with no grace period",
    )
    kill_parser.add_argument(
        "session", nargs="*",
        help="Session id (or a unique prefix of one), or the session's target repo. "
             "See `gardener ps`",
    )
    kill_parser.add_argument(
        "--all", action="store_true", help="Signal every running session",
    )
    kill_parser.add_argument(
        "-s", "--signal", type=signal_arg, default="KILL",
        help="Signal to send, by name or number (default KILL)",
    )
    kill_parser.add_argument("--state-dir", type=Path, default=None, help=argparse.SUPPRESS)
    kill_parser.set_defaults(func=cmd_kill)

    doctor_parser = sub.add_parser(
        "doctor",
        help="Check gardener's own local state for problems that would fail the next run",
    )
    doctor_parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Print every check, including the passing ones (default: problems only)",
    )
    doctor_parser.add_argument(
        "--offline", action="store_true",
        help="Skip every check that needs the network (repo renames, gh auth)",
    )
    doctor_parser.add_argument("--cache-dir", type=Path, default=None, help=argparse.SUPPRESS)
    doctor_parser.add_argument("--state-dir", type=Path, default=None, help=argparse.SUPPRESS)
    doctor_parser.add_argument("--garden-file", type=Path, default=None, help=argparse.SUPPRESS)
    doctor_parser.add_argument("--allowlist-path", type=Path, default=None, help=argparse.SUPPRESS)
    doctor_parser.set_defaults(func=cmd_doctor)

    status = sub.add_parser("status", help="Show local run history")
    status.add_argument("--repo", default=None, help="Filter to one owner/name repo")
    status.add_argument(
        "--limit", type=positive_count, default=20,
        help="How many most-recent runs to show (default 20)",
    )
    status.add_argument(
        "--all-devices", action="store_true",
        help="Read the hub's combined history instead of this device's (needs GARDENER_HUB_URL)",
    )
    status.add_argument("--state-db", type=Path, default=None, help=argparse.SUPPRESS)
    status.set_defaults(func=cmd_status)

    route_parser = sub.add_parser(
        "route",
        help="Explain which provider a run would be routed to (needs a routing file; "
             "see docs/HARNESSES.md)",
    )
    route_parser.add_argument("--repo", required=True, type=repo_arg, help="owner/name of the target repo")
    route_parser.add_argument(
        "--mode", default=Mode.REPORT.value, choices=[m.value for m in Mode],
        help="The dispatch mode to route (default: report)",
    )
    route_parser.add_argument(
        "--path", type=Path, default=None,
        help="Profile this checkout instead of gardener's cached clone of --repo",
    )
    route_parser.add_argument(
        "--no-health", action="store_true", help="Don't probe providers' health URLs",
    )
    route_parser.add_argument(
        "--no-ready", action="store_true",
        help="Don't check that each provider's binary/command exists on this machine",
    )
    route_parser.add_argument("--routing-file", type=Path, default=None, help=argparse.SUPPRESS)
    route_parser.set_defaults(func=cmd_route)

    eval_parser = sub.add_parser(
        "eval",
        help="Run a small graded capability eval against one routing provider and print the "
             "modes/max_tier its evidence supports (never edits routing.json; see docs/EVAL.md)",
    )
    eval_parser.add_argument("provider", help="A provider name from the routing file")
    eval_parser.add_argument(
        "--spend-quota", action="store_true",
        help="Required for a subscription or metered provider: the eval spends real quota or money",
    )
    eval_parser.add_argument(
        "--keep", type=Path, default=None, metavar="DIR",
        help="Leave each task's sandbox repo under DIR (must be empty or absent) for inspection",
    )
    eval_parser.add_argument(
        "--no-health", action="store_true", help="Don't probe the provider's health URL first",
    )
    eval_parser.add_argument("--routing-file", type=Path, default=None, help=argparse.SUPPRESS)
    eval_parser.set_defaults(func=cmd_eval, log_name="eval")

    hub_parser = sub.add_parser(
        "hub",
        help="Share run history across devices through a hub (optional; see docs/HUB.md)",
    )
    hub_sub = hub_parser.add_subparsers(dest="hub_command", required=True)
    hub_serve = hub_sub.add_parser(
        "serve",
        help="Run the hub: accept pushes from devices and serve the dashboard over them",
    )
    hub_serve.add_argument("--host", default="127.0.0.1",
                           help="Interface to bind (default 127.0.0.1; 0.0.0.0 in a container)")
    hub_serve.add_argument("--port", type=port_arg, default=dashboard.DEFAULT_PORT,
                           help=f"Port (default {dashboard.DEFAULT_PORT})")
    hub_serve.add_argument(
        "--data-dir", type=Path, default=None,
        help="Where the hub keeps its store (default: <state dir>/hub)",
    )
    hub_serve.set_defaults(func=cmd_hub_serve)
    hub_sync = hub_sub.add_parser(
        "sync", help="Push every run the hub hasn't acknowledged yet (the backfill)",
    )
    hub_sync.add_argument("--state-db", type=Path, default=None, help=argparse.SUPPRESS)
    hub_sync.set_defaults(func=cmd_hub_sync)
    hub_status = hub_sub.add_parser(
        "status", help="Show this device's hub settings and how many runs are queued",
    )
    hub_status.add_argument("--state-db", type=Path, default=None, help=argparse.SUPPRESS)
    hub_status.set_defaults(func=cmd_hub_status)
    hub_devices = hub_sub.add_parser(
        "devices", help="On the hub: each device's run count, newest run, and latest session",
    )
    hub_devices.add_argument("--data-dir", type=Path, default=None,
                             help="The hub's store directory (default: <state dir>/hub)")
    hub_devices.add_argument("--json", action="store_true", help="Print JSON, for scripts")
    hub_devices.set_defaults(func=cmd_hub_devices)
    hub_digest = hub_sub.add_parser(
        "digest", help="On the hub: a plain-text summary of recent runs across devices",
    )
    hub_digest.add_argument("--data-dir", type=Path, default=None,
                            help="The hub's store directory (default: <state dir>/hub)")
    hub_digest.add_argument("--hours", type=digest_hours, default=24,
                            help="How far back to summarize (default 24)")
    hub_digest.set_defaults(func=cmd_hub_digest)
    hub_city = hub_sub.add_parser(
        "city-still", help="On the hub: draw Fleet City headless to a PNG (private: it shows every repo)",
    )
    hub_city.add_argument("--data-dir", type=Path, default=None,
                          help="The hub's store directory (default: <state dir>/hub)")
    hub_city.add_argument("--out", type=Path, required=True, help="Where to write the PNG")
    hub_city.add_argument("--hours", type=city_hours, default=24,
                          help="Light the roofs of repos run in the last N hours (default 24)")
    hub_city.add_argument("--width", type=city_width, default=1280, metavar="PX",
                          help=f"Image width, 320-{CITY_MAX_PIXELS} (default 1280)")
    hub_city.add_argument("--height", type=city_height, default=720, metavar="PX",
                          help=f"Image height, 180-{CITY_MAX_PIXELS} (default 720)")
    hub_city.add_argument("--strata-lib", default=None,
                          help="libstrata-0.6.0-linux-x64.so (default: $GARDENER_STRATA_LIB)")
    hub_city.add_argument("--strata-python", default=None,
                          help="Directory holding Strata's Python binding (default: $GARDENER_STRATA_PYTHON)")
    hub_city.add_argument("--weather-sample", type=Path, default=None, metavar="JSON",
                          help="Draw weather from this sample (RFC 0032 shape) instead of reading trace "
                               "(which happens only when GARDENER_HUB_WEATHER is on)")
    hub_city.set_defaults(func=cmd_hub_city_still)
    hub_token = hub_sub.add_parser("token", help="Mint a device token and its hub-side digest")
    hub_token.add_argument("--device", required=True, type=device_name_arg,
                           help="The name the hub will show this device's runs under")
    hub_token.set_defaults(func=cmd_hub_token)

    tail_transcript = sub.add_parser(
        "tail-transcript",
        help="Pretty-print a Claude Code session transcript (tool calls, text, tool results)",
    )
    tail_transcript.add_argument(
        "path", type=Path,
        help="Path to the transcript .jsonl file (see the 'gardener: session transcript: "
             "...' line an align/tend/overnight dispatch prints to stderr)",
    )
    tail_transcript.add_argument(
        "-f", "--follow", action="store_true",
        help="Keep reading as the file grows, like `tail -f`, instead of exiting at EOF",
    )
    tail_transcript.set_defaults(func=cmd_tail_transcript)

    dashboard_parser = sub.add_parser(
        "dashboard",
        help="Serve a local read-only web UI over run history + the active tend/overnight log",
    )
    dashboard_parser.add_argument(
        "--port", type=port_arg, default=dashboard.DEFAULT_PORT,
        help=f"Port to bind on 127.0.0.1 (default {dashboard.DEFAULT_PORT}; picks a free "
             "port instead if this one is already in use)",
    )
    dashboard_parser.add_argument("--state-dir", type=Path, default=None, help=argparse.SUPPRESS)
    dashboard_parser.set_defaults(func=cmd_dashboard)

    update_parser = sub.add_parser(
        "update",
        help="Fast-forward gardener's own checkout to origin (see docs/USAGE.md)",
    )
    update_parser.add_argument(
        "--check", action="store_true",
        help="Fetch and report whether an update is available without applying it",
    )
    update_parser.set_defaults(func=cmd_update)

    return parser


def _session_target(args: argparse.Namespace) -> str:
    """What a session is pointed at, for `gardener ps`' TARGET column: the
    `--repo` an `align`/`tend` was given, or `garden` for an `overnight`
    run, whose target is the whole opt-in list rather than one repo. A
    `score --repo` is repeatable, so its list is joined, and an `eval` is
    pointed at a provider, shown as `eval:<provider>`."""
    if getattr(args, "command", None) == "eval":
        return f"eval:{args.provider}"
    repo = getattr(args, "repo", None)
    if isinstance(repo, list):
        repo = ",".join(repo)
    return repo or "garden"


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # One `startup` usage event per invocation, off the main thread, after
    # the arguments have parsed so a usage error or `--help` does not count
    # as a run. Stopped on every exit path: the sender is a daemon thread,
    # and a short run (`status`, `ps`) would otherwise end the process with
    # the event still in flight. See `usage.py` for what is sent and how it
    # is switched off; nothing in it can raise or write to stdout.
    trace = usage.start()
    try:
        return _dispatch(args)
    finally:
        usage.stop(trace)


def _dispatch(args: argparse.Namespace) -> int:
    log_name = getattr(args, "log_name", None)
    # `score --list` only reads stored scores (the fleet dashboard polls
    # it), so it isn't a session worth logging or listing.
    if log_name is None or (log_name == "score" and args.list):
        return args.func(args)
    # Wrapping here rather than inside each command function means every
    # line a dispatching run prints is captured, including the ones printed
    # before/after the command's own body (argparse errors have already
    # exited by this point, so nothing is lost by starting the log here).
    # `log_name` marks exactly the dispatching subcommands, which are also
    # exactly the ones worth listing and stopping — so the session registry
    # is registered here too, inside the log so it can record the log's
    # path for `gardener ps` to read progress back out of.
    with run_log.tee_stderr(log_name) as path:
        if path is not None:
            print(f"gardener: run log: {path}", file=sys.stderr)
        with sessions.register(log_name, _session_target(args), log_path=path) as session:
            if session is not None:
                print(
                    f"gardener: session {session.short_id} (stop it with "
                    f"`gardener stop {session.short_id}`)",
                    file=sys.stderr,
                )
            with heartbeat.running(session), agent_signal_guard():
                return args.func(args)
