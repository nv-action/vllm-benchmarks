# Copyright (c) 2026 vLLM Ascend contributors. Apache-2.0.
"""Local tests for the AI Review workflow. Run with pytest -q .github/workflows/scripts/test_ai_review.py."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import ai_review as ai
import pytest
import yaml


def result(**changes):
    payload = dict(
        summary="Review complete.",
        findings=[],
        updates=[],
        responses=[],
    )
    return payload | changes


def finding(line=1, severity="MUST-FIX"):
    return dict(
        path="feature.py",
        line=line,
        rule="general",
        severity=severity,
        title="Empty input raises an error",
        body="Indexing the first item raises IndexError on empty input.",
        suggestion="Return early when the input is empty.",
    )


@pytest.fixture(scope="session")
def history(tmp_path_factory):
    """A two-commit PR, a later push and a divergent main branch, all in a local repository."""
    repo = tmp_path_factory.mktemp("review-repo")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    def commit(path, content):
        (repo / path).write_text(content)
        git("add", path)
        git("commit", "-qm", path)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Local Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "commit.gpgsign", "false")
    upstream = commit("README.md", "Run the installer.\n")
    commit("AGENTS.md", "Development notes at the reviewed revision.\n")
    (repo / ".github").mkdir()
    commit(".github/vllm-main-verified.commit", upstream + "\n")
    common = commit(".github/vllm-release-tag.commit", "v0.test\n")
    git("checkout", "-qb", "feature")
    commit("feature.py", "def first():\n    return 1\n")
    head = commit("second.py", "second_change = 2\n")
    next_head = commit("third.py", "followup_change = 3\n")
    git("checkout", "-q", "main")
    base = commit("base_only.py", "base_only_change = 3\n")
    git("checkout", "-qb", "rebased", base)
    git("cherry-pick", f"{common}..{head}")
    rebased = git("rev-parse", "HEAD")
    rebased_update = commit("second.py", "second_change = 4\n")
    git("checkout", "-qb", "overlap", head)
    overlap = commit("base_only.py", "resolved_value = 4\n")
    git("checkout", "-qb", "overlap-rebased", rebased)
    overlap_rebased = commit("base_only.py", "resolved_value = 4\n")
    git("checkout", "-qb", "squashed", common)
    git("merge", "--squash", head)
    git("commit", "-qm", "Squash changes without modifying the tree")
    squashed = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("remote", "add", "origin", str(repo))

    kb = repo / ".github/agent-review"
    shutil.copytree(Path(__file__).resolve().parents[2] / "agent-review", kb)
    (kb / "allowlist.txt").write_text("maintainer  # pilot reviewer\npilot-triager\n")
    (repo / "AGENTS.md").write_text("Development notes from the trusted checkout.\n")
    git("add", ".github/agent-review", "AGENTS.md")
    git("commit", "-qm", "Add trusted review instructions")
    kb_commit = git("rev-parse", "HEAD")
    commit("README.md", "Run the updated installer.\n")
    return SimpleNamespace(
        repo=repo,
        common=common,
        kb_commit=kb_commit,
        upstream=upstream,
        rebased=rebased,
        rebased_update=rebased_update,
        overlap=overlap,
        overlap_rebased=overlap_rebased,
        squashed=squashed,
        base=base,
        head=head,
        next_head=next_head,
    )


class PullRequest:
    """GitHub records shared across CLI phases. IDs distinguish users, summaries and inline findings."""

    def __init__(self, history):
        self.upstream = history.upstream
        self.pull = dict(
            number=7,
            node_id="PR_7",
            title="Change two features",
            body=None,
            state="open",
            user={"login": "author"},
            base={"sha": history.base, "ref": "main"},
            head={"sha": history.head},
        )
        self.labels = {"ai-review"}
        self.comments = {}
        self.inline = {}
        self.next_issue_id = 100
        self.next_inline_id = 500
        self.writes = []
        self.statuses = []
        self.resolved = []
        self.deleted_reviews = []

    def post(self, body, user_id=1):
        number = self.next_issue_id
        self.next_issue_id += 1
        self.comments[number] = self.comment_record(number, body, user_id, "issuecomment-")
        return self.comments[number]

    @staticmethod
    def comment_record(number, body, user_id, anchor):
        return {
            "id": number,
            "body": body,
            "user": {"id": user_id, "login": "publisher" if user_id == 1 else "developer", "type": "User"},
            "html_url": f"https://github.com/example/project/pull/7#{anchor}{number}",
            "created_at": "2026-01-01T12:00:00Z",
            "updated_at": "2026-01-01T12:00:00Z",
        }

    def review_comment(self, body, *, user_id=1, **fields):
        number = self.next_inline_id
        self.next_inline_id += 1
        comment = self.comment_record(number, body, user_id, "discussion_r") | fields
        self.inline[number] = comment | {"node_id": f"comment-{number}"}
        return self.inline[number]

    def command(self, body="/ai-review", actor="maintainer", kind="User"):
        comment = self.post(body, user_id=2)
        return dict(issue={"number": 7}, comment=comment.copy(), sender={"login": actor, "type": kind})

    def label_event(self, action="labeled", actor="maintainer"):
        return dict(
            action=action, pull_request={"number": 7, "head": self.pull["head"].copy()}, sender={"login": actor}
        )

    def summaries(self):
        return [c for c in self.comments.values() if c["user"]["id"] == 1 and c["body"].startswith(ai.SUMMARY_MARKER)]

    def visible_summary(self):
        return self.summaries()[-1]["body"].split(ai.STATE_DATA_MARKER)[0]

    def state(self):
        data = self.summaries()[-1]["body"].split(ai.STATE_DATA_MARKER)[-1].removesuffix("\n-->")
        return json.loads(data)

    def api(self, endpoint, *args, payload=None):
        path = endpoint.removeprefix("repos/example/project/")
        if payload is not None and "body" in payload:
            self.writes.append(path)
        if path == "repos/vllm-project/vllm/commits/v0.test":
            return {"sha": self.upstream}
        if path == "graphql":
            values = payload["variables"]["input"]
            name = payload["query"].split("{ ", 1)[1].split("(", 1)[0]
            self.writes.append(name)
            if name == "addPullRequestReview":
                data = {"pullRequestReview": {"id": "review-1"}}
            elif name == "addPullRequestReviewThread":
                root = self.review_comment(values["body"])
                data = {
                    "thread": {
                        "id": f"thread-{root['id']}",
                        "comments": {
                            "nodes": [
                                {"fullDatabaseId": str(root["id"]), "url": root["html_url"], "body": root["body"]}
                            ]
                        },
                    }
                }
            elif name == "submitPullRequestReview":
                assert "body" not in values
                data = {"pullRequestReview": {"id": "review-1", "url": "review-url", "state": "COMMENTED"}}
            elif name == "deletePullRequestReview":
                self.deleted_reviews.append(values["pullRequestReviewId"])
                data = {"clientMutationId": "deleted"}
            elif name == "resolveReviewThread":
                self.resolved.append(values["threadId"])
                data = {"thread": {"id": values["threadId"]}}
            else:
                pytest.fail(f"Unexpected mutation: {name}")
            return {"data": {name: data}}
        if path == "user":
            return {"id": 1}
        if path == "pulls/7":
            return self.pull | {"labels": [{"name": name} for name in self.labels]}
        if path in ("issues/7/comments?per_page=100", "pulls/7/comments?per_page=100"):
            assert args == ("--paginate", "--slurp")
            comments = list((self.comments if path.startswith("issues/") else self.inline).values())
            return [comments[i : i + 100] for i in range(0, len(comments), 100)]
        if path == "issues/7/comments":
            return self.post(payload["body"])
        if path == "pulls/7/comments":
            return self.review_comment(**payload)
        if path.startswith("pulls/7/comments/") and path.endswith("/replies"):
            parent = int(path.split("/")[-2])
            assert parent in self.inline
            return self.review_comment(payload["body"], in_reply_to_id=parent)
        if path.startswith(("issues/comments/", "pulls/comments/")):
            records = self.comments if path.startswith("issues/") else self.inline
            cid = int(path.split("/")[-1])
            if args == ("--method", "DELETE"):
                del records[cid]
                return None
            record = records[cid]
            if payload is not None:
                assert args == ("--method", "PATCH")
                record.update(payload)
            return record.copy()
        if path.startswith("issues/7/labels/"):
            assert args == ("--method", "DELETE")
            self.labels.remove(path.split("/")[-1])
        elif path == "issues/7/labels":
            self.labels.update(payload["labels"])
        elif path.startswith("statuses/"):
            self.statuses.append((path.split("/")[-1], payload["state"]))
        else:
            pytest.fail(f"Unexpected GitHub request: {endpoint}")


@pytest.fixture
def pr(history, monkeypatch):
    pull = PullRequest(history)
    monkeypatch.setattr(ai, "gh", pull.api)
    return pull


@pytest.fixture
def phase(tmp_path, history, pr, monkeypatch):
    """Run both workflow entry points with the event, outputs and artifact directory Actions would supply."""
    event_path = tmp_path / "event.json"
    outputs_path = tmp_path / "outputs"
    for key, value in {
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "example/project",
        "GITHUB_RUN_ID": "101",
        "GITHUB_SHA": history.head,
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKSPACE": str(history.repo),
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_OUTPUT": str(outputs_path),
        "RUNNER_TEMP": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)

    def invoke(name, event, run_id=101):
        monkeypatch.setenv("GITHUB_RUN_ID", str(run_id))
        monkeypatch.setattr(sys, "argv", ["ai_review.py", name])
        outputs_path.write_text("")
        event_path.write_text(json.dumps(event))
        ai.main()
        if name == "authorize":
            output = outputs_path.read_text()
            if output:
                request = json.loads(output.removeprefix("request="))
                monkeypatch.setenv("AI_REVIEW_REQUEST", json.dumps(request))
                return request
        else:
            return tmp_path / "ai-review" / f"{run_id}-1"

    return invoke


@pytest.fixture
def agent(history, monkeypatch):
    """Use local PR sources and model responses while exercising the publication flow."""

    def context(repo, output, sources, pull, state, interactions):
        directory = output / "context"
        directory.mkdir()
        ai.dump_json(directory / "interactions.json", interactions)
        head_dir = sources / "head"
        ai.git(repo, "worktree", "add", "--detach", str(head_dir), pull["head"]["sha"])
        (head_dir / "feature.py").write_text("old = 1\n")
        (directory / "raw.diff").write_text(
            "diff --git a/feature.py b/feature.py\n+++ b/feature.py\n@@ -0,0 +1 @@\n+old = 1\n"
        )
        snapshot = {
            "repo_base": pull["base"]["sha"],
            "pr_base": history.common,
            "pr_head": pull["head"]["sha"],
            "knowledge_base_revision": history.head,
            "doc_rule_revision": ai.DOC_RULE_REVISION,
        }
        return {
            "snapshots": {"current": snapshot},
            "repository": {"path": str(history.repo), "head_worktree": str(head_dir)},
            "code": {"pr": {"raw_diff": "raw.diff", "changed_files": [{"path": "feature.py", "status": "A"}]}},
            "knowledge_base": {"rule_index": []},
        }

    plan = {"pr_intent": "Test", "round_context": "Test", "focus_reply": "", "groups": [{"scope": "test"}]}
    reporter = Mock(return_value=result())
    monkeypatch.setattr(ai, "collect_context", context)
    monkeypatch.setattr(ai, "run_preprocessor", Mock(return_value=plan))
    monkeypatch.setattr(ai, "run_reviewers", Mock(return_value=("direct", [{"group_id": "G1"}])))
    monkeypatch.setattr(ai, "run_reporter", reporter)
    return reporter


# --- Authorization, lightweight actions, restart and clean ---


@pytest.mark.parametrize(
    "command,actor,kind,expected",
    [
        ("/ai-review", "pilot-triager", "User", "/ai-review"),
        ("/ai-review inspect 310P", "author", "User", "/ai-review"),
        ("/ai-review", "unlisted", "User", None),
        ("/ai-review-restart", "maintainer", "User", "/ai-review-restart"),
        ("/ai-review-restart focus", "pilot-triager", "User", "/ai-review-restart"),
        ("/ai-review-restart", "author", "User", None),
        ("/ai-review-restart", "maintainer", "Bot", None),
        ("/ai-review-waive F001 reason", "maintainer", "User", None),  # handled inline in authorize
        ("/ai-review-clean", "maintainer", "User", None),  # handled inline in authorize
        ("/ai-review-stop", "maintainer", "User", None),
        ("/ai-reviewer", "maintainer", "User", None),
    ],
)
def test_command_permissions(pr, phase, command, actor, kind, expected):
    request = phase("authorize", pr.command(command, actor, kind))
    assert (request["command"] if request else None) == expected


def test_label_permissions_unlabel_and_push_revoke(pr, phase, history):
    assert phase("authorize", pr.label_event(actor="author")) is None
    assert not pr.labels
    pr.labels.update({"ai-review", "ai-review-passed"})
    assert phase("authorize", pr.label_event("synchronize", "author")) is None
    assert pr.labels == {"ai-review"}

    pr.labels.add("ai-review-passed")
    pr.labels.remove("ai-review")
    assert phase("authorize", pr.label_event("unlabeled", "maintainer")) is None
    assert not pr.labels
    assert pr.statuses[-1] == (history.head, "error")


def test_relabeling_with_existing_summary_only_resets_budget(pr, phase, agent):
    first = pr.label_event()
    assert phase("authorize", first)["command"] == "labeled"
    agent.return_value = result(findings=[finding()])
    phase("review", first)
    assert pr.state()["round_total"] == 1 and pr.state()["budget_used"] == 1

    # Reapplying ai-review with an existing summary resets budget_used directly in authorize.
    assert phase("authorize", pr.label_event(), 102) is None
    assert agent.call_count == 1
    assert pr.state()["round_total"] == 1 and pr.state()["budget_used"] == 0
    assert len(pr.state()["findings"]) == 1

    # Next review round continues from R2 without colliding with R1.
    cmd = pr.command(actor="author")
    assert phase("authorize", cmd, 103)["command"] == "/ai-review"
    agent.return_value = result()
    phase("review", cmd, 103)
    assert pr.state()["round_total"] == 2 and pr.state()["budget_used"] == 1
    assert [row["label"] for row in pr.state()["round_history"]] == ["R1", "R2"]


def test_waive_runs_in_authorize_without_commit_check(pr, phase, agent, history):
    start = pr.label_event()
    phase("authorize", start)
    agent.return_value = result(findings=[finding()])
    phase("review", start)

    # Empty reason is rejected immediately in authorize.
    missing_reason = pr.command("/ai-review-waive F001", actor="author")
    assert phase("authorize", missing_reason, 102) is None
    assert "Waiver rejected" in pr.comments[missing_reason["comment"]["id"]]["body"]
    assert pr.state()["findings"][0]["status"] == "open"

    # Cross-commit waiver updates finding, thread and summary, without granting ai-review-passed to unreviewed head.
    pr.pull["head"]["sha"] = history.next_head
    statuses_before = list(pr.statuses)
    cross_waive = pr.command("/ai-review-waive all accepted across commits", actor="author")
    assert phase("authorize", cross_waive, 103) is None
    assert agent.call_count == 1
    assert "Waiver applied" in pr.comments[cross_waive["comment"]["id"]]["body"]
    assert pr.state()["findings"][0]["status"] == "waived"
    assert pr.state()["findings"][0]["waived_by"] == "author"
    assert pr.resolved == [pr.state()["findings"][0]["thread_id"]]
    assert "ai-review-passed" not in pr.labels and pr.statuses == statuses_before

    # On the reviewed head, waiving the last MUST-FIX applies ai-review-passed and success status.
    next_round = pr.command(actor="author")
    phase("authorize", next_round, 104)
    agent.return_value = result(findings=[finding()])
    phase("review", next_round, 104)
    same_head_waive = pr.command("/ai-review-waive F002 accepted on reviewed head", actor="author")
    assert phase("authorize", same_head_waive, 105) is None
    assert pr.state()["findings"][1]["status"] == "waived"
    assert "ai-review-passed" in pr.labels and pr.statuses[-1] == (history.next_head, "success")


def test_restart_starts_fresh_session_with_new_summary(pr, phase, agent):
    start = pr.label_event()
    phase("authorize", start)
    agent.return_value = result(findings=[finding()])
    phase("review", start)
    assert len(pr.summaries()) == 1 and pr.state()["round_total"] == 1

    # Author cannot run restart; allowlisted operator can.
    denied = pr.command("/ai-review-restart", actor="author")
    assert phase("authorize", denied, 102) is None
    assert "Permission denied" in pr.comments[denied["comment"]["id"]]["body"]

    restart = pr.command("/ai-review-restart check everything", actor="maintainer")
    assert phase("authorize", restart, 103)["command"] == "/ai-review-restart"
    agent.return_value = result(summary="Fresh round.")
    phase("review", restart, 103)
    assert len(pr.summaries()) == 2
    assert pr.state()["round_total"] == 1 and pr.state()["budget_used"] == 1
    assert pr.state()["findings"] == [] and pr.state()["last_review"]["summary"] == "Fresh round."


def test_clean_removes_all_ai_review_comments_and_preserves_other_comments(pr, phase, agent):
    other_bot = pr.post("CI matrix passed", user_id=1)
    user_note = pr.post("Human discussion", user_id=2)
    other_inline = pr.review_comment("Human inline note", user_id=2)

    start = pr.label_event()
    phase("authorize", start)
    agent.return_value = result(findings=[finding()])
    phase("review", start)
    ai_root = next(c for c in pr.inline.values() if c["body"].startswith(ai.FINDING_MARKER))
    pr.review_comment("Author reply", user_id=2, in_reply_to_id=ai_root["id"])
    pr.labels.add("ai-review-passed")

    # Non-allowlisted user cannot clean.
    denied = pr.command("/ai-review-clean", actor="author")
    assert phase("authorize", denied, 102) is None
    assert "Permission denied" in pr.comments[denied["comment"]["id"]]["body"]

    # Works even after removing ai-review label.
    pr.labels.remove("ai-review")
    clean = pr.command("/ai-review-clean", actor="maintainer")
    assert phase("authorize", clean, 103) is None
    assert not pr.summaries()
    assert not any(c["body"].startswith(ai.MARKER_PREFIX) for c in pr.comments.values())
    assert other_bot["id"] in pr.comments and user_note["id"] in pr.comments
    assert list(pr.inline.keys()) == [other_inline["id"]]
    assert "ai-review-passed" not in pr.labels
    assert "Removed 2 issue comment(s) and 2 review comment(s)." in pr.comments[clean["comment"]["id"]]["body"]


# --- Publish flow, head check, and thread conversations ---


def test_first_summary_precedes_findings_after_inference(pr, phase, agent, history):
    event = pr.label_event()
    assert phase("authorize", event)
    [guide] = pr.comments.values()
    assert guide["body"].startswith(ai.GUIDE_MARKER)

    def finish(manifest, plan, notes, interactions, output):
        assert not pr.summaries() and not pr.inline
        assert pr.statuses == [(history.head, "pending")]
        return result(findings=[dict(finding(), replacement={"start_line": 1, "code": "new = 1"})])

    agent.side_effect = finish
    directory = phase("review", event)
    [summary] = pr.summaries()
    [root] = pr.inline.values()
    assert pr.writes == [
        "issues/7/comments",
        "issues/7/comments",
        "addPullRequestReview",
        "addPullRequestReviewThread",
        "submitPullRequestReview",
        f"issues/comments/{summary['id']}",
        f"issues/comments/{guide['id']}",
    ]
    assert "| ID | Severity | Title | Location |" in pr.visible_summary()
    assert "Review complete." not in pr.visible_summary()
    assert f"[R1](https://github.com/example/project/pull/7#issuecomment-{guide['id']})" in pr.visible_summary()
    assert "(https://github.com/example/project/pull/7#discussion_r" in pr.visible_summary()
    assert root["body"].startswith(f"{ai.FINDING_MARKER}\n![MUST-FIX](")
    assert "**F001 · Empty input raises an error**" in root["body"]
    assert "```suggestion\nnew = 1\n```" in root["body"]
    assert "replacement" not in pr.state()["findings"][0]
    guide_body = pr.comments[guide["id"]]["body"]
    assert "**AI Review · Round 1 completed" in guide_body and "[View run](" in guide_body
    assert "<details>\n<summary>Round 1 summary</summary>\n\nReview complete.\n</details>" in guide_body
    assert pr.statuses[-1] == (history.head, "failure")
    assert json.loads((directory / "state.json").read_text()) == pr.state()


def test_first_summary_without_findings_is_published_once(pr, phase, agent, history, tmp_path):
    event = pr.label_event()
    phase("authorize", event)
    output = phase("review", event)
    assert pr.writes.count("issues/7/comments") == 2  # guide and final board
    assert "addPullRequestReview" not in pr.writes
    assert "Review passed" in pr.visible_summary() and "ai-review-passed" in pr.labels
    head = Path(agent.call_args.args[0]["repository"]["head_worktree"]).resolve()
    assert not head.is_relative_to(tmp_path.resolve())
    assert not head.parent.exists()
    assert str(head) not in ai.git(history.repo, "worktree", "list", "--porcelain")
    assert (output / "state.json").is_file()


def test_failed_agent_saves_no_first_summary(pr, phase, agent, history):
    event = pr.label_event()
    phase("authorize", event)
    agent.side_effect = RuntimeError("model failed")
    with pytest.raises(RuntimeError, match="model failed"):
        phase("review", event)
    assert not pr.summaries() and not pr.inline
    assert "Run failed" in next(iter(pr.comments.values()))["body"]
    assert pr.statuses == [(history.head, "pending"), (history.head, "error")]
    head = Path(agent.call_args.args[0]["repository"]["head_worktree"]).resolve()
    assert not head.parent.exists()
    assert str(head) not in ai.git(history.repo, "worktree", "list", "--porcelain")


def test_failed_batch_review_cleans_up_placeholder(pr, phase, agent, monkeypatch):
    event = pr.label_event()
    phase("authorize", event)
    agent.return_value = result(findings=[finding()])
    original = pr.api

    def fail_thread(endpoint, *args, payload=None):
        if endpoint == "graphql" and "addPullRequestReviewThread" in payload["query"]:
            raise RuntimeError("graphql failed")
        return original(endpoint, *args, payload=payload)

    monkeypatch.setattr(ai, "gh", fail_thread)
    with pytest.raises(RuntimeError, match="graphql failed"):
        phase("review", event)
    assert not pr.summaries() and pr.deleted_reviews == ["review-1"]


@pytest.mark.parametrize("change", ["pushed", "unlabeled", "closed", "retargeted"])
def test_pr_change_during_inference_discards_round(pr, phase, agent, history, change):
    start = pr.label_event()
    phase("authorize", start)

    def mutate(manifest, plan, notes, interactions, output):
        if change == "pushed":
            pr.pull["head"]["sha"] = history.next_head
        elif change == "unlabeled":
            pr.labels.clear()
        elif change == "closed":
            pr.pull["state"] = "closed"
        else:
            pr.pull["base"]["ref"] = "releases/v0.29.0"
        return result()

    agent.side_effect = mutate
    phase("review", start)
    assert not pr.summaries() and not pr.inline and "ai-review-passed" not in pr.labels
    assert pr.statuses[-1] == (history.head, "error")


def test_advancing_base_sha_during_inference_still_publishes(pr, phase, agent, history):
    start = pr.label_event()
    phase("authorize", start)

    def main_advances(manifest, plan, notes, interactions, output):
        pr.pull["base"]["sha"] = history.kb_commit
        return result()

    agent.side_effect = main_advances
    phase("review", start)
    assert len(pr.summaries()) == 1 and "ai-review-passed" in pr.labels
    assert pr.statuses[-1] == (history.head, "success")


def test_thread_conversation_context_and_new_replies_after_bot(pr, phase, agent):
    event = pr.label_event()
    phase("authorize", event)
    agent.return_value = result(findings=[finding()])
    phase("review", event)
    [root] = pr.inline.values()
    first_reply = pr.review_comment("Please check the guard.", user_id=2, in_reply_to_id=root["id"])
    key = f"review:{first_reply['id']}"

    second = pr.command(actor="author")
    assert phase("authorize", second, 102)

    def answer(manifest, plan, notes, interactions, output):
        saved = json.loads((output / "context/interactions.json").read_text())
        f = saved["findings"][0]
        assert [c["key"] for c in f["thread"]] == [key]
        assert [c["key"] for c in f["pending_comments"]] == [key]
        return result(
            updates=[{"id": "F001", "status": "resolved", "evidence": "The guard now returns early."}],
            responses=[{"finding_id": "F001", "comment_key": key, "body": "I verified the early return."}],
        )

    agent.side_effect = answer
    phase("review", second, 102)
    [bot_reply] = [c for c in pr.inline.values() if c["user"]["id"] == 1 and c.get("in_reply_to_id") == root["id"]]
    assert bot_reply["body"].startswith(f"**R2** · `{pr.pull['head']['sha'][:12]}` · Resolved\n\n> Re:")
    assert "###" not in bot_reply["body"]
    assert "The guard now returns early." not in bot_reply["body"]
    assert "I verified the early return." in bot_reply["body"]

    # Editing an already-answered reply does not re-queue it; only replies after the bot's reply are pending.
    first_reply["body"] = "Edited old comment."
    after_edit = ai.collect_interactions("repos/example/project", 7, pr.state(), 1)
    assert after_edit["findings"][0]["pending_comments"] == []
    assert [c["role"] for c in after_edit["findings"][0]["thread"]] == ["human", "bot"]

    followup = pr.review_comment("Follow-up question.", user_id=2, in_reply_to_id=root["id"])
    after_followup = ai.collect_interactions("repos/example/project", 7, pr.state(), 1)
    assert [c["id"] for c in after_followup["findings"][0]["pending_comments"]] == [followup["id"]]
    assert [c["role"] for c in after_followup["findings"][0]["thread"]] == ["human", "bot", "human"]


def test_code_only_recheck_renders_actionable_disposition(pr, phase, agent):
    start = pr.label_event()
    phase("authorize", start)
    agent.return_value = result(findings=[finding()])
    phase("review", start)
    [root] = pr.inline.values()

    r2 = pr.command(actor="author")
    phase("authorize", r2, 102)
    agent.return_value = result(
        updates=[{"id": "F001", "status": "open", "evidence": "The guard still misses the empty branch."}]
    )
    phase("review", r2, 102)
    r2_reply = [c for c in pr.inline.values() if c.get("in_reply_to_id") == root["id"]][-1]["body"]
    assert r2_reply.startswith(f"**R2** · `{pr.pull['head']['sha'][:12]}` · Kept open · ![MUST-FIX](")
    assert "The guard still misses the empty branch." in r2_reply

    r3 = pr.command(actor="author")
    phase("authorize", r3, 103)
    agent.return_value = result(
        updates=[{"id": "F001", "status": "open", "severity": "SHOULD-FIX", "evidence": "Impact is now non-blocking."}]
    )
    phase("review", r3, 103)
    r3_reply = [c for c in pr.inline.values() if c.get("in_reply_to_id") == root["id"]][-1]["body"]
    assert "Severity updated · ![MUST-FIX](" in r3_reply and "→ ![SHOULD-FIX](" in r3_reply
    assert "Impact is now non-blocking." in r3_reply


def test_focus_reply_stays_on_the_command(pr, phase, agent, monkeypatch):
    start = pr.label_event()
    phase("authorize", start)
    phase("review", start)
    event = pr.command("/ai-review 再看一下 310P", actor="author")
    cmd = event["comment"]
    phase("authorize", event, 102)

    def plan_stage(manifest, output):
        inputs = json.loads((output / "context/interactions.json").read_text())
        assert inputs["operator_note"] == {"actor": "author", "body": "再看一下 310P", "url": cmd["html_url"]}
        return {"focus_reply": "已安排复核 310P 的分支。", "groups": [{"scope": "310P"}], "round_context": "Follow-up"}

    def review_stage(manifest, plan, output):
        planned = pr.comments[cmd["id"]]["body"]
        assert "已安排复核" in planned and "[View run](" in planned
        return "direct", [{"group_id": "G1"}]

    monkeypatch.setattr(ai, "run_preprocessor", plan_stage)
    monkeypatch.setattr(ai, "run_reviewers", review_stage)
    phase("review", event, 102)
    receipt = pr.comments[cmd["id"]]["body"]
    assert receipt.startswith(cmd["body"]) and "**AI Review · Round 2 completed" in receipt
    assert "[View summary](" in receipt and "[View run](" in receipt
    assert "<details>\n<summary>Round 2 summary</summary>\n\nReview complete.\n</details>" in receipt
    assert receipt.count("已安排复核") == 1
    assert f"[R2]({cmd['html_url']})" in pr.visible_summary()
    assert "已安排复核" not in pr.visible_summary() and "Review complete." not in pr.visible_summary()


# --- Code context, snapshots, stages and validation ---


@pytest.mark.parametrize(
    "path,expected",
    [
        ("vllm_ascend/ops/tilelang/docs/example.md", {"doc-quality", "tilelang"}),
        ("vllm_ascend/ops/tilelang/ascend_jit_warmup.py", {"tilelang"}),
        ("vllm_ascend/model_executor/warmup/kernel_warmup.py", {"tilelang"}),
        ("tests/ut/ops/tilelang/test_rms_norm.py", {"ci", "triton", "tilelang"}),
        ("tests/ut/model_executor/warmup/test_ascend_tilelang_jit_warmup.py", {"ci", "tilelang"}),
        ("tests/e2e/pull_request/one_card/test_tilelang_integration.py", {"ci", "tilelang"}),
        ("tests/e2e/nightly/single_node/ops/tilelang/test_example.py", {"ci", "tilelang"}),
    ],
)
def test_tilelang_path_routing(history, path, expected):
    registry = yaml.safe_load((history.repo / ".github/agent-review/domains.yaml").read_text())
    assert set(ai.matching_domains(registry["domains"], [path])) == expected


@pytest.mark.parametrize(
    "previous_head,revision,strategy,previous_kb,previous_doc_rules,required_paths",
    [
        ("head", "head", "unchanged", "kb_commit", ai.DOC_RULE_REVISION, []),
        ("head", "next_head", "direct", "kb_commit", ai.DOC_RULE_REVISION, ["third.py"]),
        ("head", "next_head", "direct", "base", "previous-doc-rules", ["feature.py", "second.py", "third.py"]),
        ("head", "squashed", "unchanged", "kb_commit", ai.DOC_RULE_REVISION, []),
        ("head", "rebased", "baseline_changed", "kb_commit", ai.DOC_RULE_REVISION, []),
        ("head", "rebased_update", "baseline_changed", "kb_commit", ai.DOC_RULE_REVISION, ["second.py"]),
        ("overlap", "overlap_rebased", "baseline_changed", "kb_commit", ai.DOC_RULE_REVISION, ["base_only.py"]),
        ("next_head", "rebased", "baseline_changed", "kb_commit", ai.DOC_RULE_REVISION, []),
        ("common", "base", "baseline_changed", "kb_commit", ai.DOC_RULE_REVISION, []),
    ],
)
def test_compare_with_last_published_snapshot(
    history,
    tmp_path,
    tmp_path_factory,
    monkeypatch,
    previous_head,
    revision,
    strategy,
    previous_kb,
    previous_doc_rules,
    required_paths,
):
    """Test incremental scope, rebase and rule-revision planning without requiring difft or tree-sitter."""
    git = ai.git

    def local_git(repo, *args):
        args = [
            history.repo.as_uri() if value == "https://github.com/vllm-project/vllm.git" else value for value in args
        ]
        return git(repo, *args)

    monkeypatch.setattr(ai, "git", local_git)
    monkeypatch.setattr(ai, "write_structural_diff", lambda repo, old, new, dest: dest.write_text(""))
    monkeypatch.setattr(ai, "extract_python_symbols", lambda repo, files, old, new, gaps: [])
    state = ai.empty_state()
    pull = PullRequest(history).pull
    pull["head"]["sha"] = getattr(history, previous_head)
    interactions = {
        "findings": [{"id": "F001", "status": "resolved", "path": "feature.py", "pending_comments": []}],
        "required_finding_ids": [],
    }
    sources = tmp_path_factory.mktemp("sources")
    first = ai.collect_context(history.repo, tmp_path / "first", sources, pull, state, interactions)
    assert Path(first["repository"]["head_worktree"]) == sources / "head"
    assert ai.git(Path(first["repository"]["upstream_path"]), "rev-parse", "HEAD").strip() == history.upstream
    assert first["required_paths"] == sorted(entry["path"] for entry in first["code"]["pr"]["changed_files"])
    if previous_head == "common":
        empty_plan = {"pr_intent": "Empty diff", "round_context": "First round", "inherited_scope": "", "groups": []}
        ai.check_plan(empty_plan, first, {**interactions, "last_published_review": {}})
    kb = first["knowledge_base"]
    assert (Path(kb["path"]) / kb["architecture"]).is_file()
    assert (Path(kb["path"]) / "context/AGENTS.md").read_text() == "Development notes from the trusted checkout.\n"
    snapshot = dict(first["snapshots"]["current"])
    snapshot["knowledge_base_revision"] = getattr(history, previous_kb)
    snapshot["doc_rule_revision"] = previous_doc_rules
    state["last_review"] = {"snapshot": snapshot}
    state["round_total"] = 1
    pull["head"]["sha"] = getattr(history, revision)
    out = tmp_path / "second"
    manifest = ai.collect_context(history.repo, out, tmp_path_factory.mktemp("sources"), pull, state, interactions)
    assert first["comparison"]["strategy"] == "initial" and manifest["comparison"]["strategy"] == strategy
    assert manifest["required_paths"] == required_paths
    assert manifest["comparison"]["doc_rule_changed"] is (previous_doc_rules != ai.DOC_RULE_REVISION)
    if previous_kb == "base":
        assert ".github/agent-review/L1/checklist.md" in manifest["comparison"]["changed_rule_files"]
    else:
        assert manifest["comparison"]["changed_rule_files"] == []
    code = manifest["code"]
    assert (out / "context" / code["pr"]["structural_diff"]).exists()
    if strategy == "unchanged":
        assert code["round"]["changed_files"] == []
    elif strategy == "direct":
        assert [f["path"] for f in code["round"]["changed_files"]] == ["third.py"]
    else:
        baseline = code["baseline"]
        head_diff = (out / "context" / baseline["head_diff"]).read_text()
        if previous_head == "next_head":
            assert baseline["dropped_paths"] == ["third.py"]
            assert "deleted file mode" in head_diff and "third.py" in head_diff
        elif revision == "rebased_update":
            assert baseline["dropped_paths"] == [] and "second.py" in head_diff
        else:
            assert baseline["dropped_paths"] == [] and head_diff == ""
        changed = json.loads((out / "context" / baseline["changed_files"]).read_text())
        assert [f["path"] for f in changed] == ["base_only.py"]


def test_diff_artifacts_structural_and_symbols(history, tmp_path):
    """Integration check for real Difftastic and tree-sitter outputs when both tools are installed."""
    pytest.importorskip("tree_sitter_python")
    if not shutil.which("difft"):
        pytest.skip("Run this integration check with Difftastic from the AI Review image")
    registry = yaml.safe_load((history.repo / ".github/agent-review/domains.yaml").read_text())["domains"]
    gaps = []
    artifacts = ai.diff_artifacts(history.repo, tmp_path, "pr", history.common, history.head, registry, gaps)
    assert not gaps
    assert (tmp_path / artifacts["structural_diff"]).read_text().strip()
    symbols = json.loads((tmp_path / artifacts["symbols"]).read_text())
    feature = next(item for item in symbols if item["path"] == "feature.py")
    assert [scope["name"] for scope in feature["new_symbols"]] == ["first"]


@pytest.mark.parametrize(
    "changed_rule_files,doc_rule_changed,required",
    [
        ([".github/agent-review/L2/ci/checklist.md"], False, ["ci.yml"]),
        ([], True, ["guide.md"]),
        ([".github/agent-review/context/architecture.md"], False, []),
    ],
)
def test_rule_revisions_select_only_affected_paths(changed_rule_files, doc_rule_changed, required):
    pr_files = [
        {"path": "model.py", "status": "M", "domains": ["model-execution"]},
        {"path": "ci.yml", "status": "M", "domains": ["ci"]},
        {"path": "guide.md", "status": "A", "domains": ["doc-quality", "model-tutorial"]},
    ]
    assert ai.required_review_paths(pr_files, [], changed_rule_files, doc_rule_changed) == required


@pytest.mark.parametrize(
    "findings,expected",
    [
        ([{"severity": "MUST-FIX", "status": "open"}], False),
        ([{"severity": "MUST-FIX", "status": "resolved"}], True),
        ([{"severity": "MUST-FIX", "status": "waived"}], True),
        ([{"severity": "SHOULD-FIX", "status": "open"}, {"severity": "NIT", "status": "open"}], True),
    ],
)
def test_review_passed(findings, expected):
    assert ai.review_passed({"findings": findings}) is expected


@pytest.mark.parametrize("count,mode", [(0, "empty"), (1, "direct"), (3, "coordinated")])
def test_stage_dispatch_and_artifacts(tmp_path, monkeypatch, count, mode):
    """Verify linear stage execution, conflict-lookup manifest handoff, and subagent dispatch modes."""
    kb = Path(__file__).resolve().parents[2] / "agent-review"
    groups = [
        {
            "scope": f"Module {i}",
            "reason": "Owns this module",
            "paths": [f"mod_{i}.py"],
            "finding_ids": [],
            "comment_keys": [],
            "l2_rules": [],
        }
        for i in range(count)
    ]
    previous_review = {"snapshot": {"pr_head": "previous"}, "summary": "Previous summary."}
    paths = ["already_reviewed.py"] + [g["paths"][0] for g in groups]
    manifest = {
        "required_paths": [g["paths"][0] for g in groups],
        "knowledge_base": {"path": str(kb), "rule_index": []},
        "repository": {"head_worktree": str(tmp_path)},
        "code": {
            "pr": {"raw_diff": "raw.diff", "changed_files": [{"path": path, "status": "M"} for path in paths]},
            "round": None,
        },
        "snapshots": {"previous": previous_review["snapshot"]},
        "comparison": {"strategy": "direct" if count else "unchanged"},
        "interaction": {"path": "interactions.json", "required_finding_ids": [], "pending_comment_keys": []},
    }
    context = tmp_path / "context"
    context.mkdir()
    (context / "raw.diff").write_text("")
    ai.dump_json(context / "manifest.json", manifest)
    focus_note = {"actor": "author", "body": "Recheck the worker", "url": "command-url"} if count < 3 else None
    focus_reply = "Rechecking the worker" if count else "The worker is outside the scope of this change."
    interactions = {
        "required_finding_ids": [],
        "findings": [],
        "last_published_review": previous_review,
        "operator_note": focus_note,
    }
    ai.dump_json(context / "interactions.json", interactions)
    stages = []

    def stage(directory, prompt, effort, max_reviewers=0):
        stages.append((directory.name, effort, max_reviewers))
        directory.mkdir()
        assert str(context / "manifest.json") in prompt
        if directory.name == "preprocessor":
            ai.dump_json(
                directory / "plan.json",
                {
                    "groups": groups,
                    "focus_reply": focus_reply if focus_note else "",
                    "pr_intent": "Change modules",
                    "round_context": "Follow-up",
                    "inherited_scope": "already_reviewed.py retains its previous coverage.",
                    "collapsed_noise": [],
                },
            )
            return
        if directory.name == "reporter":
            assert "conflict verification only" in prompt
            handoff = json.loads(prompt.split("Review handoff (JSON):\n", 1)[1])
            assert handoff["interactions"] == interactions
            assert handoff["plan"] == json.loads((tmp_path / "preprocessor/plan.json").read_text())
            assert handoff["reviewer_notes"] == [
                json.loads((tmp_path / "lead" / f"reviewer-{i}.json").read_text()) for i in range(1, count + 1)
            ]
            ai.dump_json(directory / "result.json", result())
            return
        for i in range(1, count + 1):
            note = {
                "group_id": f"G{i}",
                "checked": ["module"],
                "candidates": [],
                "handoffs": [],
                "rechecks": [],
                "feedback": [],
                "runtime_gaps": [],
            }
            ai.dump_json(directory / f"reviewer-{i}.json", note)

    monkeypatch.setenv("AI_REVIEW_MAX_REVIEWERS", "2")
    monkeypatch.setattr(ai, "run_agent", stage)

    plan = ai.run_preprocessor(manifest, tmp_path)
    if focus_note:
        assert plan["focus_reply"] == focus_reply
    actual_mode, notes = ai.run_reviewers(manifest, plan, tmp_path)
    output = ai.run_reporter(manifest, plan, notes, interactions, tmp_path)

    expected = [("preprocessor", "low", 0)]
    if count:
        expected += [("lead", "high", 2 if count > 1 else 0), ("reporter", "low", 0)]
    assert stages == expected and actual_mode == mode
    assert "focus_reply" not in output
    assert output["summary"] == ("Review complete." if count else "Previous summary.")


def test_publisher_does_not_accept_an_unanswered_comment():
    interactions = {
        "required_finding_ids": ["F001"],
        "findings": [{"id": "F001", "status": "waived", "pending_comments": [{"key": "review:22"}]}],
    }
    with pytest.raises(ValueError, match="Developer replies"):
        ai.check_review_result(result(), [], interactions, {})


def test_reviewer_note_rejects_invalid_replacement():
    group = {"id": "G1", "finding_ids": [], "comment_keys": []}
    note = {
        "group_id": "G1",
        "rechecks": [],
        "feedback": [],
        "handoffs": [],
        "candidates": [
            {
                "id": "C1",
                "path": "README.md",
                "line": 1,
                "evidence": "Bad line.",
                "replacement": {"start_line": 2, "code": "fixed"},
            }
        ],
    }
    with pytest.raises(ValueError, match="Invalid replacement range or code on C1"):
        ai.check_note(note, group, {"README.md": {1: 1}})


@pytest.mark.parametrize(
    "path,line,error",
    [
        ("README.md", 1, None),
        ("unknown.md", 1, "outside the current PR"),
        ("../README.md", 1, "outside the current PR"),
        ("/README.md", 1, "outside the current PR"),
        ("README.md", 2, "not a changed RIGHT line"),
    ],
)
def test_replacement_preview_uses_the_reviewed_file(history, tmp_path, pr, phase, path, line, error):
    head = tmp_path / "head"
    ai.git(history.repo, "worktree", "add", "--detach", str(head), history.head)
    edit = {"start_line": 1, "code": "```sh\ninstall\n```"}
    item = dict(finding(line), path=path, source="G1/C1", replacement=edit)
    notes = [{"group_id": "G1", "candidates": [{"id": "C1"}], "handoffs": [], "rechecks": []}]
    anchors = {"README.md": {1: 1}}
    if error:
        with pytest.raises(ValueError, match=error):
            ai.check_review_result(result(findings=[item]), notes, {"findings": []}, anchors)
        return

    ai.check_review_result(result(findings=[item]), notes, {"findings": []}, anchors)
    assert "preview" not in item and "suggestion_mode" not in item
    preview, suggestion_mode = ai.replacement_view(path, line, edit, head, anchors)
    item.update(id="F001", head=pr.pull["head"]["sha"])
    assert suggestion_mode and preview.startswith("-Run the installer.")
    assert "````suggestion\n```sh\ninstall\n```\n````" in ai.finding_body(
        item, None, True, replacement=edit, preview=preview, suggestion_mode=suggestion_mode
    )
    assert "````diff\n-Run the installer." in ai.finding_body(item, None, False, replacement=edit, preview=preview)


def test_feedback_on_one_finding_can_have_separate_owners():
    replies = ["review:12", "review:13"]
    manifest = {
        "required_paths": [],
        "comparison": {"strategy": "unchanged"},
        "code": {"pr": {"changed_files": [{"path": "already_reviewed.py", "status": "M"}]}, "round": None},
        "interaction": {"pending_comment_keys": replies},
    }
    interactions = {
        "last_published_review": {},
        "findings": [{"id": "F001", "status": "open", "path": "already_reviewed.py"}],
        "required_finding_ids": ["F001"],
    }
    groups = [
        {"scope": "Caller guard", "paths": [], "finding_ids": ["F001"], "comment_keys": [replies[0]]},
        {"scope": "Upstream contract", "paths": [], "finding_ids": [], "comment_keys": [replies[1]]},
    ]
    plan = {
        "pr_intent": "Change the caller",
        "round_context": "Two replies on F001 refer to different contracts.",
        "groups": groups,
        "inherited_scope": "The remaining PR paths retain their previous coverage.",
    }
    ai.check_plan(plan, manifest, interactions)

    groups[0]["comment_keys"].append(replies[1])
    with pytest.raises(ValueError, match="review:13"):
        ai.check_plan(plan, manifest, interactions)


@pytest.mark.parametrize("strategy", ["direct", "baseline_changed"])
def test_plan_rechecks_open_findings_on_owned_and_withdrawn_paths(strategy):
    manifest = {
        "required_paths": ["fixed.py"],
        "comparison": {"strategy": strategy},
        "code": {
            "pr": {
                "changed_files": [
                    {"path": "fixed.py", "status": "M"},
                    {"path": "new.py", "old_path": "old.py", "status": "R100"},
                    {"path": "other.py", "status": "M"},
                ]
            },
            "round": {"changed_files": [{"path": "withdrawn.py", "status": "D"}]} if strategy == "direct" else None,
            "baseline": {"dropped_paths": ["withdrawn.py"]} if strategy == "baseline_changed" else None,
        },
        "interaction": {"pending_comment_keys": []},
    }
    interactions = {
        "last_published_review": {},
        "findings": [
            {"id": fid, "path": path, "status": "open"}
            for fid, path in (("F001", "fixed.py"), ("F002", "old.py"), ("F003", "withdrawn.py"), ("F004", "other.py"))
        ],
        "required_finding_ids": [],
    }
    group = {"paths": ["fixed.py", "new.py"], "finding_ids": [], "comment_keys": []}
    plan = {"pr_intent": "Fix two modules", "round_context": "Code-only push", "groups": [group]}
    with pytest.raises(ValueError, match="Historical finding assignments") as exc:
        ai.check_plan(plan, manifest, interactions)
    assert all(fid in str(exc.value) for fid in ("F001", "F002", "F003"))

    group["finding_ids"] = ["F001", "F002", "F003"]
    ai.check_plan(plan, manifest, interactions)
    group["paths"] = ["new.py"]
    with pytest.raises(ValueError, match=r"fixed\.py"):
        ai.check_plan(plan, manifest, interactions)
    group["paths"] = ["fixed.py", "new.py"]
    plan["groups"].append({**group, "paths": ["new.py"], "finding_ids": []})
    with pytest.raises(ValueError, match=r"Primary path assignments.*new\.py"):
        ai.check_plan(plan, manifest, interactions)
    plan["groups"][1]["paths"] = ["upstream.py"]
    with pytest.raises(ValueError, match=r"outside the current PR diff.*upstream\.py"):
        ai.check_plan(plan, manifest, interactions)


@pytest.mark.parametrize("emit_final", [True, False])
def test_archive_native_stage_outputs(tmp_path, monkeypatch, emit_final):
    tool = tmp_path / "dsh"
    events = ""
    if emit_final:
        events = (
            '{"type":"tool-call","name":"read_file"}\n'
            '{"type":"final","reason":{"kind":"completed"},"text":"Review finished."}\n'
        )
    tool.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "assert sys.stdin.read() == 'review this module'\n"
        f"print({events!r})\n"
        "print('  ')\n"
        "print('stage diagnostic', file=sys.stderr)\n"
    )
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AI_REVIEW_MODEL", "test-model")
    monkeypatch.setenv("AI_REVIEW_API", "https://gateway.example.invalid")
    monkeypatch.setenv("AI_REVIEW_KEY", "test-key")
    stage = tmp_path / "agent-output"
    if not emit_final:
        with pytest.raises(RuntimeError, match="agent-output emitted no DSH events"):
            ai.run_agent(stage, "review this module", "low")
        assert (stage / "stderr.log").read_text() == "stage diagnostic\n"
        return
    ai.run_agent(stage, "review this module", "low")
    assert (stage / "prompt.md").read_text() == "review this module"
    assert json.loads((stage / "events.jsonl").read_text().splitlines()[0])["name"] == "read_file"
    assert (stage / "stderr.log").read_text() == "stage diagnostic\n"
    assert (stage / "answer.txt").read_text() == "Review finished."
    plugins = {p["id"]: p for p in json.loads((stage / "patch.yml").read_text())}
    assert plugins["session-persistence-jsonl"]["config"]["root"] == str(stage / "sessions")


def test_run_agent_prints_stderr_on_failure(tmp_path, monkeypatch, capsys):
    tool = tmp_path / "dsh"
    tool.write_text(f"#!{sys.executable}\nimport sys\nprint('gateway 502', file=sys.stderr)\nsys.exit(2)\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AI_REVIEW_MODEL", "test-model")
    monkeypatch.setenv("AI_REVIEW_API", "https://gateway.example.invalid")
    monkeypatch.setenv("AI_REVIEW_KEY", "test-key")
    with pytest.raises(subprocess.CalledProcessError):
        ai.run_agent(tmp_path / "failed-stage", "prompt", "low")
    captured = capsys.readouterr()
    assert "::group::Running failed-stage" in captured.out
    assert "::endgroup::" in captured.out
    assert "gateway 502" in captured.err


def test_run_agent_streams_progress_and_subagents(tmp_path, monkeypatch, capsys):
    tool = tmp_path / "dsh"
    stage = tmp_path / "run" / "lead"
    tool.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        "stage = pathlib.Path.cwd()\n"
        "sessions = stage / 'sessions' / 'bucket'\n"
        "lead_s = sessions / 'session-main' / 'session.v4.jsonl'\n"
        "child_s = sessions / 'child-1' / 'session.v4.jsonl'\n"
        "lead_s.parent.mkdir(parents=True)\n"
        "child_s.parent.mkdir(parents=True)\n"
        "def emit(obj): print(json.dumps(obj), flush=True)\n"
        "emit({'type': 'status', 'phase': 'step_start', 'step': 1})\n"
        "emit({'type': 'tool_call', 'tool': 'read', 'input': {'file_path': str(stage.parent / 'lead.json')}})\n"
        "emit({'type': 'status', 'phase': 'step_start', 'step': 2})\n"
        "emit({'type': 'tool_call', 'tool': 'subagent', 'input': {'name': 'reviewer-1', 'description': 'Review A'}})\n"
        "emit({'type': 'tool_call', 'tool': 'wait_agent', 'input': {'timeout_ms': 60000}})\n"
        "lead_s.write_text(json.dumps({'type': 'session', 'id': 'session-main'}) + '\\n')\n"
        "with child_s.open('w') as fh:\n"
        "    for rec in [\n"
        "        {'type': 'session', 'origin': 'subagent'},\n"
        "        {'type': 'subagent/descriptor', 'data': {'label': 'Review A'}},\n"
        "        {'type': 'step/start', 'data': {'step': 5}},\n"
        "        {'type': 'tool/call', 'data': {'name': 'bash'}},\n"
        "    ]:\n"
        "        fh.write(json.dumps(rec) + '\\n')\n"
        "time.sleep(0.15)\n"
        "with child_s.open('a') as fh:\n"
        "    fh.write(json.dumps({'type': 'step/start', 'data': {'step': 8}}) + '\\n')\n"
        "    fh.write(json.dumps({'type': 'turn/end', 'data': {'turn': 1}}) + '\\n')\n"
        "time.sleep(0.1)\n"
        "emit({'type': 'final', 'reason': {'kind': 'completed'}, 'text': 'Done.'})\n"
    )
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AI_REVIEW_MODEL", "test-model")
    monkeypatch.setenv("AI_REVIEW_API", "https://gateway.example.invalid")
    monkeypatch.setenv("AI_REVIEW_KEY", "test-key")
    monkeypatch.setattr(ai, "SUBAGENT_POLL_INTERVAL", 0.03)
    monkeypatch.setattr(ai, "SUBAGENT_REPORT_INTERVAL", 0.05)

    ai.run_agent(stage, "prompt", "high", max_reviewers=2)

    out = capsys.readouterr().out
    assert "::group::Running lead (test-model, high)" in out
    assert "step 1 · read lead.json" in out
    assert "step 2 · subagent reviewer-1: Review A" in out
    assert "step 2 · wait_agent" in out
    assert "(0/1 done) reviewer-1: step 5 (bash)" in out
    assert "✓ reviewer-1 done (8 steps)" in out
    assert "completed (2 steps)" in out
    assert "::endgroup::" in out


def test_validate_cli_reports_malformed_json(tmp_path, monkeypatch):
    path = tmp_path / "preprocessor/plan.json"
    path.parent.mkdir()
    path.write_text("{")
    monkeypatch.setattr(sys, "argv", ["ai_review.py", "validate", str(path)])
    with pytest.raises(SystemExit, match="Validation failed: JSONDecodeError:.*line 1"):
        ai.main()


def test_artifact_masks_key_in_nested_sessions(tmp_path):
    artifact = tmp_path / "run"
    sessions = artifact / "lead/.dsh/sessions"
    sessions.mkdir(parents=True)
    events = sessions / "child.jsonl"
    key = b"sample-gateway-value"
    events.write_bytes(b'{"value":"' + key + b'"}\n')
    console = artifact / "review.log"
    console.write_bytes(key + b"\n")
    outside = tmp_path / "outside.log"
    outside.write_bytes(key)
    (artifact / "outside").symlink_to(outside)
    (artifact / "current.log").symlink_to(console)

    ai.redact_artifact(artifact, key)

    assert json.loads(events.read_text())["value"] == "*" * len(key)
    assert (artifact / "current.log").read_bytes() == b"*" * len(key) + b"\n"
    assert not (artifact / "outside").is_symlink()
    assert outside.read_bytes() == key


def test_redact_cli_without_key_preserves_failed_run_log(tmp_path, monkeypatch):
    log = tmp_path / "review.log"
    log.write_text("Model configuration unavailable\n")
    monkeypatch.delenv("AI_REVIEW_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["ai_review.py", "redact-artifact", str(tmp_path)])
    ai.main()
    assert log.read_text() == "Model configuration unavailable\n"
