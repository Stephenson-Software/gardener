# CLAUDE.md — gardener

## What this repo is

gardener is a safety-gated Python CLI that dispatches Claude Code against a
fleet of software repos: `align` checks one target repo at a time against a
**conventions repo the operator configures**
(`$GARDENER_CONVENTIONS_URL` / `--conventions-repo` — that repo is the
source of truth for what "aligned" means; gardener is the tool that
consumes it), while `tend`/`garden`/`overnight` make real, broader progress
on a repo (or a whole opt-in list of them, unattended overnight) by
dispatching that repo's *own* dev-loop skill instead. This repo is the
orchestration and safety-gating layer around a dispatched `claude -p` run
that does the actual reading/analysis/implementation in every mode. See
`README.md` for the full CLI shape and safety model.

gardener also has a second, distinct command, `tend`, that makes real,
broader progress on a target repo by dispatching *that repo's own*
`<slug>-dev-loop` Claude Code skill headlessly (rather than the conventions
repo's alignment prompt) — for an eventual "tend to my garden overnight" use case,
several repos dispatched in sequence, unattended. Its safety mechanics
(`dev_loop.py`, `merge_allowlist.py`, `dispatch.py`'s `tend_mode_spec()`)
follow the exact same "structural exclusion + explicit instruction" pattern
`align` established, extended to a new problem `align` never had to solve:
a dispatched dev-loop skill is written to stop and ask a human before
merging, and headless dispatch has no human to ask. See
`docs/SAFETY.md` for what was actually tested and observed before this was
trusted.

The "tend to my garden overnight" use case above is now real:
`gardener garden` (`garden.py`) is a small opt-in list of repos, and
`gardener overnight` (`overnight.py` for the pure budget/rotation/resume
logic, `cli.py`'s `cmd_overnight` for the real orchestration) dispatches
`tend --allow-merge` in-process across that list within a time budget,
resuming across invocations via a small cursor file when the garden is
bigger than one budget window. `--strategy round-robin|issue-count|random|parpt`
(default `random`, see `overnight.DEFAULT_OVERNIGHT_STRATEGY`) picks the
attempt order, and `--concurrency` (default `1`, see
`overnight.DEFAULT_OVERNIGHT_CONCURRENCY`) how many repos share a batch —
`overnight.py`'s `Strategy` enum and its module docstring's "Repo-selection
strategies and the resume cursor" section is the source of truth for how
each one works and, critically, why the resume cursor is keyed differently
per strategy (a bare list index for `round-robin`, repo names for
`issue-count`/`random`, since only `round-robin`'s ordering is stable
across runs; `parpt` orders by Parpt RICE scores gardener generates
itself with read-only `report`-mode runs — see `parpt.py`). It adds no
new merge-decision logic of its own — `tend`'s existing `merge_eligible()` gate (repo must *also* be on the separate merge
allow-list) is what actually decides whether a merge can happen, unchanged.
See `docs/OVERNIGHT.md` for the full
design, the honest reliability caveat that no device this has been run on
gives an uninterrupted overnight guarantee, and the concrete wiring
recipes for each device it has actually been deployed to (Android/UserLand
via `devsrv`, WSL2/Windows via Task Scheduler and `bin/run-overnight.sh`,
plain Linux via cron/systemd).

Every dispatch (`align`/`tend`/`overnight`) still runs synchronously — see
`dispatch.py`'s "Why synchronous dispatch" note — but is no longer a total
black box while it runs: `transcript.py` polls briefly, from a background
thread, for the live JSONL transcript file Claude Code already writes for
every `-p` session, and logs its path to stderr within seconds of dispatch
start. `gardener tail-transcript <path> [-f]` pretty-prints that file. See
`docs/USAGE.md`'s "Live session visibility" section.

A running dispatch is also a *handle*, not just a log: `sessions.py`
registers every `align`/`tend`/`overnight`/`score`/`eval` process under
`<state>/sessions/<id>.json` for its lifetime, and `gardener ps` /
`gardener stop` / `gardener kill` list and stop them — deliberately shaped
like the docker CLI (`-a`, `-q`, `--time`, `--signal`, id-prefix matching)
because that vocabulary is already in the operator's fingers, while being
only skin deep: a session is a plain OS process and nothing here isolates
or restarts anything. Two design points are load-bearing and shouldn't be
"simplified" later: liveness is an `fcntl.flock` probe of the registry
file, never `os.kill(pid, 0)` (a phone recycles pids, and a stale record
reading as running would become a `stop` target), and `stop` signals the
session's whole `/proc`-walked process tree, since the dispatched `claude`
and the builds it spawns are the processes that actually need to die. See
`sessions.py`'s module docstring and `docs/USAGE.md`'s "Listing and
stopping sessions".

Run history can optionally be shared across devices through a hub
(`hub.py`, `docs/HUB.md`, RFC 0007). One design point there is
load-bearing and shouldn't be "simplified" later: the local store is
always written **first**, and the push is a copy that can fail without
consequence (`push_after_record` never raises, and unacknowledged runs
stay in the local outbox). Making the hub the primary store would turn a
hub outage or an offline phone into lost run records.

`gardener doctor` (`doctor.py`) is the read-only pre-flight check over
gardener's *own* local state — cache clones, the two opt-in lists, the
state directory, the external CLIs. Two rules there are load-bearing and
shouldn't be "improved" later: it **never repairs anything** (the
remediations it surfaces are `git stash`-versus-discard on possibly-unpushed
work and rewriting an opt-in safety list — neither is a health check's
decision to make, so every `Finding` carries the command instead), and a
repo whose per-repo lock is currently held is **skipped, not checked** (a
tend in flight has legitimately dirtied its own clone, and a `doctor` that
cries wolf during an overnight run is a `doctor` nobody runs). Every check
in it traces to a real observed failure — its module docstring names the
incident behind each; add new checks the same way rather than from
imagined failure modes.

## Conventions

- **Stdlib-only Python.** No pip dependencies beyond the standard library.
  If a future change genuinely needs one, justify it explicitly in
  `docs/ARCHITECTURE.md` before adding it — this has held
  since the first commit and shouldn't erode silently.
- **Safety constraints live in `dispatch.py`, not scattered across
  callers.** Every mode's `claude` invocation (tool list, permission mode,
  allowed-tools scoping) is defined once in `MODE_SPECS` and built by
  `_build_invocation`. If you're tempted to pass an extra flag to `claude`
  from `cli.py` directly instead of adding it to a `ModeSpec`, don't —
  that's exactly the "bolted on after" shape the safety model is designed
  to avoid.
- **The agent harness is chosen in `dispatch.py` too.** `cli.py` calls
  `run_agent`, never `run_claude` or a harness command directly. On the
  `command` harness (`docs/HARNESSES.md`) gardener can only hand the
  `ModeSpec` over as `GARDENER_HARNESS_SPEC`, so its fallback posture is
  load-bearing: report runs are failed if the clone changed, and every
  other mode is refused without `GARDENER_HARNESS_ALLOW_UNSCOPED`. Don't
  relax either to make a new harness "just work".
- **`bypassPermissions` (or any equivalent) must never be reachable**, for
  any mode, under any flag combination. The runtime check lives in
  `_check_permission_mode`, which raises `DispatchError` when a spec's
  permission mode is `FORBIDDEN_PERMISSION_MODE` or is not in the
  `ALLOWED_PERMISSION_MODES` allow-list. Both harnesses call it before
  dispatching anything: `_build_invocation` (the `claude-code` argv) and
  `run_command_harness` (the `command` harness). This is deliberately
  redundant with `MODE_SPECS` never containing it; don't remove the
  helper or either call as "belt and suspenders no one needs," it's
  there so a future edit to `MODE_SPECS` can't silently regress this.
- **Every behavioral claim about the `claude` CLI in `dispatch.py`'s
  docstring was confirmed by hand** against a real invocation before being
  relied on (see the docstring itself for what was tested and how). If
  `claude --help`'s output for `--tools`, `--allowedTools`, or
  `--permission-mode` ever changes, re-verify against a real invocation
  before trusting the old notes — don't assume the mechanism still works
  the same way.
- **The prompt template (`gardener/prompts/align_repo.md.tmpl`) is
  substituted with `string.Template` (`$name` placeholders), not
  `str.format`** — the template is markdown that may contain literal `{`
  from a table or code fence, which `str.format` would choke on.

## What belongs here vs. elsewhere

Conventions about what a README, CLAUDE.md, CONTRIBUTING.md, CI workflow,
etc. *should* look like belong in the operator's own conventions repo,
never here — gardener only orchestrates dispatching that content, it
doesn't define it. This is a hard boundary, not a preference: gardener
ships no default conventions repo precisely so it has no built-in opinion
about what "aligned" means. If you find yourself wanting to hardcode a
convention rule directly into `gardener/prompts/align_repo.md.tmpl`
instead of pointing at the relevant `$conventions_dir` doc, that rule
belongs in a conventions repo, not in gardener.

The same boundary bounds the `REQUIRED_DOCS` list in `conventions.py`: it
is a *layout* contract (which files must exist), never a content contract.
Don't add a check that inspects what those docs say.

Conversely, anything about *how gardener safely dispatches Claude* — tool
scoping, permission modes, the sync-vs-background call, state schema —
belongs here, not in a conventions repo.

The per-repo `<slug>-dev-loop` skills `tend` dispatches are generated by
[`create-dev-loop`](https://github.com/dmccoystephenson/create-dev-loop),
a separate open-source project. Changes to *how a dev-loop skill is
structured or what it knows about its repo* belong there; changes to *when
and how safely gardener dispatches one* belong here. `dev_loop.py`'s
bootstrap path is the seam between the two — it invokes create-dev-loop's
`/create-dev-loop` skill and must not reimplement what that skill
generates.

## Grounding work in research

Not research-doc-driven in the `RESEARCH.md` sense. The safety model is
grounded in two things instead, both cited directly in `dispatch.py`'s
docstring and `docs/SAFETY.md`: reading another local
Claude-dispatch endpoint's existing source (for
the `bypassPermissions`-hard-reject posture), and hands-on confirmation
against a real `claude -p` invocation for exactly what `--tools`,
`--allowedTools`, and each `--permission-mode` actually do — not assumed
from the help text alone. If you change the dispatch mechanism, ground the
change the same way: run it for real against a throwaway prompt/repo and
record what you actually observed before changing the docstring's claims.

## Testing changes

- **Automated:** `PYTHONPATH=. python3 -m unittest discover -s tests -v`,
  also run in CI (`.github/workflows/ci.yml`) on every push/PR to `main`
  against Python 3.10 and the latest 3.x, no `pip install` step needed
  (stdlib-only). Under a headless `tend` dispatch the `PYTHONPATH=.`
  prefix is denied by tend's allowed-tools matching; run the equivalent
  bare `python3 -m unittest discover -s tests -v` there (see
  `docs/TESTING.md`). `test_dispatch.py` mocks `_run_in_process_group` — it must never actually
  invoke `claude`. `test_state.py` uses a real sqlite3 file in a tmp dir,
  covering `repo_stats()`' all-time per-repo aggregates as well as the
  run round trip. The dashboard's in-page JavaScript (the garden plot's
  SVG generation) has no test runner here — stdlib-only Python means no
  JS toolchain — so anything touching `plantSvg` is verified by rendering
  it against the real state db and looking at it, not by assertion.
  `test_cli.py` covers argument parsing (including `repo_arg`, the
  `type=` callable that rejects a malformed `--repo` at parse time on
  `align`/`tend`/`allowlist add`/`garden add` — but deliberately not on
  the `remove` subcommands, which must stay able to delete an
  already-malformed entry), prompt templating, `cmd_tend` with
  clone/dispatch mocked, `fetch_open_issue_count`/`fetch_issue_counts` (the
  `issue-count` strategy's `gh`-calling side) with `_run` mocked the same
  way `find_orphaned_pr`'s own tests are, and `cmd_overnight` with
  `_dispatch_tend` mocked (including its `--concurrency` batching — one
  test asserts every repo in a `ThreadPoolExecutor`-dispatched batch is
  still attempted regardless of completion order, another asserts
  `concurrency=1` never touches `ThreadPoolExecutor` at all, and a third
  feeds `cmd_overnight`'s real captured stderr through
  `dashboard.parse_batch_progress` so the progress lines it emits and the
  regex the dashboard parses them with can't drift apart; and its
  `--strategy` selection — `issue-count` with `fetch_issue_counts` mocked,
  `random` with an injected `--random-seed` for a deterministic shuffle,
  and both asserting the repo-name-keyed resume cursor advances correctly
  across two invocations without disturbing round-robin's own `next_index`
  in the same cursor file; plus its cursor durability under a simulated
  kill — a `BaseException` from the mocked dispatch, so `cmd_overnight`'s
  post-loop code never runs and only per-batch persistence can satisfy the
  assertion) and `time.monotonic` mocked for the budget-specific
  assertions.
  `test_dev_loop.py` covers slug derivation and prompt content,
  `test_merge_allowlist.py` covers the allow-list's JSON read/write, and
  `test_garden.py`/`test_overnight.py` cover the garden JSON list and
  `overnight.py`'s pure rotation/batching/budget/resume-cursor/outcome-classification
  logic the same way — including `order_by_issue_count` (pure sort over an
  already-fetched count mapping), `random_order` (injectable
  `random.Random`, never the module's global functions), and
  `resume_order`/`continue_into_next_cycle`/`next_attempted` (the
  name-keyed cursor's cycle-completion, carry-on-into-the-next-cycle and
  reset logic) — none of these invoke `claude`, `git`, or `gh` either.
  `test_run_log.py` covers the stderr tee (both destinations written,
  only whole lines written so concurrent `overnight` threads never glue
  lines together, an unfinished last line still flushed, stderr restored
  even on a `BaseException`, unopenable log degrading to a warning rather
  than failing the run), log pruning, and — most
  importantly — the round trip: real `cli.py` progress lines written
  through the tee and read back out by `dashboard.parse_in_progress`/
  `parse_batch_progress`, so the writing and reading halves can't drift
  apart again.
  `test_usage.py` covers the one `startup` usage event `main()` sends per
  invocation (settings precedence, the exact body, `stop` not losing a
  short run's event, `--help`/opt-out sending nothing) against a loopback
  server it starts itself — never the real trace service — and
  `test_trace_client.py` is the vendored client's own suite with only its
  import lines changed.
  `test_transcript.py` covers `encode_cwd` against the two real,
  empirically-confirmed examples in `transcript.py`'s module docstring
  (never invented ones — if `claude`'s actual encoding rule ever changes,
  re-confirm against a real dispatch the same way before updating these),
  the polling loop (`time_fn`/`sleep_fn` always injected, never a real
  sleep), and the pretty-printer's line parsing (synthetic JSONL fixtures).
- **Integration:** `PYTHONPATH=. python3 -m unittest discover -s integration -t . -v`
  runs the real `gardener` CLI (`align`, `tend`, `overnight`, `ps`/`stop`/
  `kill`) as a subprocess in an isolated
  sandbox (`integration/support.py`). The offline tier uses stand-in agents
  and a fake `gh`, and runs in CI. The live tiers (Claude Code, any
  `command` harness, Orket) skip themselves unless configured. Unlike
  `tests/`, a live tier really invokes `claude` or a model; that is its
  purpose. Keep it out of `tests/`. Every sandbox must still drop ambient
  `GARDENER_*` settings and the Discord webhook, and turn usage reporting
  off. See `docs/INTEGRATION_TESTS.md`.
- **Manual (required for anything touching `dispatch.py`, `dev_loop.py`, or
  a prompt template/preamble):** run a real dispatch against a low-stakes
  repo you have access to and confirm the target repo was not mutated
  beyond what the mode is actually meant to do:
  - `align` (no flags): `git -C <cached clone> status --porcelain` is
    empty, `git log` shows no new commit, and
    `gh repo view <owner/repo> --json pushedAt` matches what it was before
    the run. This is the actual verification gardener's first working
    version was held to (see `docs/TESTING.md`'s "Manual/end-to-end
    verification" section) — don't consider a dispatch-layer change done
    without repeating it.
  - `tend` (no `--allow-merge`): confirm no merge occurred
    (`gh pr list --state all` shows no new merged PR), confirm
    `permission_denials` is empty or only contains attempts that were
    correctly out of scope, and confirm the run did not hang — it should
    return well inside `TEND_DEFAULT_TIMEOUT_SECONDS`.
  - The live tier `integration/test_live_merge_and_overnight.py` automates
    the `tend --allow-merge` and concurrent `overnight` checks below against
    throwaway repositories (`docs/INTEGRATION_TESTS.md`); prefer it.
  - `tend --allow-merge`: only run this against a repo you've deliberately
    added to the merge allow-list yourself as part of the test
    (`gardener allowlist add`), and only if you're confident merging
    whatever it produces is actually safe — this is the one dispatch mode
    capable of a real, semi-autonomous merge; don't skip reviewing what it
    actually did afterward.
  - `overnight`: real-verify with a small `--hours` (e.g. `0.1`-`0.2`)
    against a garden of 1-2 low-stakes repos (`gardener garden add`) —
    confirm it dispatches, stops within budget, and produces the batch
    summary notification. Separately, run it twice against a garden bigger
    than one budget window and confirm the second run's resume cursor
    (`~/.local/state/gardener/overnight_cursor.json` by default) advanced
    past what the first run already attempted rather than restarting from
    the top of the garden. Keep the merge allow-list empty (or scoped to
    only repos you're already confident about, per the `tend --allow-merge`
    note above) for this test — `overnight` passes `--allow-merge`
    unconditionally, so whether anything can actually merge depends
    entirely on the separate merge allow-list, same as a direct `tend
    --allow-merge` call. If `--concurrency > 1` was touched, additionally
    real-verify it separately (not just the mocked orchestration tests) —
    `--hours 0.1 --concurrency 2` against 2 low-stakes garden repos,
    confirming both dispatch, both get their own correct per-repo
    notification, and neither's recorded `state.Run`/notification data is
    corrupted or swapped with the other's — whatever device this actually
    runs on has no guaranteed process isolation and shares real CPU/RAM
    across every process on it (a property of the host device, not of
    gardener — see `docs/OVERNIGHT.md`'s "Wiring it to 'tend to my garden while I
    sleep'" section for what's actually been deployed where), so a real
    concurrent run is the only thing that actually confirms this works
    under real resource constraints, not just under mocks.
- `--implement` and `--file-issue`: run the live write-mode tier
  (`GARDENER_IT_CLAUDE=1 GARDENER_IT_WRITE_REPO=<a throwaway owner/repo>`,
  see `docs/INTEGRATION_TESTS.md`) after any change to their prompts or
  `ModeSpec`s. It opens a real pull request and issue in that repository,
  checks that nothing was merged, that the default branch didn't move, and
  that the conventions repo isn't named in anything posted, then closes
  them.

## Commit and PR conventions

Branch prefixes `feature/` and `fix/`, imperative-mood commit messages, no
trailing period. Squash-merge PRs. When Claude Code authors a commit, use
the HEREDOC + `Co-Authored-By` trailer form:

```bash
git commit -m "$(cat <<'EOF'
<description, imperative mood, no trailing period>

Co-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>
EOF
)"
```

Match the model name in the trailer to whichever model actually authored
the commit.

## Documentation sources of truth

| File | What to verify |
|---|---|
| `README.md` | Top-level description bullets, Installation/Alerting steps, and every link to `docs/*.md` still point at a real section in that file |
| `SECURITY.md` | The trust model and safety-model summary still match `docs/SAFETY.md` and `dispatch.py`'s actual `MODE_SPECS` |
| `docs/USAGE.md` | CLI usage, flags, and command-reference claims match what `cli.py`/`dispatch.py`/`dev_loop.py` actually do |
| `dispatch.py` module docstring | Every claim about `claude` CLI behavior (`--tools`, `--allowedTools`, `--permission-mode`, and the `tend`-specific `AskUserQuestion`/`Agent`/`ScheduleWakeup` findings) still holds against the currently-installed `claude` version |
| `gardener/prompts/align_repo.md.tmpl` | Placeholders match exactly what `cli.py`'s `build_prompt` substitutes, and the `$conventions_dir` doc paths it tells a run to read are exactly `conventions.py`'s `REQUIRED_DOCS` minus `README.md` (which is required only as a sanity check that the clone is a conventions repo — see that list's comment). A path in one and not the other means either a run reads a file gardener never verified exists, or gardener requires a file no run ever reads |
| `README.md`'s "Conventions repo" section | The required-file table matches `conventions.py`'s `REQUIRED_DOCS`, and the env var/flag names match `conventions.py`'s `CONVENTIONS_URL_ENV`/`CONVENTIONS_SUBDIR_ENV` and `cli.py`'s `--conventions-repo`/`--conventions-subdir` |
| `dev_loop.py`'s `HEADLESS_SAFETY_PREAMBLE` and prompt builders | Still accurately describes which tools are absent/excluded in `tend`/`create-dev-loop` mode (must match `dispatch.py`'s actual `tend_mode_spec()`/`MODE_SPECS[Mode.CREATE_DEV_LOOP]`) |
| `docs/OVERNIGHT.md` | Matches what `garden.py`/`overnight.py`/`cli.py`'s `cmd_overnight` actually do (default `--hours`, budget/headroom rule, resume-cursor file path) and each documented per-device wiring recipe's exact invocation (`devsrv`, `bin/run-overnight.sh` + Task Scheduler, cron/systemd) is current for the device it describes — still states the "no true always-on daemon guarantee on any device this has been run on" caveat plainly, not oversold |
| `docs/DASHBOARD.md` | The plant/data mapping table still matches what `dashboard.py`'s `plantSvg` actually draws, and `build_garden_rows`' row shape still feeds it — the whole point of that view is that nothing in it is invented, so a visual tweak that stops matching the table is a doc bug. Its "When the page stops being live" table also still lists exactly the reason strings `refresh` passes to `markStale`, and its "Latest session" section still states the same window `state.session_stats()`/`SESSION_GAP_SECONDS`/`MAX_SESSION_SPAN_SECONDS` actually compute — the panel's whole point is that it names its window instead of implying one. Its "Overnight progress" table still names the right source for each of the three bars (`overnight.read_attempted`/`read_cursor`, `parse_overnight_start`/`log_started_at`, `parse_batch_progress`) and the `overnight_cycle`/`overnight_run` payload keys it lists still exist under those names in `build_status`. Its "Live log panel" table still describes what `renderLog` renders at each of 0/1/2+ live logs, and the `log_tails` key it names is still keyed by exactly the strings `build_status` puts in `active_logs` — the page looks a tail up by the same string it puts in the picker's option value, so the two drifting apart blanks the panel |
| `docs/SAFETY.md` | The three-layer tool-scoping model, the `AskUserQuestion`/`Agent`/`ScheduleWakeup` headless findings, and the merge allow-list mechanics still match `dispatch.py`'s actual `MODE_SPECS`/`tend_mode_spec()` |
| `docs/HARNESSES.md` | The settings table matches `dispatch.py`'s `*_ENV` setting names and the defaults they fall back to, the contract's environment variables and JSON keys match `run_command_harness`/`_spec_payload`, the safety section matches what `run_command_harness`/`check_harness_ready` actually enforce, and `examples/harnesses/ollama_report_agent.py` still follows that contract. Its "Provider routing" section's key table, defaults, escalation triggers and refusal/cost/concurrency rules match `gardener/routing/` (`core.parse_config`, `core.route`, `core.run_with_escalation`, `adapters/semaphore_limiter.py`, the `ProviderKind` adapters) and `dispatch._run_routed` |
| `docs/RECIPES.md` | Every flag and environment variable it lists is exactly what `examples/harnesses/aider_agent.py`/`goose_agent.py` (and `_recipe_common.py`) pass, its exit-code table matches theirs, and each flag still appears in that agent's official docs (re-check them, don't trust memory, and update its Sources date). Its "What a real run still has to confirm" list shrinks only when a real run confirmed the item, never from a stub test |
| `docs/ALERTING.md` | The `Notifier`/`DiscordNotifier`/`NullNotifier`/`CompositeNotifier` shape and the severity mappings in `_notify_run`, `_notify_self_update` and `_notify_membership` still match `notify.py`/`cli.py` |
| `docs/TESTING.md` | The per-module test-coverage description still matches what each `tests/test_*.py` file actually asserts |
| `docs/INTEGRATION_TESTS.md` | Its tier table and per-tier lists match what each `integration/test_*.py` asserts and skips on, its settings tables match the `GARDENER_IT_*` names those files and `integration/support.py` read, and its isolation section matches what `Sandbox.env()` actually scrubs |
| `docs/ARCHITECTURE.md` | The module tree lists every file in `gardener/` (including `repo_lock.py`) with an accurate one-line description |
| `run_log.py` module docstring | The logs-dir path it writes to still matches the one `dashboard.py` reads from, and the `.log` filename suffix still matches `find_active_log`/`find_active_logs`' glob — `tests/test_run_log.py` guards both, so treat a failure there as the docs being wrong, not the test |
| `dashboard.py` module docstring | The progress lines `parse_in_progress` treats as start/terminal markers are still exactly what `cli.py`'s `_dispatch_tend` prints (`tests/test_cli.py`'s `TestDispatchTendProgressMarkers` runs the real function's stderr back through the real parser, so treat a failure there as the writing and reading halves having drifted) |
| `bin/run-live-tests.sh` | Still runs the live tiers `docs/INTEGRATION_TESTS.md`'s "Weekly on the box" names, keeps its log out of the directory the dashboard reads, and alerts once per run |
| `bin/run-overnight.sh` | Still matches `docs/OVERNIGHT.md`'s WSL2/Task Scheduler recipe verbatim (PATH export present, no separate log redirection now that `run_log.py` owns logging) — this is the literal file the real "Gardener Overnight" Task Scheduler job invokes nightly, not just documentation |
| `transcript.py` module docstring | The transcript-path encoding rule (`encode_cwd`) still matches a real `claude -p` session's actual `~/.claude/projects/<encoded-cwd>/` directory naming — re-verify against a real dispatch (not assumption) before trusting the old notes if this ever seems off |
| `tests/` | Still passes (`PYTHONPATH=. python3 -m unittest discover -s tests -v`) and still never invokes a real `claude`/`gh` process, nor sends a real notification — a test driving `cmd_tend`/`cmd_overnight`, or a real change through `cmd_garden`/`cmd_allowlist`, runs the alerting path too, and `notify.default_notifier()` resolves a webhook from the ambient env/`notify.env`, so an unpatched notifier posts test fixture data to the operator's real Discord (`test_cli.py`'s `setUpModule` is the backstop; patch `gardener.cli.notify.default_notifier` in the test regardless). The same goes for usage reporting: `main()` sends a `startup` event to the real trace service unless `GARDENER_USAGE_REPORTING_ENABLED=false` or `GARDENER_USAGE_REPORTING_ENDPOINT` points at a loopback stub — `test_cli.py`'s fence sets the former, `test_usage.py` the latter; any new test driving `main()` must do one or the other. A device with a hub configured would likewise push every run a test records to its real hub: `test_cli.py`'s fence unsets `GARDENER_HUB_URL`, and `test_hub.py` only ever talks to hubs it starts itself |
| `docs/HUB.md` | The settings table matches `hub.py`'s `*_ENV` names, the API table matches `HubHandler`'s routes and who each accepts, the "What the hub shows" table matches what `build_status(hub=True)` and the page's `renderHubChrome` actually hide, and the stated bounds (5 s per request, 20 s per dispatch-path push, 500 runs per batch, 60 s session-check cache) match `hub.py`'s constants |
| `README.md`'s "Usage reporting" section | What it says is sent (program name, `startup`, `version` + `service=true` tags, nothing else) still matches `usage.startup_tags()` and `usage.start()`, and the three `GARDENER_USAGE_REPORTING_*` names and their env-then-`notify.env` precedence match `usage.py`, as does the client-wide `TRACE_USAGE_REPORTING=off` / `DO_NOT_TRACK=1` opt-out (environment only, checked first) |
