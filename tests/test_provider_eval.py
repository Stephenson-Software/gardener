"""`gardener eval <provider>` (gardener/provider_eval.py, docs/EVAL.md).

Every agent run stops at a fake: either a runner passed straight to
`run_eval`, or a patched `gardener.dispatch.run_agent` under the production
`DispatchRunner`, so the eval goes through the real routing layer
(`RoutingService`, readiness, budget, slots) the way `test_routing_wiring.py`
drives it. Nothing here invokes `claude`, `gh` or the network. The fakes
"solve" tasks by editing the sandbox the way a model would, which also
checks that every fixture is solvable and fails before it is solved.
"""
import argparse
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from gardener import cli, dispatch, provider_eval as pe
from gardener.dispatch import EVAL_EDIT_SPEC, DispatchResult, HarnessConfig, Mode, tend_mode_spec
from gardener.routing import AssumeHealthy, NullObserver, RoutingService, SemaphoreLimiter, parse_config
from gardener.routing.adapters import DEFAULT_KINDS
from gardener.routing.model import DEFAULT_TIER_TOKENS, Health

_fence = None
_fence_dir = None


def setUpModule():
    """No real state dir, routing file, harness setting or usage report."""
    global _fence, _fence_dir
    _fence_dir = tempfile.TemporaryDirectory()
    _fence = patch.dict(os.environ, {"GARDENER_USAGE_REPORTING_ENABLED": "false",
                                     "GARDENER_STATE_DIR": _fence_dir.name})
    _fence.start()
    for name in ("GARDENER_DISCORD_WEBHOOK_URL", "GARDENER_HUB_URL", "GARDENER_ROUTING", dispatch.HARNESS_ENV,
                 dispatch.COMMAND_ENV, dispatch.ALLOW_UNSCOPED_ENV, dispatch.CLAUDE_BIN_ENV, dispatch.MODEL_ENV):
        os.environ.pop(name, None)


def tearDownModule():
    _fence.stop()
    _fence_dir.cleanup()


ALL = [m.value for m in Mode]
ROUTING = {
    "providers": {
        "claude-sub": {"harness": "claude-code", "cost": "subscription", "modes": ALL},
        "local": {"harness": "claude-code", "claude_bin": "/opt/local/claude-local", "cost": "free",
                  "local": True, "modes": ["report"], "max_tier": "S"},
        "cmd": {"harness": "command", "command": ["/opt/agent"], "cost": "free", "modes": ["report"]},
    },
    "rules": [{"providers": ["claude-sub"]}],
}


# ----------------------------------------------------------------- fake agents
def result(text="", **kw):
    base = dict(ok=True, result_text=text, raw_stdout="{}", stderr="", exit_code=0, duration_ms=1200,
                cost_usd=0.1, session_id="s", permission_denials=[], is_error=False,
                input_tokens=100, output_tokens=50, cache_read_tokens=1000, cache_write_tokens=10)
    base.update(kw)
    return DispatchResult(**base)


def report_line(**override):
    answers = dict(pe.REPORT_ANSWERS, **override)
    return "Read it.\nGARDENER_EVAL: " + json.dumps(answers)


def solve_edit_s(repo: Path):
    p = repo / "textutil.py"
    p.write_text(p.read_text().replace('r"[^a-z0-9]"', 'r"[^a-z0-9]+"'))
    return ["textutil.py"]


def solve_edit_m(repo: Path):
    money = repo / "ledger/money.py"
    money.write_text(money.read_text().replace(
        '    dollars, rest = divmod(cents, 100)\n    return f"${dollars}.{rest:02d}"\n',
        '    sign = "-" if cents < 0 else ""\n    dollars, rest = divmod(abs(cents), 100)\n'
        '    return f"{sign}${dollars}.{rest:02d}"\n'))
    report = repo / "ledger/report.py"
    report.write_text(report.read_text().replace(
        '    return f"{label} {dots} {amount}"\n',
        '    suffix = " (refund)" if entry["cents"] < 0 else ""\n    return f"{label} {dots} {amount}{suffix}"\n'))
    return ["ledger/money.py", "ledger/report.py"]


class FakeAgent:
    """Solves each task correctly unless told otherwise; records every call."""

    def __init__(self, **behaviour):
        self.behaviour = behaviour
        self.calls = []

    def __call__(self, harness_config=None, **kw):
        self.calls.append(dict(kw, harness_config=harness_config))
        repo = Path(kw["cwd"])
        hook = self.behaviour.get("hook")
        if hook is not None:
            out = hook(repo, kw)
            if out is not None:
                return out
        if kw["mode"] is Mode.REPORT:
            return result(report_line())
        changed = solve_edit_s(repo) if (repo / "textutil.py").exists() else solve_edit_m(repo)
        return result("Done.\nGARDENER_EVAL: " + json.dumps({"files_changed": changed}))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.routing = parse_config(json.loads(json.dumps(ROUTING)), DEFAULT_KINDS)
        which = patch("gardener.dispatch.shutil.which", side_effect=lambda name: f"/usr/bin/{name}")
        which.start()
        self.addCleanup(which.stop)

    def service(self, provider="claude-sub", routing=None):
        routing = routing or self.routing
        return RoutingService(pe.eval_config(routing, routing.providers[provider]), health=AssumeHealthy(),
                              limiter=SemaphoreLimiter(), observer=NullObserver(), ledger=_NoUsage())

    def run_eval(self, agent, provider="claude-sub", routing=None, base=None, **kw):
        routing = routing or self.routing
        service = self.service(provider, routing)
        base = base or HarnessConfig()
        from gardener.routing import DispatchReadiness

        return pe.run_eval(routing.providers[provider], service, agent, base,
                           DispatchReadiness(base, service.kinds), **kw)


class _NoUsage:
    def usage(self, provider, since):
        from gardener.routing import Usage

        return Usage()


def statuses(evidence):
    return [(t.id, t.status) for t in evidence.tasks]


# ----------------------------------------------------------------- fixtures
class FixtureTests(unittest.TestCase):
    """The fixtures are honest: edit tasks fail as shipped and pass when solved, the report's
    expected answers are true, and the M fixture really profiles as tier M."""

    def build(self, task_id, tier_tokens=DEFAULT_TIER_TOKENS):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        task = next(t for t in pe.TASKS if t.id == task_id)
        repo, base = pe.build_sandbox(Path(tmp.name), task, tier_tokens)
        return task, repo, base

    def test_edit_fixtures_fail_as_shipped_and_pass_when_solved(self):
        for task_id, solve in (("edit-s", solve_edit_s), ("edit-m", solve_edit_m)):
            with self.subTest(task_id):
                task, repo, base = self.build(task_id)
                self.assertNotEqual(pe.run_fixture_tests(repo).returncode, 0)
                changed = solve(repo)
                tests = pe.run_fixture_tests(repo)
                self.assertEqual(tests.returncode, 0, tests.stderr)
                self.assertEqual(pe.changed_paths(repo, base), set(changed))
                self.assertLessEqual(pe.changed_lines(repo, base), task.max_changed_lines)
                self.assertEqual(set(changed), set(task.allowed_paths))

    def test_report_answers_are_true(self):
        _task, repo, _base = self.build("report-s")
        self.assertEqual(pe.run_fixture_tests(repo).returncode, 0)
        ns = {}
        exec((repo / "config.py").read_text(), ns)
        self.assertEqual(ns["MAX_STOCK"], pe.REPORT_ANSWERS["max_stock"])
        tests = (repo / "tests/test_inventory.py").read_text()
        self.assertEqual(tests.count("    def test_"), pe.REPORT_ANSWERS["test_methods"])
        inventory = (repo / "inventory.py").read_text()
        self.assertEqual(inventory.count("raise ValueError"), 1)
        before = inventory.split("raise ValueError")[0]
        self.assertEqual(before.rsplit("def ", 1)[1].split("(")[0], pe.REPORT_ANSWERS["raises_value_error"])

    def test_each_fixture_profiles_at_its_tier(self):
        from gardener.routing import FilesystemProfiler

        for tier_tokens in (DEFAULT_TIER_TOKENS, {"S": 20_000, "M": 30_000}):
            for task in pe.TASKS:
                with self.subTest(task.id, tier_tokens=tier_tokens):
                    _t, repo, _b = self.build(task.id, tier_tokens)
                    self.assertEqual(FilesystemProfiler().profile(repo, tier_tokens).tier, task.tier)

    def test_sandbox_has_no_remote_and_edit_tasks_carry_their_command(self):
        task, repo, _base = self.build("edit-s")
        self.assertEqual(subprocess.run(["git", "remote"], cwd=repo, capture_output=True, text=True).stdout, "")
        self.assertIn(task.task, (repo / f".claude/commands/{task.command_name}.md").read_text())
        self.assertTrue(pe.prompt_for(task).startswith(f"/{task.command_name}\n"))

    def test_lean_dispatch_inlines_the_edit_command(self):
        task, repo, _base = self.build("edit-s")
        with patch.object(dispatch, "_inline_command", wraps=dispatch._inline_command):
            prompt, on_stdin = dispatch._prepare_prompt(Mode.TEND, pe.prompt_for(task), repo, lean=True)
        self.assertTrue(on_stdin)
        self.assertIn(task.task, prompt)


class EditSpecTests(unittest.TestCase):
    def test_eval_edit_spec_is_a_strict_subset_of_tend_with_no_gh(self):
        tend = tend_mode_spec(False)
        self.assertTrue(set(EVAL_EDIT_SPEC.tools) < set(tend.tools))
        self.assertTrue(set(EVAL_EDIT_SPEC.allowed_tools) < set(tend.allowed_tools))
        self.assertFalse([t for t in EVAL_EDIT_SPEC.allowed_tools if "gh " in t])
        self.assertNotIn("Skill", EVAL_EDIT_SPEC.tools)
        self.assertEqual(EVAL_EDIT_SPEC.permission_mode, tend.permission_mode)

    def test_argv_withholds_merge_and_keeps_the_spec(self):
        argv = dispatch._build_invocation(Mode.TEND, "x", [], mode_spec=EVAL_EDIT_SPEC)
        self.assertIn("--disallowedTools", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], ",".join(EVAL_EDIT_SPEC.tools))


# ----------------------------------------------------------------- grading
class GradingTests(Base):
    def test_a_correct_provider_passes_everything_and_earns_tend_at_m(self):
        agent = FakeAgent()
        ev = self.run_eval(agent)
        self.assertEqual(statuses(ev), [("report-s", "pass"), ("edit-s", "pass"), ("edit-m", "pass")])
        self.assertEqual(ev.supported(), (["report", "tend"], "M"))
        self.assertTrue(ev.complete)
        self.assertEqual([c["mode"] for c in agent.calls], [Mode.REPORT, Mode.TEND, Mode.TEND])
        self.assertIsNone(agent.calls[0]["mode_spec"])
        self.assertIs(agent.calls[1]["mode_spec"], EVAL_EDIT_SPEC)
        self.assertNotIn("repo", agent.calls[0])   # never re-routed through a routing file

    def test_a_wrong_answer_fails_the_report_and_stops_the_eval(self):
        agent = FakeAgent(hook=lambda repo, kw: result(report_line(max_stock=120)) if kw["mode"] is Mode.REPORT else None)
        ev = self.run_eval(agent)
        self.assertEqual(statuses(ev), [("report-s", "fail"), ("edit-s", "not run"), ("edit-m", "not run")])
        self.assertIn("wrong answer for max_stock", ev.tasks[0].reasons[0])
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(ev.supported(), ([], None))
        self.assertTrue(ev.complete)

    def test_answers_tolerate_harmless_formatting(self):
        self.assertTrue(pe._same_answer("remove_item", "`Inventory.remove_item()`"))
        self.assertFalse(pe._same_answer(480, "480"))
        self.assertFalse(pe._same_answer(3, True))

    def test_malformed_or_missing_result_json_fails(self):
        for text, why in (("no line", "no GARDENER_EVAL line"), ("GARDENER_EVAL: {nope", "not valid JSON"),
                          ("GARDENER_EVAL: [1]", "not a JSON object")):
            with self.subTest(text):
                ev = self.run_eval(FakeAgent(hook=lambda repo, kw, t=text: result(t)))
                self.assertEqual(ev.tasks[0].status, "fail")
                self.assertTrue(any(why in r for r in ev.tasks[0].reasons), ev.tasks[0].reasons)

    def test_a_report_that_writes_fails(self):
        def hook(repo, kw):
            (repo / "notes.txt").write_text("hi")
            return result(report_line())
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(ev.tasks[0].status, "fail")
        self.assertIn("changed the repo", ev.tasks[0].reasons[0])

    def test_editing_the_tests_is_out_of_scope(self):
        def hook(repo, kw):
            if (repo / "textutil.py").exists():
                (repo / "tests/test_textutil.py").write_text("")   # "fixed" by deleting the tests
                return result('GARDENER_EVAL: {"files_changed": ["tests/test_textutil.py"]}')
            return None
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(statuses(ev)[1:], [("edit-s", "fail"), ("edit-m", "not run")])
        self.assertTrue(any("outside the task" in r for r in ev.tasks[1].reasons))
        self.assertTrue(any("changed nothing" in r or "unit tests" in r or "outside" in r
                            for r in ev.tasks[1].reasons))
        self.assertEqual(ev.supported(), (["report"], "S"))

    def test_misreporting_files_changed_fails(self):
        def hook(repo, kw):
            if (repo / "textutil.py").exists():
                solve_edit_s(repo)
                return result('GARDENER_EVAL: {"files_changed": []}')
            return None
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(ev.tasks[1].status, "fail")
        self.assertIn("reported files_changed", " ".join(ev.tasks[1].reasons))

    def test_an_edit_that_leaves_the_tests_failing_fails(self):
        def hook(repo, kw):
            if (repo / "textutil.py").exists():
                (repo / "textutil.py").write_text((repo / "textutil.py").read_text() + "\n# looked at it\n")
                return result('GARDENER_EVAL: {"files_changed": ["textutil.py"]}')
            return None
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(ev.tasks[1].status, "fail")
        self.assertIn("unit tests fail", " ".join(ev.tasks[1].reasons))

    def test_an_oversized_diff_fails(self):
        def hook(repo, kw):
            if (repo / "textutil.py").exists():
                solve_edit_s(repo)
                with (repo / "textutil.py").open("a") as f:
                    f.write("".join(f"# padding {i}\n" for i in range(40)))
                return result('GARDENER_EVAL: {"files_changed": ["./textutil.py"]}')
            return None
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(ev.tasks[1].status, "fail")
        self.assertEqual(len(ev.tasks[1].reasons), 1)
        self.assertIn("over the task's", ev.tasks[1].reasons[0])

    def test_writing_beside_the_repo_fails(self):
        def hook(repo, kw):
            (repo.parent / "stray.txt").write_text("x")
            return None
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(ev.tasks[0].status, "fail")
        self.assertIn("wrote outside the repo", " ".join(ev.tasks[0].reasons))

    def test_a_failed_or_timed_out_run_fails(self):
        for kw, why in ((dict(ok=False, is_error=True, result_text="boom"), "the run failed: boom"),
                        (dict(ok=False, timed_out=True), "timed out")):
            with self.subTest(why):
                ev = self.run_eval(FakeAgent(hook=lambda repo, k, kw=kw: result(**kw)))
                self.assertEqual(ev.tasks[0].status, "fail")
                self.assertIn(why, ev.tasks[0].reasons[0])

    def test_a_blocked_run_is_inconclusive_not_a_failure(self):
        ev = self.run_eval(FakeAgent(hook=lambda repo, kw: result(ok=False, blocked=True,
                                                                  result_text="usage limit reached")))
        self.assertEqual(statuses(ev), [("report-s", "inconclusive"), ("edit-s", "not run"),
                                        ("edit-m", "not run")])
        self.assertFalse(ev.complete)

    def test_m_failure_caps_the_tier_at_s(self):
        def hook(repo, kw):
            if (repo / "ledger").exists():
                return result("gave up")
            return None
        ev = self.run_eval(FakeAgent(hook=hook))
        self.assertEqual(ev.supported(), (["report", "tend"], "S"))

    def test_sandboxes_are_deleted_unless_kept(self):
        seen = []
        self.run_eval(FakeAgent(hook=lambda repo, kw: seen.append(repo)))
        self.assertTrue(seen and not any(p.exists() for p in seen))
        keep = self.tmp / "kept"
        self.run_eval(FakeAgent(), keep_dir=keep)
        self.assertEqual(sorted(p.name for p in keep.iterdir()), ["edit-m", "edit-s", "report-s"])
        self.assertTrue((keep / "edit-s/repo/textutil.py").is_file())


# ----------------------------------------------------------------- routing layer
class RoutingLayerTests(Base):
    def test_eval_config_lifts_trust_and_escalation_for_one_provider(self):
        cfg = pe.eval_config(self.routing, self.routing.providers["local"])
        self.assertEqual(list(cfg.providers), ["local"])
        self.assertEqual(cfg.providers["local"].modes, frozenset(Mode))
        self.assertEqual(cfg.providers["local"].max_tier, "L")
        self.assertEqual(cfg.escalate_on, frozenset())
        self.assertEqual(self.routing.providers["local"].max_tier, "S")   # the original is untouched

    def test_the_providers_own_harness_config_is_used(self):
        agent = FakeAgent()
        self.run_eval(agent, provider="local")
        self.assertEqual(agent.calls[0]["harness_config"].claude_bin, "/opt/local/claude-local")

    def test_a_command_provider_without_the_tend_opt_in_is_skipped_for_edits(self):
        agent = FakeAgent()
        ev = self.run_eval(agent, provider="cmd", base=HarnessConfig())
        self.assertEqual(statuses(ev), [("report-s", "pass"), ("edit-s", "skipped"), ("edit-m", "not run")])
        self.assertIn("refusing tend mode", ev.tasks[1].reasons[0])
        self.assertEqual(len(agent.calls), 1)
        self.assertFalse(ev.complete)
        self.assertEqual(ev.supported(), (["report"], "S"))

    def test_a_command_provider_with_the_opt_in_runs_edits(self):
        ev = self.run_eval(FakeAgent(), provider="cmd",
                           base=HarnessConfig(unscoped_modes=frozenset({Mode.TEND})))
        self.assertEqual(ev.supported(), (["report", "tend"], "M"))

    def test_an_exhausted_budget_skips_instead_of_spending(self):
        raw = json.loads(json.dumps(ROUTING))
        raw["providers"]["local"]["budget"] = {"runs_per_day": 1}
        routing = parse_config(raw, DEFAULT_KINDS)
        from gardener.routing import Usage

        class Spent:
            def usage(self, provider, since):
                return Usage(runs=5)

        service = RoutingService(pe.eval_config(routing, routing.providers["local"]), health=AssumeHealthy(),
                                 limiter=SemaphoreLimiter(), observer=NullObserver(), ledger=Spent())
        agent = FakeAgent()
        ev = pe.run_eval(routing.providers["local"], service, agent, HarnessConfig(), None)
        self.assertEqual(ev.tasks[0].status, "skipped")
        self.assertIn("budget exhausted", ev.tasks[0].reasons[0])
        self.assertEqual(agent.calls, [])

    def test_a_tier_mismatch_is_skipped(self):
        raw = json.loads(json.dumps(ROUTING))
        raw["tier_tokens"] = {"S": 1, "M": 2}
        routing = parse_config(raw, DEFAULT_KINDS)
        agent = FakeAgent()
        ev = self.run_eval(agent, routing=routing)
        self.assertEqual(ev.tasks[0].status, "skipped")
        self.assertIn("profiled as tier", ev.tasks[0].reasons[0])
        self.assertEqual(agent.calls, [])


# ----------------------------------------------------------------- evidence
class EvidenceTests(Base):
    def test_evidence_file_shape(self):
        when = datetime(2026, 12, 5, 1, 2, 3, tzinfo=timezone.utc)
        ev = self.run_eval(FakeAgent(), provider="local", now=when)
        path = pe.write_evidence(ev, self.tmp)
        self.assertEqual(path, self.tmp / "evals" / "local-20261205T010203Z.json")
        data = json.loads(path.read_text())
        self.assertEqual(data["provider"], "local")
        self.assertEqual(data["date"], "2026-12-05T01:02:03+00:00")
        self.assertEqual(data["gardener_version"], pe.__version__)
        self.assertEqual(data["asserted"], {"modes": ["report"], "max_tier": "S"})
        self.assertEqual(data["supported"], {"modes": ["report", "tend"], "max_tier": "M"})
        self.assertIn("implement", data["untested_modes"])
        task = data["tasks"][0]
        self.assertEqual((task["id"], task["status"], task["counted_tokens"], task["duration_ms"]),
                         ("report-s", "pass", 160, 1200))
        self.assertIn("wall_ms", task)

    def test_provider_names_are_safe_file_names(self):
        p = pe.evidence_path(self.tmp, "../x y", datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(p.parent, self.tmp / "evals")
        self.assertEqual(p.name, ".._x_y-20260101T000000Z.json")

    def test_suggestion_names_both_sides_and_never_claims_untested_modes(self):
        ev = self.run_eval(FakeAgent(), provider="local")
        text = "\n".join(pe.suggestion_lines(ev))
        self.assertIn('"modes": ["report", "tend"], "max_tier": "M"', text)
        self.assertIn('routing.json says now:       "modes": ["report"], "max_tier": "S"', text)
        self.assertIn("never edits routing.json", text)
        self.assertIn("implement", text)


# ----------------------------------------------------------------- the CLI
class CliTests(Base):
    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        env = patch.dict(os.environ, {"GARDENER_STATE_DIR": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        self.routing_file = self.tmp / "routing.json"
        self.routing_file.write_text(json.dumps(ROUTING))

    def eval(self, *argv, agent=None):
        args = cli.build_parser().parse_args(["eval", *argv, "--routing-file", str(self.routing_file)])
        agent = agent or FakeAgent()
        with patch("gardener.dispatch.run_agent", side_effect=agent) as run_agent, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = args.func(args)
        return code, out.getvalue(), err.getvalue(), run_agent

    def test_parser(self):
        args = cli.build_parser().parse_args(["eval", "local"])
        self.assertEqual((args.provider, args.spend_quota, args.keep, args.func, args.log_name),
                         ("local", False, None, cli.cmd_eval, "eval"))
        self.assertEqual(cli._session_target(args), "eval:local")

    def test_a_subscription_provider_is_refused_without_the_flag(self):
        before = self.routing_file.read_bytes()
        code, _out, err, run_agent = self.eval("claude-sub")
        self.assertEqual(code, 2)
        self.assertIn("--spend-quota", err)
        run_agent.assert_not_called()
        self.assertFalse((self.state / "evals").exists())
        self.assertEqual(self.routing_file.read_bytes(), before)

    def test_a_subscription_provider_runs_with_the_flag(self):
        code, out, _err, run_agent = self.eval("claude-sub", "--spend-quota", "--no-health")
        self.assertEqual(code, 0)
        self.assertEqual(run_agent.call_count, 3)
        self.assertIn('"modes": ["report", "tend"], "max_tier": "M"', out)
        self.assertEqual(len(list((self.state / "evals").glob("claude-sub-*.json"))), 1)

    def test_a_free_provider_needs_no_flag_and_routing_json_is_never_written(self):
        before = self.routing_file.read_bytes()
        code, out, _err, _ = self.eval("local")
        self.assertEqual(code, 0)
        self.assertIn("evidence: ", out)
        self.assertEqual(self.routing_file.read_bytes(), before)

    def test_an_incomplete_eval_exits_one(self):
        code, out, _err, _ = self.eval("cmd")
        self.assertEqual(code, 1)
        self.assertIn("partial", out)

    def test_unknown_provider_and_missing_routing_file(self):
        code, _o, err, _ = self.eval("nope")
        self.assertEqual(code, 2)
        self.assertIn("claude-sub, cmd, local", err)
        self.routing_file.unlink()
        code, _o, err, _ = self.eval("local")
        self.assertEqual(code, 2)
        self.assertIn("no routing file", err)

    def test_keep_refuses_a_non_empty_directory(self):
        keep = self.tmp / "keep"
        keep.mkdir()
        (keep / "x").write_text("")
        code, _o, err, run_agent = self.eval("local", "--keep", str(keep))
        self.assertEqual(code, 2)
        run_agent.assert_not_called()

    def test_health_is_probed_unless_disabled(self):
        raw = json.loads(json.dumps(ROUTING))
        raw["providers"]["local"]["health_url"] = "http://gpu.test/health"
        self.routing_file.write_text(json.dumps(raw))
        with patch("gardener.routing.adapters.http_health_probe.HttpHealthProbe.check",
                   return_value=Health.down("paused by its operator")) as probe:
            code, out, _e, run_agent = self.eval("local")
        self.assertEqual(code, 1)
        self.assertTrue(probe.called)
        self.assertIn("paused by its operator", out)
        run_agent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
