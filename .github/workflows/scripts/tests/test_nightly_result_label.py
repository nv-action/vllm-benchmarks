from __future__ import annotations

import json

import nightly_result_label as nrl

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1" * 40


def _run(request_id: str = "comment-7", sha: str = HEAD, conclusion: str = "success") -> dict:
    return {
        "display_title": f"Recipe-Smoke (PR) 42 sha={sha} req={request_id}",
        "conclusion": conclusion,
        "status": "completed",
        "created_at": "2026-01-02T00:00:00Z",
        "id": 100,
    }


def _state(state: str = "success", *, head: str = HEAD, scopes: dict | None = None) -> dict:
    return {
        "repo": "o/r",
        "pr_number": 42,
        "request": {"request_id": "comment-7", "head_sha": head, "state": state},
        "scopes": scopes or {},
    }


def test_titles_and_workflow_split() -> None:
    assert nrl.RECIPE_WORKFLOW == ("recipe_smoke.yaml", "Recipe-Smoke")
    assert nrl.RECIPE_WORKFLOW not in nrl.NIGHTLY_WORKFLOWS
    assert nrl.parse_pr_number(f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7") == 42
    assert nrl.parse_pr_number("Nightly-A2 (PR) 42 [presmoke]") == 42
    assert nrl.parse_pr_number("Recipe-Smoke (scheduled)") is None
    assert nrl.parse_recipe_run(f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7") == {
        "pr_number": 42,
        "head_sha": HEAD,
        "request_id": "comment-7",
    }


def test_decide_recipe_failure_success_and_untiggered() -> None:
    ok = {"status": "completed", "conclusion": "success"}
    fail = {"status": "completed", "conclusion": "failure"}
    assert nrl.decide({"Nightly-A2": ok, "Recipe-Smoke": fail}) == "block"
    assert nrl.decide({"Nightly-A2": ok, "Recipe-Smoke": ok}) == "clear"
    assert nrl.decide({"Nightly-A2": ok}) == "clear"
    assert nrl.decide({"Nightly-A2": ok, "Recipe-Smoke": {"status": "in_flight", "keep": True}}) == "keep"


def test_evaluate_recipe_state_binding() -> None:
    assert nrl.evaluate_recipe_state(None, [], "o/r", 42, HEAD) is None
    assert nrl.evaluate_recipe_state(None, [_run()], "o/r", 42, HEAD)["keep"] is True
    assert nrl.evaluate_recipe_state(_state("queued"), [], "o/r", 42, HEAD)["conclusion"] == "failure"
    assert nrl.evaluate_recipe_state(_state("failure"), [], "o/r", 42, HEAD)["conclusion"] == "failure"
    assert nrl.evaluate_recipe_state(_state("success"), [_run()], "o/r", 42, HEAD)["conclusion"] == "success"
    scoped = _state("success", scopes={"A|hw|v": {"status": "failure"}, "B|hw|v": {"status": "success"}})
    blocked = nrl.evaluate_recipe_state(scoped, [_run()], "o/r", 42, HEAD)
    assert blocked["conclusion"] == "failure" and blocked["failed_scopes"] == ["A|hw|v"]
    assert nrl.evaluate_recipe_state(_state("success"), [_run(request_id="comment-6")], "o/r", 42, HEAD)["keep"] is True
    assert nrl.evaluate_recipe_state(_state("success"), [_run(sha=OLD)], "o/r", 42, HEAD)["keep"] is True
    assert nrl.evaluate_recipe_state(_state("success", head=OLD), [_run(sha=OLD)], "o/r", 42, HEAD)["keep"] is True


def test_fetch_recipe_state_requires_bot_author(monkeypatch) -> None:
    body = "\n".join(
        [
            nrl.STATE_MARKER,
            f"{nrl.STATE_META_PREFIX}{json.dumps(_state('prepared'), separators=(',', ':'))}{nrl.STATE_META_SUFFIX}",
            "visible",
        ]
    )
    comments = [
        {"body": body, "user": {"login": "alice", "type": "User"}},
        {"body": body, "user": {"login": "github-actions[bot]", "type": "Bot"}},
    ]
    monkeypatch.setattr(nrl, "github", lambda *a, **k: (200, comments, {}))
    assert nrl.fetch_recipe_state("o/r", "tok", 42) == _state("prepared")


def test_workflow_runs_marks_truncated_history(monkeypatch) -> None:
    batch = [{"created_at": "2026-01-02T00:00:00Z", "id": i} for i in range(100)]
    monkeypatch.setattr(nrl, "github", lambda *a, **k: (200, {"workflow_runs": batch}, {}))
    runs, truncated = nrl.workflow_runs("o/r", "tok", "recipe_smoke.yaml", "2026-01-01T00:00:00Z")
    assert len(runs) == 1000 and truncated is True


def _main_setup(monkeypatch, *, title: str, labels: list[str], workflow_file: str, runs: list[dict], state=None):
    calls: dict[str, list] = {"added": [], "removed": [], "nudged": []}

    def fake_github(path, token, method="GET", payload=None):
        if path == "/repos/o/r/pulls/42":
            return 200, {"number": 42, "state": "open", "created_at": "2026-01-01T00:00:00Z", "head": {"sha": HEAD}}, {}
        if path.startswith("/repos/o/r/issues/42/labels"):
            return 200, [{"name": name} for name in labels], {}
        raise AssertionError(f"unexpected github call {path}")

    def fake_runs(repo, token, requested_file, created_before):
        return (runs, False) if requested_file == workflow_file else ([], False)

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("DISPLAY_TITLE", title)
    monkeypatch.setattr(nrl, "github", fake_github)
    monkeypatch.setattr(nrl, "fetch_recipe_state", lambda *a: state)
    monkeypatch.setattr(nrl, "workflow_runs", fake_runs)
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: calls["added"].append((pr, label)))
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: calls["removed"].append((pr, label)))
    monkeypatch.setattr(nrl, "nudge_gate", lambda repo, token, pull: calls["nudged"].append(pull["number"]))
    return calls


def test_main_recipe_failure_blocks_and_preserves_nightly_label(monkeypatch) -> None:
    calls = _main_setup(
        monkeypatch,
        title=f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7",
        labels=["nightly-failure"],
        workflow_file="recipe_smoke.yaml",
        runs=[_run(conclusion="failure")],
        state=_state("failure"),
    )
    assert nrl.main() == 0
    assert calls == {"added": [(42, "recipe-failure")], "removed": [], "nudged": [42]}


def test_main_recipe_success_clears_only_recipe_label(monkeypatch) -> None:
    calls = _main_setup(
        monkeypatch,
        title=f"Recipe-Smoke (PR) 42 sha={HEAD} req=comment-7",
        labels=["nightly-failure", "recipe-failure"],
        workflow_file="recipe_smoke.yaml",
        runs=[_run(conclusion="success")],
        state=_state("success"),
    )
    assert nrl.main() == 0
    assert calls == {"added": [], "removed": [(42, "recipe-failure")], "nudged": [42]}


def test_main_nightly_success_clears_only_nightly_label(monkeypatch) -> None:
    nightly_run = {
        "display_title": "Nightly-A2 (PR) 42",
        "conclusion": "success",
        "status": "completed",
        "created_at": "2026-01-02T00:00:00Z",
        "id": 50,
    }
    calls = _main_setup(
        monkeypatch,
        title="Nightly-A2 (PR) 42",
        labels=["nightly-failure", "recipe-failure"],
        workflow_file="schedule_nightly_test_a2.yaml",
        runs=[nightly_run],
    )
    monkeypatch.setattr(
        nrl, "fetch_recipe_state", lambda *a: (_ for _ in ()).throw(AssertionError("must not read recipe state"))
    )
    assert nrl.main() == 0
    assert calls == {"added": [], "removed": [(42, "nightly-failure")], "nudged": [42]}


def test_main_nightly_failure_adds_only_nightly_label(monkeypatch) -> None:
    nightly_run = {
        "display_title": "Nightly-A3 (PR) 42",
        "conclusion": "failure",
        "status": "completed",
        "created_at": "2026-01-02T00:00:00Z",
        "id": 51,
    }
    calls = _main_setup(
        monkeypatch,
        title="Nightly-A3 (PR) 42",
        labels=[],
        workflow_file="schedule_nightly_test_a3.yaml",
        runs=[nightly_run],
    )
    assert nrl.main() == 0
    assert calls == {"added": [(42, "nightly-failure")], "removed": [], "nudged": [42]}


def test_ensure_label_recipe_failure_is_idempotent(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def github(path, token, method="GET", payload=None):
        calls.append((method, path, payload))
        return (201, {"name": "recipe-failure"}, {}) if len(calls) == 1 else (422, None, {})

    monkeypatch.setattr(nrl, "github", github)
    nrl.ensure_label("o/r", "tok", nrl.RECIPE_LABEL)
    assert calls == [
        (
            "POST",
            "/repos/o/r/labels",
            {"name": "recipe-failure", "color": "d73a4a", "description": nrl.LABEL_DESCRIPTIONS["recipe-failure"]},
        )
    ]
    nrl.ensure_label("o/r", "tok", nrl.RECIPE_LABEL)
    assert len(calls) == 2 and [call[0] for call in calls] == ["POST", "POST"]
