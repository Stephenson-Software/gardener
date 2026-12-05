# Coding-agent recipes

gardener's write modes (`implement`, `file-issue`, `tend`) can be handed to
an existing open-source coding agent instead of Claude Code, through the
[`command` harness](HARNESSES.md#the-command-contract). gardener builds no
agent of its own for this: each recipe is a small, stdlib-only wrapper script
that translates gardener's contract into one agent CLI's non-interactive run
and prints the JSON result gardener reads.

| Recipe | Agent | Endpoint | Modes it serves | What the model can touch |
|---|---|---|---|---|
| [aider](#aider-implement) | [aider](https://github.com/Aider-AI/aider) | OpenAI-compatible | `implement` | Files in the clone, and local commits. No shell. The wrapper pushes and opens the PR |
| [goose](#goose-implement-file-issue-tend) | [goose](https://github.com/aaif-goose/goose) | OpenAI- or Anthropic-compatible | `implement`, `file-issue`, `tend` | A full shell, as your user |

**Read [What you give up](#what-you-give-up) before using either.** These
agents enforce none of gardener's `ModeSpec` scoping, which is why gardener
still refuses every write mode on the `command` harness until you list it in
`GARDENER_HARNESS_ALLOW_UNSCOPED`. Neither recipe changes that, and a routing
file can't either.

**Tested against stand-ins only.** Both wrappers are covered by offline tests
(`tests/test_harness_recipes.py`) that run them through gardener's real
command-harness reader against fake `aider`, `goose` and `gh` binaries and a
loopback stand-in for the model endpoint. Neither has been run against a real
agent install or a live model. [What a real run still has to
confirm](#what-a-real-run-still-has-to-confirm) lists what that leaves open.

Every flag the wrappers pass was taken from each project's official
documentation, as of the dates under [Sources](#sources), not from memory. If
an agent's CLI has changed since, the wrapper fails loudly (the agent rejects
the flag and exits non-zero), not silently.

## Exit codes

Both wrappers use the same codes, so routing and `overnight` treat them the
same way:

| Exit | Meaning | gardener sees |
|---|---|---|
| `0` | The agent finished | A completed run |
| `1` | The agent failed, made nothing (aider), changed the clone in `file-issue` (goose), or was still running at the deadline | A failed run (routing trigger `error`) |
| `2` | Refused before starting: a mode it doesn't serve, a missing model or provider, a clone it won't run in | A failed run |
| `75` | Not available on this device now: the agent or `gh` isn't installed, the endpoint is unreachable or answers 5xx, the key is missing, or (aider) the endpoint rejected it | `blocked` (routing trigger `tempfail`): a routed run moves to its next provider, and `overnight` stops its batch without advancing the resume cursor |

**Timeouts.** Each wrapper runs the agent until gardener's
`GARDENER_HARNESS_TIMEOUT` less a reserve (aider 180 s for the push and PR,
goose 30 s; never more than a quarter of the timeout), then kills the agent's
whole process group and reports exit `1` with the output so far. So the run is
recorded as a failure with the agent's output, not as a bare gardener
`timeout`. A slow model needs a longer `GARDENER_ALIGN_TIMEOUT` /
`GARDENER_TEND_TIMEOUT` (see [HARNESSES.md](HARNESSES.md#configuration)).

## aider (`implement`)

[`examples/harnesses/aider_agent.py`](../examples/harnesses/aider_agent.py).
aider edits files and commits them; it has no general shell. That makes it a
narrower agent than `implement` on Claude Code (which may run `git` and some
`gh pr` verbs), and the wrapper does the rest itself:

1. Refuses every mode but `implement`; a clone with uncommitted changes
   (aider would commit them); and a clone with its own `.aider.conf.yml` or
   `.env` at the root. aider loads both from the repository on every run, and
   either could point it at another endpoint, model or command.
2. Probes `GET $OPENAI_API_BASE/models` with the key. Unreachable, 5xx, or
   401/403: exit `75`. The error names `$OPENAI_API_KEY`, never the key.
3. Creates a branch (`feature/gardener-aider-<UTC time>`), writes the prompt
   to a temporary file outside the clone, and runs:

   ```
   aider --model <GARDENER_HARNESS_MODEL> --message-file <prompt>
         --yes-always --no-suggest-shell-commands --no-auto-test --no-gitignore
         --no-check-update --no-show-release-notes --analytics-disable
         --no-show-model-warnings --no-detect-urls --no-fancy-input --no-pretty
         --no-stream --no-restore-chat-history
         --chat-history-file <tmp> --input-history-file <tmp>
         --read <each .md file in the conventions repo, up to 40>
   ```

4. Removes aider's untracked `.aider*` cache from the clone.
5. If aider made at least one commit, runs `git push -u origin <branch>` and
   `gh pr create --head <branch>`, titled with the first commit's subject.
   The body lists the commits and says, in the passive voice, that the
   changes were made by aider and not reviewed by a person, plus gardener's
   attribution line. **It never runs `gh pr merge`**, whatever
   `merge_allowed` says.

Why those flags: `--message-file` runs one instruction and exits;
`--yes-always` answers aider's confirmations (adding files, creating files),
since nobody is there to; `--no-suggest-shell-commands` stops aider from
proposing shell commands, which `--yes-always` would otherwise run;
`--no-auto-test` keeps a test command from running; `--no-gitignore` stops it
editing the repo's `.gitignore`; the history files go to a temporary
directory instead of the clone; the rest stop update checks, analytics,
prompts about unknown models and terminal formatting.

aider exits `0` after `--message-file` even when the model call failed, so
the wrapper can't tell "nothing to do" from "the model never answered": **a
run with no commits is recorded as a failure**, with aider's output. aider
can't see files outside the repository on its own, so the conventions repo's
Markdown files are passed with `--read` (read-only). It does not see
non-Markdown files there.

Configuration, in gardener's environment (aider reads the endpoint and key
from the environment itself; they never go on a command line):

```bash
export GARDENER_HARNESS_ALLOW_UNSCOPED=implement
export OPENAI_API_BASE=http://your-model-server.example:8000/v1   # includes /v1
export OPENAI_API_KEY=...                                          # any value if the server has no key
# optional: AIDER_BIN, AIDER_RECIPE_BRANCH_PREFIX, AIDER_RECIPE_RESERVE (180),
#           AIDER_RECIPE_MAX_READ (40), AIDER_RECIPE_PR_FOOTER
```

The model id takes aider's `openai/` prefix for an OpenAI-compatible server
(`openai/<model the server serves>`).

Without routing:

```bash
export GARDENER_HARNESS=command
export GARDENER_HARNESS_COMMAND="python3 /path/to/gardener/examples/harnesses/aider_agent.py"
export GARDENER_HARNESS_MODEL=openai/local-coder
gardener align --repo owner/repo --implement
```

As a routing provider (checked with gardener's own routing-file parser):

```json
{
  "providers": {
    "aider-local": {"harness": "command",
                    "command": ["python3", "/path/to/gardener/examples/harnesses/aider_agent.py"],
                    "model": "openai/local-coder", "cost": "free", "local": true,
                    "context_tokens": 32768, "modes": ["implement"], "max_tier": "S"},
    "claude": {"harness": "claude-code"}
  },
  "rules": [
    {"modes": ["implement"], "tiers": ["S"], "providers": ["aider-local", "claude"]},
    {"providers": ["claude"]}
  ]
}
```

## goose (`implement`, `file-issue`, `tend`)

[`examples/harnesses/goose_agent.py`](../examples/harnesses/goose_agent.py).
goose is a general agent: its built-in `developer` extension gives the model
a shell and a file editor. It can do everything the three write modes need,
and everything else your user account can do.

1. Refuses `report` (use Claude Code or the
   [Ollama report agent](HARNESSES.md#ollama-report-mode-included)) and
   `create-dev-loop`; a `GOOSE_PROVIDER` other than `openai` or `anthropic`;
   and a run with no model.
2. Checks the provider's key variable is set, and that the provider's host
   (`OPENAI_HOST` or `ANTHROPIC_HOST`, else goose's default) answers HTTP at
   all. Unset key, unreachable host or 5xx: exit `75`. (Unlike aider's probe
   this sends no key, so a wrong key is only found by the run itself.)
3. For `tend`: replaces the prompt's `/<slug>-dev-loop` line with the
   command's text, using gardener's own `dev_loop.inline_command` (the same
   lookup the lean Claude Code path uses). goose has no slash commands. This
   needs gardener importable by the Python that runs the wrapper.
4. Runs, with the prompt on stdin:

   ```
   goose run --no-session --quiet --output-format text
             --provider <GOOSE_PROVIDER> --model <GARDENER_HARNESS_MODEL>
             --with-builtin developer --max-turns 300
             --system <the spec, restated as instructions>
             --instructions -
   ```

   with `GOOSE_MODE=auto` (goose's approve modes wait for a person, and a
   headless run has none) and `GOOSE_TELEMETRY_ENABLED=false` unless you set
   it. The `--system` text tells the model its mode, the allowed tool
   patterns, whether it may merge, and that nobody will answer questions.
5. Puts a `gh` shim first on goose's `PATH`. It passes through only the `gh`
   subcommands `GARDENER_HARNESS_SPEC` lists (`gh pr create`, `gh issue`, and
   so on; `gh pr merge` only when `merge_allowed`) and refuses the rest
   (`gh api`, `gh pr review`, `gh pr merge`).
6. For `file-issue`: compares `HEAD` and `git status` before and after, and
   fails the run if the clone changed. On Claude Code that mode has no
   file-writing tools at all.
7. Prints goose's output as the result. With `--quiet`, goose prints only
   the model's response, which is where gardener's prompt asks for the
   `GARDENER_SUMMARY:` line.

Configuration:

```bash
export GARDENER_HARNESS_ALLOW_UNSCOPED=implement,file-issue   # add tend only if you accept the shell
export GOOSE_PROVIDER=openai
export OPENAI_HOST=http://your-model-server.example:8000      # root, no path
export OPENAI_BASE_PATH=v1/chat/completions                    # goose's default; change if your server differs
export OPENAI_API_KEY=...
# or: GOOSE_PROVIDER=anthropic, ANTHROPIC_HOST=..., ANTHROPIC_API_KEY=...
# optional: GOOSE_BIN, GOOSE_RECIPE_MAX_TURNS (300), GOOSE_RECIPE_RESERVE (30)
```

goose reads its key from the environment or its own config/keyring. The
wrapper requires it in the environment, so that a device without it
configured is skipped (`75`) rather than started.

```json
{
  "providers": {
    "goose-local": {"harness": "command",
                    "command": ["python3", "/path/to/gardener/examples/harnesses/goose_agent.py"],
                    "model": "local-coder", "cost": "free", "local": true,
                    "context_tokens": 65536, "modes": ["implement", "file-issue"], "max_tier": "M"},
    "claude": {"harness": "claude-code"}
  },
  "rules": [
    {"modes": ["implement", "file-issue"], "tiers": ["S", "M"], "providers": ["goose-local", "claude"]},
    {"providers": ["claude"]}
  ]
}
```

Both recipes take their endpoint from the environment, so two providers that
both use `OPENAI_API_KEY` (aider and goose against different servers, say)
share one key variable. Run them under separate gardener environments if that
matters.

**Escalation and write modes.** A write-mode run that fails may already have
done something: pushed a branch, opened a PR or an issue. By default routing
then hands the same job to the next provider, which can produce a duplicate.
For a write-mode rule, consider `"escalate_on": ["blocked", "tempfail"]` so
only "this provider isn't available" escalates, not "it ran and failed".

## What you give up

On Claude Code, gardener *enforces* each mode's scope: it builds the `claude`
argv with `--tools`, `--allowedTools` and `--permission-mode`, so a tool or
command outside the mode is never available to the model
([SAFETY.md](SAFETY.md)). On the `command` harness gardener can only hand the
same spec to the program as `GARDENER_HARNESS_SPEC`. aider and goose do not
read it. Concretely:

- **Merge protection is not structural.** With Claude Code, `gh pr merge` is
  absent unless the repo is on the merge allow-list and `--allow-merge` was
  passed. With aider, merging is impossible only because the model has no
  shell and the wrapper never merges. With goose, the model has a shell: the
  `gh` shim stops a model that runs `gh pr merge` as told, but the model can
  call the real `gh` by its full path, call the GitHub API with `curl`, or use
  any credential your user has. **Do not put a repo on the merge allow-list
  for a goose provider unless you would accept an unreviewed merge there.**
- **Command scoping is gone (goose).** `implement` on Claude Code allows only
  `git` and six `gh pr` verbs; goose can run anything: package installs,
  network calls, writes outside the clone, reads of your home directory and
  its credentials. `GOOSE_MODE=auto` approves all of it. The `--system` text
  asks the model to stay in scope; it is a request.
- **`file-issue` is checked after the fact (goose).** A run that edits the
  clone is failed, as gardener does for report mode, but anything it did
  elsewhere (a push, a second issue, an API call) is not seen.
- **The repository can steer the agent.** aider reads `.aider.conf.yml` and
  `.env` from the repo (the wrapper refuses to run in a clone that has them),
  and from your home directory (it does not check those). goose loads the
  extensions its own config enables, and both read the repo's files into the
  model's context, where a hostile repository can put instructions. Claude
  Code has the same prompt-injection exposure, but its tool scoping bounds
  what an injected instruction can do; here nothing does.
- **No permission denials are reported.** The result's `permission_denials`
  is always empty: these agents don't report refused actions in a form the
  wrappers can read.
- **No cost or token accounting.** Neither wrapper reports `total_cost_usd`
  or `usage`, so gardener records both as unknown, and a provider `budget`
  can only count runs, not tokens.

That is why gardener still refuses `implement`, `file-issue` and `tend` on
the `command` harness unless `GARDENER_HARNESS_ALLOW_UNSCOPED` lists them
([HARNESSES.md](HARNESSES.md#safety)). Listing a mode there is your statement
that the command enforces the spec, and neither of these does. Opt in per
mode (`implement` for aider; add `file-issue`, then `tend`, for goose only as
you accept each), against repos you would let an unsupervised agent with
your credentials touch, ideally as a separate OS user whose GitHub token can
reach only those repos.

## What a real run still has to confirm

The offline tests check the wrappers' side: the argv and environment they
build, the exit codes, the timeout and process-group kill, the `gh` shim, and
that gardener's reader parses every result. They do not check the agents.
Before trusting a recipe, a real run (against a throwaway repository, as
[INTEGRATION_TESTS.md](INTEGRATION_TESTS.md)'s write-mode tier does for
Claude Code) still has to confirm:

1. **aider:** that the installed version accepts every flag above, together;
   that `--message-file` with `--yes-always` runs to completion without
   waiting for input when stdin is closed; that it creates and commits new
   files (the conventions gaps are often missing files) rather than only
   editing ones it was given; that `--read` files outside the repository are
   read; that a model it doesn't know (`openai/<custom>`) works with
   `--no-show-model-warnings` and doesn't block on a context-size question;
   and what it prints, and exits with, when the endpoint fails mid-run.
2. **aider:** that only the untracked `.aider*` cache is left in the clone
   (no other file aider writes there), and what `--attribute-author` (on by
   default) does to commit authorship on the target repo.
3. **goose:** that the installed version accepts `--system`, `--max-turns`,
   `--with-builtin developer` and `--instructions -` together with
   `--no-session --quiet`; that `GOOSE_MODE=auto` never stops for approval;
   that `--quiet` output contains the model's final answer (with
   `GARDENER_SUMMARY:`); and what it exits with when the model call fails or
   the turn limit is hit (the wrapper treats any non-zero exit as a failure,
   and does not know which codes goose uses).
4. **goose:** that `--with-builtin developer` is enough on a machine whose
   goose config enables other extensions, and which of those still load.
5. **goose:** that the model's shell commands find the `gh` shim (that the
   developer extension's shell inherits `PATH` from goose's environment).
6. **Both:** that a capable model served over the endpoint actually completes
   `implement` (a PR that closes real gaps), and for goose `file-issue`
   (exactly one issue) and `tend`, often enough to set `modes` and `max_tier`
   from. Until then, keep the provider's `modes` at what you've seen work.
7. **Both:** that the attribution and passive-voice requirements in
   gardener's prompt reach what gets posted (aider's PR body is written by the
   wrapper; its commit messages are written by aider).

## Sources

Flags and environment variables were taken from each project's own
documentation, read on 2026-12-05:

- aider: [Scripting aider](https://aider.chat/docs/scripting.html) and
  [Options reference](https://aider.chat/docs/config/options.html)
  (`aider/website/docs/` in [Aider-AI/aider](https://github.com/Aider-AI/aider),
  latest release v0.86.0), [OpenAI compatible
  APIs](https://aider.chat/docs/llms/openai-compat.html), and `aider/main.py`
  for what `--message-file` returns and which config files it loads.
- goose: [CLI commands](https://github.com/aaif-goose/goose/blob/main/documentation/docs/guides/goose-cli-commands.md),
  [Running tasks](https://github.com/aaif-goose/goose/blob/main/documentation/docs/guides/running-tasks.md),
  [Environment variables](https://github.com/aaif-goose/goose/blob/main/documentation/docs/guides/environment-variables.md)
  and [Providers](https://github.com/aaif-goose/goose/blob/main/documentation/docs/getting-started/providers.md)
  in [aaif-goose/goose](https://github.com/aaif-goose/goose) (latest release
  v1.62.0).

opencode was considered as a third recipe and left out: its current CLI
documentation describes `opencode run` but not, at the time of writing, the
flags a non-interactive run needs (model selection, output format, permission
behaviour without a person), and this page doesn't guess flags.
