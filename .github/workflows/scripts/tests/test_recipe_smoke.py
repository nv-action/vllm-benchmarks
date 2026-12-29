from __future__ import annotations

import base64
import http.client
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import recipe_smoke as rs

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


class FakeGitHub:
    def __init__(self, files: list[dict[str, Any]] | None = None):
        self.files = files or [{"status": "modified", "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml"}]
        self.pull = {"number": 42, "state": "open", "base": {"ref": "main"}, "head": {"sha": HEAD}}
        self.comments: list[dict[str, Any]] = []
        self.labels: set[str] = set()
        self.nudged: list[int] = []
        self._next_id = 500

    def request(self, method: str, path: str, token: str, payload: dict[str, Any] | None = None):
        base = "/repos/o/r"
        if method == "GET" and path == f"{base}/pulls/42":
            return 200, self.pull
        if method == "GET" and path.startswith(f"{base}/pulls/42/files"):
            return 200, self.files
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
            return 201, comment
        if method == "PATCH" and path.startswith(f"{base}/issues/comments/"):
            cid = int(path.rsplit("/", 1)[1])
            for comment in self.comments:
                if comment["id"] == cid:
                    comment["body"] = payload["body"]
                    return 200, comment
            return 404, None
        if method == "GET" and path.startswith(f"{base}/labels/"):
            name = path.rsplit("/", 1)[1]
            return (200, {"name": name}) if name in self.labels else (404, None)
        if method == "POST" and path == f"{base}/labels":
            self.labels.add(payload["name"])
            return 201, payload
        if method == "POST" and path == f"{base}/issues/42/labels":
            self.labels.update(payload["labels"])
            return 200, []
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    def json(self, method: str, path: str, token: str, payload: dict[str, Any] | None = None):
        status, data = self.request(method, path, token, payload)
        if status >= 300:
            raise rs.RecipeSmokeError(f"GitHub API {method} {path} failed with HTTP {status}.")
        return data

    def meta(self) -> dict[str, Any] | None:
        for comment in reversed(self.comments):
            if comment["body"].startswith(rs.STATE_MARKER):
                return rs.parse_state_comment(comment["body"])
        return None


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setattr(rs, "_gh", fake.request)
    monkeypatch.setattr(rs, "_gh_ok", fake.json)
    monkeypatch.setattr(rs, "nudge_gate", lambda repo, token, pull: fake.nudged.append(int(pull["number"])))
    return fake


def _env(monkeypatch: pytest.MonkeyPatch, args: str = "", *, head: str = HEAD) -> None:
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("REQUEST_ID", "comment-7")
    monkeypatch.setenv("COMMENT_ID", "7")
    monkeypatch.setenv("COMMAND_ARGS", args)
    monkeypatch.delenv("RECIPES_PREVIEW_SOURCE", raising=False)


def _register(fake: FakeGitHub) -> None:
    assert (
        rs.main(["register", "--pr-number", "42", "--head-sha", HEAD, "--request-id", "comment-7", "--comment-id", "7"])
        == 0
    )


def _write_state(fake: FakeGitHub, meta: dict[str, Any]) -> None:
    fake.comments.append(
        {
            "id": 700,
            "body": rs.state_comment_body(meta, "state"),
            "user": {"login": "github-actions[bot]", "type": "Bot"},
        }
    )


def _state(**request_overrides: Any) -> dict[str, Any]:
    request = {
        "request_id": "comment-7",
        "comment_id": 7,
        "head_sha": HEAD,
        "state": "prepared",
        "recipe_id": HF_ID,
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "preview_url": rs.default_preview_url("vllm-ascend", 42),
        "preview_pr": 42,
        "preview_commit": HEAD,
        "preview_digest": "d" * 64,
    }
    request.update(request_overrides)
    return {"repo": "o/r", "pr_number": 42, "request": request, "scopes": {}}


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ("--unknown x", "Unknown"),
        ("--recipe", "requires a value"),
        ("--recipe Qwen/A --recipe Qwen/B", "more than once"),
        ("--recipe ../bad", "Invalid Recipe id"),
        ("--recipe-pr 0", "positive integer"),
        ("--recipe-pr abc", "positive integer"),
        ("x" * 513, "too long"),
    ],
)
def test_parse_command_args_rejects_bad_input(raw: str, needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs.parse_command_args(raw)


def test_parse_command_args_accepts_options() -> None:
    parsed = rs.parse_command_args(
        "--recipe Qwen/Qwen3.8-27B --hardware=ascend_910b --variant ascend_w8a8 --recipe-pr 99 "
        "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-99-inferact-inc.vercel.app"
    )
    assert parsed == {
        "recipe": HF_ID,
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "recipe_pr": 99,
        "preview_url": "https://vllm-recipes-git-preview-vllm-ascend-pr-99-inferact-inc.vercel.app",
    }


def test_recipe_file_discovery_rename_removal_and_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    files = [
        {
            "status": "renamed",
            "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml",
            "previous_filename": "recipes/overlays/Qwen/old.yaml",
        },
        {"status": "removed", "filename": "recipes/overlays/Qwen/Removed.yaml"},
        {"status": "modified", "filename": "recipes/models/OpenGVLab/InternVL3_5-38B.yaml"},
        {"status": "modified", "filename": "recipes/recipe-overlay-template.yaml"},
    ]
    assert rs.recipe_ids_from_changed_files(files) == ["OpenGVLab/InternVL3_5-38B", HF_ID]
    assert (
        rs.recipe_ids_from_changed_files([{"status": "removed", "filename": "recipes/overlays/Qwen/Removed.yaml"}])
        == []
    )
    full_page = [{"status": "modified", "filename": f"recipes/overlays/Qwen/M{i}.yaml"} for i in range(100)]
    monkeypatch.setattr(rs, "_gh_ok", lambda *a, **k: full_page)
    with pytest.raises(rs.RecipeSmokeError, match="too many files"):
        rs.fetch_pr_files("o/r", 42, "tok")


def test_preview_url_validation_rejects_production_other_source_and_paths() -> None:
    base = rs.default_preview_url("vllm-ascend", 42)
    other = rs.default_preview_url("vllm-ascend", 99)
    assert rs.validate_preview_url(other, "vllm-ascend") == (other, 99)
    for url, needle in [
        (base.replace("https://", "http://"), "https origin"),
        ("https://recipes.vllm.ai", "Recipes PR preview"),
        (base.replace("vllm-ascend", "other"), "Recipes PR preview"),
        (base + "/model.json", "https origin"),
        (base.replace("https://", "https://u:p@"), "https origin"),
        (base + ":abc", "malformed"),
        (base + ":99999", "malformed"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.validate_preview_url(url, "vllm-ascend")


def test_select_recipe_selection_new_and_old_schema() -> None:
    assert rs.select_recipe_selection(_metadata(), HF_ID, None, None) == ("ascend_910b", "ascend_w8a8")
    assert rs.select_recipe_selection(_metadata(), HF_ID, "ascend_910c", None) == ("ascend_910c", "ascend_w8a8")
    for hw, var, needle in [
        ("ascend_950dt", None, "unsupported"),
        ("ascend_910b", "bad", "not offered"),
        ("ascend_910x", None, "does not declare"),
        ("h100", None, "only supports Ascend"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.select_recipe_selection(_metadata(), HF_ID, hw, var)
    old = {
        "hf_id": "Qwen/Qwen3-Coder-30B-A3B-Instruct",
        "meta": {"hardware": {"ascend_910c": "verified"}, "default_hardware": "ascend_910c"},
        "recommended_command": {"hardware": "ascend_910c", "variant": "default"},
        "variants": {
            "bf16_generic": {"supported_hardware": ["h100"]},
            "default": {"supported_hardware": ["ascend_910c"], "hardware_overrides": {"ascend_910c": {}}},
            "bf16": {"supported_hardware": ["ascend_910c"]},
        },
    }
    old_id = "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert rs.select_recipe_selection(old, old_id, None, None) == ("ascend_910c", "default")
    assert rs.select_recipe_selection(old, old_id, "ascend_910c", "bf16") == ("ascend_910c", "bf16")
    with pytest.raises(rs.RecipeSmokeError, match="not offered"):
        rs.select_recipe_selection(old, old_id, "ascend_910c", "bf16_generic")


def test_probe_spec_keeps_raw_env_and_validates_render() -> None:
    spec, runner, chip = rs.build_probe_spec(
        repo="o/r",
        pr_number=42,
        head_sha=HEAD,
        request_id="comment-7",
        comment_id=7,
        preview_url=rs.default_preview_url("vllm-ascend", 42),
        preview_pr=42,
        source="vllm-ascend",
        preview_commit=HEAD,
        digest="d" * 64,
        hf_id=HF_ID,
        hardware="ascend_910b",
        variant="ascend_w8a8",
        render=_render(),
    )
    assert (runner, chip) == ("linux-aarch64-a2b3-4", "a2")
    assert spec["env"]["LD_LIBRARY_PATH"] == "/opt/custom:$LD_LIBRARY_PATH"
    assert spec["serve_args"][-2:] == ["--port", "$SERVER_PORT"]
    assert spec["smoke"] == {"prompt": "你好", "max_tokens": 16, "curl_timeout_seconds": 120}
    assert rs.required_device_count(["vllm", "serve", "M", "--tensor_parallel_size", "4"]) == 4
    assert rs.runner_for("ascend_950dt", 4) == ("linux-aarch64-a5-8", "a5")
    for overrides, needle in [
        ({"selection": {"hardware": "ascend_910b", "variant": "ascend_w8a8", "adjusted": ["tp"]}}, "adjusted"),
        ({"deploy_type": "pd_cluster", "node_count": 2}, "single_node"),
        ({"argv": ["vllm", "serve", "M", "--data-parallel-address", "x"]}, "remote topology"),
        (
            {"argv": ["vllm", "serve", "M", "--data-parallel-size", "2", "--data-parallel-size-local", "2"]},
            "both --data-parallel-size",
        ),
        ({"argv": ["vllm", "serve"]}, "Malformed"),
        ({"argv": ["vllm", "serve", "M", "--tensor-parallel-size"]}, "requires a value"),
        ({"env": {"ASCEND_RT_VISIBLE_DEVICES": "0,1"}}, "fewer than"),
    ]:
        render = _render(**overrides)
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            if overrides.get("env"):
                rs.build_probe_spec(
                    repo="o/r",
                    pr_number=42,
                    head_sha=HEAD,
                    request_id="comment-7",
                    comment_id=7,
                    preview_url=rs.default_preview_url("vllm-ascend", 42),
                    preview_pr=42,
                    source="vllm-ascend",
                    preview_commit=HEAD,
                    digest="d" * 64,
                    hf_id=HF_ID,
                    hardware="ascend_910b",
                    variant="ascend_w8a8",
                    render=render,
                )
            else:
                rs.validate_render(render, HF_ID, "ascend_910b", "ascend_w8a8")
    with pytest.raises(rs.RecipeSmokeError, match="exceed"):
        rs.runner_for("ascend_910b", 16)


def test_preview_fetch_rejects_redirects_url_changes_and_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    base = "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"
    render = _render()
    assert rs.extract_preview_commit(_metadata(), render, "vllm-ascend") == HEAD
    assert rs.sha_matches(HEAD[:12], HEAD) and not rs.sha_matches(OLD[:12], HEAD)

    class Opener:
        def __init__(self, mode: str):
            self.mode = mode

        def open(self, request, timeout=None):
            if self.mode == "redirect":
                raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, None)
            if self.mode == "http":
                raise http.client.IncompleteRead(b"x")

            class Response:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def geturl(self):
                    return "https://recipes.vllm.ai/x.json"

            return Response()

    for mode, needle in [("redirect", "redirects are refused"), ("http", "Could not fetch"), ("change", "changed URL")]:
        monkeypatch.setattr(rs.urllib.request, "build_opener", lambda *a, m=mode, **k: Opener(m))
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.fetch_json(base + "/Qwen/Qwen3.8-27B.json")


def test_register_resolve_report_and_state_binding(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _register(gh)
    meta = gh.meta()
    assert meta["request"]["state"] == "queued" and "recipe-failure" in gh.labels and gh.nudged == [42]
    fetched: list[str] = []

    def fake_fetch(url: str, timeout: int = 20) -> dict[str, Any]:
        fetched.append(url)
        return _metadata() if url.endswith(f"/{HF_ID}.json") else _render()

    monkeypatch.setattr(rs, "fetch_json", fake_fetch)
    _env(monkeypatch)
    output = tmp_path / "out.txt"
    assert rs.main(["resolve", "--github-output", str(output)]) == 0
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line)
    spec = json.loads(base64.b64decode(outputs["spec_b64"]))
    assert spec["preview_pr"] == 42 and spec["preview_commit"] == HEAD and spec["head_sha"] == HEAD
    assert spec["env"]["LD_LIBRARY_PATH"] == "/opt/custom:$LD_LIBRARY_PATH"
    assert gh.meta()["request"]["state"] == "prepared"
    assert all(url.startswith(rs.default_preview_url("vllm-ascend", 42)) for url in fetched)

    # Another PR's preview can be used explicitly.
    _env(monkeypatch, "--recipe-pr 99")
    assert rs.main(["resolve", "--github-output", str(tmp_path / "out2.txt")]) == 0
    assert "preview_pr=99" in (tmp_path / "out2.txt").read_text(encoding="utf-8")

    # report failure records scoped failure; other scope success keeps it sticky.
    base = [
        "report",
        "--pr-number",
        "42",
        "--request-id",
        "comment-7",
        "--comment-id",
        "7",
        "--head-sha",
        HEAD,
        "--preview-url",
        rs.default_preview_url("vllm-ascend", 42),
        "--preview-pr",
        "42",
        "--preview-digest",
        "a" * 64,
        "--run-url",
        "https://example/run/1",
    ]
    before = gh.comments[0]["body"]
    assert rs.main([*base, "--result", "cancelled"]) == 0 and gh.comments[0]["body"] == before
    assert (
        rs.main(
            [
                *base,
                "--result",
                "failure",
                "--hf-id",
                HF_ID,
                "--hardware",
                "ascend_910b",
                "--variant",
                "ascend_w8a8",
                "--error",
                "boom",
            ]
        )
        == 0
    )
    meta = gh.meta()
    assert meta["request"]["state"] == "failure" and f"{HF_ID}|ascend_910b|ascend_w8a8" in meta["scopes"]
    assert "recipe-failure" in gh.comments[0]["body"]

    meta["request"].update({"request_id": "comment-8", "comment_id": 8, "state": "prepared"})
    gh.comments[0]["body"] = rs.state_comment_body(meta, "state")
    assert (
        rs.main(
            [
                "report",
                "--pr-number",
                "42",
                "--request-id",
                "comment-8",
                "--comment-id",
                "8",
                "--head-sha",
                HEAD,
                "--result",
                "success",
                "--hf-id",
                "Qwen/Qwen3.5-27B",
                "--hardware",
                "ascend_910b",
                "--variant",
                "ascend_w8a8",
                "--preview-url",
                rs.default_preview_url("vllm-ascend", 42),
                "--preview-pr",
                "42",
                "--preview-digest",
                "b" * 64,
            ]
        )
        == 0
    )
    meta = gh.meta()
    assert meta["scopes"][f"{HF_ID}|ascend_910b|ascend_w8a8"]["status"] == "failure"
    assert meta["scopes"]["Qwen/Qwen3.5-27B|ascend_910b|ascend_w8a8"]["status"] == "success"
    assert "Unresolved scoped failures" in gh.comments[0]["body"]

    # Old request id is ignored; moved PR head marks the request stale without clearing.
    before = gh.comments[0]["body"]
    assert (
        rs.main(
            [
                "report",
                "--pr-number",
                "42",
                "--request-id",
                "comment-7",
                "--comment-id",
                "7",
                "--head-sha",
                HEAD,
                "--result",
                "failure",
            ]
        )
        == 0
        and gh.comments[0]["body"] == before
    )
    gh.pull["head"]["sha"] = OLD
    assert (
        rs.main(
            [
                "report",
                "--pr-number",
                "42",
                "--request-id",
                "comment-8",
                "--comment-id",
                "8",
                "--head-sha",
                HEAD,
                "--result",
                "success",
                "--hf-id",
                "Qwen/Qwen3.5-27B",
                "--hardware",
                "ascend_910b",
                "--variant",
                "ascend_w8a8",
                "--preview-digest",
                "b" * 64,
            ]
        )
        == 0
    )
    assert gh.meta()["request"]["state"] == "stale"


def test_resolve_rejects_stale_or_missing_preview_and_unregistered_dispatch(
    gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch)
    assert rs.main(["resolve"]) == 1  # unregistered
    _register(gh)
    for render, meta_override, needle in [
        (_render(source={"overlays": [{"source": "vllm-ascend", "sha": OLD}]}), None, "wait for rebuild"),
        (_render(source={}), None, "does not expose"),
        (_render(), {"source": {"overlays": [{"source": "vllm-ascend", "sha": OLD}]}}, "changed between"),
    ]:
        meta = _metadata()
        if meta_override:
            meta.update(meta_override)
        monkeypatch.setattr(
            rs, "fetch_json", lambda url, timeout=20, m=meta, r=render: m if url.endswith(f"/{HF_ID}.json") else r
        )
        _env(monkeypatch)
        assert rs.main(["resolve"]) == 1
    _env(monkeypatch, "--preview-url https://recipes.vllm.ai")
    assert rs.main(["resolve"]) == 1
    _env(
        monkeypatch,
        "--recipe Qwen/Qwen3.8-27B --recipe-pr 99 --preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-100-inferact-inc.vercel.app",
    )
    assert rs.main(["resolve"]) == 1
    # Generic exceptions also write an error output for the PR comment.
    _env(monkeypatch)
    monkeypatch.setattr(rs, "fetch_json", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad preview")))
    out = tmp_path / "err.txt"
    assert rs.main(["resolve", "--github-output", str(out)]) == 1 and "error=bad preview" in out.read_text(
        encoding="utf-8"
    )


def test_recipe_failure_label_creation_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake(method: str, path: str, token: str, payload: dict[str, Any] | None = None):
        calls.append((method, path, payload))
        return (404, None) if method == "GET" else (422, None)

    monkeypatch.setattr(rs, "_gh", fake)
    rs.ensure_label("o/r", "tok", rs.RECIPE_LABEL)
    assert calls[0][1] == "/repos/o/r/labels/recipe-failure"
    assert calls[1][0] == "POST" and calls[1][2]["name"] == "recipe-failure"
    monkeypatch.setattr(rs, "_gh", lambda *a, **k: (200, {"name": "recipe-failure"}))
    rs.ensure_label("o/r", "tok", rs.RECIPE_LABEL)


def test_dispatch_failed_records_blocking_state(gh: FakeGitHub) -> None:
    _register(gh)
    assert (
        rs.main(
            [
                "report",
                "--pr-number",
                "42",
                "--request-id",
                "comment-7",
                "--comment-id",
                "7",
                "--result",
                "failure",
                "--error",
                "dispatch down",
            ]
        )
        == 0
    )
    meta = gh.meta()
    assert meta["request"]["state"] == "failure" and meta["scopes"]["_preflight"]["status"] == "failure"
    assert "recipe-failure" in gh.comments[0]["body"] and gh.nudged == [42]
