"""Slug derivation and prompt-building are pure functions — no subprocess,
no filesystem beyond what a real skill install would leave on disk (which
`has_dev_loop_skill` reads, tested here against a tmp dir so it never
depends on this machine's actual ~/local-skills)."""
import unittest
from pathlib import Path
from unittest.mock import patch

from gardener import dev_loop
from gardener.dispatch import MODE_SPECS, Mode


class TestSlugify(unittest.TestCase):
    def test_simple_name(self):
        self.assertEqual(dev_loop.slugify_repo_name("example-org/a-private-repo"), "a-private-repo")

    def test_lowercases_and_hyphenates(self):
        self.assertEqual(
            dev_loop.slugify_repo_name("example-org/Calculator-GUI-Using-SDL"),
            "calculator-gui-using-sdl",
        )

    def test_collapses_non_alnum_runs(self):
        self.assertEqual(dev_loop.slugify_repo_name("owner/My_Repo.Name"), "my-repo-name")

    def test_strips_leading_trailing_separators(self):
        self.assertEqual(dev_loop.slugify_repo_name("owner/-weird-.name-"), "weird-name")

    def test_empty_name_raises(self):
        with self.assertRaises(ValueError):
            dev_loop.slugify_repo_name("owner/---")

    def test_skill_slug_appends_dev_loop_suffix(self):
        self.assertEqual(dev_loop.skill_slug("example-org/a-private-repo"), "a-private-repo-dev-loop")


class TestHasDevLoopSkill(unittest.TestCase):
    def test_missing_command_path_is_false(self):
        with patch.object(dev_loop, "COMMANDS_DIR", Path("/nonexistent/path/for/testing")), \
                patch.object(dev_loop, "SKILLS_DIR", Path("/nonexistent/path/for/testing")):
            self.assertFalse(dev_loop.has_dev_loop_skill("some-dev-loop"))

    def test_existing_file_is_true(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            commands_dir = Path(td) / "commands"
            commands_dir.mkdir()
            (commands_dir / "foo-dev-loop.md").write_text("# foo-dev-loop\n")
            with patch.object(dev_loop, "COMMANDS_DIR", commands_dir):
                self.assertTrue(dev_loop.has_dev_loop_skill("foo-dev-loop"))

    def test_broken_symlink_is_false(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            commands_dir = Path(td) / "commands"
            commands_dir.mkdir()
            (commands_dir / "foo-dev-loop.md").symlink_to(Path(td) / "does-not-exist.md")
            with patch.object(dev_loop, "COMMANDS_DIR", commands_dir):
                self.assertFalse(dev_loop.has_dev_loop_skill("foo-dev-loop"))


class TestHasDevLoopSkillAsSkill(unittest.TestCase):
    def test_user_skill_counts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            skills = Path(td) / "skills"
            (skills / "foo-dev-loop").mkdir(parents=True)
            (skills / "foo-dev-loop" / "SKILL.md").write_text("# foo\n")
            with patch.object(dev_loop, "COMMANDS_DIR", Path(td) / "none"), \
                    patch.object(dev_loop, "SKILLS_DIR", skills):
                self.assertTrue(dev_loop.has_dev_loop_skill("foo-dev-loop"))


class _CommandDirs(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.commands = self.root / "commands"
        self.skills = self.root / "skills"
        self.clone = self.root / "clone"
        for d in (self.commands, self.skills, self.clone):
            d.mkdir()
        for name, value in (("COMMANDS_DIR", self.commands), ("SKILLS_DIR", self.skills)):
            patcher = patch.object(dev_loop, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class TestFindCommand(_CommandDirs):
    def test_precedence_user_skill_then_user_command_then_project(self):
        project_cmd = self.write(self.clone / ".claude" / "commands" / "x.md", "project command")
        self.assertEqual(dev_loop.find_command("x", self.clone), project_cmd)
        project_skill = self.write(self.clone / ".claude" / "skills" / "x" / "SKILL.md", "project skill")
        self.assertEqual(dev_loop.find_command("x", self.clone), project_skill)
        user_cmd = self.write(self.commands / "x.md", "user command")
        self.assertEqual(dev_loop.find_command("x", self.clone), user_cmd)
        user_skill = self.write(self.skills / "x" / "SKILL.md", "user skill")
        self.assertEqual(dev_loop.find_command("x", self.clone), user_skill)

    def test_project_dirs_only_with_cwd(self):
        self.write(self.clone / ".claude" / "commands" / "x.md", "project command")
        self.assertIsNone(dev_loop.find_command("x"))

    def test_broken_symlink_is_not_found(self):
        (self.commands / "x.md").symlink_to(self.root / "missing.md")
        self.assertIsNone(dev_loop.find_command("x"))


class TestRenderCommand(unittest.TestCase):
    def test_strips_frontmatter_of_an_overlay_file(self):
        text = ("---\ndescription: foo-dev-loop\ndisable-model-invocation: true\n---\n"
                "# foo-dev-loop\n\nBody --- with a rule\n\n---\n\nMore.\n")
        self.assertEqual(dev_loop.render_command(text), "# foo-dev-loop\n\nBody --- with a rule\n\n---\n\nMore.")

    def test_crlf_and_bom_frontmatter(self):
        text = "\ufeff---\r\nname: x\r\n---\r\n\r\n# x\r\n"
        self.assertEqual(dev_loop.render_command(text), "# x")

    def test_no_frontmatter_is_unchanged(self):
        self.assertEqual(dev_loop.render_command("# x\n\n---\nnot frontmatter\n"), "# x\n\n---\nnot frontmatter")

    def test_unclosed_frontmatter_is_left_alone(self):
        self.assertEqual(dev_loop.render_command("---\nname: x\n# body\n"), "---\nname: x\n# body")

    def test_arguments_substituted(self):
        text = "Run on $ARGUMENTS.\nFirst: $ARGUMENTS[0], second: $ARGUMENTS[1], third: $ARGUMENTS[2].\n"
        self.assertEqual(
            dev_loop.render_command(text, 'one "two words"'),
            'Run on one "two words".\nFirst: one, second: two words, third: .',
        )

    def test_no_arguments_empties_the_placeholder(self):
        self.assertEqual(dev_loop.render_command("Args: [$ARGUMENTS]\n"), "Args: []")

    def test_arguments_appended_when_unused(self):
        self.assertEqual(dev_loop.render_command("# x\n", "fast"), "# x\n\nARGUMENTS: fast")

    def test_skill_dir_substituted_only_for_skills(self):
        text = "See ${CLAUDE_SKILL_DIR}/ref.md\n"
        self.assertEqual(dev_loop.render_command(text, skill_dir=Path("/s/x")), "See /s/x/ref.md")
        self.assertEqual(dev_loop.render_command(text), "See ${CLAUDE_SKILL_DIR}/ref.md")

    def test_shell_injection_is_left_as_text(self):
        text = "Status: !`git status`\n"
        self.assertEqual(dev_loop.render_command(text), "Status: !`git status`")


class TestInlineCommand(_CommandDirs):
    def test_replaces_the_command_line_only(self):
        self.write(self.commands / "foo-dev-loop.md",
                   "---\ndescription: d\ndisable-model-invocation: true\n---\n# foo\nUse $ARGUMENTS.\n")
        prompt = "PREAMBLE mentions /foo-dev-loop inline\n---\n\n/foo-dev-loop\n\nAfter.\n"
        out = dev_loop.inline_command(prompt, self.clone)
        before, _, after = out.partition("=== /foo-dev-loop:")
        self.assertEqual(before, "PREAMBLE mentions /foo-dev-loop inline\n---\n\n")
        self.assertIn("# foo\nUse .", after)
        self.assertNotIn("disable-model-invocation", out)
        self.assertTrue(out.endswith("=== end of /foo-dev-loop ===\n\nAfter.\n"))

    def test_arguments_on_the_command_line(self):
        self.write(self.commands / "x.md", "Target: $ARGUMENTS\n")
        self.assertIn("Target: owner/repo", dev_loop.inline_command("/x owner/repo\n", self.clone))

    def test_path_lines_are_not_commands(self):
        with self.assertRaises(dev_loop.CommandNotFoundError) as cm:
            dev_loop.inline_command("see /usr/bin/env\n/usr/local/bin\n", self.clone)
        self.assertIn("names no /<command>", str(cm.exception))

    def test_missing_command_names_every_location(self):
        with self.assertRaises(dev_loop.CommandNotFoundError) as cm:
            dev_loop.inline_command("/nope\n", self.clone)
        message = str(cm.exception)
        for path in dev_loop.command_candidates("nope", self.clone):
            self.assertIn(str(path), message)

    def test_skill_inlined_with_its_dir(self):
        self.write(self.skills / "x" / "SKILL.md", "---\nname: x\n---\nRead ${CLAUDE_SKILL_DIR}/a.md\n")
        self.assertIn(f"Read {self.skills / 'x'}/a.md", dev_loop.inline_command("/x\n", self.clone))

    def test_real_prompt_builders_produce_an_inlinable_line(self):
        self.write(self.commands / "foo-dev-loop.md", "# foo body\n")
        self.write(self.commands / "create-dev-loop.md", "# create body\n")
        tend = dev_loop.build_tend_prompt("o/foo", "foo-dev-loop", self.clone, "main", False)
        create = dev_loop.build_create_dev_loop_prompt("o/foo", "foo-dev-loop", self.clone)
        self.assertIn("# foo body", dev_loop.inline_command(tend, self.clone))
        self.assertIn("# create body", dev_loop.inline_command(create, self.clone))
        self.assertTrue(dev_loop.inline_command(tend, self.clone).startswith(dev_loop.HEADLESS_SAFETY_PREAMBLE))
        # The lean profile keeps the whole preamble, the build-cache note
        # (issue #100) included, in both modes.
        self.assertIn("~/.m2", dev_loop.inline_command(tend, self.clone))
        self.assertIn("~/.m2", dev_loop.inline_command(create, self.clone))


class TestStep6Unreachable(unittest.TestCase):
    """See issue #12: create-dev-loop's Step 6 (`gh repo create`) was
    structurally denied by MODE_SPECS[Mode.CREATE_DEV_LOOP] until
    2026-07-19, when `Bash(gh repo create *)` (plus `gh api user`/`gh label
    create`) was deliberately granted — see dispatch.py's MODE_SPECS
    comment. `step6_unreachable()` itself still checks this live rather
    than assuming, so it correctly flips back to True if that grant is ever
    withdrawn — this class covers both directions."""

    def test_false_against_the_real_mode_spec(self):
        self.assertFalse(dev_loop.step6_unreachable())

    def test_true_if_gh_repo_create_is_withdrawn(self):
        from gardener.dispatch import MODE_SPECS, Mode, ModeSpec

        real_spec = MODE_SPECS[Mode.CREATE_DEV_LOOP]
        narrowed_spec = ModeSpec(
            tools=real_spec.tools,
            permission_mode=real_spec.permission_mode,
            allowed_tools=tuple(
                p for p in real_spec.allowed_tools if not p.startswith("Bash(gh repo create")
            ),
        )
        with patch.dict(MODE_SPECS, {Mode.CREATE_DEV_LOOP: narrowed_spec}):
            self.assertTrue(dev_loop.step6_unreachable())


class TestPromptBuilding(unittest.TestCase):
    def test_create_prompt_specifies_exact_slug_and_forbids_target_repo_writes(self):
        prompt = dev_loop.build_create_dev_loop_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/target")
        )
        self.assertIn("name-dev-loop", prompt)
        self.assertIn("/create-dev-loop", prompt)
        self.assertIn("target repo checkout", prompt)
        self.assertIn("nowhere else", prompt)
        self.assertIn("GARDENER_SUMMARY", prompt)

    def test_create_prompt_does_not_prescribe_a_command_its_mode_lacks(self):
        # The review-posting instruction names `gh pr comment`, which
        # tend_mode_spec() grants and MODE_SPECS[Mode.CREATE_DEV_LOOP] does
        # not. It therefore belongs in build_tend_prompt's per-dispatch
        # block, never in the preamble both prompts share — telling a
        # create-dev-loop run to reach for a denied command is the exact
        # wasted-turns failure that instruction exists to prevent.
        prompt = dev_loop.build_create_dev_loop_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/target")
        )
        granted = MODE_SPECS[Mode.CREATE_DEV_LOOP].allowed_tools
        self.assertNotIn("Bash(gh pr comment *)", granted)
        self.assertNotIn("gh pr comment", prompt)

    def test_create_prompt_tells_dispatched_session_to_perform_step_6(self):
        prompt = dev_loop.build_create_dev_loop_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/target")
        )
        self.assertIn("Step 6", prompt)
        self.assertIn("gh repo create", prompt)
        self.assertIn("gh label create", prompt)
        self.assertIn("Perform", prompt)
        self.assertIn("do not attempt `gh repo delete`", prompt)

    def test_tend_prompt_includes_headless_safety_preamble(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertIn("AskUserQuestion", prompt)
        self.assertIn("DECISION NEEDED", prompt)
        self.assertIn("/name-dev-loop", prompt)

    def test_preamble_says_build_caches_are_reachable_only_through_the_build_tool(self):
        # Issue #100: a Java tend spent turns on `Read` calls under ~/.m2
        # that `--add-dir` scoping denies. The preamble says so up front,
        # without widening scope and without naming a build command, which
        # only tend's allow-list grants (the preamble is shared with
        # create-dev-loop).
        text = " ".join(dev_loop.HEADLESS_SAFETY_PREAMBLE.split())
        self.assertIn("`~/.m2`, `~/.gradle`", text)
        self.assertIn("can be read only through the build tool itself", text)
        self.assertIn("so do not spend turns discovering that", text)
        for command in ("mvn", "gradlew"):
            self.assertNotIn(command, dev_loop.HEADLESS_SAFETY_PREAMBLE)
            self.assertFalse(any(command in t for t in MODE_SPECS[Mode.CREATE_DEV_LOOP].allowed_tools))

    def test_tend_prompt_forbids_merge_when_not_eligible(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertIn("has NOT been authorized to merge", prompt)
        self.assertNotIn("HAS been explicitly pre-authorized to merge", prompt)

    def test_tend_prompt_authorizes_merge_when_eligible(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", True)
        self.assertIn("HAS been explicitly pre-authorized to merge", prompt)
        self.assertNotIn("has NOT been authorized to merge", prompt)

    def test_tend_prompt_names_gh_pr_comment_as_the_review_posting_path(self):
        # See issue #40: dev-loop skills all document the review step as
        # `gh api .../reviews` / `gh pr review`, neither of which tend's
        # allow-list grants. The preamble must name the one command that
        # does work, so a run doesn't burn turns on two denials first.
        prompt = dev_loop.build_tend_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/t"), "main", False
        )
        self.assertIn("gh pr comment", prompt)
        self.assertIn("gh pr review", prompt)
        self.assertIn("path:line", prompt)

    def test_tend_prompt_does_not_call_a_missing_review_object_a_blocked_decision(self):
        # A degraded review is an accepted trade, not a DECISION NEEDED —
        # otherwise every tend run would end asking a human about it.
        prompt = dev_loop.build_tend_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/t"), "main", False
        )
        # Collapse whitespace first: the phrase is line-wrapped in the
        # source, so a raw substring check can only match a fragment on one
        # side of the wrap — and the fragment that fits ("missing Review
        # object as a blocked decision") is polarity-blind, passing just as
        # happily if the "do not treat the" were ever dropped and the
        # instruction inverted. Normalizing lets one assertion cover the
        # negation and survive a future re-wrap of the same sentence.
        self.assertIn(
            "do not treat the missing Review object as a blocked decision",
            " ".join(prompt.split()),
        )

    def test_tend_prompt_overrides_hardcoded_working_directory(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertIn("ignore that line", prompt)

    def test_tend_prompt_forbids_looping_back_to_phase_1(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertIn("exactly ONE pass", prompt)

    def test_tend_prompt_always_instructs_marking_new_prs(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertIn(dev_loop.ORPHAN_MARKER, prompt)
        self.assertIn("NEW pull request", prompt)

    def test_tend_prompt_requires_passive_voice_and_gardener_attribution(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertIn(dev_loop.ATTRIBUTION_REQUIREMENT, prompt)
        self.assertIn("Passive voice", prompt)
        self.assertIn(dev_loop.GARDENER_REPO_URL, prompt)

    def test_tend_prompt_without_orphan_has_no_continuation_instructions(self):
        prompt = dev_loop.build_tend_prompt("owner/name", "name-dev-loop", Path("/tmp/t"), "main", False)
        self.assertNotIn("gardener found an existing OPEN pull request", prompt)

    def test_tend_prompt_with_orphan_instructs_continuation_not_a_fresh_start(self):
        orphan = dev_loop.OrphanedPR(number=238, head_branch="feature/plugin-icons-and-versions")
        prompt = dev_loop.build_tend_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/t"), "main", False, orphaned_pr=orphan
        )
        self.assertIn("gardener found an existing OPEN pull request", prompt)
        self.assertIn("#238", prompt)
        self.assertIn("do not start a second, duplicate branch/PR", prompt)

    def test_tend_prompt_orphan_checkout_uses_explicit_remote_tracking_ref(self):
        """A depth-1 cache clone is single-branch, so a by-name fetch writes
        only FETCH_HEAD and a by-name checkout then fails (#222). The prompt
        must fetch into an explicit ref, guard the -B reset against unpushed
        local commits, and never suggest the by-name or FETCH_HEAD forms."""
        branch = "feature/plugin-icons-and-versions"
        orphan = dev_loop.OrphanedPR(number=238, head_branch=branch)
        prompt = dev_loop.build_tend_prompt(
            "owner/name", "name-dev-loop", Path("/tmp/t"), "main", False, orphaned_pr=orphan
        )
        ref = f"refs/remotes/origin/{branch}"
        self.assertIn(f"`git fetch origin {branch}:{ref}`", prompt)
        self.assertIn(f"`git log --oneline {ref}..{branch}`", prompt)
        self.assertIn(f"`git checkout -B {branch} {ref}`", prompt)
        self.assertIn(f"`git rebase {ref}`", prompt)
        self.assertIn(f"`git push -u origin {branch}`", prompt)
        self.assertNotIn(f"git fetch origin {branch} &&", prompt)
        self.assertNotIn(f"-B {branch} FETCH_HEAD", prompt)
        self.assertLess(
            prompt.index(f"git log --oneline {ref}"),
            prompt.index(f"git checkout -B {branch}"),
        )


if __name__ == "__main__":
    unittest.main()
