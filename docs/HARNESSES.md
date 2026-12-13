# Agent harnesses

gardener chooses the work: which repo, which mode, which prompt, whether
a merge is allowed. A separate **agent** does it. By default that agent is
Claude Code (`claude -p`), exactly as it was before harnesses existed. The
`command` harness hands the same job to any program you name instead, for
example a local-model runtime such as [Orket](https://github.com/McElyea/Orket)
on hardware that can serve a capable model.

| Harness | Selected by | Dispatches | Safety enforcement |
|---|---|---|---|
| `claude-code` (default) | nothing set, or `GARDENER_HARNESS=claude-code` | `claude -p` with the mode's `--tools`/`--permission-mode`/`--allowedTools` | Structural, by Claude Code itself. See [SAFETY.md](SAFETY.md) |
| `command` | `GARDENER_HARNESS=command` + `GARDENER_HARNESS_COMMAND` | your command, in the target clone | Report mode is checked after the run. Every other mode is refused unless you opt in (see below) |
| `anthropic-endpoint` | a [routing file](#provider-routing) provider with `"harness": "anthropic-endpoint"` | `claude -p`, exactly as `claude-code`, pointed at any Anthropic-compatible endpoint through its environment | The same as `claude-code`: it *is* Claude Code. See [Pick your provider](#pick-your-provider) |

## Configuration

Each setting is read from the environment first, then from the same
`notify.env` file alerting uses (`~/.local/state/gardener/notify.env`, or
under `$GARDENER_STATE_DIR`), so a cron/Task Scheduler run is configured
the same way.

| Setting | Meaning |
|---|---|
| `GARDENER_HARNESS` | `claude-code` (default) or `command`. Any other value is an error, never a silent fall back to Claude |
| `GARDENER_HARNESS_COMMAND` | The command to run, split like a shell would split it (`shlex`) but never run through a shell. Required for `command` |
| `GARDENER_HARNESS_ALLOW_UNSCOPED` | Modes the `command` harness may run beyond report: a comma-separated list (`implement,file-issue`), or `1`/`true`/`yes`/`on`/`all` for every mode, `tend` included. `0`, `false`, `no`, `off` or `none` means none, as does leaving it unset. A blank value counts as unset, so a `notify.env` entry still applies. An unknown mode name is an error. See [Safety](#safety) |
| `GARDENER_HARNESS_MODEL` | Default model for every dispatch on either harness, when `--model` isn't passed. Passed to `claude --model`, or to the command under the same name |
| `GARDENER_CLAUDE_BIN` | Path or name of the Claude Code executable (default `claude` on `PATH`). It may be a wrapper that points Claude Code at another model provider: if that wrapper exits `75` (`EX_TEMPFAIL`) without printing a JSON result, gardener treats the run as `blocked`, so an `overnight` batch stops and retries the remaining repos next run |
| `GARDENER_ALIGN_TIMEOUT` | Seconds an `align` run may take, any mode (default 1800). `--timeout` wins |
| `GARDENER_TEND_TIMEOUT` | Seconds a `tend` run may take (default 2700). `--timeout` on `tend` or `overnight` wins. `overnight` also uses it as its per-repo budget headroom |
| `GARDENER_CREATE_DEV_LOOP_TIMEOUT` | Seconds the create-dev-loop step before a first `tend` may take (default 900) |
| `GARDENER_CLAUDE_LEAN` | `claude-code` only. On (default) starts each run with a smaller opening request ([Lean dispatch](#lean-dispatch)); `0`/`false`/`no`/`off`/`none` builds the argv exactly as before it existed. `1`, `true`, `yes`, `on` and `all` leave it on. A blank value counts as unset, so a `notify.env` entry still applies. Any other value is an error |

The model and timeout settings apply to Claude Code too. A slower local
model usually needs longer timeouts than the defaults, which were sized
for Claude Code. A timeout that isn't a positive whole number is an error.

```bash
export GARDENER_HARNESS=command
export GARDENER_HARNESS_COMMAND="python3 /path/to/gardener/examples/harnesses/ollama_report_agent.py"
export OLLAMA_MODEL=qwen2.5-coder:32b
gardener align --repo owner/repo
```

`gardener doctor` checks for the configured command (or
`GARDENER_CLAUDE_BIN`) instead of `claude`, and reports a misconfigured
harness as an error.

## Lean dispatch

Every turn of a run resends its opening context, so whatever Claude Code
loads before gardener's prompt is paid for again on each turn. By default
(`GARDENER_CLAUDE_LEAN`), a `claude-code` run starts without what a
gardener run never uses. Tool scoping is untouched: `--tools`,
`--permission-mode` and `--allowedTools` are built exactly as without it.

| Flag | Modes | What it drops |
|---|---|---|
| `--setting-sources project,local` | all | The operator's user settings: their CLAUDE.md, user-level hooks and permission rules, skills and commands. The clone's own CLAUDE.md and `.claude/settings.json` still load. Login is not a setting source and keeps working |
| `--disable-slash-commands` | all but tend | Any skill or command expansion. It also removes the `Skill` tool, built-in skills included, so `tend` (whose one pre-approved skill is the built-in `code-review`) doesn't get it; with user settings dropped its listing holds only Claude Code's built-in skills and the clone's own |
| `--settings` `autoMemoryEnabled: false` | all | The auto-memory instructions |
| `--settings` `skillListingMaxDescChars: 1` | all | Skill descriptions in the listing (names stay; `tend` may only call `code-review`, which its prompt names) |
| `--settings` `claudeMdExcludes` | all | Every CLAUDE.md above the clone and the user one. Claude Code walks up from the working directory, so a clone under `$HOME` would otherwise load `~/.claude/CLAUDE.md` as the project's |

Everything else in user settings stops applying too, such as a default
`model`, an `env` block, user hooks (a `PreToolUse` guard, a `Stop`
hook) and `apiKeyHelper`: use `GARDENER_HARNESS_MODEL`, or a
`GARDENER_CLAUDE_BIN` wrapper that sets what you need, or the clone's own
`.claude/settings.json`, or turn lean off. MCP servers were never loaded
(`--strict-mcp-config` is passed for every mode). Separately from lean,
every mode with `Bash` that isn't merge-eligible gets a `--disallowedTools`
deny rule for the merge command, because a user-level allow rule would
otherwise pre-approve it ([SAFETY.md](SAFETY.md#merge-allow-list-mechanics));
with lean on no user rule is loaded, so it is defence in depth.
`--bare` is not used: it never reads OAuth credentials, so a subscription
login would stop working.

### Dev-loop commands (`tend`, `create-dev-loop`)

These two prompts name a command on a line of their own: `/<slug>-dev-loop`
for `tend`, `/create-dev-loop` for its bootstrap. Claude Code only expands
a slash command when the prompt starts with one, and gardener's prompts
start with the headless preamble, so that line was never expanded (measured:
the command text was absent from the request). Runs loaded their
instructions by calling the `Skill` tool with the command's name, which
only works with user commands loaded. Under lean, gardener does the
lookup itself and puts the command's text in the prompt in place of that
line:

- **Where it looks**, in Claude Code's order: `~/.claude/skills/<name>/SKILL.md`,
  `~/.claude/commands/<name>.md`, then the clone's own
  `.claude/skills/<name>/SKILL.md` and `.claude/commands/<name>.md`.
  A symlink is followed; a broken one counts as missing.
- **What it sends**: the file without its YAML frontmatter (`description`,
  `disable-model-invocation`, `allowed-tools`, `model` and the like only
  mean something to Claude Code's own command loader, so a command's
  `allowed-tools` grants nothing here), with `$ARGUMENTS`/`$ARGUMENTS[n]`
  substituted (empty: gardener passes none) and, for a skill,
  `${CLAUDE_SKILL_DIR}` set. A shell injection in the command text
  (an exclamation mark before a backticked command) is left as text, never
  run. A command marked `disable-model-invocation: true` is inlined like
  any other.
- **How it's sent**: on stdin (`claude -p` with no prompt argument). A
  dev-loop runs past 100 KB, close to Linux's 128 KiB limit on one
  command-line argument. Every other prompt stays on the command line.
- **When it's missing**: the run is not started. gardener fails it with
  `cannot inline the prompt's command: /<name> not found (looked in: ...)`,
  naming each path, and the `GARDENER_CLAUDE_LEAN=0` opt-out. `tend`
  already runs `create-dev-loop` first when the dev-loop is missing, and
  counts a user skill (`~/.claude/skills/<slug>-dev-loop/SKILL.md`) as
  present as well as a user command.

`GARDENER_CLAUDE_LEAN=0` restores the old behaviour for these modes too:
user settings load, the prompt carries the bare `/<name>` line on the
command line, and the run fetches its instructions through the `Skill` tool.

Measured with Claude Code 2.1.337 against a localhost stand-in for the
Messages API (`ANTHROPIC_BASE_URL` pointed at a server that records each
request body and answers "ok"), from a clone under `$HOME/.cache`, logged
in with OAuth, on a machine with a ~2.5 KB user CLAUDE.md and a few dozen
user skills. Characters are the `system` + `tools` + `messages` of the
first request; tokens are characters / 4:

| Mode | Before | Lean | Saved per turn |
|---|---|---|---|
| report | 24,427 | 19,619 | 4,808 chars (~1,200 tokens, 20%) |
| implement | 25,179 | 20,375 | 4,804 chars (~1,200 tokens, 19%) |
| file-issue | 23,506 | 18,702 | 4,804 chars (~1,200 tokens, 20%) |
| create-dev-loop | 24,171 | 19,367 | 4,804 chars (~1,200 tokens, 20%) |
| tend | 47,006 | 23,957 | 23,049 chars (~5,800 tokens, 49%) |

How much it saves depends on the machine: a bigger user CLAUDE.md or more
installed skills saves more. Every request in the lean runs still carried
the OAuth bearer token, and every run answered. (These rows used a one-line
test prompt, before `tend` and `create-dev-loop` had their commands inlined.)

With the real `tend` prompt and a 58 KB dev-loop, the same setup (the
stand-in answered the first request with the `Skill` call a run used to
make, so the old profiles' second request is where the run first has its
instructions):

| Profile | First request | Request with the dev-loop loaded | Requests to get there |
|---|---|---|---|
| Lean off | 51,906 | 111,315 | 2 |
| Lean, user settings kept (before) | 28,577 | 87,986 | 2 |
| Lean, command inlined (now) | 86,695 | 86,695 | 1 |

The first request grows because the instructions now arrive in it, not on
turn two; the context every later turn resends is 1,291 chars smaller than
before (24,620 smaller than lean off), and the `Skill` round trip is gone.
`Skill(code-review)` still ran (measured the same way). `create-dev-loop`'s
first request went from 24,354 to 111,500 chars for the same reason: an
85 KB command that the run, which has no `Skill` tool, previously had no
way to load other than reading the file itself.

## Token accounting

Each run records the token counts Claude Code's JSON result reports
(`usage`: input, output, cache reads, cache writes), as four columns added
to the `runs` table. A `command` harness may print the same `usage` object
(see the contract above); without one the counts are recorded as unknown.
Where a single number is needed (`gardener status`, the dashboard, budgets,
`overnight --max-tokens`) it is **input + output + cache writes**. Cache
reads are shown but not counted: they re-read context an earlier turn
already paid to write, cost a tenth of an input token, and in a long run
add up to millions, which would swamp every other number.

## The command contract

For each dispatch gardener runs `GARDENER_HARNESS_COMMAND` once and waits
for it to exit, killing it after the mode's timeout (see the settings
above).

**Input**

- **Working directory:** the target repo's cached clone.
- **stdin:** the full prompt, the same text Claude Code would get.
- **Environment:** gardener's own environment, plus:

| Variable | Contents |
|---|---|
| `GARDENER_HARNESS_MODE` | `report`, `implement`, `file-issue`, `create-dev-loop`, or `tend` |
| `GARDENER_HARNESS_SPEC` | JSON: the mode's `tools`, `permission_mode`, `allowed_tools` (Claude Code's pattern syntax, e.g. `Bash(git *)`), `add_dirs`, and `merge_allowed` |
| `GARDENER_HARNESS_MODEL` | `--model`, else the `GARDENER_HARNESS_MODEL` setting; unset when neither is given |
| `GARDENER_HARNESS_TIMEOUT` | seconds gardener will wait before killing the command |

`merge_allowed` is `true` only when both `--allow-merge` was passed and
the repo is on the merge allow-list: the same rule that decides whether
`Bash(gh pr merge *)` reaches Claude Code.

**Output**

- **Exit code:** `0` means the run completed. Anything else is a failed
  run.
- **stdout:** either plain text, which becomes the run's result, or a JSON
  object shaped like `claude --output-format json`:

```json
{
  "result": "the answer gardener records and summarizes",
  "is_error": false,
  "session_id": "anything that identifies the run on your side",
  "total_cost_usd": 0,
  "permission_denials": [],
  "blocked": false,
  "usage": {"input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
}
```

Only `result` is required. `session_id` is stored where Claude Code's
session id would be, so put something there you can find the run by
later (an Orket run id, a ledger path). `usage` is optional: each count
present as a non-negative whole number is recorded with the run (see
"Token accounting" below), and a missing one is recorded as unknown.

Some failures say nothing about the repo and will hit every repo in an
`overnight` batch the same way: a model server that's down, a missing
model, an exhausted quota. Set `"blocked": true` on such a failure and the
batch stops there without advancing its resume cursor, so the repos it
didn't reach are retried next run. A failed run whose text matches
gardener's own usage-limit or GitHub-unreachable wording
(`dispatch.is_device_global_failure`) is treated the same way. `blocked`
is ignored on a successful run.

## Safety

Everything in [SAFETY.md](SAFETY.md) describes Claude Code's own tool
scoping, which gardener *enforces* by building the `claude` argv itself.
gardener does not control a `command` harness's process, so it can only
*hand over* the same spec in `GARDENER_HARNESS_SPEC`. That changes what is
guaranteed:

- **`bypassPermissions` stays unreachable.** The same runtime check runs
  before either harness dispatches.
- **Report mode runs without opt-in, and is checked after the fact.**
  gardener records the clone's `HEAD` and `git status --porcelain` before
  the run and compares them after. A run that changed either is recorded
  as failed. That catches edits and commits in the clone. It cannot see
  side effects elsewhere, such as an API call to GitHub, so a report-mode
  command must still be one you trust not to make them.
- **Every other mode is refused** unless it is listed in
  `GARDENER_HARNESS_ALLOW_UNSCOPED` (or that is set to `1` for all of
  them). Listing a mode is your statement that the command enforces
  `GARDENER_HARNESS_SPEC` for it: only the listed tools, only the allowed
  command patterns, no `gh pr merge` unless `merge_allowed` is true.
  gardener cannot verify that. Opting in per mode lets you, say, allow
  `file-issue` without allowing `tend`. `overnight` runs `tend`, plus
  `create-dev-loop` for a repo with no dev-loop skill yet; it checks `tend`
  once before the batch starts and aborts with an alert rather than
  failing every garden repo.

The merge allow-list, the per-repo lock, orphaned-PR recovery, run
history, alerting and the hub work the same on both harnesses. What does
not carry over: auth-failure retries (they match Claude Code's own error
wording), live transcript discovery (`gardener tail-transcript` reads
Claude Code's transcript files), and `create-dev-loop` bootstrap
producing a Claude Code skill (a `tend` on the `command` harness still
needs that skill to exist, or an agent that can read
`~/local-skills/<slug>-dev-loop/` itself).

## Provider routing

Optional, and off unless a routing file exists. Design and evidence:
[rfcs/provider-routing.md](rfcs/provider-routing.md). With one, each run
goes to the cheapest **provider** trusted with that mode at that repo's
size, and **escalates** to the next one when it fails. A provider is a
harness plus what it points at: Claude Code on the subscription, Claude
Code pointed at any Anthropic-compatible endpoint (a metered API key, a
self-hosted model server, a translating proxy; see
[Pick your provider](#pick-your-provider)), Claude Code through a wrapper
script, a `command` harness.

The routing file is `routing.json` in the state directory
(`~/.local/state/gardener/`, or under `$GARDENER_STATE_DIR`), or wherever
`GARDENER_ROUTING` points. It is hand-edited JSON like `garden.json`:

```json
{
  "providers": {
    "claude-sub": {"harness": "claude-code", "cost": "subscription", "concurrency": 2,
                   "context_tokens": 200000, "modes": ["*"]},
    "local-gpu":   {"harness": "claude-code", "claude_bin": "/path/to/claude-local",
                   "cost": "free", "local": true, "concurrency": 1, "context_tokens": 65536,
                   "modes": ["report"], "max_tier": "M",
                   "health_url": "http://gpu-host:8799/health"}
  },
  "rules": [
    {"modes": ["report"], "tiers": ["S", "M"], "providers": ["local-gpu", "claude-sub"]},
    {"modes": ["*"], "tiers": ["*"], "providers": ["claude-sub"]}
  ],
  "repos": {
    "owner/huge-repo": {"tier": "L"},
    "owner/private-repo": {"local_only": true}
  }
}
```

| Key | Meaning |
|---|---|
| `providers.<name>.harness` | `claude-code` (default), `command` or `anthropic-endpoint` (its keys are in [Pick your provider](#pick-your-provider)); `claude_bin`, `command` and `model` are the same as `GARDENER_CLAUDE_BIN`, `GARDENER_HARNESS_COMMAND` and `GARDENER_HARNESS_MODEL` for this provider. A provider with no `model` passes none (an explicit `--model` still wins). A key the provider's harness doesn't take (`claude_bin` on a `command` provider, a typo) is rejected |
| `cost` | `free`, `subscription` (default) or `metered`; anything else is rejected. A `free` provider's runs are recorded with no cost (below) |
| `local` | `true` if it runs on hardware you control (default `false`). A `local_only` repo only ever goes to these. Must be a JSON `true`/`false`: a string such as `"false"` is rejected, not read as true |
| `concurrency` | Most simultaneous runs this provider gets from one gardener process (default 1; a positive whole number) |
| `context_tokens` | Its context window (default 200000; a positive whole number). It's skipped for a repo whose estimated size is over `context_multiple` (default 8) times this. An `anthropic-endpoint` provider also hands it to Claude Code as `CLAUDE_CODE_MAX_CONTEXT_TOKENS` |
| `modes` | Modes it's trusted with (`*` for all). Set from evidence: `gardener eval <provider>` ([EVAL.md](EVAL.md)) runs graded tasks against it and prints what they support |
| `max_tier` | Largest repo tier it's trusted with: `S`, `M` or `L` (default). `gardener eval` gives evidence for S and M |
| `health_url` | Optional. Probed before each run (3 s). Unreachable, `{"ok": false}` or `{"paused": true}` skips it |
| `rules` | First rule matching (mode, tier) gives the ordered provider list. A rule's `modes` and `tiers` default to `["*"]`. A run no rule (or repo override) matches is refused |
| `repos.<owner/name>` | `tier` (override the profile), `providers` (pin a list), `local_only` (`true`/`false`) |
| `tier_tokens` | Tier bounds in estimated tokens (default `{"S": 60000, "M": 400000}`) |
| `context_multiple` | How many times its `context_tokens` a repo's estimated size may be before a provider is skipped (default 8) |
| `escalate_on` | Which of `blocked`, `timeout`, `tempfail` (exit 75), `error` move a run to the next provider (default all four) |
| `providers.<name>.budget` | Optional caps, e.g. `{"runs_per_day": 20, "tokens_per_week": 5000000}`. Keys are `runs` or `tokens`, `_per_`, `hour`, `day` or `week`; values positive whole numbers. See [Budgets](#budgets) |

Every list (`modes`, `tiers`, `providers`, `escalate_on`) must be a JSON list of strings; a bare string is rejected rather than split into letters. A value of the wrong type anywhere is an `error: routing file: ...` naming the key, not a traceback.

**How a run is routed.** `run_agent` profiles the clone (text files outside
build/vendor directories, about 4 bytes per token) into tier S, M or L,
takes the matching rule's providers, and drops any that aren't trusted
with the mode, are below the tier, aren't local for a `local_only` repo,
are too small for the repo, are over their budget, can't run here (the
readiness check below), or fail their health check. It runs the first one left. A blocked, timed-out,
exit-75 or failed run moves to the next. A report that ran and found gaps
is an answer, not a failure. Each step is logged to stderr
(`gardener: routing: ...`).

**Refusal.** If no provider is left, the run is refused: recorded as an
`error` whose summary starts `routing refused this run` and lists why each
provider was skipped. It never falls back to a provider the policy didn't
name, so a `local_only` repo is never sent to a cloud provider.

**What's recorded.** Each run row gains `provider` and `escalated_from`
(`name:trigger` for each earlier attempt, e.g. `local-gpu:tempfail`); both
are empty with routing off. `gardener status` shows a provider column when
any listed run has one, Discord alerts add a `provider:` line, and the hub
carries both fields. The cost of a `free` provider's run is recorded as
unknown, not Claude Code's figure: Claude Code prices every run as if a
Claude model served it, so a run through a local model reports a price
nobody paid. Only the final attempt's cost, duration and tokens are recorded.

**Concurrency.** Each attempt holds a slot of its provider's
`concurrency`, so `overnight --concurrency 2` never sends two runs at once
to a one-at-a-time provider; the second waits for the slot. `overnight`
also plans its batches from each repo's cached clone so that two repos
expected on such a provider land in different batches. The slots count
runs in one gardener process only: a manual `align` started during
`overnight` is not counted against them.

**Safety.** Routing only chooses between harness configurations. Every
attempt goes through the same `run_agent` path, `MODE_SPECS` and
`bypassPermissions` check as an unrouted run. A routing file can't set
`unscoped_modes`: a `command` provider may run modes beyond report only
when `GARDENER_HARNESS_ALLOW_UNSCOPED` lists them, and otherwise is skipped
for those modes (the readiness check), whichever harness
`GARDENER_HARNESS` names. A routing file that carries anything that looks
like a credential (`api_key`, `token`, `secret`, ...) is rejected; keys stay
in the environment, and an `anthropic-endpoint` provider names the variable
that holds its key (`api_key_env`). An invalid routing file fails the run
(and stops `overnight` before its batch), never silently turns routing off.
With routing on, `overnight`'s pre-flight checks that at least one provider
trusted with `tend` can run here, instead of checking `GARDENER_HARNESS`.

### Budgets

A provider's `budget` is checked before each run against this device's
run history: the runs recorded under that provider in the rolling window
(the last hour, 24 hours or 7 days, ending now), and their tokens (input +
output + cache writes, see [Token accounting](#token-accounting)). Every
outcome counts, failures included. A provider at or over any of its limits
is skipped like an unhealthy one, with the reason logged
(`gardener: routing: skipped cheap: budget exhausted: 20 runs in the last
day (budget runs_per_day = 20)`), and the run goes to the next provider.

If that leaves no provider, the run is refused (above) and also marked
`blocked`: being out of budget is "not now", like an exhausted usage
window, so `overnight` stops its batch and keeps its resume cursor instead
of failing the rest of the garden one repo at a time.

Limits worth knowing:

- Budgets are soft. They are checked when a run starts, so runs started
  together (`overnight --concurrency`) can each pass the check and go over
  by up to the provider's `concurrency`.
- Only the attempt that answered is recorded: an attempt that escalated
  away is not counted against its provider.
- The history is this device's own. Two devices sharing one account each
  count only their own runs.
- Runs with routing off record no provider and never count toward one.

`overnight --max-runs` and `--max-tokens` are simpler caps that work
without routing ([USAGE.md's "Spending limits"](USAGE.md#spending-limits)).

`gardener route --repo owner/name [--mode report]` explains a decision
without dispatching anything (see [USAGE.md](USAGE.md#provider-routing)).

### Evidence for `modes` and `max_tier`

`gardener eval <provider>` runs a fixed set of three graded tasks (a
report, an S-tier edit, an M-tier edit) against one provider in throwaway
local repos, grades them mechanically (answers, unit tests, diff scope),
writes an evidence file under `<state>/evals/`, and prints the
`modes`/`max_tier` the evidence supports beside what the routing file says.
It never writes `routing.json`, and refuses a `subscription` or `metered`
provider without `--spend-quota`. See [EVAL.md](EVAL.md).

## Pick your provider

### Quickstart

Routing is off until a `routing.json` exists in the state directory
(`~/.local/state/gardener/routing.json`, or under `$GARDENER_STATE_DIR`,
or wherever `GARDENER_ROUTING` points). Each file below is complete: copy
one, check it with `gardener route --repo owner/name`, and widen `modes`
and `max_tier` only once a provider has earned it. A file needs at least
one provider and a rule naming it; a rule with no `modes` or `tiers`
matches everything. [Provider routing](#provider-routing) has every key.

**Claude Code on your subscription.** The same runs as with no routing
file, now with a name, a concurrency limit and an optional
[budget](#budgets):

```json
{
  "providers": {
    "claude": {"harness": "claude-code", "cost": "subscription", "concurrency": 2,
               "budget": {"runs_per_day": 40}}
  },
  "rules": [{"providers": ["claude"]}]
}
```

**The metered Anthropic API** (`anthropic-endpoint`). Export the key under
the name the file gives (`export ANTHROPIC_API_KEY_GARDENER=...`); the
file never holds the key:

```json
{
  "providers": {
    "claude-api": {"harness": "anthropic-endpoint", "base_url": "https://api.anthropic.com",
                   "api_key_env": "ANTHROPIC_API_KEY_GARDENER", "cost": "metered",
                   "budget": {"tokens_per_day": 2000000}}
  },
  "rules": [{"providers": ["claude-api"]}]
}
```

**A self-hosted model or an Anthropic-compatible proxy**
(`anthropic-endpoint`), such as llama.cpp's `llama-server` or a
translating proxy in front of an OpenAI-style backend. Point `base_url` at
your server's root (not `/v1`), name the variable holding the key it
expects, and set `context_tokens` to the context it actually serves. Here
it takes small report runs, and everything else stays on the subscription:

```json
{
  "providers": {
    "self-hosted": {"harness": "anthropic-endpoint",
                    "base_url": "http://your-model-server.example:8080",
                    "api_key_env": "SELF_HOSTED_KEY", "auth_header": "bearer",
                    "model": "local-coder", "cost": "free", "local": true,
                    "context_tokens": 65536, "modes": ["report"], "max_tier": "M"},
    "claude": {"harness": "claude-code"}
  },
  "rules": [
    {"modes": ["report"], "tiers": ["S", "M"], "providers": ["self-hosted", "claude"]},
    {"providers": ["claude"]}
  ]
}
```

**A `command` harness**, any program speaking [the command
contract](#the-command-contract), here the included Ollama report agent.
A routing file can't let it run anything past report: for that the mode
must also be in `GARDENER_HARNESS_ALLOW_UNSCOPED` ([Safety](#safety)).

```json
{
  "providers": {
    "ollama": {"harness": "command",
               "command": ["python3", "/path/to/gardener/examples/harnesses/ollama_report_agent.py"],
               "cost": "free", "local": true, "context_tokens": 32768, "modes": ["report"]},
    "claude": {"harness": "claude-code"}
  },
  "rules": [
    {"modes": ["report"], "providers": ["ollama", "claude"]},
    {"providers": ["claude"]}
  ]
}
```

**An open-source coding agent for the write modes** (aider, goose).
[RECIPES.md](RECIPES.md) has a wrapper script, a provider entry and a
safety section for each. They enforce none of the mode's scoping, so
write modes stay refused until `GARDENER_HARNESS_ALLOW_UNSCOPED` lists them.

### The `anthropic-endpoint` kind

An `anthropic-endpoint` provider runs Claude Code against anything that
serves the Anthropic Messages API, with no wrapper script: gardener starts
`claude` with the endpoint's settings in its environment. Everything else is
the `claude-code` harness unchanged (the same argv, `MODE_SPECS`, tool
scoping and `bypassPermissions` check), so it may be trusted with write
modes like any Claude Code provider. Whether the model behind it is good
enough for them is a separate question: set `modes` and `max_tier` from
evidence.

| Key | Meaning |
|---|---|
| `base_url` | Required. The endpoint's root, `http://` or `https://`. Claude Code adds `/v1/messages` itself, so a URL ending in `/v1` is rejected, as is one carrying credentials, a query or a fragment |
| `api_key_env` | Required. The **name** of the environment variable holding the key, never the key itself. A routing file holds no secrets |
| `auth_header` | `x-api-key` (default; Claude Code's `ANTHROPIC_API_KEY`), which the Anthropic API expects, or `bearer` (`Authorization: Bearer`, Claude Code's `ANTHROPIC_AUTH_TOKEN`), which many proxies expect |
| `model` | The model id to request. Passed as `--model` and as every Claude Code model-alias variable (`ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`/`_SONNET_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL`), so no request asks the endpoint for a Claude model it doesn't serve. Unset leaves Claude Code's defaults, which only suit the Anthropic API |
| `small_model` | Optional model for Claude Code's background requests (`ANTHROPIC_DEFAULT_HAIKU_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`). Defaults to `model` |
| `claude_bin` | Optional, as for `claude-code` |

The provider's `context_tokens` becomes `CLAUDE_CODE_MAX_CONTEXT_TOKENS`,
which Claude Code uses as the window of a model id it doesn't recognise
(every self-hosted one); without it, Claude Code guesses and compacts at the
wrong time. Set it to the context the server actually serves.

**How the environment is built.** For each run gardener starts from its own
environment, drops every inherited `ANTHROPIC_*` variable and every other
setting that selects credentials, a cloud provider or a model
(`CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR`,
`CLAUDE_CODE_USE_BEDROCK`/`_VERTEX`/`_FOUNDRY`, `CLAUDE_CODE_SUBAGENT_MODEL`,
`CLAUDE_CODE_MAX_CONTEXT_TOKENS`), then sets `ANTHROPIC_BASE_URL`, the key,
the model variables and the context window. Other settings, such as
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` for a provider that should make
no other calls, pass through from gardener's environment.

**The subscription login is never used in its place.** Without a key,
Claude Code would fall back to your Claude subscription and send that login
to the configured URL. So a provider whose key variable is unset or empty is
skipped by the readiness check (`skipped gpu: $GPU_KEY is not set ...`), and
a run is refused rather than started without one. The key is read when
`claude` starts and goes only into its environment: never into argv, a run
record, the hub, an alert or an error message, which name the variable
instead.

**A rejected key fails fast.** When the endpoint refuses the key (HTTP 401),
the run ends at once as `blocked`, with a reason that names the variable
(`failed to authenticate to the endpoint http://gpu-host:8080: it rejected
the key in $GPU_KEY ...`). It skips the subscription's auth retries (30, 120
and 300 s apart): those wait out an OAuth token refresh, and a wait never
fixes a wrong key. With routing, `blocked` is in the default `escalate_on`,
so the job moves straight to the next provider; with no provider left,
`overnight` stops its batch without advancing the resume cursor, as for any
device-wide failure, instead of failing every repo with its own alert.
Claude Code also retries failed requests itself, a 401 included (ten times,
about three minutes, by default), so gardener starts it with
`CLAUDE_CODE_MAX_RETRIES=2` for an endpoint run: a wrong key costs a few
seconds and a brief blip is still retried. Set `CLAUDE_CODE_MAX_RETRIES` in
gardener's environment to choose another count.

Escalation, health probes, concurrency and cost work as for any provider.
`health_url` is optional; `llama-server`'s `/health` already answers the
[health contract](#provider-routing) (2xx when a model is loaded).

### The Anthropic API (metered)

```json
"claude-api": {"harness": "anthropic-endpoint", "base_url": "https://api.anthropic.com",
               "api_key_env": "ANTHROPIC_API_KEY_GARDENER", "cost": "metered",
               "concurrency": 2, "modes": ["*"]}
```

With no `model`, Claude Code picks its usual default and knows its window.
Its reported cost is a real price here, so keep `cost: "metered"` (not
`free`) and the run records keep it.

### A self-hosted model with llama.cpp's `llama-server`

`llama-server` serves the Anthropic Messages API (`/v1/messages`) itself.
Start it with a key (`--api-key "$GPU_KEY"`) and a context at least as large
as `context_tokens` (`-c 65536`), then:

```json
"gpu": {"harness": "anthropic-endpoint", "base_url": "http://gpu-host:8080",
        "api_key_env": "GPU_KEY", "auth_header": "bearer", "model": "local-coder",
        "cost": "free", "local": true, "concurrency": 1, "context_tokens": 65536,
        "modes": ["report"], "max_tier": "M", "health_url": "http://gpu-host:8080/health"}
```

`model` only labels the requests for a single-model server; with several
models behind it (a router), it picks one. Even a server without
`--api-key` needs `api_key_env` to name a set variable (any value), so that
a missing key can never mean "use the subscription".

### An OpenAI-only backend through a translating proxy (LiteLLM)

A backend that only speaks the OpenAI chat API (vLLM, Ollama's OpenAI
route, a hosted service) can sit behind a proxy that translates the
Anthropic Messages API, such as [LiteLLM](https://docs.litellm.ai/)'s proxy
server. Map a model name to the backend in the proxy's config, start it
with a master key, and point the provider at the proxy:

```json
"proxy": {"harness": "anthropic-endpoint", "base_url": "http://gpu-host:4000",
          "api_key_env": "LITELLM_KEY", "auth_header": "bearer", "model": "local-coder",
          "cost": "free", "local": true, "context_tokens": 32768, "modes": ["report"]}
```

How well Claude Code's tool calls survive the translation depends on the
proxy and the model; check a provider with a report run (`gardener align`)
before trusting it with more.

## Recipes

### Ollama, report mode (included)

[`examples/harnesses/ollama_report_agent.py`](../examples/harnesses/ollama_report_agent.py)
is a minimal, stdlib-only reference implementation of the contract. It
sends the prompt plus a bounded snapshot of the clone (tracked-file list,
the head of `README.md` and `CLAUDE.md`) to a local Ollama model and
returns the answer. It gives the model no tools and refuses every mode
but report. It is configured entirely through the environment:
`OLLAMA_MODEL` (or `GARDENER_HARNESS_MODEL`), `OLLAMA_HOST`,
`OLLAMA_NUM_CTX` (Ollama's default context window is small enough to cut
off gardener's prompt, so set this), and `OLLAMA_AGENT_MAX_FILES`,
`OLLAMA_AGENT_MAX_DOC_BYTES` and `OLLAMA_AGENT_DOCS` for the size and
contents of the snapshot. An unreachable server is reported as
`"blocked": true`. It shows the plumbing working end to end; how useful the
audit is depends entirely on the model, and a model that can only see a
snapshot will miss what it cannot see.

### Orket

Orket governs local-model agents: a model proposes an action, and Orket
decides whether it is allowed, asks for approval where its policy says
to, runs it, and records it in a hash-chained ledger. That makes it the
natural place to enforce `GARDENER_HARNESS_SPEC` for the write modes, which
is what `GARDENER_HARNESS_ALLOW_UNSCOPED` asks for.

Two Orket recipes exist. Both serve report mode only and refuse every other
mode.

#### Orket's governed harness (Orket 0.8.1+)

Orket ships
[`examples/gardener_harness/`](https://github.com/McElyea/Orket/tree/main/examples/gardener_harness),
adapted from
[McElyea/Orket#2](https://github.com/McElyea/Orket/pull/2). Each dispatch
becomes one governed `orket agent run`:
- Orket's `structured_report.v1` verifier checks report delivery and source
  references;
- the run's evidence is retained for `orket agent inspect` and `replay`.

Install Orket's `governed-report` example extension into an Orket project
first (see that example's README), then:

```bash
GARDENER_HARNESS=command
GARDENER_HARNESS_COMMAND="/path/to/orket-venv/bin/python /path/to/Orket/examples/gardener_harness/gardener_harness.py"
GARDENER_HARNESS_MODEL=<exact model your provider serves>
ORKET_GARDENER_CATALOG=/path/to/project/.orket/durable/config/extensions_catalog.json
ORKET_GARDENER_PROVIDER_BASE_URL=http://127.0.0.1:8080/v1   # llama.cpp, the default provider
```

It reads only committed Git content. **Both the target clone and the
conventions repo must be clean.** It also includes every tracked file of each
extra directory. With its default limits (16 KiB per file, 64 KiB in all,
8,192 input tokens), a large conventions repo is refused before the model
runs, not truncated. Either point `align` at a compact variant of the rubric
with `GARDENER_CONVENTIONS_SUBDIR` (see the README's "Compact conventions"),
or, since Orket 0.8.2, raise the limits. That takes both the submission
settings (`ORKET_GARDENER_MAX_INPUT_TOKENS`, `_MAX_FILE_BYTES`,
`_MAX_SNAPSHOT_BYTES`) and the host profile's context budget (an operator
copy of the profile registry via `ORKET_LOCAL_PROMPT_PROFILE_REGISTRY_PATH`).
Its own README has the details. Since Orket 0.8.7 that README is a full
installation and upgrade guide for gardener. It gives 30,000 input plus 2,048
output tokens with a 32,768-token profile as a starting point for Ollama.

For Ollama, set `ORKET_GARDENER_PROVIDER=ollama` and the native base URL
(no `/v1`). Since 0.8.2 Orket sends an explicit `num_ctx` (input plus output
budget) with truncation disabled, so a server-wide `OLLAMA_CONTEXT_LENGTH`
is no longer needed. That needs Ollama 0.24.0 or later.

Since Orket 0.8.4:
- **Delivery bar:** a delivered report must have a summary starting with
  `GARDENER_SUMMARY:` and a findings section. A title-only or template
  report is refused.
- **Inputs:** an input over 64 KiB reaches the model instead of failing.
- **Timeouts:** a timed-out run is closed as failed, and its run ID is in
  the error.

The [integration suite](INTEGRATION_TESTS.md#orket) has an Orket tier.
It checks:
- the refusals listed above;
- that a delivered report is governed and replayable;
- on 0.8.4+, each of those three fixes.

#### `gardener-orket-extension` (headless)

[Stephenson-Software/gardener-orket-extension](https://github.com/Stephenson-Software/gardener-orket-extension),
built from Orket's extension template, is a lighter alternative:
- `orket-extension gardener` sends one request to a running Orket host's
  generic runtime API (`python server.py`);
- it returns the report only if every citation in it refers to a supplied
  source.

It needs no extension installation and no clean repositories, and keeps no
durable run record beyond gardener's own. Configure it with
`GARDENER_HARNESS_COMMAND="/path/to/venv/bin/orket-extension gardener"` and
the host's `EXTENSION_HOST_API_KEY`; its README lists the rest.

Since Orket 0.8.3, the host refuses a prompt that may not fit its prompt
profile, with `E_MODEL_INPUT_BUDGET`. Gardener's prompt does not fit the
packaged 8,192-token profile, so start the host with a larger one; the
extension's README explains how.

#### What was verified

On one machine (Ollama `llama3.2:3b`, 2 GB GPU), with gardener 0.3.0:

- **Extension:** delivered a cited report once, in 105 s. It refused another
  run as unsourced, and a third timed out in the host's model call.
- **Orket's harness:** refused gardener's real conventions repo as over
  budget. With a minimal conventions repo, it refused the report because
  Ollama's default 4096-token context truncated the prompt. Its llama.cpp
  default was not tested.

So both paths are wired end to end and fail safely. On Orket 0.8.2, 0.8.4 and
0.8.8, `qwen2.5:7b` on the same machine delivered a mostly correct report
through Orket's harness ([orket-0.8.2](verification/orket-0.8.2.md),
[orket-0.8.4](verification/orket-0.8.4.md),
[orket-0.8.8](verification/orket-0.8.8.md)). `llama3.2:3b` has not delivered
a useful one through either path. Details for the extension are in its
`docs/verification.md`.

**Write modes are not served** by either recipe. Enforcing
`GARDENER_HARNESS_SPEC` for them would need an effect-capable Orket workload
and approval flow, which hasn't been built.
