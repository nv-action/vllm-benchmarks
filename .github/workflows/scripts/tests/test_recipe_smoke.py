from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import recipe_smoke as rs
import yaml

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1" * 40
HF_ID = "Qwen/Qwen3.8-27B"


def _metadata() -> dict[str, Any]:
    return {
        "hf_id": HF_ID,
        "meta": {
            "hardware": {"ascend_910b": "verified", "ascend_910c": "supported", "ascend_950dt": "unsupported"},
            "default_variant": {"ascend_910b": "ascend_w8a8", "ascend_910c": "ascend_w8a8"},
            "supported_variants": {"ascend_910b": ["default", "ascend_w8a8"], "ascend_910c": ["ascend_w8a8"]},
        },
    }


def _render(**overrides: Any) -> dict[str, Any]:
    data = {
        "hf_id": HF_ID,
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "deploy_type": "single_node",
        "node_count": 1,
        "selection": {"hardware": "ascend_910b", "variant": "ascend_w8a8", "adjusted": [], "pd": None},
        "source": {"overlays": [{"source": "vllm-ascend", "sha": HEAD}]},
        "argv": [
            "vllm",
            "serve",
            "Eco-Tech/Qwen3.8-27B-w8a8",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
            "--served-model-name",
            "qwen3.8",
            "--tensor-parallel-size",
            "2",
            "--data-parallel-size",
            "2",
        ],
        "env": {"HCCL_BUFFSIZE": "512", "LD_LIBRARY_PATH": "/opt/custom:$LD_LIBRARY_PATH"},
    }
    data.update(overrides)
    return data


def _spec(**render):
    identity = {"recipe_id": HF_ID, "hardware": "ascend_910b", "variant": "ascend_w8a8"}
    return rs.build_probe_spec(identity, _render(**render))


class FakeGitHub:
    def __init__(self):
        self.pull = {
            "number": 42,
            "state": "open",
            "base": {"ref": "main"},
            "head": {"sha": HEAD},
            "user": {"login": "author"},
        }
        self.comment = {
            "id": 7,
            "body": "/ci recipe",
            "user": {"login": "author", "type": "User"},
            "issue_url": "https://api.github.com/repos/o/r/issues/42",
        }
        self.creations = []
        self.comments: list[dict[str, Any]] = []
        self.issue_comments: list[str] = []
        self.labels: set[str] = set()
        self.nudged: list[int] = []
        self.reactions: list[str] = []
        self.permission: dict[str, Any] = {"role_name": "triage"}
        self.dispatch_status = 204
        self.files = [{"status": "modified", "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml", "sha": "s1"}]
        self.remote_files = [self.files[0].copy()]
        self.remote_head = "c" * 40
        self.pulls: dict[int, dict[str, Any]] = {42: self.pull, 99: {**self.pull, "head": {"sha": HEAD}}}
        self.remote_requires_public_read = True
        self._next_id = 500

    def request(self, method: str, path: str, token: str, payload: dict[str, Any] | None = None):
        base = "/repos/o/r"
        prefix = f"{base}/pulls/"
        if method == "GET" and path.startswith(prefix) and path[len(prefix) :].isdigit():
            number = int(path[len(prefix) :])
            return (200, self.pulls[number]) if number in self.pulls else (404, None)
        if method == "GET" and path == f"{base}/issues/comments/7":
            return 200, self.comment
        if method == "GET" and path.startswith(f"{base}/collaborators/"):
            return 200, self.permission
        if method == "GET" and path.startswith(prefix) and "/files" in path:
            number = int(path[len(prefix) :].split("/", 1)[0])
            return (200, self.files) if number in self.pulls else (404, None)
        remote_prefix = "/repos/vllm-project/vllm-ascend/pulls/99"
        if method == "GET" and (path == remote_prefix or path.startswith(remote_prefix + "/files")):
            if self.remote_requires_public_read and token:
                return 404, None
            if path == remote_prefix:
                return 200, {"number": 99, "state": "open", "head": {"sha": self.remote_head}}
            return 200, self.remote_files
        if method == "GET" and path.startswith(f"{base}/issues/42/comments"):
            return 200, list(self.comments)
        if method == "POST" and path == f"{base}/issues/42/comments":
            comment = {
                "id": self._next_id,
                "body": payload["body"],
                "user": {"login": "github-actions[bot]", "type": "Bot"},
            }
            self._next_id += 1
            self.comments.append(comment)
            self.issue_comments.append(payload["body"])
            return 201, comment
        if method == "PATCH" and path.startswith(f"{base}/issues/comments/"):
            cid = int(path.rsplit("/", 1)[1])
            for comment in self.comments:
                if comment["id"] == cid:
                    comment["body"] = payload["body"]
                    return 200, comment
            return 404, None
        if method == "POST" and path == f"{base}/labels":
            self.creations.append(payload)
            if payload["name"] in self.labels:
                return 422, {"message": "already_exists"}
            self.labels.add(payload["name"])
            return 201, payload
        if method == "POST" and path == f"{base}/issues/42/labels":
            self.labels.update(payload["labels"])
            return 200, []
        if method == "GET" and path == f"{base}/contents/.github/workflows/bot_ci_gate_status.yaml?ref=main":
            return 200, {}
        if method == "POST" and path == f"{base}/dispatches":
            assert token == os.getenv("DISPATCH_TOKEN", "tok") and "recipe-failure" in self.labels
            assert payload["event_type"] == "ci-gate-evaluate"
            assert payload["client_payload"] == {"pr_number": 42, "head_sha": HEAD, "base_ref": "main"}
            self.nudged.append(42)
            return 204, None
        if method == "POST" and path == f"{base}/issues/comments/7/reactions":
            self.reactions.append(payload["content"])
            return 201, {}
        if method == "POST" and path == f"{base}/actions/workflows/recipe_smoke.yaml/dispatches":
            self.inputs = payload.get("inputs")
            return self.dispatch_status, None
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    def github(self, path, token, method="GET", payload=None):
        return (*self.request(method, path, token, payload), {})

    def meta(self) -> dict[str, Any] | None:
        for comment in reversed(self.comments):
            if comment["body"].startswith(rs.STATE_MARKER):
                return rs.labels.parse_state_comment(comment["body"])
        return None


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.setattr(rs.labels, "github", fake.github)
    monkeypatch.delenv("DISPATCH_TOKEN", raising=False)
    return fake


def _env(monkeypatch: pytest.MonkeyPatch, args: str = "", *, head: str = HEAD) -> None:
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("REQUEST_ID", "comment-7")
    monkeypatch.setenv("COMMENT_ID", "7")
    monkeypatch.setenv("COMMAND_ARGS", args)
    monkeypatch.delenv("RECIPES_PREVIEW_SOURCE", raising=False)
    monkeypatch.delenv("RECIPES_PREVIEW_REPO", raising=False)
    monkeypatch.setenv("RECIPES_PREVIEW_WAIT_SECONDS", "0")
    monkeypatch.setenv("RECIPES_PREVIEW_POLL_SECONDS", "0")


def _register(gh: FakeGitHub) -> None:
    rs._register("o/r", "tok", gh.pull, "comment-7", 7)


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ("--unknown x", "Unknown"),
        ("--recipe", "requires a value"),
        ("--recipe Qwen/A --recipe Qwen/B", "more than once"),
        ("--recipe ../bad", "Invalid Recipe id"),
        ("--recipe-pr 0", "positive integer"),
        ("--recipe-pr abc", "positive integer"),
        ("--preview-repo bad", "Invalid --preview-repo"),
        ("x" * 513, "too long"),
    ],
)
def test_parse_command_args_rejects_bad_input(raw: str, needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs._parse_args(raw)


def test_parse_command_args_accepts_options() -> None:
    parsed = rs._parse_args(
        "--recipe Qwen/Qwen3.8-27B --recipe-pr 99 --preview-repo vllm-project/vllm-ascend "
        "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-99-inferact-inc.vercel.app"
    )
    assert parsed["recipe"] == HF_ID and parsed["recipe_pr"] == 99
    assert parsed["preview_repo"] == "vllm-project/vllm-ascend"


def test_recipe_file_discovery_rename_removal_and_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    files = [
        {"status": "renamed", "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml"},
        {"status": "removed", "filename": "recipes/overlays/Qwen/Removed.yaml"},
        {"status": "modified", "filename": "recipes/models/OpenGVLab/InternVL3_5-38B.yaml"},
        {"status": "modified", "filename": "recipes/recipe-overlay-template.yaml"},
    ]
    assert rs._changed_recipes(files) == ["OpenGVLab/InternVL3_5-38B", HF_ID]
    full_page = [{"status": "modified", "filename": f"recipes/overlays/Qwen/M{i}.yaml"} for i in range(100)]
    monkeypatch.setattr(rs, "_gh_ok", lambda *a, **k: full_page)
    with pytest.raises(rs.RecipeSmokeError, match="too many files"):
        rs._fetch_pr_files("o/r", 42, "tok")


def test_preview_url_validation_rejects_production_other_source_and_paths() -> None:
    base = rs._preview_url("vllm-ascend", 42)
    other = rs._preview_url("vllm-ascend", 99)
    assert rs._check_preview_url(other, "vllm-ascend") == (other, 99)
    for url, needle in [
        (base.replace("https://", "http://"), "https origin"),
        ("https://recipes.vllm.ai", "Recipes preview"),
        (base.replace("vllm-ascend", "other"), "Recipes preview"),
        (base + "/model.json", "https origin"),
        (base.replace("https://", "https://u:p@"), "https origin"),
        (base + ":abc", "malformed"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs._check_preview_url(url, "vllm-ascend")


def test_select_recipe_selection_defaults_to_supported_ascend_hardware() -> None:
    assert rs.select_recipe_selection(_metadata(), HF_ID) == ("ascend_910b", "ascend_w8a8")
    legacy = _metadata()
    legacy["meta"] = {"hardware": legacy["meta"]["hardware"], "default_hardware": "ascend_910c"}
    legacy["variants"] = {"default": {"supported_hardware": ["ascend_910b", "ascend_910c"]}}
    assert rs.select_recipe_selection(legacy, HF_ID) == ("ascend_910c", "default")
    with pytest.raises(rs.RecipeSmokeError, match="no supported Ascend"):
        rs.select_recipe_selection({"hf_id": HF_ID, "meta": {"hardware": {"ascend_910b": "unsupported"}}}, HF_ID)


def test_probe_spec_keeps_raw_env_and_validates_render() -> None:
    spec, runner, chip = _spec()
    assert (runner, chip) == ("linux-aarch64-a2b3-4", "a2")
    assert spec["env"]["LD_LIBRARY_PATH"] == "/opt/custom:$LD_LIBRARY_PATH"
    assert spec["serve_args"][-2:] == ["--port", "$SERVER_PORT"]
    assert spec["smoke"] == {"prompt": "你好", "max_tokens": 16, "curl_timeout_seconds": 120}
    assert rs.required_device_count(["vllm", "serve", "M", "--tensor_parallel_size", "4"]) == 4
    assert rs.runner_for("ascend_950dt", 4) == ("linux-a5-8", "a5")
    for overrides, needle in [
        ({"selection": {"hardware": "ascend_910b", "variant": "ascend_w8a8", "adjusted": ["tp"]}}, "selection"),
        ({"deploy_type": "pd_cluster", "node_count": 2}, "single_node"),
        ({"argv": ["vllm", "serve", "M", "--data-parallel-address", "x"]}, "remote topology"),
        ({"argv": ["vllm", "serve", "M", "--nnodes=2"]}, "remote topology"),
        ({"argv": ["vllm", "serve", "M", "--data-parallel-size-local=1", "--data-parallel-size=2"]}, "Conflicting"),
        ({"argv": ["vllm", "serve"]}, "Malformed"),
        ({"argv": ["vllm", "serve", "M", "--tensor-parallel-size"]}, "must be an integer"),
        ({"env": {"ASCEND_RT_VISIBLE_DEVICES": "0,1"}}, "fewer than"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.validate_render(_render(**overrides), HF_ID, "ascend_910b", "ascend_w8a8")
    with pytest.raises(rs.RecipeSmokeError, match="exceed"):
        rs.runner_for("ascend_910b", 16)


def test_recipe_runner_labels_are_actionlint_allowlisted() -> None:
    actionlint = yaml.safe_load((Path(__file__).resolve().parents[3] / "actionlint.yaml").read_text(encoding="utf-8"))
    allowed = set(actionlint["self-hosted-runner"]["labels"])
    labels = {label for _, runners in rs.RUNNER_FAMILIES.values() for label in runners.values()}
    assert labels <= allowed


def test_log_error_excerpt_prefers_first_traceback_or_error_over_tail() -> None:
    traceback_text = (
        "start\nTraceback (most recent call last):\n  File 'engine.py', line 1\n"
        "RuntimeError: root cause\n" + "pad\n" * 3000 + "END"
    )
    excerpt = rs.log_error_excerpt(traceback_text)
    assert excerpt.startswith("Traceback (most recent call last):")
    assert "RuntimeError: root cause" in excerpt and "END" not in excerpt
    error_text = "noise\nERROR something broke early\n" + "pad\n" * 3000 + "END"
    assert rs.log_error_excerpt(error_text).startswith("ERROR something broke early")
    assert rs.log_error_excerpt("x" * 5000) == "x" * 4000


def test_preview_fetch_rejects_redirects_url_changes_and_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    base = "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"
    assert rs._source_commit(_metadata(), "vllm-ascend") is None
    assert rs._source_commit(_render(), "vllm-ascend") == HEAD
    assert rs._source_commit({"source": {"sha": HEAD}}, "vllm-ascend") == HEAD
    assert rs._sha_matches(HEAD[:12], HEAD) and not rs._sha_matches(OLD[:12], HEAD)

    opener = MagicMock()
    monkeypatch.setattr(rs.urllib.request, "build_opener", lambda *a: opener)
    response = opener.open.return_value.__enter__.return_value
    response.status = 200
    response.geturl.return_value = "https://recipes.vllm.ai/x.json"
    for error, needle in [
        (urllib.error.HTTPError(base, 302, "Found", {}, None), "redirects are refused"),
        (http.client.IncompleteRead(b"x"), "Could not fetch"),
        (None, "changed URL"),
    ]:
        opener.open.side_effect = error
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs._fetch_json(base + "/Qwen/Qwen3.8-27B.json")


def test_register_resolve_report_and_state_binding(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _register(gh)
    assert gh.meta()["request"]["state"] == "queued" and "recipe-failure" in gh.labels and gh.nudged == [42]
    assert "> [!NOTE]\n> **🤖 vLLM Ascend Bot** · `/ci recipe` queued" in gh.comments[0]["body"]
    monkeypatch.setenv("GITHUB_RUN_ID", "222")
    monkeypatch.setattr(rs, "_fetch_json", lambda url: _metadata() if url.endswith(f"/{HF_ID}.json") else _render())
    _env(monkeypatch)
    output = tmp_path / "out.txt"
    assert rs.main(["resolve", "--github-output", str(output)]) == 0
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line)
    spec = json.loads(base64.b64decode(outputs["spec_b64"]))
    assert set(outputs) == {"spec_b64", "runner", "chip"} and spec["preview_commit"] == HEAD
    assert gh.meta()["request"]["state"] == "prepared"
    visible = gh.comments[0]["body"].split("\n", 2)[2]
    assert "`/ci recipe` prepared" in visible
    assert f"`{HF_ID}` · `ascend_910b` / `ascend_w8a8`" in visible
    assert "[View workflow run](https://github.com/o/r/actions/runs/222)" in visible

    _env(monkeypatch, "--recipe-pr 99")
    out2 = tmp_path / "out2.txt"
    assert rs.main(["resolve", "--github-output", str(out2)]) == 0
    assert gh.meta()["request"]["preview_pr"] == 99 and "runner=" in out2.read_text(encoding="utf-8")

    base = ["report", "--pr-number", "42", "--request-id", "comment-7", "--comment-id", "7"]
    run = "https://github.com/o/r/actions/runs/222"
    base += ["--run-url", run]
    before = gh.comments[0]["body"]
    assert rs.main([*base, "--result", "cancelled"]) == 0 and gh.comments[0]["body"] == before
    assert rs.main([*base, "--result", "failure", "--error", "boom"]) == 0
    meta = gh.meta()
    assert meta["request"]["state"] == "failure" and meta["request"]["recipe_id"] == HF_ID
    assert "recipe-failure" in gh.comments[0]["body"]
    failure = gh.comments[0]["body"].split("\n", 2)[2]
    assert "[!CAUTION]" in failure and "`/ci recipe` failed" in failure
    assert "**Reason**: ` boom `" in failure and f"[View workflow run]({run})" in failure

    meta["request"].update({"request_id": "comment-8", "comment_id": 8, "state": "prepared"})
    gh.comments[0]["body"] = rs.state_comment_body(meta, "state")
    success = ["report", "--pr-number", "42", "--request-id", "comment-8", "--comment-id", "8", "--result", "success"]
    success += ["--run-url", "https://github.com/o/r/actions/runs/333"]
    assert rs.main(success) == 0
    passed = gh.comments[0]["body"].split("\n", 2)[2]
    assert "[!TIP]" in passed and "`/ci recipe` passed" in passed
    assert "[View workflow run](https://github.com/o/r/actions/runs/333)" in passed and run not in passed
    assert gh.meta()["scopes"][f"{HF_ID}|ascend_910b|ascend_w8a8"]["status"] == "success"
    assert rs.main([*base, "--result", "failure"]) == 0
    assert gh.meta()["request"]["state"] == "success"

    gh.pull["head"]["sha"] = OLD
    assert rs.main(success) == 0
    assert gh.meta()["request"]["state"] == "stale"
    assert "[!WARNING]" in gh.comments[0]["body"] and "`/ci recipe` stale" in gh.comments[0]["body"]


def test_resolve_rejects_stale_or_missing_preview_and_unregistered_dispatch(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch)
    assert rs.main(["resolve"]) == 1
    _register(gh)
    for render, meta_override, needle in [
        (_render(commit=HEAD, source={"overlays": [{"source": "vllm-ascend", "sha": OLD}]}), None, "does not match"),
        (_render(source={}), None, "does not expose"),
        (_render(), {"source": {"overlays": [{"source": "vllm-ascend", "sha": OLD}]}}, "changed between"),
    ]:
        meta = _metadata()
        if meta_override:
            meta.update(meta_override)
        monkeypatch.setattr(rs, "_fetch_json", lambda url, m=meta, r=render: m if url.endswith(f"/{HF_ID}.json") else r)
        _env(monkeypatch)
        error = tmp_path / "error.txt"
        error.write_text("", encoding="utf-8")
        assert rs.main(["resolve", "--github-output", str(error)]) == 1
        assert needle in error.read_text(encoding="utf-8")
    _env(monkeypatch, "--preview-url https://recipes.vllm.ai")
    assert rs.main(["resolve"]) == 1
    _env(
        monkeypatch,
        "--recipe Qwen/Qwen3.8-27B --recipe-pr 99 --preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-100-inferact-inc.vercel.app",
    )
    assert rs.main(["resolve"]) == 1
    _env(monkeypatch)
    monkeypatch.setattr(rs, "_fetch_json", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad preview")))
    out = tmp_path / "err.txt"
    assert rs.main(["resolve", "--github-output", str(out)]) == 1 and "error=bad preview" in out.read_text(
        encoding="utf-8"
    )


def _cross_repo_fetch(monkeypatch: pytest.MonkeyPatch, render_commits: list[str], metadata_failures: int = 0):
    calls = {"metadata": 0, "render": 0}

    def fetch(url: str) -> dict[str, Any]:
        if url.endswith(f"/{HF_ID}.json"):
            calls["metadata"] += 1
            if calls["metadata"] <= metadata_failures:
                raise rs.RecipeSmokeError("Recipe preview HTTP 404")
            return _metadata()
        calls["render"] += 1
        commit = render_commits[min(calls["render"] - 1, len(render_commits) - 1)]
        return _render(source={"overlays": [{"source": "vllm-ascend", "sha": commit}]})

    monkeypatch.setattr(rs, "_fetch_json", fetch)
    return calls


def test_cross_repo_preview_binds_upstream_head_and_waits_for_ready(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _register(gh)
    _env(monkeypatch, "--preview-repo vllm-project/vllm-ascend --recipe-pr 99")
    monkeypatch.setenv("RECIPES_PREVIEW_WAIT_SECONDS", "30")
    monkeypatch.setenv("RECIPES_PREVIEW_POLL_SECONDS", "0")
    monkeypatch.setattr(rs.time, "sleep", lambda seconds: None)
    calls = _cross_repo_fetch(monkeypatch, [OLD, gh.remote_head], metadata_failures=1)
    output = tmp_path / "cross.txt"
    assert rs.main(["resolve", "--github-output", str(output)]) == 0
    lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line)
    spec = json.loads(base64.b64decode(lines["spec_b64"]))
    assert spec["head_sha"] == HEAD and spec["preview_commit"] == gh.remote_head
    request = gh.meta()["request"]
    assert request["preview_repo"] == "vllm-project/vllm-ascend" and request["preview_pr"] == 99
    assert request["preview_commit"] == gh.remote_head and request["head_sha"] == HEAD
    assert calls["metadata"] >= 2 and calls["render"] >= 2


@pytest.mark.parametrize(
    "change", [{"sha": "other"}, {"status": "added"}, {"filename": "recipes/models/A/B.yaml"}, {"sha": ""}]
)
def test_cross_repo_preview_rejects_recipe_mismatch(gh, monkeypatch, tmp_path, change) -> None:
    _register(gh)
    gh.remote_files[0].update(change)
    _env(monkeypatch, "--preview-repo vllm-project/vllm-ascend --recipe-pr 99")
    _cross_repo_fetch(monkeypatch, [gh.remote_head])
    output = tmp_path / "mismatch.txt"
    assert rs.main(["resolve", "--github-output", str(output)]) == 1
    assert ("do not match mirror" if change.get("sha") != "" else "Missing Recipe") in output.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("moved", ["mirror", "head", "request"])
def test_wait_cannot_overwrite_newer_request_or_head(gh, monkeypatch, moved):
    _register(gh)
    _env(monkeypatch, "--preview-repo vllm-project/vllm-ascend --recipe-pr 99")

    def wait(*args):
        if moved == "mirror":
            gh.remote_head = OLD
        elif moved == "head":
            gh.pull["head"]["sha"] = OLD
        else:
            rs._register("o/r", "tok", gh.pull, "comment-8", 8)
        return _render(), "ascend_910b", "ascend_w8a8", args[2]

    monkeypatch.setattr(rs, "_wait_preview", wait)
    assert rs.main(["resolve"]) == 1
    assert gh.meta()["request"]["state"] == {"mirror": "failure", "head": "stale", "request": "queued"}[moved]
    assert gh.meta()["request"]["comment_id"] == (8 if moved == "request" else 7)
    if moved == "mirror":
        assert "Preview PR head changed" in gh.meta()["request"]["error"]


def test_preview_wait_times_out_and_fails_closed(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _register(gh)
    _env(monkeypatch, "--preview-repo vllm-project/vllm-ascend --recipe-pr 99")
    _cross_repo_fetch(monkeypatch, [gh.remote_head], metadata_failures=99)
    output = tmp_path / "timeout.txt"
    assert rs.main(["resolve", "--github-output", str(output)]) == 1
    assert "not ready within" in output.read_text(encoding="utf-8")


def test_resolve_failure_is_recorded_and_reported_when_outputs_are_missing(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _register(gh)
    monkeypatch.setenv("GITHUB_RUN_ID", "444")
    gh.remote_files[0]["sha"] = "other"
    _env(monkeypatch, "--preview-repo vllm-project/vllm-ascend --recipe-pr 99")
    _cross_repo_fetch(monkeypatch, [gh.remote_head])
    output = tmp_path / "prepare-error.txt"
    assert rs.main(["resolve", "--github-output", str(output)]) == 1
    real_error = "Recipe changes in o/r#42 do not match mirror vllm-project/vllm-ascend#99"
    assert real_error in output.read_text(encoding="utf-8")
    assert gh.meta()["request"]["state"] == "failure"
    assert gh.meta()["scopes"]["_preflight"]["status"] == "failure"
    assert real_error in gh.meta()["request"]["error"]
    assert real_error in gh.comments[0]["body"]
    link = "[View workflow run](https://github.com/o/r/actions/runs/444)"
    assert link in gh.comments[0]["body"]

    # A failed prepare job exports no outputs, so report receives an empty error.
    base = ["report", "--pr-number", "42", "--request-id", "comment-7", "--comment-id", "7"]
    assert (
        rs.main([*base, "--result", "failure", "--error", "", "--run-url", "https://github.com/o/r/actions/runs/444"])
        == 0
    )
    assert real_error in gh.meta()["request"]["error"]
    visible = gh.comments[0]["body"].split("\n", 2)[2]
    assert real_error in visible and link in visible
    assert "smoke probe failed" not in gh.comments[0]["body"]


def test_report_falls_back_to_smoke_or_prepare_error(gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    base = ["report", "--pr-number", "42", "--request-id", "comment-7", "--comment-id", "7"]
    _register(gh)
    _env(monkeypatch)
    assert rs.main([*base, "--result", "failure", "--error", ""]) == 0
    assert "prepare failed before resolving" in gh.meta()["request"]["error"]
    _register(gh)
    monkeypatch.setattr(rs, "_fetch_json", lambda url: _metadata() if url.endswith(f"/{HF_ID}.json") else _render())
    assert rs.main(["resolve"]) == 0
    assert rs.main([*base, "--result", "failure", "--error", ""]) == 0
    assert "smoke probe failed" in gh.meta()["request"]["error"]
    assert "smoke probe failed" in gh.comments[0]["body"]


def test_alert_updates_legacy_state_without_losing_other_failures(gh):
    _register(gh)
    meta = gh.meta()
    meta["request"].update(state="prepared", recipe_id=HF_ID, hardware="a2", variant="v", preview_commit=HEAD)
    meta["scopes"]["other|a3|v"] = {"status": "failure"}
    gh.comments[0]["body"] = (
        "<!-- recipe-smoke-state:vllm-ascend -->\n"
        f"<!-- recipe-smoke-meta:{json.dumps(meta)} -->\n### /ci recipe smoke: ⏳ prepared"
    )
    assert rs.record_result("o/r", "tok", 42, "comment-7", 7, "success") == 0
    marker, metadata, visible = gh.comments[0]["body"].split("\n", 2)
    assert marker == "<!-- recipe-smoke-state:vllm-ascend -->"
    assert metadata.startswith("<!-- recipe-smoke-meta:") and metadata.endswith(" -->")
    assert gh.meta()["request"]["state"] == "success" and len(gh.comments) == 1
    assert "[!WARNING]" in visible and "passed for this scope" in visible and "other|a3|v" in visible
    assert "recipe-failure" in visible and "[View workflow run]" not in visible


def test_alert_keeps_untrusted_errors_in_one_row_and_omits_foreign_run(gh):
    body = rs._recipe_alert(
        "o/r",
        42,
        "CAUTION",
        "failed",
        {},
        error="bad `value`\n> [!TIP]",
        run_url="https://github.com/other/repo/actions/runs/111",
    )
    assert "> - **Reason**: `` bad `value` > [!TIP] ``" in body
    assert "View workflow run" not in body and "[PR checks](https://github.com/o/r/pull/42/checks)" in body


HANDLE = ["handle", "--pr", "42", "--comment", "7", "--actor", "author", "--payload-repo", "o/r", "--args", ""]


def _handle_args(args: str) -> list[str]:
    return ["handle", "--pr", "42", "--comment", "7", "--actor", "author", "--payload-repo", "o/r", "--args", args]


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        ("--preview-url https://recipes.vllm.ai/Qwen/Qwen3.8-27B", "recipes.vllm.ai is rejected"),
        ("--preview-url http://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app", "https origin"),
        (
            "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app/Qwen/Qwen3.8-27B",
            "https origin",
        ),
        (
            "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app?x=1",
            "https origin",
        ),
        (
            "--preview-url https://u:p@vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app",
            "https origin",
        ),
        (
            "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app:8443",
            "https origin",
        ),
        ("--preview-url https://vllm-recipes-git-preview-other-pr-42-inferact-inc.vercel.app", "Recipes preview"),
        (
            "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-99-inferact-inc.vercel.app --recipe-pr 42",
            "different preview PRs",
        ),
        ("--preview-repo vllm-project/vllm-ascend", "requires --recipe-pr"),
        ("--unknown x", "Unknown"),
        ("--recipe ../bad", "Invalid Recipe id"),
    ],
)
def test_handle_rejects_invalid_args_without_side_effects(gh: FakeGitHub, args: str, needle: str) -> None:
    gh.comment["body"] = f"/ci recipe {args}"
    assert rs.main(_handle_args(args)) == 1
    assert len(gh.issue_comments) == 1 and "rejected" in gh.issue_comments[0] and needle in gh.issue_comments[0]
    assert "[!CAUTION]" in gh.issue_comments[0] and "**Reason**" in gh.issue_comments[0]
    assert "View workflow run" not in gh.issue_comments[0]
    assert gh.reactions == ["confused"]
    assert gh.meta() is None
    assert not gh.labels and not gh.creations and not gh.nudged
    assert not hasattr(gh, "inputs")


def test_handle_accepts_allowlisted_preview_url(gh: FakeGitHub) -> None:
    args = "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"
    gh.comment["body"] = f"/ci recipe {args}"
    assert rs.main(_handle_args(args)) == 0
    assert gh.meta()["request"]["state"] == "queued"
    assert gh.inputs["command_args"] == args
    assert gh.reactions == ["rocket"] and "recipe-failure" in gh.labels


def test_handle_validates_authorizes_registers_and_dispatches(gh, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "111")
    monkeypatch.setenv("DISPATCH_TOKEN", "pat")
    assert rs.main(HANDLE) == 0
    assert gh.meta()["request"]["state"] == "queued" and gh.inputs["request_id"] == "comment-7"
    assert "recipe-failure" in gh.labels and gh.reactions == ["rocket"] and gh.issue_comments
    accepted = gh.issue_comments[-1]
    assert accepted.startswith("***\n> [!NOTE]\n> **🤖 vLLM Ascend Bot** · `/ci recipe` accepted")
    assert f"**Commit**: `{HEAD}`" in accepted and "**Scopes**: single-node Recipe smoke" in accepted
    assert "**Progress**: [View command run](https://github.com/o/r/actions/runs/111)" in accepted
    assert "[PR checks](https://github.com/o/r/pull/42/checks)" in accepted and "View workflow run" not in accepted
    gh.dispatch_status = 500
    assert rs.main(HANDLE) == 1
    assert gh.meta()["request"]["state"] == "failure" and gh.reactions[-1] == "confused"
    assert "dispatch failed" in gh.issue_comments[-1] and "HTTP 500" in gh.issue_comments[-1]
    assert "View workflow run" not in gh.issue_comments[-1] and "View workflow run" not in gh.comments[0]["body"]
    expected = {
        "name": "recipe-failure",
        "color": "d73a4a",
        "description": rs.labels.LABEL_DESCRIPTIONS["recipe-failure"],
    }
    assert gh.creations == [expected, expected]
    gh.pull["user"] = {"login": "someone-else"}
    gh.permission = {"role_name": "read"}
    assert rs.main(HANDLE) == 1
    assert "`/ci recipe` permission denied" in gh.issue_comments[-1] and "[!CAUTION]" in gh.issue_comments[-1]


@pytest.mark.parametrize(
    "change",
    [
        {"body": "/ci recipe --recipe A/B"},
        {"issue_url": "https://api.github.com/repos/o/r/issues/99"},
        {"user": {"login": "other", "type": "User"}},
    ],
)
def test_handle_requires_matching_live_comment(gh, change):
    gh.comment.update(change)
    assert rs.main(HANDLE) == 1
    assert not gh.labels and not hasattr(gh, "inputs")
    assert "rejected" in gh.issue_comments[-1] and "**Commit**" not in gh.issue_comments[-1]


def test_older_comment_is_not_dispatched(gh):
    _register(gh)
    gh.pull["head"]["sha"] = OLD
    assert rs.main(HANDLE) == 0 and gh.meta()["request"]["head_sha"] == HEAD
    gh.pull["head"]["sha"] = HEAD
    rs._register("o/r", "tok", gh.pull, "comment-8", 8)
    assert rs.main(HANDLE) == 0
    assert gh.meta()["request"]["comment_id"] == 8 and not hasattr(gh, "inputs")


def test_curl_command_and_response_validation() -> None:
    assert (
        rs.validate_smoke_response(
            json.dumps({"choices": [{"message": {"content": "你好！"}}]}, ensure_ascii=False) + "\n200"
        )
        == "你好！"
    )
    assert (
        rs.validate_smoke_response(
            json.dumps({"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]}) + "\n200"
        )
        == "thinking"
    )
    for stdout, needle in [
        ("oops", "no HTTP status"),
        ("err\n500", "HTTP 500"),
        (json.dumps({"choices": [{"message": {"content": " "}}]}) + "\n200", "empty text"),
        ("not-json\n200", "not a JSON object"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.validate_smoke_response(stdout)


def test_probe_expands_npu_env_only_on_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/local/Ascend/driver/lib64")
    monkeypatch.setenv("LD_PRELOAD", "/usr/lib/libjemalloc.so.2")
    spec, _, _ = _spec(
        env={
            "LD_LIBRARY_PATH": "$LD_LIBRARY_PATH:/usr/local/lib",
            "LD_PRELOAD": "/opt/keep.so:$LD_PRELOAD",
            "HCCL_BUFFSIZE": "512",
        }
    )
    argv, env = rs._probe_server_argv(spec, 18080)
    assert env["LD_LIBRARY_PATH"] == "/usr/local/Ascend/driver/lib64:/usr/local/lib"
    assert env["LD_PRELOAD"] == "/opt/keep.so:/usr/lib/libjemalloc.so.2"
    assert env["HCCL_BUFFSIZE"] == "512" and env["SERVER_PORT"] == "18080" and argv[-2:] == ["--port", "18080"]


def test_probe_defaults_modelscope_and_respects_recipe_override() -> None:
    spec, _, _ = _spec()
    _, env = rs._probe_server_argv(spec, 18080)
    assert env["VLLM_USE_MODELSCOPE"] == "True"
    spec, _, _ = _spec(env={"VLLM_USE_MODELSCOPE": "False"})
    _, env = rs._probe_server_argv(spec, 18080)
    assert env["VLLM_USE_MODELSCOPE"] == "False"


SERVER = r"""
import http.server, json, socketserver, sys
port, count_file, mode = int(sys.argv[1]), sys.argv[2], sys.argv[3]
state = {"health": 0, "chat": 0}
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        state["health"] += 1
        code = 503 if self.path == "/health" and state["health"] <= 2 else 200
        self.send_response(code); self.end_headers()
    def do_POST(self):
        state["chat"] += 1
        open(count_file, "w").write(str(state["chat"]))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/chat/completions" and state["health"] >= 3
        assert body["messages"] == [{"role": "user", "content": "你好"}]
        assert body["stream"] is False and body["max_tokens"] == 16
        if mode == "http500":
            self.send_response(500); self.end_headers(); self.wfile.write(b"err"); return
        text = "" if mode == "empty" else "你好！"
        data = json.dumps({"choices": [{"message": {"content": text}}]}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
with socketserver.TCPServer(("127.0.0.1", port), H) as srv:
    srv.serve_forever()
"""


@pytest.mark.parametrize(("mode", "ok"), [("ok", True), ("empty", False), ("http500", False)])
def test_run_probe_counts_exactly_one_request_and_retries_503(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, ok: bool
) -> None:
    script = tmp_path / "server.py"
    script.write_text(SERVER, encoding="utf-8")
    count_file = tmp_path / "count.txt"
    monkeypatch.setattr(
        rs,
        "_probe_server_argv",
        lambda spec, port: ([sys.executable, str(script), str(port), str(count_file), mode], os.environ.copy()),
    )
    spec, _, _ = _spec()
    rc = rs.run_probe(spec, tmp_path / "server.log", startup_timeout=15, poll_interval=0.05, curl_timeout=10)
    assert rc == (0 if ok else 1)
    assert count_file.read_text() == "1"


def test_run_probe_fails_when_server_exits_before_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        rs, "_probe_server_argv", lambda spec, port: ([sys.executable, "-c", "raise SystemExit(3)"], os.environ.copy())
    )
    spec, _, _ = _spec()
    assert rs.run_probe(spec, tmp_path / "server.log", startup_timeout=5, poll_interval=0.05) == 1


def test_probe_failure_prints_early_traceback_excerpt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "failing_server.py"
    script.write_text(
        "import sys\n"
        "print('Traceback (most recent call last):', flush=True)\n"
        "print('  File \"engine.py\", line 1, in <module>', flush=True)\n"
        "print('RuntimeError: early root cause', flush=True)\n"
        "print('pad\\n' * 2000, flush=True)\n"
        "sys.exit(3)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rs, "_probe_server_argv", lambda spec, port: ([sys.executable, str(script)], os.environ.copy()))
    spec, _, _ = _spec()
    log_path = tmp_path / "smoke" / "vllm-serve.log"
    assert rs.run_probe(spec, log_path, startup_timeout=10, poll_interval=0.05) == 1
    assert "RuntimeError: early root cause" in capsys.readouterr().err
    summary = log_path.with_name("probe-error.log").read_text(encoding="utf-8")
    assert "early root cause" in summary and "Traceback (most recent call last):" in summary
