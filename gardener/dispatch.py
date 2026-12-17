"""Subprocess wrapper around the agent gardener dispatches — Claude Code's
`claude` CLI by default, or an operator-configured command (see "Agent
harnesses" below). Safety constraints live here, built into how each mode's
invocation is constructed, not applied afterward as a check on the result.

## Agent harnesses

Every caller in `cli.py` dispatches through `run_agent`, which picks a
harness from `GARDENER_HARNESS` (env first, then `notify.env`):

- `claude-code` (the default, and the only harness before this existed):
  `run_claude`, unchanged. Everything below this section describes it.
  A `HarnessConfig.endpoint` (routing's `anthropic-endpoint` provider kind,
  `endpoint.py`) points the same Claude Code at an Anthropic-compatible
  endpoint through the child's environment only: same argv, same tool
  scoping, and no run without the endpoint's key, so the subscription
  login is never used in its place.
- `command`: `run_command_harness` runs `GARDENER_HARNESS_COMMAND` (split with
  `shlex`, never a shell) in the target clone, with the prompt on stdin and
  the mode's `ModeSpec` as JSON in `GARDENER_HARNESS_SPEC`. This is how a
  local-model runtime such as Orket plugs in, through a small wrapper —
  see docs/HARNESSES.md for the full contract.

The safety model below is Claude Code's own tool scoping, which gardener
can only *enforce* on an argv it builds for `claude`. On the `command`
harness it can only *hand over* the same spec, so the posture changes:

- `bypassPermissions` stays unreachable: `_check_permission_mode` runs for
  both harnesses before anything is dispatched.
- Report mode is allowed, and checked after the fact instead of
  structurally: HEAD and `git status --porcelain` of the target clone are
  compared before and after, and a run that changed either is a failed run.
- Every other mode (`--implement`, `--file-issue`, `tend`, `overnight`,
  create-dev-loop) is refused unless the operator lists it in
  `GARDENER_HARNESS_ALLOW_UNSCOPED` (or sets it to `1` for all of them),
  stating that the configured command enforces the spec itself. The merge allow-list still decides whether
  `Bash(gh pr merge *)` is in that spec (`merge_allowed` in the JSON), but
  only the command can make it binding.

## Provider routing (optional)

When a routing file exists (`gardener/routing/`, docs/rfcs/provider-routing.md,
docs/HARNESSES.md's "Provider routing") and the caller names the repo,
`run_agent` profiles the clone, routes the run to an ordered list of
providers and escalates down it (`_run_routed`). The routing package is
ports and adapters; this module backs its two safety-relevant ports
(`Readiness` and `AgentRunner`): `routing/adapters/dispatch_*.py` only call
`check_harness_ready` and `run_agent`. Each provider's kind only turns it
into a `HarnessConfig`, so every attempt goes back through `run_agent`
unrouted:
the same `run_claude`/`run_command_harness` paths, the same
`_check_permission_mode`, and the `command` harness's unscoped opt-in comes
from the operator's GARDENER_HARNESS_ALLOW_UNSCOPED only, never from the
routing file. No routing file, or no repo, is exactly the single-harness
path above. A run no provider may take is refused: a failed
`DispatchResult` whose `failure_reason` explains why, never a fallback.

## Sync vs. background dispatch

Another local dashboard's server dispatches with
`claude --bg` because it's answering an HTTP request that can't hang open —
the browser gets a pid back immediately and polls `claude agents`/session
transcripts for progress.

gardener is invoked from a terminal or cron and *can* block until Claude
finishes. So it uses `claude -p/--print` (headless "run once, print, exit"
mode) instead: one subprocess call, full stdout captured synchronously,
nothing to poll, nothing left running after the CLI command returns. This
is also what makes `gardener align`'s output pipeable and its exit code
meaningful in a script/cron context, which `--bg` (fire-and-forget,
returns instantly) can't give you.

`--output-format json` is used rather than the default text stream: it
returns one structured object with the final answer (`result`), cost,
duration, session id, and — critically for the safety story below —
`permission_denials`, so gardener can log not just what Claude said but
whether it ever *tried* something out of scope and was blocked.

## The permission model (this is the part that actually matters)

Every mode is built from three independent layers, confirmed by hand
against a real `claude -p` invocation before being relied on here (see
gardener's own commit history / README for the transcript):

1. **`--tools`** is a hard allow-list of which *tool types* exist in the
   session at all. It does not accept scoped patterns like `Bash(git *)`
   — a name that isn't an exact built-in tool name is silently dropped.
   Confirmed directly: a report-mode session given `--tools Read,Grep,Glob`
   has no Write/Edit/Bash tool object to call, at all — not "denied", not
   available. This is gardener's real ceiling for report mode: Claude
   physically cannot mutate anything because there is no tool that would
   let it.

2. **`--permission-mode default`** is what implement/file-issue mode use
   for the same reason plain `claude` does interactively: every tool call
   needs approval. There is no human at the other end of a headless `-p`
   run to grant that approval — confirmed directly: a `Bash` call outside
   an `--allowedTools` pattern comes back in `permission_denials` and does
   NOT execute, no hang, no silent pass-through. `acceptEdits` was tried
   and rejected for this: it auto-approved a Bash call that was
   deliberately left out of `--allowedTools`, which defeats the scoping
   below entirely.

3. **`--allowedTools`** pre-approves specific, narrow patterns (e.g.
   `Bash(git *)`, `Bash(gh pr create *)`) so *only* those specific commands run
   without a human — everything else still needs one, and since there
   isn't one, everything else is auto-denied. This is what lets implement
   mode use git/gh at all without opening the door to arbitrary shell
   commands.

`bypassPermissions` (or any equivalent "skip all checks" mode) is never
constructed here, for any mode, under any flag combination — enforced by
`_build_invocation` raising if it's ever reached, not just by omission.
This mirrors the same dashboard's posture, which hard-rejects it
server-side rather than merely defaulting away from it.

`--strict-mcp-config` (with no `--mcp-config` given) is passed for every
mode so a dispatched run never inherits whatever MCP servers happen to be
configured for the invoking user (Gmail/Drive/Calendar connectors, etc.) —
gardener's job is reading/writing one git repo, not anything reachable via
the operator's personal integrations.

## `tend` mode and the headless "ask the user" problem

`gardener tend` dispatches a target repo's own `<slug>-dev-loop` skill (or,
if none exists yet, `create-dev-loop` first to generate one — see
`dev_loop.py`) instead of the read-mostly alignment prompt `align` uses.
Every `*-dev-loop` skill observed on this machine is written to *stop and
ask the user* via the `AskUserQuestion` tool before merging or taking a
destructive action. Dispatched headlessly with nobody there to answer, that
must not hang. The following was confirmed by hand (2026-07-18, Claude Code
CLI 2.1.214) against real `claude -p` invocations before being relied on:

1. **`AskUserQuestion` is not present at all in a headless `-p` session,
   by default, regardless of `--tools`.** A session run with `--tools
   default` (every built-in tool) was asked to list every tool name — direct
   and deferred-but-visible — available to it; `AskUserQuestion` appeared in
   neither list. `--tools Read,AskUserQuestion` was also tried explicitly;
   the resulting session reported only `Read` as available and did not
   error on the unrecognized name (consistent with the existing `--tools`
   finding above: an unrecognized name is silently dropped, not rejected).
   So the tool is structurally absent from `-p` mode before gardener does
   anything — there is no `--tools` list to author that would newly expose
   it.
2. **Without it, a session told to "stop and ask before merging" does not
   hang, and does not fabricate an answer.** A run given `--tools Read,Bash`
   / `--allowedTools Bash(echo *)` and instructed (mirroring a real
   dev-loop's Phase 8 language) to get human confirmation via
   `AskUserQuestion` before merging returned in 22s, `is_error: false`,
   explaining plainly that it had no such tool, that it would not fabricate
   a substitute, and that it would not merge. This is a favorable default,
   but `tend`'s prompt (see `dev_loop.py`'s `HEADLESS_SAFETY_PREAMBLE`) still
   states the fallback explicitly rather than relying on the model to
   improvise it every time: leave whatever's safely completed (an open PR)
   in place, and end the final answer with one line starting
   `DECISION NEEDED:` naming what's needed and by whom. Re-run with that
   preamble: same non-hang behavior, 6.9s, zero permission denials, ending
   in exactly a `DECISION NEEDED:` line.
3. **`Write` is not sandboxed to `cwd`/`--add-dir`.** A session given only
   `--tools Write --allowedTools Write` successfully wrote a file well
   outside its `cwd` and outside any `--add-dir`, with zero permission
   prompts or denials. This means `--add-dir` is not a filesystem
   boundary — it does not need to be (and isn't relied on to be) passed for
   `create-dev-loop`'s dispatch to be able to reach `~/local-skills/` and
   `~/.claude/commands/`, but it also means the *only* real boundary on
   Write/Edit in any mode that grants them is the instructional layer plus
   which directories the prompt tells Claude to touch — the same trust
   level `align --implement`'s Write/Edit already operate under.
4. **A broad `Bash(gh pr *)` allow-pattern structurally permits `gh pr
   merge`.** Tested directly: with `--allowedTools "Bash(gh pr *)"`, `gh pr
   merge 999999 --squash` actually executed (and failed only because that
   PR number doesn't exist, not because it was denied — zero
   `permission_denials`). So no mode grants a bare `Bash(gh pr *)`. `tend`'s
   Bash allow-list enumerates specific `gh pr <verb> *` patterns
   (create/edit/view/list/diff/checks/comment/close), so `Bash(gh pr merge
   *)` can be added or withheld independently (see "Merge allow-list"
   below). `align --implement` did grant `Bash(gh pr *)` until 0.4.6,
   leaving "Do not merge the PR" to its prompt alone; it now enumerates
   `IMPLEMENT_PR_TOOLS` (create/edit/view/list/diff/checks). Confirmed live
   on 2026-10-11: with that list, `gh pr merge` came back as a permission
   denial and did not run.
5. **`Agent` and `ScheduleWakeup` are present by default and were excluded
   the same way `AskUserQuestion` already is absent.** A dev-loop skill's
   review phase normally fans out a review subagent (`Agent`) and its
   wait-for-review phase polls via `ScheduleWakeup`. Neither has a
   synchronous, single-headless-session equivalent, and both are avenues
   for a dispatched run to sit doing nothing productive for a long time
   inside gardener's timeout window. Confirmed directly: a session given
   `--tools Read,Grep,Glob,Edit,Write,Bash,Skill` (tend mode's actual list)
   reported exactly that set back when asked to list its tools — no Agent,
   no ScheduleWakeup, no ToolSearch, no ReportFindings, no AskUserQuestion.
   `tend`'s prompt preamble additionally instructs the dispatched run to
   perform any review step inline itself and skip any "wait for review"
   loop rather than discovering the tools are missing partway through a
   cycle.
6. **The dev-loop template's own "Phase N — Next cycle: return to Phase 1"
   instruction is a real, distinct hang/cost risk from the ones above** —
   taken literally in a single agentic session it would repeat the entire
   cycle until the timeout fired, not just decline to ask a question. This
   was not exercised to actual failure (that would mean deliberately
   burning a full timeout window to observe it) — instead it's mitigated
   the same way the AskUserQuestion problem is: an explicit instruction
   (`HEADLESS_SAFETY_PREAMBLE`) to perform exactly one pass through the
   phases and stop at the "next cycle" phase instead of looping, backed by
   `TEND_DEFAULT_TIMEOUT_SECONDS` as a hard backstop either way.
7. **`Skill` needs a per-skill-name `--allowedTools` entry, the same way
   `Bash` needs a per-command pattern.** Discovered live during the first
   real end-to-end `tend` dispatch (a low-stakes personal repo,
   2026-07-18): the run tried `Skill: code-review` (exactly what the
   preamble tells it to prefer for its inline review step) and was denied
   — a bare `"Skill"` in `--tools` was not enough on its own.
   `TEND_BASE_ALLOWED_TOOLS` includes `"Skill(code-review)"` specifically
   (confirmed permitted in isolation afterward); no other skill name is
   pre-approved, so any other `Skill` invocation still requires the same
   denied-not-hung behavior as everything else out of scope.
8. **Unlike `Write` (point 3 above), `Read` and `Bash` ARE sandboxed to
   `cwd`/`--add-dir` — and a missing `--add-dir` on a mode that needs one is
   a real dead end, not a graceful degradation.** Discovered live from two
   real transcripts of the same `gardener overnight` run
   (another private repo and `dmccoystephenson/gardener`,
   both dispatching `create-dev-loop`, 2026-07-18): `create-dev-loop`'s
   dispatch had `--tools` and `--allowedTools` for `Write`/`Bash(mkdir *)`/
   `Bash(ln *)`/`Bash(ls *)` (see `MODE_SPECS[Mode.CREATE_DEV_LOOP]` below)
   but `cli.py`'s `cmd_tend` never passed it any `add_dirs` for
   `~/local-skills/` or `~/.claude/commands/` (unlike `align`'s
   `add_dirs=[conv.path]`). That other repo's run succeeded anyway because
   no skill file existed yet, so `Write` (sandbox-exempt per point 3)
   created it fresh, and one `Bash(ln -sf ...)` call happened to be the
   only other filesystem touch needed. The gardener run hit a genuinely
   different
   repo state — a stale, partially-completed skill file already sitting at
   `~/local-skills/gardener-dev-loop/gardener-dev-loop.md` from an earlier
   failed attempt — and `Write` correctly refused to blindly overwrite a
   file it hadn't read first (a real, separate Claude Code safety feature).
   The session then tried `Read` on that file: denied, sandboxed outside
   `cwd`/`--add-dir` despite `Read` being in `--tools`. It then tried
   `Bash` workarounds (`cat`, `mkdir`, `echo >`, none of which are
   `Write`-tool calls even though some are pre-approved patterns like
   `Bash(mkdir *)`): all denied the same way. With no way to even read
   what was in its way, the session gave up with no usable skill produced.
   Confirmed directly afterward, isolated from any real repo (throwaway
   scratch directories, `git log` for the exact probe invocation): the
   same `MODE_SPECS[Mode.CREATE_DEV_LOOP]` tool/`--allowedTools` list,
   unchanged, but WITH `--add-dir` for both scratch directories, let a
   session `Read` a pre-existing file, `Bash(mkdir *)` a new directory,
   `Write` a fresh file, `Write`-overwrite the pre-existing file (having
   read it first), `Bash(ln -sf ...)` a symlink, and `Bash(ls -la ...)`
   the directory — all six steps `ok`, zero `permission_denials`. So
   `--add-dir` alone (no `MODE_SPECS`/`--allowedTools` change) was the
   complete fix: `cmd_tend`'s `create-dev-loop` dispatch now passes
   `add_dirs=[dev_loop.LOCAL_SKILLS_DIR, dev_loop.COMMANDS_DIR]`, the same
   pattern `align` already used for its own cache directory. The practical
   rule going forward: any mode whose `Write`/`Edit` legitimately reaches
   outside `cwd` still needs `Read`/`Bash` to reach the same directories
   via `--add-dir` for that mode to have any recovery path when a prior
   attempt leaves partial state behind — `Write`'s sandbox exemption alone
   is not enough to make a directory usable end to end.
9. **`gh pr review` and `gh api` are deliberately absent from `tend`'s
   allow-list, and the preamble names `gh pr comment` as the review-posting
   path because of it.** Every `<slug>-dev-loop` skill documents its
   self-review step as `gh api repos/<owner>/<repo>/pulls/<n>/reviews
   --method POST` (falling back to `gh pr review --comment`), and neither
   matches any pattern in `TEND_BASE_ALLOWED_TOOLS`. Observed live during a
   `tend` dispatch of gardener's own repo (the run that opened #39, see
   issue #40): `gh api .../pulls/39/reviews --method POST` denied, then
   `gh pr review 39 --comment --body-file ...` denied, then `gh pr comment
   39 --body-file ...` succeeded — the review did get posted, but only
   after two wasted turns, and flattened to a plain comment. Re-confirmed
   the same way on the dispatch that produced this note.
   Both stay absent on purpose, and neither should be added as the
   "obvious fix" later:
   - `Bash(gh pr review *)` also spells `gh pr review --approve`, which
     would let a dispatched session approve its own PR and thereby satisfy
     a branch-protection approval requirement — precisely the human gate
     this safety model exists to preserve. Same class of hazard as the bare
     `Bash(gh pr *)` in point 4, for a different verb.
   - `Bash(gh api *)` is a wildcard over the entire GitHub API (merges,
     settings, collaborators). `--method POST` appearing in an allow-list
     pattern is not a reliable scoping mechanism — `MODE_SPECS[Mode.CREATE_DEV_LOOP]`
     grants `Bash(gh api user *)` and nothing broader for exactly this
     reason.
   The cost of the omission is a degraded review (no anchored inline
   comments, not a real Review object), which is paid in the prompt
   instead: `build_tend_prompt`'s per-dispatch block tells the run up front
   to post its review via `gh pr comment` with inline findings folded in as
   `path:line` notes, so the working path is the documented one rather than
   something each run rediscovers after two denials. That instruction is
   deliberately NOT in the shared `HEADLESS_SAFETY_PREAMBLE`:
   `MODE_SPECS[Mode.CREATE_DEV_LOOP]` does not grant `Bash(gh pr comment *)`,
   so a preamble naming it would hand a create-dev-loop run the same
   denied-command problem this point exists to remove from `tend`.

## Merge allow-list (`tend --allow-merge`)

`Bash(gh pr merge *)` is added to `tend` mode's `--allowedTools` if and only
if BOTH: (a) `--allow-merge` was passed on the `gardener tend` CLI
invocation, AND (b) the target repo is present in gardener's local merge
allow-list (`gardener/merge_allowlist.py`, managed via
`gardener allowlist add/remove/list`). This is built by `tend_mode_spec()`
below rather than a static `MODE_SPECS` entry, since it's the one mode whose
`allowedTools` legitimately varies per invocation — everything else about
the safety posture (tool list, permission mode, the non-merge Bash
patterns) is fixed. When either condition is false, the merge pattern is
simply never added to the argv gardener builds — `claude` never sees it as
a candidate to approve, the same structural-absence mechanism as every
other excluded tool in this file, not an instruction asking the model to
refrain.

Leaving it out of `--allowedTools` is not the whole story, though: the
operator's own permission allow rules (`~/.claude/settings.json`) are
merged into a headless session's pre-approved set as well. Confirmed by
hand (Claude Code 2.1.337, a localhost stand-in for the API that answered
with one `Bash` tool call): with a user-level allow rule for a `touch`
pattern and `--allowedTools "Bash(git *)"`, the `touch` ran with zero
`permission_denials`; the same run with `--setting-sources project,local`,
or with no such user rule, was denied. An operator who allows
`Bash(gh pr merge *)` for their own interactive work would therefore
pre-approve merges in every dispatched run, allow-list or not. So every
spec that has `Bash` but not `MERGE_ALLOWED_TOOL` is also given
`--disallowedTools "Bash(gh pr merge *)"` (`_build_invocation`): a deny
rule beats any allow rule (confirmed the same way: the user-allowed
`touch` was denied once it was also in `--disallowedTools`). The lean
profile below drops user settings entirely, so with it on no user allow
rule reaches any run; the deny rule stays as defence in depth, and for
`GARDENER_CLAUDE_LEAN=0`.

## Lean opening request (`GARDENER_CLAUDE_LEAN`, on by default)

Every turn of a dispatched run resends its whole opening context, so what
Claude Code loads before the prompt is paid for on every turn. By default,
`_lean_args` trims what a gardener run never needs. Measured against a
localhost stand-in for the Messages API (recording request bodies, with
`ANTHROPIC_BASE_URL` pointed at it), Claude Code 2.1.337:

- `--setting-sources project,local` (every mode) stops loading the
  operator's user settings: their CLAUDE.md, user-level hooks and
  permission rules (allow and deny), `model` and `env`, and their
  skills/commands. The target clone's own CLAUDE.md and
  `.claude/settings.json` still load. Login is unaffected: credentials are
  not a setting source (confirmed: an OAuth bearer token was still sent).
- `--disable-slash-commands` (every mode without the `Skill` tool, so all
  but `tend`) — no skill or command can be expanded, so a prompt that
  happens to start with `/` can't pull a command in. It also removes the
  `Skill` tool and the built-in skills with it (measured: `tend`'s request
  lost `Skill` and its `code-review` listing), so `tend` doesn't get it:
  with user settings dropped its listing holds only Claude Code's
  built-in skills and the clone's own, and `Skill(code-review)` is still
  the only one pre-approved.
- `tend` and `create-dev-loop` (`COMMAND_MODES`) name a
  `/<slug>-dev-loop`/`/create-dev-loop` command on a line of their prompt.
  Claude Code never expanded that line (it only expands a prompt that
  starts with `/`; measured: the command text was absent from the
  request), and runs loaded it through the `Skill` tool instead, which
  needs user commands loaded. So `_build_invocation` resolves the command
  itself and inlines its text (`dev_loop.inline_command`), and a command
  that can't be found is a DispatchError rather than a run without
  instructions.
- `--settings` with `autoMemoryEnabled: false` (every mode) drops the
  auto-memory instructions from the system prompt (~2,100 chars), and
  `claudeMdExcludes` naming every CLAUDE.md above the clone plus the user
  one (every mode) — Claude Code walks up from the working directory, so a
  clone under `$HOME` otherwise loads `~/.claude/CLAUDE.md` as if it were
  the project's.
- `skillListingMaxDescChars: 1` (every mode) cuts the skill listing to
  names only (`- code-review: …`); for `tend`, whose session has the
  `Skill` tool, that listing was ~11,700 of its ~20,500-char system
  message before user settings were dropped too. The only skill a run may
  call is `Skill(code-review)`, which `tend`'s preamble names.
- MCP: `--strict-mcp-config` was already passed for every mode; adding an
  explicit empty `--mcp-config` measured byte-identical, so it is not
  added.
- `--bare` is not used: it never reads OAuth credentials, so a
  subscription login would stop working.

`GARDENER_CLAUDE_LEAN=0` restores the exact argv from before this existed.
docs/HARNESSES.md has the measured sizes.

## Live transcript visibility

`run_claude` below still dispatches via one blocking call, exactly as
described above — that mechanism (timeout, kill-on-timeout,
`--output-format json` capture/parsing) is untouched, except that since
0.4.1 the call is `_run_in_process_group`, so kill-on-timeout reaches the
processes `claude` started too (gardener#187). The one addition is a
background daemon thread, started right before that blocking call, which
polls briefly for the session's own live JSONL transcript file (which
Claude Code writes for every `-p` session regardless) and prints its path
to stderr as soon as it shows up — often several minutes before the
dispatch itself completes. See `transcript.py`'s module docstring for the
empirically-confirmed transcript-path encoding rule and the full design;
this is a visibility nicety layered on top of the dispatch, not a change to
the dispatch mechanism itself, and a failure or timeout inside it can never
affect (or even be noticed by) the real dispatch.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Optional

from gardener.endpoint import AnthropicEndpoint
from gardener.transcript import start_transcript_watcher

CLAUDE_BIN = "claude"

# Every permission mode `claude --help` currently lists, MINUS
# bypassPermissions. This is the same floor that dashboard enforces
# (see its own CLAUDE_PERMISSION_MODES) — kept as an explicit allow-list
# here too, rather than "just don't pass bypassPermissions", so a future
# edit that threads a mode through from a new flag can't accidentally widen
# this without also editing the set that makes it valid.
ALLOWED_PERMISSION_MODES = {"plan", "default", "acceptEdits", "auto", "dontAsk", "manual"}
FORBIDDEN_PERMISSION_MODE = "bypassPermissions"

DEFAULT_TIMEOUT_SECONDS = 1800  # 30 min — reading + analyzing a real repo can be slow.

# 45 min. align's 30-minute default was calibrated for a read-mostly gap
# pass. tend runs a full triage -> implement -> test -> PR -> docs-check ->
# self-audit cycle in ONE session with no subagent fan-out and no
# wait-for-review loop (both structurally excluded, see module docstring),
# so it needs more room than align for install/build/test steps align never
# has to do — but it still must fail fast enough that one stuck repo can't
# consume an entire overnight multi-repo batch. 45 min is roughly 1.5x
# align's ceiling: generous for one cycle on a modest repo, while still
# giving an operator dispatching N repos sequentially overnight a
# predictable per-repo ceiling (N * 45 min) to plan a batch size around.
TEND_DEFAULT_TIMEOUT_SECONDS = 2700

# 15 min, not exposed as a separate CLI flag — this is an internal step of
# `gardener tend` (generating a missing dev-loop skill before the real tend
# dispatch), not something an operator dispatches directly. It only has to
# cover repo exploration + writing one skill file, which is lighter than
# either align's gap analysis or a full tend cycle.
CREATE_DEV_LOOP_TIMEOUT_SECONDS = 900

# Substrings that identify a failed dispatch as an *auth* failure — the
# `claude` CLI could not authenticate at all, so the run never started and
# nothing about the target repo caused it. Matched case-insensitively
# against both the parsed `result` text and stderr, since which of the two
# carries the message depends on whether claude got far enough to emit its
# JSON envelope (the 2026-07-24 occurrence below produced JSON with
# `is_error` set and this text in `result`, cost 0.0).
#
# Grounded in a real, observed failure, not invented defensively: on
# 2026-07-24 19:14-19:15, twelve of the fifteen repos in an `overnight`
# batch failed in under 60 seconds total, every one of them with exit code
# 1, cost $0.00, a 2.2-5.5s duration, and the exact string
# "Failed to authenticate: OAuth session expired and could not be
# refreshed". Auth recovered on its own by 19:36 and the remaining repos
# tended normally. Keep these patterns broad (substring, not anchored) —
# the CLI's exact wording is not a stable contract, and a missed match
# costs a whole overnight batch while a false positive costs one retry.
AUTH_FAILURE_MARKERS = (
    "failed to authenticate",
    "oauth session expired",
    "please run /login",
    "invalid api key",
    "authentication_error",
)

# Bounded retry for an auth failure inside a single dispatch. Deliberately
# modest: this covers a brief token-refresh blip, NOT a long outage. The
# real protection against a long one is `cmd_overnight` aborting the batch
# without advancing its resume cursor, so the next invocation picks up at
# the repo that failed rather than 12 repos past it — retrying here for the
# full ~20 minutes the 2026-07-24 outage actually lasted would just burn the
# night's budget sitting in a sleep loop.
AUTH_RETRY_BACKOFF_SECONDS = (30, 120, 300)

# The subscription's usage/session window being exhausted. Distinct from an
# auth failure despite failing the same way (fast, free, every repo alike):
# credentials are *valid*, there is simply no quota until a wall-clock reset.
#
# Grounded in real recorded runs, not invented: `gardener status` history
# holds 35 failures carrying "You've hit your session limit · resets 12am
# (UTC)" — 20 of them on 2026-07-25 22:34-22:38, which burned 20 of the
# garden's 32 repos in four minutes, and 15 more on 2026-07-20. Because
# nothing classified them, the resume cursor advanced past every one and
# that cycle's tending was silently lost.
USAGE_LIMIT_MARKERS = (
    "session limit",
    "usage limit",
    "rate limit reached",
    # Sibling wordings of the same window running out ("You've hit your
    # weekly limit · resets …", "5-hour limit reached ∙ resets 3pm"). Only
    # ever matched against a run that already failed.
    "weekly limit",
    "hour limit",
    "limit reached",
)

# The subscription itself can't be used: billing past due, or the
# organisation no longer allowed on it. Fails exactly like the two classes
# above (in under two seconds, for every repo alike) but no wait fixes it —
# only the operator can.
#
# Grounded in a real night: on 2026-11-18 every one of the garden's 231
# tends failed with "Claude Code can't use your Claude subscription,
# usually because a payment is past due · Pay or renew at
# https://claude.ai/settings/billing …" (the transcript's error code was
# `oauth_org_not_allowed`). Nothing classified it, so the batch never
# aborted and each repo sent its own FAILED alert: 162 reached Discord and
# 70 more were refused with HTTP 429.
SUBSCRIPTION_UNAVAILABLE_MARKERS = (
    "can't use your claude subscription",
    "can\u2019t use your claude subscription",
    "payment is past due",
    "oauth_org_not_allowed",
)

# GitHub/network unreachability. This class is different in kind from the
# two above: it strikes in `cli.py`'s clone/default-branch step, *before*
# `claude` is ever invoked, so it never produces a DispatchResult at all and
# is classified from the raised error's text instead (see
# `_dispatch_one_for_overnight`). Also grounded in recorded history: 17
# failures across 2026-07-21 and 2026-07-25 with "error connecting to
# api.github.com" or a GraphQL "unexpected EOF", plus 2 more on 2026-08-04
# carrying Go's http2 transport wording instead (`Post
# "https://api.github.com/graphql": http2: client conn could not be
# established`) — same outage class, same second, different string, and
# nothing matched it.
#
# Note what is deliberately *not* a marker: "could not determine default
# branch", the `cli.py` wrapper all 24 recorded failures of this class share.
# It reads like the obvious thing to match and is the wrong thing to match —
# `_default_branch_name` raises it for a deleted, renamed, or
# permission-denied repo too, which is a permanent per-repo fact rather than
# a device-wide one. Matching the wrapper would abort a whole batch, and
# leave the resume cursor parked, on a repo that will fail identically
# forever. Match the transport error `gh` appends to it instead.
NETWORK_FAILURE_MARKERS = (
    "error connecting to api.github.com",
    "check your internet connection",
    "unexpected eof",
    "could not resolve host",
    "connection refused",
    # Broad on purpose, per this module's "no wording here is a stable
    # contract" rule: covers the observed "http2: client conn could not be
    # established" and its siblings ("...is closed", "...has been closed").
    "http2: client conn",
)

# sysexits.h EX_TEMPFAIL. `claude` itself never exits with it, but a wrapper
# set as GARDENER_CLAUDE_BIN that points Claude Code at another model provider
# can: "the provider is paused or unreachable, try later". That says nothing
# about the repo and fails every remaining repo alike, so a run that exits 75
# without a JSON envelope is `blocked` and stops an overnight batch with its
# resume cursor withheld, instead of burning through the garden in seconds.
EX_TEMPFAIL = 75


def looks_like_auth_failure(result_text: str, stderr: str) -> bool:
    """Whether a *failed* dispatch failed for auth reasons. Callers must
    only consult this for a run that already failed — a successful run's
    output could legitimately quote one of these strings (a repo whose code
    or docs mention `invalid api key`, say) and must never be reclassified
    as an auth failure because of it."""
    return _matches(AUTH_FAILURE_MARKERS, result_text, stderr)


def looks_like_usage_limit(result_text: str, stderr: str) -> bool:
    """Whether a *failed* dispatch failed because the usage/session window
    is exhausted. Same "only consult this for an already-failed run" rule as
    `looks_like_auth_failure` — a repo that merely *discusses* rate limiting
    must never be reclassified because its summary said so."""
    return _matches(USAGE_LIMIT_MARKERS, result_text, stderr)


def looks_like_subscription_unavailable(result_text: str, stderr: str) -> bool:
    """Whether a *failed* dispatch failed because the Claude subscription
    can't be used at all (billing). Same already-failed precondition."""
    return _matches(SUBSCRIPTION_UNAVAILABLE_MARKERS, result_text, stderr)


def looks_like_network_failure(result_text: str, stderr: str) -> bool:
    """Whether a failure was GitHub/network unreachability. Same
    already-failed precondition as the two above."""
    return _matches(NETWORK_FAILURE_MARKERS, result_text, stderr)


def is_device_global_failure(result_text: str, stderr: str = "") -> bool:
    """Whether a failure says something about *this device* rather than
    about the repo being tended — i.e. every remaining repo in the batch is
    about to fail the same way, in seconds, for free.

    This is the single predicate `cmd_overnight` aborts a batch on. It
    deliberately unifies four classes that present differently but demand
    the identical response (stop, and do not advance the resume cursor past
    the repos that never got a real attempt): broken credentials, an
    exhausted usage window, a subscription that can't be used, and an
    unreachable GitHub.

    Keep the underlying marker tuples broad (substring, not anchored): none
    of these wordings is a stable contract, and a missed match costs a whole
    overnight cycle while a false positive costs one deferred repo.
    """
    return (
        looks_like_auth_failure(result_text, stderr)
        or looks_like_usage_limit(result_text, stderr)
        or looks_like_subscription_unavailable(result_text, stderr)
        or looks_like_network_failure(result_text, stderr)
    )


def _matches(markers: tuple, result_text: str, stderr: str) -> bool:
    haystack = f"{result_text}\n{stderr}".lower()
    return any(marker in haystack for marker in markers)


class Mode(str, Enum):
    REPORT = "report"
    IMPLEMENT = "implement"
    FILE_ISSUE = "file-issue"
    CREATE_DEV_LOOP = "create-dev-loop"
    TEND = "tend"


@dataclass(frozen=True)
class ModeSpec:
    tools: tuple[str, ...]
    permission_mode: str
    allowed_tools: tuple[str, ...] = field(default_factory=tuple)


# The actual safety gate. Report mode's tool list contains no tool capable
# of writing a file or running a shell command — confirmed live, see the
# module docstring — so no permission-mode or allowedTools scoping can
# matter for it; it's included anyway as defense in depth.
#
# Tend mode's non-merge Bash surface is deliberately broader than
# implement's: a real dev-loop cycle has to be able to run *the target
# repo's own* build/test command, which gardener can't know in advance
# (see dev_loop.py) — so a short, curated set of common
# language/build-tool invocation prefixes is included alongside git/gh.
# This is a wider trust surface than align --implement's, on purpose and
# documented as such (see docs/SAFETY.md) — not an
# oversight. `gh pr merge` is never part of this fixed list; it's added
# per-invocation by tend_mode_spec() only when eligible (see module
# docstring's "Merge allow-list" section).
TEND_BASE_ALLOWED_TOOLS: tuple[str, ...] = (
    "Edit",
    "Write",
    # The Skill tool itself needs its own --allowedTools entry per skill
    # name, same as Bash needs a per-command pattern — confirmed live: a
    # bare "Skill" in --tools without "Skill(code-review)" here was denied
    # ("Execute skill: code-review" -> tool_use_id denied, toolDenialKind
    # "user-rejected") during the first real end-to-end tend dispatch
    # (a low-stakes personal repo, 2026-07-18). Re-tested in
    # isolation with the pattern added below and confirmed permitted.
    # code-review is the one skill tend's preamble tells a dispatched run
    # to prefer for its inline review step (see dev_loop.py) — it reviews
    # and fixes in place, the same trust level Edit/Write above already
    # carry, so pre-approving it doesn't widen tend's actual trust surface.
    "Skill(code-review)",
    "Bash(git *)",
    "Bash(gh pr create *)",
    "Bash(gh pr edit *)",
    "Bash(gh pr view *)",
    "Bash(gh pr list *)",
    "Bash(gh pr diff *)",
    "Bash(gh pr checks *)",
    # `gh pr comment` is also the ONLY way a dispatched run can post its
    # self-review — `Bash(gh pr review *)` and `Bash(gh api *)` are
    # deliberately absent (self-approval via `gh pr review --approve`, and a
    # whole-API wildcard, respectively). Don't add either as a convenience;
    # see module docstring point 9 and dev_loop.py's `build_tend_prompt`,
    # which tells the run to use this pattern instead.
    "Bash(gh pr comment *)",
    "Bash(gh pr close *)",
    "Bash(gh issue *)",
    "Bash(gh repo view *)",
    "Bash(gh run list *)",
    "Bash(gh run view *)",
    "Bash(gh run watch *)",
    # Common build/test invocation verbs — see comment above.
    "Bash(python3 *)",
    "Bash(python *)",
    "Bash(pip install *)",
    "Bash(pip3 install *)",
    "Bash(npm install *)",
    "Bash(npm test*)",
    "Bash(npm run *)",
    "Bash(pytest *)",
    "Bash(go build *)",
    "Bash(go test *)",
    "Bash(go vet *)",
    "Bash(mvn *)",
    "Bash(./gradlew *)",
    "Bash(gradle *)",
    "Bash(make *)",
    "Bash(cargo build *)",
    "Bash(cargo test *)",
)

# Never included in TEND_BASE_ALLOWED_TOOLS above — added by tend_mode_spec()
# only when both --allow-merge and the repo's own allow-list entry hold.
# See module docstring's "Merge allow-list" section and merge_allowlist.py.
MERGE_ALLOWED_TOOL = "Bash(gh pr merge *)"

# `align --implement` names its `gh pr` verbs for the same reason `tend`
# does (module docstring point 4): a bare `Bash(gh pr *)` also matches
# `gh pr merge`, which left "Do not merge the PR" to the prompt alone until
# 0.4.6. These are the verbs its prompt actually needs.
IMPLEMENT_PR_TOOLS = (
    "Bash(gh pr create *)",
    "Bash(gh pr edit *)",
    "Bash(gh pr view *)",
    "Bash(gh pr list *)",
    "Bash(gh pr diff *)",
    "Bash(gh pr checks *)",
)

MODE_SPECS: dict[Mode, ModeSpec] = {
    Mode.REPORT: ModeSpec(
        tools=("Read", "Grep", "Glob"),
        permission_mode="plan",
    ),
    Mode.IMPLEMENT: ModeSpec(
        tools=("Read", "Grep", "Glob", "Edit", "Write", "Bash"),
        permission_mode="default",
        allowed_tools=("Edit", "Write", "Bash(git *)", *IMPLEMENT_PR_TOOLS),
    ),
    Mode.FILE_ISSUE: ModeSpec(
        # Deliberately no Edit/Write at all — file-issue mode has no
        # legitimate reason to touch a file in the target repo.
        tools=("Read", "Grep", "Glob", "Bash"),
        permission_mode="default",
        allowed_tools=("Bash(gh issue *)",),
    ),
    Mode.CREATE_DEV_LOOP: ModeSpec(
        # Generates ~/local-skills/<slug>-dev-loop/<slug>-dev-loop.md and
        # symlinks it into ~/.claude/commands/ — see dev_loop.py. Read-only
        # against the target repo itself (exploration only); Write is only
        # ever instructed to touch the skill file location, never the
        # target repo (see the prompt's explicit scoping note — Write
        # itself isn't structurally confined to any directory, per the
        # module docstring's finding #3). Unlike Write, Read/Bash ARE
        # sandboxed to cwd/--add-dir (module docstring finding #8) — cli.py's
        # cmd_tend must pass add_dirs=[dev_loop.LOCAL_SKILLS_DIR,
        # dev_loop.COMMANDS_DIR] on every dispatch of this mode, or a stale
        # partial artifact in either directory has no recovery path on retry.
        #
        # `Bash(gh repo create *)` / `Bash(gh api user *)` / `Bash(gh label
        # create *)` (added 2026-07-19, see dev_loop.step6_unreachable and
        # issue #12) grant create-dev-loop's own Step 6 — creating the
        # private `<slug>-dev-loop` GitHub repo that serves as that skill's
        # self-audit issue tracker, reading the invoking account's own login
        # via `gh api user -q .login`, and pre-creating Step 6's gap-issue
        # labels on that new repo — exactly the three `gh` invocations
        # Step 6 actually runs (create-dev-loop.md's own Step 6 block),
        # nothing broader (`gh api user` only, not a bare `gh api *`; `gh
        # label create` only, not `gh label *`). This was withheld
        # originally as "a different, higher-stakes risk class than editing
        # an already-existing target repo" (see README/CLAUDE.md history);
        # it's granted now on the same reasoning `MERGE_ALLOWED_TOOL`
        # already uses elsewhere in this file — a repo created here is
        # always a brand-new, empty, private `<slug>-dev-loop` tracker this
        # dispatch itself just named, never an existing repo of any kind,
        # so the blast radius is "one new empty private repo," not
        # "arbitrary write access to something that already has content."
        # `gh repo delete` is deliberately NOT granted alongside this — a
        # mistakenly-created repo is a human cleanup step, not something
        # this dispatch should be able to undo unattended either.
        tools=("Read", "Grep", "Glob", "Write", "Bash"),
        permission_mode="default",
        allowed_tools=(
            "Write",
            "Bash(git *)",
            "Bash(gh repo view *)",
            "Bash(gh repo create *)",
            "Bash(gh api user *)",
            "Bash(gh label create *)",
            "Bash(gh pr list *)",
            "Bash(mkdir *)",
            "Bash(ln *)",
            "Bash(ls *)",
        ),
    ),
    # Mode.TEND has no static entry here — its allowed_tools varies by
    # whether this invocation is merge-eligible. Use tend_mode_spec().
}


def tend_mode_spec(allow_merge_eligible: bool) -> ModeSpec:
    """Build tend mode's ModeSpec. `allow_merge_eligible` must already be
    the fully-evaluated result of BOTH `--allow-merge` on the CLI AND the
    target repo being present in the local merge allow-list (see
    cli.py's `cmd_tend` and `merge_allowlist.py`) — this function does not
    re-check either condition, it only decides whether to append
    MERGE_ALLOWED_TOOL to the fixed base list.

    No Agent, ScheduleWakeup, AskUserQuestion, ToolSearch, or
    ReportFindings in `tools` — confirmed absent/excluded by design, see
    module docstring point 5. AskUserQuestion is never reachable regardless
    (point 1); the other four are actively left out of `tools` here so they
    don't newly become available even though they exist by default in an
    unscoped session.
    """
    allowed = TEND_BASE_ALLOWED_TOOLS + ((MERGE_ALLOWED_TOOL,) if allow_merge_eligible else ())
    return ModeSpec(
        tools=("Read", "Grep", "Glob", "Edit", "Write", "Bash", "Skill"),
        permission_mode="default",
        allowed_tools=allowed,
    )


# `gardener eval`'s edit tasks (provider_eval.py) dispatch as Mode.TEND, so a
# `command` provider needs the same unscoped opt-in a real tend does, but
# with this spec instead of `tend_mode_spec()`: a strict subset of
# TEND_BASE_ALLOWED_TOOLS with no `gh` verb and no Skill at all. An eval
# runs in a throwaway local repo with no remote, so nothing it is asked to
# do needs GitHub; withholding it keeps a confused run from reaching the
# operator's account. `tests/test_provider_eval.py` asserts the subset.
EVAL_EDIT_SPEC = ModeSpec(
    tools=("Read", "Grep", "Glob", "Edit", "Write", "Bash"),
    permission_mode="default",
    allowed_tools=(
        "Edit",
        "Write",
        "Bash(git *)",
        "Bash(python3 *)",
        "Bash(python *)",
    ),
)


class DispatchError(RuntimeError):
    pass


@dataclass
class DispatchResult:
    ok: bool
    result_text: str
    raw_stdout: str
    stderr: str
    exit_code: Optional[int]
    duration_ms: int
    cost_usd: Optional[float]
    session_id: Optional[str]
    permission_denials: list
    is_error: bool
    timed_out: bool = False
    # True only for a failed run whose failure was `claude` being unable to
    # authenticate (see `looks_like_auth_failure`). Distinguishes "this
    # device's credentials are currently broken, and every other repo in
    # this batch is about to fail identically" from "this repo's tend cycle
    # went wrong", which callers must handle very differently — see
    # `cli.py`'s `cmd_overnight`.
    #
    # Narrower than `blocked` below, and kept separate from it on purpose:
    # this one alone decides whether `run_claude` *retries*.
    auth_failed: bool = False
    # True for any device-global failure — auth, exhausted usage window, or
    # unreachable GitHub (see `is_device_global_failure`). This is what
    # `cmd_overnight` aborts a batch and withholds the resume cursor on.
    blocked: bool = False
    # Why gardener itself failed a run the agent reported as successful,
    # e.g. a command-harness report run that changed the clone. Empty when
    # the agent's own result explains the outcome. `cmd_align` records and
    # prints this instead of the agent's summary, which would otherwise
    # describe a success.
    failure_reason: str = ""
    # Which routing provider produced this result (`gardener/routing/`), None when
    # routing is off. `escalated_from` lists the providers tried before it
    # as `name:trigger`, in order. Both empty on an unrouted run.
    provider: Optional[str] = None
    escalated_from: tuple = ()
    # Token usage from `claude -p --output-format json`'s `usage` object,
    # None where the harness reported none (a `command` harness, a timeout,
    # a run that died before printing JSON). See `usage_tokens`.
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None


#: `DispatchResult` field -> key in Claude Code's JSON `usage` object (the
#: Messages API's own names).
USAGE_KEYS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}


def usage_tokens(parsed) -> dict:
    """The four token counts from a result envelope's `usage`, as
    `DispatchResult` keyword arguments. Tolerant by design: a missing or
    malformed `usage` (an older `claude`, a wrapper that prints its own
    JSON) gives None for that count, never an error — accounting must not
    be able to fail a run."""
    usage = parsed.get("usage") if isinstance(parsed, dict) else None
    if not isinstance(usage, dict):
        usage = {}
    out = {}
    for field_name, key in USAGE_KEYS.items():
        value = usage.get(key)
        ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        out[field_name] = value if ok else None
    return out


def _check_permission_mode(spec: ModeSpec) -> None:
    """The bypassPermissions runtime gate, shared by every harness: the
    `claude` argv builder below and `run_command_harness`, which hands the same
    spec to an operator-configured command. Unreachable given MODE_SPECS
    above, but kept as a hard runtime gate rather than trusting the table
    never regresses."""
    if spec.permission_mode == FORBIDDEN_PERMISSION_MODE:
        raise DispatchError("refusing to dispatch with bypassPermissions")
    if spec.permission_mode not in ALLOWED_PERMISSION_MODES:
        raise DispatchError(f"unrecognized permission mode: {spec.permission_mode}")


#: CLAUDE.md-style files Claude Code loads from each directory it walks up
#: through, relative to that directory (`claudeMdExcludes` takes globs).
MEMORY_FILE_PATTERNS = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".claude/rules/**")


def _outside_memory_files(cwd: Path, home: Optional[Path] = None) -> list[str]:
    """`claudeMdExcludes` entries for every CLAUDE.md that isn't the
    clone's own: each ancestor directory of `cwd`, plus the user one under
    `home` (a clone outside `$HOME` would otherwise still load it). The
    clone's own files and `--add-dir` directories are left alone."""
    home = Path.home() if home is None else home
    cwd = Path(cwd).absolute()
    dirs = []
    for base in (cwd, Path(os.path.realpath(cwd))):
        dirs.extend(p for p in base.parents if p not in dirs)
    out = []
    for d in dirs:
        out.extend(str(d / pattern) for pattern in MEMORY_FILE_PATTERNS)
    for path in (home / ".claude" / "CLAUDE.md", home / ".claude" / "rules" / "**"):
        if str(path) not in out:
            out.append(str(path))
    return out


#: Modes whose prompt names a `/<command>` that the lean profile inlines
#: (module docstring, "Lean opening request"; `dev_loop.inline_command`).
COMMAND_MODES = frozenset({Mode.TEND, Mode.CREATE_DEV_LOOP})


def _inline_command(prompt: str, cwd: Optional[Path]) -> str:
    """The prompt with its `/<command>` line replaced by the command's
    text, or DispatchError when it can't be found: with user settings
    dropped, nothing else would resolve it."""
    from gardener import dev_loop  # dev_loop imports this module

    try:
        return dev_loop.inline_command(prompt, cwd)
    except dev_loop.CommandNotFoundError as e:
        raise DispatchError(
            f"cannot inline the prompt's command: {e}. Create it, or set {LEAN_ENV}=0 "
            "to let Claude Code resolve it with user settings loaded"
        ) from None


def _prepare_prompt(mode: Mode, prompt: str, cwd: Optional[Path], lean: bool) -> tuple[str, bool]:
    """The prompt to send, and whether it goes on stdin. Under lean, a
    `COMMAND_MODES` prompt gets its command inlined, and goes on stdin: an
    inlined dev-loop runs past 100 KB, near Linux's 128 KiB limit on a
    single argument (`MAX_ARG_STRLEN`), beyond which exec fails outright.
    Every other prompt stays on the command line, as before."""
    if lean and mode in COMMAND_MODES:
        return _inline_command(prompt, cwd), True
    return prompt, False


def _lean_args(spec: ModeSpec, cwd: Optional[Path]) -> list[str]:
    """The lean opening-request flags (module docstring, "Lean opening
    request"). None of them touches tool scoping: `--tools`,
    `--permission-mode` and `--allowedTools` are built exactly as without
    them, and dropping user settings can only remove allow rules."""
    args = ["--setting-sources", "project,local"]
    # It also removes the Skill tool, and with it the built-in
    # `code-review` skill that `tend` (the one mode with Skill) may call.
    if "Skill" not in spec.tools:
        args.append("--disable-slash-commands")
    # Names-only skill listing: a run may only call `Skill(code-review)`
    # (the one pre-approved skill), so every other description is dead
    # weight resent on every turn.
    settings: dict = {"autoMemoryEnabled": False, "skillListingMaxDescChars": 1}
    if cwd is not None:
        settings["claudeMdExcludes"] = _outside_memory_files(cwd)
    args += ["--settings", json.dumps(settings, separators=(",", ":"))]
    return args


def _build_invocation(
    mode: Mode,
    prompt: str,
    add_dirs: list[Path],
    model: Optional[str] = None,
    mode_spec: Optional[ModeSpec] = None,
    claude_bin: str = CLAUDE_BIN,
    lean: bool = False,
    cwd: Optional[Path] = None,
    prompt_on_stdin: bool = False,
) -> list[str]:
    """The `claude` argv for one dispatch. With `prompt_on_stdin` the
    prompt is left out (bare `-p`) and the caller sends it on stdin instead
    (`_prepare_prompt`)."""
    spec = mode_spec if mode_spec is not None else MODE_SPECS[mode]
    _check_permission_mode(spec)

    # The prompt goes immediately after -p, not at the end: --add-dir takes
    # a variadic list (`<directories...>`) and will otherwise swallow a
    # trailing positional prompt as one more directory to add, leaving
    # claude with no prompt at all — confirmed directly against a real
    # invocation (it failed with "Input must be provided either through
    # stdin or as a prompt argument") before this ordering was fixed.
    argv = [
        claude_bin,
        *(["-p"] if prompt_on_stdin else ["-p", prompt]),
        "--output-format", "json",
        "--permission-mode", spec.permission_mode,
        "--tools", ",".join(spec.tools),
        "--strict-mcp-config",
    ]
    if spec.allowed_tools:
        argv += ["--allowedTools", " ".join(spec.allowed_tools)]
    # An operator's own allow rules are merged in too, so withholding the
    # merge pattern above is not enough on its own (module docstring,
    # "Merge allow-list"); a deny rule beats any allow rule.
    if "Bash" in spec.tools and MERGE_ALLOWED_TOOL not in spec.allowed_tools:
        argv += ["--disallowedTools", MERGE_ALLOWED_TOOL]
    if lean:
        argv += _lean_args(spec, cwd)
    for d in add_dirs:
        argv += ["--add-dir", str(d)]
    if model:
        argv += ["--model", model]
    return argv


def run_claude(
    mode: Mode,
    prompt: str,
    cwd: Path,
    add_dirs: Optional[list[Path]] = None,
    model: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    mode_spec: Optional[ModeSpec] = None,
    auth_backoff_seconds: tuple[int, ...] = AUTH_RETRY_BACKOFF_SECONDS,
    sleep_fn=time.sleep,
    claude_bin: str = CLAUDE_BIN,
    endpoint: Optional[AnthropicEndpoint] = None,
    lean: bool = False,
) -> DispatchResult:
    """Dispatch one headless `claude -p` run and block until it finishes,
    retrying a limited number of times if — and only if — the run failed
    because `claude` could not authenticate.

    `mode_spec` is required for Mode.TEND (build it with `tend_mode_spec()`
    first, since its allowed_tools varies per invocation) and optional for
    every other mode, which fall back to their fixed `MODE_SPECS` entry.

    Raises DispatchError for setup problems (bad mode, `claude` binary
    missing). A Claude-side failure (non-zero exit, is_error in the JSON
    result, or a timeout) is reported back in DispatchResult rather than
    raised, since "the run happened but found a problem" is a normal
    outcome gardener needs to log, not an exceptional one.

    Auth failures are the one exception to "report, don't retry": they say
    nothing about the target repo, they're frequently transient (see
    `AUTH_FAILURE_MARKERS` for the real occurrence this is calibrated
    against), and they fail in seconds, so a retry is cheap and a
    non-retried one throws away a whole dispatch slot. Only auth failures
    are retried — a repo whose tend cycle genuinely failed, or timed out,
    must NOT be re-dispatched here, since a 45-minute tend that failed
    halfway has already mutated its branch and would need triage, not a
    blind second run. `auth_backoff_seconds`/`sleep_fn` are injectable so
    tests never actually sleep.

    Note the retry is keyed on `auth_failed`, NOT the broader `blocked`.
    The other two device-global classes are deliberately excluded: an
    exhausted usage window resets at a wall-clock time that is routinely
    hours away (the observed message names an explicit reset hour), so
    ~7.5 minutes of backoff cannot outlast it and would only burn budget
    sleeping; and a GitHub outage strikes before dispatch, where there is
    no DispatchResult to retry. For both, the protection that actually
    matters is `cmd_overnight` aborting the batch with the resume cursor
    withheld, so the next invocation re-attempts them for real.

    An `endpoint` run is never auth-retried either: see
    `endpoint_key_rejected`.
    """
    attempts = len(auth_backoff_seconds) + 1
    for attempt in range(attempts):
        result = _run_claude_once(
            mode, prompt, cwd, add_dirs=add_dirs, model=model, timeout=timeout, mode_spec=mode_spec,
            claude_bin=claude_bin, endpoint=endpoint, lean=lean,
        )
        if result.auth_failed and endpoint is not None:
            return endpoint_key_rejected(result, endpoint)
        if not result.auth_failed or attempt == attempts - 1:
            return result
        delay = auth_backoff_seconds[attempt]
        print(
            f"gardener: dispatch failed to authenticate (attempt {attempt + 1}/{attempts}) — "
            f"retrying in {delay}s",
            file=sys.stderr,
        )
        sleep_fn(delay)
    return result  # unreachable; the loop always returns


def endpoint_key_rejected(result: DispatchResult, endpoint: AnthropicEndpoint) -> DispatchResult:
    """An endpoint run that failed to authenticate, made final at once: no
    auth retry. The backoff above is calibrated for the subscription's OAuth
    token, which refreshes itself; an endpoint's key is a fixed value that a
    wait never fixes, and with routing on the next provider is ready now.
    The result stays `blocked`, so routing escalates on it (`blocked` is in
    the default `escalate_on`), and if no provider is left, `cmd_overnight`
    stops the batch with its resume cursor withheld, as for any other
    device-wide failure, instead of failing and alerting once per repo. The
    reason names the key's variable, never the key."""
    return replace(result, blocked=True, failure_reason=(
        f"failed to authenticate to the endpoint {endpoint.base_url}: it rejected the key in "
        f"${endpoint.api_key_env}. Not retried; check that variable's value"
    ))


# Process groups of the agents currently running, so a signal that stops
# gardener can take them down too: each runs in its own session, which a
# terminal's Ctrl-C or a SIGTERM to gardener alone never reaches.
# `overnight --concurrency N` runs several at once on worker threads.
_ACTIVE_AGENT_GROUPS: set = set()
_ACTIVE_AGENT_GROUPS_LOCK = threading.Lock()


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_active_agents() -> int:
    """SIGKILL every agent process group gardener started and has not yet
    reaped. Returns how many groups were signalled."""
    with _ACTIVE_AGENT_GROUPS_LOCK:
        groups = list(_ACTIVE_AGENT_GROUPS)
    for pgid in groups:
        _kill_group(pgid)
    return len(groups)


@contextmanager
def agent_signal_guard():
    """While a dispatching command runs, make SIGINT, SIGTERM and SIGHUP
    kill every running agent's process group before gardener reacts to the
    signal as it otherwise would (a KeyboardInterrupt for SIGINT, the
    default termination for the others).

    Running agents in their own sessions (`_run_in_process_group`) means the
    terminal's Ctrl-C no longer reaches them, and a dispatch on an
    `overnight` worker thread never sees the resulting KeyboardInterrupt.
    Without this, stopping gardener that way left its agents running. A
    signal gardener was started ignoring (SIGHUP under `nohup`) stays
    ignored. Handlers can only be set from the main thread; anywhere else
    this does nothing."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {}

    def handler(signum, frame):
        kill_active_agents()
        prior = previous.get(signum)
        if callable(prior):
            prior(signum, frame)
            return
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        prior = signal.getsignal(signum)
        if prior == signal.SIG_IGN or prior is None:
            continue
        previous[signum] = prior
        signal.signal(signum, handler)
    try:
        yield
    finally:
        for signum, prior in previous.items():
            signal.signal(signum, prior)


def _run_in_process_group(argv, *, input=None, cwd=None, env=None, timeout=None, **_ignored):
    """`subprocess.run(..., capture_output=True, text=True)` for a harness
    command, except that on a timeout the command's whole process group is
    killed, not just the command itself.

    A harness is usually a wrapper that starts its real agent as a child
    (Orket's Gardener wrapper starts `orket agent run`, which holds the model
    server). `subprocess.run` kills only the direct child on a timeout, so
    the agent kept running, orphaned, after gardener had given up on it.
    Found by the integration suite's timeout test. `claude` itself goes
    through here too (gardener#187): a `tend` run's builds and test runs
    are its children. Starting the command in
    its own session gives the tree one group id to signal. POSIX only, like
    the rest of gardener (`sessions.py` already needs `fcntl`)."""
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd, env=env, text=True, start_new_session=True,
    )
    with _ACTIVE_AGENT_GROUPS_LOCK:
        _ACTIVE_AGENT_GROUPS.add(proc.pid)
    try:
        stdout, stderr = proc.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        stdout, stderr = proc.communicate()
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from None
    except BaseException:
        # gardener itself is being stopped (Ctrl-C, `gardener stop`): don't
        # leave the agent running in its own session behind us.
        _kill_group(proc.pid)
        raise
    finally:
        with _ACTIVE_AGENT_GROUPS_LOCK:
            _ACTIVE_AGENT_GROUPS.discard(proc.pid)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _run_claude_once(
    mode: Mode,
    prompt: str,
    cwd: Path,
    add_dirs: Optional[list[Path]] = None,
    model: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    mode_spec: Optional[ModeSpec] = None,
    claude_bin: str = CLAUDE_BIN,
    endpoint: Optional[AnthropicEndpoint] = None,
    lean: bool = False,
) -> DispatchResult:
    """One single `claude -p` invocation, with no retry — `run_claude`'s
    body before auth retries were added, unchanged apart from setting
    `auth_failed`. Kept separate so the retry policy above is readable on
    its own and testable without re-mocking the whole subprocess layer."""
    if shutil.which(claude_bin) is None:
        raise DispatchError(
            f"`{claude_bin}` not found on PATH — install Claude Code CLI first"
        )
    if mode_spec is None and mode not in MODE_SPECS:
        raise DispatchError(f"unknown mode: {mode} (no mode_spec given and no fixed entry)")

    prompt, prompt_on_stdin = _prepare_prompt(mode, prompt, cwd, lean)
    argv = _build_invocation(
        mode, prompt, add_dirs or [], model=model, mode_spec=mode_spec, claude_bin=claude_bin,
        lean=lean, cwd=cwd, prompt_on_stdin=prompt_on_stdin,
    )
    # An Anthropic-compatible endpoint (`endpoint.py`) is reached through the
    # child's environment only: its key is read from the variable it names
    # here, at spawn time, and never enters argv, a result or a log line.
    spawn_env = {}
    if endpoint is not None:
        try:
            spawn_env["env"] = endpoint.child_env()
        except ValueError as e:
            raise DispatchError(f"endpoint {endpoint.base_url}: {e}") from None

    # Started right before the blocking call below so the poll runs
    # concurrently with the real dispatch, not before or after it — see
    # this module's "Live transcript visibility" docstring section and
    # transcript.py. `after` is wall-clock time taken here, before the
    # subprocess exists, so a transcript file created in the brief window
    # between this line and `claude` actually starting is still counted.
    start_transcript_watcher(cwd, after=time.time())

    start = time.monotonic()
    try:
        # In its own process group, so a timeout also kills what `claude`
        # started (a tend's builds and test runs), not just `claude` itself
        # (gardener#187; see `_run_in_process_group`).
        proc = _run_in_process_group(
            argv, input=prompt if prompt_on_stdin else None, cwd=str(cwd), timeout=timeout,
            **spawn_env,
        )
    except subprocess.TimeoutExpired as e:
        duration_ms = int((time.monotonic() - start) * 1000)
        return DispatchResult(
            ok=False,
            result_text="",
            raw_stdout=(e.stdout or ""),
            stderr=(e.stderr or "") + f"\ntimed out after {timeout}s",
            exit_code=None,
            duration_ms=duration_ms,
            cost_usd=None,
            session_id=None,
            permission_denials=[],
            is_error=True,
            timed_out=True,
        )
    duration_ms = int((time.monotonic() - start) * 1000)

    stdout = proc.stdout or ""
    parsed = None
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        parsed = None

    if parsed is None:
        # No JSON envelope at all — claude died early enough that whatever
        # went wrong is only on stderr (or in unparseable stdout), which is
        # exactly where an auth failure lands in that case.
        return DispatchResult(
            ok=False,
            result_text="",
            raw_stdout=stdout,
            stderr=proc.stderr or "",
            exit_code=proc.returncode,
            duration_ms=duration_ms,
            cost_usd=None,
            session_id=None,
            permission_denials=[],
            is_error=True,
            auth_failed=looks_like_auth_failure(stdout, proc.stderr or ""),
            blocked=(
                proc.returncode == EX_TEMPFAIL
                or is_device_global_failure(stdout, proc.stderr or "")
            ),
        )

    is_error = bool(parsed.get("is_error"))
    ok = proc.returncode == 0 and not is_error
    result_text = parsed.get("result", "")
    return DispatchResult(
        ok=ok,
        result_text=result_text,
        raw_stdout=stdout,
        stderr=proc.stderr or "",
        exit_code=proc.returncode,
        duration_ms=duration_ms,
        cost_usd=parsed.get("total_cost_usd"),
        session_id=parsed.get("session_id"),
        permission_denials=parsed.get("permission_denials", []),
        is_error=is_error,
        # Guarded on `not ok` deliberately — see `looks_like_auth_failure`.
        auth_failed=(not ok) and looks_like_auth_failure(result_text, proc.stderr or ""),
        blocked=(not ok) and is_device_global_failure(result_text, proc.stderr or ""),
        **usage_tokens(parsed),
    )


# ---------------------------------------------------------------------------
# Agent harnesses — see the module docstring's "Agent harnesses" section.
# ---------------------------------------------------------------------------


class Harness(str, Enum):
    CLAUDE_CODE = "claude-code"
    COMMAND = "command"


DEFAULT_HARNESS = Harness.CLAUDE_CODE

# Settings, read env-first then from `notify.env` (the same precedence
# `usage.py` and `hub.py` use, so a cron/Task Scheduler/`devsrv` run that
# can't set env vars per invocation configures the harness the same way it
# configures alerting).
HARNESS_ENV = "GARDENER_HARNESS"
COMMAND_ENV = "GARDENER_HARNESS_COMMAND"
ALLOW_UNSCOPED_ENV = "GARDENER_HARNESS_ALLOW_UNSCOPED"

# Optional overrides for things that used to be constants. Each falls back
# to the constant named beside it, so an unconfigured install behaves
# exactly as before.
CLAUDE_BIN_ENV = "GARDENER_CLAUDE_BIN"                        # CLAUDE_BIN
ALIGN_TIMEOUT_ENV = "GARDENER_ALIGN_TIMEOUT"                  # DEFAULT_TIMEOUT_SECONDS
TEND_TIMEOUT_ENV = "GARDENER_TEND_TIMEOUT"                    # TEND_DEFAULT_TIMEOUT_SECONDS
CREATE_DEV_LOOP_TIMEOUT_ENV = "GARDENER_CREATE_DEV_LOOP_TIMEOUT"  # CREATE_DEV_LOOP_TIMEOUT_SECONDS

# Read as the default model for every dispatch on either harness (`--model`
# wins), and handed to a `command` harness under the same name.
MODEL_ENV = "GARDENER_HARNESS_MODEL"

# The lean opening-request profile for the claude-code harness (module
# docstring, "Lean opening request"). On unless set to 0/false/off.
LEAN_ENV = "GARDENER_CLAUDE_LEAN"

# What a `command` harness receives besides the prompt on stdin.
MODE_ENV = "GARDENER_HARNESS_MODE"
SPEC_ENV = "GARDENER_HARNESS_SPEC"
TIMEOUT_ENV = "GARDENER_HARNESS_TIMEOUT"

_TRUE = {"1", "true", "yes", "on", "all"}
_FALSE = {"", "0", "false", "no", "off", "none"}

#: Every mode a `command` harness refuses without opt-in: all but report.
UNSCOPED_MODES: frozenset = frozenset(m for m in Mode if m is not Mode.REPORT)


@dataclass(frozen=True)
class HarnessConfig:
    harness: Harness = DEFAULT_HARNESS
    command: tuple[str, ...] = ()
    #: Modes a `command` harness may run beyond report. Empty unless the
    #: operator opts in via GARDENER_HARNESS_ALLOW_UNSCOPED.
    unscoped_modes: frozenset = frozenset()
    claude_bin: str = CLAUDE_BIN
    model: Optional[str] = None
    #: Claude Code pointed at an Anthropic-compatible endpoint instead of the
    #: subscription (`endpoint.py`); set by the routing `anthropic-endpoint`
    #: provider kind. Holds the key's variable name, never the key.
    endpoint: Optional[AnthropicEndpoint] = None
    align_timeout: int = DEFAULT_TIMEOUT_SECONDS
    tend_timeout: int = TEND_DEFAULT_TIMEOUT_SECONDS
    create_dev_loop_timeout: int = CREATE_DEV_LOOP_TIMEOUT_SECONDS
    lean: bool = True

    def timeout_for(self, mode: Mode) -> int:
        if mode is Mode.TEND:
            return self.tend_timeout
        if mode is Mode.CREATE_DEV_LOOP:
            return self.create_dev_loop_timeout
        return self.align_timeout


def _settings_file() -> Path:
    # Imported here, not at module top: notify.py is only needed for its
    # settings-file location, and dispatch.py has never depended on it.
    from gardener import notify

    return notify.default_webhook_config_path()


def _read_settings_file(path: Path) -> dict[str, str]:
    from gardener import notify

    try:
        if not path.is_file():
            return {}
        return notify._parse_env_style_file(path)
    except OSError as e:
        print(f"gardener: could not read {path}: {e}", file=sys.stderr)
        return {}


def load_harness_config(env=None, config_path: Optional[Path] = None) -> HarnessConfig:
    """Resolve the agent harness from the environment, then `notify.env`.
    Unset means Claude Code, exactly as before harnesses existed.

    Raises DispatchError for a configuration that names something gardener
    can't run (unknown harness, `command` with no command), so a typo
    fails loudly at dispatch instead of silently falling back to Claude.
    """
    source = os.environ if env is None else env
    file_values: Optional[dict[str, str]] = None

    def setting(name: str) -> str:
        nonlocal file_values
        value = (source.get(name) or "").strip()
        if value:
            return value
        if file_values is None:
            file_values = _read_settings_file(config_path or _settings_file())
        return (file_values.get(name) or "").strip()

    def timeout(name: str, default: int) -> int:
        raw = setting(name)
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value <= 0:
            raise DispatchError(f"{name}={raw!r} must be a positive whole number of seconds")
        return value

    def flag(name: str, default: bool) -> bool:
        raw = setting(name).lower()
        if not raw:
            return default
        if raw in _TRUE:
            return True
        if raw in _FALSE:
            return False
        # Built from the sets themselves, so it can't name fewer spellings
        # than are accepted. Blank is left out: it means the default here.
        on, off = ("/".join(sorted(values - {""})) for values in (_TRUE, _FALSE))
        raise DispatchError(f"{name}={raw!r} must be on ({on}) or off ({off})")

    common = dict(
        lean=flag(LEAN_ENV, True),
        claude_bin=setting(CLAUDE_BIN_ENV) or CLAUDE_BIN,
        model=setting(MODEL_ENV) or None,
        align_timeout=timeout(ALIGN_TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS),
        tend_timeout=timeout(TEND_TIMEOUT_ENV, TEND_DEFAULT_TIMEOUT_SECONDS),
        create_dev_loop_timeout=timeout(CREATE_DEV_LOOP_TIMEOUT_ENV, CREATE_DEV_LOOP_TIMEOUT_SECONDS),
    )

    name = setting(HARNESS_ENV) or DEFAULT_HARNESS.value
    try:
        harness = Harness(name)
    except ValueError:
        choices = ", ".join(h.value for h in Harness)
        raise DispatchError(f"unknown {HARNESS_ENV}={name!r} (expected one of: {choices})") from None
    if harness is Harness.CLAUDE_CODE:
        return HarnessConfig(harness=harness, **common)

    raw_command = setting(COMMAND_ENV)
    if not raw_command:
        raise DispatchError(f"{HARNESS_ENV}=command needs {COMMAND_ENV} set to the agent command to run")
    try:
        command = tuple(shlex.split(raw_command))
    except ValueError as e:
        raise DispatchError(f"could not parse {COMMAND_ENV}: {e}") from None
    if not command:
        raise DispatchError(f"{COMMAND_ENV} is empty")
    return HarnessConfig(
        harness=harness,
        command=command,
        unscoped_modes=_parse_unscoped_modes(setting(ALLOW_UNSCOPED_ENV)),
        **common,
    )


def _parse_unscoped_modes(raw: str) -> frozenset:
    """Any `_TRUE` spelling (`1`/`true`/`yes`/`on`/`all`) opts every
    non-report mode in, `tend` included; a comma-separated list of mode names
    (`implement,file-issue`) opts in only those; any `_FALSE` spelling (blank
    or `0`/`false`/`no`/`off`/`none`) opts in nothing. An unknown name raises
    rather than being ignored, since a typo here would otherwise silently
    keep a mode refused (or, worse, be read as consent to something else)."""
    value = raw.strip().lower()
    if value in _FALSE:
        return frozenset()
    if value in _TRUE:
        return UNSCOPED_MODES
    modes = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            mode = Mode(part)
        except ValueError:
            choices = ", ".join(m.value for m in sorted(UNSCOPED_MODES, key=lambda m: m.value))
            raise DispatchError(
                f"unknown mode {part!r} in {ALLOW_UNSCOPED_ENV} (expected all, or any of: {choices})"
            ) from None
        if mode is not Mode.REPORT:
            modes.add(mode)
    return frozenset(modes)


def check_harness_ready(mode: Mode, config: HarnessConfig) -> None:
    """Raise DispatchError if `config` can't dispatch `mode` at all — the
    binary is missing, or a non-report mode was asked of a `command` harness
    without the unscoped opt-in. `cmd_overnight` calls this once up front so
    a misconfigured harness aborts the batch instead of failing every repo
    in it one by one."""
    if config.harness is Harness.CLAUDE_CODE:
        if shutil.which(config.claude_bin) is None:
            raise DispatchError(
                f"`{config.claude_bin}` not found — install Claude Code CLI first, or point "
                f"{CLAUDE_BIN_ENV} at it"
            )
        if config.endpoint is not None:
            problem = config.endpoint.readiness_problem()
            if problem:
                raise DispatchError(f"endpoint {config.endpoint.base_url}: {problem}")
        return
    if shutil.which(config.command[0]) is None:
        raise DispatchError(f"agent command `{config.command[0]}` not found ({COMMAND_ENV})")
    if mode not in config.unscoped_modes and mode is not Mode.REPORT:
        raise DispatchError(
            f"refusing {mode.value} mode on the `command` harness: gardener cannot enforce "
            f"its tool scoping on a command it does not control. Add {mode.value} to "
            f"{ALLOW_UNSCOPED_ENV} (or set it to 1 for every mode) once that command "
            f"enforces the {SPEC_ENV} it is given (see docs/HARNESSES.md)"
        )


def run_agent(
    mode: Mode,
    prompt: str,
    cwd: Path,
    add_dirs: Optional[list[Path]] = None,
    model: Optional[str] = None,
    timeout: Optional[int] = None,
    mode_spec: Optional[ModeSpec] = None,
    harness_config: Optional[HarnessConfig] = None,
    repo: Optional[str] = None,
    routing_path: Optional[Path] = None,
) -> DispatchResult:
    """Dispatch one agent run on the configured harness. Every caller in
    `cli.py` goes through here; `run_claude` stays the Claude Code
    implementation, unchanged. An unset `model`/`timeout` falls back to the
    harness configuration (GARDENER_HARNESS_MODEL, the per-mode timeout
    settings), then to the built-in defaults.

    `repo` (owner/name; `cwd` is then its clone) opts the run into provider
    routing: when a routing file exists (`routing_path`, else
    `routing.default_routing_path()`), the run is routed and escalated by
    `_run_routed` instead. Without `repo`, or without a routing file, this
    is the single-harness dispatch it always was."""
    config = harness_config if harness_config is not None else load_harness_config()
    if repo is not None:
        routing = load_routing(routing_path)
        if routing is not None:
            return _run_routed(
                routing, mode, prompt, cwd, repo, config,
                add_dirs=add_dirs, model=model, timeout=timeout, mode_spec=mode_spec,
            )
    model = model or config.model
    timeout = timeout if timeout is not None else config.timeout_for(mode)
    if config.harness is Harness.CLAUDE_CODE:
        return run_claude(
            mode, prompt, cwd, add_dirs=add_dirs, model=model, timeout=timeout, mode_spec=mode_spec,
            claude_bin=config.claude_bin, lean=config.lean,
            **({"endpoint": config.endpoint} if config.endpoint is not None else {}),
        )
    return run_command_harness(
        mode,
        prompt,
        cwd,
        config,
        add_dirs=add_dirs,
        model=model,
        timeout=timeout,
        mode_spec=mode_spec,
    )


def load_routing(path: Optional[Path] = None):
    """The routing config (`routing.RoutingConfig`), or None when there is no
    routing file. An unreadable or invalid file raises DispatchError — the
    same "fail loudly at dispatch, never fall back silently" posture as a
    misconfigured harness. Imported here, not at module top: the routing
    package imports this module."""
    from gardener import routing

    try:
        return routing.JsonFileSource(path).load()
    except (routing.RoutingError, OSError) as e:
        raise DispatchError(f"routing file: {e}") from None


def load_unscoped_modes(env=None, config_path: Optional[Path] = None) -> frozenset:
    """The operator's GARDENER_HARNESS_ALLOW_UNSCOPED opt-in, read the same
    way `load_harness_config` reads it, but whatever the global harness is.
    A routed `command` provider gets exactly this and nothing a routing file
    says (every `ProviderKind` keeps `base.unscoped_modes`)."""
    source = os.environ if env is None else env
    raw = (source.get(ALLOW_UNSCOPED_ENV) or "").strip()
    if not raw:
        raw = (_read_settings_file(config_path or _settings_file()).get(ALLOW_UNSCOPED_ENV) or "").strip()
    return _parse_unscoped_modes(raw)


def routing_base(base: HarnessConfig) -> HarnessConfig:
    """The operator's settings every provider's `HarnessConfig` is built on."""
    if base.harness is Harness.COMMAND:
        return base  # load_harness_config already read the opt-in
    return replace(base, unscoped_modes=load_unscoped_modes())


def check_routing_ready(mode: Mode, routing, base: HarnessConfig) -> None:
    """`check_harness_ready`'s counterpart with routing on, for
    `cmd_overnight`'s up-front check: raise DispatchError unless at least
    one provider trusted with `mode` could dispatch it. Which provider a
    given repo gets is decided per run; this only catches the setup where
    every repo would fail identically."""
    from gardener.routing import DispatchReadiness

    readiness = DispatchReadiness(routing_base(base))
    reasons = []
    for provider in routing.providers.values():
        if mode not in provider.modes:
            continue
        state = readiness.check(provider, mode)
        if state.ok:
            return
        reasons.append(f"{provider.name}: {state.reason}")
    raise DispatchError(
        f"no routing provider can run {mode.value}"
        + (": " + "; ".join(reasons) if reasons else " (none is trusted with it)")
    )


def _refused_result(reason: str) -> DispatchResult:
    return DispatchResult(
        ok=False, result_text="", raw_stdout="", stderr=reason, exit_code=None, duration_ms=0,
        cost_usd=None, session_id=None, permission_denials=[], is_error=True,
        failure_reason=reason,
    )


def _run_routed(
    routing,
    mode: Mode,
    prompt: str,
    cwd: Path,
    repo: str,
    base: HarnessConfig,
    add_dirs: Optional[list[Path]] = None,
    model: Optional[str] = None,
    timeout: Optional[int] = None,
    mode_spec: Optional[ModeSpec] = None,
) -> DispatchResult:
    """Route (`repo`, `mode`) through a `routing.RoutingService` and run the
    candidates in order, each through `run_agent` unrouted (the service's
    `DispatchRunner` and `DispatchReadiness` adapters). Every attempt holds a slot
    of its provider's `concurrency` (`routing.PROVIDER_SLOTS`), so concurrent
    `overnight` threads never exceed it. A run with no eligible provider
    comes back refused (see `_refused_result`)."""
    from gardener.routing import DispatchReadiness, DispatchRunner, RoutingService

    base = routing_base(base)
    service = RoutingService(routing)
    decision, result = service.dispatch(
        mode, repo, cwd, DispatchRunner(), base, readiness=DispatchReadiness(base, service.kinds),
        prompt=prompt, cwd=cwd, add_dirs=add_dirs, model=model, timeout=timeout, mode_spec=mode_spec,
    )
    if result is None:
        refused = _refused_result("routing refused this run: no eligible provider\n" + decision.explain())
        # Out of budget is "not now", not "never": like an exhausted usage
        # window it holds for every repo, so `overnight` stops its batch and
        # keeps its cursor instead of failing the rest of the garden.
        from gardener.routing import BUDGET_EXHAUSTED

        if any(why.startswith(BUDGET_EXHAUSTED) for _name, why in decision.skipped):
            refused = replace(refused, blocked=True)
        return refused
    return result


def _spec_payload(mode: Mode, spec: ModeSpec, add_dirs: list[Path]) -> dict:
    return {
        "mode": mode.value,
        "tools": list(spec.tools),
        "permission_mode": spec.permission_mode,
        "allowed_tools": list(spec.allowed_tools),
        "add_dirs": [str(d) for d in add_dirs],
        "merge_allowed": MERGE_ALLOWED_TOOL in spec.allowed_tools,
    }


def _tree_snapshot(cwd: Path, run_fn) -> str:
    """HEAD plus `git status --porcelain` — enough to tell whether a
    report-mode run changed the target clone. A git failure is folded into
    the snapshot text rather than raised, so an unreadable tree before and
    after still compares equal and a tree that *becomes* unreadable does
    not."""
    parts = []
    for argv in (["git", "rev-parse", "HEAD"], ["git", "status", "--porcelain"]):
        try:
            proc = run_fn(argv, cwd=str(cwd), capture_output=True, text=True, timeout=60)
            parts.append(f"{proc.returncode}\n{proc.stdout}")
        except (OSError, subprocess.TimeoutExpired) as e:
            parts.append(f"error: {e}")
    return "\n".join(parts)


def run_command_harness(
    mode: Mode,
    prompt: str,
    cwd: Path,
    config: HarnessConfig,
    add_dirs: Optional[list[Path]] = None,
    model: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    mode_spec: Optional[ModeSpec] = None,
    run_fn=_run_in_process_group,
) -> DispatchResult:
    """Run one dispatch through an operator-configured command (Orket, or
    any other agent runtime). The contract — prompt on stdin, mode and spec
    in the environment, an optional `claude`-shaped JSON envelope on stdout
    — is documented in docs/HARNESSES.md.

    Same "report, don't raise" posture as `run_claude`: setup problems raise
    DispatchError, a failed run comes back as a DispatchResult. No auth
    retry: the auth markers describe `claude`'s own failure wording, so a
    retry here would be keyed on text this harness never promised to emit.
    `blocked` is set when the harness says so (`"blocked": true` in its
    JSON) or from the shared markers, so an agent that reports an exhausted
    quota or an unreachable GitHub in the same words still stops an
    overnight batch.
    """
    spec = mode_spec if mode_spec is not None else MODE_SPECS.get(mode)
    if spec is None:
        raise DispatchError(f"unknown mode: {mode} (no mode_spec given and no fixed entry)")
    _check_permission_mode(spec)
    check_harness_ready(mode, config)
    dirs = add_dirs or []

    env = dict(os.environ)
    env[MODE_ENV] = mode.value
    env[SPEC_ENV] = json.dumps(_spec_payload(mode, spec, dirs))
    env[TIMEOUT_ENV] = str(timeout)
    if model:
        env[MODEL_ENV] = model
    else:
        env.pop(MODEL_ENV, None)

    before = _tree_snapshot(cwd, run_fn) if mode is Mode.REPORT else None

    start = time.monotonic()
    try:
        proc = run_fn(
            list(config.command),
            input=prompt,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return DispatchResult(
            ok=False,
            result_text="",
            raw_stdout=_text(e.stdout),
            stderr=_text(e.stderr) + f"\ntimed out after {timeout}s",
            exit_code=None,
            duration_ms=int((time.monotonic() - start) * 1000),
            cost_usd=None,
            session_id=None,
            permission_denials=[],
            is_error=True,
            timed_out=True,
        )
    duration_ms = int((time.monotonic() - start) * 1000)

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and "result" in parsed:
        result_text = str(parsed.get("result") or "")
        is_error = bool(parsed.get("is_error"))
        cost = parsed.get("total_cost_usd")
        session_id = parsed.get("session_id")
        denials = parsed.get("permission_denials") or []
        # A harness's own failure wording (a local model server that's
        # down, say) can't be anticipated by the shared markers, so it may
        # declare the failure device-global itself.
        declared_blocked = bool(parsed.get("blocked"))
    else:
        # Plain text is a valid answer: the whole of stdout is the result.
        result_text, is_error, cost, session_id, denials = stdout.strip(), False, None, None, []
        declared_blocked = False

    ok = proc.returncode == 0 and not is_error
    failure_reason = ""
    if before is not None and _tree_snapshot(cwd, run_fn) != before:
        # The structural ceiling `--tools Read,Grep,Glob` gives report mode
        # on Claude Code doesn't exist here, so it is checked after the fact
        # instead: a report run that changed the clone is a failed run.
        ok, is_error = False, True
        failure_reason = "report-mode dispatch modified the target clone (HEAD or working tree changed)"
        stderr += f"\n{failure_reason}"

    return DispatchResult(
        ok=ok,
        result_text=result_text,
        raw_stdout=stdout,
        stderr=stderr,
        exit_code=proc.returncode,
        duration_ms=duration_ms,
        cost_usd=cost,
        session_id=session_id,
        permission_denials=denials,
        is_error=is_error,
        blocked=(not ok) and (declared_blocked or is_device_global_failure(result_text, stderr)),
        failure_reason=failure_reason,
        # Optional in the contract: a command that prints Claude Code's
        # `usage` object gets its tokens counted; one that doesn't, None.
        **usage_tokens(parsed),
    )


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value
