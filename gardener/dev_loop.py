"""Resolves and invokes a target repo's own `<slug>-dev-loop` skill for
`gardener tend`, and builds the prompt that generates one via
`create-dev-loop` when it doesn't exist yet.

## How a `<slug>-dev-loop` skill is actually resolved (confirmed by hand)

A skill is a single markdown file at `~/local-skills/<slug>-dev-loop/
<slug>-dev-loop.md`, symlinked to `~/.claude/commands/<slug>-dev-loop.md` —
the layout `create-dev-loop`
(https://github.com/dmccoystephenson/create-dev-loop) writes in its Steps 3
and 5, which is why gardener looks for a skill in exactly those two places.
Confirmed live: `claude -p "/<slug>-dev-loop"`, dispatched with `cwd` set
to a completely unrelated repo's checkout, loaded the full skill text
anyway — slash-command skills resolve from `~/.claude/commands/` globally,
independent of the invoking process's `cwd`. No separate "install" step
exists beyond that symlink existing.

That same test also showed the skill text's own hardcoded `**Working
directory:** /some/path` line does NOT get silently obeyed — the model
noticed on its own that its actual `cwd` didn't match the skill's stated
one and flagged the mismatch rather than trying to `cd` there. `tend`'s
prompt still resolves this explicitly rather than relying on that
noticing-by-luck: `HEADLESS_SAFETY_PREAMBLE` tells the dispatched run its
real working directory for this run is the one it's actually launched in
(gardener's own controlled clone, from `cli.py`'s `clone_or_refresh_target_repo`)
and to disregard the skill's own stated one.

## Slug derivation

`create-dev-loop`'s own instructions derive the slug from `basename $(pwd)`
— fine when run interactively from a real working checkout, wrong for
gardener: gardener's target-repo cache directories are named
`<owner>__<repo>` (see `cli.py`'s `default_repos_cache_dir`), not `<repo>`,
so a naive basename-of-cwd slug would produce e.g.
`dmccoystephenson__example-repo-dev-loop` instead of the
established `example-repo-dev-loop` naming every existing skill
in this ecosystem uses. `build_create_dev_loop_prompt()` below computes the
correct slug itself (from the repo's actual name, the part after the `/`)
and tells the dispatched run to use that exact string rather than deriving
one from the directory name.

## Inlining the command (lean dispatch)

Both prompts below name their command on a line of its own (`/<slug>`,
`/create-dev-loop`) after the headless preamble. Claude Code only expands a
slash command when the prompt *starts* with one, so that line was never
expanded on its own (measured against a localhost stand-in for the API:
the command text was absent from the request). Runs found it by calling
the `Skill` tool with the command's name, which only works while the
operator's user commands are loaded and the command is not marked
`disable-model-invocation: true`.

Under the lean profile (`GARDENER_CLAUDE_LEAN`, on by default) gardener
resolves the command itself (`find_command`) and puts its text in the
prompt in place of that line (`inline_command`), so the run needs neither
user settings nor the `Skill` tool to read its instructions. Resolution
follows Claude Code's own order: a user skill, then a user command, then
the clone's own `.claude/skills/` and `.claude/commands/`. The YAML
frontmatter is dropped (`render_command`): its `description`, `model`,
`allowed-tools` and `disable-model-invocation` keys only mean something to
Claude Code's own command loader, and an inlined command grants no tools
beyond gardener's `--allowedTools`. `$ARGUMENTS` is substituted the way
Claude Code does. Claude Code's shell injection (an exclamation mark
followed by a backticked command) is left as text and never run: gardener
runs nothing a dispatch's tool scoping doesn't cover.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from gardener import outside_text

# The two locations create-dev-loop
# (https://github.com/dmccoystephenson/create-dev-loop) writes a generated
# skill to — its Step 3 (the skill file) and Step 5 (the slash-command
# symlink). gardener reads both, so if create-dev-loop's placement ever
# changes, these change with it.
LOCAL_SKILLS_DIR = Path.home() / "local-skills"
COMMANDS_DIR = Path.home() / ".claude" / "commands"
# User-level skills (`<name>/SKILL.md`), which Claude Code also answers a
# `/<name>` with, ahead of a command of the same name.
SKILLS_DIR = Path.home() / ".claude" / "skills"

_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")


def slugify_repo_name(repo: str) -> str:
    """`owner/Some_Repo.Name` -> `some-repo-name`, matching the naming
    already used by every existing `<slug>-dev-loop` skill/repo observed
    (e.g. `Calculator-GUI-Using-SDL` -> `calculator-gui-using-sdl-dev-loop`)."""
    name = repo.split("/", 1)[-1]
    slug = _SLUG_STRIP_RE.sub("-", name.lower()).strip("-")
    if not slug:
        raise ValueError(f"could not derive a slug from repo name: {repo!r}")
    return slug


def skill_slug(repo: str) -> str:
    return f"{slugify_repo_name(repo)}-dev-loop"


def skill_command_path(slug: str) -> Path:
    return COMMANDS_DIR / f"{slug}.md"


def skill_source_path(slug: str) -> Path:
    return LOCAL_SKILLS_DIR / slug / f"{slug}.md"


def has_dev_loop_skill(slug: str) -> bool:
    """True only if the slash command actually resolves to a real file, as
    a user command or a user skill (`find_command`). `Path.is_file()`
    follows symlinks and returns False for a broken one, so a stale/dangling
    symlink correctly counts as "no skill", not "has one"."""
    return find_command(slug) is not None


class CommandNotFoundError(LookupError):
    """`inline_command` could not find the command a prompt names."""


def command_candidates(name: str, cwd: Optional[Path] = None) -> list[Path]:
    """Where a `/<name>` resolves from, in Claude Code's precedence order:
    user skill, user command, then (with `cwd`) the clone's own skill and
    command. A skill beats a command of the same name at the same level."""
    paths = [SKILLS_DIR / name / "SKILL.md", COMMANDS_DIR / f"{name}.md"]
    if cwd is not None:
        project = Path(cwd) / ".claude"
        paths += [project / "skills" / name / "SKILL.md", project / "commands" / f"{name}.md"]
    return paths


def find_command(name: str, cwd: Optional[Path] = None) -> Optional[Path]:
    """The file `/<name>` resolves to, or None."""
    for path in command_candidates(name, cwd):
        if path.is_file():
            return path
    return None


_FRONTMATTER_FENCE = "---"
_ARGUMENT_INDEX_RE = re.compile(r"\$ARGUMENTS\[(\d+)\]")


def strip_frontmatter(text: str) -> str:
    """`text` without a leading YAML frontmatter block (`---` ... `---`).
    Text with no closing fence is returned unchanged rather than guessed
    at."""
    text = text.lstrip("\ufeff")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip() != _FRONTMATTER_FENCE:
        return text
    for i in range(1, len(lines)):
        if lines[i].rstrip() == _FRONTMATTER_FENCE:
            return "".join(lines[i + 1:]).lstrip("\r\n")
    return text


def render_command(text: str, arguments: str = "", skill_dir: Optional[Path] = None) -> str:
    """A command file's text as Claude Code would send it: frontmatter
    dropped, `$ARGUMENTS[n]` and `$ARGUMENTS` substituted, and (for a
    skill) `${CLAUDE_SKILL_DIR}` set to its directory. As in Claude Code,
    arguments given to a command that never uses `$ARGUMENTS` are appended
    on an `ARGUMENTS:` line."""
    body = strip_frontmatter(text)
    uses_arguments = "$ARGUMENTS" in body
    if uses_arguments:
        try:
            parts = shlex.split(arguments)
        except ValueError:
            parts = arguments.split()

        def nth(match: re.Match) -> str:
            index = int(match.group(1))
            return parts[index] if index < len(parts) else ""

        body = _ARGUMENT_INDEX_RE.sub(nth, body).replace("$ARGUMENTS", arguments)
    if skill_dir is not None:
        body = body.replace("${CLAUDE_SKILL_DIR}", str(skill_dir))
    body = body.rstrip("\r\n")
    if arguments and not uses_arguments:
        body += f"\n\nARGUMENTS: {arguments}"
    return body


# A prompt line that is only a slash command (and optional arguments), e.g.
# `/foo-dev-loop`. A path such as `/usr/bin` never matches: names hold no `/`.
_COMMAND_LINE_RE = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_.:-]*)(?:[ \t]+(\S.*?))?[ \t]*$", re.MULTILINE)


def inline_command(prompt: str, cwd: Optional[Path] = None) -> str:
    """`prompt` with its first `/<name>` line replaced by that command's
    text (module docstring, "Inlining the command"). Raises
    CommandNotFoundError when the prompt names no command or the command
    resolves to no file, naming every place that was looked in."""
    match = _COMMAND_LINE_RE.search(prompt)
    if match is None:
        raise CommandNotFoundError("the prompt names no /<command> line to inline")
    name, arguments = match.group(1), match.group(2) or ""
    path = find_command(name, cwd)
    if path is None:
        looked = ", ".join(str(p) for p in command_candidates(name, cwd))
        raise CommandNotFoundError(f"/{name} not found (looked in: {looked})")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise CommandNotFoundError(f"/{name}: could not read {path}: {e}") from None
    skill_dir = path.parent if path.name == "SKILL.md" else None
    body = render_command(text, arguments, skill_dir=skill_dir)
    block = (
        f"=== /{name}: the command's instructions, inlined by gardener (already loaded: "
        f"do not invoke it with the Skill tool) ===\n\n"
        f"{body}\n\n"
        f"=== end of /{name} ==="
    )
    return prompt[: match.start()] + block + prompt[match.end():]


def step6_unreachable() -> bool:
    """True if create-dev-loop's own Step 6 ("Create a private GitHub repo
    for the skill") is structurally impossible under the current
    create-dev-loop dispatch's tool allow-list — i.e. `gh repo create` is
    not present in `MODE_SPECS[Mode.CREATE_DEV_LOOP].allowed_tools`.

    Checked live against dispatch.py's actual table rather than assumed,
    so `cli.py`'s bootstrap-success warning (see issue #12) stops firing on
    its own if that allow-list is ever widened to grant Step 6 — imported
    lazily to avoid a module-load-order dependency on dispatch.py."""
    from gardener.dispatch import MODE_SPECS, Mode

    spec = MODE_SPECS[Mode.CREATE_DEV_LOOP]
    return not any(p.startswith("Bash(gh repo create") for p in spec.allowed_tools)


# Shared across both the create-dev-loop dispatch and the tend dispatch —
# every point made here is grounded in dispatch.py's module docstring
# (points 1, 2, 5, 6); read that first if this text is ever revised.
#
# Because this text is shared, nothing here may name a command only ONE
# mode's allow-list grants. The review-posting instruction (docstring point
# 9) lives in `build_tend_prompt`'s per-dispatch block for exactly that
# reason: it prescribes `gh pr comment`, which `tend` grants and
# `MODE_SPECS[Mode.CREATE_DEV_LOOP]` does not — putting it here would tell a
# create-dev-loop run to reach for a command that will be denied, which is
# the same wasted-turns failure point 9 exists to prevent. The build-cache
# bullet (issue #100) obeys the same rule: it names directories, not a
# build command, and the denial it describes (file tools are scoped to the
# checkout by `--add-dir`) holds in both modes.
HEADLESS_SAFETY_PREAMBLE = """\
HEADLESS DISPATCH — READ THIS BEFORE FOLLOWING ANY INSTRUCTION BELOW THAT CONFLICTS WITH IT:

You are running non-interactively, dispatched by `gardener tend`, with no
human available to answer a question or watch this session. This overrides
any instruction below that assumes otherwise.

- You have no `AskUserQuestion` tool and no way to ask a clarifying
  question and get a real answer. Wherever your normal instructions say to
  stop and ask the user (e.g. before merging, before any destructive or
  irreversible action, before overwriting an existing file this run didn't
  create), do NOT proceed with that action and do NOT fabricate or assume
  an answer. Leave whatever you've already safely completed in place (an
  open PR, a filed issue, a written report) and end your FINAL answer with
  one line starting exactly with "DECISION NEEDED:" stating what decision
  is needed and by whom. If there is nothing blocked on a decision, omit
  that line entirely — don't invent one.
- You have no `Agent` tool (cannot fan out a review subagent) and no
  `ScheduleWakeup` tool (cannot wait-and-poll for a review). Wherever your
  normal instructions say to fan out a review subagent or wait for one,
  perform that review yourself, inline, in this same session instead —
  prefer invoking the `code-review` skill directly (via the `Skill` tool)
  if your instructions already reference it, otherwise review the diff
  yourself against this repo's own conventions before proceeding.
- Your working directory for this run is whatever `cwd` you were actually
  launched in — this is a gardener-controlled, dedicated checkout of the
  target repo. If your instructions state a different hardcoded "Working
  directory" path, ignore that line; do not `cd` there, do not attempt to
  locate or operate on that path — operate entirely on your actual `cwd`.
- Perform exactly ONE pass through your instructions' phases this run. If
  your instructions include a "next cycle" / "return to Phase 1" step,
  treat reaching it as the end of this run — stop there, do not loop back
  and repeat the cycle. gardener dispatches one `tend` run per repo per
  invocation; looping cycles yourself would just burn this run's timeout
  budget on repeated work instead of returning control to gardener.
- Build caches outside your checkout (e.g. `~/.m2`, `~/.gradle`) can be
  read only through the build tool itself: your own `Read`/`Grep`/`Glob`
  calls are scoped to the checkout and will be denied there, so do not
  spend turns discovering that.
"""


# Left in the body of every PR a `tend` dispatch opens (see build_tend_prompt
# below) so a later invocation — possibly a fresh `gardener overnight` run
# after this device killed the previous one mid-dispatch, per the resume
# cursor's own "does NOT resume mid-budget" caveat in overnight.py — can
# tell an open PR apart from an ordinary human-authored one and recognize it
# as this tool's own unfinished work rather than dispatching a duplicate
# cycle against the same repo from scratch. `cli.py`'s `find_orphaned_pr`
# greps for this exact string in each open PR's body via `gh pr list
# --json body`; keep the two in sync if this ever changes.
ORPHAN_MARKER = "<!-- gardener-tend-dispatch -->"

# The GitHub identity a dispatched run writes under is the operator's own
# (`gh` is authenticated as them, not as gardener) — so, unlike a
# Co-Authored-By commit trailer, a PR/issue this tool opens is otherwise
# indistinguishable from one the operator wrote by hand. This is the
# disclosure line that closes that gap, applied to every place gardener's
# dispatched runs write GitHub content on the operator's behalf: `align
# --implement`/`--file-issue` (via cli.py's MODE_INSTRUCTIONS, which
# imports this) and `tend` (via build_tend_prompt below). Commit messages
# are deliberately exempt — those already follow
# COMMIT_PR_CONVENTIONS.md's own style, a separate concern.
GARDENER_REPO_URL = "https://github.com/Stephenson-Software/gardener"

ATTRIBUTION_REQUIREMENT = (
    "Passive voice, no exceptions, in every PR description, issue body, and "
    "PR/issue comment you write this run (never first person, never "
    '"I"/"we"). Each one must also include its own line disclosing that it '
    "was drafted during a Gardener session, linking "
    f"{GARDENER_REPO_URL} — for example: \"This PR description was drafted "
    f'during a Gardener session ({GARDENER_REPO_URL}).\" Commit messages are '
    "exempt from both rules — follow COMMIT_PR_CONVENTIONS.md's own style "
    "for those instead."
)


@dataclass(frozen=True)
class OrphanedPR:
    """One open PR on the target repo, found by `cli.py`'s
    `find_orphaned_pr`, whose body contains ORPHAN_MARKER — i.e. it was
    opened by a previous `tend` dispatch that never got a chance to record
    a completed `state.Run` (most likely: this device killed the whole
    `gardener overnight` process mid-dispatch, per overnight.py's resume
    caveat, orphaning whatever the dispatched Claude session had already
    pushed)."""

    number: int
    head_branch: str


def build_create_dev_loop_prompt(repo: str, slug: str, target_cwd: Path) -> str:
    return f"""{HEADLESS_SAFETY_PREAMBLE}
---

/create-dev-loop

Additional instructions specific to this dispatch, which override
create-dev-loop's own Step 1 where they conflict:

- The repository to generate a dev-loop skill for is checked out at your
  current working directory ({target_cwd}), for GitHub repo {repo}. This
  directory is a gardener-managed cache clone, not the repo's "real"
  working checkout on this machine — its directory name does NOT reflect
  the repo's actual name, so do NOT derive the skill slug from
  `basename $(pwd)` or any other property of this directory's name.
- Use exactly this slug: `{slug}`. The skill file goes at
  `~/local-skills/{slug}/{slug}.md`, and the registration symlink at
  `~/.claude/commands/{slug}.md`, per create-dev-loop's own Step 5 — using
  `{slug}` in place of whatever `<slug>` its instructions would otherwise
  have derived.
- Do not assume a skill already exists at that location — this dispatch
  only happens when gardener has already confirmed it doesn't. Skip
  create-dev-loop's Step 1 "if one exists, ask the user whether to
  overwrite it" check entirely (you have no way to ask, and it won't be
  true).
- Write the skill file for the `{slug}` skill and register it. Do not
  create, edit, or write to any file inside the target repo checkout
  itself ({target_cwd}) — every file this dispatch writes belongs under
  `~/local-skills/{slug}/` or the single symlink under `~/.claude/commands/`,
  nowhere else.
- Perform create-dev-loop's own Step 6 ("Create a private GitHub repo for
  the skill") for real — this dispatch's tool allow-list now grants exactly
  the three `gh` invocations Step 6 needs (`gh repo create`, `gh api user`,
  `gh label create`), plus `git` for the local-repo init/push. Follow Step
  6's own commands as written, using `{slug}` in place of `<slug>`: create
  the repo as `gh repo create {slug} --private --description "..."` (this
  creates it under your own authenticated account — do not pass an
  `--org`/owner prefix), then `cd ~/local-skills/{slug}` and run its
  `git init`/`git remote add origin`/`git push -u origin main` sequence,
  then create Step 6's five gap-issue labels on the new repo. Do not create
  any other GitHub repo this run, and do not attempt `gh repo delete` under
  any circumstance (not granted, and not this dispatch's call to make even
  if it were). If any of these calls is denied or fails for a reason other
  than "repo/label already exists" (e.g. an existing `{slug}-dev-loop` repo
  from a prior partial run), leave what you have and end with a
  `DECISION NEEDED:` line rather than retrying destructively.
- End your final answer with a line: `GARDENER_SUMMARY: <created|failed> dev-loop skill for {slug}`.
"""


def build_tend_prompt(
    repo: str,
    slug: str,
    target_cwd: Path,
    default_branch: str,
    allow_merge_eligible: bool,
    orphaned_pr: Optional[OrphanedPR] = None,
    trusted: Optional[outside_text.Trusted] = None,
) -> str:
    if orphaned_pr is not None:
        orphan_instructions = f"""- IMPORTANT — gardener found an existing OPEN pull request (#{orphaned_pr.number},
  branch `{orphaned_pr.head_branch}`) on {repo} whose body already carries
  gardener's own `{ORPHAN_MARKER}` marker. This means a previous `tend`
  dispatch against this repo was interrupted (most likely: this device
  killed the whole gardener process) before it could finish or report back
  — that PR is this tool's own unfinished work, not a human's. Before doing
  anything else this run:
  1. Continue on that branch instead of starting a new one from
     {default_branch}. This checkout is a single-branch clone, so a plain
     `git fetch origin <branch>` creates no remote-tracking ref and a
     by-name `git checkout {orphaned_pr.head_branch}` fails. Run these as
     three separate commands, in order:
     - `git fetch origin {orphaned_pr.head_branch}:refs/remotes/origin/{orphaned_pr.head_branch}`
       — if this fails (e.g. `couldn't find remote ref`), the branch is
       gone: stop, do not fall back to `FETCH_HEAD` or any other ref.
     - `git log --oneline refs/remotes/origin/{orphaned_pr.head_branch}..{orphaned_pr.head_branch}`
       — `unknown revision` or no output means nothing local is unpushed.
     - If that printed no commits: `git checkout -B {orphaned_pr.head_branch} refs/remotes/origin/{orphaned_pr.head_branch}`.
       If it listed any commits, the interrupted run committed work it
       never pushed — do NOT use `-B` (it would discard them); instead run
       `git checkout {orphaned_pr.head_branch}` then
       `git rebase refs/remotes/origin/{orphaned_pr.head_branch}`.
     Do not add `--track`. Push with `git push -u origin {orphaned_pr.head_branch}`
     the first time, since no upstream is configured.
  2. Assess what state it's actually in (`git status`, `git log`, `gh pr
     diff {orphaned_pr.number}`, `gh pr checks {orphaned_pr.number}`) and
     finish that work — do not start a second, duplicate branch/PR for the
     same underlying issue.
  3. If it's already complete, proceed straight to your normal
     merge-readiness judgment for THIS PR (#{orphaned_pr.number}) rather
     than opening a new one.
"""
    else:
        orphan_instructions = ""
    marker_instructions = f"""- If this run opens a NEW pull request (i.e. you did not continue an
  orphaned one per any instructions above), include this exact line
  somewhere in the PR body: `{ORPHAN_MARKER}`. gardener uses it to
  recognize and continue this PR as unfinished work if this dispatch gets
  interrupted before you can report back — do not omit it, and do not add
  it to a PR you are not the one opening."""
    merge_instructions = (
        f"""- This run HAS been explicitly pre-authorized to merge by the operator
  (both `--allow-merge` was passed to `gardener tend` and {repo} is present
  in gardener's merge allow-list). You MAY run `gh pr merge` for a PR that
  meets your own instructions' merge-readiness bar (tests green, review
  step completed per this preamble, docs check passed). Still apply your
  own normal judgment about whether it's actually ready — pre-authorization
  means merging is *possible* this run, not that every PR must be merged
  regardless of its state."""
        if allow_merge_eligible
        else """- This run has NOT been authorized to merge anything. `gh pr merge` is not
  available to you in this session — it isn't just discouraged, there is no
  such tool call you can make that will succeed. Treat reaching your merge
  phase the same as any other blocked-on-a-human decision: leave the PR
  open, and end with a `DECISION NEEDED:` line naming the PR and that a
  human needs to review and merge it."""
    )
    return f"""{HEADLESS_SAFETY_PREAMBLE}
---

/{slug}

Additional instructions specific to this dispatch, which override
anything above where they conflict:

- Target repo: {repo}, default branch {default_branch}, checked out
  read-write at your current working directory ({target_cwd}) — a
  gardener-managed clone dedicated to this run.
- {ATTRIBUTION_REQUIREMENT}
- POST the review the preamble told you to perform with `gh pr comment`,
  whatever your instructions say. Neither `gh pr review` nor `gh api
  .../pulls/<n>/reviews` is available to you — both are deliberately absent
  from this dispatch's allow-list and will be denied, so do not spend turns
  discovering that. If your instructions tell you to post a formal Review
  object with anchored inline comments, post the same content as one `gh pr
  comment` body instead, folding each inline finding into it as a
  `path:line — finding` note. That is a real, complete review for
  gardener's purposes; do not treat the missing Review object as a blocked
  decision or report it as one.
{outside_text.prompt_section(trusted)}
{orphan_instructions}{marker_instructions}
{merge_instructions}
- End your final answer with a line:
  `GARDENER_SUMMARY: <N> issue(s) filed/closed, <PR state — none opened |
  PR #<n> opened | PR #<n> merged>, <one clause on what happened this
  cycle>`.
"""
