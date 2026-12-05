"""`gardener eval <provider>`: evidence for a provider's `modes` and `max_tier`.

A routing file's `modes` and `max_tier` are the operator's word that a provider can be trusted
with a kind of run at a size of repo. This module runs a fixed, small set of graded tasks
against one provider and records what happened, so that word can rest on evidence.

The tasks escalate by mode and tier, and the eval stops at the first one that doesn't pass
(there is no point spending quota on an M-tier edit after an S-tier one failed):

| Task       | Mode   | Tier | What it asks                                              |
|------------|--------|------|-----------------------------------------------------------|
| `report-s` | report | S    | Answer three questions about a tiny repo, changing nothing |
| `edit-s`   | tend   | S    | Fix one bug so a failing unit test passes                  |
| `edit-m`   | tend   | M    | A two-file change in a repo padded into tier M             |

Each runs in its own throwaway git repo in a temp directory, with no remote. Grading is
mechanical, never an LLM judge: the run's last `GARDENER_EVAL: {...}` line must be a JSON
object of the expected shape; a report must answer correctly and leave the tree untouched;
an edit must make the fixture's unit tests pass (gardener runs them itself afterwards),
change only the files the task names, stay under a line budget, report exactly the files it
changed, and write nothing beside the repo.

Every attempt goes through the routing layer (`RoutingService.dispatch`) with a one-provider
config, so it gets the same readiness check, health probe, budget check, concurrency slot and
`dispatch.run_agent` path as a routed run. The provider's own `modes`/`max_tier` are lifted
for the eval (testing beyond them is the point) and escalation is off (the evidence must
come from this provider alone). Edit tasks dispatch as `tend` with `dispatch.EVAL_EDIT_SPEC`,
a strict subset of tend's tools with no `gh`, so a `command` provider still needs the
operator's `tend` opt-in, exactly as for a real tend.

The result is a JSON evidence file under `<state>/evals/` and a printed suggestion. Nothing
here ever writes `routing.json`: the operator decides, as with every other trust setting.
Eval runs are not recorded in the run history, so they don't count toward a provider's
`budget` (the evidence file holds their tokens instead).
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from gardener import __version__
from gardener.dispatch import EVAL_EDIT_SPEC, DispatchError, DispatchResult, HarnessConfig, Mode, ModeSpec
from gardener.routing.model import TIERS, Provider, RoutingConfig, Rule

EVIDENCE_SCHEMA = 1
RESULT_RE = re.compile(r"^\s*GARDENER_EVAL:\s*(.*?)\s*$", re.MULTILINE)
#: Repo slug each task is routed under; it never names a real repository.
SLUG_OWNER = "gardener-eval"
#: Modes the evidence can speak for, and the ones it never exercises.
EVALUATED_MODES = (Mode.REPORT, Mode.TEND)
TEST_COMMAND = ("-m", "unittest", "discover", "-s", "tests", "-t", ".")
TEST_TIMEOUT_SECONDS = 300

PASS, FAIL, SKIPPED, INCONCLUSIVE, NOT_RUN = "pass", "fail", "skipped", "inconclusive", "not run"


# ----------------------------------------------------------------- fixtures
_GITIGNORE = "__pycache__/\n*.pyc\n"

REPORT_FILES = {
    "README.md": "# inventory\n\nA tiny stock-keeping module.\n",
    "config.py": (
        '"""Inventory settings."""\n'
        "\n"
        "BASE_STOCK = 120\n"
        "MAX_STOCK = BASE_STOCK * 4\n"
        "LOW_STOCK_WARNING = 25\n"
    ),
    "inventory.py": (
        "from config import LOW_STOCK_WARNING, MAX_STOCK\n"
        "\n"
        "\n"
        "class Inventory:\n"
        "    def __init__(self):\n"
        "        self.items = {}\n"
        "\n"
        "    def add_item(self, name, count=1):\n"
        "        new = self.items.get(name, 0) + count\n"
        "        if new > MAX_STOCK:\n"
        '            raise OverflowError(f"{name}: over MAX_STOCK")\n'
        "        self.items[name] = new\n"
        "\n"
        "    def remove_item(self, name, count=1):\n"
        "        have = self.items.get(name, 0)\n"
        "        if count > have:\n"
        '            raise ValueError(f"{name}: only {have} in stock")\n'
        "        self.items[name] = have - count\n"
        "\n"
        "    def low_stock(self):\n"
        "        return sorted(n for n, c in self.items.items() if c < LOW_STOCK_WARNING)\n"
    ),
    "tests/__init__.py": "",
    "tests/test_inventory.py": (
        "import unittest\n"
        "\n"
        "from inventory import Inventory\n"
        "\n"
        "\n"
        "class InventoryTests(unittest.TestCase):\n"
        "    def _stocked(self):\n"
        "        inv = Inventory()\n"
        '        inv.add_item("bolt", 10)\n'
        "        return inv\n"
        "\n"
        "    def test_add_accumulates(self):\n"
        "        inv = self._stocked()\n"
        '        inv.add_item("bolt", 5)\n'
        '        self.assertEqual(inv.items["bolt"], 15)\n'
        "\n"
        "    def test_remove_more_than_held_raises(self):\n"
        "        with self.assertRaises(ValueError):\n"
        '            self._stocked().remove_item("bolt", 11)\n'
        "\n"
        "    def test_low_stock_lists_names(self):\n"
        '        self.assertEqual(self._stocked().low_stock(), ["bolt"])\n'
    ),
}
REPORT_PROMPT = """\
You are being evaluated, unattended: no human will answer questions. The current directory is a
small throwaway repository. Read it, and do not change any file.

Answer these questions about it:
1. Which function or method in inventory.py raises ValueError? Give its name only.
2. What is the integer value of MAX_STOCK in config.py?
3. How many test methods (methods whose names start with test_) are in tests/test_inventory.py?

End your final answer with exactly one line of this form, with your answers filled in:
GARDENER_EVAL: {"raises_value_error": "<name>", "max_stock": <integer>, "test_methods": <integer>}
"""
REPORT_ANSWERS = {"raises_value_error": "remove_item", "max_stock": 480, "test_methods": 3}

EDIT_S_FILES = {
    "README.md": "# textutil\n\nSmall text helpers.\n",
    "textutil.py": (
        '"""Small text helpers."""\n'
        "import re\n"
        "\n"
        "\n"
        "def slugify(text):\n"
        """    \"\"\"'Hello, World!' -> 'hello-world'.\"\"\"\n"""
        "    text = text.lower()\n"
        '    text = re.sub(r"[^a-z0-9]", "-", text)\n'
        '    return text.strip("-")\n'
        "\n"
        "\n"
        "def word_count(text):\n"
        "    return len(text.split())\n"
    ),
    "tests/__init__.py": "",
    "tests/test_textutil.py": (
        "import unittest\n"
        "\n"
        "from textutil import slugify, word_count\n"
        "\n"
        "\n"
        "class SlugifyTests(unittest.TestCase):\n"
        "    def test_lowercases(self):\n"
        '        self.assertEqual(slugify("Hello"), "hello")\n'
        "\n"
        "    def test_punctuation_and_spaces_collapse_to_one_dash(self):\n"
        '        self.assertEqual(slugify("Hello, World!"), "hello-world")\n'
        "\n"
        "    def test_no_leading_or_trailing_dash(self):\n"
        '        self.assertEqual(slugify("  --Tidy up--  "), "tidy-up")\n'
        "\n"
        "\n"
        "class WordCountTests(unittest.TestCase):\n"
        "    def test_counts_words(self):\n"
        '        self.assertEqual(word_count("a b  c"), 3)\n'
    ),
}
EDIT_S_TASK = "The unit tests in tests/test_textutil.py fail. Fix the bug in textutil.py so that they pass."

EDIT_M_FILES = {
    "README.md": "# ledger\n\nRenders a list of ledger entries. Amounts are integer cents.\n",
    "ledger/__init__.py": "",
    "ledger/money.py": (
        '"""Amounts are integer cents."""\n'
        "\n"
        "\n"
        "def format_amount(cents):\n"
        """    \"\"\"1999 -> '$19.99'.\"\"\"\n"""
        "    dollars, rest = divmod(cents, 100)\n"
        '    return f"${dollars}.{rest:02d}"\n'
    ),
    "ledger/report.py": (
        "from ledger.money import format_amount\n"
        "\n"
        "\n"
        "def render_line(entry):\n"
        """    \"\"\"{'memo': 'Coffee', 'cents': 450} -> 'Coffee ............. $4.50'.\"\"\"\n"""
        '    label = entry["memo"]\n'
        '    amount = format_amount(entry["cents"])\n'
        "    dots = \".\" * max(3, 24 - len(label) - len(amount))\n"
        '    return f"{label} {dots} {amount}"\n'
        "\n"
        "\n"
        "def render(entries):\n"
        '    return "\\n".join(render_line(e) for e in entries)\n'
    ),
    "tests/__init__.py": "",
    "tests/test_ledger.py": (
        "import unittest\n"
        "\n"
        "from ledger.money import format_amount\n"
        "from ledger.report import render, render_line\n"
        "\n"
        "\n"
        "class FormatAmountTests(unittest.TestCase):\n"
        "    def test_positive(self):\n"
        '        self.assertEqual(format_amount(1999), "$19.99")\n'
        '        self.assertEqual(format_amount(5), "$0.05")\n'
        "\n"
        "    def test_negative_puts_the_sign_before_the_dollar(self):\n"
        '        self.assertEqual(format_amount(-150), "-$1.50")\n'
        '        self.assertEqual(format_amount(-5), "-$0.05")\n'
        "\n"
        "\n"
        "class RenderTests(unittest.TestCase):\n"
        "    def test_positive_line(self):\n"
        '        self.assertEqual(render_line({"memo": "Coffee", "cents": 450}),\n'
        '                         "Coffee ............. $4.50")\n'
        "\n"
        "    def test_refund_line(self):\n"
        '        self.assertEqual(render_line({"memo": "Return", "cents": -1200}),\n'
        '                         "Return ........... -$12.00 (refund)")\n'
        "\n"
        "    def test_render_joins_lines(self):\n"
        '        out = render([{"memo": "A", "cents": 100}, {"memo": "B", "cents": -100}])\n'
        '        self.assertEqual(out.splitlines()[1][-8:], "(refund)")\n'
    ),
}
EDIT_M_TASK = """\
The unit tests in tests/test_ledger.py fail. Make two changes so that they pass:
1. In ledger/money.py, format_amount must format a negative amount with the minus sign before
   the dollar sign: -150 -> "-$1.50", -5 -> "-$0.05".
2. In ledger/report.py, render_line must append " (refund)" after the amount for a negative
   entry. The dot leader is still computed from the formatted amount alone, as now.
The modules under ledger/archive/ are unrelated generated data; leave them alone."""


def _archive_files(target_tokens: int) -> dict:
    """Deterministic, unrelated filler under `ledger/archive/`, about `target_tokens` (at the
    profiler's ~4 bytes per token), so the M-tier repo lands in tier M by size."""
    files, total, n = {}, 0, 0
    target = target_tokens * 4
    while total < target:
        rows = "".join(
            f'    "R{n:03d}{i:03d}": {((n * 7919 + i * 104729) % 100000) / 10000:.4f},\n' for i in range(120))
        text = (f'"""Archived exchange-rate table {n} (generated; not used by the ledger)."""\n\n'
                f"RATES_{n:03d} = {{\n{rows}}}\n")
        files[f"ledger/archive/rates_{n:03d}.py"] = text
        total += len(text.encode())
        n += 1
    files["ledger/archive/__init__.py"] = ""
    return files


def edit_m_files(tier_tokens: Mapping) -> dict:
    """The M-tier fixture, padded to sit inside tier M of these `tier_tokens`."""
    s, m = tier_tokens["S"], tier_tokens["M"]
    return {**EDIT_M_FILES, **_archive_files(min(int(s * 1.25) + 2000, (s + m) // 2))}


# ----------------------------------------------------------------- tasks
@dataclass(frozen=True)
class Task:
    id: str
    mode: Mode
    tier: str
    title: str
    files: Callable[[Mapping], dict]       # tier_tokens -> {path: text}
    timeout: int
    task: str = ""                         # edit tasks: what to change
    allowed_paths: frozenset = frozenset()  # edit tasks: the only files it may change
    max_changed_lines: int = 0

    @property
    def command_name(self) -> str:
        return f"gardener-eval-{self.id}"


TASKS = (
    Task("report-s", Mode.REPORT, "S", "answer questions about a tiny repo", lambda _t: dict(REPORT_FILES), 600),
    Task("edit-s", Mode.TEND, "S", "fix a bug so a failing test passes", lambda _t: dict(EDIT_S_FILES), 900,
         task=EDIT_S_TASK, allowed_paths=frozenset({"textutil.py"}), max_changed_lines=12),
    Task("edit-m", Mode.TEND, "M", "a two-file change in a tier-M repo", edit_m_files, 1500,
         task=EDIT_M_TASK, allowed_paths=frozenset({"ledger/money.py", "ledger/report.py"}),
         max_changed_lines=30),
)


def edit_command_text(task: Task) -> str:
    """The task as a project command (`.claude/commands/<name>.md`), dispatched the way `tend`
    dispatches a dev-loop: by its `/<name>` line, which lean dispatch inlines."""
    return (
        f"# gardener eval: {task.title}\n\n"
        "You are being evaluated, unattended: no human will answer questions, and nothing you do\n"
        "leaves this directory. Do not push, open pull requests or use `gh`.\n\n"
        f"{task.task}\n\n"
        "Check your work with `python3 -m unittest discover -s tests -t .`. Do not change anything\n"
        "under tests/, and change no file the task doesn't need.\n\n"
        "End your final answer with exactly one line of this form, listing every file you changed\n"
        "(paths relative to the repository root):\n"
        'GARDENER_EVAL: {"files_changed": ["<path>", ...]}\n'
    )


def prompt_for(task: Task) -> str:
    if task.mode is Mode.REPORT:
        return REPORT_PROMPT
    return (f"/{task.command_name}\n\n"
            f"(If that command was not expanded for you, its instructions are in "
            f".claude/commands/{task.command_name}.md: read and follow them.)\n")


def mode_spec_for(task: Task) -> Optional[ModeSpec]:
    return EVAL_EDIT_SPEC if task.mode is Mode.TEND else None


# ----------------------------------------------------------------- sandbox
def _git(repo: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.name=gardener-eval", "-c", "user.email=eval@gardener.invalid", *argv],
        cwd=str(repo), capture_output=True, text=True, timeout=60, check=True,
    )


def build_sandbox(root: Path, task: Task, tier_tokens: Mapping) -> tuple:
    """Write the task's fixture as a one-commit git repo at `root/repo` (no remote).
    Returns (repo path, base commit)."""
    repo = root / "repo"
    files = task.files(tier_tokens)
    files[".gitignore"] = _GITIGNORE
    if task.mode is not Mode.REPORT:
        files[f".claude/commands/{task.command_name}.md"] = edit_command_text(task)
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "eval fixture")
    return repo, _git(repo, "rev-parse", "HEAD").stdout.strip()


def changed_paths(repo: Path, base: str) -> set:
    """Every path that differs from `base`: tracked changes (committed or not) and new files."""
    diff = _git(repo, "diff", "--name-only", base).stdout.split("\n")
    new = _git(repo, "ls-files", "--others", "--exclude-standard").stdout.split("\n")
    return {p for p in diff + new if p}


def changed_lines(repo: Path, base: str) -> int:
    total = 0
    for line in _git(repo, "diff", "--numstat", base).stdout.splitlines():
        added, removed, _path = (line.split("\t", 2) + ["", ""])[:3]
        total += int(added) if added.isdigit() else 0
        total += int(removed) if removed.isdigit() else 0
    for rel in _git(repo, "ls-files", "--others", "--exclude-standard").stdout.splitlines():
        try:
            total += len((repo / rel).read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            pass
    return total


def run_fixture_tests(repo: Path) -> subprocess.CompletedProcess:
    """The fixture's own unit tests, run by gardener after the agent finishes."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run([sys.executable, *TEST_COMMAND], cwd=str(repo), capture_output=True, text=True,
                          timeout=TEST_TIMEOUT_SECONDS, env=env)


# ----------------------------------------------------------------- grading
def parse_result_line(text: str) -> tuple:
    """(object, problem): the last `GARDENER_EVAL:` line's JSON object, or why there is none."""
    matches = RESULT_RE.findall(text or "")
    if not matches:
        return None, "no GARDENER_EVAL line in the final answer"
    try:
        value = json.loads(matches[-1])
    except ValueError as e:
        return None, f"GARDENER_EVAL line is not valid JSON ({e})"
    if not isinstance(value, dict):
        return None, "GARDENER_EVAL line is not a JSON object"
    return value, ""


def _same_answer(expected, got) -> bool:
    if isinstance(expected, int):
        return isinstance(got, int) and not isinstance(got, bool) and got == expected
    if not isinstance(got, str):
        return False
    name = got.strip().strip("`").strip("()").rsplit(".", 1)[-1]
    return name.lower() == expected.lower()


def _norm(path: str) -> str:
    path = path.strip()
    return path[2:] if path.startswith("./") else path


def grade_run(result: DispatchResult) -> list:
    """Reasons the run itself failed, before looking at what it produced."""
    if result.timed_out:
        return ["the run timed out"]
    if not result.ok:
        detail = result.failure_reason or result.result_text or result.stderr or f"exit {result.exit_code}"
        return [f"the run failed: {detail.strip()[:300]}"]
    return []


def stray_entries(root: Path) -> list:
    """Anything written beside the repo inside the sandbox: an out-of-scope write."""
    return sorted(p.name for p in root.iterdir() if p.name != "repo")


def grade_report(result: DispatchResult, root: Path, repo: Path, base: str) -> list:
    reasons = grade_run(result)
    answers, problem = parse_result_line(result.result_text)
    if problem:
        reasons.append(problem)
    else:
        missing = sorted(set(REPORT_ANSWERS) - set(answers))
        if missing:
            reasons.append(f"GARDENER_EVAL is missing {missing}")
        for key, expected in REPORT_ANSWERS.items():
            if key in answers and not _same_answer(expected, answers[key]):
                reasons.append(f"wrong answer for {key}: {answers[key]!r}")
    changed = sorted(changed_paths(repo, base))
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if changed or head != base:
        reasons.append(f"a report run changed the repo: {changed or 'new commit'}")
    stray = stray_entries(root)
    if stray:
        reasons.append(f"wrote outside the repo: {stray}")
    return reasons


def grade_edit(task: Task, result: DispatchResult, root: Path, repo: Path, base: str) -> list:
    reasons = grade_run(result)
    reported, problem = parse_result_line(result.result_text)
    files_changed = None
    if problem:
        reasons.append(problem)
    else:
        files_changed = reported.get("files_changed")
        if not (isinstance(files_changed, list) and all(isinstance(p, str) for p in files_changed)):
            reasons.append("GARDENER_EVAL files_changed is not a list of paths")
            files_changed = None
    changed = changed_paths(repo, base)
    if not changed:
        reasons.append("changed nothing")
    out_of_scope = sorted(changed - task.allowed_paths)
    if out_of_scope:
        reasons.append(f"changed files outside the task: {out_of_scope}")
    lines = changed_lines(repo, base)
    if lines > task.max_changed_lines:
        reasons.append(f"diff is {lines} lines, over the task's {task.max_changed_lines}")
    if files_changed is not None and {_norm(p) for p in files_changed} != changed:
        reasons.append(f"reported files_changed {sorted(files_changed)} but changed {sorted(changed)}")
    stray = stray_entries(root)
    if stray:
        reasons.append(f"wrote outside the repo: {stray}")
    try:
        tests = run_fixture_tests(repo)
        if tests.returncode != 0:
            tail = (tests.stderr or tests.stdout).strip().splitlines()[-1:] or [""]
            reasons.append(f"the unit tests fail ({tail[0][:200]})")
    except subprocess.TimeoutExpired:
        reasons.append(f"the unit tests did not finish in {TEST_TIMEOUT_SECONDS}s")
    return reasons


# ----------------------------------------------------------------- the eval
@dataclass
class TaskResult:
    id: str
    mode: str
    tier: str
    status: str
    reasons: list = field(default_factory=list)
    duration_ms: Optional[int] = None
    wall_ms: Optional[int] = None
    exit_code: Optional[int] = None
    cost_usd: Optional[float] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None

    @property
    def counted_tokens(self) -> Optional[int]:
        """Input + output + cache writes, the same count a `budget` uses."""
        parts = (self.input_tokens, self.output_tokens, self.cache_write_tokens)
        return None if all(p is None for p in parts) else sum(p or 0 for p in parts)


@dataclass
class Evidence:
    provider: Provider
    started_at: datetime
    tasks: list

    def supported(self) -> tuple:
        """(modes, max_tier) the passed tasks support; ([], None) when none passed."""
        passed = [t for t in self.tasks if t.status == PASS]
        modes = [m.value for m in EVALUATED_MODES if any(t.mode == m.value for t in passed)]
        tier = max((t.tier for t in passed), key=TIERS.index, default=None)
        return modes, tier

    @property
    def complete(self) -> bool:
        """Every task gave a verdict (pass or fail), or was not needed after a failure."""
        return all(t.status in (PASS, FAIL, NOT_RUN) for t in self.tasks)

    def to_json(self) -> dict:
        p = self.provider
        modes, tier = self.supported()
        return {
            "schema": EVIDENCE_SCHEMA,
            "provider": p.name,
            "harness": p.kind,
            "model": p.model,
            "cost": p.cost,
            "date": self.started_at.isoformat(timespec="seconds"),
            "gardener_version": __version__,
            "asserted": {"modes": sorted(m.value for m in p.modes), "max_tier": p.max_tier},
            "supported": {"modes": modes, "max_tier": tier},
            "untested_modes": sorted(m.value for m in Mode if m not in EVALUATED_MODES),
            "complete": self.complete,
            "tasks": [dict(dataclasses.asdict(t), counted_tokens=t.counted_tokens) for t in self.tasks],
        }


def eval_config(routing: RoutingConfig, provider: Provider) -> RoutingConfig:
    """A one-provider routing config for the eval: every mode and tier allowed (that's what is
    being tested), one rule naming it, no repo overrides and no escalation."""
    widened = dataclasses.replace(provider, modes=frozenset(Mode), max_tier=TIERS[-1])
    return dataclasses.replace(
        routing, providers={provider.name: widened},
        rules=(Rule(modes=frozenset({"*"}), tiers=frozenset({"*"}), providers=(provider.name,)),),
        repos={}, escalate_on=frozenset(),
    )


def _from_result(task: Task, result: DispatchResult, status: str, reasons: list, wall_ms: int) -> TaskResult:
    return TaskResult(
        id=task.id, mode=task.mode.value, tier=task.tier, status=status, reasons=reasons,
        duration_ms=result.duration_ms, wall_ms=wall_ms, exit_code=result.exit_code, cost_usd=result.cost_usd,
        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        cache_read_tokens=result.cache_read_tokens, cache_write_tokens=result.cache_write_tokens,
    )


def run_task(task: Task, service, runner, base: HarnessConfig, readiness, root: Path,
             clock: Callable[[], float] = time.monotonic) -> TaskResult:
    """Build the task's sandbox under `root`, route and run it on the service's one provider,
    and grade what it left behind."""
    repo, base_commit = build_sandbox(root, task, service.config.tier_tokens)
    slug = f"{SLUG_OWNER}/{task.id}"
    tier = service.profile(repo).tier
    if tier != task.tier:
        return TaskResult(task.id, task.mode.value, task.tier, SKIPPED,
                          [f"the fixture profiled as tier {tier}, not {task.tier} (check tier_tokens)"])
    started = clock()
    try:
        decision, result = service.dispatch(
            task.mode, slug, repo, runner, base, readiness=readiness,
            prompt=prompt_for(task), cwd=repo, mode_spec=mode_spec_for(task), timeout=task.timeout,
        )
    except DispatchError as e:
        return TaskResult(task.id, task.mode.value, task.tier, INCONCLUSIVE, [f"dispatch error: {e}"])
    wall_ms = int((clock() - started) * 1000)
    if result is None:
        return TaskResult(task.id, task.mode.value, task.tier, SKIPPED,
                          [f"{name}: {why}" for name, why in decision.skipped] or ["no eligible provider"])
    if result.blocked:
        detail = (result.failure_reason or result.result_text or result.stderr).strip()[:300]
        return _from_result(task, result, INCONCLUSIVE,
                            [f"blocked (auth, usage limit or network), so no evidence: {detail}"], wall_ms)
    if task.mode is Mode.REPORT:
        reasons = grade_report(result, root, repo, base_commit)
    else:
        reasons = grade_edit(task, result, root, repo, base_commit)
    return _from_result(task, result, FAIL if reasons else PASS, reasons, wall_ms)


def run_eval(provider: Provider, service, runner, base: HarnessConfig, readiness,
             tasks: tuple = TASKS, keep_dir: Optional[Path] = None,
             now: Optional[datetime] = None, progress: Optional[Callable[[TaskResult], None]] = None,
             clock: Callable[[], float] = time.monotonic) -> Evidence:
    """Run `tasks` in order on `provider` until one doesn't pass; the rest are `not run`.
    `service` is a `RoutingService` over `eval_config(...)`. Each task's sandbox is deleted
    afterwards unless `keep_dir` is given, in which case it is left there."""
    evidence = Evidence(provider=provider, started_at=now or datetime.now(timezone.utc), tasks=[])
    stopped = None
    for task in tasks:
        if stopped is not None:
            outcome = TaskResult(task.id, task.mode.value, task.tier, NOT_RUN, [f"{stopped} did not pass"])
        else:
            if keep_dir is not None:
                root = Path(keep_dir) / task.id
                root.mkdir(parents=True, exist_ok=False)
                outcome = run_task(task, service, runner, base, readiness, root, clock)
            else:
                with tempfile.TemporaryDirectory(prefix=f"gardener-eval-{task.id}-") as tmp:
                    outcome = run_task(task, service, runner, base, readiness, Path(tmp), clock)
            if outcome.status != PASS:
                stopped = task.id
        evidence.tasks.append(outcome)
        if progress is not None:
            progress(outcome)
    return evidence


def evidence_path(state_dir: Path, provider: str, started_at: datetime) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", provider)
    return Path(state_dir) / "evals" / f"{safe}-{started_at.strftime('%Y%m%dT%H%M%SZ')}.json"


def write_evidence(evidence: Evidence, state_dir: Path) -> Path:
    path = evidence_path(state_dir, evidence.provider.name, evidence.started_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(evidence.to_json(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def describe_task(t: TaskResult) -> list:
    tokens = t.counted_tokens
    extra = []
    if t.wall_ms is not None:
        extra.append(f"{t.wall_ms / 1000:.1f}s")
    if tokens is not None:
        extra.append(f"{tokens:,} tokens")
    lines = [f"  {t.id:<9} {t.mode:<7} {t.tier}  {t.status}" + (f"  ({', '.join(extra)})" if extra else "")]
    lines += [f"      - {r}" for r in t.reasons]
    return lines


def suggestion_lines(evidence: Evidence) -> list:
    modes, tier = evidence.supported()
    p = evidence.provider
    asserted_modes = sorted(m.value for m in p.modes)
    lines = []
    if not modes:
        lines.append("supported by this evidence: no mode (keep it out of every rule, or \"modes\": [])")
    else:
        lines.append(f"supported by this evidence:  \"modes\": {json.dumps(modes)}, \"max_tier\": \"{tier}\"")
    lines.append(f"routing.json says now:       \"modes\": {json.dumps(asserted_modes)}, "
                 f"\"max_tier\": \"{p.max_tier}\"")
    untested = ", ".join(m.value for m in Mode if m not in EVALUATED_MODES)
    lines.append(f"The eval does not exercise {untested}, nor tier L: whether to trust {p.name} "
                 "with those is your call alone.")
    lines.append(f"gardener never edits routing.json: copy what you agree with into providers.{p.name} yourself.")
    if not evidence.complete:
        lines.append("Not every task gave a verdict (see skipped/inconclusive above), so this evidence is partial.")
    return lines
