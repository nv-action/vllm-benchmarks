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

import base64
import http.client
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import recipe_smoke as rs

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD_HEAD = "1111111111111111111111111111111111111111"


def _metadata(hf_id: str = "Qwen/Qwen3.8-27B") -> dict[str, Any]:
    return {
        "hf_id": hf_id,
        "meta": {
            "hardware": {
                "h200": "verified",
                "ascend_910b": "verified",
                "ascend_910c": "supported",
                "ascend_950dt": "unsupported",
            },
            "default_variant": {
                "ascend_910b": "ascend_w8a8",
                "ascend_910c": "ascend_w8a8",
            },
            "supported_variants": {
                "ascend_910b": ["default", "ascend_w8a8"],
                "ascend_910c": ["ascend_w8a8"],
                "ascend_950dt": ["ascend_w8a8_mxfp8"],
            },
        },
    }


def _render(hf_id: str = "Qwen/Qwen3.8-27B", **overrides: Any) -> dict[str, Any]:
    render: dict[str, Any] = {
        "hf_id": hf_id,
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "deploy_type": "single_node",
        "node_count": 1,
        "selection": {
            "hardware": "ascend_910b",
            "variant": "ascend_w8a8",
            "adjusted": [],
            "pd": None,
        },
        "source": {
            "overlays": [
                {
                    "source": "vllm-ascend",
                    "sha": HEAD,
                }
            ]
        },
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
        "env": {
            "HCCL_BUFFSIZE": "512",
            "OMP_PROC_BIND": "false",
            "LD_LIBRARY_PATH": "/opt/custom:$LD_LIBRARY_PATH",
        },
    }
    render.update(overrides)
    return render


class FakeGitHub:
    """Small in-memory GitHub API double for the state comment and request flow."""

    def __init__(self, *, pr_number: int = 42, head_sha: str = HEAD, files: list[dict[str, Any]] | None = None):
        self.pr_number = pr_number
        self.pull = {
            "number": pr_number,
            "state": "open",
            "created_at": "2026-01-01T00:00:00Z",
            "base": {"ref": "main"},
            "head": {"sha": head_sha},
            "user": {"login": "alice"},
        }
        self.files = (
            files
            if files is not None
            else [{"status": "modified", "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml"}]
        )
        self.comments: list[dict[str, Any]] = []
        self.next_comment_id = 500
        self.labels: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.nudged: list[int] = []

    def _ok(self, status: int, data: Any = None) -> tuple[int, Any]:
        return status, data

    def request(self, method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        self.calls.append((method, path))
        base = "/repos/o/r"
        if method == "GET" and path == f"{base}/pulls/{self.pr_number}":
            return self._ok(200, self.pull)
        if method == "GET" and path.startswith(f"{base}/pulls/{self.pr_number}/files"):
            return self._ok(200, self.files)
        if method == "GET" and path.startswith(f"{base}/issues/{self.pr_number}/comments"):
            return self._ok(200, list(self.comments))
        if method == "POST" and path == f"{base}/issues/{self.pr_number}/comments":
            comment = {
                "id": self.next_comment_id,
                "body": payload["body"],
                "user": {"login": "github-actions[bot]", "type": "Bot"},
            }
            self.next_comment_id += 1
            self.comments.append(comment)
            return self._ok(201, comment)
        if method == "PATCH" and path.startswith(f"{base}/issues/comments/"):
            comment_id = int(path.rsplit("/", 1)[1])
            for comment in self.comments:
                if comment["id"] == comment_id:
                    comment["body"] = payload["body"]
                    return self._ok(200, comment)
            return self._ok(404, None)
        if method == "GET" and path.startswith(f"{base}/labels/"):
            name = path.rsplit("/", 1)[1]
            return self._ok(200 if name in self.labels else 404, {"name": name} if name in self.labels else None)
        if method == "POST" and path == f"{base}/labels":
            self.labels.add(payload["name"])
            return self._ok(201, payload)
        if method == "POST" and path == f"{base}/issues/{self.pr_number}/labels":
            self.labels.update(payload["labels"])
            return self._ok(200, [])
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    def json(self, method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> Any:
        status, data = self.request(method, path, token, payload)
        if status >= 300:
            raise rs.RecipeSmokeError(f"GitHub API {method} {path} failed with HTTP {status}.")
        return data

    def state_meta(self) -> dict[str, Any] | None:
        for comment in reversed(self.comments):
            if comment["body"].startswith(rs.STATE_MARKER):
                return rs.parse_state_comment(comment["body"])
        return None


@pytest.fixture
def fake_github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setattr(rs, "_gh_request", fake.request)
    monkeypatch.setattr(rs, "_gh_json", fake.json)
    monkeypatch.setattr(rs, "nudge_gate", lambda repo, token, pull: fake.nudged.append(int(pull["number"])))
    return fake


def _write_state(fake: FakeGitHub, meta: dict[str, Any], visible: str = "state") -> None:
    fake.comments.append(
        {
            "id": 700,
            "body": rs.state_comment_body(meta, visible),
            "user": {"login": "github-actions[bot]", "type": "Bot"},
        }
    )


def _state_meta(
    *,
    request_id: str = "comment-7",
    comment_id: int = 7,
    head_sha: str = HEAD,
    state: str = "prepared",
    scopes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "repo": "o/r",
        "pr_number": 42,
        "updated_at": "2026-01-01T00:00:00Z",
        "request": {
            "request_id": request_id,
            "comment_id": comment_id,
            "head_sha": head_sha,
            "state": state,
            "recipe_id": "Qwen/Qwen3.8-27B",
            "hardware": "ascend_910b",
            "variant": "ascend_w8a8",
            "preview_url": rs.default_preview_url("vllm-ascend", 42),
            "preview_pr": 42,
            "preview_commit": head_sha,
            "preview_digest": "d" * 64,
        },
        "scopes": scopes or {},
    }


def _resolve_env(monkeypatch: pytest.MonkeyPatch, args: str = "", *, pr_number: int = 42, head: str = HEAD) -> None:
    monkeypatch.setenv("PR_NUMBER", str(pr_number))
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("REQUEST_ID", "comment-7")
    monkeypatch.setenv("COMMENT_ID", "7")
    monkeypatch.setenv("COMMAND_ARGS", args)
    monkeypatch.delenv("RECIPES_PREVIEW_SOURCE", raising=False)


def test_parse_command_args_supports_equals_space_and_recipe_pr() -> None:
    parsed = rs.parse_command_args(
        "--recipe Qwen/Qwen3.8-27B --hardware=ascend_910b --variant ascend_w8a8 "
        "--recipe-pr 99 --preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-99-inferact-inc.vercel.app"
    )
    assert parsed == {
        "recipe": "Qwen/Qwen3.8-27B",
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "preview_url": "https://vllm-recipes-git-preview-vllm-ascend-pr-99-inferact-inc.vercel.app",
        "recipe_pr": 99,
    }
    assert rs.parse_command_args("") == {
        "recipe": None,
        "hardware": None,
        "variant": None,
        "preview_url": None,
        "recipe_pr": None,
    }


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        ("--unknown x", "Unknown /ci recipe argument"),
        ("--recipe", "requires a value"),
        ("--recipe Qwen/A --recipe Qwen/B", "more than once"),
        ("--recipe ../bad", "Invalid Recipe id"),
        ("--recipe-pr 0", "positive integer"),
        ("--recipe-pr abc", "positive integer"),
        ("x" * 513, "too long"),
    ],
)
def test_parse_command_args_rejects_bad_input(args: str, needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs.parse_command_args(args)


def test_recipe_ids_from_changed_files_handles_rename_removal_and_templates() -> None:
    files = [
        {
            "status": "renamed",
            "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml",
            "previous_filename": "recipes/overlays/Qwen/old.yaml",
        },
        {"status": "removed", "filename": "recipes/overlays/Qwen/Removed.yaml"},
        {"status": "modified", "filename": "recipes/models/OpenGVLab/InternVL3_5-38B.yaml"},
        {"status": "modified", "filename": "recipes/recipe-overlay-template.yaml"},
        {"status": "modified", "filename": "recipes/README.md"},
    ]
    assert rs.recipe_ids_from_changed_files(files) == [
        "OpenGVLab/InternVL3_5-38B",
        "Qwen/Qwen3.8-27B",
    ]
    assert (
        rs.recipe_ids_from_changed_files([{"status": "removed", "filename": "recipes/overlays/Qwen/Removed.yaml"}])
        == []
    )


def test_fetch_pr_files_detects_incomplete_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    batch = [{"status": "modified", "filename": f"recipes/overlays/Qwen/M{i}.yaml"} for i in range(100)]
    monkeypatch.setattr(rs, "_gh_json", lambda *a, **k: batch)
    with pytest.raises(rs.RecipeSmokeError, match="incomplete file list"):
        rs.fetch_pr_files("o/r", 42, "tok")


def test_preview_url_validation_rejects_production_other_source_and_redirect_paths() -> None:
    default = rs.default_preview_url("vllm-ascend", 42)
    assert rs.validate_preview_url(default + "/", "vllm-ascend") == (default, 42)
    # A preview for another PR is allowed (for example a recipe PR triggered from a wrapper PR).
    other_pr = rs.default_preview_url("vllm-ascend", 99)
    assert rs.validate_preview_url(other_pr, "vllm-ascend") == (other_pr, 99)
    for url, source, needle in [
        ("http://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app", "vllm-ascend", "https origin"),
        ("https://recipes.vllm.ai", "vllm-ascend", "Recipes PR preview"),
        (default.replace("vllm-ascend", "other-source"), "vllm-ascend", "Recipes PR preview"),
        (default + "/Qwen/Qwen3.8-27B.json", "vllm-ascend", "without path"),
        (default.replace("https://", "https://user:pass@"), "vllm-ascend", "without path"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.validate_preview_url(url, source)


def test_select_recipe_selection_prefers_ascend_and_honors_overrides() -> None:
    assert rs.select_recipe_selection(_metadata(), "Qwen/Qwen3.8-27B", None, None) == (
        "ascend_910b",
        "ascend_w8a8",
    )
    assert rs.select_recipe_selection(_metadata(), "Qwen/Qwen3.8-27B", "ascend_910c", None) == (
        "ascend_910c",
        "ascend_w8a8",
    )
    assert rs.select_recipe_selection(_metadata(), "Qwen/Qwen3.8-27B", "ascend_910b", "default") == (
        "ascend_910b",
        "default",
    )
    for hardware, variant, needle in [
        ("ascend_950dt", None, "unsupported"),
        ("ascend_910b", "missing_variant", "not offered"),
        ("ascend_910x", None, "does not declare hardware"),
    ]:
        with pytest.raises(rs.RecipeSmokeError, match=needle):
            rs.select_recipe_selection(_metadata(), "Qwen/Qwen3.8-27B", hardware, variant)


def test_select_recipe_selection_supports_old_schema_variants() -> None:
    metadata = {
        "hf_id": "Qwen/Qwen3-Coder-30B-A3B-Instruct",
        "meta": {
            "hardware": {"ascend_910c": "verified"},
            "default_hardware": "ascend_910c",
        },
        "recommended_command": {"hardware": "ascend_910c", "variant": "default"},
        "variants": {
            "bf16_generic": {"supported_hardware": ["h100", "h200"]},
            "default": {
                "supported_hardware": ["ascend_910c"],
                "hardware_overrides": {"ascend_910c": {"docker_image": "img"}},
            },
            "bf16": {
                "supported_hardware": ["ascend_910c"],
                "hardware_overrides": {"ascend_910c": {"docker_image": "img"}},
            },
        },
    }
    hf_id = "Qwen/Qwen3-Coder-30B-A3B-Instruct"
    assert rs.select_recipe_selection(metadata, hf_id, None, None) == ("ascend_910c", "default")
    assert rs.select_recipe_selection(metadata, hf_id, "ascend_910c", "bf16") == ("ascend_910c", "bf16")
    with pytest.raises(rs.RecipeSmokeError, match="not offered"):
        rs.select_recipe_selection(metadata, hf_id, "ascend_910c", "bf16_generic")
    with pytest.raises(rs.RecipeSmokeError, match="does not declare hardware"):
        rs.select_recipe_selection(metadata, hf_id, "ascend_910b", None)
    with pytest.raises(rs.RecipeSmokeError, match="only supports Ascend"):
        rs.select_recipe_selection(metadata, hf_id, "h100", None)


def test_validate_render_and_probe_spec_keep_raw_env_for_npu_expansion() -> None:
    render = _render()
    spec = rs.build_probe_spec(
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
        hf_id="Qwen/Qwen3.8-27B",
        hardware="ascend_910b",
        variant="ascend_w8a8",
        render=render,
    )
    assert spec["required_npus"] == 4
    assert spec["runner"] == "linux-aarch64-a2b3-4"
    assert spec["chip"] == "a2"
    assert spec["model"] == "Eco-Tech/Qwen3.8-27B-w8a8"
    assert spec["serve_args"][-2:] == ["--port", "$SERVER_PORT"]
    # Critical: CPU prepare must NOT expand NPU dynamic library paths.
    assert spec["env"]["LD_LIBRARY_PATH"] == "/opt/custom:$LD_LIBRARY_PATH"
    assert "HCCL_BUFFSIZE" in spec["env"]
    assert spec["smoke"] == {"prompt": "你好", "max_tokens": 16, "curl_timeout_seconds": 120}
    assert all(value is not None for value in (spec["repo"], spec["pr_number"], spec["head_sha"], spec["request_id"]))


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"selection": {"hardware": "ascend_910b", "variant": "ascend_w8a8", "adjusted": ["tp"]}}, "adjusted"),
        ({"deploy_type": "pd_cluster", "node_count": 2}, "single_node"),
        ({"node_count": 2}, "node_count"),
        ({"hardware": "ascend_910c"}, "does not match requested"),
        ({"argv": ["vllm", "serve", "model", "--data-parallel-address", "10.0.0.1"]}, "remote topology"),
        (
            {"argv": ["vllm", "serve", "model", "--data-parallel-size", "2", "--data-parallel-size-local", "2"]},
            "both --data-parallel-size",
        ),
        (
            {"argv": ["vllm", "serve", "model", "--tensor-parallel-size", "2", "--tensor-parallel-size=4"]},
            "conflicting values",
        ),
        ({"argv": ["vllm", "serve"]}, "Malformed Recipe render launch"),
        ({"argv": ["vllm", "serve", "model", "--tensor-parallel-size"]}, "requires a value"),
    ],
)
def test_validate_render_rejects_non_smoke_or_ambiguous_shapes(overrides: dict[str, Any], needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs.validate_render(_render(**overrides), "Qwen/Qwen3.8-27B", "ascend_910b", "ascend_w8a8")


def test_runner_for_uses_known_pools_and_rejects_overflow() -> None:
    assert rs.runner_for("ascend_910c", 2)[0] == "linux-aarch64-a3-800i-2"
    assert rs.runner_for("ascend_910c", 16)[0] == "linux-aarch64-a3-800i-16"
    assert rs.runner_for("ascend_950dt", 1)[0] == "linux-aarch64-a5-fed-2"
    assert rs.runner_for("ascend_950dt", 4)[0] == "linux-aarch64-a5-8"
    assert rs.runner_for("ascend_950pr_8x", 8)[0] == "linux-aarch64-a5-8"
    with pytest.raises(rs.RecipeSmokeError, match="exceeds the largest"):
        rs.runner_for("ascend_910b", 16)


def test_launch_flags_support_underscores_and_visible_devices_validation() -> None:
    assert rs.required_device_count(["vllm", "serve", "M", "--tensor_parallel_size", "4"]) == 4
    assert rs.required_device_count(["vllm", "serve", "M", "--tensor-parallel-size=2"]) == 2
    with pytest.raises(rs.RecipeSmokeError, match="requires a value"):
        rs.required_device_count(["vllm", "serve", "M", "--tensor-parallel-size"])
    render = _render(env={"ASCEND_RT_VISIBLE_DEVICES": "0,1", "HCCL_BUFFSIZE": "512"})
    with pytest.raises(rs.RecipeSmokeError, match="exposes 2"):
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
            hf_id="Qwen/Qwen3.8-27B",
            hardware="ascend_910b",
            variant="ascend_w8a8",
            render=render,
        )


def test_extract_preview_commit_and_redirect_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    render = _render()
    assert rs.extract_preview_commit(_metadata(), render, "vllm-ascend") == HEAD
    render["source"]["overlays"][0]["sha"] = "f" * 40
    assert rs.extract_preview_commit(_metadata(), render, "vllm-ascend") == "f" * 40
    assert rs.sha_matches(HEAD[:12], HEAD) and not rs.sha_matches(OLD_HEAD[:12], HEAD)

    class RedirectingOpener:
        def open(self, request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(rs.urllib.request, "build_opener", lambda *a, **k: RedirectingOpener())
    with pytest.raises(rs.RecipeSmokeError, match="redirects are refused"):
        rs.fetch_json(
            "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app/Qwen/Qwen3.8-27B.json"
        )


def test_preview_url_rejects_invalid_ports_and_fetch_checks_final_url_and_http_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"
    for bad in (base + ":abc", base + ":99999"):
        with pytest.raises(rs.RecipeSmokeError, match="malformed"):
            rs.validate_preview_url(bad, "vllm-ascend")

    class ChangedUrlOpener:
        def open(self, request, timeout=None):
            class Response:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def geturl(self):
                    return "https://recipes.vllm.ai/Qwen/Qwen3.8-27B.json"

                def read(self, size=-1):
                    return b"{}"

            return Response()

    monkeypatch.setattr(rs.urllib.request, "build_opener", lambda *a, **k: ChangedUrlOpener())
    with pytest.raises(rs.RecipeSmokeError, match="changed URL"):
        rs.fetch_json(base + "/Qwen/Qwen3.8-27B.json")

    class ProtocolErrorOpener:
        def open(self, request, timeout=None):
            raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(rs.urllib.request, "build_opener", lambda *a, **k: ProtocolErrorOpener())
    with pytest.raises(rs.RecipeSmokeError, match="Could not fetch Recipe preview"):
        rs.fetch_json(base + "/Qwen/Qwen3.8-27B.json")


def test_register_resolve_and_state_binding_end_to_end(
    fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert (
        rs.main(
            [
                "register",
                "--pr-number",
                "42",
                "--head-sha",
                HEAD,
                "--request-id",
                "comment-7",
                "--comment-id",
                "7",
                "--actor",
                "alice",
            ]
        )
        == 0
    )
    meta = fake_github.state_meta()
    assert meta is not None
    assert meta["request"]["request_id"] == "comment-7"
    assert meta["request"]["head_sha"] == HEAD
    assert meta["request"]["state"] == "queued"
    assert "recipe-failure" in fake_github.labels
    assert fake_github.nudged == [42]

    fetched: list[str] = []

    def fake_fetch(url: str, timeout: int = 20) -> dict[str, Any]:
        fetched.append(url)
        if url.endswith("/Qwen/Qwen3.8-27B.json"):
            return _metadata()
        if url.startswith(rs.default_preview_url("vllm-ascend", 42)):
            return _render()
        raise AssertionError(f"unexpected preview fetch {url}")

    monkeypatch.setattr(rs, "fetch_json", fake_fetch)
    _resolve_env(monkeypatch)
    output_path = tmp_path / "github-output.txt"
    spec_path = tmp_path / "spec.json"
    rc = rs.main(["resolve", "--output", str(spec_path), "--github-output", str(output_path)])
    assert rc == 0
    outputs = dict(line.split("=", 1) for line in output_path.read_text(encoding="utf-8").splitlines() if "=" in line)
    spec = json.loads(base64.b64decode(outputs["spec_b64"]))
    assert spec["repo"] == "o/r"
    assert spec["pr_number"] == 42
    assert spec["head_sha"] == HEAD
    assert spec["request_id"] == "comment-7"
    assert spec["preview_commit"] == HEAD
    assert spec["preview_digest"] == outputs["preview_digest"]
    assert spec["env"]["LD_LIBRARY_PATH"] == "/opt/custom:$LD_LIBRARY_PATH"
    assert all(url.startswith(rs.default_preview_url("vllm-ascend", 42)) for url in fetched)
    meta = fake_github.state_meta()
    assert meta is not None
    assert meta["request"]["state"] == "prepared"
    assert meta["request"]["recipe_id"] == "Qwen/Qwen3.8-27B"
    assert meta["request"]["preview_pr"] == 42
    assert meta["request"]["preview_commit"] == HEAD
    assert meta["request"]["preview_digest"] == outputs["preview_digest"]


def test_recipe_failure_label_creation_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(method: str, path: str, token: str, payload: dict[str, Any] | None = None):
        calls.append((method, path, payload))
        if method == "GET":
            return 404, None
        return 422, {"message": "already_exists"}

    monkeypatch.setattr(rs, "_gh_request", fake_request)
    rs.ensure_label("o/r", "tok", rs.RECIPE_LABEL)
    assert calls[0][0] == "GET"
    assert calls[0][1] == "/repos/o/r/labels/recipe-failure"
    create = calls[1]
    assert create[0] == "POST" and create[1] == "/repos/o/r/labels"
    assert create[2]["name"] == "recipe-failure"
    assert "/ci recipe" in create[2]["description"]

    existing_calls: list[tuple[str, str]] = []

    def fake_existing(method: str, path: str, token: str, payload: dict[str, Any] | None = None):
        existing_calls.append((method, path))
        return 200, {"name": "recipe-failure"}

    monkeypatch.setattr(rs, "_gh_request", fake_existing)
    rs.ensure_label("o/r", "tok", rs.RECIPE_LABEL)
    assert existing_calls == [("GET", "/repos/o/r/labels/recipe-failure")]


def test_resolve_supports_recipe_pr_other_than_current_pr(
    fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rs.main(
        [
            "register",
            "--pr-number",
            "42",
            "--head-sha",
            HEAD,
            "--request-id",
            "comment-7",
            "--comment-id",
            "7",
        ]
    )
    fetched: list[str] = []

    def fake_fetch(url: str, timeout: int = 20) -> dict[str, Any]:
        fetched.append(url)
        if url.endswith("/Qwen/Qwen3.8-27B.json"):
            return _metadata()
        return _render()

    monkeypatch.setattr(rs, "fetch_json", fake_fetch)
    _resolve_env(monkeypatch, "--recipe-pr 99")
    output_path = tmp_path / "github-output.txt"
    assert rs.main(["resolve", "--github-output", str(output_path)]) == 0
    outputs = dict(line.split("=", 1) for line in output_path.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs["preview_pr"] == "99"
    assert all(url.startswith(rs.default_preview_url("vllm-ascend", 99)) for url in fetched)


def test_resolve_rejects_stale_preview_commit_and_official_url(
    fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    rs.main(
        [
            "register",
            "--pr-number",
            "42",
            "--head-sha",
            HEAD,
            "--request-id",
            "comment-7",
            "--comment-id",
            "7",
        ]
    )
    stale_render = _render(source={"overlays": [{"source": "vllm-ascend", "sha": OLD_HEAD}]})
    monkeypatch.setattr(
        rs,
        "fetch_json",
        lambda url, timeout=20: _metadata() if url.endswith("/Qwen/Qwen3.8-27B.json") else stale_render,
    )
    _resolve_env(monkeypatch)
    assert rs.main(["resolve"]) == 1
    # Official site is rejected before any preview fetch.
    _resolve_env(monkeypatch, "--preview-url https://recipes.vllm.ai")
    assert rs.main(["resolve"]) == 1
    # Missing preview commit is fail-closed (cannot bind preview to PR head).
    no_source = _render()
    no_source.pop("source")
    monkeypatch.setattr(
        rs,
        "fetch_json",
        lambda url, timeout=20: _metadata() if url.endswith("/Qwen/Qwen3.8-27B.json") else no_source,
    )
    _resolve_env(monkeypatch)
    assert rs.main(["resolve"]) == 1
    # Metadata and render disagreeing on the source commit means deployment moved mid-read.
    moved_meta = _metadata()
    moved_meta["source"] = {"overlays": [{"source": "vllm-ascend", "sha": OLD_HEAD}]}
    monkeypatch.setattr(
        rs,
        "fetch_json",
        lambda url, timeout=20: moved_meta if url.endswith("/Qwen/Qwen3.8-27B.json") else _render(),
    )
    _resolve_env(monkeypatch)
    assert rs.main(["resolve"]) == 1


def test_resolve_ignores_removed_recipe_and_requires_recipe_for_multiple(
    fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    rs.main(
        [
            "register",
            "--pr-number",
            "42",
            "--head-sha",
            HEAD,
            "--request-id",
            "comment-7",
            "--comment-id",
            "7",
        ]
    )
    fake_github.files = [
        {"status": "removed", "filename": "recipes/overlays/Qwen/Removed.yaml"},
        {
            "status": "renamed",
            "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml",
            "previous_filename": "recipes/overlays/Qwen/Old.yaml",
        },
    ]
    monkeypatch.setattr(
        rs,
        "fetch_json",
        lambda url, timeout=20: _metadata() if url.endswith("/Qwen/Qwen3.8-27B.json") else _render(),
    )
    _resolve_env(monkeypatch)
    assert rs.main(["resolve"]) == 0
    fake_github.files = [
        {"status": "modified", "filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml"},
        {"status": "modified", "filename": "recipes/overlays/Qwen/Qwen3.5-27B.yaml"},
    ]
    _resolve_env(monkeypatch)
    assert rs.main(["resolve"]) == 1
    _resolve_env(monkeypatch, "--recipe Qwen/Qwen3.8-27B")
    assert rs.main(["resolve"]) == 0


def test_resolve_rejects_conflicting_preview_url_and_recipe_pr(
    fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    rs.main(
        [
            "register",
            "--pr-number",
            "42",
            "--head-sha",
            HEAD,
            "--request-id",
            "comment-7",
            "--comment-id",
            "7",
        ]
    )
    _resolve_env(
        monkeypatch,
        "--recipe Qwen/Qwen3.8-27B --recipe-pr 99 "
        "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-100-inferact-inc.vercel.app",
    )
    assert rs.main(["resolve"]) == 1


def test_resolve_rejects_unregistered_manual_dispatch(fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    _resolve_env(monkeypatch)
    assert rs.main(["resolve"]) == 1


def test_resolve_generic_exception_records_error_output(
    fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rs.main(
        [
            "register",
            "--pr-number",
            "42",
            "--head-sha",
            HEAD,
            "--request-id",
            "comment-7",
            "--comment-id",
            "7",
        ]
    )
    _resolve_env(monkeypatch)
    monkeypatch.setattr(
        rs,
        "fetch_json",
        lambda url, timeout=20: (_ for _ in ()).throw(ValueError("malformed preview value")),
    )
    output_path = tmp_path / "github-output.txt"
    assert rs.main(["resolve", "--github-output", str(output_path)]) == 1
    assert "error=malformed preview value" in output_path.read_text(encoding="utf-8")


def test_report_failure_success_scope_and_stale_rules(fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_state(fake_github, _state_meta())
    common = [
        "report",
        "--pr-number",
        "42",
        "--request-id",
        "comment-7",
        "--comment-id",
        "7",
        "--head-sha",
        HEAD,
        "--run-url",
        "https://github.com/o/r/actions/runs/9",
    ]
    # cancelled reports must not overwrite the state comment
    before = fake_github.comments[0]["body"]
    assert rs.main([*common, "--result", "cancelled"]) == 0
    assert fake_github.comments[0]["body"] == before

    # A failed scope is recorded and blocks
    assert (
        rs.main(
            [
                *common,
                "--result",
                "failure",
                "--hf-id",
                "Qwen/Qwen3.8-27B",
                "--hardware",
                "ascend_910b",
                "--variant",
                "ascend_w8a8",
                "--preview-url",
                rs.default_preview_url("vllm-ascend", 42),
                "--preview-pr",
                "42",
                "--preview-digest",
                "a" * 64,
                "--error",
                "probe failed",
            ]
        )
        == 0
    )
    meta = fake_github.state_meta()
    assert meta["request"]["state"] == "failure"
    assert meta["scopes"]["Qwen/Qwen3.8-27B|ascend_910b|ascend_w8a8"]["status"] == "failure"
    assert "recipe-failure" in fake_github.comments[0]["body"]

    # A different Recipe succeeding keeps the first scoped failure sticky.
    meta["request"]["request_id"] = "comment-8"
    meta["request"]["comment_id"] = 8
    meta["request"]["state"] = "prepared"
    fake_github.comments[0]["body"] = rs.state_comment_body(meta, "state")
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
    meta = fake_github.state_meta()
    assert meta["scopes"]["Qwen/Qwen3.8-27B|ascend_910b|ascend_w8a8"]["status"] == "failure"
    assert meta["scopes"]["Qwen/Qwen3.5-27B|ascend_910b|ascend_w8a8"]["status"] == "success"
    assert "Unresolved scoped failures" in fake_github.comments[0]["body"]

    # Stale request id is ignored.
    before = fake_github.comments[0]["body"]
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
    )
    assert fake_github.comments[0]["body"] == before

    # PR head advanced during run: mark stale, never pass the new head.
    fake_github.pull["head"]["sha"] = OLD_HEAD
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
    assert fake_github.state_meta()["request"]["state"] == "stale"


def test_dispatch_failed_records_blocking_state(fake_github: FakeGitHub) -> None:
    rs.main(
        [
            "register",
            "--pr-number",
            "42",
            "--head-sha",
            HEAD,
            "--request-id",
            "comment-7",
            "--comment-id",
            "7",
        ]
    )
    assert (
        rs.main(
            [
                "dispatch-failed",
                "--pr-number",
                "42",
                "--request-id",
                "comment-7",
                "--comment-id",
                "7",
                "--error",
                "gh workflow run failed",
            ]
        )
        == 0
    )
    meta = fake_github.state_meta()
    assert meta["request"]["state"] == "dispatch_failed"
    assert meta["scopes"]["_preflight"]["status"] == "failure"
    assert "recipe-failure" in fake_github.comments[0]["body"]
    assert fake_github.nudged == [42, 42]
