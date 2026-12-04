#
# Copyright (c) 2026 vLLM Ascend contributors.
# Licensed under the Apache License, Version 2.0.
#
"""Unit tests for .github/workflows/scripts/nightly_result_label.py."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import nightly_result_label as bot  # noqa: E402


class _FakeGitHub:
    """Path-matching fake for every endpoint the bot calls.

    ``jobs_by_run`` maps a run id to ``(status, jobs_payload)``; the drain
    and gate lookups are served from it. ``runs_by_workflow`` maps a nightly
    workflow file to its run list. Every call is recorded in ``calls`` so
    tests can assert which runs needed a job lookup at all.
    """

    def __init__(
        self,
        pull=None,
        runs_by_workflow=None,
        labels=(),
        jobs_by_run=None,
        head_runs=None,
        rerun_status=201,
        job_list_status=None,
    ):
        self.pull = pull
        self.runs_by_workflow = runs_by_workflow or {}
        self.labels = list(labels)
        self.jobs_by_run = jobs_by_run or {}
        self.head_runs = head_runs or []
        self.rerun_status = rerun_status
        self.job_list_status = job_list_status
        self.calls = []
        self.label_ops = []

    def install(self, monkeypatch):
        fake = self

        def github(path, token, method="GET", payload=None):
            fake.calls.append((method, path))
            if path.startswith("/repos/o/r/pulls/"):
                return 200, fake.pull, {}
            if "/actions/workflows/" in path:
                workflow = path.split("/actions/workflows/")[1].split("/runs")[0]
                return 200, {"workflow_runs": fake.runs_by_workflow.get(workflow, [])}, {}
            if "/actions/runs?head_sha=" in path:
                return 200, {"workflow_runs": fake.head_runs}, {}
            if "/actions/runs/" in path and "/jobs" in path:
                run_id = int(path.split("/actions/runs/")[1].split("/")[0])
                if fake.job_list_status is not None:
                    return fake.job_list_status, {}, {}
                status, body = fake.jobs_by_run.get(run_id, (200, {"jobs": []}))
                return status, body, {}
            if "/actions/jobs/" in path and path.endswith("/rerun"):
                fake.label_ops.append(("rerun", path))
                return fake.rerun_status, None, {}
            if path.startswith("/repos/o/r/labels"):
                # Label registry: ensure_label reads (404 = create it).
                if path == "/repos/o/r/labels" and method == "POST":
                    return 201, {}, {}
                return 404, None, {}
            if path.startswith("/repos/o/r/issues/42/labels"):
                if method == "POST":
                    fake.label_ops.append(("add", payload["labels"]))
                    fake.labels = list(payload["labels"])
                    return 200, [], {}
                if method == "DELETE":
                    fake.label_ops.append(("remove", path))
                    return 204, None, {}
                return 200, [{"name": name} for name in fake.labels], {}
            return 200, {}, {}

        monkeypatch.setattr(bot, "github", github)


def pr_run(run_id, created_at, updated_at, conclusion="cancelled", title="Nightly-A3 (PR) 42"):
    return {
        "id": run_id,
        "display_title": title,
        "created_at": created_at,
        "updated_at": updated_at,
        "status": "completed",
        "conclusion": conclusion,
    }


def non_pr_run(run_id, title, created_at, updated_at, status="in_progress", conclusion=None):
    return {
        "id": run_id,
        "display_title": title,
        "created_at": created_at,
        "updated_at": updated_at,
        "run_started_at": created_at,
        "status": status,
        "conclusion": conclusion,
    }


def setup_vars_job(step):
    return {
        "id": 1,
        "name": "Export global env vars as job outputs",
        "status": "completed",
        "conclusion": "success",
        "steps": [step],
    }


def drain_step(started_at, completed_at=None):
    return {
        "name": bot.DRAIN_STEP_NAME,
        "status": "completed",
        "conclusion": "success",
        "started_at": started_at,
        "completed_at": completed_at,
    }


def skipped_drain_step():
    return {
        "name": bot.DRAIN_STEP_NAME,
        "status": "skipped",
        "conclusion": "skipped",
        "started_at": None,
        "completed_at": None,
    }


def drain_jobs(step):
    return {500: (200, {"jobs": [setup_vars_job(step)]})}


class TestDrainCancelled:
    def test_pr_created_after_scheduled_start_is_drain_cancelled(self, monkeypatch):
        # The drain runs in setup-vars, after parse-trigger (an NPU job that
        # can queue for a long time), so the scheduled run's start time
        # predates the PR run's creation. The run's start time must not be
        # the drain signal: this cancellation carries no verdict.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:10:00Z", "2026-12-07T10:30:00Z")
        fake = _FakeGitHub(jobs_by_run=drain_jobs(drain_step("2026-12-07T10:25:00Z", "2026-12-07T10:26:00Z")))
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [scheduled, cancelled], cancelled) is True

    def test_pr_created_before_scheduled_start_is_drain_cancelled(self, monkeypatch):
        # The classic drain, already detected by the old window too.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T09:50:00Z", "2026-12-07T10:30:00Z")
        fake = _FakeGitHub(jobs_by_run=drain_jobs(drain_step("2026-12-07T10:25:00Z", "2026-12-07T10:26:00Z")))
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [scheduled, cancelled], cancelled) is True

    def test_drain_step_still_running_cancels(self, monkeypatch):
        # The bot runs right after the cancellation; the drain step may not
        # have recorded its completion yet.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:10:00Z", "2026-12-07T10:25:30:00Z")
        fake = _FakeGitHub(jobs_by_run=drain_jobs(drain_step("2026-12-07T10:25:00Z")))
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [scheduled, cancelled], cancelled) is True

    def test_manual_cancel_overlapping_daily_run_blocks(self, monkeypatch):
        # Daily subsets dispatch without drain_pr_runs and never drain, so
        # they must not exempt a manual cancellation.
        daily = non_pr_run(500, "Nightly-A3 (Daily)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:10:00Z", "2026-12-07T10:20:00Z")
        fake = _FakeGitHub()
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [daily, cancelled], cancelled) is False
        # Excluded by title, without spending a job-list API call.
        assert fake.calls == []

    def test_manual_cancel_overlapping_manual_dispatch_blocks(self, monkeypatch):
        # A manual workflow_dispatch shares the "(scheduled)" title but
        # leaves the drain step skipped: it cancelled nothing.
        manual = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:10:00Z", "2026-12-07T10:20:00Z")
        fake = _FakeGitHub(jobs_by_run=drain_jobs(skipped_drain_step()))
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [manual, cancelled], cancelled) is False

    def test_manual_cancel_after_the_drain_finished_blocks(self, monkeypatch):
        # A scheduled run tests for hours after its early drain; a manual
        # cancellation later in its lifetime is a real non-pass.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T08:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:00:00Z", "2026-12-07T10:20:00Z")
        fake = _FakeGitHub(jobs_by_run=drain_jobs(drain_step("2026-12-07T08:05:00Z", "2026-12-07T08:06:00Z")))
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [scheduled, cancelled], cancelled) is False

    def test_scheduled_created_after_the_cancellation_is_ignored(self, monkeypatch):
        # Its drain, if any, happened too late to have cancelled this run.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T11:00:00Z", "2026-12-07T15:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:00:00Z", "2026-12-07T10:20:00Z")
        fake = _FakeGitHub()
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [scheduled, cancelled], cancelled) is False
        assert fake.calls == []

    def test_pr_runs_are_never_drain_candidates(self, monkeypatch):
        other = pr_run(501, "2026-12-07T10:00:00Z", "2026-12-07T10:10:00Z", conclusion="success")
        cancelled = pr_run(600, "2026-12-07T10:00:00Z", "2026-12-07T10:20:00Z")
        fake = _FakeGitHub()
        fake.install(monkeypatch)
        assert bot.drain_cancelled("o/r", "t0ken", [other, cancelled], cancelled) is False
        assert fake.calls == []

    def test_job_listing_failure_raises_instead_of_blocking(self, monkeypatch):
        # A transient API error must not be mistaken for "no drain", which
        # would turn a drain cancellation into a spurious merge block.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:10:00Z", "2026-12-07T10:30:00Z")
        fake = _FakeGitHub(job_list_status=500)
        fake.install(monkeypatch)
        with pytest.raises(RuntimeError, match="listing jobs of run 500"):
            bot.drain_cancelled("o/r", "t0ken", [scheduled, cancelled], cancelled)


class TestParseAndSelect:
    @pytest.mark.parametrize(
        "title,expected",
        [
            ("Nightly-A3 (PR) 1234", 1234),
            ("Nightly-A3 (PR) 1234 [presmoke]", 1234),
            ("Nightly-A3 (scheduled)", None),
            ("Nightly-A3 (Daily)", None),
            ("", None),
        ],
    )
    def test_parse_pr_number(self, title, expected):
        assert bot.parse_pr_number(title) == expected

    def test_select_pr_runs_excludes_presmoke_and_other_prs(self):
        runs = [
            {"display_title": "Nightly-A3 (PR) 7", "id": 1},
            {"display_title": "Nightly-A3 (PR) 7 [presmoke]", "id": 2},
            {"display_title": "Nightly-A3 (PR) 8", "id": 3},
            {"display_title": "Nightly-A3 (scheduled)", "id": 4},
        ]
        selected = bot.select_pr_runs(runs, 7)
        assert [run["id"] for run in selected] == [1]

    def test_latest_per_workflow_picks_the_newest_run(self):
        older = {"id": 1, "created_at": "2026-12-07T10:00:00Z", "conclusion": "failure"}
        newer = {"id": 2, "created_at": "2026-12-07T11:00:00Z", "conclusion": "success"}
        latest = bot.latest_per_workflow({"Nightly-A3": [older, newer]})
        assert latest["Nightly-A3"]["id"] == 2
        assert latest["Nightly-A3"]["workflow"] == "Nightly-A3"
        assert bot.latest_per_workflow({"Nightly-A3": []}) == {}


class TestDecide:
    def latest(self, name, conclusion=None, status="completed", **extra):
        run = {"conclusion": conclusion, "status": status}
        run.update(extra)
        return {name: run}

    def test_no_runs_keeps(self):
        assert bot.decide({}) == "keep"

    @pytest.mark.parametrize("conclusion", sorted(bot.FAILURE_CONCLUSIONS))
    def test_non_success_conclusions_block(self, conclusion):
        assert bot.decide(self.latest("Nightly-A2", conclusion)) == "block"

    def test_drain_cancelled_keeps(self):
        latest = self.latest("Nightly-A2", "cancelled", drain_cancelled=True)
        assert bot.decide(latest) == "keep"

    def test_drain_cancelled_does_not_clear_with_other_successes(self):
        latest = {
            "Nightly-A2": {"conclusion": "cancelled", "status": "completed", "drain_cancelled": True},
            "Nightly-A3": {"conclusion": "success", "status": "completed"},
        }
        assert bot.decide(latest) == "keep"

    def test_all_success_clears(self):
        latest = {
            "Nightly-A2": {"conclusion": "success", "status": "completed"},
            "Nightly-A3": {"conclusion": "success", "status": "completed"},
        }
        assert bot.decide(latest) == "clear"

    def test_in_flight_keeps(self):
        latest = {
            "Nightly-A2": {"conclusion": None, "status": "in_progress"},
            "Nightly-A3": {"conclusion": "success", "status": "completed"},
        }
        assert bot.decide(latest) == "keep"

    def test_one_failed_platform_still_blocks(self):
        # A later passing run of one platform cannot erase another's failure.
        latest = {
            "Nightly-A2": {"conclusion": "success", "status": "completed"},
            "Nightly-A3": {"conclusion": "failure", "status": "completed"},
        }
        assert bot.decide(latest) == "block"

    def test_other_conclusions_keep(self):
        assert bot.decide(self.latest("Nightly-A2", "skipped")) == "keep"


@pytest.fixture
def bot_env(monkeypatch):
    for key, value in [
        ("GITHUB_REPOSITORY", "o/r"),
        ("GH_TOKEN", "t0ken"),
        ("DISPLAY_TITLE", "Nightly-A3 (PR) 42"),
    ]:
        monkeypatch.setenv(key, value)
    return {
        "number": 42,
        "state": "open",
        "created_at": "2026-12-07T09:00:00Z",
        "head": {"sha": "abc123"},
    }


class TestMain:
    def test_drain_cancelled_run_keeps_the_label_state(self, bot_env, monkeypatch, capsys):
        # End to end for the F002 scenario: the newest A3 run was cancelled by
        # the scheduled drain after having been dispatched while parse-trigger
        # was still queued. No verdict, so no label is written and no gate is
        # re-run.
        scheduled = non_pr_run(500, "Nightly-A3 (scheduled)", "2026-12-07T10:00:00Z", "2026-12-07T14:00:00Z")
        cancelled = pr_run(600, "2026-12-07T10:10:00Z", "2026-12-07T10:30:00Z")
        fake = _FakeGitHub(
            pull=bot_env,
            runs_by_workflow={"schedule_nightly_test_a3.yaml": [scheduled, cancelled]},
            jobs_by_run=drain_jobs(drain_step("2026-12-07T10:25:00Z", "2026-12-07T10:26:00Z")),
        )
        fake.install(monkeypatch)
        assert bot.main() == 0
        assert fake.label_ops == []
        assert "aggregate verdict: keep" in capsys.readouterr().out

    def test_failed_run_sets_the_label_and_nudges_the_gate(self, bot_env, monkeypatch, capsys):
        failed = pr_run(600, "2026-12-07T10:00:00Z", "2026-12-07T11:00:00Z", conclusion="failure")
        e2e_run = {
            "id": 700,
            "path": ".github/workflows/pr_test.yaml",
            "event": "pull_request",
            "display_title": "[CI] Fix a regression",
            "created_at": "2026-12-07T09:30:00Z",
            "status": "completed",
            "conclusion": "failure",
        }
        gate_jobs = {
            700: (200, {"jobs": [{"id": 800, "name": "ci-gate", "status": "completed", "conclusion": "failure"}]})
        }
        fake = _FakeGitHub(
            pull=bot_env,
            runs_by_workflow={"schedule_nightly_test_a3.yaml": [failed]},
            jobs_by_run=gate_jobs,
            head_runs=[e2e_run],
        )
        fake.install(monkeypatch)
        assert bot.main() == 0
        assert ("add", ["nightly-failure"]) in fake.label_ops
        assert any(op == "rerun" and path.endswith("/actions/jobs/800/rerun") for op, path in fake.label_ops)
        assert "aggregate verdict: block" in capsys.readouterr().out

    def test_all_success_removes_the_label_and_nudges_the_gate(self, bot_env, monkeypatch, capsys):
        passed = pr_run(600, "2026-12-07T10:00:00Z", "2026-12-07T11:00:00Z", conclusion="success")
        e2e_run = {
            "id": 700,
            "path": ".github/workflows/pr_test.yaml",
            "event": "pull_request",
            "display_title": "[CI] Fix a regression",
            "created_at": "2026-12-07T09:30:00Z",
            "status": "completed",
            "conclusion": "success",
        }
        gate_jobs = {
            700: (200, {"jobs": [{"id": 800, "name": "ci-gate", "status": "completed", "conclusion": "failure"}]})
        }
        fake = _FakeGitHub(
            pull=bot_env,
            runs_by_workflow={"schedule_nightly_test_a3.yaml": [passed]},
            labels=["nightly-failure"],
            jobs_by_run=gate_jobs,
            head_runs=[e2e_run],
        )
        fake.install(monkeypatch)
        assert bot.main() == 0
        assert ("remove", "/repos/o/r/issues/42/labels/nightly-failure") in fake.label_ops
        assert any(op == "rerun" and path.endswith("/actions/jobs/800/rerun") for op, path in fake.label_ops)
        assert "aggregate verdict: clear" in capsys.readouterr().out
