# Safety model

gardener never invokes `claude` with `bypassPermissions` or any
equivalent auto-approve-everything mode, for any mode, under any flag
combination — this is enforced in `dispatch.py` (`_build_invocation`
raises rather than silently proceeding if it's ever reached), mirroring
the same posture as another local Claude-dispatch endpoint used
elsewhere, which hard-rejects `bypassPermissions` server-side the same
way.

Beyond that floor, each mode is built from three independently-confirmed
layers (see the full writeup in `dispatch.py`'s module docstring):

1. **`--tools`** is a hard allow-list of which tool *types* exist in the
   session at all — report mode gets only `Read,Grep,Glob`. Confirmed
   directly: a session given that tool list has no Write/Edit/Bash object
   to call, not merely one that's denied.
2. **`--permission-mode default`** for implement/file-issue — every tool
   call needs approval, and headless mode has no human to give it, so
   anything not pre-approved is auto-denied (confirmed directly, and
   logged back via the JSON result's `permission_denials`). `acceptEdits`
   was tried and rejected: it auto-approved a Bash call that was
   deliberately left unscoped, defeating the point.
3. **`--allowedTools`** pre-approves narrow patterns (`Bash(git *)`,
   the `gh pr` verbs create/edit/view/list/diff/checks for implement, never
   `gh pr merge`; `Bash(gh issue *)` only, no Edit/Write at
   all, for file-issue) so only those specific commands run without a
   human.

`--strict-mcp-config` (with no `--mcp-config`) is passed for every mode,
so a dispatched run never inherits whatever MCP servers (Gmail, Drive,
Calendar, ...) happen to be configured for the invoking user.

The invoking user's own permission allow rules (`~/.claude/settings.json`)
are merged into what `--allowedTools` pre-approves. Confirmed against a
localhost stand-in for the API that answered with one `Bash` call: with a
user-level allow rule for that command and `--allowedTools "Bash(git *)"`,
the command ran with no denial; without the rule, or with
`--setting-sources project,local`, it was denied. Two things follow:

- Every mode whose spec has `Bash` but not `Bash(gh pr merge *)` also gets
  `--disallowedTools "Bash(gh pr merge *)"`. A deny rule beats any allow
  rule (confirmed the same way), so a user who allows merges for their own
  interactive work can't hand that to a dispatched run.
- The lean profile (`GARDENER_CLAUDE_LEAN`, on by default) loads only
  project and local settings for every mode, `tend` and `create-dev-loop`
  included, so no user-level allow rule (or user hook) reaches any lean
  run. Those two modes used to need user settings for their dev-loop
  command; gardener now reads the command file itself and puts its text
  in the prompt. An inlined command's frontmatter is dropped, so its
  `allowed-tools` grants nothing: gardener's `--allowedTools` is the
  whole grant. The `gh pr merge` deny rule above stays as defence in
  depth, and is what still protects a run with `GARDENER_CLAUDE_LEAN=0`,
  which loads user settings again for every mode. The target clone's own
  `.claude/settings.json` still loads, as it always has. See
  [HARNESSES.md's "Lean dispatch"](HARNESSES.md#lean-dispatch).

Everything above is how gardener scopes **Claude Code**, the default
agent harness. On the `command` harness gardener hands the same spec to a
program it doesn't control, so the guarantees differ: the
`bypassPermissions` check still runs, report runs are checked afterward
for changes to the clone, and every other mode is refused without
a mode listed in `GARDENER_HARNESS_ALLOW_UNSCOPED`. See [HARNESSES.md](HARNESSES.md#safety).

With [provider routing](HARNESSES.md#provider-routing) on, routing only
chooses between harness configurations: every attempt goes through the
same `run_agent` path and `MODE_SPECS`. An `anthropic-endpoint` provider
is Claude Code with the same argv, so everything above applies to it
unchanged; only its environment points it at another endpoint.

`gardener eval` ([EVAL.md](EVAL.md)) dispatches its edit tasks as `tend`
with `EVAL_EDIT_SPEC`, defined beside `MODE_SPECS` in `dispatch.py`: a
strict subset of `tend`'s tools with no `gh` and no Skill, run in a
throwaway local repo with no remote. A test asserts the subset.

## `tend` mode, and the headless "ask the user" problem

Every `<slug>-dev-loop` skill `tend` might dispatch is written to *stop and
ask a human* (via the `AskUserQuestion` tool) before merging or taking a
destructive action — real, observed behavior in every dev-loop skill on
this machine. Dispatched headlessly by `gardener tend`, nobody is there to
answer. This was confirmed by hand (2026-07-18, Claude Code CLI 2.1.214)
before being relied on, the same standard the rest of this safety model is
held to — full transcript-level detail lives in `dispatch.py`'s module
docstring; the short version:

- **`AskUserQuestion` is not present at all in a headless `-p` session, by
  default** — a session given `--tools default` (every built-in tool) was
  asked to list every tool available to it, direct or deferred; it wasn't
  in either list. `tend` never needs to add it to a `--tools` allow-list to
  exclude it — it's already absent before gardener does anything.
- **Without it, a session doesn't hang or fabricate an answer** — told
  (mirroring a real dev-loop's merge-confirmation language) to get human
  sign-off via `AskUserQuestion` before merging, a session with no such
  tool returned cleanly in 22s explaining it had no way to ask and would
  not proceed or invent a substitute. `tend`'s dispatched prompt still
  states this explicitly (`dev_loop.py`'s `HEADLESS_SAFETY_PREAMBLE`)
  rather than relying on that being the default every time: leave whatever
  was safely completed in place, and end with one line starting
  `DECISION NEEDED:` naming what's needed and by whom.
- **Build caches outside the checkout (`~/.m2`, `~/.gradle`) stay out of
  the session's file-tool scope.** `--add-dir` scopes `Read`/`Grep`/`Glob`
  to the target checkout, so a Java tend that may run `mvn` cannot `Read`
  what that build resolved into `~/.m2` (observed as a denial in an
  overnight run, [#100](https://github.com/Stephenson-Software/gardener/issues/100)).
  Scope is not widened for it: the shared preamble says the caches can be
  read only through the build tool itself, so a run doesn't spend turns
  discovering the denial. The sentence names directories, not a build
  command, so it holds for `create-dev-loop` too.
- **`Agent` and `ScheduleWakeup`** (used by a normal dev-loop cycle to fan
  out a review subagent and poll for its result) **are present by default
  and are excluded from `tend` mode's `--tools` the same structural way**
  — confirmed live: a session scoped to `tend`'s actual tool list reported
  back exactly that list, no Agent/ScheduleWakeup/AskUserQuestion/
  ToolSearch/ReportFindings among them. The dispatched prompt tells the
  run to perform any review step inline instead.
- **`gh pr merge` is never reachable via a broad `Bash(gh pr *)` pattern**
  in any mode — confirmed live that such a pattern *does* let `gh pr merge`
  execute. `align --implement` granted one until 0.4.6 and relied on its
  prompt alone; it now lists its `gh pr` verbs, and a live probe confirmed
  `gh pr merge` is denied.
  `tend` enumerates specific non-merge `gh pr` subcommands instead and adds
  `Bash(gh pr merge *)` only per the merge allow-list below.
- **`gh pr review` and `gh api` are absent on purpose, so a dispatched run
  posts its self-review as a plain PR comment.** Every dev-loop skill tells
  its review phase to POST a real Review object (`gh api
  repos/<owner>/<repo>/pulls/<n>/reviews`, or `gh pr review --comment`);
  both are denied under `tend`, observed live (see
  [#40](https://github.com/dmccoystephenson/gardener/issues/40)). They stay
  denied because `gh pr review *` also spells `gh pr review --approve` — a
  session approving its own PR could satisfy a branch-protection approval
  requirement, which is exactly the human gate this model preserves — and
  because `gh api *` is a wildcard over the whole GitHub API, including
  merges and repo settings. The trade is a review without anchored inline
  comments; `dev_loop.py`'s `build_tend_prompt` covers it by telling the
  dispatched run up front to post via `gh pr comment` with each inline
  finding folded in as a `path:line` note, rather than letting every run
  rediscover the denial. It lives in that per-dispatch block rather than
  the `HEADLESS_SAFETY_PREAMBLE` both prompts share because `create-dev-loop`
  mode isn't granted `gh pr comment` either — a shared preamble must never
  name a command only one mode can actually run.

## Merge allow-list mechanics

`gardener tend --allow-merge` only ever results in `Bash(gh pr merge *)`
being added to the dispatched session's `--allowedTools` when BOTH
`--allow-merge` was passed AND the target repo is present in
`merge_allowlist.py`'s local JSON list (`gardener allowlist add`). Either
alone leaves the pattern out of the argv gardener builds entirely — under
`--permission-mode default` with nobody to approve an unlisted tool call,
an attempted `gh pr merge` in that case is auto-denied the same way any
other out-of-scope Bash call is (confirmed general mechanism, see point 2
in the layer list above) — not merely discouraged in the prompt. Since a
user-level allow rule could otherwise still pre-approve it, a run that isn't
merge-eligible is also passed `--disallowedTools "Bash(gh pr merge *)"`
(see above).

A third condition can only turn merge off, never on: if gardener can't
establish who wrote the repo's open issues and PRs
(`outside_text.fetch_trusted` returns None), the run is dispatched with
merge eligibility off and no open items listed. See
[Usage](USAGE.md#open-items-written-by-outsiders)'s "Open items written by
outsiders".

## Why synchronous dispatch, not `--bg`

Some dashboards use `claude --bg` because they're answering an HTTP
request that can't hang open. `gardener align` is invoked from a terminal
or cron and can reasonably block until Claude finishes, so it uses
`claude -p` (headless "run once, print, exit" mode) instead — one
subprocess call, full output captured synchronously via
`--output-format json`, a meaningful exit code, nothing left running in
the background after the command returns. This is what makes
`gardener align`'s output pipeable and scriptable in a way `--bg` isn't.
