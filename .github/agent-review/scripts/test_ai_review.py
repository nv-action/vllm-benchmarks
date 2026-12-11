"""Unit tests for the modular AI PR review runner under .github/agent-review/scripts."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agents as agents_mod  # noqa: E402
import cli  # noqa: E402
import config as cfg_mod  # noqa: E402
import github_client as gh_mod  # noqa: E402
import pipeline as pipe_mod  # noqa: E402
import publish as pub_mod  # noqa: E402
import runtime as dsh_mod  # noqa: E402
import validation as val_mod  # noqa: E402
from auth import authorize  # noqa: E402
from config import AuthRequest, ReviewState, RunContext  # noqa: E402

render_mod = pub_mod
state_mod = pub_mod
data_mod = pipe_mod
pre_mod = agents_mod
rev_mod = agents_mod
lead_mod = agents_mod
rep_mod = agents_mod

BOT_ID = 9001
BASE_SHA = "1" * 40
HEAD_SHA = "2" * 40
HEAD_SHA_2 = "3" * 40
UPSTREAM_SHA = "4" * 40
KB_SHA = "5" * 40
REAL_AGENT_REVIEW_DIR = Path(__file__).resolve().parents[1]


# --- Test fixtures & fakes ---


class FakeGitHub(gh_mod.GitHubClient):
    """In-memory GitHubClient backed by fake REST/GraphQL state so all client helpers are exercised."""

    def __init__(self, pr=42, author="author", head=HEAD_SHA, base_ref="main", labels=None):
        super().__init__("repos/org/repo", pr)
        self.pull = {
            "number": pr,
            "node_id": f"PR_{pr}",
            "state": "open",
            "title": "Fix attention kernel",
            "body": "PR description",
            "user": {"login": author, "id": 100, "type": "User"},
            "base": {"ref": base_ref, "sha": BASE_SHA},
            "head": {"sha": head},
            "labels": [{"name": name} for name in (labels or [])],
        }
        self.issue_comments_map: dict[int, dict] = {}
        self.pull_comments_map: dict[int, dict] = {}
        self.statuses: list[tuple[str, str]] = []
        self.resolved_threads: list[str] = []
        self.deleted_reviews: list[str] = []
        self.submitted_reviews: list[dict] = []
        self.fail_inline_paths: set[str] = set()
        self.fail_file_paths: set[str] = set()
        self.api_calls: list[tuple[str, str]] = []
        self.next_id = 1000

    def _alloc(self):
        self.next_id += 1
        return self.next_id

    @property
    def label_names(self):
        return {label["name"] for label in self.pull["labels"]}

    def set_labels(self, *names):
        self.pull["labels"] = [{"name": name} for name in names]

    def add_issue_comment(self, body, *, login="author", user_id=100, user_type="User"):
        cid = self._alloc()
        self.issue_comments_map[cid] = {
            "id": cid,
            "body": body,
            "html_url": f"https://github.com/org/repo/pull/{self.pull['number']}#issuecomment-{cid}",
            "user": {"id": user_id, "login": login, "type": user_type},
        }
        return self.issue_comments_map[cid]

    def add_pull_comment(self, body, *, in_reply_to=None, login="author", user_id=100, user_type="User"):
        cid = self._alloc()
        self.pull_comments_map[cid] = {
            "id": cid,
            "body": body,
            "in_reply_to_id": in_reply_to,
            "html_url": f"https://github.com/org/repo/pull/{self.pull['number']}#discussion_r{cid}",
            "created_at": f"2026-01-01T00:00:{cid % 60:02d}Z",
            "user": {"id": user_id, "login": login, "type": user_type},
        }
        return self.pull_comments_map[cid]

    def command_event(self, body, *, actor="author", actor_type="User"):
        comment = self.add_issue_comment(body, login=actor, user_id=200, user_type=actor_type)
        return {
            "issue": {"number": self.pull["number"]},
            "comment": deepcopy(comment),
            "sender": {"login": actor, "type": actor_type},
        }

    def pr_event(self, action, *, actor="maintainer", label=cfg_mod.AI_REVIEW_LABEL):
        ev = {
            "action": action,
            "pull_request": {"number": self.pull["number"]},
            "sender": {"login": actor, "type": "User"},
        }
        if action in ("labeled", "unlabeled") and label is not None:
            ev["label"] = {"name": label}
        return ev

    def api(self, endpoint, *args, payload=None):
        """Emulate GitHubClient.api() for REST and GraphQL endpoints."""
        method = args[args.index("--method") + 1] if "--method" in args else ("POST" if payload is not None else "GET")
        self.api_calls.append((method, endpoint))
        pr = self.pull["number"]
        repo = self.repo

        if endpoint == "user":
            return {"id": BOT_ID, "login": "ai-bot", "type": "Bot"}
        if endpoint == f"{repo}/pulls/{pr}":
            return deepcopy(self.pull)
        if endpoint.startswith(f"{repo}/issues/{pr}/comments"):
            if method == "POST":
                return deepcopy(
                    self.add_issue_comment(payload["body"], login="ai-bot", user_id=BOT_ID, user_type="Bot")
                )
            return [deepcopy(list(self.issue_comments_map.values()))]
        if endpoint.startswith(f"{repo}/issues/comments/"):
            cid = int(endpoint.rsplit("/", 1)[1])
            if method == "GET":
                return deepcopy(self.issue_comments_map[cid])
            if method == "PATCH":
                self.issue_comments_map[cid]["body"] = payload["body"]
                return deepcopy(self.issue_comments_map[cid])
            if method == "DELETE":
                del self.issue_comments_map[cid]
                return None
        if endpoint.startswith(f"{repo}/pulls/{pr}/comments") and "/replies" not in endpoint:
            return [deepcopy(list(self.pull_comments_map.values()))]
        if endpoint.startswith(f"{repo}/pulls/{pr}/comments/") and endpoint.endswith("/replies"):
            root_id = int(endpoint.split("/")[-2])
            return deepcopy(
                self.add_pull_comment(
                    payload["body"], in_reply_to=root_id, login="ai-bot", user_id=BOT_ID, user_type="Bot"
                )
            )
        if endpoint.startswith(f"{repo}/pulls/comments/"):
            cid = int(endpoint.rsplit("/", 1)[1])
            if method == "GET":
                return deepcopy(self.pull_comments_map[cid])
            if method == "PATCH":
                self.pull_comments_map[cid]["body"] = payload["body"]
                return deepcopy(self.pull_comments_map[cid])
            if method == "DELETE":
                del self.pull_comments_map[cid]
                return None
        if endpoint == f"{repo}/issues/{pr}/labels" and method == "POST":
            existing = self.label_names
            for name in payload["labels"]:
                if name not in existing:
                    self.pull["labels"].append({"name": name})
            return deepcopy(self.pull["labels"])
        if endpoint.startswith(f"{repo}/issues/{pr}/labels/") and method == "DELETE":
            name = endpoint.rsplit("/", 1)[1]
            self.pull["labels"] = [label for label in self.pull["labels"] if label["name"] != name]
            return None
        if endpoint.startswith(f"{repo}/statuses/") and method == "POST":
            self.statuses.append((endpoint.rsplit("/", 1)[1], payload["state"]))
            return payload
        if endpoint.startswith("repos/vllm-project/vllm/commits/"):
            return {"sha": UPSTREAM_SHA}
        if endpoint == "graphql":
            return self._graphql(payload["query"], payload["variables"]["input"])
        raise AssertionError(f"Unhandled gh call: {method} {endpoint} {args}")

    def _graphql(self, query, values):
        if "addPullRequestReview(" in query:
            rid = f"PRR_{self._alloc()}"
            return {"data": {"addPullRequestReview": {"pullRequestReview": {"id": rid}}}}
        if "addPullRequestReviewThread(" in query:
            if values["subjectType"] == "LINE" and values["path"] in self.fail_inline_paths:
                raise subprocess.CalledProcessError(1, "gh")
            if values["subjectType"] == "FILE" and values["path"] in self.fail_file_paths:
                raise subprocess.CalledProcessError(1, "gh")
            comment = self.add_pull_comment(values["body"], login="ai-bot", user_id=BOT_ID, user_type="Bot")
            tid = f"PRRT_{comment['id']}"
            node = {"fullDatabaseId": str(comment["id"]), "url": comment["html_url"], "body": comment["body"]}
            return {"data": {"addPullRequestReviewThread": {"thread": {"id": tid, "comments": {"nodes": [node]}}}}}
        if "submitPullRequestReview(" in query:
            assert "body" not in values
            assert values["event"] == "COMMENT"
            self.submitted_reviews.append(values)
            return {
                "data": {
                    "submitPullRequestReview": {
                        "pullRequestReview": {
                            "id": values["pullRequestReviewId"],
                            "url": "https://r",
                            "state": "COMMENTED",
                        }
                    }
                }
            }
        if "deletePullRequestReview(" in query:
            self.deleted_reviews.append(values["pullRequestReviewId"])
            return {"data": {"deletePullRequestReview": {"clientMutationId": None}}}
        if "resolveReviewThread(" in query:
            self.resolved_threads.append(values["threadId"])
            return {"data": {"resolveReviewThread": {"thread": {"id": values["threadId"]}}}}
        raise AssertionError(f"Unhandled graphql query: {query}")


@pytest.fixture
def env_gh(monkeypatch, tmp_path):
    """Set standard GitHub env vars, create workspace with real config/prompts, and patch GitHubClient.api."""
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "777")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_SHA", KB_SHA)
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "tmp"))
    monkeypatch.setenv("AI_REVIEW_MODEL", "test-model")
    monkeypatch.setenv("AI_REVIEW_API", "https://gateway.example.invalid")
    monkeypatch.setenv("AI_REVIEW_KEY", "secret-key")
    ws = tmp_path / "ws"
    agent_dir = ws / cfg_mod.AGENT_REVIEW_DIR
    kb = agent_dir / "knowledge"
    (agent_dir / "prompts").mkdir(parents=True)
    (kb / "L0").mkdir(parents=True)
    (kb / "L1").mkdir()
    (kb / "context").mkdir()
    shutil.copy2(REAL_AGENT_REVIEW_DIR / "config.yaml", agent_dir / "config.yaml")
    shutil.copytree(REAL_AGENT_REVIEW_DIR / "prompts", agent_dir / "prompts", dirs_exist_ok=True)
    (agent_dir / "allowlist.txt").write_text("# ops\nmaintainer\ntriager # inline comment\n")
    (kb / "domains.yaml").write_text("domains:\n  - name: core\n    paths: ['vllm_ascend/*.py']\n")
    (kb / "L0/general.md").write_text("- `general#bug` [Default: MUST-FIX]: Real bug.\n")
    (kb / "L1/checklist.md").write_text("- `L1#style` [Default: SHOULD-FIX]: Keep clean.\n")
    (kb / "context/architecture.md").write_text("# Arch\n")

    fake = FakeGitHub()
    monkeypatch.setattr(
        gh_mod.GitHubClient, "api", lambda self, endpoint, *a, payload=None: fake.api(endpoint, *a, payload=payload)
    )
    cfg = cfg_mod.ReviewConfig.load(agent_dir / "config.yaml")
    return fake, ws, cfg


def git_run(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def write_and_commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    git_run(repo, "add", "-A")
    git_run(repo, "commit", "-m", message)
    return git_run(repo, "rev-parse", "HEAD")


def init_git_repos(tmp_path: Path):
    """Create a local bare upstream vllm repo, origin repo, and working clone."""
    upstream = tmp_path / "upstream-vllm"
    upstream.mkdir()
    git_run(upstream, "init", "-b", "main")
    git_run(upstream, "config", "user.email", "test@example.com")
    git_run(upstream, "config", "user.name", "Test")
    upstream_sha = write_and_commit(upstream, {"README.md": "vllm\n"}, "init vllm")

    repo = tmp_path / "work"
    repo.mkdir()
    git_run(repo, "init", "-b", "main")
    git_run(repo, "config", "user.email", "test@example.com")
    git_run(repo, "config", "user.name", "Test")
    base_sha = write_and_commit(
        repo,
        {
            "AGENTS.md": "# Guidelines\n",
            ".github/vllm-main-verified.commit": upstream_sha + "\n",
            ".github/vllm-release-tag.commit": "v0.9.0\n",
            ".github/agent-review/config.yaml": (REAL_AGENT_REVIEW_DIR / "config.yaml").read_text(),
            ".github/agent-review/knowledge/domains.yaml": (
                "domains:\n  - name: core\n    paths: ['src/*.py']\n  - name: doc-quality\n    paths: ['docs/*.md']\n"
            ),
            ".github/agent-review/knowledge/L0/general.md": "- `general#bug` [Default: MUST-FIX]: Bug.\n",
            ".github/agent-review/knowledge/L1/checklist.md": "- `L1#rule` [Default: SHOULD-FIX]: Rule.\n",
            ".github/agent-review/knowledge/L2/core/checklist.md": (
                "- `L2-core#check` [Default: SHOULD-FIX]: Core check.\n"
            ),
            ".github/agent-review/knowledge/L2/core/lessons/01.md": "- `L2-core#lesson` [Default: NIT]: Lesson.\n",
            ".github/agent-review/knowledge/context/architecture.md": "# Arch\n",
            ".github/agent-review/scripts/cli.py": "# runner script excluded from frozen kb\n",
            "src/app.py": "def calc(x):\n    return x + 1\n",
        },
        "initial",
    )
    origin = tmp_path / "origin.git"
    subprocess.check_call(["git", "clone", "--bare", str(repo), str(origin)])
    git_run(repo, "remote", "add", "origin", str(origin))
    return repo, origin, upstream, base_sha, upstream_sha


def seed_finding_comment(
    fake: FakeGitHub, finding: dict, *, summary_url: str = "https://github.com/org/repo/pull/42#issuecomment-1"
):
    """Seed a finding root review comment with its own embedded FINDING_DATA_MARKER state."""
    body = (
        f"{cfg_mod.FINDING_MARKER}\n{finding['id']} · {finding.get('title', '')}\n[Summary]({summary_url})"
        + cfg_mod.encode_hidden_json(cfg_mod.FINDING_DATA_MARKER, render_mod.finding_state_payload(finding))
    )
    comment = fake.add_pull_comment(body, login="ai-bot", user_id=BOT_ID, user_type="Bot")
    finding.setdefault("comment_id", comment["id"])
    finding.setdefault("thread_id", f"T_{finding['id']}")
    finding.setdefault("url", comment["html_url"])
    return comment


def seed_summary(
    fake: FakeGitHub,
    cfg: cfg_mod.ReviewConfig,
    findings=None,
    *,
    head=HEAD_SHA,
    round_total=1,
    budget_used=1,
    guide_id=None,
):
    hydrated = []
    for f in findings or []:
        item = dict(f)
        if not item.get("comment_id") or item["comment_id"] not in fake.pull_comments_map:
            seed_finding_comment(fake, item)
        elif cfg_mod.FINDING_DATA_MARKER not in fake.pull_comments_map[item["comment_id"]]["body"]:
            fake.pull_comments_map[item["comment_id"]]["body"] += cfg_mod.encode_hidden_json(
                cfg_mod.FINDING_DATA_MARKER, render_mod.finding_state_payload(item)
            )
        hydrated.append(item)
    state = ReviewState(
        head=head,
        round_total=round_total,
        budget_used=budget_used,
        findings=hydrated,
        round_history=[
            {
                "label": f"R{round_total}",
                "comment_url": "https://github.com/org/repo/pull/42#issuecomment-1",
                "new": [f["id"] for f in hydrated],
                "resolved": [],
                "waived": [],
                "reopened": [],
                "open": sum(1 for f in hydrated if f["status"] == "open"),
            }
        ],
        last_review={"snapshot": None, "summary": "- Initial summary.", "run_url": "https://run", "elapsed": 12},
        guide_id=guide_id,
    )
    return state_mod.save_summary(fake, state, None, cfg), state


# --- 1. Config, GitHubClient, state & board rendering ---


def test_review_config_loads_yaml_defaults():
    cfg = cfg_mod.ReviewConfig.load()
    assert cfg.max_rounds == 15
    assert cfg.max_reviewers == 5
    assert cfg.pyright["include"] == ["vllm-ascend", "vllm/vllm"]
    assert cfg.pyright["exclude"] == ["**/.git", "**/__pycache__"]
    assert cfg.serena["project"]["read_only"] is True
    assert cfg.dsh["efforts"] == {"preprocessor": "high", "lead": "high", "reviewer": "high", "reporter": "low"}


def test_github_client_bot_id_cache_and_feedback_markers(env_gh):
    fake, _, _ = env_gh
    assert cfg_mod.parse_allowlist("# header\nalice\n  bob # maintainer\n\n") == {"alice", "bob"}

    # bot_id is fetched once and cached per client instance.
    assert fake.bot_id == BOT_ID
    assert fake.bot_id == BOT_ID
    assert [ep for _, ep in fake.api_calls if ep == "user"] == ["user"]

    comment = fake.add_issue_comment("/ai-review check memory")
    pub_mod.update_feedback(fake, comment["id"], "NOTE", "Queued", "Head `222222222222` · [View run](https://r)")
    pub_mod.update_feedback(
        fake,
        comment["id"],
        "NOTE",
        "Review scope planned",
        "Head `222222222222` · [View run](https://r)",
        focus="Checking `model.py`.",
    )
    planned = fake.issue_comments_map[comment["id"]]["body"]
    assert planned.startswith(f"/ai-review check memory{cfg_mod.RECEIPT_MARKER}")
    assert cfg_mod.FOCUS_MARKER in planned
    assert "[View run](https://r)" in planned
    assert "<summary>Review focus</summary>\n\nChecking `model.py`." in planned

    pub_mod.update_feedback(
        fake,
        comment["id"],
        "TIP",
        "Round 2 completed (42s)",
        "Commit `222222222222` · [View summary](https://s) · [View run](https://r)",
        summary_title="Round 2 summary",
        summary="- **Fixed**: memory leak.",
    )
    done = fake.issue_comments_map[comment["id"]]["body"]
    assert "**AI Review · Round 2 completed (42s)** · Commit `222222222222`" in done
    assert "> [!TIP]" not in done
    assert "<summary>Review focus</summary>\n\nChecking `model.py`." in done
    assert "<summary>Round 2 summary</summary>\n\n- **Fixed**: memory leak." in done


def test_summary_board_render_and_state_roundtrip(env_gh):
    fake, _, cfg = env_gh
    guide = fake.add_issue_comment(f"{cfg_mod.GUIDE_MARKER}\nGuide", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    findings = [
        {
            "id": "F001",
            "path": "a.py",
            "line": 10,
            "anchor_kind": "line",
            "severity": "MUST-FIX",
            "rule": "general#bug",
            "title": "Bad <tag> | check",
            "status": "open",
            "url": "https://github.com/org/repo/pull/42#discussion_r1",
        },
        {
            "id": "F002",
            "path": "b.py",
            "line": None,
            "anchor_kind": "file",
            "severity": "SHOULD-FIX",
            "rule": "L1#style",
            "title": "Old issue",
            "status": "resolved",
            "url": "https://github.com/org/repo/pull/42#discussion_r2",
        },
        {
            "id": "F003",
            "path": "c.py",
            "line": 5,
            "anchor_kind": "line",
            "severity": "NIT",
            "rule": "general#nit",
            "title": "Minor",
            "status": "waived",
            "waived_by": "author",
            "url": "https://github.com/org/repo/pull/42#discussion_r3",
        },
    ]
    for f in findings:
        seed_finding_comment(fake, f)
    state = ReviewState(
        head=HEAD_SHA,
        round_total=2,
        budget_used=2,
        guide_id=guide["id"],
        findings=findings,
        round_history=[
            {
                "label": "R1",
                "comment_url": "https://c1",
                "new": ["F001", "F002", "F003"],
                "resolved": [],
                "waived": [],
                "reopened": [],
                "open": 3,
            },
            {
                "label": "R2",
                "comment_url": "https://c2",
                "new": [],
                "resolved": ["F002"],
                "waived": ["F003"],
                "reopened": [],
                "open": 1,
            },
        ],
        last_review={
            "snapshot": None,
            "summary": "Should not appear on board",
            "run_url": "https://r",
            "elapsed": 30,
        },
    )
    sid = state_mod.save_summary(fake, state, None, cfg)
    body = fake.issue_comments_map[sid]["body"]
    assert "## 🤖 AI review · Changes needed" in body
    assert "| ID | Severity | Title | Location |" in body
    assert r"Bad <tag> \| check" in body
    assert "[R1](https://c1)" in body
    assert "[View run]" not in body.partition(cfg_mod.STATE_DATA_MARKER)[0]
    assert "Should not appear on board" not in body.partition(cfg_mod.STATE_DATA_MARKER)[0]
    # Summary hidden state stores ONLY compact {fid: {comment_id, thread_id}}, no finding titles/bodies.
    embedded_summary_state = cfg_mod.decode_hidden_json(body, cfg_mod.STATE_DATA_MARKER)
    assert set(embedded_summary_state["findings"].keys()) == {"F001", "F002", "F003"}
    assert "title" not in embedded_summary_state["findings"]["F001"]
    assert "\\u003ctag\\u003e" in fake.pull_comments_map[findings[0]["comment_id"]]["body"]

    loaded_id, loaded = state_mod.load_state(fake)
    assert loaded_id == sid
    assert loaded.guide_id == guide["id"]
    assert loaded.findings[0]["title"] == "Bad <tag> | check"

    # Zero-finding passed board renders the same severity summary table with 0 counts.
    empty_sid = state_mod.save_summary(fake, ReviewState(head=HEAD_SHA, round_total=1), None, cfg)
    empty_body = fake.issue_comments_map[empty_sid]["body"]
    assert "## 🤖 AI review · Review passed" in empty_body
    assert "| Severity | Open | Resolved | Waived |" in empty_body
    assert "| 0 | 0 | 0 |" in empty_body


def test_review_state_passed_and_disposition_label():
    state = ReviewState(
        findings=[{"severity": "SHOULD-FIX", "status": "open"}, {"severity": "MUST-FIX", "status": "waived"}]
    )
    assert state.passed
    state.findings.append({"severity": "MUST-FIX", "status": "open"})
    assert not state.passed

    assert render_mod.disposition_label("open", "MUST-FIX", "resolved", "MUST-FIX") == "Resolved"
    assert render_mod.disposition_label("resolved", "NIT", "open", "SHOULD-FIX") == "Reopened · SHOULD-FIX"
    assert render_mod.disposition_label("open", "SHOULD-FIX", "open", "NIT") == "Severity updated · SHOULD-FIX → NIT"
    assert render_mod.disposition_label("open", "MUST-FIX", "open", "MUST-FIX") == "Kept open · MUST-FIX"


# --- 2. Authorize & lightweight actions ---


def test_authorize_ignores_closed_bot_unknown_and_other_labels(env_gh):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    seed_summary(fake, cfg, budget_used=10, round_total=10)
    fake.api_calls.clear()

    assert authorize("repos/org/repo", fake.command_event("hello world"), ws) is None
    assert authorize("repos/org/repo", fake.command_event("/ai-review", actor="bot", actor_type="Bot"), ws) is None

    # Adding or removing an unrelated label returns before fetching PR and never resets quota or removes ai-review.
    assert authorize("repos/org/repo", fake.pr_event("labeled", actor="outsider", label="bug"), ws) is None
    assert authorize("repos/org/repo", fake.pr_event("labeled", actor="maintainer", label="bug"), ws) is None
    assert authorize("repos/org/repo", fake.pr_event("unlabeled", actor="maintainer", label="bug"), ws) is None
    assert fake.api_calls == []
    assert cfg_mod.AI_REVIEW_LABEL in fake.label_names
    _, state = state_mod.load_state(fake)
    assert state.budget_used == 10

    fake.pull["state"] = "closed"
    assert authorize("repos/org/repo", fake.command_event("/ai-review"), ws) is None
    assert authorize("repos/org/repo", fake.pr_event("labeled"), ws) is None


def test_authorize_synchronize_and_unlabeled(env_gh):
    fake, ws, _ = env_gh
    # synchronize and unlabeled do not load allowlist.txt or config.yaml.
    (ws / cfg_mod.AGENT_REVIEW_DIR / "allowlist.txt").unlink()
    (ws / cfg_mod.AGENT_REVIEW_DIR / "config.yaml").unlink()

    fake.set_labels(cfg_mod.AI_REVIEW_LABEL, cfg_mod.AI_REVIEW_PASSED_LABEL)
    assert authorize("repos/org/repo", fake.pr_event("synchronize"), ws) is None
    assert fake.label_names == {cfg_mod.AI_REVIEW_LABEL}
    assert fake.statuses == []

    # Removing an unrelated label leaves ai-review and ai-review-passed intact.
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL, cfg_mod.AI_REVIEW_PASSED_LABEL)
    assert authorize("repos/org/repo", fake.pr_event("unlabeled", label="unrelated"), ws) is None
    assert cfg_mod.AI_REVIEW_PASSED_LABEL in fake.label_names

    # Removing ai-review clears passed label and marks commit status error.
    fake.set_labels(cfg_mod.AI_REVIEW_PASSED_LABEL)
    assert authorize("repos/org/repo", fake.pr_event("unlabeled"), ws) is None
    assert fake.label_names == set()
    assert fake.statuses == [(HEAD_SHA, "error")]


def test_authorize_labeled_permissions_guide_and_quota_reset(env_gh):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)

    # Non-allowlisted actor gets label removed and warning posted.
    assert authorize("repos/org/repo", fake.pr_event("labeled", actor="outsider"), ws) is None
    assert cfg_mod.AI_REVIEW_LABEL not in fake.label_names
    assert any(cfg_mod.NOTICE_MARKER in c["body"] for c in fake.issue_comments_map.values())

    # Allowlisted actor first time posts guide and queues review.
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    req = authorize("repos/org/repo", fake.pr_event("labeled", actor="maintainer"), ws)
    assert req is not None and req.command == "labeled"
    guide_body = fake.issue_comments_map[req.guide_id]["body"]
    assert guide_body.startswith(cfg_mod.GUIDE_MARKER)
    assert "**Quick workflow**" in guide_body
    assert "optional `<focus>`" in guide_body

    # Reapplying label on a PR with an existing summary resets budget_used without running AI.
    sid, _ = seed_summary(fake, cfg, budget_used=15, round_total=15)
    assert authorize("repos/org/repo", fake.pr_event("labeled", actor="triager"), ws) is None
    _, reloaded = state_mod.load_state(fake)
    assert reloaded.budget_used == 0
    assert reloaded.round_total == 15
    assert sid in fake.issue_comments_map


def test_authorize_review_and_restart_commands(env_gh):
    fake, ws, _ = env_gh
    ev = fake.command_event("/ai-review", actor="author")
    assert authorize("repos/org/repo", ev, ws) is None
    assert "Not enabled" in fake.issue_comments_map[ev["comment"]["id"]]["body"]

    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    denied = fake.command_event("/ai-review", actor="stranger")
    assert authorize("repos/org/repo", denied, ws) is None
    assert "Permission denied" in fake.issue_comments_map[denied["comment"]["id"]]["body"]

    focused = fake.command_event("/ai-review check edge case", actor="author")
    req = authorize("repos/org/repo", focused, ws)
    assert req is not None and req.command == "/ai-review" and req.argument == "check edge case"
    assert "Queued (with focus note)" in fake.issue_comments_map[focused["comment"]["id"]]["body"]

    denied_restart = fake.command_event("/ai-review-restart", actor="author")
    assert authorize("repos/org/repo", denied_restart, ws) is None
    assert "Permission denied" in fake.issue_comments_map[denied_restart["comment"]["id"]]["body"]

    restart = fake.command_event("/ai-review-restart fresh look", actor="maintainer")
    req_r = authorize("repos/org/repo", restart, ws)
    assert req_r is not None and req_r.command == "/ai-review-restart" and req_r.argument == "fresh look"
    assert "Queued (restart)" in fake.issue_comments_map[restart["comment"]["id"]]["body"]


def test_authorize_waive_same_head_and_cross_commit(env_gh):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    root1 = fake.add_pull_comment(f"{cfg_mod.FINDING_MARKER}\nF001", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    root2 = fake.add_pull_comment(f"{cfg_mod.FINDING_MARKER}\nF002", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    findings = [
        {
            "id": "F001",
            "path": "a.py",
            "line": 1,
            "severity": "MUST-FIX",
            "rule": "general#bug",
            "title": "Bug 1",
            "status": "open",
            "comment_id": root1["id"],
            "thread_id": "T1",
            "url": root1["html_url"],
        },
        {
            "id": "F002",
            "path": "b.py",
            "line": 2,
            "severity": "MUST-FIX",
            "rule": "general#bug",
            "title": "Bug 2",
            "status": "open",
            "comment_id": root2["id"],
            "thread_id": "T2",
            "url": root2["html_url"],
        },
    ]
    seed_summary(fake, cfg, findings, head=HEAD_SHA)

    no_reason = fake.command_event("/ai-review-waive F001", actor="author")
    assert authorize("repos/org/repo", no_reason, ws) is None
    assert "Waiver rejected" in fake.issue_comments_map[no_reason["comment"]["id"]]["body"]

    # Waive F001 on a newer head: updates finding comment state/thread/summary, does NOT touch pass label or status.
    fake.pull["head"]["sha"] = HEAD_SHA_2
    waive1 = fake.command_event("/ai-review-waive F001 intentional design", actor="author")
    assert authorize("repos/org/repo", waive1, ws) is None
    assert "Waiver applied to `F001`" in fake.issue_comments_map[waive1["comment"]["id"]]["body"]
    assert fake.resolved_threads == ["T1"]
    assert fake.statuses == []
    assert cfg_mod.AI_REVIEW_PASSED_LABEL not in fake.label_names

    # Re-waiving F001 by explicit ID overwrites unconditionally with the new reason/actor.
    rewaive = fake.command_event("/ai-review-waive F001 updated reason", actor="maintainer")
    assert authorize("repos/org/repo", rewaive, ws) is None
    _, reloaded = state_mod.load_state(fake)
    assert reloaded.findings[0]["waived_by"] == "maintainer"
    assert reloaded.findings[0]["evidence"] == "updated reason"

    # Waive remaining open finding on the reviewed head: publishes pass label and success status.
    fake.pull["head"]["sha"] = HEAD_SHA
    waive_all = fake.command_event("/ai-review-waive all accepted risk", actor="maintainer")
    assert authorize("repos/org/repo", waive_all, ws) is None
    assert fake.resolved_threads == ["T1", "T1", "T2"]
    assert cfg_mod.AI_REVIEW_PASSED_LABEL in fake.label_names
    assert fake.statuses == [(HEAD_SHA, "success")]


def test_authorize_clean_removes_only_ai_comments(env_gh):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL, cfg_mod.AI_REVIEW_PASSED_LABEL)
    guide = fake.add_issue_comment(f"{cfg_mod.GUIDE_MARKER}\nGuide", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    summary_id, _ = seed_summary(fake, cfg)
    human_issue = fake.add_issue_comment("Normal PR comment", login="author")
    ai_root = fake.add_pull_comment(f"{cfg_mod.FINDING_MARKER}\nF001", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    ai_reply = fake.add_pull_comment("Thanks!", in_reply_to=ai_root["id"], login="author")
    human_review = fake.add_pull_comment("Human inline note", login="reviewer")

    denied = fake.command_event("/ai-review-clean", actor="author")
    assert authorize("repos/org/repo", denied, ws) is None
    assert "Permission denied" in fake.issue_comments_map[denied["comment"]["id"]]["body"]

    clean_ev = fake.command_event("/ai-review-clean", actor="maintainer")
    assert authorize("repos/org/repo", clean_ev, ws) is None
    assert guide["id"] not in fake.issue_comments_map and summary_id not in fake.issue_comments_map
    assert human_issue["id"] in fake.issue_comments_map
    assert ai_root["id"] not in fake.pull_comments_map and ai_reply["id"] not in fake.pull_comments_map
    assert human_review["id"] in fake.pull_comments_map
    assert cfg_mod.AI_REVIEW_PASSED_LABEL not in fake.label_names
    clean_body = fake.issue_comments_map[clean_ev["comment"]["id"]]["body"]
    assert "Removed 2 issue comment(s) and 2 review comment(s)." in clean_body


# --- 3. Interactions & git context collection ---


def test_collect_interactions_tracks_thread_and_pending_human_replies(tmp_path, env_gh):
    fake, ws, cfg = env_gh
    root = fake.add_pull_comment(f"{cfg_mod.FINDING_MARKER}\nF001", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    c_old = fake.add_pull_comment("First reply", in_reply_to=root["id"], login="author")
    c_bot = fake.add_pull_comment(
        "Bot response", in_reply_to=root["id"], login="ai-bot", user_id=BOT_ID, user_type="Bot"
    )
    fake.add_pull_comment(
        "Third-party bot noise", in_reply_to=root["id"], login="other-bot", user_id=999, user_type="Bot"
    )
    c_new = fake.add_pull_comment("Follow-up question", in_reply_to=root["id"], login="author")

    state = ReviewState(
        round_total=1,
        findings=[{"id": "F001", "status": "open", "comment_id": root["id"], "path": "a.py"}],
    )
    ctx = RunContext(
        repo="repos/org/repo",
        request=AuthRequest(pr=42, command="/ai-review", argument="focus", actor="author", comment_id=1),
        cfg=cfg,
        gh=fake,
        workspace=ws,
        output=tmp_path / "out",
        sources=tmp_path / "src",
        pull=fake.pull,
        state=state,
        summary_id=None,
    )
    interactions = data_mod.prepare_interactions(ctx)
    assert interactions["round"] == 2
    assert interactions["required_finding_ids"] == ["F001"]
    f = interactions["findings"][0]
    assert [m["id"] for m in f["thread"]] == [c_old["id"], c_bot["id"], c_new["id"]]
    assert [m["role"] for m in f["thread"]] == ["human", "bot", "human"]
    assert [m["key"] for m in f["pending_comments"]] == [f"review:{c_new['id']}"]


def test_required_review_paths():
    pr_files = [
        {"path": "src/a.py", "status": "M", "domains": ["core"]},
        {"path": "src/b.py", "status": "R100", "old_path": "src/old.py", "domains": ["core"]},
        {"path": "docs/guide.md", "status": "M", "domains": ["doc-quality"]},
    ]
    assert data_mod.required_review_paths(pr_files, None) == ["docs/guide.md", "src/a.py", "src/b.py"]
    assert data_mod.required_review_paths(pr_files, [{"path": "src/a.py", "status": "M"}]) == ["src/a.py"]
    assert data_mod.required_review_paths(pr_files, [{"path": "src/old.py", "status": "M"}]) == ["src/b.py"]
    assert data_mod.required_review_paths(pr_files, []) == []


def test_collect_context_strategies(tmp_path, monkeypatch, env_gh):
    """Verify initial, direct, unchanged, baseline_changed, unavailable, and release tag pin without external tools."""
    fake, _, cfg = env_gh
    repo, _, upstream, base_sha, upstream_sha = init_git_repos(tmp_path)
    monkeypatch.setattr(
        data_mod, "write_structural_diff", lambda r, o, n, dst: dst.write_text("stub structural diff\n")
    )
    monkeypatch.setattr(data_mod, "extract_python_symbols", lambda r, files, o, n, gaps: [])
    orig_git = data_mod.git

    def local_git(target, *args):
        remapped = [str(upstream) if a == "https://github.com/vllm-project/vllm.git" else a for a in args]
        return orig_git(target, *remapped)

    monkeypatch.setattr(data_mod, "git", local_git)
    monkeypatch.setattr(fake, "resolve_commit_sha", lambda _slug, _ref: upstream_sha)

    git_run(repo, "checkout", "-b", "pr-branch", base_sha)
    head1 = write_and_commit(repo, {"src/app.py": "def calc(x):\n    return x + 2\n", "src/extra.py": "X = 1\n"}, "r1")
    git_run(repo, "push", "origin", "pr-branch")
    git_run(repo, "checkout", "main")

    def pull_obj(base, head, ref="main"):
        return {"number": 42, "title": "PR", "body": "", "base": {"sha": base, "ref": ref}, "head": {"sha": head}}

    def run_collect(name, base, head, state, ref="main"):
        out = tmp_path / f"out-{name}"
        src = tmp_path / f"src-{name}"
        src.mkdir()
        ctx = RunContext(
            repo="repos/org/repo",
            request=AuthRequest(pr=42, command="/ai-review", argument="", actor="author", comment_id=1),
            cfg=cfg,
            gh=fake,
            workspace=repo,
            output=out,
            sources=src,
            pull=pull_obj(base, head, ref),
            state=state,
            summary_id=None,
        )
        try:
            data_mod.prepare_all(ctx)
            return json.loads(ctx.manifest_path.read_text())
        finally:
            for snap in ("head", "base", "last"):
                wt = src / snap / "vllm-ascend"
                if (wt / ".git").is_file():
                    orig_git(repo, "worktree", "remove", "--force", str(wt))

    # 1. Initial round (also verifies runner scripts are excluded from frozen knowledge_base and no kind/module)
    m1 = run_collect("initial", base_sha, head1, ReviewState())
    assert m1["comparison"]["strategy"] == "initial"
    assert m1["snapshots"]["current"]["upstream"] == upstream_sha
    assert m1["required_paths"] == ["src/app.py", "src/extra.py"]
    assert m1["repository"]["last_worktree"] is None
    assert m1["repository"]["base_upstream_path"].endswith("base/vllm")
    assert not (Path(m1["knowledge_base"]["path"]) / "scripts").exists()
    assert m1["code"]["pr"]["stats"]["total_files"] == 2
    assert m1["code"]["pr"]["stats"]["total_lines"] > 0
    assert all({"added", "deleted"} <= set(f) for f in m1["code"]["pr"]["changed_files"])
    assert all("kind" not in f and "module" not in f for f in m1["code"]["pr"]["changed_files"])
    table = pre_mod.format_pr_stats_table(m1)
    assert "| Status | +/- | Domains | Path |" in table
    assert "| Kind |" not in table and "| Module |" not in table
    assert any("L2-core#check" in r["rules"] for r in m1["knowledge_base"]["rule_index"])
    assert any("L2-core#lesson" in r["rules"] for r in m1["knowledge_base"]["rule_index"])

    # 2. Unchanged round (same head_tree)
    state_r1 = ReviewState(round_total=1, last_review={"snapshot": m1["snapshots"]["current"]})
    m2 = run_collect("unchanged", base_sha, head1, state_r1)
    assert m2["comparison"]["strategy"] == "unchanged"
    assert m2["comparison"]["exact_round_delta_available"] is True
    assert m2["required_paths"] == []
    assert m2["repository"]["last_worktree"].endswith("last/vllm-ascend")
    assert m2["repository"]["last_upstream_path"].endswith("last/vllm")

    # 3. Direct round (new commit on same pr_base)
    git_run(repo, "checkout", "pr-branch")
    head2 = write_and_commit(repo, {"src/app.py": "def calc(x):\n    return x + 3\n"}, "r2")
    git_run(repo, "push", "origin", "pr-branch")
    git_run(repo, "checkout", "main")
    m3 = run_collect("direct", base_sha, head2, state_r1)
    assert m3["comparison"]["strategy"] == "direct"
    assert m3["required_paths"] == ["src/app.py"]

    # 4. Baseline changed (rebased onto newer main, dropping src/extra.py)
    new_base = write_and_commit(repo, {"README.md": "main moved\n"}, "main advance")
    git_run(repo, "push", "origin", "main")
    git_run(repo, "checkout", "-b", "rebased", new_base)
    head3 = write_and_commit(repo, {"src/app.py": "def calc(x):\n    return x + 4\n"}, "rebased")
    git_run(repo, "push", "origin", "rebased")
    git_run(repo, "checkout", "main")
    m4 = run_collect("rebased", new_base, head3, state_r1)
    assert m4["comparison"]["strategy"] == "baseline_changed"
    assert m4["code"]["baseline"]["dropped_paths"] == ["src/extra.py"]
    assert (tmp_path / "out-rebased/data/baseline/base.diff").exists()

    # 5. Unavailable previous commit (force-pushed away)
    missing_state = ReviewState(
        round_total=1,
        last_review={"snapshot": {**m1["snapshots"]["current"], "pr_head": "f" * 40}},
    )
    m5 = run_collect("unavailable", new_base, head3, missing_state)
    assert m5["comparison"]["strategy"] == "unavailable"
    assert m5["context_gaps"]

    # 6. Releases branch resolves non-SHA tag via callback
    git_run(upstream, "tag", "v0.9.0")
    m6 = run_collect("release", new_base, head3, ReviewState(), ref="releases/v0.9")
    assert m6["snapshots"]["current"]["upstream"] == upstream_sha


def test_diff_artifacts_structural_and_symbols(tmp_path):
    """Integration test for real difft structural diff and tree-sitter Python symbol extraction."""
    if not shutil.which("difft"):
        pytest.skip("difft not installed")
    try:
        import tree_sitter_python  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"tree_sitter_python unavailable: {exc}")

    repo, _, _, base_sha, _ = init_git_repos(tmp_path)
    head = write_and_commit(
        repo,
        {
            "src/app.py": "class Box:\n    def calc(self, x):\n        return x * 2\n",
            "src/broken.py": "def bad(:\n    pass\n",
        },
        "modify and break",
    )
    out = tmp_path / "ctx"
    out.mkdir()
    gaps: list[str] = []
    registry = [{"name": "core", "paths": ["src/*.py"]}]
    info = data_mod.write_diff_bundle(repo, out, "pr", base_sha, head, registry, gaps)
    assert (out / info["structural_diff"]).read_text().strip()
    symbols = json.loads((out / info["symbols"]).read_text())
    app_entry = next(entry for entry in symbols if entry["path"] == "src/app.py")
    assert any(s["name"] == "calc" for s in app_entry["old_symbols"])
    assert any(s["name"] == "Box.calc" for s in app_entry["new_symbols"])
    assert any("Incomplete Python syntax tree" in gap for gap in gaps)


# --- 4. Agent execution, StageProgressLogger & validators ---


def test_run_agent_archives_and_streams_progress(tmp_path, monkeypatch, capsys, env_gh):
    _, _, cfg = env_gh
    fast_cfg = dataclasses.replace(cfg, subagent_poll_interval=0.03, subagent_report_interval=0.05)
    tool = tmp_path / "dsh"
    stage = tmp_path / "run" / "lead"
    tool.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        "assert sys.stdin.read() == 'review prompt'\n"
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
        "time.sleep(0.12)\n"
        "with child_s.open('a') as fh:\n"
        "    fh.write(json.dumps({'type': 'step/start', 'data': {'step': 8}}) + '\\n')\n"
        "    fh.write(json.dumps({'type': 'turn/end', 'data': {'turn': 1}}) + '\\n')\n"
        "time.sleep(0.08)\n"
        "emit({'type': 'final', 'reason': {'kind': 'completed'}, 'text': 'All done.'})\n"
        "print('diag info', file=sys.stderr)\n"
    )
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    patch = [
        *dsh_mod.build_base_patch(stage, "high", fast_cfg),
        {"id": "subagent", "config": {"maxActiveSubagents": 3, "maxDepth": 1}},
    ]
    dsh_mod.run_dsh(stage, patch, "review prompt", fast_cfg, track_subagents=True)

    assert (stage / "prompt.md").read_text() == "review prompt"
    assert (stage / "answer.txt").read_text() == "All done."
    assert (stage / "stderr.log").read_text() == "diag info\n"
    plugins = {p["id"]: p for p in json.loads((stage / "patch.yml").read_text())}
    assert plugins["subagent"]["config"]["maxActiveSubagents"] == 3
    out = capsys.readouterr().out
    assert "::group::Running lead (test-model, high)" in out
    assert "step 1 · read lead.json" in out
    assert "step 2 · subagent reviewer-1: Review A" in out
    assert "(0/1 done) reviewer-1: step 5 (bash)" in out
    assert "✓ reviewer-1 done (8 steps)" in out
    assert "completed (2 steps)" in out
    assert "::endgroup::" in out


@pytest.mark.parametrize(
    ("script", "exc_type", "pattern"),
    [
        ("import sys; print('gateway 502', file=sys.stderr); sys.exit(2)", subprocess.CalledProcessError, ""),
        ("pass", RuntimeError, "emitted no DSH events"),
        ('print(\'{"type":"status"}\')', RuntimeError, "without a final DSH event"),
        ('print(\'{"type":"final","reason":{"kind":"max_steps"},"text":""}\')', RuntimeError, "max_steps"),
    ],
)
def test_run_agent_failure_modes(tmp_path, monkeypatch, capsys, env_gh, script, exc_type, pattern):
    _, _, cfg = env_gh
    tool = tmp_path / "dsh"
    tool.write_text(f"#!{sys.executable}\n{script}\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    patch = dsh_mod.build_base_patch(tmp_path / "stage", "low", cfg)
    with pytest.raises(exc_type, match=pattern or None):
        dsh_mod.run_dsh(tmp_path / "stage", patch, "prompt", cfg)
    captured = capsys.readouterr()
    assert "::endgroup::" in captured.out
    if exc_type is subprocess.CalledProcessError:
        assert "gateway 502" in captured.err


def test_check_plan_rules(env_gh):
    _, _, cfg = env_gh
    manifest = {
        "comparison": {"strategy": "direct"},
        "code": {
            "pr": {
                "changed_files": [
                    {"path": "a.py", "status": "M"},
                    {"path": "b.py", "status": "R100", "old_path": "old.py"},
                    {"path": "docs/guide.md", "status": "M"},
                ]
            },
            "round": {"changed_files": [{"path": "a.py", "status": "M"}]},
        },
        "required_paths": ["a.py", "docs/guide.md"],
        "knowledge_base": {
            "rule_index": [
                {"path": "L0/general.md", "rules": ["general#bug", "general#test"]},
                {"path": "L1/checklist.md", "rules": ["L1#style"]},
                {"path": "L2/doc-quality/checklist.md", "rules": []},
            ]
        },
        "interaction": {"pending_comment_keys": ["review:10"]},
    }
    interactions = {
        "operator_note": {"body": "focus"},
        "required_finding_ids": ["F001"],
        "findings": [
            {"id": "F001", "status": "open", "path": "a.py"},
            {"id": "F002", "status": "open", "path": "old.py"},
        ],
    }
    valid_plan = {
        "pr_intent": "Fix bug",
        "round_context": "Recheck a.py",
        "focus_reply": "Rechecking a.py.",
        "inherited_scope": "",
        "groups": [
            {
                "scope": "Core",
                "paths": ["a.py", "docs/guide.md"],
                "rules": ["general#bug"],
                "open_ended": True,
                "finding_ids": ["F001"],
                "comment_keys": ["review:10"],
            },
            {
                "scope": "Tests and docs compliance",
                "paths": ["a.py", "docs/guide.md"],
                "rules": ["general#test", "L1#style", "L2/doc-quality/checklist.md"],
                "open_ended": False,
                "finding_ids": [],
                "comment_keys": [],
            },
        ],
    }
    val_mod.check_plan(valid_plan, manifest, interactions, cfg)

    bad = deepcopy(valid_plan)
    bad["focus_reply"] = " "
    with pytest.raises(ValueError, match="focus_reply"):
        val_mod.check_plan(bad, manifest, interactions, cfg)

    bad = deepcopy(valid_plan)
    bad["groups"][0]["paths"] = ["a.py", "outside.py"]
    with pytest.raises(ValueError, match="outside the current PR diff"):
        val_mod.check_plan(bad, manifest, interactions, cfg)

    # Overlapping open_ended or partial L0 rules are allowed (prompt guidance only)
    relaxed = deepcopy(valid_plan)
    relaxed["groups"][1]["open_ended"] = True
    relaxed["groups"][1]["rules"] = ["L1#style", "L2/doc-quality/checklist.md"]
    val_mod.check_plan(relaxed, manifest, interactions, cfg)

    # Exceeding max_reviewers is rejected during soft and hard check
    too_many = deepcopy(valid_plan)
    too_many["groups"] = [
        {
            "scope": f"G{i}",
            "paths": ["a.py", "docs/guide.md"],
            "rules": ["L0/general.md"],
            "finding_ids": [],
            "comment_keys": [],
        }
        for i in range(cfg.max_reviewers + 1)
    ]
    too_many["groups"][0]["finding_ids"] = ["F001"]
    too_many["groups"][0]["comment_keys"] = ["review:10"]
    with pytest.raises(ValueError, match="Too many groups"):
        val_mod.check_plan(too_many, manifest, interactions, cfg)

    bad = deepcopy(valid_plan)
    bad["groups"][1]["rules"] = ["general#test", "L1#missing"]
    with pytest.raises(ValueError, match="Unknown rule entry"):
        val_mod.check_plan(bad, manifest, interactions, cfg)

    # Assigning renamed file b.py requires open finding on old.py (F002)
    bad = deepcopy(valid_plan)
    bad["groups"][0]["paths"] = ["a.py", "b.py", "docs/guide.md"]
    with pytest.raises(ValueError, match="F002"):
        val_mod.check_plan(bad, manifest, interactions, cfg)


def test_diff_anchors_check_note_and_validate_cli(tmp_path, monkeypatch, capsys):
    out = tmp_path / "run"
    ctx = out / "data"
    (ctx / "pr").mkdir(parents=True)
    (out / "agents/lead").mkdir(parents=True)
    (out / "agents/reporter").mkdir(parents=True)
    (ctx / "pr/raw.diff").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3\n"
    )
    pr_meta = {"raw_diff": "pr/raw.diff", "changed_files": [{"path": "a.py", "status": "M"}]}
    anchors = cfg_mod.diff_anchors(pr_meta, ctx)
    assert anchors == {"a.py": {2: 1}}

    group = {"id": "G1", "paths": ["a.py"], "finding_ids": ["F001"], "comment_keys": ["review:1"]}
    note = {
        "group_id": "G1",
        "candidates": [
            {
                "id": "C1",
                "path": "a.py",
                "line": 2,
                "evidence": "Bad value.",
                "replacement": {"start_line": 2, "code": "y = 3"},
            }
        ],
        "handoffs": [],
        "rechecks": [{"id": "F001", "status": "resolved", "evidence": "Fixed."}],
        "feedback": [{"id": "review:1", "evidence": "Confirmed."}],
    }
    val_mod.check_note(note, group, anchors)

    bad_note = deepcopy(note)
    bad_note["candidates"][0]["line"] = 3
    with pytest.raises(ValueError, match="not a changed RIGHT line"):
        val_mod.check_note(bad_note, group, anchors)

    manifest = {
        "comparison": {"strategy": "direct"},
        "code": {"pr": pr_meta, "round": None},
        "required_paths": ["a.py"],
        "interaction": {"pending_comment_keys": ["review:1"]},
    }
    interactions = {
        "findings": [
            {"id": "F001", "status": "open", "pending_comments": [{"key": "review:1"}]},
            {"id": "F002", "status": "waived", "pending_comments": []},
        ],
        "required_finding_ids": ["F001"],
    }
    cfg_mod.dump_json(ctx / "manifest.json", manifest)
    cfg_mod.dump_json(ctx / "interactions.json", interactions)
    cfg_mod.dump_json(out / "agents/lead/lead.json", {"mode": "direct", "reviewers": {"reviewer-1": group}})
    cfg_mod.dump_json(out / "agents/lead/reviewer-1.json", note)
    result = {
        "summary": "- Fixed F001, opened one issue.",
        "findings": [
            {
                "source": "G1/C1",
                "path": "a.py",
                "line": 2,
                "severity": "SHOULD-FIX",
                "rule": "general#bug",
                "title": "Wrong value",
                "body": "- `y` should be 3.",
                "suggestion": "Set `y = 3`.",
                "replacement": {"start_line": 2, "code": "y = 3"},
            }
        ],
        "updates": [{"id": "F001", "status": "resolved", "evidence": "Fixed in patch."}],
        "responses": [{"finding_id": "F001", "comment_key": "review:1", "body": "Confirmed fixed."}],
    }
    res_path = out / "agents/reporter/result.json"
    cfg_mod.dump_json(res_path, result)
    monkeypatch.setattr(sys, "argv", ["cli.py", "validate", str(res_path)])
    cli.main()
    assert capsys.readouterr().out.strip() == "OK"

    res_path.write_text("{")
    with pytest.raises(SystemExit, match="Validation failed: JSONDecodeError"):
        cli.main()


def test_stage_dispatch_empty_direct_and_coordinated(tmp_path, monkeypatch, env_gh):
    fake, ws, cfg = env_gh
    out = tmp_path / "out"
    head_root = tmp_path / "sources/head"
    (head_root / "vllm-ascend").mkdir(parents=True)
    (head_root / "vllm").mkdir(parents=True)
    (out / "data/pr").mkdir(parents=True)
    (out / "data/pr/raw.diff").write_text("")
    manifest = {
        "review": {"pr_number": 42, "title": "Fix bug", "round": 1},
        "repository": {
            "head_root": str(head_root),
            "head_worktree": str(head_root / "vllm-ascend"),
            "upstream_path": str(head_root / "vllm"),
            "last_worktree": None,
        },
        "comparison": {"strategy": "initial"},
        "knowledge_base": {
            "path": str(ws / cfg_mod.AGENT_REVIEW_DIR),
            "matched_domains": ["core"],
            "rule_index": [
                {"path": "L0/general.md", "rules": ["general#bug"]},
                {"path": "L1/checklist.md", "rules": ["L1#style"]},
            ],
        },
        "code": {
            "pr": {
                "raw_diff": "pr/raw.diff",
                "changed_files": [{"path": "a.py", "status": "M", "added": 1, "deleted": 0, "domains": ["core"]}],
                "stats": {
                    "total_files": 1,
                    "added_lines": 1,
                    "deleted_lines": 0,
                    "total_lines": 1,
                    "upstream_pin_changed": False,
                },
            },
            "round": None,
        },
        "required_paths": ["a.py"],
        "interaction": {"required_finding_ids": [], "pending_comment_keys": []},
    }
    interactions = {"findings": [], "required_finding_ids": [], "last_published_review": {"summary": "Prior summary"}}
    cfg_mod.dump_json(out / "data/manifest.json", manifest)
    cfg_mod.dump_json(out / "data/interactions.json", interactions)

    calls = []
    pre_plan: dict = {}
    omit_rechecks = False

    def fake_run_dsh(stage_dir, patch, prompt, run_cfg, **kwargs):
        calls.append((stage_dir.name, patch, prompt, kwargs))
        stage_dir.mkdir(parents=True, exist_ok=True)
        if stage_dir.name == "preprocessor":
            cfg_mod.dump_json(stage_dir / "plan.json", pre_plan)
        elif stage_dir.name == "lead":
            dispatch = json.loads((stage_dir / "lead.json").read_text())["reviewers"]
            for name, grp in dispatch.items():
                rechecks = (
                    []
                    if omit_rechecks
                    else [{"id": fid, "status": "open", "evidence": "Checked."} for fid in grp["finding_ids"]]
                )
                cfg_mod.dump_json(
                    stage_dir / f"{name}.json",
                    {"group_id": grp["id"], "candidates": [], "handoffs": [], "rechecks": rechecks, "feedback": []},
                )
        elif stage_dir.name == "reporter":
            cfg_mod.dump_json(
                stage_dir / "result.json",
                {"summary": "- Done.", "findings": [], "updates": [], "responses": []},
            )

    monkeypatch.setattr(pre_mod, "run_dsh", fake_run_dsh)
    monkeypatch.setattr(rev_mod, "run_dsh", fake_run_dsh)
    monkeypatch.setattr(lead_mod, "run_dsh", fake_run_dsh)
    monkeypatch.setattr(rep_mod, "run_dsh", fake_run_dsh)

    custom_cfg = dataclasses.replace(
        cfg,
        max_reviewers=3,
        dsh={**cfg.dsh, "efforts": {**cfg.dsh["efforts"], "lead": "low", "reviewer": "high"}},
    )
    ctx = RunContext(
        repo="repos/org/repo",
        request=AuthRequest(pr=42, command="/ai-review", argument="", actor="author", comment_id=1),
        cfg=custom_cfg,
        gh=fake,
        workspace=ws,
        output=out,
        sources=tmp_path / "sources",
        pull=fake.pull,
        state=ReviewState(),
        summary_id=None,
    )

    # Preprocessor hard-validates plan.json directly (no silent cap/repair).
    pre_plan = {"pr_intent": "Fix", "round_context": "R1", "groups": []}
    with pytest.raises(ValueError, match="Required paths not covered"):
        pre_mod.Preprocessor(ctx).start()
    assert "Max groups: `3`" in calls[-1][2]

    pre_plan = {
        "pr_intent": "Fix",
        "round_context": "R1",
        "groups": [
            {
                "scope": "Core",
                "reason": "Check logic",
                "paths": ["a.py"],
                "rules": ["L0/general.md", "L1#nonexistent"],
                "open_ended": True,
                "finding_ids": [],
                "comment_keys": [],
            }
        ],
    }
    with pytest.raises(ValueError, match="Unknown rule entry"):
        pre_mod.Preprocessor(ctx).start()

    pre_plan["groups"][0]["rules"] = ["L0/general.md"]
    validated_plan = pre_mod.Preprocessor(ctx).start()
    assert validated_plan["groups"][0]["rules"] == ["L0/general.md"]

    calls.clear()
    plan_base = {"pr_intent": "Fix", "round_context": "ctx"}
    cfg_mod.dump_json(ctx.plan_path, {**plan_base, "groups": []})
    mode, notes = lead_mod.ReviewStage(ctx).start()
    assert mode == "empty" and notes == [] and calls == []
    res = rep_mod.Reporter(ctx).start()
    assert res["summary"] == "Prior summary"

    g1 = {
        "scope": "Core",
        "reason": "Check logic",
        "paths": ["a.py"],
        "rules": ["L0/general.md"],
        "open_ended": True,
        "finding_ids": ["F001"],
        "comment_keys": [],
    }
    g2 = {
        "scope": "Style",
        "reason": "Check hygiene",
        "paths": ["a.py"],
        "rules": ["L1#style"],
        "open_ended": False,
        "finding_ids": [],
        "comment_keys": [],
    }
    cfg_mod.dump_json(ctx.plan_path, {**plan_base, "groups": [g1]})
    mode, notes = lead_mod.ReviewStage(ctx).start()
    assert mode == "direct" and len(notes) == 1
    stage_name, direct_patch, _, direct_kw = calls[-1]
    assert stage_name == "lead"
    assert next(p for p in direct_patch if p.get("id") == "agent-default-model")["config"]["reasoningEffort"] == "high"
    assert direct_kw["cwd"] == head_root.resolve()
    assert {"id": "tool-executor-ptc", "disabled": False} in direct_patch
    assert any("insert" in p and p["insert"][0]["id"] == "review-serena" for p in direct_patch)
    pyright_cfg = json.loads((head_root / "pyrightconfig.json").read_text())
    assert pyright_cfg["include"] == ["vllm-ascend", "vllm/vllm"]
    assert (head_root / ".serena/project.yml").exists()
    assert (out / "agents/lead/.serena/serena_config.yml").exists()

    # Coordinated mode uses lead effort for Lead and explicit agentOptions.reasoningEffort for subagent Reviewers.
    cfg_mod.dump_json(ctx.plan_path, {**plan_base, "groups": [g1, g2]})
    mode, notes = lead_mod.ReviewStage(ctx).start()
    assert mode == "coordinated" and len(notes) == 2
    stage_name, coord_patch, _, coord_kw = calls[-1]
    assert stage_name == "lead" and coord_kw["track_subagents"] is True
    assert next(p for p in coord_patch if p.get("id") == "agent-default-model")["config"]["reasoningEffort"] == "low"
    subagent_cfg = next(p for p in coord_patch if p.get("id") == "tool-subagent")
    assert subagent_cfg["config"]["agentPreset"] == "review-ptc-serena"
    assert subagent_cfg["config"]["agentOptions"] == {"reasoningEffort": "high"}
    insert_block = next(p["insert"] for p in coord_patch if "insert" in p)
    inserted = {item["id"]: item for item in insert_block}
    preset_plugin_ids = [p["id"] for p in inserted["preset-review-ptc-serena"]["config"]["plugins"]]
    assert preset_plugin_ids == ["review-persona", "tool-executor-ptc", "review-serena"]
    lead_data = json.loads((out / "agents/lead/lead.json").read_text())
    assert "## Owned by other groups (DO NOT audit)" in lead_data["reviewers"]["reviewer-1"]["prompt"]
    assert "`L1#style`" in lead_data["reviewers"]["reviewer-1"]["prompt"]

    # Reporter writes handoff.json to disk and passes its file path rather than inlining JSON in prompt.
    cfg_mod.dump_json(
        out / "data/interactions.json",
        {**interactions, "findings": [{"id": "F001", "status": "waived", "pending_comments": []}]},
    )
    rep_mod.Reporter(ctx).start()
    assert ctx.handoff_path.is_file()
    assert str(ctx.handoff_path) in calls[-1][2]

    # Missing assigned recheck in reviewer output is caught by validate_file hard check.
    omit_rechecks = True
    cfg_mod.dump_json(ctx.plan_path, {**plan_base, "groups": [g1]})
    with pytest.raises(ValueError, match="rechecks: missing \\['F001'\\]"):
        lead_mod.ReviewStage(ctx).start()


# --- 5. Publishing & top-level review lifecycle ---


def test_finding_body_and_replacement_view(tmp_path, env_gh):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.py").write_text("line1\nold_code\nline3\n")
    anchors = {"a.py": {2: 2, 3: 2}}

    preview, suggest = render_mod.replacement_view("a.py", 2, {"start_line": 2, "code": "new_code"}, wt, anchors)
    assert suggest is True
    f = {
        "id": "F001",
        "path": "a.py",
        "line": 2,
        "severity": "MUST-FIX",
        "rule": "general#bug",
        "title": "Fix it",
        "body": "- Broken.",
        "suggestion": "Use `new_code`.",
        "head": HEAD_SHA,
        "status": "open",
    }
    body = render_mod.render_finding_body(
        f,
        "https://github.com/org/repo/pull/42#issuecomment-500",
        "https://rule",
        True,
        replacement={"start_line": 2, "code": "new_code"},
        preview=preview,
        suggestion_mode=True,
    )
    assert body.splitlines()[1].startswith("![MUST-FIX](")
    assert "**F001 · Fix it**" in body.splitlines()[1]
    assert "[Summary](https://github.com/org/repo/pull/42#issuecomment-500)" in body
    assert "```suggestion\nnew_code\n```" in body
    assert cfg_mod.decode_hidden_json(body, cfg_mod.FINDING_DATA_MARKER)["id"] == "F001"

    preview2, suggest2 = render_mod.replacement_view(
        "a.py", 2, {"start_line": 1, "code": "```\ncode\n```"}, wt, anchors
    )
    assert suggest2 is False
    body2 = render_mod.render_finding_body(
        f,
        "https://summary",
        None,
        True,
        replacement={"start_line": 1, "code": "```\ncode\n```"},
        preview=preview2,
        suggestion_mode=False,
    )
    assert "````diff\n" in body2


def test_post_batch_review_fallback_and_rollback(tmp_path, env_gh):
    fake, _, _ = env_gh
    out = tmp_path / "pub"
    out.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.py").write_text("x = 1\ny = 2\n")
    anchors = {"a.py": {2: 1}}

    fake.fail_inline_paths.add("a.py")
    f = {
        "id": "F001",
        "path": "a.py",
        "line": 2,
        "severity": "SHOULD-FIX",
        "rule": "general#bug",
        "title": "Issue",
        "body": "- Detail.",
        "suggestion": "Fix.",
        "head": HEAD_SHA,
        "status": "open",
    }
    pub_mod.post_batch_review(
        fake, "PR_42", HEAD_SHA, "https://summary", [(f, {"start_line": 2, "code": "y = 3"})], {}, str(wt), anchors, out
    )
    assert f["anchor_kind"] == "file"
    assert len(fake.submitted_reviews) == 1
    assert "```diff\n" in fake.pull_comments_map[f["comment_id"]]["body"]

    fake.fail_file_paths.add("a.py")
    with pytest.raises(subprocess.CalledProcessError):
        pub_mod.post_batch_review(
            fake, "PR_42", HEAD_SHA, "https://summary", [(dict(f), None)], {}, str(wt), anchors, out
        )
    assert len(fake.deleted_reviews) == 1


def test_publish_round_updates_replies_and_resolution(tmp_path, env_gh):
    fake, ws, cfg = env_gh
    out = tmp_path / "out"
    (out / "data").mkdir(parents=True)
    root1 = fake.add_pull_comment(f"{cfg_mod.FINDING_MARKER}\nF001", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    root2 = fake.add_pull_comment(f"{cfg_mod.FINDING_MARKER}\nF002", login="ai-bot", user_id=BOT_ID, user_type="Bot")
    findings = [
        {
            "id": "F001",
            "path": "a.py",
            "line": 1,
            "severity": "MUST-FIX",
            "rule": "general#bug",
            "title": "Bug",
            "status": "open",
            "comment_id": root1["id"],
            "thread_id": "T1",
            "url": root1["html_url"],
        },
        {
            "id": "F002",
            "path": "b.py",
            "line": 2,
            "severity": "SHOULD-FIX",
            "rule": "general#bug",
            "title": "Warn",
            "status": "open",
            "comment_id": root2["id"],
            "thread_id": "T2",
            "url": root2["html_url"],
        },
    ]
    sid, state = seed_summary(fake, cfg, findings, round_total=1, budget_used=1)
    cmd = fake.add_issue_comment("/ai-review")
    manifest = {
        "snapshots": {"current": {"knowledge_base_revision": KB_SHA}},
        "knowledge_base": {"rule_index": []},
        "code": {"pr": {"raw_diff": "pr/raw.diff", "changed_files": []}},
        "repository": {"head_worktree": ""},
    }
    interactions = {
        "findings": [
            {
                "id": "F001",
                "pending_comments": [{"key": "review:9", "author": "author", "url": "https://reply9"}],
            },
            {"id": "F002", "pending_comments": []},
        ]
    }
    cfg_mod.dump_json(out / "data/manifest.json", manifest)
    cfg_mod.dump_json(out / "data/interactions.json", interactions)
    long_evidence = "Downgraded after checking callers. " + ("Detail sentence. " * 20)
    result = {
        "summary": "- Resolved F001, downgraded F002.",
        "elapsed": 25,
        "findings": [],
        "updates": [
            {"id": "F001", "status": "resolved", "evidence": "Redundant update text"},
            {"id": "F002", "status": "open", "severity": "NIT", "evidence": long_evidence},
        ],
        "responses": [{"finding_id": "F001", "comment_key": "review:9", "body": "Confirmed fixed!"}],
    }
    ctx = RunContext(
        repo="repos/org/repo",
        request=AuthRequest(
            pr=42, command="/ai-review", argument="", actor="author", comment_id=cmd["id"], comment_url="https://cmd"
        ),
        cfg=cfg,
        gh=fake,
        workspace=ws,
        output=out,
        sources=tmp_path / "src",
        pull=fake.pull,
        state=state,
        summary_id=sid,
    )
    pub_mod.publish_round(ctx, result)

    f1_reply = next(c["body"] for c in fake.pull_comments_map.values() if c["in_reply_to_id"] == root1["id"])
    assert f1_reply.startswith(f"**R2** · `{HEAD_SHA[:12]}` · Resolved\n\n> Re: [`@author`](https://reply9)")
    assert "<details>" not in f1_reply
    assert "Redundant update text" not in f1_reply
    assert fake.resolved_threads == ["T1"]

    f2_reply = next(c["body"] for c in fake.pull_comments_map.values() if c["in_reply_to_id"] == root2["id"])
    assert f2_reply.startswith(f"**R2** · `{HEAD_SHA[:12]}` · Severity updated · SHOULD-FIX → NIT\n\n<details>\n")
    assert "<summary>Details</summary>" in f2_reply
    assert "Downgraded after checking callers." in f2_reply

    # Updated finding states are persisted on their own comments and reloaded cleanly.
    _, reloaded = state_mod.load_state(fake)
    by_id = {f["id"]: f for f in reloaded.findings}
    assert by_id["F001"]["status"] == "resolved"
    assert by_id["F002"]["severity"] == "NIT"


def test_review_end_to_end_restart_and_quota_limit(tmp_path, monkeypatch, env_gh):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    cmd_comment = fake.add_issue_comment("/ai-review check a.py")

    def fake_prepare(ctx: RunContext):
        (ctx.data_dir / "pr").mkdir(parents=True, exist_ok=True)
        (ctx.data_dir / "pr/raw.diff").write_text("diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1 +1 @@\n+x = 1\n")
        cfg_mod.dump_json(ctx.interactions_path, {"findings": [], "required_finding_ids": []})
        cfg_mod.dump_json(
            ctx.manifest_path,
            {
                "snapshots": {"current": {"knowledge_base_revision": KB_SHA, "pr_head": ctx.pr_head}},
                "knowledge_base": {"path": str(ws / cfg_mod.AGENT_REVIEW_DIR), "rule_index": []},
                "code": {"pr": {"raw_diff": "pr/raw.diff", "changed_files": [{"path": "a.py", "status": "M"}]}},
                "repository": {"head_worktree": str(ctx.sources / "head/vllm-ascend")},
            },
        )

    def fake_pre_start(self):
        plan = {"focus_reply": "Checking a.py.", "groups": [{"scope": "A"}]}
        cfg_mod.dump_json(self.ctx.plan_path, plan)
        return plan

    def fake_stage_start(self):
        self.ctx.mode = "direct"
        self.ctx.groups_count = 1
        return "direct", [{"group_id": "G1"}]

    def fake_rep_start(self):
        return {
            "summary": "- Checked `a.py`, no blocking issues.",
            "findings": [],
            "updates": [],
            "responses": [],
        }

    monkeypatch.setattr(pipe_mod, "prepare_all", fake_prepare)
    monkeypatch.setattr(pipe_mod.Preprocessor, "start", fake_pre_start)
    monkeypatch.setattr(pipe_mod.ReviewStage, "start", fake_stage_start)
    monkeypatch.setattr(pipe_mod.Reporter, "start", fake_rep_start)

    request = {
        "pr": 42,
        "command": "/ai-review",
        "argument": "check a.py",
        "actor": "author",
        "comment_id": cmd_comment["id"],
        "comment_url": cmd_comment["html_url"],
    }
    for name in ("run1", "run-limit", "run-restart"):
        (tmp_path / name).mkdir()
    pipe_mod.run_review("repos/org/repo", request, {}, ws, tmp_path / "run1")
    assert cfg_mod.AI_REVIEW_PASSED_LABEL in fake.label_names
    assert fake.statuses == [(HEAD_SHA, "pending"), (HEAD_SHA, "success")]
    metrics = json.loads((tmp_path / "run1/metrics.json").read_text())
    assert metrics["tool_mode"] == "ptc" and metrics["code_search"] == "serena"
    cmd_body = fake.issue_comments_map[cmd_comment["id"]]["body"]
    assert "**AI Review · Round 1 completed" in cmd_body
    assert "<summary>Review focus</summary>\n\nChecking a.py." in cmd_body
    assert "<summary>Round 1 summary</summary>" in cmd_body

    # Budget limit rejects /ai-review
    sid, state = state_mod.load_state(fake)
    state.budget_used = cfg.max_rounds
    state_mod.save_summary(fake, state, sid, cfg)
    limit_cmd = fake.add_issue_comment("/ai-review")
    pipe_mod.run_review(
        "repos/org/repo",
        {**request, "argument": "", "comment_id": limit_cmd["id"], "comment_url": limit_cmd["html_url"]},
        {},
        ws,
        tmp_path / "run-limit",
    )
    assert "Round limit reached" in fake.issue_comments_map[limit_cmd["id"]]["body"]

    # /ai-review-restart ignores prior state and starts fresh at Round 1
    restart_cmd = fake.add_issue_comment("/ai-review-restart")
    pipe_mod.run_review(
        "repos/org/repo",
        {**request, "command": "/ai-review-restart", "argument": "", "comment_id": restart_cmd["id"]},
        {},
        ws,
        tmp_path / "run-restart",
    )
    _, restarted = state_mod.load_state(fake)
    assert restarted.round_total == 1 and restarted.budget_used == 1


@pytest.mark.parametrize("drift", ["head", "base", "unlabeled", "closed"])
def test_review_discards_when_pr_changed_before_publish(tmp_path, monkeypatch, env_gh, drift):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    seed_summary(fake, cfg)
    cmd = fake.add_issue_comment("/ai-review")

    def mutate_during_review(self):
        if drift == "head":
            fake.pull["head"]["sha"] = HEAD_SHA_2
        elif drift == "base":
            fake.pull["base"]["ref"] = "releases/v0.9"
        elif drift == "unlabeled":
            fake.set_labels()
        elif drift == "closed":
            fake.pull["state"] = "closed"
        return {"summary": "- Done.", "findings": [], "updates": [], "responses": []}

    monkeypatch.setattr(pipe_mod, "prepare_all", lambda ctx: None)
    monkeypatch.setattr(pipe_mod.Preprocessor, "start", lambda self: {"groups": []})
    monkeypatch.setattr(pipe_mod.ReviewStage, "start", lambda self: ("empty", []))
    monkeypatch.setattr(pipe_mod.Reporter, "start", mutate_during_review)

    out = tmp_path / f"run-{drift}"
    out.mkdir()
    request = {"pr": 42, "command": "/ai-review", "argument": "", "actor": "author", "comment_id": cmd["id"]}
    pipe_mod.run_review("repos/org/repo", request, {}, ws, out)

    assert fake.statuses == [(HEAD_SHA, "pending"), (HEAD_SHA, "error")]
    assert cfg_mod.AI_REVIEW_PASSED_LABEL not in fake.label_names
    assert "Round discarded" in fake.issue_comments_map[cmd["id"]]["body"]


def test_review_failure_sets_error_status_and_feedback(tmp_path, monkeypatch, env_gh):
    fake, ws, cfg = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    seed_summary(fake, cfg)
    cmd = fake.add_issue_comment("/ai-review")
    monkeypatch.setattr(pipe_mod, "prepare_all", lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")))

    out = tmp_path / "run-fail"
    out.mkdir()
    request = {"pr": 42, "command": "/ai-review", "argument": "", "actor": "author", "comment_id": cmd["id"]}
    with pytest.raises(RuntimeError, match="boom"):
        pipe_mod.run_review("repos/org/repo", request, {}, ws, out)
    assert fake.statuses == [(HEAD_SHA, "pending"), (HEAD_SHA, "error")]
    assert "Run failed" in fake.issue_comments_map[cmd["id"]]["body"]


def test_main_authorize_writes_github_output(tmp_path, monkeypatch, env_gh):
    fake, _, _ = env_gh
    fake.set_labels(cfg_mod.AI_REVIEW_LABEL)
    event_path = tmp_path / "event.json"
    gh_out = tmp_path / "github_output"
    cfg_mod.dump_json(event_path, fake.command_event("/ai-review", actor="author"))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setattr(sys, "argv", ["cli.py", "authorize"])
    cli.main()
    line = gh_out.read_text().strip()
    assert line.startswith("request=")
    assert json.loads(line.removeprefix("request="))["command"] == "/ai-review"


def test_redact_artifact_and_cli(tmp_path, monkeypatch):
    artifact = tmp_path / "run"
    nested = artifact / "lead/sessions/child"
    nested.mkdir(parents=True)
    key = b"super-secret-token"
    (nested / "session.v4.jsonl").write_bytes(b'{"k":"' + key + b'"}\n')
    log = artifact / "review.log"
    log.write_bytes(b"header " + key + b"\n")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(key)
    (artifact / "escape.link").symlink_to(outside)
    (artifact / "inside.link").symlink_to(log)

    cli.redact_artifact(artifact, key)
    assert (nested / "session.v4.jsonl").read_bytes() == b'{"k":"' + b"*" * len(key) + b'"}\n'
    assert log.read_bytes() == b"header " + b"*" * len(key) + b"\n"
    assert not (artifact / "escape.link").is_symlink()
    assert (artifact / "inside.link").is_symlink()
    assert outside.read_bytes() == key

    log.write_text("Model error\n")
    monkeypatch.delenv("AI_REVIEW_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["cli.py", "redact-artifact", str(artifact)])
    cli.main()
    assert log.read_text() == "Model error\n"
