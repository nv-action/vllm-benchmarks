from __future__ import annotations

import json

import nightly_result_label as nrl
import pytest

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


def test_decide_recipe_failure_success_and_untriggered() -> None:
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
    assert nrl.evaluate_recipe_state(_state(head=""), [_run()], "o/r", 42, HEAD)["keep"] is True
    cancelled = {**_run(conclusion="cancelled"), "id": 99}
    assert nrl.evaluate_recipe_state(_state(), [_run(), cancelled], "o/r", 42, HEAD)["conclusion"] == "success"
    cancelled["id"] = 101
    assert nrl.evaluate_recipe_state(_state(), [cancelled, _run()], "o/r", 42, HEAD)["conclusion"] == "cancelled"


def test_fetch_recipe_state_requires_bot_author(monkeypatch) -> None:
    body = "\n".join(
        [
            nrl.STATE_MARKER,
            f"{nrl.STATE_META_PREFIX}{json.dumps(_state('prepared'), separators=(',', ':'))}{nrl.STATE_META_SUFFIX}",
            "visible",
        ]
    )
    comments = [
        {"id": 1, "body": body.replace("prepared", "success"), "user": {"login": "alice", "type": "User"}},
        {"id": 2, "body": body, "user": {"login": "github-actions[bot]", "type": "Bot"}},
    ]
    monkeypatch.setattr(nrl, "github", lambda *a, **k: (200, comments, {}))
    assert nrl.fetch_recipe_state("o/r", "tok", 42) == (2, _state("prepared"))
    comments[1]["body"] = nrl.STATE_MARKER + "\nbad"
    with pytest.raises(ValueError, match="malformed"):
        nrl.fetch_recipe_state("o/r", "tok", 42)
    comments[:] = [comments[0]] * 100
    with pytest.raises(RuntimeError, match="truncated"):
        nrl.fetch_recipe_state("o/r", "tok", 42)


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

    def recipe_state(*args):
        assert workflow_file == "recipe_smoke.yaml", "Nightly must not read Recipe state"
        return 500, state

    monkeypatch.setattr(nrl, "fetch_recipe_state", recipe_state)
    monkeypatch.setattr(nrl, "workflow_runs", fake_runs)
    monkeypatch.setattr(nrl, "add_label", lambda repo, token, pr, label: calls["added"].append((pr, label)))
    monkeypatch.setattr(nrl, "remove_label", lambda repo, token, pr, label: calls["removed"].append((pr, label)))
    monkeypatch.setattr(nrl, "nudge_gate", lambda repo, token, pull: calls["nudged"].append(pull["number"]))
    return calls


@pytest.mark.parametrize(
    "platform, conclusion, initial, label",
    [
        ("recipe", "failure", ["nightly-failure"], "recipe-failure"),
        ("recipe", "cancelled", ["nightly-failure"], "recipe-failure"),
        ("recipe", "success", ["nightly-failure", "recipe-failure"], "recipe-failure"),
        ("a2", "success", ["nightly-failure", "recipe-failure"], "nightly-failure"),
        ("a3", "failure", [], "nightly-failure"),
    ],
)
def test_main_changes_only_its_own_label(monkeypatch, platform, conclusion, initial, label):
    run = _run(conclusion=conclusion)
    workflow_file = "recipe_smoke.yaml"
    if platform != "recipe":
        workflow_file = f"schedule_nightly_test_{platform}.yaml"
        run["display_title"] = f"Nightly-{platform.upper()} (PR) 42"
    calls = _main_setup(
        monkeypatch,
        title=run["display_title"],
        labels=initial,
        workflow_file=workflow_file,
        runs=[run],
        state=_state("prepared" if conclusion == "cancelled" else conclusion),
    )
    assert nrl.main() == 0
    expected = {"added": [], "removed": [], "nudged": [42]}
    expected["removed" if conclusion == "success" else "added"].append((42, label))
    assert calls == expected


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
