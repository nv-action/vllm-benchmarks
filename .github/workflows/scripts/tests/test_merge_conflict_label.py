# Copyright (c) 2026 vLLM Ascend contributors.
# Licensed under the Apache License, Version 2.0.
"""Regression tests for the merge conflict workflow."""

import urllib.error
from unittest.mock import Mock

import merge_conflict_label as bot
import pytest


def snapshot(number, mergeable, labeled=False):
    return {
        "number": number,
        "id": f"PR_{number}",
        "state": "OPEN",
        "mergeable": mergeable,
        "labels": {"nodes": [{"name": bot.LABEL}] if labeled else []},
    }


def page(prs, cursor=None):
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "nodes": prs,
                    "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
                }
            }
        }
    }


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_NAME", "releases/v1")
    monkeypatch.setattr(bot.time, "sleep", lambda _: None)
    client = Mock()
    monkeypatch.setattr(bot, "github", client)
    return client


@pytest.mark.parametrize(
    "mergeable,labeled,expected",
    [
        (False, False, [("POST", "labels", {"labels": [bot.LABEL]}), ("POST", "comments", {"body": bot.COMMENT})]),
        (False, True, []),
        (True, True, [("DELETE", "labels/merge-conflicts")]),
        (True, False, []),
    ],
)
def test_pr_update_only_checks_itself(api, monkeypatch, tmp_path, mergeable, labeled, expected):
    event = tmp_path / "event.json"
    event.write_text('{"number": 42}')
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    api.return_value = {
        "state": "open",
        "mergeable": mergeable,
        "labels": [{"name": "ci-run"}] + ([{"name": bot.LABEL}] if labeled else []),
    }
    bot.main()
    assert api.call_args_list[0].args == ("GET", "repos/o/r/pulls/42")
    assert [c.args for c in api.call_args_list[1:]] == [
        (method, f"repos/o/r/issues/42/{path}", *body) for method, path, *body in expected
    ]


def test_unknown_does_not_block_later_pages_or_clear_existing_label(api, capsys):
    unresolved = snapshot(1, "UNKNOWN", labeled=True)
    api.side_effect = [
        page([unresolved, snapshot(2, "MERGEABLE")], "next"),
        page([snapshot(3, "MERGEABLE", labeled=True)]),
        {"state": "open", "mergeable": True, "labels": [{"name": bot.LABEL}]},
        [],
        *[{"data": {"nodes": [unresolved]}} for _ in bot.RETRY_DELAYS],
    ]
    bot.main()
    calls = [c.args for c in api.call_args_list]
    assert [(c[2]["variables"]["base"], c[2]["variables"]["after"]) for c in calls[:2]] == [
        ("releases/v1", None),
        ("releases/v1", "next"),
    ]
    assert calls[3] == ("DELETE", "repos/o/r/issues/3/labels/merge-conflicts")
    assert [c[2]["variables"] for c in calls[4:]] == [{"ids": ["PR_1"]}] * len(bot.RETRY_DELAYS)
    assert "::warning::" in capsys.readouterr().out


def test_recheck_discards_stale_add_and_remove_and_retries_new_unknown(api):
    api.side_effect = [
        page([snapshot(1, "CONFLICTING"), snapshot(2, "MERGEABLE", True), snapshot(3, "CONFLICTING")]),
        {"state": "open", "mergeable": True, "labels": []},  # Rebased during the scan.
        {"state": "open", "mergeable": False, "labels": [{"name": bot.LABEL}]},
        {"state": "open", "mergeable": None, "node_id": "PR_3"},
        {"data": {"nodes": [snapshot(3, "CONFLICTING")]}},
        {"state": "open", "mergeable": False, "labels": []},
        [],
        {},
    ]
    bot.main()
    writes = [c.args[:2] for c in api.call_args_list if c.args[0] != "GET" and c.args[1] != "graphql"]
    assert writes == [("POST", "repos/o/r/issues/3/labels"), ("POST", "repos/o/r/issues/3/comments")]


def test_concurrent_remove_does_not_hide_other_api_failures(api):
    pr = {"state": "open", "mergeable": True, "labels": [{"name": bot.LABEL}]}
    api.side_effect = [pr, urllib.error.HTTPError("", 404, "Already removed", {}, None)]
    bot.reconcile("o/r", 1)
    api.side_effect = [pr, urllib.error.HTTPError("", 403, "Forbidden", {}, None)]
    with pytest.raises(urllib.error.HTTPError, match="Forbidden"):
        bot.reconcile("o/r", 1)
