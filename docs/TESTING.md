# Testing

See also [CONTRIBUTING.md](../CONTRIBUTING.md) for how to propose a change
and branch naming.

## Automated Tests

Linux/macOS:

    PYTHONPATH=. python3 -m unittest discover -s tests -v

Windows (PowerShell):

    $env:PYTHONPATH = "."; python -m unittest discover -s tests -v

Inside a headless `gardener tend` dispatch of this repo, use the bare form
instead:

    python3 -m unittest discover -s tests -v

The prefixed form is refused there ("requires approval", which headlessly
means denied): `dispatch.py`'s `TEND_BASE_ALLOWED_TOOLS` grants
`Bash(python3 *)`, which matches on a command's leading tokens, and a
leading `PYTHONPATH=.` assignment is not `python3`. The bare form is
equivalent for this repo — `python3 -m` already puts the current directory
on `sys.path`, and `gardener/` is a flat package at the repo root — so it
discovers and runs the same tests. CI keeps the prefixed form.

`tests/test_routing.py` covers the provider routing package
(`gardener/routing/`, docs/rfcs/provider-routing.md) layer by layer. The
core and `RoutingService` run against a fake for each port, with no
patching: routing-file validation (including that a routing file can never
widen a `command` harness's unscoped modes, that a new provider kind
plugs in without core changes, that a value of the wrong type anywhere is
a `RoutingError` rather than a stray `ValueError`/`TypeError` or a silent
misreading such as `"local": "false"` counting as local, and that every
routing file shown in docs/HARNESSES.md still parses), rule matching, per-repo
tier/provider/`local_only` overrides, context and tier filters, readiness
before health, a paused provider being skipped, per-provider budgets
(`budget` parsing and its rejected shapes, an exhausted runs or tokens
limit skipping the provider with a `budget exhausted` reason before
readiness and health are asked, each window queried once, a provider with
no budget never asking the `UsageLedger`, no candidate rather than a
default when every provider is exhausted), escalation through
tempfail/timeout/blocked with slots held and the observer told, and refusal
with no candidates. Each production adapter is checked against its port
(the HTTP health contract, the filesystem profiler and tiers on temp
directories, `routing.json` including a missing file meaning routing is
off, stderr lines). Architecture tests fail if `model`, `core` or `ports`
import `adapters`/`service`, or if a port or adapter file holds more than
one class. It never touches the network or invokes `claude`. It also
parses and rejects `anthropic-endpoint` providers (missing `base_url` or
`api_key_env`, a `/v1` or credential-carrying URL, a pasted key in
`api_key_env`, an unknown `auth_header`) and checks that the kind builds a
Claude Code `HarnessConfig` that keeps the operator's settings, and that
the other kinds never carry an endpoint over.

`tests/test_endpoint.py` covers `gardener/endpoint.py`: the environment
Claude Code is started with for an endpoint (base URL, the key under
`ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` only, every model-alias
variable, `CLAUDE_CODE_MAX_CONTEXT_TOKENS`), every inherited `ANTHROPIC_*`
and other credential or backend selector dropped, a missing or blank key
refused rather than falling back to the subscription, Claude Code's own
retries capped at `CLAUDE_CODE_MAX_RETRIES=2` unless the operator set it, URL
and variable-name validation, and that the key never appears in a repr,
description or error. A rejected key (Claude Code's verbatim wording for each
`auth_header`, recorded against a localhost stub answering 401) ends
`run_claude` after one spawn with no sleep, `blocked`, and a reason naming
the variable; the subscription still retries the same failure with its
backoff, and an ordinary endpoint failure is left as it was.

`tests/test_provider_eval.py` covers `gardener eval` (`provider_eval.py`,
[EVAL.md](EVAL.md)). No test calls a model: each agent run is a fake runner
passed to `run_eval`, or a patched `dispatch.run_agent` under the
production `DispatchRunner`, so every task still goes through the real
`RoutingService` (readiness, health, budget, slots). The fakes solve tasks
by editing the sandbox, which also checks the fixtures themselves: both
edit fixtures fail as shipped and pass with the reference fix inside their
scope and line budget, the report's expected answers are computed from the
fixture's own files, and each fixture profiles at its tier under the
default and a custom `tier_tokens`. Grading: a correct provider passes all
three and earns `report`/`tend` at M; a wrong answer, a missing or
malformed `GARDENER_EVAL` line, a report that writes, an edit to `tests/`,
a misreported `files_changed`, failing unit tests, an oversized diff, a
write beside the repo, a failed or timed-out run each fail with a reason
and stop the eval; a blocked run is `inconclusive`; an M failure caps the
tier at S. Routing: the eval config lifts `modes`/`max_tier` and
escalation for one provider without touching the original, the provider's
own harness config is used, a `command` provider without the `tend`
opt-in has its edits `skipped`, an exhausted budget skips without
spawning, and a tier mismatch is `skipped`. `EVAL_EDIT_SPEC` is a strict
subset of `tend_mode_spec(False)` with no `gh` or Skill. The evidence file's
path and keys, and the printed suggestion. The CLI: a `subscription`
provider is refused without `--spend-quota` (no run, no file), runs with
it, a `free` one needs no flag, `routing.json` is byte-identical
afterwards, partial evidence exits 1, unknown providers, a missing routing
file and a non-empty `--keep` exit 2, and a paused health probe skips.

`tests/test_harness_recipes.py` covers the coding-agent recipes
([RECIPES.md](RECIPES.md)): `examples/harnesses/aider_agent.py` and
`goose_agent.py`, each run for real through `dispatch.run_command_harness`
with fake `aider`, `goose` and `gh` scripts first on `PATH` (they record
their argv, environment and stdin) and a loopback HTTP server standing in for
the model endpoint. It asserts the exact argv and environment each wrapper
builds; aider's branch, push and `gh pr create` (never `gh pr merge`, even
with a merge-eligible spec) and its cache cleaned out of the clone; goose's
`gh` shim passing only the spec's `gh` subcommands, and `tend`'s dev-loop
command inlined into its stdin; exit 75 with `blocked` (routing trigger
`tempfail`) for an unreachable endpoint, a rejected or missing key, or a
missing agent binary, with the key never echoed; exit 1 for an agent's
non-zero exit, for aider making no commits, for a `file-issue` run that
changed the clone, and for an agent still running at gardener's timeout less
the wrapper's reserve (its child process killed, and the wrapper reporting
before gardener would have to kill it); exit 2 for modes a wrapper doesn't
serve and for a clone with its own `.aider.conf.yml` or `.env`; and that
without `GARDENER_HARNESS_ALLOW_UNSCOPED` gardener refuses `implement` and
`file-issue` before either wrapper starts. Linux only (shebang fakes,
`/proc`). No real agent, model or GitHub is involved.

`tests/test_routing_wiring.py` covers routing wired into gardener, with
`_run_in_process_group` (or `run_agent`/`run_claude`) mocked and the health
check patched. `run_agent`: with a repo but no routing file the dispatched
argv and result are identical to an unrouted call, and without a repo a
routing file is ignored; a small report goes to the free provider and is
recorded with no cost; exit 75 escalates to the next provider and records
`escalated_from`; a paused provider, or one whose binary is missing, is
skipped; a run no provider may take comes back as a refused failed result
without dispatching; write modes keep their `ModeSpec`; a `command`
provider gets `tend` only through the operator's
`GARDENER_HARNESS_ALLOW_UNSCOPED`; an invalid routing file is a
`DispatchError`; credential-looking keys are rejected.
An `anthropic-endpoint` provider reaches `_run_in_process_group` with the
same argv as Claude Code (its `--model`, the mode's permission mode) and the
endpoint only in `env`, with ambient tokens dropped; with its key variable
unset it is skipped by readiness (no spawn, no health probe) and the run
goes to the next provider; exit 75 escalates as for any provider;
`check_harness_ready` names the variable, not the key; a key that
disappears before spawn fails without spawning; and a rejected key (401)
escalates to the next provider as `gpu:blocked` with no backoff sleep.
`check_routing_ready` passes when one trusted provider can run and names
each one otherwise. Concurrency: a `concurrency: 1` provider holds the
second of two threads at its slot until the first finishes, two slots let
two run at once, and a slot is released when a run raises.
`overnight.batch_repos_by_provider` equals `batch_repos` with no caps,
never puts two repos planned for a cap-1 provider in one batch, and never
reorders; `cmd_overnight` uses it only with a routing file and
`--concurrency` > 1, and stops before its batch on an invalid routing
file. Budgets against the real run history: a provider over `runs_per_day`
is skipped and the next one runs, every provider over budget is refused
*and* `blocked` (the signal `overnight` stops its batch on), with the
reason `cli._reason_for_text` gives (which `_blocking_reason` uses) naming
the budget, cache reads don't count toward a
token budget, and a routed result carries its token usage.
Provenance: `provider`/`escalated_from` round-trip through sqlite
and the hub wire format, an older db gains the columns with its rows
intact, a push without them is still accepted, `cmd_align` passes the repo
to `run_agent` and records and alerts the provider, a refused run is
recorded as an `error` naming the refusal, and `gardener status` shows a
provider column only when a listed run was routed. `gardener route`
parses with `report` as its default mode, says routing is off without a
file, explains from `--path` or the cached clone, and fails cleanly when
there's no clone. It has the same environment fence as `test_cli.py`.

A passing run ends with `OK`. `tests/test_dispatch.py` mocks
`_run_in_process_group` (the one call `claude` goes through) and never
actually invokes `claude`. It covers both halves
of the `bypassPermissions` posture, which are separate things: that no
entry in `MODE_SPECS` configures a forbidden or unrecognized permission
mode (the *table*), and that `_build_invocation` actually raises
`DispatchError` when handed a `ModeSpec` that does (the *check*). The
second is not implied by the first — delete the two `raise DispatchError`
lines and every table-level test still passes, since they assert about the
data the check defends rather than about the check firing. That check is
reachable in practice, not just in theory: `_build_invocation` accepts a
`mode_spec` override and `tend_mode_spec()` builds one at runtime rather
than reading it from the table. A fourth test pins that a *valid* override
still builds, so the guard can't be over-broad. Coverage also includes the
device-wide failure classification and retry policy (each of
`looks_like_auth_failure`/`looks_like_usage_limit`/`looks_like_network_failure`
matched against the *verbatim* text of a real recorded failure rather than
paraphrased, that `is_device_global_failure` covers all three while ordinary
build/test failures trip none of them, that the bare `could not determine
default branch` wrapper the network class always arrives inside is
deliberately *not* enough to classify on its own, that the retry stops as
soon as auth recovers and gives up once the backoff is exhausted, and that a
usage limit is flagged blocked but never retried), always with `sleep_fn`
injected so no test actually sleeps. The lean profile is covered too:
tool scoping (`--tools`, `--permission-mode`, `--allowedTools`,
`--disallowedTools`) is identical with it on and off for every mode, and
every mode gets `--setting-sources project,local` (a lean `tend` argv
never names the `user` source, merge-eligible or not), every mode but
`tend` gets `--disable-slash-commands` (it would take away `tend`'s
`Skill(code-review)`), a lean `tend`/`create-dev-loop` prompt has its
`/<command>` line inlined and goes on stdin while lean off sends the old
argv, a missing command is a `DispatchError` naming every place looked in
and the `GARDENER_CLAUDE_LEAN=0` opt-out, the `--settings` JSON
turns auto-memory off and excludes only CLAUDE.md files outside the clone,
`GARDENER_CLAUDE_LEAN` defaults on and rejects unknown values with an
error naming every accepted spelling, and its row and
`GARDENER_HARNESS_ALLOW_UNSCOPED`'s in `docs/HARNESSES.md`'s settings
table each name every on/off spelling `dispatch.py` accepts, on
the side (on or off) it actually means;
every mode
with `Bash` but not the merge pattern gets the `gh pr merge` deny rule,
lean on or off, while a merge-eligible `tend` gets no deny rule and keeps
the merge pattern in `--allowedTools`; an `align` prompt is never inlined;
and token usage is read from the JSON result (and a `command` harness's
optional `usage`), with a missing or malformed `usage` recorded as unknown
rather than failing the run; `tests/test_state.py`
also pins the `GARDENER_STATE_DIR` contract across every module that
resolves it — `state.py`, `garden.py`, `merge_allowlist.py`,
`overnight.py`, `notify.py`, `run_log.py`, `repo_lock.py`, and
`sessions.py` all resolve it through the one `state.default_state_dir`
helper, and one test asserts all nine helpers land under the override and another that they all fall back to
`~/.local/state/gardener`, filenames asserted verbatim so a rename that
would orphan a deployed box's on-disk state is caught too. Its token-accounting tests
round-trip the four token columns, add them to a pre-routing db without
touching its rows (readers on the unmigrated db still work: the session
reports 0 and each day no count at all), sum counted tokens (cache reads
excluded) per session and per day, assert a day on which no run reported
usage has no count while a reported 0 stays 0, and pin
`provider_usage`: only that provider, only inside the window, a run with no
usage still counted as a run.
`TestDeviceIdentityMigration` builds a db with the pre-RFC-0007 schema
verbatim and asserts the migration adds `run_uuid`/`device`/`pushed_at`
without changing any existing row, gives legacy rows deterministic uuids,
leaves a *reader* on an unmigrated db working and the db untouched, and
that recency is the timestamp rather than the insertion order. It otherwise
uses a real sqlite3 file in a tmp dir (including `daily_stats`' per-day
rollup — grouping, newest-first ordering, the `days` limit, and null
`cost_usd`/`duration_ms` not poisoning the sums; `session_stats`'
`errors_detail` carrying the session's error rows alongside the count;
and `_connect`'s read path, whose assertions are deliberately scoped to
what was *measured* rather than to the lock contention issue #121
originally claimed — with the table already present `CREATE TABLE IF NOT
EXISTS` is a no-op that takes no write lock, so the one case the
parameter actually changes is a db with no `runs` table yet while another
connection holds RESERVED; `repo_stats`' all-time
per-repo aggregates — that every value in `state.KNOWN_OUTCOMES` is
classified as either a success or an error rather than falling silently
between the two, that a successful `align --implement`/`--file-issue` run
and a `created_incomplete` bootstrap all count as successes, that a later
`error` never overwrites `last_success`, that `last_outcome` breaks a
same-second timestamp tie by row id, and that `errors_since_success` — the
one non-all-time field, which the plot's leaf litter is drawn from — counts
only a repo's own errors after its newest success, or all of them if it has
none). `session_stats` — the
newest-contiguous-burst window the dashboard's headline panel is scoped to
— is covered there too, on the boundary rather than the arithmetic: that a
previous night's runs are excluded, that the gap threshold is exact at the
edge and injectable, that unbroken sub-threshold activity is still capped
at the maximum span (measured back from the newest run, so a chain of runs
can't grow into a multi-day window), that a session spans every repo rather
than one, and that an unreadable timestamp ends the session instead of
silently folding two nights together. `latest_success_at` — what
`find_orphaned_pr` tells a handed-off PR from an interrupted one by — is
covered for taking the newest *timestamp* rather than the newest row, and
for ignoring errored runs, other repos, other modes and unparseable
timestamps. `tests/test_cli.py` covers argument
parsing (including `repo_arg`, the `type=` callable that rejects a
malformed `--repo` as a usage error at parse time on `align`/`tend`/
`allowlist add`/`garden add`, while `allowlist remove`/`garden remove`/
`status --repo` deliberately still accept one; and `positive_seconds`,
which rejects a zero or negative `--timeout` the same way on `align`/
`tend`/`overnight`/`score`, and `positive_hours`, which rejects a zero,
negative or `nan` `overnight --hours`, and `digest_hours`, which rejects
those plus `inf` or any window too large for `hub.digest`'s date
arithmetic on `hub digest --hours`, and `positive_count`, which rejects a
zero or negative `status --limit` or `score --limit`, and
`concurrency_arg`, which rejects a zero or negative `overnight
--concurrency` (formerly clamped to 1 silently), and `non_negative_count`,
which rejects a negative `overnight --rescore-limit` or
`--broken-first-limit` while still accepting `0`, and
`stale_days_arg`, which rejects a negative `score --stale-days` or one
too large for `parpt.repos_needing_score`'s cutoff arithmetic while still
accepting `0`, and `grace_seconds`, which rejects a negative, `nan` or
`inf` `stop -t/--time` while still accepting `0`, and `port_arg`, which
rejects a `dashboard`/`hub serve` `--port` outside 1-65535, and
`city_width`/`city_height`, which reject a `hub city-still` `--width`
outside 320-4096 or `--height` outside 180-4096 with a one-line usage
error naming the range (formerly `choices=range(...)`, whose error
listed every allowed number), and `signal_arg`, which rejects a `kill -s/--signal` that is not a real,
deliverable signal — `0`, an out-of-range number, or a `signal` module
attribute such as `_DFL` — through the same `_parse_signal` that
`cmd_kill` still calls itself), the coupling between the
parser and `docs/USAGE.md` (every long flag argparse actually *shows* must
appear in the command reference — flags declared `help=argparse.SUPPRESS`,
i.e. the path/state overrides and the `--random-seed` test hook, are
exempt, and a second test asserts those stay suppressed so un-hiding one
tightens the requirement instead of silently widening the exemption),
`clone_or_refresh_target_repo`'s pre-flight guards (a malformed `--repo`
rejected before any subprocess runs, a missing `gh` reported as such rather
than as a confusing subprocess failure, a failed clone surfacing `gh`'s
stderr, and — the one that matters most — a cache directory whose `origin`
doesn't match the requested repo being *refused* rather than re-pointed, so
a dispatch can't be aimed at the wrong working tree under the right repo's
name), `_default_branch_name`'s success and both failure shapes (a nonzero
exit, and `gh` exiting 0 having printed nothing — whose wrapper wording is
pinned here because `dispatch.py`'s device-global classifier deliberately
does *not* match it), `current_branch`'s `main` fallback on empty output,
prompt templating, the
coupling between `Mode`'s values and `state.KNOWN_OUTCOMES` (a successful
run records `mode.value` verbatim as its outcome, so a new `Mode` that
isn't a known outcome would go uncounted in `repo_stats`),
`_notify_run`'s severity mapping (mocking the
notifier, not `state.Run` construction), `cmd_align` and `cmd_tend` with
clone/dispatch mocked (mode selection, `state.record_run`/`_notify_run`
wiring, and exit codes), `cmd_status`'s own rendering (empty-history
message, header/row formatting, long-summary truncation, a tokens column only when some listed run
reported usage, over a real sqlite3 tmp-dir db), `cmd_tail_transcript`/`cmd_dashboard`'s argparse
wiring and thin pass-through behavior (path/follow forwarded to
`transcript.print_transcript`; port fallback and `state_dir` forwarded to
`dashboard.find_free_port`/`run_server`), `cmd_allowlist` and `cmd_garden`
(their structurally-identical list/add/remove branches, over the merge
allow-list and the garden respectively, plus the membership alert each
real change fires with `gardener.cli.notify.default_notifier` patched:
`allowlist add` at WARNING, every other change at INFO with the new list
size in the message, silence for a no-op or `list`, and a raising notifier
leaving the exit code 0 and the change written), `fetch_open_issue_count`/`fetch_issue_counts`
(the `issue-count` strategy's `gh`-calling side) with `_run` mocked the
same way `find_orphaned_pr`'s own tests are — those also run against a
real tmp-dir sqlite3 db for the hand-off filter (a marked PR created before
the repo's newest successful `tend` is not an orphan, an errored `tend` or
another repo's run doesn't count as that, a newer interrupted PR is still
found past an older handed-off one, and an unreadable db falls back to the
marker alone; `test_hub.py`'s `TestOrphanCheckConsultsHub` covers the
hub half against a loopback hub: another device's later hand-off hides the
PR, the later of the local and hub answers wins either way round, and an
unreachable or refusing hub falls back to local with one `NOTE`), and `cmd_overnight` with
`_dispatch_tend` itself mocked — including its `--concurrency` batching
(one test asserts every repo in a `ThreadPoolExecutor`-dispatched batch
still gets attempted regardless of completion order, another asserts
`concurrency=1` never touches `ThreadPoolExecutor` at all, and a third
feeds `cmd_overnight`'s real captured stderr through
`dashboard.parse_batch_progress` so the two log shapes it emits — `N/T`
sequential and `N-M/T` concurrent — can't drift away from the regex the
dashboard reads them with), the same drift guard applied to its
`overnight starting` header (real captured stderr through the real
`dashboard.parse_overnight_start`, across all three strategies, since
`cmd_overnight` prints that header from two branches and it is the only
place the run's time budget is stated at all), the same drift guard applied to
`_dispatch_tend`'s own progress markers (the *real* function's captured
stderr fed through the *real* `dashboard.parse_in_progress`, down each of
its four return paths plus a `KeyboardInterrupt`, with the notifier silent
so the no-webhook case is what's actually asserted), the denial reporting
both dispatch paths print (`format_denial`/`denial_report_lines` directly —
that an entry which isn't the expected `{"tool_name", "tool_input"}` dict
degrades to `str()` rather than raising, since that structure comes from
`claude`'s output and gardener doesn't own it; that duplicates collapse and
the overflow becomes a count; and that newlines are collapsed, asserted by
feeding a denied command containing a verbatim `gardener: tending ...`
marker through `dashboard.parse_in_progress` and getting nothing back —
plus, through the real `cmd_align`/`_dispatch_tend`, that the denials are
printed *before* the NOTE whose "see denials above" refers to them, which
is the whole of issue #99), and its
`--strategy` selection (`issue-count` with `fetch_issue_counts` mocked,
`random` with an injected `--random-seed` for a deterministic shuffle, both
asserting the repo-name-keyed resume cursor advances correctly across two
invocations without disturbing round-robin's own `next_index` in the same
cursor file) and its device-wide abort behavior (that an auth failure, a
usage limit, and a pre-dispatch GitHub outage each stop the run rather than
dispatching the rest of the garden, that the cursor keeps the progress made
before the failure but never advances past the repo that hit it — asserted
for both the positional round-robin cursor and the name-keyed strategy
cursor — that a dedicated ERROR notification fires alongside the batch
summary naming the specific class rather than always saying "authenticate",
that a failing notifier doesn't crash the run, and that an *ordinary*
per-repo error still does not abort the batch or hold the cursor —
`_blocking_reason`'s three named failure-class branches and its generic
fallback, and `_first_blocked_index`'s cursor-advance distance, are also
pinned directly, independent of `cmd_overnight`, in `TestBlockingReason`/
`TestFirstBlockedIndex`), its handling of a repo skipped for a held
per-repo lock (`TestCmdOvernightLockSkip`: the batch is not aborted, the
name-keyed cursor leaves the repo for the next run, the summary lists it
as skipped rather than errored with no extra alert, and — through the real
`_dispatch_one_for_overnight` with only `repo_lock.repo_lock` faked — that
`TendResult.locked` reaches `RepoOutcome.locked` with no run recorded and
no notification fired; the `cmd_align`/`cmd_tend` lock tests assert the
same no-record/no-alert rule and the nonzero exit at their own level), its
tolerance of a failed cursor write (`TestCmdOvernightCursorWriteFailure`:
`write_cursor`/`write_attempted` raising `OSError` is logged as non-fatal
and every remaining repo is still dispatched, and a write that fails once
is covered by the next batch's successful write — asserted under a
simulated kill so the post-loop write can't mask a lost per-batch one),
and
its cursor durability under a kill (a `BaseException` raised from the
mocked dispatch, which `_dispatch_one_for_overnight`'s `except Exception`
deliberately doesn't catch, so `cmd_overnight`'s post-loop code never runs
— the closest a unit test gets to this device's real task-swipe kill, and
what distinguishes per-batch persistence from the write-once-at-the-end
version that lost a whole run's progress) — and,
where the budget/headroom logic specifically is under test,
`time.monotonic` mocked too, so timing assertions never depend on
wall-clock jitter. `tests/test_cli.py` also covers the target-repo refresh's
`git clean` invocation with `_run` mocked (dependency caches excluded via
`-e`, build outputs and nested git repos still cleaned via `-ffdx`, the clean step's longer timeout, and a
failing clean still raising with the full command in the message), and
`main()`'s `log_name` wiring — that `build_parser()` sets it only on the
dispatching subcommands (`align`/`tend`/`overnight`/`score`/`eval`) and leaves it unset on
the read-only ones (`status`/`allowlist`/`garden`/`tail-transcript`/
`dashboard`), and that `main()` itself opens a run log only for the former
(and not for `score --list`, which only reads),
with the command functions and `run_log.tee_stderr` mocked so no test
opens a real log file. `TestSynopsesCoverEveryCommand` asserts that the
usage blocks in `docs/USAGE.md` and `README.md` list every subcommand, and
that USAGE.md's shows each one's visible flags (`hub`, `garden` and
`allowlist` excepted, whose own subcommands it only names);
`tests/test_notify.py` mocks `urllib.request.urlopen` so `DiscordNotifier`
is fully covered — success, a failed POST, and "no webhook configured" —
without ever making a real HTTP call, and covers `load_device_name`'s
precedence (env var, then `notify.env`, then `socket.gethostname()`, then
the `unknown-device` sentinel) with `socket.gethostname` patched, including
the blank-value fall-through at each level and the never-raises
degradations for an unresolvable hostname and an unreadable config file;
two further tests assert that every `Level` carries the device footer
without disturbing the embed's existing fields, and that the device is
resolved once per notifier rather than on every alert. `TestDiscordNotifier`
scopes `GARDENER_STATE_DIR` to a tmp dir for every test in the class,
since constructing a notifier resolves a device name and would otherwise
read the operator's real `notify.env`; one test guards that redirection by
asserting a device name that exists only in the tmp dir.
`tests/test_quota.py` covers the overnight usage pre-flight's pure parts:
`parse_reset_time` against the real reset wordings (bare hour, minutes,
named zone, dated, across New Year, the older epoch form, and unreadable
text giving None), `seconds_to_wait`'s budget rule, and `probe`'s
classification with the runner injected, so it never invokes `claude`.
`test_cli.py`'s `TestOvernightUsagePreflight` drives `cmd_overnight` and
`_overnight_preflight` with the probe, the sleep and the clock injected:
one SKIPPED alert and no dispatch for an unusable subscription, a flaky
probe going ahead, a reset waited out with one PAUSED alert, one ABORTED
alert (and no per-repo FAILED alerts) for a mid-run device-wide failure,
and a mid-run usage limit re-dispatching the repo that hit it. Its
spending caps are driven the same way: `--max-runs 2` stops the night after
two dispatches at concurrency 1 and 3 with the cursor resuming after them,
and `--max-tokens` stops once the runs recorded this run reach the cap
(cache reads not counted), each naming the cap on stderr.
`TestTokenReporting` pins `format_tokens`' units (`?` for unknown) and the
`done in ...` usage summary, including a result without usage. The module
fence patches `quota.probe` to answer "usable" for every other test.
`tests/test_usage.py` covers usage reporting end to end against a
loopback `http.server` started in the test (never the real trace
service): the three
`GARDENER_USAGE_REPORTING_*` settings' precedence (env var, then the same
name in `notify.env` under a tmp `GARDENER_STATE_DIR`, then the built-in
default; a blank value falls through), that the enabled switch fails
closed (in the environment or `notify.env`, only `true/on/yes/1` keeps
reporting on: blank everywhere, a typo or `disabled` is off; a `notify.env`
that exists but cannot be read is off with a stderr warning unless the
environment says on, while endpoint and key fall back to their defaults),
that an opt-out under a near-miss name (`GARDENER_USAGE_REPORTING=off`,
`..._ENABLE=false`, lower-case or hyphenated spellings, `..._DISABLED=true`)
is off and wins over the real switch saying on, while near-miss names that
say on, the endpoint/key settings and other programs' switches in the
environment are not read as an opt-out, that the
`startup` body is exactly `application`/`name`/three tags (`version`,
`service`, `install`) with nothing about the machine or the run in it, that
the installation ID file lives in the state dir and is reused, that
`TRACE_INSTALL_ID` wins over it, and that no opt-out ever creates it, that `stop` right after `start` does
not lose the event (thirty back-to-back start/stop pairs must all
arrive — the vendored client's `close` sends what is still queued before
stopping, which is what makes a millisecond-long run report at all), that a hung
or unreachable server delays `stop` by at most its timeout, and
`cli.main`'s wiring — `status` and `ps -q` each report exactly once with
stdout untouched, `--help` reports nothing, either opt-out sends
nothing, and the client is stopped even when the command raises.
`tests/test_trace_client.py` is the vendored client's own suite (0.5.0),
unchanged apart from its import lines, against the same loopback pattern;
it also covers the client-wide `TRACE_USAGE_REPORTING` / `DO_NOT_TRACK`
opt-out, which `test_usage.py` checks wins over gardener's own setting.
`tests/test_cli.py`'s `setUpModule` fence also sets
`GARDENER_USAGE_REPORTING_ENABLED=false`, since two tests there drive
`main()` directly, and unsets `GARDENER_HUB_URL`, so a hub-configured
device's suite never pushes fixture runs to its real hub (`hub.env` is
covered by the same temp state dir).
`tests/test_heartbeat.py` covers RFC 0010's heartbeats against the same
loopback hub: a beat stored under the token's device; fields the hub does
not name (log tails, transcript text, paths) never stored; invalid beats
refused naming the field; the 16 KiB cap; an out-of-order beat ignored;
live/stale/idle measured in the sender's own interval at each boundary;
the sender's final `ending` beat, the 404 switch-off, one `NOTE` per
session, backoff doubling to its cap, and a snapshot error never raising;
`heartbeat.running` end to end (off with no hub or `0`, an idle row left
after a dispatch, its thread stopped); and `build_snapshot` over a real
log carrying structure but no log text or local path (and its start time
sent as UTC). `TestHubStatusPayload` covers the hub's `/api/status`: `in_progress` as
the union over live devices only (stale and idle excluded), each device's
state, batch and budget under `live_devices`, and a local dashboard's
payload unchanged. The page's per-device rendering has no JS test runner
here; it was verified by rendering a seeded hub with Playwright.
`tests/test_fleetcity.py` covers Fleet City (`/city`, RFC 0026) with a
synthetic fleet from `tests/city_fixture.py` (no real repository name is in
any fixture): the six URLs (the two Strata web kit scripts are the very
same files `/3d` serves), and every `mod._*` function the page or the
kit's `strata-kit.js` calls being in the export list (`fleetcity/build.sh`'s
`KIT_EXPORTS` plus the vendored `build-kit.sh`'s shell exports) and in the
committed glue; the snapshot parser keeping only named fields and refusing a bad
schema or name; the city join (with and without a snapshot, the colour rule
each uses, in-flight from live and stale heartbeats only, glow fading over
six hours, one palette texel per building, a deterministic payload);
buildings inside their districts with no overlaps, and plots that don't move
when a repository is added; the hub refusing `/city` and `/api/city` to an
anonymous caller and to a device token, and, with UserAuth on, sending an
anonymous `/city` to `/login` (303) while `/api/city` is a plain 401; and
`hub city-still` exiting 2 without Strata, refusing a library that isn't
the pinned release, and rendering a real PNG headless when
`GARDENER_STRATA_LIB`/`GARDENER_STRATA_PYTHON` are set (skipped otherwise;
CI's `city-still` job sets them). The page's input, labels and tap-to-pick
at DPR 1, 2 and 3, and a lost and restored context, are verified by
rendering: the kit's smoke test (Strata's `web/kit/testing/smoke.cjs`) runs
against `/city` on a local hub with the synthetic fleet.
`tests/test_fleetweather.py` covers weather over Fleet City (RFC 0032),
with the same synthetic fleet and the flood-shaped series in
`tests/weather_fixture.py`: the cell rules (no events clear, a trickle
drizzle, steady use rain, the FloodGuard rate or any flood event a storm,
ten a second full intensity, errors striking lightning even under a clear
sky); a repository not in the city left out; the `programs.json` parser
(one repository or several, refusing anything not `owner/name`) and a
missing or broken file read as no map; trace's window answer parsed down
to its counts, an answer that isn't a window refused, the read sending the
reader credential to `/api/metrics/window` through a stub opener (never the
network), and every failure a short reason that never contains the
credential, including the `http.client` errors `urlopen` passes through
unwrapped (a garbled status line, a truncated body, a non-numeric port)
and a deeply nested body; the configuration problems `Config.problem` reports; programs
summed onto repositories; the hub's `Forecaster` reading trace at most once
a minute, remembering a failure for that long, and never reading when off;
the `--weather-sample` parser; the real hub's `/api/city` adding no
`weather` when off, one row per building with weather when on, and a clear
sky with the reason when trace is down or there is no map; and `hub
city-still` exiting 2 on a bad or deeply nested sample file and, when Strata's binding is
set up (skipped otherwise, like Fleet City's still test), drawing the flood
as one storm.
`tests/test_garden3d.py` covers the 3D garden's serving side: the `/3d`
URLs and their content types (the `.wasm` really starts with the wasm
magic, and the two Strata web kit scripts are served), nothing else under
`/3d` served, a missing file a 404 rather than an error, the 2D page
linking to it, the hub refusing them without an operator and serving them
with one, that every `mod._*` function the page or the kit's
`strata-kit.js` calls is in the export list (`garden3d/build.sh`'s
`KIT_EXPORTS` plus the vendored `build-kit.sh`'s shell exports) and in the
committed glue, that the served kit scripts are the vendored ones, and that
the vendored kit matches its `SHA256SUMS` and names a full commit in `PIN`,
and that there is one vendored kit (`strata-kit/`) both `garden3d/build.sh`
and `fleetcity/build.sh` build on. For the gardeners it checks that a local payload names its
device and a hub's doesn't, that a heartbeat reaches the hub's
`/api/status` under the token's device name, and that the page reads no
log-text field. The drawing itself is verified by rendering, like the 2D
garden, and CI's `garden3d` job rebuilds the committed engine and fails on
any difference.
`tests/test_hub.py` runs a real hub (`hub.HubHandler` on a loopback port
over a temp store) and a real device store, so every push is the actual
HTTP round trip and the actual inserts. UserAuth is a loopback stub
speaking the contract `hub.UserAuthClient` documents. Its loopback
requests use a 60 s client timeout (`LOOPBACK_TIMEOUT_SECONDS`, patched
over `hub.REQUEST_TIMEOUT_SECONDS`), since a box loaded by a full test run
starved the loopback hub past the production 5 s and failed `hub sync`
with "timed out"; `TestRequestTimeout` pins the production default and
that `_request` reads it at call time. It covers the
device side: `hub.env`/env precedence, the outbox draining oldest first
in batches, the dispatch-path deadline leaving the rest queued, an
unreachable hub never raising and keeping the run queued, recording a run
pushing it through `cli._safe_record_run`, `hub sync` backfilling a
pre-RFC-0007 history and being a no-op the second time, the token counts
round-tripping on the wire while a push without them is still accepted and
a negative, non-numeric or infinite count is refused, and
(`TestUnusableHub`, against a loopback stand-in for a misconfigured proxy)
a scheme-less URL, an unsendable token, a truncated answer, or a 200 that
isn't the JSON object expected all arriving as a `HubError` with the token
and any URL password kept out of it, so `hub sync`, `hub status` and
`status --all-devices` report them rather than a traceback, and a push
counting only uuids from its own batch, so an answer listing others can't
loop it. On the hub side
it covers idempotency (a re-sent batch stores nothing twice), a token
storing every row under its own device name whatever the row claims, an unknown outcome refused and left
queued, a malformed body answered with a 400 rather than a dropped connection
(undecodable bytes, deep nesting, an oversized number, a lone surrogate, an
unhashable slot phase), an unexpected failure answered with a 500, a
non-finite cost refused before it can reach `/api/status` as bare `Infinity`,
the largest accepted numbers leaving `/api/status` working, every
non-`/healthz` route refusing anonymous requests, a device
token reading `/api/v1/` but not the dashboard, the garden as the union of
pushed lists, and `/live` named per-device. `TestServerAuth` covers `serve`
exiting 2 on a missing credential or a malformed device token entry, and
a mis-pasted raw token never appearing in the error. It also covers a
UserAuth URL that could never be requested (no `http://` or `https://`,
no host, a port that is not a number) being refused at start without the
URL, which may hold a password, appearing in the error. `TestMintToken`
covers `cli.device_name_arg`: a `hub token --device` that would not survive
being pasted into the quoted, comma-separated token list is a usage error,
and every accepted name round trips through `ServerAuth.from_env` beside
another entry. `TestDeviceHealth` covers
what only the hub can see, with `now` injected: the 36 h quiet flag and its
boundary, sessions walked per device so two devices' nights don't
interleave, `all_errors` cleared by one success, `/api/v1/devices` naming
the caller's device, `hub devices --json`, and the digest's window, per-device
lines, errored repos, and quiet list; `TestHubStatusCommand` covers `hub
status` matching the hub's count under the token's name and exiting 1 on a
mismatch. For UserAuth sign-in:
redirect to `/login`, cookie attributes, the operator allowlist enforced
both at sign-in *and* on every cookie (a token minted at UserAuth directly
is refused), identical failure pages for a wrong password and an unknown
user, the same page for a UserAuth outage at sign-in with the reason only
on stderr (never the password), one `/session/validate` per cache window, sign-out revoking, and
(`TestUnusableUserAuth`, against the same loopback stand-in for a
misconfigured proxy) a truncated answer, a 200 that isn't a JSON object
(`null` included, which would otherwise read as a refusal), a validate
answer with no `valid` verdict or no usable username, or a URL that can't
make a request all arriving as
`UserAuthUnavailable`, so the page is a 503 that leaves the cookies alone,
with the token and any URL password kept out of the log.
Each security check was mutation-probed: removing it fails a test here.
`tests/test_garden.py` and
`tests/test_overnight.py` cover the garden JSON list and `overnight.py`'s
pure rotation/batching/budget/resume-cursor/outcome-classification logic
with real files in a tmp dir, including `order_by_issue_count` (pure sort
over an already-fetched count mapping), `random_order` (injectable
`random.Random`), `resume_order`/`next_attempted` (the name-keyed
cursor's cycle-completion and reset logic), the `--max-runs`/`--max-tokens`
caps (`cap_stop_reason`, and `cap_batch` cutting a batch short), that the cursor reader never
`stat`s the file before opening it (`Path.exists` patched to raise the
`ENOSYS` from issue #155, with the read still succeeding), and
`build_batch_summary`'s treatment of a lock-skipped `RepoOutcome` (listed
under its own line and headline count, excluded from the attempted and
error totals, never lowering the level, and an all-locked batch reading
as INFO rather than as a total failure); `tests/test_merge_allowlist.py`
covers the merge allow-list's JSON read/write the same way, with a real
file in a tmp dir per test: a missing file reading as an empty list rather
than an error, `add`/`remove` reporting whether they changed anything,
`list_allowed` sorted, the file persisting as a plain JSON array with its
parent directories created, malformed JSON and a non-array document each
raising `ValueError`, and the atomic save's sibling `.tmp` file not left
behind; `tests/test_dev_loop.py` covers `slugify_repo_name`/`skill_slug`
(lowercasing, collapsing non-alphanumeric runs, stripping edge separators,
and a name with nothing left raising), `has_dev_loop_skill` against a tmp
commands dir (a broken symlink reads as absent; a user skill counts),
the command resolver behind lean inlining (`find_command`'s user skill >
user command > project skill > project command order, the project
directories searched only when a clone is given, `render_command`
stripping frontmatter including an overlay's `disable-model-invocation`,
CRLF/BOM, unclosed frontmatter left alone, `$ARGUMENTS`/`$ARGUMENTS[n]`,
`${CLAUDE_SKILL_DIR}`, shell injections left as text; `inline_command`
replacing only the command line, ignoring paths like `/usr/bin`, naming
every location when a command is missing, and working on both real prompt
builders' output), `step6_unreachable` in
both directions — false against the real `MODE_SPECS[Mode.CREATE_DEV_LOOP]`,
true once `Bash(gh repo create *)` is withdrawn from a patched copy — and
the two prompt builders: the create-dev-loop prompt naming the exact slug,
confining writes, telling the session to perform Step 6, and never naming
`gh pr comment`, which that mode's allow-list doesn't grant; the shared
preamble saying build caches (`~/.m2`, `~/.gradle`) are readable only
through the build tool, without naming `mvn` or `gradlew`, and surviving
the lean profile's inlining in both modes; the tend
prompt carrying the headless preamble, the merge authorization matching
`allow_merge_eligible` in both directions, `gh pr comment` as the
review-posting path without calling a missing Review object a blocked
decision (asserted over whitespace-collapsed text so the negation can't be
dropped unnoticed), the working-directory override, the one-pass rule, the
orphan marker, the passive-voice and attribution requirement, and the
continue-the-orphaned-PR instructions appearing only when an `OrphanedPR`
is passed — fetching its branch into an explicit
`refs/remotes/origin/<branch>` ref (a by-name checkout fails on the
single-branch cache clone), and checking for unpushed local commits before
any `git checkout -B` reset; `tests/test_outside_text.py` covers the
open-items filter with `subprocess.run` and `shutil.which` patched, so no
real `gh` runs: an issue by a non-member author, or with a non-member
comment, withheld and counted; a bot author, a deleted author and a
truncated comment list each withheld; a PR from a fork or with an outside
review or review comment withheld; and a `gh` failure, a reply without the
expected shape or more pages than `MAX_PAGES` each returning None (trust nothing). It also
covers the tend prompt listing a multi-line title on one line and only
counting withheld items, the "NONE are listed" text when nothing could be
established, and `find_orphaned_pr` adopting a marked PR only when
`isCrossRepository` is explicitly false; `tests/test_run_log.py` covers the stderr tee — both
destinations written, content flushed while the run is still open, stderr
restored on a normal exit and on a `BaseException`, two runs in the same
second appending rather than erasing each other, `fileno` passing through
to the real stderr, and an unopenable log degrading to a warning with
stderr left alone — and `_TeeStream` directly (a failing mirror write or
flush never reaching the run, only whole lines written so four threads
printing at once never glue lines together, an unfinished last line still
flushed, `isatty`/`encoding` passing through to the primary, with
`encoding` falling back to `utf-8` when the primary has none). It covers
`prune_old_logs` too (keeping the newest N, ignoring non-`.log` files, a
missing or unreadable dir and an undeletable file never raising, and a new
run never pruning its own log even at `keep=0`), and the drift guards
between the writing and reading halves: `run_log.default_logs_dir`
agreeing with `dashboard.default_logs_dir`, a `log_file_name` result found
by `dashboard.find_active_log`'s glob, and real `cli.py` progress lines
written through the tee coming back out of `parse_in_progress`/
`parse_batch_progress`; `tests/test_conventions.py`
covers `ConventionsSource.verify_complete()`'s missing-doc detection and
`ensure_conventions()`'s clone/fetch-reset/no-refresh branches, with
`_run_git`/`subprocess.run` mocked so no real `git` process ever runs, and
pins the `GARDENER_CACHE_DIR` contract the same way `test_state.py` pins
the state-dir one — `conventions.default_cache_dir` and
`cli.default_repos_cache_dir` each carry their own private copy of that
resolution, so one test asserts both land under the override and another
that both fall back to `~/.cache/gardener`, the `conventions`/`repos`
suffixes asserted verbatim so a rename that would orphan a deployed box's
on-disk cache is caught too;
`tests/test_transcript.py` covers the encoding rule
(against the two real, empirically-confirmed examples in `transcript.py`'s
module docstring, not invented ones), the transcript-file-discovery polling
loop (real files in a tmp dir, but `time_fn`/`sleep_fn` always injected so
nothing ever sleeps for a real second), and the pretty-printer's
line-parsing logic (synthetic JSONL fixtures covering `tool_use`/`text`/
`tool_result`, malformed JSON, and blank lines). It also covers the
degrade-don't-raise paths, which matter because a transcript is a live file
another process is appending to in a format gardener doesn't own: a
`*.jsonl` deleted between `find_new_transcript`'s glob and its stat is
skipped rather than fatal, a `content` value that is neither a list nor a
string yields `None` instead of being iterated, a malformed block alongside
good ones doesn't lose the good ones, `_tool_result_text` falls back to
`str(...)` for a shape that is neither, and `print_transcript` exits `0` on
both `BrokenPipeError` (`tail-transcript ... | head`) and
`KeyboardInterrupt` (Ctrl-C out of `-f`) rather than surfacing a traceback
for a normal way of using it, and exits `1` with a one-line error for a
file that exists but can't be read. `iter_pretty_lines` is held to the
same whole-lines rule `live.py`'s `TranscriptCache` applies: under `-f` a
line caught mid-write is joined to its tail on the next poll instead of
being dropped, while a dump still parses a final line with no newline, and
the file is decoded as UTF-8 even when the locale's codec would reject it.
`tests/test_notify.py` likewise covers a
Discord 4xx returned as an ordinary response — distinct from `urlopen`
raising `HTTPError`, and reached by a different branch — and a `notify.env`
that exists but can't be read; `tests/test_dashboard.py`
covers the dashboard's pure log-parsing and status-assembly functions —
`split_glued_lines` (verbatim glued lines from real overnight logs, where
two dispatch threads' `print`s interleaved, split back apart; a repo named
`gardener` left intact; and a glued `tending` line now reading as in
flight), `find_active_log`, `find_active_logs` (the recency window and its exact
boundary under an injected clock, its newest-log fallback, and that the
window outlasts a silent `tend` dispatch), `tail_lines`,
`parse_in_progress` (including the `finished tending` marker clearing a
repo with no notify line present at all, and a repo restarted after
finishing reading as in flight again),
`parse_batch_progress`, `head_lines` (including the case that motivates its
existence: a real `overnight starting` header found by it and *not* found by
`tail_lines` over the same 900-line log), `log_started_at` (round-tripped
through `run_log.log_file_name` rather than a hand-written filename, plus a
name with no stamp and an impossible date each degrading to `None`),
`parse_overnight_start` (both header branches `cmd_overnight` prints, and the
last header winning when two runs share one appended log),
`find_free_port`, `_status_query` (the
`/api/status` query string — a bad `limit=` degrades to the default
rather than raising, since this runs inside the poll path), the
`/api/status` branch returning a real 500 with a JSON body when
`build_status` raises rather than closing the socket having written zero
bytes, `find_active_log` skipping a log pruned between its glob and its
stat (patching `is_file` alongside `stat` for the reason
`TestFindActiveLogs` spells out — patching `stat` alone passes via
`is_file`'s own `OSError` swallow without reaching the branch),
`build_garden_rows` (the
garden/allow-list/history join behind [the garden view](DASHBOARD.md),
including the allow-listed-but-not-planted row the folded-together panel
must not drop), and `build_status` (including its
`state_dir` override actually reaching `garden.py`/`merge_allowlist.py`/
`overnight.py`, not just `state.py`'s own db path, that a newer
manual-`tend` log does not hide the concurrent `overnight` run's in-flight
repos or batch bar, that its stat tiles are scoped to the session
rather than to the `run_limit` row window the Recent runs table keeps, and
that `overnight_run`/`overnight_cycle` report the live run's budget, elapsed
and remaining time — clamped at zero remaining once a run outlives its
budget — alongside both resume-cursor keys and a `strategy` that is `None`
whenever no run is live to name one, and that `log_tails` ships one tail
per live log — keyed by *exactly* the strings in `active_logs`, since the
page looks a tail up by the same string it puts in the picker's option
value — capped at the same 200 lines as `log_tail`, which still carries
the newest log's tail unchanged). The page's in-page JavaScript has no test runner here
— stdlib-only Python means no JS toolchain — so `TestPageHtmlInvariants`
asserts it at the only level the Python side can see: the emitted source
text of `PAGE_HTML`. Those are deliberately narrow "this mechanism is still
present" checks over the properties that are load-bearing and silently
regressible — `esc` escaping quotes because it builds an attribute value,
the poll loop running through the visibility-gated wrapper, a plant being a
real `<button>` with an accessible name, the detail card rendering
`last_run`/`last_outcome`, the plot and card listeners being delegated
because both are replaced wholesale, the tablist's `aria-controls`/
`role="tabpanel"`/roving-`tabindex` wiring, focus surviving a rebuild of
either, the rendered age being part of the plot signature, every sortable
column header being a real `<button>` with the sort listener bound to it
rather than to the `<th>` around it, run summaries being linkified from
the *raw* string rather than the escaped one (escaping first and matching
`#\d+` over the result finds the digits inside numeric character
references, so the real summary "You've hit your session limit" rendered
as `You&#39;ve` with an anchor through the middle of the entity — caught
by rendering the page, not by any assertion, which is why the shape is
pinned here afterwards), the sorted column and direction being
written back into the `<thead>` from the same state the body is sorted
from, the session panel naming both ends of the window it shows (and
degrading to no caption at all rather than to a dangling preposition),
each of the four poll-failure reasons marking the page stale, the page's
baked-in `PAGE_SCHEMA` literal still equalling `dashboard.PAYLOAD_SCHEMA`
(bumping one without the other doesn't degrade the page — it makes every
poll `render failed` forever, and nothing else connects the two constants),
and the cycle/budget/batch progress numbers each still rendering into their
own element rather than being collapsed back into one.
`TestGardenSortOnNarrowViewports` reads the same emitted source for the
second sort control the phone layout needs, since the header cells that
carry the sort are hidden there: that the rule showing it and the rule
hiding the `<thead>` live in one media block (split across two
breakpoints, some range of widths would show neither, which is the bug
itself), that it renders inside the table view rather than the panel's
shared toolbar, that every control changes the order through the single
`setGardenSort` — asserted by counting the assignments to `gardenSort`,
so a third writer fails the test — that both are re-rendered from one
read of it, that the select's options are derived from the header cells
rather than listed a second time, and that its direction toggle names
its direction in words because the caret is `aria-hidden`.
`TestLiveLogPicker` reads it the same way for [the Live log
panel](DASHBOARD.md#the-live-log-panel)'s picker: that the `<select>`
exists and is `hidden` in the markup so the single-log case is the state
the page starts in, that it sits beside the `<h2>` rather than inside it
(a control nested in a heading contributes its value to that heading's
accessible name), that it un-hides only at two or more live logs, that
the `<pre>` is filled from `log_tails[selected]` rather than
unconditionally from `log_tail`, that a selection is held across polls but
cleared once that log leaves `active_logs`, that the option list is
rebuilt only when the set of live logs changes (an unconditional rebuild
closes an open `<select>` within 4 s), and that the dead-end
`· N other live log(s) not tailed` caption is gone. `TestThemePicker`
covers [the theme picker](DASHBOARD.md#theme): that the one light-token
string is substituted into both the OS-preference rule and the
explicit-light rule with no placeholder left, that the explicit-light
rule sits outside the media query (inside it, light could never win under
a dark OS), that the stored choice is restored in `<head>` before the
stylesheet so there's no flash, that "System" is a reachable third state
that clears the stored value, and that the `<select>` has an accessible
name. Anything about how the
plot *looks* is still verified by rendering it and looking at it, per
CLAUDE.md. `find_active_logs` additionally covers the prune race
(a log deleted between the `glob` and the `stat` is skipped, not fatal) —
that test patches `Path.is_file` as well as `Path.stat`, because `is_file`
calls `stat` internally and swallows `OSError`, so patching `stat` alone
passes without ever reaching the `except OSError` branch. `run_server` is
covered for both of its rejection paths (a non-loopback host and one that
fails to resolve, the latter surfacing as `ValueError` rather than a bare
`socket.gaierror`), for not constructing a server at all when the host is
rejected, and for its serve/shutdown lifecycle with `ThreadingHTTPServer`
mocked — `KeyboardInterrupt` exits cleanly, `server_close()` runs even when
`serve_forever()` raises something else, and the `state_dir` reaches
`_DashboardHandler` as a class attribute before serving begins. Its
`http.server` request-handling layer is still deliberately not covered
directly (mirroring how `test_dispatch.py` mocks rather than invokes the
real `claude` subprocess call), which is why `do_GET` and `log_message`
remain the module's only uncovered lines; `tests/test_repo_lock.py` covers
`lock_file_path`'s naming convention and the `repo_lock` context manager's
exclusivity and release-on-exit (normal and exception) using real
`fcntl.flock` calls against a tmp dir, not a mock, since the whole point is
proving the OS-level exclusion actually holds; `tests/test_sessions.py`
covers the session registry the same way — real `flock` calls decide
liveness, so one test proves a held lock reads as running and another that
an unlocked file reads as exited *even when its recorded pid is a live
process*, which is the whole reason liveness isn't a pid check — plus
id/prefix/target resolution (including the ambiguous and no-match errors,
asserted to name the candidates and point at `gardener ps` rather than just
failing), `descendants()` against a synthetic `/proc` tree written into a
tmp dir, and `stop()`'s signal-then-escalate sequence with `os.kill`,
liveness, and the clock all injected so nothing real is ever signalled.
`TestKillSettle` covers `kill`'s short wait for the session to exit, and
`TestPidAlive` covers a real zombie child: `os.kill` still succeeds on it,
but `pid_alive` reads it as gone;
`tests/test_cli.py`'s session-command tests likewise drive `cmd_ps`/
`cmd_stop`/`cmd_kill` against a real sessions directory with
`sessions.stop` itself patched out; `tests/test_doctor.py` covers every
`doctor.py` check with `run_fn`/`which_fn`/`locked_fn` all injected, so no
test invokes a real `git`, `gh`, or network call — including the two
severity rules the command's exit code depends on (a modified tracked file
is an ERROR, an untracked-only tree is a WARN, since the refresh's `git
clean -ffdx` is meant to remove those — with the prescribed fix doubling
`-f` too, and untracked directories holding a nested git repo counted in
the message, `.git` file or directory, at any depth) and the two "don't cry wolf" ones (an
unresolvable repo is SKIPPED rather than reported as renamed, because
offline/rate-limited/deleted are the same answer from `gh`; and a repo whose
per-repo lock is currently held is skipped without shelling out to git at
all, so an in-flight tend's legitimately-dirty clone is never a finding),
and that the rename check asks `gh` once per distinct name across both
lists, with calls in flight at the same time (a two-party barrier in the fake
`gh`), while findings keep each list's order.
`tests/test_repo_lock.py` additionally covers `is_repo_locked`, the
read-only probe that makes that last rule work — including that probing a
never-dispatched repo doesn't create the lock file, since a read-only
command must leave no state behind. `tests/test_selfupdate.py`
covers `self_update`'s every branch (up to date, a real fast-forward,
skipped for a dirty tree/detached HEAD/diverged branch, `--check`'s
update-available report, and a `git` failure/timeout/`OSError` all coming
back as `ERROR` rather than raising). The never-raises guarantee is
asserted against *every* call site rather than one: the suite fails each of
the eight `git` invocations `self_update` makes in turn — once with a
`TimeoutExpired`, once with an `OSError` — and requires an `UpdateResult`
back each time, with a third test asserting the happy path really does
reach all eight so that list can't silently go stale. The two non-raising
failures that aren't skips (`git status` exiting non-zero, which is not the
same as a clean tree despite both printing nothing, and an unresolvable
`origin/<branch>` after a successful fetch) are covered too. All of it runs
through the injectable `run_fn` — never a real `subprocess.run`, `git`, or
network call, which is why `_default_run` itself is the module's one
deliberately uncovered line — plus
`find_repo_root`'s upward filesystem walk against a real (but throwaway,
tmp-dir) directory tree; `tests/test_cli.py` covers `cmd_update` (with
`selfupdate.self_update` mocked) and `cmd_overnight`'s self-update wiring
specifically — called by default, skipped by `--no-self-update`, and
a raising/mocked self-update never aborting the run. `tests/test_live.py`
covers the dashboard's `/live` view: the batch/clone/transcript log
parsing (including a transcript matched to its repo by clone directory
when concurrent dispatches announce theirs out of order, and the real
`transcript.log_transcript_when_found` line read back by the real parser),
`TranscriptCache`'s incremental reads (a half-written last line left for
the next poll, a shrunk file re-read, tools and per-message token usage
counted once, the `rate_limit` error line Claude Code writes), the
usage-limit hit clustering and trailing-spend band — including that a
*successful* run whose summary discusses rate limits is never a hit —
`state.runs_since`, and `build_live` end to end over a synthetic state dir
(slot phases, the quiet-slot flag, a limit failure raising the hit, and a
log with no live session reading as stopped), and the page's theme wiring
(`TestLivePageTheme`: the main page's `THEME_RESTORE_SCRIPT` emitted before
`<style>`, and the light tokens substituted into both the OS-preference and
explicit-light rules); `tests/test_cli.py`'s
batch-line round trip also asserts `live.current_batch_lines` names every
repo `cmd_overnight` actually batched. None of the automated
tests hit the network (the usage-reporting and vendored-client suites talk
only to a loopback server they start themselves) or a real repo, or invoke
a real `claude` process —
see [Manual/end-to-end verification](#manualend-to-end-verification) for
that.

`tests/test_parpt.py` covers `parpt.py`'s pure scoring logic: Parpt's
RICE/ICE formulas and half-up rounding (2.5 → 3, unlike Python's
`round`), the prompt carrying all 20 questions and the fetched facts,
`parse_score_reply` reading the ten-line reply format (tolerating
surrounding prose, markdown and list punctuation, and braces/quotes inside
a reason) and rejecting every malformed shape (missing dimension, wrong
answer count, out-of-range, a dimension answered twice), the score file
round trip and its Parpt-format export holding exactly `Project`'s seven
fields, `repos_needing_score`'s unscored-then-stale-oldest-first
selection (including a score made under different priorities text counting
as stale), the priorities file's load/fingerprint and its place in the prompt, and `order_by_parpt_score`'s RICE/ICE/name ordering with
unscored repos last. `test_cli.py`'s `TestScoreRepo` drives `score_repo`
with `run_agent` mocked (asserting `report` mode, that the priorities text
reaches the prompt and its fingerprint the record, that a repo's usage
signals reach its own prompt and no other's, and that a bad reply or
failed run stores nothing), and the overnight strategy tests include
`parpt` with `refresh_parpt_scores` mocked, and `TestScoreListing` pins `score --list --json`'s
shape (RICE order, rank over scored repos only, last-tend fields, nulls
for the unscored) since the fleet dashboard reads it.

`tests/test_broken.py` covers `broken.py` with an injected `gh` runner:
the aliased CI query, only `FAILURE`/`ERROR` counting as red (pending,
no checks and unresolvable repos don't), the newest-entry-recent-`blocked`
ledger rule (a later publish, an old hold, a `failed` gate run and a repo
outside the garden all don't count), the RICE-ordered jump with its limit
and cooldown, batching with stdout read despite gh's non-zero exit, CI and
ledger reasons joined, and failures skipped rather than raised.
`test_cli.py`'s `test_parpt_strategy_puts_a_broken_repo_first` drives
`cmd_overnight` with the fetch mocked, including `--broken-first-limit 0`
never fetching.

`tests/test_reach.py` covers `reach.py`'s usage signals with an injected
fetcher, never the network: GitHub-URL parsing, trace program names
matched ignoring case and punctuation (and left unmatched when two
garden repos share a name), SpigotMC resources and plugin-site entries
matched by their GitHub links, the download text, nothing fetched when
unconfigured, every source merged per repo, and a failing source skipped
while the others are kept.

The agent-harness tests at the end of `tests/test_dispatch.py`
(`TestLoadHarnessConfig`, `TestRunAgentRouting`, `TestRunCommandAgent`,
`TestCheckHarnessReady`) cover `GARDENER_HARNESS_*` resolution (env before
`notify.env`, an unknown harness raising instead of falling back to
Claude), `run_agent` routing the default harness to `run_claude`
unchanged, and the `command` contract end to end. That last group runs a
real stub agent (a few lines of Python written to a tmp dir, never
`claude`) in a real throwaway git repo: the prompt arrives on stdin, the
mode and spec in the environment, plain-text and JSON stdout are both
parsed, a report run that edits or commits in the clone is failed with a
`failure_reason` naming why (and an ordinary failure has none), a timeout
kills the agent's whole process tree rather than orphaning its children
(`_run_in_process_group`; the test checks a grandchild's pid, and
`TestClaudeTimeoutKillsProcessTree` checks the same through a fake `claude`
script, since `claude` goes through that helper too; `TestAgentSignalGuard`
runs two agents on worker threads, as `overnight --concurrency 2` does, and
checks that SIGTERM, SIGINT and SIGHUP to the driver kill both agents'
children, that an ignored SIGHUP kills nothing, and that the guard restores
the previous handlers and does nothing off the main thread; each agent
writes its child's pid to a temp file and renames it into place so the test
never reads a half-written one, and a driver that dies before its agents
start fails at once with its stderr instead of after a silent wait), every
write mode is refused without `GARDENER_HARNESS_ALLOW_UNSCOPED` (and the
opt-in is per mode), a harness's own `"blocked": true` stops a batch, `tend`'s
`merge_allowed` follows `tend_mode_spec()`, `bypassPermissions` is refused
on this harness too, and a usage-limit message still sets `blocked`.
`tests/test_doctor.py` asserts the CLI check requires the configured
command instead of `claude` on that harness, and `tests/test_cli.py`'s
`TestOvernightHarnessPreflight` asserts an unready harness aborts
`overnight` with one alert before any repo is dispatched.
`TestCmdAlign.test_failure_reason_replaces_the_agents_success_summary`
asserts `align` prints that reason and records it as the run's summary,
not the agent's own description of a run it believed succeeded.
`TestLoadHarnessConfig` also covers the settings that replace former
constants (`GARDENER_CLAUDE_BIN`, `GARDENER_HARNESS_MODEL`, the three
`GARDENER_*_TIMEOUT`s), including that nothing set means exactly the old
constants, and `tests/test_cli.py`'s `TestTimeoutSettings` asserts the
`--timeout` flag, then setting, then constant order for `align` and for
`overnight`'s per-repo `tend` and budget headroom.

## Integration tests

`integration/` runs the real `gardener align` CLI end to end: offline
against stand-in agents (in CI), and optionally against real Claude Code,
any `command` harness, or Orket. It automates most of the manual checks
below. See [INTEGRATION_TESTS.md](INTEGRATION_TESTS.md).

    PYTHONPATH=. python3 -m unittest discover -s integration -t . -v

## Manual/end-to-end verification

Because the whole point of this tool is dispatching a real Claude Code
run against a real repo, the automated suite deliberately can't cover the
full path end to end. Before trusting a change to `dispatch.py` or the
prompt template, run a real report-only pass against a low-stakes repo you
have access to and confirm three things:

1. `gardener align --repo <owner/repo>` exits 0 and prints a gap checklist
   ending in a `GARDENER_SUMMARY:` line.
2. `git -C <the cached clone> status --porcelain` is empty and `git log`
   shows no new commits — report mode must not have touched the clone.
3. `gh repo view <owner/repo> --json pushedAt` is unchanged from before the
   run, and `gh pr list` / `gh issue list` show nothing new — report mode
   must not have touched the real repo on GitHub either.

The live tiers of the [integration suite](INTEGRATION_TESTS.md) run these
three checks automatically: `GARDENER_IT_CLAUDE=1` for Claude Code,
`GARDENER_IT_COMMAND` for any other harness.

For a change to the `command` harness, run the same three checks with
`GARDENER_HARNESS=command` and a real agent command (the bundled
`examples/harnesses/ollama_report_agent.py` against a local Ollama model is
enough), with `GARDENER_STATE_DIR`/`GARDENER_CACHE_DIR` pointed at a
scratch directory so the run doesn't land in your real history or alerts.
Then confirm `gardener tend` and `gardener overnight` refuse with the
`GARDENER_HARNESS_ALLOW_UNSCOPED` message when it isn't set.

The record of the real runs behind a release lives in `docs/verification/`.
[0.4.7](verification/0.4.7.md) covers the dashboard rendered against real state, and finished-run timing;
[0.4.6](verification/0.4.6.md) covers `--implement`'s `gh pr` scope, with a live merge-denial probe;
[0.4.5](verification/0.4.5.md) covers the first real `--implement` and `--file-issue` runs;
[0.4.4](verification/0.4.4.md) covers `overnight` continuing into the next cycle;
[0.4.3](verification/0.4.3.md) covers session control and whole-line run logs;
[0.4.2](verification/0.4.2.md) covers signals reaching running agents;
[0.4.1](verification/0.4.1.md) covers the timeout process-tree fix on both harnesses;
[0.4.0](verification/0.4.0.md) covers the conventions subdirectory;
[0.3.0](verification/0.3.0.md) covers the harness layer, both the Claude
Code regression check and the `command` harness.
[orket-0.8.2](verification/orket-0.8.2.md) covers the integration suite's
first real runs and Orket 0.8.2 through gardener.
[orket-0.8.4](verification/orket-0.8.4.md) rechecks Orket 0.8.4's fixes for
the issues those runs filed.
[orket-0.8.8](verification/orket-0.8.8.md) rechecks Orket 0.8.5–0.8.8, its
answers to the field report.
[integration-observability](verification/integration-observability.md)
covers alerts, usage reporting, the dashboard, the hub and doctor end to end.
[integration-selfupdate](verification/integration-selfupdate.md) covers
self-update through real git, end to end.
[live-merge-overnight](verification/live-merge-overnight.md) covers the
merge gate both ways and a real concurrent `overnight`.
[weekly-selfupdate-phone](verification/weekly-selfupdate-phone.md)
covers the weekly task launched by Task Scheduler, `gardener update`
against GitHub, and phone taps on the dashboard.

This exact sequence is what verified gardener's first working version
against `dmccoystephenson/create-dev-loop`.

**`gardener overnight`**: since it dispatches `tend` in-process per repo,
its own verification is the same as `tend`'s above, repeated per repo in
the garden, plus three things specific to the batch layer itself: (1) run
with a small `--hours` (e.g. `0.1`-`0.2`) against a garden of 1-2 low-stakes
repos and confirm it dispatches at least the first repo and stops well
short of running indefinitely; (2) run it twice in a row against a garden
too big for one budget window and confirm the second run tends a
*different* repo than the first (the resume cursor advanced, not reset);
(3) confirm exactly one additional summary notification fires per
invocation, on top of each repo's own per-repo notification. See [Project
Status](PROJECT_STATUS.md) for the actual run this verified against.

**`--strategy issue-count`/`random` specifically** are pure orchestration
changes (no change to `dispatch.py`, `dev_loop.py`, or a prompt template),
so this repo's manual-real-dispatch gate (see "Testing changes" in
`CLAUDE.md`) doesn't apply — but a small real check is still worth doing before relying
on either in an unattended run: `--strategy issue-count --hours 0.1`
against 2-3 low-stakes garden repos with varying real open-issue counts,
confirming the higher-count repo is attempted first and the stderr log's
`fetching open-issue counts...` line shows real `gh` calls succeeding; and
`--strategy random --hours 0.1`, run twice in a row, confirming the second
run's attempted repo differs from the first's (the name-keyed cursor
correctly avoided repeating it) rather than either strategy's automated
coverage (fully mocked `gh`/deterministic seeded shuffle) standing in for
this on its own.

**Self-update specifically** is also a pure orchestration change (no
`dispatch.py`/`dev_loop.py`/prompt-template involvement), but it's the one
piece of this feature set that does a real `git fetch`/`git merge
--ff-only` against gardener's own checkout, so it's worth a real run once
before trusting it unattended: from a clone that's a few commits behind
`origin`, run `gardener update` and confirm it reports `updated <old> ->
<new>` and `git log` shows the new commits with no local changes lost;
then run it again immediately and confirm it reports already up to date
(no-op the second time); then make an uncommitted tracked-file edit and
confirm a further `gardener update` reports the dirty-tree skip rather
than touching anything. `gardener overnight`'s own default self-update
step is exactly this same call, so this also covers it — no separate
overnight-specific real run is needed for this piece.

**`--concurrency > 1` specifically** has now had real, unattended
end-to-end exercise on the Android/UserLand device: the `gardener-overnight`
devsrv service ran `--hours 6 --concurrency 3` against the then-15-repo
garden on 2026-07-25, dispatching all 15 in batches of 3 (11 PRs opened, 4
errored, one Discord summary). Concurrent dispatch itself held up — no repo's
recorded `state.Run` or notification was swapped with another's (the
failure mode the old `redirect_stdout`-based capture would have been
vulnerable to — see [issue
#15](https://github.com/dmccoystephenson/gardener/issues/15)). What
remains unverified is only the *upper bound*: how far concurrency can be
raised on this device before real CPU/RAM contention starts degrading
dispatches, which is why the default is a conservative `2` rather than
the `3` that run happened to use.

**`--concurrency 4` on the WSL2 device** was then exercised the same way on
2026-08-09, when an operator asked for a wider nightly run: `gardener
overnight --hours 8 --concurrency 4` against the 61-repo garden. The first
four-wide batch (`Fiefs`, `AlternateAccountFinder`, `Democracy`,
`Dans-Essentials`) completed with all four `ok=True`, and each repo's
recorded `state.Run` summary was confirmed against GitHub to name that
repo's own artifacts — `Fiefs` PR #172 and `AlternateAccountFinder` PR #91
both exist and are merged in their respective repos, `Dans-Essentials` #142
is a real issue there — so the swap/corruption failure mode above did not
appear at four either. Contention was measurable but not degrading: the
batch's dispatches took 482/631/704/936s against 764/770s for a
concurrency-2 batch immediately prior on the same box, i.e. the slowest
dispatch stretched by roughly a fifth while per-repo throughput improved
from about 6.4 to 3.9 minutes. The upper bound is still unmeasured — four
is now a verified floor for this device, not a demonstrated ceiling.

**Alerting**: `DiscordNotifier` is covered by mocked unit tests (see
above) rather than a real Discord send in the automated suite — same
reasoning as the rest of this section, a real send is an environment
check, not something the test suite should depend on. To verify it for
real once a webhook is configured (see
[Alerting (optional)](../README.md#alerting-optional)), run:

```bash
python3 -c "
from gardener.notify import DiscordNotifier, Level
DiscordNotifier().notify('gardener: manual test', 'if you see this in Discord, alerting works', Level.SUCCESS)
"
```

and confirm the embed shows up in the configured channel with a green
(`3066993`) color bar, and that its footer names the device it was sent
from (see [Device provenance](ALERTING.md#device-provenance) — the footer
is the one part of the embed whose value depends on the box you ran this
on, so it's worth reading rather than glancing past). Use a webhook
pointed at a private/test channel for this, not a shared production
alerting channel.
