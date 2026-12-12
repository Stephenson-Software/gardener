"""Real sqlite3 against a tmp db file — no mocking the thing this module
exists to wrap."""
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
import tempfile
from unittest.mock import patch

from gardener import garden, merge_allowlist, notify, overnight, repo_lock, run_log, sessions, state


class TestState(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_record_and_list_round_trip(self):
        run = state.Run(
            repo="dmccoystephenson/create-dev-loop",
            mode="report",
            outcome="report",
            timestamp=state.now_iso(),
            gap_summary="3 gaps found across 2 sections",
            exit_code=0,
            duration_ms=1234,
            cost_usd=0.05,
            claude_session_id="abc-123",
        )
        run_id = state.record_run(run, db_path=self.db_path)
        self.assertIsInstance(run_id, int)

        rows = state.list_runs(db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        got = rows[0]
        self.assertEqual(got.repo, run.repo)
        self.assertEqual(got.mode, "report")
        self.assertEqual(got.gap_summary, run.gap_summary)
        self.assertEqual(got.exit_code, 0)
        self.assertEqual(got.claude_session_id, "abc-123")

    def test_list_runs_empty_db_path_returns_empty(self):
        missing = Path(self._tmpdir.name) / "does-not-exist.sqlite3"
        self.assertEqual(state.list_runs(db_path=missing), [])

    def test_list_runs_orders_most_recent_first(self):
        for i in range(3):
            state.record_run(
                state.Run(
                    repo="a/b",
                    mode="report",
                    outcome="report",
                    timestamp=f"2026-01-0{i+1}T00:00:00+00:00",
                    gap_summary=f"run {i}",
                ),
                db_path=self.db_path,
            )
        rows = state.list_runs(db_path=self.db_path)
        self.assertEqual([r.gap_summary for r in rows], ["run 2", "run 1", "run 0"])

    def test_list_runs_filters_by_repo(self):
        state.record_run(
            state.Run(repo="a/one", mode="report", outcome="report", timestamp=state.now_iso()),
            db_path=self.db_path,
        )
        state.record_run(
            state.Run(repo="a/two", mode="report", outcome="report", timestamp=state.now_iso()),
            db_path=self.db_path,
        )
        rows = state.list_runs(db_path=self.db_path, repo="a/one")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].repo, "a/one")

    def test_list_runs_respects_limit(self):
        for i in range(5):
            state.record_run(
                state.Run(repo="a/b", mode="report", outcome="report", timestamp=state.now_iso()),
                db_path=self.db_path,
            )
        rows = state.list_runs(db_path=self.db_path, limit=2)
        self.assertEqual(len(rows), 2)


class TestLatestSuccessAt(unittest.TestCase):
    """What `cli.find_orphaned_pr` compares a marked PR's creation time
    against (issue #164) — so only a *successful* run of the named mode on
    the named repo may count."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def _record(self, repo, mode, outcome, timestamp):
        state.record_run(
            state.Run(repo=repo, mode=mode, outcome=outcome, timestamp=timestamp),
            db_path=self.db_path,
        )

    def test_missing_db_returns_none(self):
        self.assertIsNone(state.latest_success_at("a/b", "tend", db_path=self.db_path))

    def test_newest_successful_run_of_that_repo_and_mode(self):
        self._record("a/b", "tend", "tend", "2026-09-01T00:00:00+00:00")
        self._record("a/b", "tend", "tend", "2026-09-03T00:00:00+00:00")
        # Inserted last, so newest by id: the answer must come from the
        # timestamps, not insertion order.
        self._record("a/b", "tend", "tend", "2026-09-02T00:00:00+00:00")
        got = state.latest_success_at("a/b", "tend", db_path=self.db_path)
        self.assertEqual(got.isoformat(), "2026-09-03T00:00:00+00:00")

    def test_errors_other_repos_other_modes_and_bad_timestamps_are_ignored(self):
        self._record("a/b", "tend", "tend", "2026-09-01T00:00:00+00:00")
        self._record("a/b", "tend", "error", "2026-09-05T00:00:00+00:00")
        self._record("a/other", "tend", "tend", "2026-09-05T00:00:00+00:00")
        self._record("a/b", "create-dev-loop", "created", "2026-09-05T00:00:00+00:00")
        self._record("a/b", "tend", "tend", "not a timestamp")
        got = state.latest_success_at("a/b", "tend", db_path=self.db_path)
        self.assertEqual(got.isoformat(), "2026-09-01T00:00:00+00:00")

    def test_no_successful_run_returns_none(self):
        self._record("a/b", "tend", "error", "2026-09-05T00:00:00+00:00")
        self.assertIsNone(state.latest_success_at("a/b", "tend", db_path=self.db_path))


class TestRepoStats(unittest.TestCase):
    """`repo_stats` is what the dashboard's garden plot draws a plant from,
    so it aggregates the *whole* history, not a recent-N window."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def _record(self, repo, outcome, timestamp, cost=None, duration=None, mode="tend"):
        state.record_run(
            state.Run(
                repo=repo, mode=mode, outcome=outcome, timestamp=timestamp,
                cost_usd=cost, duration_ms=duration,
            ),
            db_path=self.db_path,
        )

    def test_missing_db_returns_empty_mapping(self):
        self.assertEqual(state.repo_stats(db_path=self.db_path), {})

    def test_aggregates_per_repo_across_the_whole_history(self):
        self._record("owner/a", "tend", "2026-07-01T00:00:00+00:00", cost=1.0, duration=1000)
        self._record("owner/a", "error", "2026-07-02T00:00:00+00:00", cost=0.5, duration=500)
        self._record("owner/a", "tend", "2026-07-03T00:00:00+00:00", cost=2.0, duration=2000)
        self._record("owner/b", "created", "2026-07-04T00:00:00+00:00", mode="create-dev-loop")

        stats = state.repo_stats(db_path=self.db_path)
        self.assertEqual(set(stats), {"owner/a", "owner/b"})
        a = stats["owner/a"]
        self.assertEqual((a.runs, a.successes, a.errors), (3, 2, 1))
        self.assertEqual(a.first_run, "2026-07-01T00:00:00+00:00")
        self.assertEqual(a.last_run, "2026-07-03T00:00:00+00:00")
        self.assertEqual(a.cost_usd, 3.5)
        self.assertEqual(a.duration_ms, 3500)
        # `created` is a success too — the create-dev-loop bootstrap
        # dispatch did its job, so it must not count as a wilting repo.
        self.assertEqual(stats["owner/b"].successes, 1)

    def test_last_success_ignores_a_later_error(self):
        # A repo tended successfully yesterday and erroring today is not
        # untended — the plot's droop is keyed on last_success, so an
        # error must not be allowed to masquerade as a fresh tend.
        self._record("owner/a", "tend", "2026-07-01T00:00:00+00:00")
        self._record("owner/a", "error", "2026-07-05T00:00:00+00:00")
        stats = state.repo_stats(db_path=self.db_path)["owner/a"]
        self.assertEqual(stats.last_success, "2026-07-01T00:00:00+00:00")
        self.assertEqual(stats.last_run, "2026-07-05T00:00:00+00:00")
        self.assertEqual(stats.last_outcome, "error")

    def test_never_successful_repo_has_no_last_success(self):
        self._record("owner/a", "error", "2026-07-01T00:00:00+00:00")
        stats = state.repo_stats(db_path=self.db_path)["owner/a"]
        self.assertIsNone(stats.last_success)
        self.assertEqual(stats.successes, 0)

    def test_errors_since_success_counts_only_errors_after_the_last_success(self):
        """The plot's leaf litter is drawn from this, on the same clock as
        health. An all-time count saturated on almost every repo, so an
        error from months ago drew the same as tonight's (issue #115)."""
        self._record("owner/a", "error", "2026-07-01T00:00:00+00:00")
        self._record("owner/a", "error", "2026-07-02T00:00:00+00:00")
        self._record("owner/a", "tend", "2026-07-03T00:00:00+00:00")
        self._record("owner/a", "error", "2026-07-04T00:00:00+00:00")
        self._record("owner/b", "error", "2026-07-01T00:00:00+00:00")
        self._record("owner/b", "tend", "2026-07-02T00:00:00+00:00")
        stats = state.repo_stats(db_path=self.db_path)
        self.assertEqual((stats["owner/a"].errors, stats["owner/a"].errors_since_success), (3, 1))
        self.assertEqual((stats["owner/b"].errors, stats["owner/b"].errors_since_success), (1, 0))

    def test_errors_since_success_is_every_error_when_never_successful(self):
        self._record("owner/a", "error", "2026-07-01T00:00:00+00:00")
        self._record("owner/a", "error", "2026-07-02T00:00:00+00:00")
        self.assertEqual(state.repo_stats(db_path=self.db_path)["owner/a"].errors_since_success, 2)

    def test_errors_since_success_is_scoped_per_repo(self):
        # A success on another repo must not reset this one's litter.
        self._record("owner/a", "error", "2026-07-02T00:00:00+00:00")
        self._record("owner/b", "tend", "2026-07-03T00:00:00+00:00")
        self.assertEqual(state.repo_stats(db_path=self.db_path)["owner/a"].errors_since_success, 1)

    def test_last_outcome_uses_insertion_order_not_the_timestamp(self):
        # Timestamps are second-resolution, so two repos dispatched
        # concurrently can tie; `id` is what actually orders them.
        self._record("owner/a", "tend", "2026-07-01T00:00:00+00:00")
        self._record("owner/a", "error", "2026-07-01T00:00:00+00:00")
        self.assertEqual(state.repo_stats(db_path=self.db_path)["owner/a"].last_outcome, "error")

    def test_last_outcome_is_the_newest_timestamp_even_when_pushed_late(self):
        # A combined store receives an offline device's runs late, so the
        # highest id is not the newest run. Interleaved with another repo
        # so the per-repo partition is exercised too.
        self._record("owner/a", "tend", "2026-07-03T00:00:00+00:00")
        self._record("owner/b", "error", "2026-07-02T00:00:00+00:00")
        self._record("owner/a", "error", "2026-07-01T00:00:00+00:00")
        self._record("owner/b", "tend", "2026-07-01T00:00:00+00:00")
        stats = state.repo_stats(db_path=self.db_path)
        self.assertEqual(stats["owner/a"].last_outcome, "tend")
        self.assertEqual(stats["owner/b"].last_outcome, "error")
        self.assertEqual(stats["owner/b"].errors_since_success, 1)

    def test_an_unreadable_timestamp_is_never_the_last_outcome(self):
        self._record("owner/a", "tend", "2026-07-01T00:00:00+00:00")
        self._record("owner/a", "error", "edited by hand")
        self.assertEqual(state.repo_stats(db_path=self.db_path)["owner/a"].last_outcome, "tend")

    def test_null_costs_sum_to_zero_rather_than_none(self):
        self._record("owner/a", "tend", "2026-07-01T00:00:00+00:00", cost=None)
        stats = state.repo_stats(db_path=self.db_path)["owner/a"]
        self.assertEqual(stats.cost_usd, 0.0)
        self.assertEqual(stats.duration_ms, 0)

    def test_every_known_outcome_counts_as_a_success_or_an_error(self):
        """No outcome may fall through the gap between `SUCCESS_OUTCOMES`
        and `ERROR_OUTCOME`. One that does is counted as neither, which is
        invisible rather than conservative: the dashboard's garden view
        reads `successes`/`last_success` straight off this, so a repo whose
        runs all succeeded gets drawn as a struggling plant with zero
        tends. `implement`, `file-issue`, and `created_incomplete` all did
        exactly that until issue #67."""
        for i, outcome in enumerate(sorted(state.KNOWN_OUTCOMES)):
            self._record("owner/a", outcome, f"2026-07-{i + 1:02d}T00:00:00+00:00")
        stats = state.repo_stats(db_path=self.db_path)["owner/a"]
        self.assertEqual(stats.runs, len(state.KNOWN_OUTCOMES))
        self.assertEqual(
            stats.successes + stats.errors,
            stats.runs,
            "an outcome in KNOWN_OUTCOMES is classified as neither a success nor an "
            "error — add it to SUCCESS_OUTCOMES or make it ERROR_OUTCOME",
        )
        self.assertEqual(stats.successes, len(state.SUCCESS_OUTCOMES))
        self.assertEqual(stats.errors, 1)

    def test_a_successful_align_implement_run_is_a_success(self):
        """`cmd_align` records `mode.value` verbatim on success, so an
        `--implement`/`--file-issue` run's outcome is the mode name — not
        `tend`. Regression guard for issue #67."""
        self._record("owner/a", "implement", "2026-07-01T00:00:00+00:00", mode="implement")
        self._record("owner/a", "file-issue", "2026-07-02T00:00:00+00:00", mode="file-issue")
        stats = state.repo_stats(db_path=self.db_path)["owner/a"]
        self.assertEqual((stats.runs, stats.successes, stats.errors), (2, 2, 0))
        self.assertEqual(stats.last_success, "2026-07-02T00:00:00+00:00")

    def test_a_step6_incomplete_bootstrap_is_still_a_success(self):
        """`created_incomplete` means the `<slug>-dev-loop` skill was
        created and usable — `_run_tend_dispatch` proceeds straight to the
        real tend dispatch after it. What's incomplete is create-dev-loop's
        own Step 6 GitHub tracker repo, which says nothing about the target
        repo's health.

        Spelled as a literal rather than `state.CREATED_INCOMPLETE_OUTCOME`
        on purpose: this is the exact string already sitting in rows of
        every existing `gardener.sqlite3`, and `repo_stats` has to keep
        classifying those correctly even if the constant is ever renamed.
        `tests/test_cli.py` covers the constant-to-record-site coupling."""
        self._record(
            "owner/a", "created_incomplete", "2026-07-01T00:00:00+00:00", mode="create-dev-loop"
        )
        stats = state.repo_stats(db_path=self.db_path)["owner/a"]
        self.assertEqual((stats.successes, stats.errors), (1, 0))
        self.assertEqual(stats.last_success, "2026-07-01T00:00:00+00:00")


class TestSessionStats(unittest.TestCase):
    """`session_stats` is what the dashboard's headline panel is scoped to,
    so what it must get right is the *boundary*: a previous night's errors
    and dollars counted as this night's is the bug it exists to fix (issue
    #105)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def _record(self, timestamp, outcome="tend", cost=None, repo="owner/a"):
        state.record_run(
            state.Run(
                repo=repo, mode="tend", outcome=outcome,
                timestamp=timestamp, cost_usd=cost,
            ),
            db_path=self.db_path,
        )

    def test_missing_db_is_a_zeroed_session_not_an_error(self):
        got = state.session_stats(db_path=self.db_path)
        self.assertEqual((got.runs, got.errors, got.cost_usd), (0, 0, 0.0))
        self.assertIsNone(got.started_at)
        self.assertIsNone(got.ended_at)

    def test_existing_db_with_no_rows_is_a_zeroed_session(self):
        # Distinct from the missing-db case above: the file exists (log
        # pruning and a manual DELETE both leave one behind), so the early
        # return doesn't cover it — the walk itself has to survive.
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.executescript(state.SCHEMA)
        got = state.session_stats(db_path=self.db_path)
        self.assertEqual(got.runs, 0)
        self.assertIsNone(got.started_at)

    def test_runs_within_the_gap_are_one_session(self):
        self._record("2026-08-09T01:00:00+00:00", cost=1.0)
        self._record("2026-08-09T03:00:00+00:00", outcome="error", cost=0.5)
        self._record("2026-08-09T04:30:00+00:00", cost=0.25)

        got = state.session_stats(db_path=self.db_path)
        self.assertEqual((got.runs, got.errors, got.cost_usd), (3, 1, 1.75))
        self.assertEqual(got.started_at, "2026-08-09T01:00:00+00:00")
        self.assertEqual(got.ended_at, "2026-08-09T04:30:00+00:00")

    def test_a_previous_nights_runs_are_excluded(self):
        # The exact shape of the reported bug: a 40-row window spanning two
        # dates attributed the older night's error and spend to this one.
        self._record("2026-08-08T02:34:00+00:00", outcome="error", cost=9.0)
        self._record("2026-08-08T03:00:00+00:00", cost=9.0)
        self._record("2026-08-09T02:00:00+00:00", cost=1.0)
        self._record("2026-08-09T02:30:00+00:00", cost=2.0)

        got = state.session_stats(db_path=self.db_path)
        self.assertEqual((got.runs, got.errors, got.cost_usd), (2, 0, 3.0))
        self.assertEqual(got.started_at, "2026-08-09T02:00:00+00:00")

    def test_the_gap_boundary_is_exact(self):
        # Exactly the threshold still counts as the same session; one
        # second more does not.
        self._record("2026-08-09T00:00:00+00:00")
        self._record("2026-08-09T06:00:00+00:00")
        self.assertEqual(state.session_stats(db_path=self.db_path).runs, 2)

        self._record("2026-08-09T12:00:01+00:00")
        self.assertEqual(state.session_stats(db_path=self.db_path).runs, 1)

    def test_unbroken_activity_is_still_capped_at_the_max_span(self):
        # The gap rule alone chains: runs every five hours are each inside
        # the threshold, so without a cap a week of them would be one
        # "session" — the multi-day window this scoping exists to remove,
        # arrived at from the other direction.
        for hour in range(0, 40, 5):
            day, rest = divmod(hour, 24)
            self._record(f"2026-08-{9 + day:02d}T{rest:02d}:00:00+00:00")

        # Newest is 2026-08-10T11:00; the cap admits everything back to
        # 2026-08-09T15:00 and stops one row short of a second day.
        got = state.session_stats(db_path=self.db_path)
        self.assertEqual(got.ended_at, "2026-08-10T11:00:00+00:00")
        self.assertEqual(got.started_at, "2026-08-09T15:00:00+00:00")
        self.assertEqual(got.runs, 5)

    def test_the_span_cap_is_measured_from_the_newest_run(self):
        self._record("2026-08-09T00:00:00+00:00")
        self._record("2026-08-10T00:00:00+00:00")
        # Exactly the cap, so still one session.
        self.assertEqual(
            state.session_stats(db_path=self.db_path, gap_seconds=48 * 3600).runs, 2
        )
        self.assertEqual(
            state.session_stats(
                db_path=self.db_path, gap_seconds=48 * 3600, max_span_seconds=86399
            ).runs,
            1,
        )

    def test_gap_seconds_is_injectable(self):
        self._record("2026-08-09T01:00:00+00:00")
        self._record("2026-08-09T02:00:00+00:00")
        self.assertEqual(
            state.session_stats(db_path=self.db_path, gap_seconds=60).runs, 1
        )

    def test_null_costs_sum_to_zero_rather_than_none(self):
        self._record("2026-08-09T01:00:00+00:00", cost=None)
        self._record("2026-08-09T02:00:00+00:00", cost=1.25)
        self.assertEqual(state.session_stats(db_path=self.db_path).cost_usd, 1.25)

    def test_a_session_spans_every_repo_not_just_one(self):
        # A concurrent batch records two repos inside the same window; the
        # panel this feeds is garden-wide, unlike repo_stats.
        self._record("2026-08-09T01:00:00+00:00", repo="owner/a")
        self._record("2026-08-09T01:05:00+00:00", repo="owner/b")
        self.assertEqual(state.session_stats(db_path=self.db_path).runs, 2)

    def test_an_unreadable_timestamp_sorts_oldest_and_ends_the_walk(self):
        self._record("2026-08-09T01:00:00+00:00")
        self._record("not a timestamp")
        self._record("2026-08-09T02:00:00+00:00")

        # Recency is the timestamp, not the insertion order, and an
        # unreadable one has no place in time: it sorts after every
        # readable row, where the walk stops at it rather than folding it
        # into the session.
        got = state.session_stats(db_path=self.db_path)
        self.assertEqual(got.runs, 2)
        self.assertEqual(got.started_at, "2026-08-09T01:00:00+00:00")
        self.assertEqual(got.ended_at, "2026-08-09T02:00:00+00:00")

    def test_an_unreadable_newest_timestamp_does_not_swallow_the_history(self):
        self._record("2026-08-09T01:00:00+00:00")
        self._record("")

        # Recorded last, but it is not the latest session: that would
        # replace the real one with a single row nobody can place.
        got = state.session_stats(db_path=self.db_path)
        self.assertEqual(got.runs, 1)
        self.assertEqual(got.started_at, "2026-08-09T01:00:00+00:00")

    def test_rows_inserted_out_of_time_order_are_read_in_time_order(self):
        # A combined store (the hub) receives a device's runs when it
        # pushes them, so a phone that was offline all night inserts last
        # night's runs after this morning's. `id` order would put them in
        # this morning's session.
        self._record("2026-08-10T09:00:00+00:00")
        self._record("2026-08-09T01:00:00+00:00")
        self._record("2026-08-09T02:00:00+00:00")

        got = state.session_stats(db_path=self.db_path)
        self.assertEqual(got.runs, 1)
        self.assertEqual(got.started_at, "2026-08-10T09:00:00+00:00")
        self.assertEqual(
            [r.timestamp for r in state.list_runs(db_path=self.db_path)],
            ["2026-08-10T09:00:00+00:00", "2026-08-09T02:00:00+00:00", "2026-08-09T01:00:00+00:00"],
        )

    def test_naive_and_zulu_timestamps_are_read_as_utc(self):
        # Nothing gardener writes looks like either, but the db is a plain
        # file an operator can edit, and mixing naive with aware datetimes
        # would raise on the subtraction rather than degrade.
        self._record("2026-08-09T01:00:00")
        self._record("2026-08-09T02:00:00Z")
        self.assertEqual(state.session_stats(db_path=self.db_path).runs, 2)


class TestStateDirIsHonouredEverywhere(unittest.TestCase):
    """Nine helpers across eight modules build their paths under
    `GARDENER_STATE_DIR` — `state.py`, `garden.py`, `merge_allowlist.py`,
    `overnight.py`, `notify.py`, `run_log.py`, `repo_lock.py`, and
    `sessions.py`. They all resolve the directory through
    `state.default_state_dir` (issue #94 replaced the private copies each
    used to carry), and this pins that each still does.

    That matters because they are two halves of the same conversations: the
    dashboard reads the logs dir `run_log.py` writes, `cmd_overnight` reads
    the cursor beside the db `state.py` records into, and `repo_lock.py`'s
    exclusion is only exclusion if every process computes the same lock
    path. One module drifting doesn't fail loudly — it silently reads or
    writes somewhere else. Assert the agreement rather than trusting every
    helper to keep calling the shared resolution.

    Filenames are asserted verbatim, not derived, so a rename is also
    caught: these paths are on-disk state a deployed box already has, and
    changing one silently orphans real data.
    """

    #: (label, callable taking no args, expected path relative to the state dir)
    def _cases(self):
        return [
            ("state.default_state_dir", state.default_state_dir, ""),
            ("state.default_db_path", state.default_db_path, "gardener.sqlite3"),
            ("garden.default_garden_path", garden.default_garden_path, "garden.json"),
            (
                "merge_allowlist.default_allowlist_path",
                merge_allowlist.default_allowlist_path,
                "merge_allowlist.json",
            ),
            ("notify.default_webhook_config_path", notify.default_webhook_config_path, "notify.env"),
            ("overnight.default_cursor_path", overnight.default_cursor_path, "overnight_cursor.json"),
            ("run_log.default_logs_dir", run_log.default_logs_dir, "logs"),
            ("repo_lock.lock_file_path", lambda: repo_lock.lock_file_path("owner/repo"), "locks/owner__repo.lock"),
            ("sessions.default_sessions_dir", sessions.default_sessions_dir, "sessions"),
        ]

    def test_every_helper_honours_the_override(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            with patch.dict("os.environ", {"GARDENER_STATE_DIR": str(base)}, clear=False):
                for label, fn, relative in self._cases():
                    with self.subTest(helper=label):
                        expected = base / relative if relative else base
                        self.assertEqual(fn(), expected)

    def test_every_helper_falls_back_to_the_same_home_dir(self):
        """With no override set, all nine must land under
        `~/.local/state/gardener` — the path `README.md` and `docs/USAGE.md`
        both tell an operator to look in."""
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            expected_base = fake_home / ".local" / "state" / "gardener"
            with patch.dict("os.environ", {}, clear=False):
                os.environ.pop("GARDENER_STATE_DIR", None)
                with patch.object(Path, "home", classmethod(lambda cls: fake_home)):
                    for label, fn, relative in self._cases():
                        with self.subTest(helper=label):
                            expected = expected_base / relative if relative else expected_base
                            self.assertEqual(fn(), expected)


if __name__ == "__main__":
    unittest.main()


class TestDailyStats(unittest.TestCase):
    """One `GROUP BY` over the run history, so a night that went badly stays
    visible after it stops being the newest session."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def _run(self, day, outcome="tend", cost=1.0, duration=1000):
        state.record_run(
            state.Run(
                repo="o/r",
                mode="tend",
                outcome=outcome,
                timestamp=f"{day}T12:00:00+00:00",
                cost_usd=cost,
                duration_ms=duration,
            ),
            db_path=self.db_path,
        )

    def test_missing_db_is_empty_not_an_error(self):
        self.assertEqual(state.daily_stats(db_path=self.db_path), [])

    def test_groups_by_calendar_day_newest_first(self):
        self._run("2026-08-10")
        self._run("2026-08-12")
        self._run("2026-08-12")
        days = state.daily_stats(db_path=self.db_path)
        self.assertEqual([d.day for d in days], ["2026-08-12", "2026-08-10"])
        self.assertEqual([d.runs for d in days], [2, 1])

    def test_counts_errors_and_sums_cost_and_duration_per_day(self):
        self._run("2026-08-12", cost=2.0, duration=1000)
        self._run("2026-08-12", outcome=state.ERROR_OUTCOME, cost=0.5, duration=500)
        day = state.daily_stats(db_path=self.db_path)[0]
        self.assertEqual(day.runs, 2)
        self.assertEqual(day.errors, 1)
        self.assertAlmostEqual(day.cost_usd, 2.5)
        self.assertEqual(day.duration_ms, 1500)

    def test_null_cost_and_duration_do_not_poison_the_sum(self):
        # A dispatch that died before Claude reported usage records neither.
        state.record_run(
            state.Run(repo="o/r", mode="tend", outcome=state.ERROR_OUTCOME,
                      timestamp="2026-08-12T12:00:00+00:00"),
            db_path=self.db_path,
        )
        day = state.daily_stats(db_path=self.db_path)[0]
        self.assertEqual(day.cost_usd, 0.0)
        self.assertEqual(day.duration_ms, 0)

    def test_days_limit_is_applied(self):
        for d in range(1, 6):
            self._run(f"2026-08-0{d}")
        self.assertEqual(len(state.daily_stats(db_path=self.db_path, days=3)), 3)


class TestSessionErrorDetail(unittest.TestCase):
    """The session's error *rows*, not just the count — a count cannot say
    that every failure after a point shared one systemic cause."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def _run(self, repo, outcome, summary=None, minute=0):
        state.record_run(
            state.Run(repo=repo, mode="tend", outcome=outcome, gap_summary=summary,
                      timestamp=f"2026-08-12T12:{minute:02d}:00+00:00", cost_usd=1.0,
                      duration_ms=1000),
            db_path=self.db_path,
        )

    def test_detail_matches_the_count_and_carries_repo_and_summary(self):
        self._run("o/a", "tend", "fine", minute=0)
        self._run("o/b", state.ERROR_OUTCOME, "usage limit", minute=1)
        self._run("o/c", state.ERROR_OUTCOME, "usage limit", minute=2)
        s = state.session_stats(db_path=self.db_path)
        self.assertEqual(s.errors, 2)
        self.assertEqual(len(s.errors_detail), 2)
        self.assertEqual({r.repo for r in s.errors_detail}, {"o/b", "o/c"})
        self.assertEqual({r.gap_summary for r in s.errors_detail}, {"usage limit"})

    def test_a_clean_session_has_no_detail(self):
        self._run("o/a", "tend", "fine")
        s = state.session_stats(db_path=self.db_path)
        self.assertEqual(s.errors, 0)
        self.assertEqual(s.errors_detail, [])

    def test_session_duration_is_summed(self):
        self._run("o/a", "tend", minute=0)
        self._run("o/b", "tend", minute=1)
        self.assertEqual(state.session_stats(db_path=self.db_path).duration_ms, 2000)


class TestReadPathDoesNotWrite(unittest.TestCase):
    """A reader must not create the state dir, the db file, or the schema as
    a side effect of reading.

    These assertions are deliberately scoped to what was *measured* rather
    than to the lock contention issue #121 originally claimed: with the
    table already present, `CREATE TABLE IF NOT EXISTS` is a no-op that
    takes no write lock, so it never contended with `record_run`. See
    `state._connect`'s docstring for the three cases and which one this
    parameter actually changes."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_read_connect_does_not_create_the_table(self):
        with closing(state._connect(self.db_path, ensure_schema=False)) as conn:
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        self.assertEqual(tables, [], "the read path must not create schema")

    def test_write_connect_still_creates_the_table(self):
        with closing(state._connect(self.db_path)) as conn:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()]
        self.assertIn("runs", tables)

    def test_readers_still_work_against_a_real_db(self):
        state.record_run(
            state.Run(repo="o/r", mode="tend", outcome="tend",
                      timestamp=state.now_iso(), cost_usd=1.0, duration_ms=5),
            db_path=self.db_path,
        )
        self.assertEqual(len(state.list_runs(db_path=self.db_path)), 1)
        self.assertEqual(state.session_stats(db_path=self.db_path).runs, 1)
        self.assertIn("o/r", state.repo_stats(db_path=self.db_path))
        self.assertEqual(len(state.daily_stats(db_path=self.db_path)), 1)

    def test_every_read_path_works_against_a_writer_mid_transaction(self):
        """`record_run` holds RESERVED from its INSERT until its commit, and
        a SHARED read lock coexists with RESERVED, so every aggregate the
        dashboard polls gets through. This held before the change too —
        it is pinned as the behaviour that must not regress, not as
        evidence the change fixed it."""
        state.record_run(
            state.Run(repo="o/r", mode="tend", outcome="tend",
                      timestamp=state.now_iso()),
            db_path=self.db_path,
        )
        with closing(sqlite3.connect(str(self.db_path), timeout=0.1)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO runs (repo, timestamp, mode, outcome) VALUES (?,?,?,?)",
                ("o/other", state.now_iso(), "tend", "tend"),
            )
            try:
                self.assertEqual(len(state.list_runs(db_path=self.db_path)), 1)
                self.assertEqual(state.session_stats(db_path=self.db_path).runs, 1)
                self.assertEqual(len(state.daily_stats(db_path=self.db_path)), 1)
                self.assertIn("o/r", state.repo_stats(db_path=self.db_path))
            finally:
                writer.rollback()

    def test_the_one_case_the_read_path_actually_changes(self):
        """A db file with no `runs` table, while another connection holds
        RESERVED: `ensure_schema=True` cannot take the write lock it needs
        and raises `database is locked`, where the read path reports the
        honest `no such table`. Narrow — a first-run window — but it is
        the real difference, so it is the one asserted."""
        empty = Path(self._tmpdir.name) / "empty.sqlite3"
        sqlite3.connect(str(empty)).close()
        with closing(sqlite3.connect(str(empty), timeout=0.1)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("CREATE TABLE placeholder (x)")
            try:
                with self.assertRaises(sqlite3.OperationalError) as locked:
                    with closing(state._connect(empty)) as conn:
                        conn.execute("SELECT 1")
                self.assertIn("locked", str(locked.exception))
                with self.assertRaises(sqlite3.OperationalError) as missing:
                    with closing(state._connect(empty, ensure_schema=False)) as conn:
                        conn.execute("SELECT * FROM runs")
                self.assertIn("no such table", str(missing.exception))
            finally:
                writer.rollback()


#: The `runs` schema every gardener before RFC 0007 created, verbatim, so
#: the migration is tested against the shape real devices actually hold.
_LEGACY_SCHEMA = """
CREATE TABLE runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    mode TEXT NOT NULL,
    gap_summary TEXT,
    outcome TEXT NOT NULL,
    exit_code INTEGER,
    duration_ms INTEGER,
    cost_usd REAL,
    claude_session_id TEXT
);
"""


class TestDeviceIdentityMigration(unittest.TestCase):
    """RFC 0007's `run_uuid`/`device`/`pushed_at` columns, added to a db an
    older gardener created without losing or rewriting what it holds."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"
        env = patch.dict("os.environ", {"GARDENER_DEVICE_NAME": "test-box"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _legacy_db(self, rows):
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(_LEGACY_SCHEMA)
            conn.executemany(
                "INSERT INTO runs (repo, timestamp, mode, outcome, gap_summary) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

    def _columns(self):
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            return [r[1] for r in conn.execute("PRAGMA table_info(runs)")]

    def _record(self, timestamp="2026-09-26T01:00:00+00:00", outcome="tend", **kw):
        run = state.Run(repo="owner/a", mode="tend", outcome=outcome, timestamp=timestamp, **kw)
        state.record_run(run, db_path=self.db_path)
        return run

    def test_a_new_run_gets_a_uuid_and_this_devices_name(self):
        run = self._record()
        self.assertEqual(run.device, "test-box")
        self.assertEqual(len(run.run_uuid), 36)
        got = state.list_runs(db_path=self.db_path)[0]
        self.assertEqual((got.run_uuid, got.device), (run.run_uuid, "test-box"))

    def test_a_run_that_already_has_an_identity_keeps_it(self):
        run = self._record(run_uuid="11111111-1111-1111-1111-111111111111", device="phone")
        got = state.list_runs(db_path=self.db_path)[0]
        self.assertEqual((got.run_uuid, got.device), (run.run_uuid, "phone"))

    def test_the_same_uuid_cannot_be_stored_twice(self):
        self._record(run_uuid="11111111-1111-1111-1111-111111111111")
        with self.assertRaises(sqlite3.IntegrityError):
            self._record(run_uuid="11111111-1111-1111-1111-111111111111")

    def test_a_legacy_db_gains_the_columns_and_keeps_every_row(self):
        self._legacy_db([
            ("owner/a", "2026-07-20T03:45:58+00:00", "tend", "tend", "first"),
            ("owner/b", "2026-07-21T03:45:58+00:00", "align", "error", "second"),
        ])
        self._record(timestamp="2026-09-26T01:00:00+00:00")

        # Every added column, in the order `_migrate` adds them.
        self.assertEqual(self._columns()[-len(state.ADDED_COLUMNS):],
                         [name for name, _ in state.ADDED_COLUMNS])
        runs = state.list_runs(db_path=self.db_path)
        self.assertEqual([r.gap_summary for r in runs], [None, "second", "first"])
        self.assertEqual({r.device for r in runs}, {"test-box"})
        self.assertEqual(len({r.run_uuid for r in runs}), 3)

    def test_a_legacy_rows_uuid_is_deterministic(self):
        self._legacy_db([("owner/a", "2026-07-20T03:45:58+00:00", "tend", "tend", None)])
        self._record()
        legacy = state.list_runs(db_path=self.db_path)[-1]
        self.assertEqual(
            legacy.run_uuid,
            state.legacy_run_uuid("test-box", legacy.id, "2026-07-20T03:45:58+00:00"),
        )

    def test_a_reader_on_an_unmigrated_db_neither_raises_nor_migrates(self):
        # Readers never migrate (see `_connect`): a dashboard polling a db
        # no writer has opened since the upgrade must still render.
        self._legacy_db([("owner/a", "2026-07-20T03:45:58+00:00", "tend", "tend", None)])
        runs = state.list_runs(db_path=self.db_path)
        self.assertEqual((runs[0].run_uuid, runs[0].device), (None, None))
        self.assertEqual(state.session_stats(db_path=self.db_path).runs, 1)
        self.assertNotIn("run_uuid", self._columns())

    def test_concurrent_first_writes_on_a_legacy_db_both_land(self):
        # `overnight` records from a thread pool; the first two records
        # after an upgrade both find the columns missing. Without the
        # migration's write lock one of them fails on `duplicate column`
        # and that run is never recorded.
        import threading

        self._legacy_db([("owner/a", "2026-07-20T03:45:58+00:00", "tend", "tend", None)])
        barrier = threading.Barrier(4)
        errors = []

        def write(n):
            barrier.wait()
            try:
                self._record(timestamp=f"2026-09-26T0{n}:00:00+00:00")
            except Exception as e:  # noqa: BLE001 - collected for the assertion
                errors.append(e)

        threads = [threading.Thread(target=write, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(state.list_runs(db_path=self.db_path)), 5)

    def test_the_newest_row_per_repo_is_the_latest_timestamp_not_the_last_insert(self):
        self._record(timestamp="2026-09-26T09:00:00+00:00", outcome="error")
        # Pushed later, from a device that was offline: older run.
        run = state.Run(repo="owner/a", mode="tend", outcome="tend",
                        timestamp="2026-09-25T01:00:00+00:00")
        state.record_run(run, db_path=self.db_path)
        self.assertEqual(state.repo_stats(db_path=self.db_path)["owner/a"].last_outcome, "error")


class TestTokenAccounting(unittest.TestCase):
    """Per-run token counts: recorded, migrated onto an older db, summed for
    a session/day, and counted per routing provider for budgets."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "gardener.sqlite3"
        env = patch.dict("os.environ", {"GARDENER_DEVICE_NAME": "test-box"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _record(self, timestamp, provider=None, **tokens):
        state.record_run(state.Run(repo="owner/a", mode="tend", outcome="tend", timestamp=timestamp,
                                   provider=provider, **tokens), db_path=self.db_path)

    def test_round_trip(self):
        self._record("2026-12-04T01:00:00+00:00", input_tokens=10, output_tokens=20,
                     cache_read_tokens=30, cache_write_tokens=40)
        r = state.list_runs(db_path=self.db_path)[0]
        self.assertEqual((r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_write_tokens),
                         (10, 20, 30, 40))
        # Cache reads are reported but not counted.
        self.assertEqual(r.counted_tokens, 70)

    def test_a_run_with_no_usage_has_no_count(self):
        self._record("2026-12-04T01:00:00+00:00")
        r = state.list_runs(db_path=self.db_path)[0]
        self.assertIsNone(r.input_tokens)
        self.assertIsNone(r.counted_tokens)

    def test_a_legacy_db_gains_the_token_columns(self):
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(_LEGACY_SCHEMA)
            conn.execute("INSERT INTO runs (repo, timestamp, mode, outcome) VALUES "
                         "('owner/a', '2026-07-20T03:45:58+00:00', 'tend', 'tend')")
            conn.commit()
        # Readers on the unmigrated db see no tokens and don't raise.
        self.assertEqual(state.session_stats(db_path=self.db_path).tokens, 0)
        # A day from before token accounting has no count, not a zero one:
        # the hub's store reads it back as the absence its stable release
        # wrote, which the save-compatibility gate compares against (#295).
        self.assertIsNone(state.daily_stats(db_path=self.db_path)[0].tokens)
        self.assertEqual(state.provider_usage("p", state._parse_timestamp("2020-01-01T00:00:00+00:00"),
                                              db_path=self.db_path), (0, 0))
        self._record("2026-07-20T04:00:00+00:00", input_tokens=5)
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
        self.assertTrue(set(state.TOKEN_COLUMNS) <= columns)
        self.assertEqual([r.input_tokens for r in state.list_runs(db_path=self.db_path)], [5, None])

    def test_session_and_daily_sums(self):
        self._record("2026-12-04T01:00:00+00:00", input_tokens=100, output_tokens=10)
        self._record("2026-12-04T01:30:00+00:00", cache_write_tokens=1000, cache_read_tokens=99999)
        self._record("2026-12-04T02:00:00+00:00")
        self.assertEqual(state.session_stats(db_path=self.db_path).tokens, 1110)
        self.assertEqual(state.daily_stats(db_path=self.db_path)[0].tokens, 1110)

    def test_a_day_with_no_usage_reported_has_no_count(self):
        self._record("2026-12-03T01:00:00+00:00")
        self._record("2026-12-03T02:00:00+00:00")
        self._record("2026-12-04T01:00:00+00:00", output_tokens=0)
        newest, oldest = state.daily_stats(db_path=self.db_path)
        # A reported zero is a count; a day where nothing was reported is not.
        self.assertEqual(newest.tokens, 0)
        self.assertIsNone(oldest.tokens)
        # Cache reads alone are not counted, so they report no count either,
        # matching Run.counted_tokens.
        self._record("2026-12-02T01:00:00+00:00", cache_read_tokens=500)
        self.assertIsNone(state.daily_stats(db_path=self.db_path)[2].tokens)
        self.assertIsNone(state.list_runs(db_path=self.db_path)[-1].counted_tokens)

    def test_provider_usage_counts_only_that_provider_inside_the_window(self):
        self._record("2026-12-01T00:00:00+00:00", provider="cheap", input_tokens=1000)   # too old
        self._record("2026-12-04T01:00:00+00:00", provider="cheap", input_tokens=10, output_tokens=5)
        self._record("2026-12-04T02:00:00+00:00", provider="cheap")                     # no usage: run counts
        self._record("2026-12-04T03:00:00+00:00", provider="other", input_tokens=7)
        self._record("2026-12-04T04:00:00+00:00", input_tokens=7)                       # unrouted
        since = state._parse_timestamp("2026-12-03T12:00:00+00:00")
        self.assertEqual(state.provider_usage("cheap", since, db_path=self.db_path), (2, 15))
        self.assertEqual(state.provider_usage("other", since, db_path=self.db_path), (1, 7))
        self.assertEqual(state.provider_usage("none", since, db_path=self.db_path), (0, 0))

    def test_provider_usage_without_a_db(self):
        since = state._parse_timestamp("2026-12-03T12:00:00+00:00")
        self.assertEqual(state.provider_usage("x", since, db_path=self.db_path), (0, 0))
        self.assertFalse(self.db_path.exists())
