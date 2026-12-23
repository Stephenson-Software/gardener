# Architecture

Stdlib-only Python — no third-party pip dependencies: no build step,
nothing to audit or pin. gardener shells out
to three external CLIs (`git`, `gh`, `claude`) rather than reimplementing
git hosting, GitHub API auth, or an agent loop — that's a process
dependency, not a pip one, and is the same shape other local tooling here
uses.

```
gardener/
  gardener/
    __init__.py      — package docstring and __version__; no runtime logic
    __main__.py      — `python3 -m gardener` entry point (delegates to
                       cli.main, same as the `gardener` console script)
    cli.py           — argparse CLI (align, tend, allowlist, garden, overnight,
                       score, ps/stop/kill, doctor, status, route, eval,
                       hub, tail-transcript, dashboard, update), prompt building,
                       orchestration
    dispatch.py      — the safety-gated subprocess wrapper around the agent:
                       `claude -p` by default (Mode/ModeSpec definitions and
                       tend_mode_spec() for every mode, including tend's
                       per-invocation merge gate), or a configured `command`
                       harness via run_agent (see docs/HARNESSES.md); also the
                       lean opening-request profile, the `gh pr merge` deny
                       rule for runs that aren't merge-eligible, token usage
                       from each result, and the routed path (_run_routed)
    endpoint.py      — AnthropicEndpoint: the child environment that points
                       `claude` at an Anthropic-compatible endpoint (base URL,
                       key read from a named env var, model ids, context
                       window), used by routing's `anthropic-endpoint` kind
    dev_loop.py      — resolves/derives a target repo's <slug>-dev-loop skill,
                       builds the create-dev-loop and tend prompts (including
                       the headless-safety preamble)
    outside_text.py  — before a tend dispatch, lists only the open issues and
                       PRs written entirely by owners, members and
                       collaborators (one `gh api graphql` lookup) for the
                       prompt and counts the rest as withheld; when that
                       can't be established, nothing is listed and the run
                       is not merge-eligible
    merge_allowlist.py — local JSON allow-list of repos `tend --allow-merge`
                       is permitted to actually merge PRs in
    garden.py        — local JSON opt-in list of repos `gardener overnight`
                       is permitted to tend unattended (independent of the
                       merge allow-list above — see garden.py's docstring)
    overnight.py     — pure budget/rotation/batching/resume-cursor/outcome-
                       classification logic for `gardener overnight`;
                       cli.py's cmd_overnight composes it with real time and
                       a real (in-process, optionally concurrent via
                       ThreadPoolExecutor) tend dispatch
    quota.py         — the overnight usage pre-flight: one read-only probe
                       through run_agent, reset-time parsing for usage-limit
                       messages, and whether waiting for a reset fits the
                       night's budget (pure apart from the injected runner)
    parpt.py         — autonomous Parpt scoring for `gardener score` and
                       `overnight --strategy parpt`: the questionnaire,
                       reply parsing, score storage + Parpt-format export,
                       staleness selection and RICE ordering (pure; cli.py
                       does the gh fetch and report-mode dispatch)
    provider_eval.py — `gardener eval <provider>`: three fixed graded tasks
                       (report-s, edit-s, edit-m) in throwaway local repos,
                       dispatched through a one-provider RoutingService,
                       graded mechanically, written as an evidence file
                       under <state>/evals/; never writes routing.json
    reach.py         — optional real-usage signals for scoring's reach
                       questions (trace startups, SpigotMC and plugin-site
                       downloads), matched to garden repos by name or
                       GitHub link; pure parsers plus one never-raising
                       fetch per scoring pass
    broken.py        — broken-first ordering for `--strategy parpt`: red
                       default-branch CI (batched `gh api graphql`) and
                       release-gate holds from a quartermaster-style
                       ledger, with a per-night limit and a cooldown; pure
                       parsers/ordering plus one never-raising fetch
    conventions.py   — resolves the configured conventions repo URL (no
                       built-in default) and clones/refreshes its local cache
    state.py         — SQLite-backed run history (each row carrying a
                       run_uuid, the device that dispatched it, its routing
                       provider and its token counts), the one
                       default_state_dir() every module builds its
                       $GARDENER_STATE_DIR paths from, plus
                       repo_stats()'s
                       all-time per-repo aggregates for the garden view and
                       session_stats()' newest-contiguous-burst window for
                       the dashboard's headline panel
    repo_lock.py     — cross-process, per-repo fcntl.flock exclusion so two
                       gardener invocations never clone/checkout/dispatch
                       against the same shared clone directory at once (see
                       Usage's "Concurrent dispatch safety")
    routing/         — optional per-repo/per-mode provider routing
                       (docs/rfcs/provider-routing.md), as ports and
                       adapters: model.py (domain values), core.py (pure
                       policy: routing.json validation, route, escalation),
                       ports/ (one protocol per file: ProviderKind,
                       HealthProbe, Readiness, RepoProfiler, RoutingSource,
                       ConcurrencyLimiter, UsageLedger, AgentRunner,
                       RoutingObserver),
                       adapters/ (one implementation per file: the
                       claude-code, command and anthropic-endpoint provider
                       kinds, the HTTP health probe and AssumeHealthy,
                       DispatchReadiness and DispatchRunner over dispatch.py,
                       the filesystem profiler, the routing.json source,
                       per-provider semaphore slots, the run-history usage
                       ledger for budgets, and the stderr/null observers),
                       service.py (RoutingService, the composition root),
                       __main__.py (`python -m gardener.routing`, the same
                       explanation as `gardener route` for any checkout,
                       without readiness checks). Called by
                       dispatch.run_agent when a routing file exists, by
                       `gardener route` to explain a decision, and by
                       `overnight` to plan batches. The core never imports
                       adapters (tests/test_routing.py enforces it)
    doctor.py        — read-only pre-flight checks over gardener's own local
                       state (required CLIs, gh auth, state dir, every cache
                       clone's refresh-readiness, and whether each garden/
                       allow-list entry still resolves to itself on GitHub)
                       behind `gardener doctor`; reports findings and the
                       command to fix each, never repairs anything itself
    selfupdate.py    — fast-forwards gardener's own checkout to origin (never
                       a target repo) for `gardener update` and, by default,
                       at the start of `gardener overnight`; a dirty tree,
                       detached HEAD, or diverged branch all skip rather than
                       force anything (see Usage's "Self-update" section)
    hub.py           — optional shared run history (RFC 0007): the device side
                       (hub.env config, outbox push after every record,
                       `hub sync`) and the hub itself (`hub serve`: the
                       dashboard handler behind basic/UserAuth auth over a
                       combined store, plus the /api/v1 push/read endpoints,
                       and the heartbeat route/`device_live` table of RFC 0010)
    heartbeat.py     — live-state heartbeats while a dispatch runs (RFC 0010):
                       a daemon thread sending the hub a structured snapshot
                       (no log or transcript text) every N s, plus a final
                       `ending` beat; never affects the dispatch
    notify.py        — pluggable outcome notifications (Notifier/DiscordNotifier/NullNotifier)
    usage.py         — one `startup` usage event per CLI invocation, tagged
                       version + service=true + install (random ID kept in
                       $GARDENER_STATE_DIR/trace-install-id), sent to trace; settings via
                       GARDENER_USAGE_REPORTING_{ENABLED,ENDPOINT,KEY} (env
                       var, then notify.env — the same precedence notify.py
                       uses); never raises, never blocks, never prints
    trace_client.py  — trace-client-python, vendored unmodified (stdlib
                       only); the daemon-thread sender usage.py drives
    transcript.py    — live transcript-file discovery (encoding rule + bounded
                       poll, run from a background thread `dispatch.run_claude`
                       starts) and the `gardener tail-transcript` pretty-printer
    run_log.py       — tees a dispatching run's stderr narration to
                       <state>/logs/<command>-<stamp>.log, which is the file
                       dashboard.py's live panels read back (see Usage's
                       "Run logs")
    sessions.py      — registry of live dispatching processes under
                       <state>/sessions/<id>.json, behind `gardener ps`/
                       `stop`/`kill`; liveness is an fcntl.flock probe (not a
                       pid check) and stopping signals the session's whole
                       /proc-walked process tree, so a dispatched claude and
                       its builds can't outlive it (see Usage's "Listing and
                       stopping sessions")
    dashboard.py     — read-only stdlib http.server UI over the run history,
                       garden/allow-list files, and the active run log;
                       build_garden_rows() joins the first three into the
                       garden view's table/plant-plot rows
    live.py          — the dashboard's /live page: per-slot activity read
                       incrementally from each dispatch's transcript, run
                       pace, and the usage-limit gauge (see Dashboard's
                       "The live view")
    garden3d.py      — serves the 3D garden page at /3d (web/garden3d.html
                       plus the committed web/garden3d.{js,wasm} that
                       garden3d/build.sh builds from garden3d/main.cpp with
                       the Strata engine, and the Strata web kit's
                       web/strata-{kit,loader}.js, vendored in
                       strata-kit/ and shared with Fleet City) for both the
                       dashboard and the hub
                       (see Dashboard's "The 3D garden")
    fleetcity.py     — Fleet City (RFC 0026) on the hub: build_city() joins
                       the hub's runs, garden lists and heartbeats with an
                       optional fleet snapshot and lays the city out for
                       /api/city; serves /city (web/city.html plus the
                       committed web/city.{js,wasm} that fleetcity/build.sh
                       builds from fleetcity/main.cpp on the same vendored
                       Strata web kit as /3d, and the kit's two scripts);
                       render_still() draws
                       it headless for `hub city-still` (see Hub's "Fleet City")
    fleetweather.py  — weather over Fleet City (RFC 0032): reads trace's
                       usage window with a reader credential at most once a
                       minute, maps programs to repositories from the hub's
                       programs.json, and classifies one weather cell per
                       building for /api/city and the still; off unless
                       GARDENER_HUB_WEATHER is on (see Hub's "Weather")
    prompts/align_repo.md.tmpl — the prompt template dispatched to Claude
    web/             — static files garden3d.py and fleetcity.py serve: the
                       /3d and /city pages and their committed js/wasm
                       builds, plus the vendored Strata web kit scripts
  tests/             — unit tests, one test_<module>.py per module above
                       that has runtime logic (every module but __init__.py
                       and __main__.py; see docs/TESTING.md for what each
                       one covers)
  examples/harnesses/ — reference `command` agent harnesses (see
                       docs/HARNESSES.md); not imported by gardener
```

## Relationship to a conventions repo

`align` treats an operator-configured **conventions repo** as its only
source of truth for what "aligned" means. `conventions.py` resolves that
repo's URL from `--conventions-repo` or `$GARDENER_CONVENTIONS_URL`, clones
a local cache of it (default `~/.cache/gardener/conventions`, refreshed on
every run unless `--no-refresh-conventions` is given), and reads its
`ALIGNMENT_PROMPT.md`, `ALIGNMENT_CHECKLIST.md`, and every doc under
`docs/` to build the prompt it dispatches. gardener adds no conventions of
its own beyond the safety/dispatch mechanics described above — it doesn't
decide what a README or CI workflow should look like.

There is deliberately **no default conventions repo**. A baked-in default
would make gardener quietly opinionated about every target repo it touches,
which is exactly the thing this separation exists to prevent — so `align`
raises `ConventionsError` with setup instructions instead of guessing. See
[README.md's "Conventions repo"](../README.md#conventions-repo) for the
required layout, which `verify_complete` enforces as a file-existence
contract only, never a content one.

## Relationship to create-dev-loop

`tend`/`garden`/`overnight` dispatch a target repo's own
`<slug>-dev-loop` skill, generated by
[`create-dev-loop`](https://github.com/dmccoystephenson/create-dev-loop) —
a separate open-source project. `dev_loop.py` is the seam: it derives the
skill slug from the repo name, detects whether the skill already exists,
and builds the bootstrap prompt that invokes `/create-dev-loop` when it
doesn't. gardener never generates skill content itself, the same way it
never authors convention content — both are inputs it orchestrates.
