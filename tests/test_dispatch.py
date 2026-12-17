"""dispatch.py's job is entirely about *what argv gets built* and *how the
result is interpreted* — never actually invoke `claude` here, mock
`_run_in_process_group` (the one call `claude` goes through) instead."""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from gardener.dispatch import (
    ALLOWED_PERMISSION_MODES,
    ModeSpec,
    FORBIDDEN_PERMISSION_MODE,
    MERGE_ALLOWED_TOOL,
    MODE_SPECS,
    TEND_BASE_ALLOWED_TOOLS,
    DispatchError,
    Mode,
    _build_invocation,
    is_device_global_failure,
    looks_like_auth_failure,
    looks_like_network_failure,
    looks_like_usage_limit,
    run_claude,
    tend_mode_spec,
)


class TestBuildInvocationRuntimeGuard(unittest.TestCase):
    """The runtime gate in `_build_invocation`, as distinct from the table
    it guards.

    `TestModeSpecs` below already asserts that no entry in `MODE_SPECS`
    configures `bypassPermissions` or an unrecognized permission mode. That
    covers the *table*. It does not cover the *check* — delete the two
    `raise DispatchError` lines from `_build_invocation` and every one of
    those tests still passes, because they assert about the data the check
    is defending, never about the check firing.

    CLAUDE.md is explicit that this redundancy is the point: the runtime
    check exists "so a future edit to `MODE_SPECS` can't silently regress
    this", and says not to remove it as "belt and suspenders no one needs".
    A guard whose own failure is invisible isn't belt and suspenders.

    It is also not hypothetical. `_build_invocation` takes a `mode_spec`
    override — `run_claude` threads one through, and `tend_mode_spec()`
    builds one at runtime rather than reading it from the table — so a spec
    that never appears in `MODE_SPECS` genuinely can reach this code.
    """

    def _spec(self, permission_mode):
        return ModeSpec(tools=("Read", "Grep"), permission_mode=permission_mode)

    def test_a_spec_configuring_bypass_permissions_is_refused(self):
        with self.assertRaises(DispatchError) as ctx:
            _build_invocation(
                Mode.REPORT, "prompt", [], mode_spec=self._spec(FORBIDDEN_PERMISSION_MODE)
            )
        self.assertIn(FORBIDDEN_PERMISSION_MODE, str(ctx.exception))

    def test_an_unrecognized_permission_mode_is_refused(self):
        """Fails closed on anything not explicitly allowed, rather than
        passing an unknown value through to `claude` and trusting it to
        reject the mode itself."""
        with self.assertRaises(DispatchError) as ctx:
            _build_invocation(Mode.REPORT, "prompt", [], mode_spec=self._spec("yolo"))
        self.assertIn("unrecognized permission mode", str(ctx.exception))
        self.assertIn("yolo", str(ctx.exception))

    def test_the_forbidden_mode_is_not_also_on_the_allow_list(self):
        """The two checks are ordered — forbidden first, then allow-list.
        If `bypassPermissions` were ever added to `ALLOWED_PERMISSION_MODES`
        the ordering would still save us, but the two constants would be in
        direct contradiction, which is worth failing on by itself."""
        self.assertNotIn(FORBIDDEN_PERMISSION_MODE, ALLOWED_PERMISSION_MODES)

    def test_a_valid_override_spec_still_builds(self):
        """Guards against the guard being over-broad: a legitimate runtime
        spec (the shape `tend_mode_spec()` produces) must pass through."""
        argv = _build_invocation(Mode.TEND, "prompt", [], mode_spec=self._spec("default"))
        self.assertIn("--permission-mode", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
        self.assertNotIn(FORBIDDEN_PERMISSION_MODE, argv)


class TestModeSpecs(unittest.TestCase):
    def test_bypass_permissions_never_configured_for_any_mode(self):
        for mode, spec in MODE_SPECS.items():
            self.assertNotEqual(
                spec.permission_mode, FORBIDDEN_PERMISSION_MODE,
                f"{mode} must never use {FORBIDDEN_PERMISSION_MODE}",
            )

    def test_every_configured_permission_mode_is_in_the_allow_list(self):
        for mode, spec in MODE_SPECS.items():
            self.assertIn(spec.permission_mode, ALLOWED_PERMISSION_MODES, mode)

    def test_report_mode_has_no_mutating_tool(self):
        spec = MODE_SPECS[Mode.REPORT]
        for mutating in ("Write", "Edit", "Bash", "NotebookEdit"):
            self.assertNotIn(mutating, spec.tools)

    def test_file_issue_mode_has_no_write_or_edit_tool(self):
        spec = MODE_SPECS[Mode.FILE_ISSUE]
        self.assertNotIn("Write", spec.tools)
        self.assertNotIn("Edit", spec.tools)

    def test_implement_and_file_issue_scope_bash_narrowly(self):
        for mode in (Mode.IMPLEMENT, Mode.FILE_ISSUE):
            spec = MODE_SPECS[mode]
            self.assertIn("Bash", spec.tools)
            self.assertTrue(spec.allowed_tools, f"{mode} must scope Bash via allowedTools")
            for pattern in spec.allowed_tools:
                if pattern.startswith("Bash("):
                    self.assertNotEqual(pattern, "Bash(*)")


class TestBuildInvocation(unittest.TestCase):
    def test_report_mode_argv_has_no_write_tools_and_uses_plan_permission(self):
        argv = _build_invocation(Mode.REPORT, "prompt text", [])
        self.assertIn("--permission-mode", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "plan")
        tools_value = argv[argv.index("--tools") + 1]
        self.assertNotIn("Write", tools_value.split(","))
        self.assertNotIn("Bash", tools_value.split(","))
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("--allowedTools", argv)
        # Prompt must sit right after -p, not at the end — --add-dir is
        # variadic and would otherwise swallow a trailing prompt as one
        # more directory (a real bug this test guards against regressing).
        self.assertEqual(argv[argv.index("-p") + 1], "prompt text")

    def test_add_dir_does_not_swallow_the_prompt(self):
        argv = _build_invocation(Mode.REPORT, "prompt text", [Path("/a")])
        self.assertEqual(argv[argv.index("-p") + 1], "prompt text")
        self.assertEqual(argv[argv.index("--add-dir") + 1], "/a")
        # --add-dir's value must be the directory, not the prompt swallowed
        # in as an extra variadic item.
        self.assertNotEqual(argv[argv.index("--add-dir") + 1], "prompt text")

    def test_implement_mode_argv_scopes_bash_and_uses_default_permission(self):
        argv = _build_invocation(Mode.IMPLEMENT, "prompt", [])
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
        allowed = argv[argv.index("--allowedTools") + 1]
        self.assertIn("Bash(git *)", allowed)
        self.assertNotIn("bypassPermissions", argv)

    def test_add_dirs_are_passed_through(self):
        argv = _build_invocation(Mode.REPORT, "prompt", [Path("/a"), Path("/b")])
        self.assertEqual(argv.count("--add-dir"), 2)
        self.assertIn("/a", argv)
        self.assertIn("/b", argv)

    def test_model_override_passed_through(self):
        argv = _build_invocation(Mode.REPORT, "prompt", [], model="opus")
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opus")

    def test_never_constructs_bypass_permissions_regardless_of_mode(self):
        for mode in Mode:
            if mode not in MODE_SPECS:
                # Mode.TEND has no fixed MODE_SPECS entry — its spec varies
                # per invocation and must be built with tend_mode_spec()
                # (see TestTendModeSpec below).
                continue
            argv = _build_invocation(mode, "prompt", [])
            self.assertNotIn("bypassPermissions", argv)


class TestCreateDevLoopModeSpec(unittest.TestCase):
    def test_has_write_but_no_bash_gh_pr_merge(self):
        spec = MODE_SPECS[Mode.CREATE_DEV_LOOP]
        self.assertIn("Write", spec.tools)
        self.assertIn("Bash", spec.tools)
        # gh pr list (read-only exploration, per create-dev-loop's own Step
        # 2) is fine here — merge is the one gh pr subcommand this mode
        # must never be able to reach.
        for pattern in spec.allowed_tools:
            self.assertFalse(pattern.startswith("Bash(gh pr merge"), pattern)
        self.assertNotEqual(spec.permission_mode, FORBIDDEN_PERMISSION_MODE)
        self.assertIn(spec.permission_mode, ALLOWED_PERMISSION_MODES)

    def test_argv_builds_without_a_mode_spec_override(self):
        argv = _build_invocation(Mode.CREATE_DEV_LOOP, "prompt", [])
        self.assertIn("Write", argv[argv.index("--tools") + 1].split(","))


class TestTendModeSpec(unittest.TestCase):
    def test_merge_tool_absent_when_not_eligible(self):
        spec = tend_mode_spec(allow_merge_eligible=False)
        self.assertNotIn(MERGE_ALLOWED_TOOL, spec.allowed_tools)

    def test_merge_tool_present_only_when_eligible(self):
        spec = tend_mode_spec(allow_merge_eligible=True)
        self.assertIn(MERGE_ALLOWED_TOOL, spec.allowed_tools)

    def test_base_allowed_tools_never_include_bare_gh_pr_wildcard(self):
        # (`align --implement` is held to the same rule; see
        # test_implement_never_grants_gh_pr_merge.)
        # A bare "Bash(gh pr *)" would structurally re-permit merge via
        # pattern matching regardless of eligibility (confirmed live — see
        # dispatch.py's module docstring point 4) — tend must never use it.
        self.assertNotIn("Bash(gh pr *)", TEND_BASE_ALLOWED_TOOLS)

    def test_implement_never_grants_gh_pr_merge(self):
        # Until 0.4.6 `align --implement` granted a bare "Bash(gh pr *)",
        # which matches `gh pr merge` (module docstring point 4).
        allowed = MODE_SPECS[Mode.IMPLEMENT].allowed_tools
        self.assertNotIn("Bash(gh pr *)", allowed)
        self.assertNotIn(MERGE_ALLOWED_TOOL, allowed)
        self.assertFalse([t for t in allowed if "merge" in t or t.endswith("gh pr *)")], allowed)
        self.assertIn("Bash(gh pr create *)", allowed)

    def test_merge_pattern_never_leaks_into_base_list(self):
        self.assertNotIn(MERGE_ALLOWED_TOOL, TEND_BASE_ALLOWED_TOOLS)

    def test_self_approval_and_whole_api_patterns_stay_absent(self):
        # See issue #40 and module docstring point 9. `gh pr review *` also
        # spells `gh pr review --approve` (a session approving its own PR,
        # potentially satisfying a branch-protection gate); `gh api *` is a
        # wildcard over the entire GitHub API. Both are tempting "fixes" for
        # the review-posting gap and both must stay out — the preamble
        # points the run at `gh pr comment` instead, which IS granted.
        for eligible in (True, False):
            for pattern in tend_mode_spec(eligible).allowed_tools:
                self.assertFalse(pattern.startswith("Bash(gh pr review"), pattern)
                self.assertFalse(pattern.startswith("Bash(gh api"), pattern)
        self.assertIn("Bash(gh pr comment *)", TEND_BASE_ALLOWED_TOOLS)

    def test_no_askuserquestion_agent_or_schedulewakeup_in_tools(self):
        for eligible in (True, False):
            spec = tend_mode_spec(eligible)
            for excluded in ("AskUserQuestion", "Agent", "ScheduleWakeup"):
                self.assertNotIn(excluded, spec.tools)

    def test_never_uses_bypass_permissions(self):
        for eligible in (True, False):
            spec = tend_mode_spec(eligible)
            self.assertNotEqual(spec.permission_mode, FORBIDDEN_PERMISSION_MODE)
            self.assertIn(spec.permission_mode, ALLOWED_PERMISSION_MODES)

    def test_argv_reflects_eligibility_via_mode_spec_override(self):
        argv_ineligible = _build_invocation(
            Mode.TEND, "prompt", [], mode_spec=tend_mode_spec(False)
        )
        argv_eligible = _build_invocation(
            Mode.TEND, "prompt", [], mode_spec=tend_mode_spec(True)
        )
        self.assertNotIn(MERGE_ALLOWED_TOOL, argv_ineligible[argv_ineligible.index("--allowedTools") + 1])
        self.assertIn(MERGE_ALLOWED_TOOL, argv_eligible[argv_eligible.index("--allowedTools") + 1])

    def test_tend_mode_requires_explicit_mode_spec(self):
        with self.assertRaises(DispatchError):
            run_claude(Mode.TEND, "prompt", Path("/tmp"))


def _fake_completed(stdout_obj, returncode=0):
    return subprocess.CompletedProcess(
        args=["claude"], returncode=returncode, stdout=json.dumps(stdout_obj), stderr=""
    )


class TestRunClaude(unittest.TestCase):
    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_successful_run_parses_json_result(self, mock_run, _which):
        mock_run.return_value = _fake_completed({
            "result": "## Gap checklist\nGARDENER_SUMMARY: 2 gaps found",
            "is_error": False,
            "total_cost_usd": 0.42,
            "session_id": "sess-1",
            "permission_denials": [],
        })
        result = run_claude(Mode.REPORT, "prompt", Path("/tmp"))
        self.assertTrue(result.ok)
        self.assertIn("GARDENER_SUMMARY", result.result_text)
        self.assertEqual(result.cost_usd, 0.42)
        self.assertEqual(result.session_id, "sess-1")
        self.assertEqual(result.permission_denials, [])

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_is_error_flag_makes_result_not_ok(self, mock_run, _which):
        mock_run.return_value = _fake_completed({
            "result": "something went wrong",
            "is_error": True,
        })
        result = run_claude(Mode.REPORT, "prompt", Path("/tmp"))
        self.assertFalse(result.ok)
        self.assertTrue(result.is_error)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_permission_denials_surfaced_in_result(self, mock_run, _which):
        mock_run.return_value = _fake_completed({
            "result": "done",
            "is_error": False,
            "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}}],
        })
        result = run_claude(Mode.IMPLEMENT, "prompt", Path("/tmp"))
        self.assertEqual(len(result.permission_denials), 1)
        self.assertEqual(result.permission_denials[0]["tool_name"], "Bash")

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_unparseable_stdout_is_reported_as_not_ok(self, mock_run, _which):
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude"], returncode=0, stdout="not json", stderr=""
        )
        result = run_claude(Mode.REPORT, "prompt", Path("/tmp"))
        self.assertFalse(result.ok)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group", side_effect=subprocess.TimeoutExpired(cmd="claude", timeout=5))
    def test_timeout_is_reported_not_raised(self, _mock_run, _which):
        result = run_claude(Mode.REPORT, "prompt", Path("/tmp"), timeout=5)
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)

    @patch("gardener.dispatch.shutil.which", return_value=None)
    def test_missing_claude_binary_raises_dispatch_error(self, _which):
        with self.assertRaises(DispatchError):
            run_claude(Mode.REPORT, "prompt", Path("/tmp"))

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    @patch("gardener.dispatch.start_transcript_watcher")
    def test_starts_transcript_watcher_with_the_dispatch_cwd_before_the_dispatch_call(
        self, mock_watcher, mock_run, _which
    ):
        # The watcher must be started before the dispatch call blocks, with the
        # same cwd the dispatch itself uses — see transcript.py and
        # dispatch.py's "Live transcript visibility" docstring section. This
        # never touches a real filesystem or thread: start_transcript_watcher
        # itself is mocked out entirely, this only checks the wiring.
        mock_run.return_value = _fake_completed({"result": "ok", "is_error": False})
        cwd = Path("/some/repo/checkout")
        run_claude(Mode.REPORT, "prompt", cwd)
        mock_watcher.assert_called_once()
        args, kwargs = mock_watcher.call_args
        self.assertEqual(args[0], cwd)
        self.assertIn("after", kwargs)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group", side_effect=subprocess.TimeoutExpired(cmd="claude", timeout=5))
    @patch("gardener.dispatch.start_transcript_watcher")
    def test_transcript_watcher_still_started_even_on_timeout(self, mock_watcher, _mock_run, _which):
        # The watcher is started unconditionally before the blocking call —
        # it doesn't know or care how the dispatch turns out.
        run_claude(Mode.REPORT, "prompt", Path("/tmp"), timeout=5)
        mock_watcher.assert_called_once()


# The exact text observed on 2026-07-24 when twelve of fifteen overnight
# repos failed in under a minute — see AUTH_FAILURE_MARKERS. Kept verbatim
# here rather than paraphrased so these tests stay anchored to a real
# failure rather than to the matcher's own wording.
REAL_AUTH_FAILURE_TEXT = "Failed to authenticate: OAuth session expired and could not be refreshed"


class TestLooksLikeAuthFailure(unittest.TestCase):
    def test_matches_the_real_observed_failure_text(self):
        self.assertTrue(looks_like_auth_failure(REAL_AUTH_FAILURE_TEXT, ""))

    def test_matches_regardless_of_which_stream_carried_it(self):
        self.assertTrue(looks_like_auth_failure("", REAL_AUTH_FAILURE_TEXT))

    def test_match_is_case_insensitive(self):
        self.assertTrue(looks_like_auth_failure(REAL_AUTH_FAILURE_TEXT.upper(), ""))

    def test_ordinary_failure_text_is_not_an_auth_failure(self):
        self.assertFalse(
            looks_like_auth_failure("tests failed: 3 assertions in test_foo.py", "npm ERR!")
        )


# The exact texts observed in `gardener status` history for the other two
# device-global classes, kept verbatim for the same reason as the auth one
# above. The usage-limit string burned 20 of the garden's 32 repos in four
# minutes on 2026-07-25 (and 15 more on 2026-07-20); the two GitHub strings
# burned 17 across 2026-07-21 and 2026-07-25. None of them were classified
# at the time, so the resume cursor advanced past every affected repo.
REAL_USAGE_LIMIT_TEXT = "You've hit your session limit \u00b7 resets 12am (UTC)"
REAL_NETWORK_TEXT = (
    "could not determine default branch for owner/repo: error connecting to "
    "api.github.com\ncheck your internet connection or https://githubstatus.com"
)
REAL_GRAPHQL_EOF_TEXT = (
    'could not determine default branch for owner/repo: Post '
    '"https://api.github.com/graphql": unexpected EOF'
)
# The same outage class in a third wording, which nothing matched until
# 2026-08-05: two repos failed in the same second on 2026-08-04 with Go's
# http2 transport error rather than either string above, so both were
# charged to the repo they happened to hit and the cursor advanced past
# them.
REAL_HTTP2_TEXT = (
    'could not determine default branch for owner/repo: Post '
    '"https://api.github.com/graphql": http2: client conn could not be established'
)
# The wrapper all three share. Deliberately NOT a marker: `cli.py`'s
# `_default_branch_name` raises it for a deleted/renamed/permission-denied
# repo too, and treating that as device-global would abort the batch nightly
# on a repo that is permanently gone.
DEFAULT_BRANCH_WRAPPER_ONLY_TEXT = (
    "could not determine default branch for owner/deleted-repo: "
    "GraphQL: Could not resolve to a Repository with the name "
    "'owner/deleted-repo'. (repository)"
)


class TestLooksLikeUsageLimit(unittest.TestCase):
    def test_matches_the_real_observed_failure_text(self):
        self.assertTrue(looks_like_usage_limit(REAL_USAGE_LIMIT_TEXT, ""))

    def test_match_is_case_insensitive_and_stream_agnostic(self):
        self.assertTrue(looks_like_usage_limit("", REAL_USAGE_LIMIT_TEXT.upper()))

    def test_a_usage_limit_is_not_misread_as_an_auth_failure(self):
        """The distinction has teeth: an auth failure is retried in-process,
        a usage limit must not be (its reset is hours away)."""
        self.assertFalse(looks_like_auth_failure(REAL_USAGE_LIMIT_TEXT, ""))

    def test_ordinary_failure_text_is_not_a_usage_limit(self):
        self.assertFalse(looks_like_usage_limit("tests failed: 3 assertions", ""))


class TestLooksLikeNetworkFailure(unittest.TestCase):
    def test_matches_the_real_connectivity_text(self):
        self.assertTrue(looks_like_network_failure(REAL_NETWORK_TEXT, ""))

    def test_matches_the_real_graphql_eof_text(self):
        self.assertTrue(looks_like_network_failure(REAL_GRAPHQL_EOF_TEXT, ""))

    def test_matches_the_real_http2_transport_text(self):
        self.assertTrue(looks_like_network_failure(REAL_HTTP2_TEXT, ""))

    def test_matches_sibling_http2_conn_wordings(self):
        """The marker is a broad substring on purpose — Go emits several
        `http2: client conn ...` variants and none of them is a contract."""
        for text in (
            'Post "https://api.github.com/graphql": http2: client conn is closed',
            'Post "https://api.github.com/graphql": http2: client conn has been closed',
        ):
            with self.subTest(text=text[-40:]):
                self.assertTrue(looks_like_network_failure(text, ""))

    def test_ordinary_failure_text_is_not_a_network_failure(self):
        self.assertFalse(looks_like_network_failure("tests failed: 3 assertions", ""))

    def test_the_default_branch_wrapper_alone_is_not_a_network_failure(self):
        """A repo that is genuinely gone raises the same wrapper sentence as
        every recorded outage. Only the transport error `gh` appends to it
        may classify — matching the wrapper would make one dead repo abort
        the garden every night."""
        self.assertFalse(
            looks_like_network_failure(DEFAULT_BRANCH_WRAPPER_ONLY_TEXT, "")
        )


class TestIsDeviceGlobalFailure(unittest.TestCase):
    """The single predicate `cmd_overnight` aborts a batch on — it must
    cover all three real classes, since missing any one of them costs a
    whole overnight cycle."""

    def test_covers_every_real_observed_failure(self):
        for text in (
            REAL_AUTH_FAILURE_TEXT,
            REAL_USAGE_LIMIT_TEXT,
            REAL_NETWORK_TEXT,
            REAL_GRAPHQL_EOF_TEXT,
            REAL_HTTP2_TEXT,
        ):
            with self.subTest(text=text[:40]):
                self.assertTrue(is_device_global_failure(text))

    def test_a_genuine_per_repo_failure_is_not_device_global(self):
        """The costly false positive: if an ordinary repo failure tripped
        this, one bad repo would abort the whole garden every night."""
        for text in (
            "tests failed: 3 assertions in test_foo.py",
            "PR #12 opened; 2 issues filed",
            "build failed: compilation error in Main.java",
            DEFAULT_BRANCH_WRAPPER_ONLY_TEXT,
        ):
            with self.subTest(text=text[:40]):
                self.assertFalse(is_device_global_failure(text))


class TestAuthFailureRetry(unittest.TestCase):
    """`run_claude` retries an auth failure and nothing else. `sleep_fn` is
    always injected here — these tests must never actually sleep."""

    def setUp(self):
        self.slept = []

    def _auth_failure(self):
        return _fake_completed(
            {"result": REAL_AUTH_FAILURE_TEXT, "is_error": True, "total_cost_usd": 0.0},
            returncode=1,
        )

    def _usage_limit_failure(self):
        return _fake_completed(
            {"result": REAL_USAGE_LIMIT_TEXT, "is_error": True, "total_cost_usd": 0.0},
            returncode=1,
        )

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_usage_limit_is_flagged_blocked_but_never_retried(self, mock_run, _which):
        """A usage window resets at a wall-clock hour that is routinely
        hours out, so the in-process backoff cannot outlast it — retrying
        would only burn the night's budget asleep. It must still be
        `blocked`, which is what actually stops the batch."""
        mock_run.return_value = self._usage_limit_failure()
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1, 2, 3), sleep_fn=self.slept.append,
        )
        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(self.slept, [])
        self.assertTrue(result.blocked)
        self.assertFalse(result.auth_failed)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_auth_failure_is_also_flagged_blocked(self, mock_run, _which):
        mock_run.return_value = self._auth_failure()
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(), sleep_fn=self.slept.append,
        )
        self.assertTrue(result.blocked)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_an_ordinary_failure_is_not_blocked(self, mock_run, _which):
        mock_run.return_value = _fake_completed(
            {"result": "tests failed: 3 assertions", "is_error": True}, returncode=1,
        )
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(), sleep_fn=self.slept.append,
        )
        self.assertFalse(result.blocked)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_a_wrapper_exiting_tempfail_is_blocked(self, mock_run, _which):
        """A GARDENER_CLAUDE_BIN wrapper for another model provider exits 75
        (EX_TEMPFAIL) with no JSON when that provider is paused or down:
        every remaining repo would fail the same way, so it must stop the batch."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude"], returncode=75, stdout="",
            stderr="provider is paused; try again later\n",
        )
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1,), sleep_fn=self.slept.append,
        )
        self.assertTrue(result.blocked)
        self.assertFalse(result.auth_failed)
        self.assertEqual(mock_run.call_count, 1)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_a_plain_crash_without_json_is_not_blocked(self, mock_run, _which):
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude"], returncode=1, stdout="", stderr="Segmentation fault\n",
        )
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(), sleep_fn=self.slept.append,
        )
        self.assertFalse(result.blocked)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_auth_failure_is_flagged_on_the_result(self, mock_run, _which):
        mock_run.return_value = self._auth_failure()
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(), sleep_fn=self.slept.append,
        )
        self.assertTrue(result.auth_failed)
        self.assertFalse(result.ok)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_retries_until_backoff_is_exhausted_then_gives_up(self, mock_run, _which):
        mock_run.return_value = self._auth_failure()
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1, 2, 3), sleep_fn=self.slept.append,
        )
        # 3 backoff entries => 4 total attempts, sleeping between each pair.
        self.assertEqual(mock_run.call_count, 4)
        self.assertEqual(self.slept, [1, 2, 3])
        self.assertTrue(result.auth_failed)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_stops_retrying_as_soon_as_auth_recovers(self, mock_run, _which):
        mock_run.side_effect = [
            self._auth_failure(),
            self._auth_failure(),
            _fake_completed({"result": "GARDENER_SUMMARY: done", "is_error": False}),
        ]
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1, 2, 3), sleep_fn=self.slept.append,
        )
        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual(self.slept, [1, 2])
        self.assertTrue(result.ok)
        self.assertFalse(result.auth_failed)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_ordinary_failure_is_never_retried(self, mock_run, _which):
        # The important half of the policy: a tend cycle that genuinely
        # failed has already mutated its branch, so a blind second run is
        # exactly the wrong response — only auth failures are retried.
        mock_run.return_value = _fake_completed(
            {"result": "the build broke", "is_error": True}, returncode=1
        )
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1, 2, 3), sleep_fn=self.slept.append,
        )
        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(self.slept, [])
        self.assertFalse(result.auth_failed)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group", side_effect=subprocess.TimeoutExpired(cmd="claude", timeout=5))
    def test_timeout_is_not_treated_as_an_auth_failure(self, mock_run, _which):
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"), timeout=5,
            auth_backoff_seconds=(1, 2, 3), sleep_fn=self.slept.append,
        )
        self.assertTrue(result.timed_out)
        self.assertFalse(result.auth_failed)
        self.assertEqual(mock_run.call_count, 1)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_successful_run_quoting_an_auth_string_is_not_an_auth_failure(self, mock_run, _which):
        # A repo whose own code or docs mention these strings must not have
        # its successful tend reclassified — hence the `not ok` guard.
        mock_run.return_value = _fake_completed({
            "result": f"Documented the '{REAL_AUTH_FAILURE_TEXT}' error path",
            "is_error": False,
        })
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1,), sleep_fn=self.slept.append,
        )
        self.assertTrue(result.ok)
        self.assertFalse(result.auth_failed)
        self.assertEqual(mock_run.call_count, 1)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_auth_failure_detected_without_a_json_envelope(self, mock_run, _which):
        # claude dying before it emits any JSON — the message is only on
        # stderr in that case, which is still an auth failure.
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude"], returncode=1, stdout="", stderr=REAL_AUTH_FAILURE_TEXT
        )
        result = run_claude(
            Mode.REPORT, "prompt", Path("/tmp"),
            auth_backoff_seconds=(1,), sleep_fn=self.slept.append,
        )
        self.assertTrue(result.auth_failed)
        self.assertEqual(mock_run.call_count, 2)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Agent harnesses. These run a real stub agent (a tiny Python script, never
# `claude`) against a real throwaway git repo, so the stdin/env/stdout
# contract and the report-mode mutation check are exercised end to end.
# ---------------------------------------------------------------------------

import os
import signal
import time
import sys
import tempfile
import textwrap

from gardener import dev_loop, dispatch
from gardener.dispatch import (
    Harness,
    HarnessConfig,
    check_harness_ready,
    load_harness_config,
    run_agent,
    run_command_harness,
)

_NO_SETTINGS_FILE = Path("/nonexistent/gardener-test/notify.env")


class TestLoadHarnessConfig(unittest.TestCase):
    def test_unset_means_claude_code(self):
        config = load_harness_config(env={}, config_path=_NO_SETTINGS_FILE)
        self.assertIs(config.harness, Harness.CLAUDE_CODE)

    def test_command_harness_from_env(self):
        config = load_harness_config(
            env={
                dispatch.HARNESS_ENV: "command",
                dispatch.COMMAND_ENV: "orket-agent --profile 'big model'",
                dispatch.ALLOW_UNSCOPED_ENV: "1",
            },
            config_path=_NO_SETTINGS_FILE,
        )
        self.assertIs(config.harness, Harness.COMMAND)
        self.assertEqual(config.command, ("orket-agent", "--profile", "big model"))
        self.assertEqual(config.unscoped_modes, dispatch.UNSCOPED_MODES)

    def test_falls_back_to_notify_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notify.env"
            path.write_text("GARDENER_HARNESS=command\nGARDENER_HARNESS_COMMAND=agent\n")
            config = load_harness_config(env={}, config_path=path)
        self.assertIs(config.harness, Harness.COMMAND)
        self.assertEqual(config.command, ("agent",))
        self.assertEqual(config.unscoped_modes, frozenset())

    def test_env_wins_over_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notify.env"
            path.write_text("GARDENER_HARNESS=command\nGARDENER_HARNESS_COMMAND=agent\n")
            config = load_harness_config(env={dispatch.HARNESS_ENV: "claude-code"}, config_path=path)
        self.assertIs(config.harness, Harness.CLAUDE_CODE)

    def test_unknown_harness_raises_instead_of_falling_back(self):
        with self.assertRaises(DispatchError):
            load_harness_config(env={dispatch.HARNESS_ENV: "claud"}, config_path=_NO_SETTINGS_FILE)

    def test_command_harness_without_command_raises(self):
        with self.assertRaises(DispatchError):
            load_harness_config(env={dispatch.HARNESS_ENV: "command"}, config_path=_NO_SETTINGS_FILE)

    def _command(self, **extra):
        env = {dispatch.HARNESS_ENV: "command", dispatch.COMMAND_ENV: "agent", **extra}
        return load_harness_config(env=env, config_path=_NO_SETTINGS_FILE)

    def test_unscoped_opt_in_can_name_individual_modes(self):
        config = self._command(**{dispatch.ALLOW_UNSCOPED_ENV: "implement, file-issue"})
        self.assertEqual(config.unscoped_modes, frozenset({Mode.IMPLEMENT, Mode.FILE_ISSUE}))

    def test_unscoped_opt_in_all_and_off_spellings(self):
        for raw in ("1", "true", "ALL", "yes"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self._command(**{dispatch.ALLOW_UNSCOPED_ENV: raw}).unscoped_modes,
                    dispatch.UNSCOPED_MODES,
                )
        for raw in ("0", "false", "off", "none"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self._command(**{dispatch.ALLOW_UNSCOPED_ENV: raw}).unscoped_modes, frozenset()
                )
        self.assertNotIn(Mode.REPORT, dispatch.UNSCOPED_MODES)

    def test_unscoped_opt_in_unknown_mode_raises(self):
        with self.assertRaises(DispatchError) as cm:
            self._command(**{dispatch.ALLOW_UNSCOPED_ENV: "implement,tned"})
        self.assertIn("tned", str(cm.exception))

    def test_defaults_match_the_constants_when_nothing_is_set(self):
        config = load_harness_config(env={}, config_path=_NO_SETTINGS_FILE)
        self.assertEqual(config.claude_bin, dispatch.CLAUDE_BIN)
        self.assertIsNone(config.model)
        self.assertEqual(config.timeout_for(Mode.REPORT), dispatch.DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(config.timeout_for(Mode.IMPLEMENT), dispatch.DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(config.timeout_for(Mode.TEND), dispatch.TEND_DEFAULT_TIMEOUT_SECONDS)
        self.assertEqual(
            config.timeout_for(Mode.CREATE_DEV_LOOP), dispatch.CREATE_DEV_LOOP_TIMEOUT_SECONDS
        )

    def test_claude_bin_model_and_timeouts_are_settings_on_either_harness(self):
        extra = {
            dispatch.CLAUDE_BIN_ENV: "/opt/claude/bin/claude",
            dispatch.MODEL_ENV: "qwen2.5-coder:32b",
            dispatch.ALIGN_TIMEOUT_ENV: "60",
            dispatch.TEND_TIMEOUT_ENV: "7200",
            dispatch.CREATE_DEV_LOOP_TIMEOUT_ENV: "1200",
        }
        for config in (
            load_harness_config(env=extra, config_path=_NO_SETTINGS_FILE),
            self._command(**extra),
        ):
            with self.subTest(harness=config.harness):
                self.assertEqual(config.claude_bin, "/opt/claude/bin/claude")
                self.assertEqual(config.model, "qwen2.5-coder:32b")
                self.assertEqual(config.timeout_for(Mode.REPORT), 60)
                self.assertEqual(config.timeout_for(Mode.TEND), 7200)
                self.assertEqual(config.timeout_for(Mode.CREATE_DEV_LOOP), 1200)

    def test_bad_timeout_raises(self):
        for raw in ("0", "-5", "soon", "1.5"):
            with self.subTest(raw=raw):
                with self.assertRaises(DispatchError):
                    load_harness_config(
                        env={dispatch.TEND_TIMEOUT_ENV: raw}, config_path=_NO_SETTINGS_FILE
                    )


class TestRunAgentRouting(unittest.TestCase):
    @patch("gardener.dispatch.run_claude")
    def test_claude_code_harness_delegates_to_run_claude_unchanged(self, mock_run_claude):
        spec = tend_mode_spec(True)
        run_agent(
            Mode.TEND, "p", Path("/tmp"), model="m", timeout=7, mode_spec=spec,
            harness_config=HarnessConfig(),
        )
        mock_run_claude.assert_called_once_with(
            Mode.TEND, "p", Path("/tmp"), add_dirs=None, model="m", timeout=7, mode_spec=spec,
            claude_bin=dispatch.CLAUDE_BIN, lean=True,
        )

    @patch("gardener.dispatch.run_claude")
    def test_unset_model_and_timeout_come_from_the_config(self, mock_run_claude):
        config = HarnessConfig(claude_bin="/opt/claude", model="opus", tend_timeout=99)
        run_agent(Mode.TEND, "p", Path("/tmp"), mode_spec=tend_mode_spec(False), harness_config=config)
        kwargs = mock_run_claude.call_args.kwargs
        self.assertEqual((kwargs["model"], kwargs["timeout"], kwargs["claude_bin"]), ("opus", 99, "/opt/claude"))

    @patch("gardener.dispatch.run_claude")
    def test_explicit_model_and_timeout_win_over_the_config(self, mock_run_claude):
        config = HarnessConfig(model="opus", align_timeout=99)
        run_agent(Mode.REPORT, "p", Path("/tmp"), model="sonnet", timeout=5, harness_config=config)
        kwargs = mock_run_claude.call_args.kwargs
        self.assertEqual((kwargs["model"], kwargs["timeout"]), ("sonnet", 5))

    @patch("gardener.dispatch.run_command_harness")
    @patch("gardener.dispatch.run_claude")
    def test_command_harness_never_touches_claude(self, mock_run_claude, mock_command):
        config = HarnessConfig(harness=Harness.COMMAND, command=("agent",))
        run_agent(Mode.REPORT, "p", Path("/tmp"), harness_config=config)
        mock_run_claude.assert_not_called()
        mock_command.assert_called_once()


def _stub_agent(tmp: Path, body: str) -> tuple[str, ...]:
    script = tmp / "stub_agent.py"
    script.write_text(textwrap.dedent(body))
    return (sys.executable, str(script))


def _git_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    for argv in (
        ["git", "init", "-q"],
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(argv, cwd=repo, check=True)
    return repo


_ECHO_AGENT = """
    import json, os, sys
    prompt = sys.stdin.read()
    print(json.dumps({
        "result": "saw: " + prompt,
        "is_error": False,
        "session_id": "orket-run-1",
        "total_cost_usd": 0,
        "permission_denials": [],
        "spec": json.loads(os.environ["GARDENER_HARNESS_SPEC"]),
        "mode": os.environ["GARDENER_HARNESS_MODE"],
        "model": os.environ.get("GARDENER_HARNESS_MODEL"),
        "cwd": os.getcwd(),
    }))
"""


def _pid_alive(pid: int) -> bool:
    """True while `pid` exists and is not a zombie (a killed child of an
    exited parent is reaped by init, but may briefly linger as a zombie)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ", 1)[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False


class TestClaudeTimeoutKillsProcessTree(unittest.TestCase):
    """gardener#187: a timed-out `claude` dispatch must take what `claude`
    started (a tend's builds and test runs) down with it. A fake `claude`
    script stands in for the real one; nothing here invokes `claude`."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @patch("gardener.dispatch.start_transcript_watcher")
    def test_timeout_kills_claudes_children(self, _watcher):
        pid_file = self.tmp / "grandchild.pid"
        fake = self.tmp / "fake-claude"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(600)\n"
        )
        fake.chmod(0o755)
        result = run_claude(Mode.REPORT, "prompt", self.tmp, timeout=3, claude_bin=str(fake))
        self.assertTrue(result.timed_out)
        grandchild = int(pid_file.read_text())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_alive(grandchild):
            time.sleep(0.1)
        self.assertFalse(_pid_alive(grandchild), "claude's child outlived the timeout")


_GUARD_DRIVER = """
import concurrent.futures, signal, sys
sys.path.insert(0, {root!r})
from gardener import dispatch

if {ignore_hup!r}:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
agent = [sys.executable, {agent!r}]
with dispatch.agent_signal_guard():
    # Like `overnight --concurrency 2`: agents on worker threads, the main
    # thread blocked waiting for them.
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(dispatch._run_in_process_group, agent + [str(i)], timeout=600)
                   for i in range(2)]
        for future in futures:
            future.result()
"""

_GUARD_AGENT = """
import subprocess, sys, time
import os
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
# Written whole, then renamed into place: the test polls for these files,
# and a plain write let it read one that existed but was still empty.
path = {pid_dir!r} + "/child-" + sys.argv[1]
open(path + ".tmp", "w").write(str(child.pid))
os.replace(path + ".tmp", path)
time.sleep(600)
"""


class TestAgentSignalGuard(unittest.TestCase):
    """A signal that stops gardener must take its running agents down too:
    each agent runs in its own session, so neither a terminal's Ctrl-C nor
    a SIGTERM to gardener alone reaches it, and an `overnight` worker thread
    never sees the main thread's KeyboardInterrupt. Real processes, never
    `claude`."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        for f in self.tmp.glob("child-[0-9]"):
            try:
                os.kill(int(f.read_text()), 9)
            except (ProcessLookupError, ValueError):
                pass
        self._tmp.cleanup()

    def _start(self, ignore_hup=False):
        agent = self.tmp / "agent.py"
        agent.write_text(_GUARD_AGENT.format(pid_dir=str(self.tmp)))
        driver = self.tmp / "driver.py"
        root = str(Path(dispatch.__file__).resolve().parents[1])
        driver.write_text(_GUARD_DRIVER.format(root=root, agent=str(agent), ignore_hup=ignore_hup))
        stderr = (self.tmp / "driver.stderr").open("w")
        self.addCleanup(stderr.close)
        proc = subprocess.Popen([sys.executable, str(driver)], stdout=subprocess.DEVNULL,
                                stderr=stderr)
        self.addCleanup(self._reap, proc)
        # Generous: the agents start in about 0.1 s, but this only waits for
        # them, so a starved box costs time here rather than a failure.
        deadline = time.monotonic() + 120
        while (time.monotonic() < deadline and proc.poll() is None
               and len(list(self.tmp.glob("child-[0-9]"))) < 2):
            time.sleep(0.1)
        children = [int(f.read_text()) for f in sorted(self.tmp.glob("child-[0-9]"))]
        self.assertEqual(
            len(children), 2,
            f"agents never started (driver exit status {proc.poll()}): "
            f"{(self.tmp / 'driver.stderr').read_text()[-2000:]}",
        )
        return proc, children

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=20)

    def _assert_dead(self, pids):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(_pid_alive(p) for p in pids):
            time.sleep(0.1)
        self.assertFalse(any(_pid_alive(p) for p in pids), "an agent's child outlived gardener")

    def test_sigterm_kills_agents_on_worker_threads(self):
        proc, children = self._start()
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=20), -signal.SIGTERM)
        self._assert_dead(children)

    def test_sigint_kills_agents_then_interrupts(self):
        proc, children = self._start()
        proc.send_signal(signal.SIGINT)
        self.assertNotEqual(proc.wait(timeout=20), 0)
        self._assert_dead(children)

    def test_sighup_kills_agents(self):
        proc, children = self._start()
        proc.send_signal(signal.SIGHUP)
        self.assertEqual(proc.wait(timeout=20), -signal.SIGHUP)
        self._assert_dead(children)

    def test_an_ignored_signal_stays_ignored(self):
        """Under `nohup`, SIGHUP is ignored; the guard must not turn it into
        a kill of every agent."""
        proc, children = self._start(ignore_hup=True)
        proc.send_signal(signal.SIGHUP)
        time.sleep(1)
        self.assertIsNone(proc.poll(), "an ignored SIGHUP stopped gardener")
        self.assertTrue(all(_pid_alive(p) for p in children), "an ignored SIGHUP killed an agent")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
        self._assert_dead(children)

    def test_previous_handlers_are_restored(self):
        before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        with dispatch.agent_signal_guard():
            self.assertIsNot(signal.getsignal(signal.SIGTERM), before[signal.SIGTERM])
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_off_the_main_thread_it_does_nothing(self):
        import threading

        before = signal.getsignal(signal.SIGTERM)
        seen = []

        def worker():
            with dispatch.agent_signal_guard():
                seen.append(signal.getsignal(signal.SIGTERM))

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        self.assertEqual(seen, [before])

    def test_finished_agents_are_not_tracked(self):
        dispatch._run_in_process_group([sys.executable, "-c", "pass"], timeout=30)
        self.assertEqual(dispatch.kill_active_agents(), 0)


class TestRunCommandAgent(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = _git_repo(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def _config(self, body: str, allow_unscoped: bool = False) -> HarnessConfig:
        modes = dispatch.UNSCOPED_MODES if allow_unscoped else frozenset()
        return HarnessConfig(
            harness=Harness.COMMAND, command=_stub_agent(self.tmp, body), unscoped_modes=modes
        )

    def test_report_run_gets_prompt_on_stdin_and_spec_in_env(self):
        result = run_command_harness(
            Mode.REPORT, "audit this", self.repo, self._config(_ECHO_AGENT),
            add_dirs=[Path("/conv")], model="qwen",
        )
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(result.result_text, "saw: audit this")
        self.assertEqual(result.session_id, "orket-run-1")
        envelope = json.loads(result.raw_stdout)
        self.assertEqual(envelope["mode"], "report")
        self.assertEqual(envelope["model"], "qwen")
        self.assertEqual(Path(envelope["cwd"]).resolve(), self.repo.resolve())
        self.assertEqual(envelope["spec"]["tools"], ["Read", "Grep", "Glob"])
        self.assertEqual(envelope["spec"]["permission_mode"], "plan")
        self.assertEqual(envelope["spec"]["add_dirs"], ["/conv"])
        self.assertFalse(envelope["spec"]["merge_allowed"])

    def test_timeout_kills_the_agents_whole_process_tree(self):
        """A harness that starts its real agent as a child must not leave
        that child running after a timeout (the integration suite found
        orphaned agents: subprocess.run only killed the direct child)."""
        pid_file = self.tmp / "grandchild.pid"
        body = f"""
            import subprocess, sys, time
            sys.stdin.read()
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
            open({str(pid_file)!r}, "w").write(str(child.pid))
            time.sleep(600)
        """
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body), timeout=3)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.ok)
        grandchild = int(pid_file.read_text())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_alive(grandchild):
            time.sleep(0.1)
        self.assertFalse(_pid_alive(grandchild), "the agent's child outlived the timeout")

    def test_plain_text_stdout_is_the_result(self):
        body = "import sys; sys.stdin.read(); print('no gaps found')"
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertTrue(result.ok)
        self.assertEqual(result.result_text, "no gaps found")

    def test_nonzero_exit_is_a_failed_run_not_an_exception(self):
        body = "import sys; sys.stdin.read(); print('model unavailable', file=sys.stderr); sys.exit(3)"
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 3)
        self.assertIn("model unavailable", result.stderr)
        self.assertFalse(result.blocked)

    def test_report_run_that_modifies_the_clone_fails(self):
        body = "import sys; sys.stdin.read(); open('touched.txt', 'w').write('x'); print('done')"
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertFalse(result.ok)
        self.assertTrue(result.is_error)
        self.assertIn("modified the target clone", result.stderr)
        self.assertIn("modified the target clone", result.failure_reason)

    def test_ordinary_failure_has_no_failure_reason(self):
        body = "import sys; sys.stdin.read(); sys.exit(3)"
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertFalse(result.ok)
        self.assertEqual(result.failure_reason, "")

    def test_report_run_that_commits_fails(self):
        body = """
            import subprocess, sys
            sys.stdin.read()
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "-q", "--allow-empty", "-m", "sneaky"], check=True)
            print("done")
        """
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertFalse(result.ok)
        self.assertIn("modified the target clone", result.stderr)

    def test_write_modes_refused_without_unscoped_opt_in(self):
        for mode, spec in (
            (Mode.IMPLEMENT, None),
            (Mode.FILE_ISSUE, None),
            (Mode.CREATE_DEV_LOOP, None),
            (Mode.TEND, tend_mode_spec(False)),
        ):
            with self.subTest(mode=mode):
                with self.assertRaises(DispatchError) as cm:
                    run_command_harness(mode, "p", self.repo, self._config(_ECHO_AGENT), mode_spec=spec)
                self.assertIn(dispatch.ALLOW_UNSCOPED_ENV, str(cm.exception))

    def test_tend_with_opt_in_hands_over_merge_eligibility(self):
        config = self._config(_ECHO_AGENT, allow_unscoped=True)
        for eligible in (False, True):
            with self.subTest(eligible=eligible):
                result = run_command_harness(
                    Mode.TEND, "p", self.repo, config, mode_spec=tend_mode_spec(eligible)
                )
                self.assertTrue(result.ok, result.stderr)
                spec = json.loads(result.raw_stdout)["spec"]
                self.assertEqual(spec["merge_allowed"], eligible)
                self.assertEqual(MERGE_ALLOWED_TOOL in spec["allowed_tools"], eligible)

    def test_bypass_permissions_unreachable_on_command_harness_too(self):
        bad = ModeSpec(tools=("Read",), permission_mode=FORBIDDEN_PERMISSION_MODE)
        config = self._config(_ECHO_AGENT, allow_unscoped=True)
        with self.assertRaises(DispatchError):
            run_command_harness(Mode.TEND, "p", self.repo, config, mode_spec=bad)

    def test_missing_command_raises(self):
        config = HarnessConfig(harness=Harness.COMMAND, command=("/nonexistent/agent",))
        with self.assertRaises(DispatchError):
            run_command_harness(Mode.REPORT, "p", self.repo, config)

    def test_timeout_is_reported(self):
        body = "import sys, time; sys.stdin.read(); time.sleep(30)"
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body), timeout=1)
        self.assertFalse(result.ok)
        self.assertTrue(result.timed_out)

    def test_usage_limit_wording_still_blocks_an_overnight_batch(self):
        body = """
            import json, sys
            sys.stdin.read()
            print(json.dumps({"result": "rate limit reached for local server", "is_error": True}))
        """
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)
        self.assertFalse(result.auth_failed)

    def test_harness_can_declare_a_failure_blocked_in_its_own_words(self):
        body = """
            import json, sys
            sys.stdin.read()
            print(json.dumps({"result": "llama-server is not running", "is_error": True, "blocked": True}))
        """
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)

    def test_declared_blocked_is_ignored_on_a_successful_run(self):
        body = """
            import json, sys
            sys.stdin.read()
            print(json.dumps({"result": "fine", "blocked": True}))
        """
        result = run_command_harness(Mode.REPORT, "p", self.repo, self._config(body))
        self.assertTrue(result.ok)
        self.assertFalse(result.blocked)


class TestCheckHarnessReady(unittest.TestCase):
    def test_command_harness_report_needs_no_opt_in(self):
        config = HarnessConfig(harness=Harness.COMMAND, command=(sys.executable,))
        check_harness_ready(Mode.REPORT, config)

    def test_command_harness_tend_needs_opt_in(self):
        config = HarnessConfig(harness=Harness.COMMAND, command=(sys.executable,))
        with self.assertRaises(DispatchError):
            check_harness_ready(Mode.TEND, config)
        check_harness_ready(
            Mode.TEND,
            HarnessConfig(Harness.COMMAND, (sys.executable,), unscoped_modes=dispatch.UNSCOPED_MODES),
        )

    def test_opt_in_is_per_mode(self):
        config = HarnessConfig(
            Harness.COMMAND, (sys.executable,), unscoped_modes=frozenset({Mode.IMPLEMENT})
        )
        check_harness_ready(Mode.IMPLEMENT, config)
        for mode in (Mode.TEND, Mode.FILE_ISSUE, Mode.CREATE_DEV_LOOP):
            with self.subTest(mode=mode):
                with self.assertRaises(DispatchError) as cm:
                    check_harness_ready(mode, config)
                self.assertIn(mode.value, str(cm.exception))

    @patch("gardener.dispatch.shutil.which", return_value=None)
    def test_claude_code_harness_needs_claude(self, _which):
        with self.assertRaises(DispatchError):
            check_harness_ready(Mode.TEND, HarnessConfig())

    def test_claude_code_harness_checks_the_configured_claude_bin(self):
        check_harness_ready(Mode.TEND, HarnessConfig(claude_bin=sys.executable))
        with self.assertRaises(DispatchError) as cm:
            check_harness_ready(Mode.TEND, HarnessConfig(claude_bin="/nonexistent/claude"))
        self.assertIn(dispatch.CLAUDE_BIN_ENV, str(cm.exception))


class TestClaudeBinInArgv(unittest.TestCase):
    def test_build_invocation_uses_the_configured_binary(self):
        argv = _build_invocation(Mode.REPORT, "p", [], claude_bin="/opt/claude/bin/claude")
        self.assertEqual(argv[0], "/opt/claude/bin/claude")
        self.assertEqual(_build_invocation(Mode.REPORT, "p", [])[0], "claude")


class TestMergeDenyRule(unittest.TestCase):
    """An operator's own allow rules are merged into a headless run's
    pre-approved set (module docstring, "Merge allow-list"), so a spec that
    has Bash but not the merge pattern also denies it outright."""

    def _denied(self, argv):
        return argv[argv.index("--disallowedTools") + 1] if "--disallowedTools" in argv else None

    def test_every_bash_mode_without_merge_denies_it(self):
        specs = dict(MODE_SPECS)
        specs[Mode.TEND] = tend_mode_spec(False)
        for mode, spec in specs.items():
            for lean in (False, True):
                with self.subTest(mode=mode, lean=lean):
                    argv = _build_invocation(mode, "p", [], mode_spec=spec, lean=lean, cwd=Path("/tmp"))
                    if "Bash" in spec.tools:
                        self.assertEqual(self._denied(argv), MERGE_ALLOWED_TOOL)
                    else:
                        self.assertIsNone(self._denied(argv))

    def test_merge_eligible_tend_is_not_denied(self):
        argv = _build_invocation(Mode.TEND, "p", [], mode_spec=tend_mode_spec(True))
        self.assertIsNone(self._denied(argv))
        self.assertIn(MERGE_ALLOWED_TOOL, argv[argv.index("--allowedTools") + 1])


class TestLeanProfile(unittest.TestCase):
    """The lean opening-request flags (module docstring, "Lean opening
    request"). They must never change tool scoping."""

    SCOPING = ("--tools", "--permission-mode", "--allowedTools", "--disallowedTools")

    def _settings(self, argv):
        return json.loads(argv[argv.index("--settings") + 1])

    def _scoping(self, argv):
        return {flag: argv[argv.index(flag) + 1] for flag in self.SCOPING if flag in argv}

    def test_off_by_default_in_the_builder_is_the_old_argv(self):
        argv = _build_invocation(Mode.REPORT, "p", [])
        for flag in ("--setting-sources", "--disable-slash-commands", "--settings"):
            self.assertNotIn(flag, argv)

    def test_scoping_is_identical_with_and_without_lean(self):
        specs = dict(MODE_SPECS)
        specs[Mode.TEND] = tend_mode_spec(False)
        for mode, spec in specs.items():
            with self.subTest(mode=mode):
                plain = _build_invocation(mode, "p", [Path("/a")], mode_spec=spec)
                lean = _build_invocation(mode, "p", [Path("/a")], mode_spec=spec, lean=True, cwd=Path("/x/y"))
                self.assertEqual(self._scoping(plain), self._scoping(lean))
                self.assertEqual(lean[lean.index("-p") + 1], "p")
                self.assertNotIn("bypassPermissions", lean)
                self.assertIn("--strict-mcp-config", lean)

    def test_every_mode_drops_user_settings(self):
        specs = dict(MODE_SPECS)
        specs[Mode.TEND] = tend_mode_spec(True)
        for mode, spec in specs.items():
            with self.subTest(mode=mode):
                argv = _build_invocation(mode, "p", [], mode_spec=spec, lean=True, cwd=Path("/tmp"))
                self.assertEqual(argv[argv.index("--setting-sources") + 1], "project,local")
                self.assertFalse(self._settings(argv)["autoMemoryEnabled"])

    def test_tend_argv_under_lean_has_no_user_setting_source(self):
        """User allow rules and hooks reach a run only through the `user`
        setting source; a lean tend must not load it, merge-eligible or not."""
        for eligible in (False, True):
            with self.subTest(eligible=eligible):
                argv = _build_invocation(
                    Mode.TEND, "p", [], mode_spec=tend_mode_spec(eligible), lean=True, cwd=Path("/tmp"),
                )
                self.assertEqual(argv.count("--setting-sources"), 1)
                sources = argv[argv.index("--setting-sources") + 1].split(",")
                self.assertNotIn("user", sources)

    def test_slash_commands_disabled_except_where_skill_is_a_tool(self):
        """--disable-slash-commands also removes the Skill tool, and with it
        the built-in code-review skill tend may call."""
        for mode in (Mode.REPORT, Mode.IMPLEMENT, Mode.FILE_ISSUE, Mode.CREATE_DEV_LOOP):
            with self.subTest(mode=mode):
                argv = _build_invocation(mode, "p", [], lean=True, cwd=Path("/tmp"))
                self.assertIn("--disable-slash-commands", argv)
        tend = _build_invocation(Mode.TEND, "p", [], mode_spec=tend_mode_spec(False), lean=True, cwd=Path("/tmp"))
        self.assertNotIn("--disable-slash-commands", tend)
        self.assertIn("Skill(code-review)", tend[tend.index("--allowedTools") + 1])

    def test_mode_spec_has_no_user_commands_flag(self):
        self.assertFalse(hasattr(tend_mode_spec(False), "user_commands"))

    def test_prompt_on_stdin_leaves_it_out_of_argv(self):
        argv = _build_invocation(Mode.TEND, "p", [], mode_spec=tend_mode_spec(False), lean=True,
                                 cwd=Path("/tmp"), prompt_on_stdin=True)
        self.assertEqual(argv[1:3], ["-p", "--output-format"])
        self.assertNotIn("p", argv)

    def test_memory_off_and_only_outside_claude_mds_excluded(self):
        argv = _build_invocation(Mode.REPORT, "p", [], lean=True, cwd=Path("/home/op/.cache/repos/o__r"))
        settings = self._settings(argv)
        self.assertIs(settings["autoMemoryEnabled"], False)
        self.assertEqual(settings["skillListingMaxDescChars"], 1)
        excluded = settings["claudeMdExcludes"]
        self.assertIn("/home/op/.cache/repos/CLAUDE.md", excluded)
        self.assertIn("/home/op/.claude/CLAUDE.md", excluded)
        self.assertIn("/CLAUDE.md", excluded)
        self.assertIn(str(Path.home() / ".claude" / "CLAUDE.md"), excluded)
        # The clone's own instructions still load.
        self.assertFalse([p for p in excluded if p.startswith("/home/op/.cache/repos/o__r/")])

    def test_settings_value_is_one_json_argument(self):
        argv = _build_invocation(Mode.REPORT, "p", [], lean=True, cwd=Path("/a b/c"))
        self.assertIn("/a b/CLAUDE.md", self._settings(argv)["claudeMdExcludes"])

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_run_claude_passes_lean_and_cwd_through(self, mock_run, _which):
        mock_run.return_value = _fake_completed({"result": "ok", "is_error": False})
        run_claude(Mode.REPORT, "p", Path("/x/clone"), lean=True)
        argv = mock_run.call_args.args[0]
        self.assertIn("--setting-sources", argv)
        self.assertIn("/x/CLAUDE.md", self._settings(argv)["claudeMdExcludes"])


class TestLeanCommandInlining(unittest.TestCase):
    """Under lean, tend and create-dev-loop get their `/<command>` inlined
    and sent on stdin (dev_loop.inline_command)."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.commands = root / "commands"
        self.commands.mkdir()
        self.clone = root / "clone"
        self.clone.mkdir()
        for name, value in (("COMMANDS_DIR", self.commands), ("SKILLS_DIR", root / "skills")):
            patcher = patch.object(dev_loop, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.commands / "foo-dev-loop.md").write_text(
            "---\ndescription: foo-dev-loop\ndisable-model-invocation: true\n---\n# foo-dev-loop\n\nPhase 1.\n"
        )
        self.prompt = "PREAMBLE\n---\n\n/foo-dev-loop\n\nAdditional instructions.\n"

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_lean_tend_inlines_and_sends_on_stdin(self, mock_run, _which):
        mock_run.return_value = _fake_completed({"result": "ok", "is_error": False})
        run_claude(Mode.TEND, self.prompt, self.clone, mode_spec=tend_mode_spec(False), lean=True)
        argv = mock_run.call_args.args[0]
        sent = mock_run.call_args.kwargs["input"]
        self.assertEqual(argv[1:3], ["-p", "--output-format"])
        self.assertNotIn(self.prompt, argv)
        self.assertIn("# foo-dev-loop\n\nPhase 1.", sent)
        self.assertNotIn("disable-model-invocation", sent)
        self.assertNotIn("\n/foo-dev-loop\n", sent)
        self.assertTrue(sent.startswith("PREAMBLE\n"))
        self.assertTrue(sent.endswith("Additional instructions.\n"))
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project,local")

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_lean_off_is_the_old_invocation(self, mock_run, _which):
        mock_run.return_value = _fake_completed({"result": "ok", "is_error": False})
        run_claude(Mode.TEND, self.prompt, self.clone, mode_spec=tend_mode_spec(False), lean=False)
        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[1:3], ["-p", self.prompt])
        self.assertIsNone(mock_run.call_args.kwargs["input"])
        self.assertNotIn("--setting-sources", argv)

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_align_prompts_are_never_inlined(self, mock_run, _which):
        mock_run.return_value = _fake_completed({"result": "ok", "is_error": False})
        run_claude(Mode.REPORT, self.prompt, self.clone, lean=True)
        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[1:3], ["-p", self.prompt])
        self.assertIsNone(mock_run.call_args.kwargs["input"])

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_missing_command_is_a_clear_dispatch_error(self, mock_run, _which):
        prompt = self.prompt.replace("/foo-dev-loop", "/bar-dev-loop")
        with self.assertRaises(DispatchError) as cm:
            run_claude(Mode.TEND, prompt, self.clone, mode_spec=tend_mode_spec(False), lean=True)
        message = str(cm.exception)
        self.assertIn("/bar-dev-loop not found", message)
        self.assertIn(str(self.commands / "bar-dev-loop.md"), message)
        self.assertIn(f"{dispatch.LEAN_ENV}=0", message)
        mock_run.assert_not_called()

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_create_dev_loop_is_inlined_too(self, mock_run, _which):
        mock_run.return_value = _fake_completed({"result": "ok", "is_error": False})
        (self.commands / "create-dev-loop.md").write_text("# create-dev-loop\n\nStep 1.\n")
        run_claude(Mode.CREATE_DEV_LOOP, "PRE\n\n/create-dev-loop\n\nMore.\n", self.clone, lean=True)
        self.assertIn("# create-dev-loop\n\nStep 1.", mock_run.call_args.kwargs["input"])
        self.assertIn("--disable-slash-commands", mock_run.call_args.args[0])


class TestUsageTokens(unittest.TestCase):
    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_usage_is_recorded_from_the_json_result(self, mock_run, _which):
        mock_run.return_value = _fake_completed({
            "result": "ok", "is_error": False,
            "usage": {"input_tokens": 12, "output_tokens": 340, "cache_read_input_tokens": 90000,
                      "cache_creation_input_tokens": 7000},
        })
        r = run_claude(Mode.REPORT, "p", Path("/tmp"))
        self.assertEqual((r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_write_tokens),
                         (12, 340, 90000, 7000))

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_missing_or_malformed_usage_is_none_not_an_error(self, mock_run, _which):
        for usage in (None, "lots", {"input_tokens": "12", "output_tokens": -1, "cache_read_input_tokens": True}):
            with self.subTest(usage=usage):
                body = {"result": "ok", "is_error": False}
                if usage is not None:
                    body["usage"] = usage
                mock_run.return_value = _fake_completed(body)
                r = run_claude(Mode.REPORT, "p", Path("/tmp"))
                self.assertTrue(r.ok)
                self.assertEqual((r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_write_tokens),
                                 (None, None, None, None))

    @patch("gardener.dispatch.shutil.which", return_value="/usr/bin/claude")
    @patch("gardener.dispatch._run_in_process_group")
    def test_no_json_means_no_usage(self, mock_run, _which):
        mock_run.return_value = subprocess.CompletedProcess(["claude"], 1, "not json", "boom")
        self.assertIsNone(run_claude(Mode.REPORT, "p", Path("/tmp")).input_tokens)


class TestLeanSetting(unittest.TestCase):
    def test_lean_defaults_on(self):
        self.assertTrue(load_harness_config(env={}, config_path=_NO_SETTINGS_FILE).lean)
        self.assertTrue(HarnessConfig().lean)

    def test_lean_can_be_turned_off(self):
        for raw in ("0", "false", "off", "no"):
            with self.subTest(raw=raw):
                config = load_harness_config(env={dispatch.LEAN_ENV: raw}, config_path=_NO_SETTINGS_FILE)
                self.assertFalse(config.lean)

    def test_unknown_value_is_an_error(self):
        with self.assertRaises(DispatchError):
            load_harness_config(env={dispatch.LEAN_ENV: "sometimes"}, config_path=_NO_SETTINGS_FILE)

    def test_unknown_value_error_names_every_accepted_spelling(self):
        with self.assertRaises(DispatchError) as cm:
            load_harness_config(env={dispatch.LEAN_ENV: "sometimes"}, config_path=_NO_SETTINGS_FILE)
        message = str(cm.exception)
        self.assertIn(dispatch.LEAN_ENV, message)
        self.assertIn("'sometimes'", message)
        on_text, _, off_text = message.partition(" or off ")
        for text, accepted in ((on_text, dispatch._TRUE), (off_text, dispatch._FALSE - {""})):
            listed = text[text.rindex("(") + 1:text.rindex(")")].split("/")
            self.assertEqual(sorted(listed), sorted(accepted))

    @patch("gardener.dispatch.run_claude")
    def test_run_agent_passes_the_setting(self, mock_run_claude):
        run_agent(Mode.REPORT, "p", Path("/tmp"), harness_config=HarnessConfig(lean=False))
        self.assertIs(mock_run_claude.call_args.kwargs["lean"], False)


class TestHarnessSettingValuesDocumented(unittest.TestCase):
    """docs/HARNESSES.md's settings table names every spelling the on/off
    settings accept. GARDENER_HARNESS_ALLOW_UNSCOPED's blanket values opt
    `tend` (and so a `merge_allowed` spec) into the command harness, so an
    accepted spelling the table leaves out is consent the operator was
    never told they were giving."""

    def _row(self, env_name):
        text = (Path(__file__).resolve().parent.parent / "docs" / "HARNESSES.md").read_text()
        rows = [line for line in text.splitlines() if line.startswith(f"| `{env_name}` |")]
        self.assertEqual(len(rows), 1, f"expected one settings-table row for {env_name}")
        return rows[0]

    def _sides(self, env_name, divider, on_first):
        """Split a row at `divider` into the text naming its on spellings
        and the text naming its off spellings, so a value documented on
        the wrong side fails rather than merely being present."""
        before, sep, after = self._row(env_name).partition(divider)
        self.assertTrue(sep, f"{divider!r} not found in the {env_name} row")
        return (before, after) if on_first else (after, before)

    def test_each_spelling_is_on_the_side_it_means(self):
        on_values = sorted(dispatch._TRUE)
        off_values = sorted(v for v in dispatch._FALSE if v)
        cases = (
            (dispatch.ALLOW_UNSCOPED_ENV, "for every mode", True),
            (dispatch.LEAN_ENV, "builds the argv", False),
        )
        for env_name, divider, on_first in cases:
            on_text, off_text = self._sides(env_name, divider, on_first)
            for value in on_values:
                with self.subTest(setting=env_name, on=value):
                    self.assertIn(f"`{value}`", on_text)
                    self.assertNotIn(f"`{value}`", off_text)
            for value in off_values:
                with self.subTest(setting=env_name, off=value):
                    self.assertIn(f"`{value}`", off_text)
                    self.assertNotIn(f"`{value}`", on_text)


class TestCommandHarnessUsage(unittest.TestCase):
    def test_optional_usage_is_read_from_the_contract_json(self):
        body = json.dumps({"result": "ok", "usage": {"input_tokens": 5, "output_tokens": 6}})
        done = subprocess.CompletedProcess(["agent"], 0, body, "")
        config = HarnessConfig(Harness.COMMAND, (sys.executable,))
        r = dispatch.run_command_harness(
            Mode.REPORT, "p", Path("/tmp"), config, run_fn=lambda *a, **k: done,
        )
        self.assertEqual((r.input_tokens, r.output_tokens, r.cache_read_tokens), (5, 6, None))
