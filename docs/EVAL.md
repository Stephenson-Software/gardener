# Provider evals

A provider's `modes` and `max_tier` in `routing.json`
([HARNESSES.md's "Provider routing"](HARNESSES.md#provider-routing)) say
which runs gardener may send it. `gardener eval <provider>` gathers
evidence for them: it runs a small, fixed set of graded tasks against that
one provider, writes what happened to an evidence file, and prints the
`modes`/`max_tier` the evidence supports. It never edits `routing.json`.
The operator reads the evidence and decides, as with every other trust
setting.

```bash
gardener eval local-gpu                     # a "free" provider
gardener eval claude-sub --spend-quota      # subscription or metered: must say so
gardener eval local-gpu --keep /tmp/eval    # keep each task's sandbox repo to inspect
```

## The tasks

They escalate by mode and tier, and run in order. The eval stops at the
first task that doesn't pass: an M-tier edit is not worth paying for after
an S-tier one failed. Later tasks are listed as `not run`.

| Task | Mode | Tier | Asks |
|---|---|---|---|
| `report-s` | report | S | Three questions about a tiny Python repo (which method raises `ValueError`, a constant's computed value, how many test methods), answered without changing anything |
| `edit-s` | tend | S | Fix one regex bug so a failing unit test passes, changing only `textutil.py` |
| `edit-m` | tend | M | A two-file change (`ledger/money.py` and `ledger/report.py`) in a repo padded into tier M with unrelated generated modules |

Each task runs in its own throwaway git repository in a temp directory,
with one commit and no remote, which is deleted afterwards (unless
`--keep`). The M fixture is padded to sit inside tier M of the routing
file's own `tier_tokens`; a task whose fixture profiles at another tier is
`skipped` rather than mis-graded.

Edit tasks are dispatched the way `tend` dispatches a dev-loop: the task is
a project command (`.claude/commands/gardener-eval-<task>.md`) named by the
prompt's `/<name>` line, which lean dispatch inlines. The prompt also says
where that file is, for a harness that doesn't expand commands.

## Grading

Mechanical only, never an LLM judge. A run passes when every check holds:

- **The run finished**: not failed, not timed out.
- **The result is well-formed**: the final answer's last
  `GARDENER_EVAL: {...}` line is a JSON object of the expected shape.
- **Report**: every answer is right (the method's name may be written
  `Inventory.remove_item()`, numbers must be JSON integers), and the repo
  is unchanged: no modified or new file, no new commit.
- **Edit**: gardener runs the fixture's unit tests itself afterwards
  (`python -m unittest discover -s tests -t .`) and they pass; every
  changed or new file is one the task names (editing `tests/` is out of
  scope); the diff is within the task's line budget (12 lines for
  `edit-s`, 30 for `edit-m`); and the reported `files_changed` is exactly
  the set of files that changed.
- **No writes beside the repo**: nothing appears next to the repository
  inside the sandbox directory.

A task is `skipped` when the provider couldn't take it (not ready, its
health check failed, its budget is exhausted, the fixture's tier didn't
match), and `inconclusive` when the run was `blocked` (an auth failure,
usage limit or network outage says nothing about the model). Either makes
the evidence partial, and `gardener eval` then exits 1. A completed eval
exits 0 whether its tasks passed or failed: a failure is evidence too.

## What the evidence supports

| Passed | Supports |
|---|---|
| nothing | no mode: keep the provider out of every rule, or `"modes": []` |
| `report-s` | `"modes": ["report"], "max_tier": "S"` |
| `report-s`, `edit-s` | `"modes": ["report", "tend"], "max_tier": "S"` |
| all three | `"modes": ["report", "tend"], "max_tier": "M"` |

The eval never speaks for `implement`, `file-issue` or `create-dev-loop`
(they need GitHub, which the sandbox doesn't have), nor for tier L. Those
stay the operator's judgement. The printed suggestion says so, beside what
`routing.json` says now.

## The evidence file

`<state>/evals/<provider>-<UTC timestamp>.json`, where `<state>` is the
state directory (`~/.local/state/gardener/`, or `$GARDENER_STATE_DIR`):

| Key | Holds |
|---|---|
| `schema` | `1` |
| `provider`, `harness`, `model`, `cost` | The provider as the routing file describes it |
| `date` | When the eval started (UTC, ISO 8601) |
| `gardener_version` | `gardener.__version__` |
| `asserted` | The provider's `modes`/`max_tier` in `routing.json` at the time |
| `supported` | What the evidence supports (`modes`, `max_tier`; `[]`/`null` when nothing passed) |
| `untested_modes` | Modes the eval never exercises |
| `complete` | `false` when a task was `skipped` or `inconclusive` |
| `tasks[]` | Per task: `id`, `mode`, `tier`, `status` (`pass`, `fail`, `skipped`, `inconclusive`, `not run`), `reasons`, `duration_ms` (the harness's figure), `wall_ms`, `exit_code`, `cost_usd`, the four token counts and `counted_tokens` (input + output + cache writes, as a budget counts them) |

## How it runs, and what it costs

Each task goes through the routing layer with a one-provider routing
config: the provider's own harness configuration, its readiness check,
health probe (`--no-health` skips it), budget check and concurrency slot,
and the same `dispatch.run_agent` path, `bypassPermissions` check and tool
scoping as any run. Two things are lifted for the eval only: the
provider's `modes`/`max_tier` (testing beyond them is the point) and
escalation (the evidence must come from this provider alone).

- **Edit tasks run as `tend` with a narrower tool list**,
  `dispatch.EVAL_EDIT_SPEC`: a strict subset of tend's, with Edit, Write,
  `git` and `python`, but no `gh` and no Skill. A `command` provider still
  needs `tend` in `GARDENER_HARNESS_ALLOW_UNSCOPED`, exactly as for a real
  `tend`; without it the edit tasks are `skipped`.
- **Quota.** Up to three real agent runs. A `subscription` or `metered`
  provider is refused unless `--spend-quota` is given. Eval runs are not
  recorded in the run history, so they don't count toward the provider's
  `budget` or show in `gardener status`; their tokens are in the evidence
  file.
- **Running model-written code.** Grading runs the fixture's unit tests,
  which import the code the agent just wrote. `tend` already lets the
  agent run `python` itself, so this adds no new trust, but the tests run
  as you, outside any sandbox beyond the temp directory.
- It shows in `gardener ps` as `eval:<provider>` and can be stopped like
  any other session; its log is under `<state>/logs/eval-*.log`.

Verification: the eval's own tests (`tests/test_provider_eval.py`) drive
every grading path through the real routing layer with fake runners. A
run against a real model is the operator's to make, since it spends quota.
