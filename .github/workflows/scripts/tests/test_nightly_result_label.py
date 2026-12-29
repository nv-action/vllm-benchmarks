#
# Copyright (c) 2026 vLLM Ascend contributors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

from __future__ import annotations

import nightly_result_label as nrl

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD_HEAD = "1111111111111111111111111111111111111111"


def test_recipe_smoke_runs_join_the_nightly_failure_aggregate() -> None:
    assert ("recipe_smoke.yaml", "Recipe-Smoke") in nrl.WORKFLOWS
    assert nrl.RECIPE_WORKFLOW == ("recipe_smoke.yaml", "Recipe-Smoke")
    assert ("recipe_smoke.yaml", "Recipe-Smoke") not in nrl.NIGHTLY_WORKFLOWS
    assert nrl.parse_pr_number(f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7") == 42
    assert nrl.parse_pr_number("Nightly-A2 (PR) 42 [presmoke]") == 42
    assert nrl.parse_pr_number("Recipe-Smoke (scheduled)") is None
    assert nrl.parse_recipe_run(f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7") == {
        "pr_number": 42,
        "head_sha": HEAD,
        "request_id": "comment-7",
    }


def test_recipe_smoke_failure_blocks_but_untriggered_recipe_does_not() -> None:
    nightly_ok = {"status": "completed", "conclusion": "success"}
    recipe_failed = {"status": "completed", "conclusion": "failure"}
    assert nrl.decide({"Nightly-A2": nightly_ok, "Recipe-Smoke": recipe_failed}) == "block"
    assert nrl.decide({"Nightly-A2": nightly_ok, "Recipe-Smoke": nightly_ok}) == "clear"
    # No Recipe-Smoke run exists for an untriggered Recipe PR: the aggregate
    # ignores it and keeps the PR green.
    assert nrl.decide({"Nightly-A2": nightly_ok}) == "clear"
    # Pending/stale Recipe state keeps the current label instead of clearing.
    assert nrl.decide({"Nightly-A2": nightly_ok, "Recipe-Smoke": {"status": "in_flight", "keep": True}}) == "keep"


def test_select_pr_runs_filters_by_recipe_title_and_presmoke() -> None:
    runs = [
        {"display_title": f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7", "conclusion": "success"},
        {"display_title": f"Recipe-Smoke (PR) 43 sha={HEAD} req=comment-7", "conclusion": "failure"},
        {"display_title": "Nightly-A2 (PR) 42 [presmoke]", "conclusion": "failure"},
    ]
    assert nrl.select_pr_runs(runs, 42) == [runs[0]]


def _run(
    request_id: str = "comment-7", sha: str = HEAD, conclusion: str = "success", status: str = "completed"
) -> dict:
    return {
        "display_title": f"Recipe-Smoke (PR) 42 sha={sha} req={request_id}",
        "conclusion": conclusion,
        "status": status,
        "created_at": "2026-01-02T00:00:00Z",
        "id": 100,
    }


def _recipe_state(request_state: str = "success", *, head_sha: str = HEAD, scopes: dict | None = None) -> dict:
    return {
        "repo": "o/r",
        "pr_number": 42,
        "request": {
            "request_id": "comment-7",
            "head_sha": head_sha,
            "state": request_state,
        },
        "scopes": scopes or {},
    }


def test_evaluate_recipe_state_binds_request_head_and_scopes() -> None:
    assert nrl.evaluate_recipe_state(None, [], "o/r", 42, HEAD) is None
    assert nrl.evaluate_recipe_state(None, [_run()], "o/r", 42, HEAD)["keep"] is True

    pending = nrl.evaluate_recipe_state(_recipe_state("queued"), [], "o/r", 42, HEAD)
    assert pending["conclusion"] == "failure" and pending.get("pending") is True

    failed_preflight = nrl.evaluate_recipe_state(_recipe_state("failure"), [], "o/r", 42, HEAD)
    assert failed_preflight["conclusion"] == "failure"

    success = nrl.evaluate_recipe_state(_recipe_state("success"), [_run()], "o/r", 42, HEAD)
    assert success["conclusion"] == "success"

    # A different Recipe scope failed: a later success for another scope must not clear it.
    scoped = _recipe_state("success", scopes={"A|hw|v": {"status": "failure"}, "B|hw|v": {"status": "success"}})
    blocked = nrl.evaluate_recipe_state(scoped, [_run()], "o/r", 42, HEAD)
    assert blocked["conclusion"] == "failure"
    assert blocked["failed_scopes"] == ["A|hw|v"]

    # Old run (request id / SHA mismatch) cannot clear or pass the current request.
    stale_run = nrl.evaluate_recipe_state(_recipe_state("success"), [_run(request_id="comment-6")], "o/r", 42, HEAD)
    assert stale_run["keep"] is True
    stale_sha_run = nrl.evaluate_recipe_state(_recipe_state("success"), [_run(sha=OLD_HEAD)], "o/r", 42, HEAD)
    assert stale_sha_run["keep"] is True

    # Old request SHA after a push never clears the label or passes the new head.
    moved = nrl.evaluate_recipe_state(
        _recipe_state("success", head_sha=OLD_HEAD), [_run(sha=OLD_HEAD)], "o/r", 42, HEAD
    )
    assert moved["keep"] is True


def test_fetch_recipe_state_ignores_spoofed_comments_and_parses_bot_state(
    monkeypatch,
) -> None:
    state = _recipe_state("prepared")
    body = "\n".join(
        [
            nrl.STATE_MARKER,
            f"{nrl.STATE_META_PREFIX}{__import__('json').dumps(state, separators=(',', ':'))}{nrl.STATE_META_SUFFIX}",
            "visible",
        ]
    )
    comments = [
        {
            "body": body,
            "user": {"login": "alice", "type": "User"},
        },
        {
            "body": body,
            "user": {"login": "github-actions[bot]", "type": "Bot"},
        },
    ]
    monkeypatch.setattr(nrl, "github", lambda *a, **k: (200, comments, {}))
    assert nrl.fetch_recipe_state("o/r", "tok", 42) == state


def test_workflow_runs_marks_truncated_history(monkeypatch) -> None:
    batch = [{"created_at": "2026-01-02T00:00:00Z", "id": i} for i in range(100)]
    monkeypatch.setattr(nrl, "github", lambda *a, **k: (200, {"workflow_runs": batch}, {}))
    runs, truncated = nrl.workflow_runs("o/r", "tok", "recipe_smoke.yaml", "2026-01-01T00:00:00Z")
    assert len(runs) == 1000
    assert truncated is True


def test_main_recipe_failure_blocks_and_nudges_gate(monkeypatch) -> None:
    calls: dict[str, list] = {"added": [], "nudged": []}

    def fake_github(path, token, method="GET", payload=None):
        if path == "/repos/o/r/pulls/42":
            return (
                200,
                {
                    "number": 42,
                    "state": "open",
                    "created_at": "2026-01-01T00:00:00Z",
                    "head": {"sha": HEAD},
                    "base": {"ref": "main"},
                },
                {},
            )
        if path.startswith("/repos/o/r/issues/42/labels"):
            return 200, [], {}
        raise AssertionError(f"unexpected github call {path}")

    def fake_workflow_runs(repo, token, workflow_file, created_before):
        if workflow_file == "recipe_smoke.yaml":
            return ([_run(conclusion="failure")], False)
        return ([], False)

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY_TITLE", f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7")
    monkeypatch.setattr(nrl, "github", fake_github)
    monkeypatch.setattr(nrl, "fetch_recipe_state", lambda repo, token, pr: _recipe_state("failure"))
    monkeypatch.setattr(nrl, "workflow_runs", fake_workflow_runs)
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: calls["added"].append((pr, label)))
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: None)
    monkeypatch.setattr(nrl, "nudge_gate", lambda repo, token, pull: calls["nudged"].append(pull["number"]))
    assert nrl.main() == 0
    assert calls == {"added": [(42, "recipe-failure")], "nudged": [42]}


def test_main_recipe_success_clears_label_and_nudges_gate(monkeypatch) -> None:
    calls: dict[str, list] = {"removed": [], "nudged": []}

    def fake_github(path, token, method="GET", payload=None):
        if path == "/repos/o/r/pulls/42":
            return (
                200,
                {
                    "number": 42,
                    "state": "open",
                    "created_at": "2026-01-01T00:00:00Z",
                    "head": {"sha": HEAD},
                    "base": {"ref": "main"},
                },
                {},
            )
        if path.startswith("/repos/o/r/issues/42/labels"):
            return 200, [{"name": "nightly-failure"}, {"name": "recipe-failure"}], {}
        raise AssertionError(f"unexpected github call {path}")

    def fake_workflow_runs(repo, token, workflow_file, created_before):
        if workflow_file == "recipe_smoke.yaml":
            return ([_run(conclusion="success")], False)
        return ([], False)

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY_TITLE", f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7")
    monkeypatch.setattr(nrl, "github", fake_github)
    monkeypatch.setattr(nrl, "fetch_recipe_state", lambda repo, token, pr: _recipe_state("success"))
    monkeypatch.setattr(nrl, "workflow_runs", fake_workflow_runs)
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: None)
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: calls["removed"].append((pr, label)))
    monkeypatch.setattr(nrl, "nudge_gate", lambda repo, token, pull: calls["nudged"].append(pull["number"]))
    assert nrl.main() == 0
    assert calls == {"removed": [(42, "recipe-failure")], "nudged": [42]}


def test_recipe_failure_preserves_existing_nightly_label(monkeypatch) -> None:
    calls: dict[str, list] = {"added": [], "removed": []}

    def fake_github(path, token, method="GET", payload=None):
        if path == "/repos/o/r/pulls/42":
            return (
                200,
                {
                    "number": 42,
                    "state": "open",
                    "created_at": "2026-01-01T00:00:00Z",
                    "head": {"sha": HEAD},
                    "base": {"ref": "main"},
                },
                {},
            )
        if path.startswith("/repos/o/r/issues/42/labels"):
            return 200, [{"name": "nightly-failure"}], {}
        raise AssertionError(f"unexpected github call {path}")

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY_TITLE", f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7")
    monkeypatch.setattr(nrl, "github", fake_github)
    monkeypatch.setattr(nrl, "fetch_recipe_state", lambda repo, token, pr: _recipe_state("failure"))
    monkeypatch.setattr(nrl, "workflow_runs", lambda *a: ([_run(conclusion="failure")], False))
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: calls["added"].append((pr, label)))
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: calls["removed"].append((pr, label)))
    monkeypatch.setattr(nrl, "nudge_gate", lambda *a: None)
    assert nrl.main() == 0
    assert calls == {"added": [(42, "recipe-failure")], "removed": []}


def test_nightly_success_only_clears_nightly_failure(monkeypatch) -> None:
    calls: dict[str, list] = {"added": [], "removed": [], "nudged": []}
    nightly_run = {
        "display_title": "Nightly-A2 (PR) 42",
        "conclusion": "success",
        "status": "completed",
        "created_at": "2026-01-02T00:00:00Z",
        "id": 50,
    }

    def fake_github(path, token, method="GET", payload=None):
        if path == "/repos/o/r/pulls/42":
            return (
                200,
                {
                    "number": 42,
                    "state": "open",
                    "created_at": "2026-01-01T00:00:00Z",
                    "head": {"sha": HEAD},
                    "base": {"ref": "main"},
                },
                {},
            )
        if path.startswith("/repos/o/r/issues/42/labels"):
            return 200, [{"name": "nightly-failure"}, {"name": "recipe-failure"}], {}
        raise AssertionError(f"unexpected github call {path}")

    def fake_workflow_runs(repo, token, workflow_file, created_before):
        if workflow_file == "schedule_nightly_test_a2.yaml":
            return ([nightly_run], False)
        return ([], False)

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY_TITLE", "Nightly-A2 (PR) 42")
    monkeypatch.setattr(nrl, "github", fake_github)
    monkeypatch.setattr(
        nrl,
        "fetch_recipe_state",
        lambda *a: (_ for _ in ()).throw(AssertionError("nightly event must not read Recipe state")),
    )
    monkeypatch.setattr(nrl, "workflow_runs", fake_workflow_runs)
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: calls["added"].append((pr, label)))
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: calls["removed"].append((pr, label)))
    monkeypatch.setattr(nrl, "nudge_gate", lambda repo, token, pull: calls["nudged"].append(pull["number"]))
    assert nrl.main() == 0
    assert calls == {"added": [], "removed": [(42, "nightly-failure")], "nudged": [42]}


def test_nightly_failure_adds_nightly_label_not_recipe_label(monkeypatch) -> None:
    calls: dict[str, list] = {"added": [], "removed": []}
    nightly_run = {
        "display_title": "Nightly-A3 (PR) 42",
        "conclusion": "failure",
        "status": "completed",
        "created_at": "2026-01-02T00:00:00Z",
        "id": 51,
    }

    def fake_github(path, token, method="GET", payload=None):
        if path == "/repos/o/r/pulls/42":
            return (
                200,
                {
                    "number": 42,
                    "state": "open",
                    "created_at": "2026-01-01T00:00:00Z",
                    "head": {"sha": HEAD},
                    "base": {"ref": "main"},
                },
                {},
            )
        if path.startswith("/repos/o/r/issues/42/labels"):
            return 200, [], {}
        raise AssertionError(f"unexpected github call {path}")

    def fake_workflow_runs(repo, token, workflow_file, created_before):
        if workflow_file == "schedule_nightly_test_a3.yaml":
            return ([nightly_run], False)
        return ([], False)

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY_TITLE", "Nightly-A3 (PR) 42")
    monkeypatch.setattr(nrl, "github", fake_github)
    monkeypatch.setattr(nrl, "workflow_runs", fake_workflow_runs)
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: calls["added"].append((pr, label)))
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: calls["removed"].append((pr, label)))
    monkeypatch.setattr(nrl, "nudge_gate", lambda repo, token, pull: None)
    assert nrl.main() == 0
    assert calls == {"added": [(42, "nightly-failure")], "removed": []}


def test_ensure_label_handles_recipe_failure_idempotently(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def existing(path, token, method="GET", payload=None):
        calls.append((method, path, payload))
        return 200, {"name": "recipe-failure"}, {}

    monkeypatch.setattr(nrl, "github", existing)
    nrl.ensure_label("o/r", "tok", nrl.RECIPE_LABEL)
    assert calls == [("GET", "/repos/o/r/labels/recipe-failure", None)]

    calls.clear()

    def missing_then_exists(path, token, method="GET", payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return 404, None, {}
        return 422, None, {}

    monkeypatch.setattr(nrl, "github", missing_then_exists)
    nrl.ensure_label("o/r", "tok", nrl.RECIPE_LABEL)
    assert calls[0] == ("GET", "/repos/o/r/labels/recipe-failure", None)
    assert calls[1][0] == "POST" and calls[1][1] == "/repos/o/r/labels"
    assert calls[1][2]["name"] == "recipe-failure"
    assert "/ci recipe" in calls[1][2]["description"]
