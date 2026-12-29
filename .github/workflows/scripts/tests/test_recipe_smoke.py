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
import json
from pathlib import Path
from typing import Any

import pytest
import recipe_smoke as rs
import yaml


def _metadata() -> dict[str, Any]:
    return {
        "hf_id": "Qwen/Qwen3.8-27B",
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


def _render(**overrides: Any) -> dict[str, Any]:
    render: dict[str, Any] = {
        "hf_id": "Qwen/Qwen3.8-27B",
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
        },
    }
    render.update(overrides)
    return render


def test_parse_command_args_supports_equals_and_space_forms() -> None:
    parsed = rs.parse_command_args(
        "--recipe Qwen/Qwen3.8-27B --hardware=ascend_910b --variant ascend_w8a8 "
        "--preview-url https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"
    )
    assert parsed == {
        "recipe": "Qwen/Qwen3.8-27B",
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "preview_url": "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app",
    }
    assert rs.parse_command_args("") == {
        "recipe": None,
        "hardware": None,
        "variant": None,
        "preview_url": None,
    }


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        ("--unknown x", "Unknown /ci recipe argument"),
        ("--recipe", "requires a value"),
        ("--recipe Qwen/A --recipe Qwen/B", "more than once"),
        ("--recipe ../bad", "Invalid Recipe id"),
        ("x" * 513, "too long"),
    ],
)
def test_parse_command_args_rejects_bad_input(args: str, needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs.parse_command_args(args)


def test_recipe_ids_from_changed_files_handles_overlays_models_and_renames() -> None:
    files = [
        "recipes/overlays/Qwen/Qwen3.8-27B.yaml",
        "recipes/overlays/Qwen/Qwen3.8-27B.yaml",
        "recipes/models/OpenGVLab/InternVL3_5-38B.yaml",
        "recipes/overlays/old/DeepSeek-V4-Pro.yml",
        "recipes/recipe-overlay-template.yaml",
        "recipes/README.md",
        "docs/source/tutorials/models/Qwen3.8-27B.md",
    ]
    assert rs.recipe_ids_from_files(files) == [
        "OpenGVLab/InternVL3_5-38B",
        "Qwen/Qwen3.8-27B",
        "old/DeepSeek-V4-Pro",
    ]


def test_preview_url_defaults_to_pr_preview_and_rejects_other_hosts() -> None:
    default = rs.default_preview_url(42)
    assert default == "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"
    assert rs.validate_preview_url(default + "/", 42) == default
    with pytest.raises(rs.RecipeSmokeError, match="https origin"):
        rs.validate_preview_url("http://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app", 42)
    with pytest.raises(rs.RecipeSmokeError, match="Recipe PR preview"):
        rs.validate_preview_url("https://recipes.vllm.ai", 42)
    with pytest.raises(rs.RecipeSmokeError, match="points at PR #43"):
        rs.validate_preview_url(rs.default_preview_url(43), 42)
    with pytest.raises(rs.RecipeSmokeError, match="without path"):
        rs.validate_preview_url(default + "/Qwen/Qwen3.8-27B.json", 42)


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


@pytest.mark.parametrize(
    ("hardware", "variant", "needle"),
    [
        ("ascend_950dt", None, "unsupported"),
        ("ascend_910b", "missing_variant", "not offered"),
        ("ascend_910x", None, "does not declare hardware"),
    ],
)
def test_select_recipe_selection_rejects_unsupported_choices(hardware: str, variant: str | None, needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs.select_recipe_selection(_metadata(), "Qwen/Qwen3.8-27B", hardware, variant)


def test_validate_render_and_build_sit_config_use_preview_launch_only() -> None:
    render = _render()
    argv = rs.validate_render(render, "Qwen/Qwen3.8-27B", "ascend_910b", "ascend_w8a8")
    assert argv[2] == "Eco-Tech/Qwen3.8-27B-w8a8"
    spec = rs.build_smoke_spec(
        42,
        "abc123",
        "Qwen/Qwen3.8-27B",
        "ascend_910b",
        "ascend_w8a8",
        rs.default_preview_url(42),
        render,
    )
    assert spec["required_npus"] == 4
    assert spec["runner"] == "linux-aarch64-a2b3-4"
    assert spec["chip"] == "a2"
    assert spec["render_url"].startswith(rs.default_preview_url(42) + "/Qwen/Qwen3.8-27B.json?")
    assert "recipes.vllm.ai" not in spec["render_url"]
    config = rs.build_sit_config(render, spec)
    case = config["test_cases"][0]
    assert case["model"] == "Eco-Tech/Qwen3.8-27B-w8a8"
    assert case["server_cmd"] == [
        "--tensor-parallel-size",
        "2",
        "--data-parallel-size",
        "2",
        "--port",
        "$SERVER_PORT",
    ]
    assert case["envs"]["HCCL_BUFFSIZE"] == "512"
    assert case["envs"]["SERVER_PORT"] == "DEFAULT_PORT"
    assert case["test_content"] == ["curl_smoke"]
    assert case["prompts"] == ["你好"]
    assert case["api_keyword_args"] == {"max_tokens": 16}
    assert case["curl_timeout_seconds"] == 120


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"selection": {"hardware": "ascend_910b", "variant": "ascend_w8a8", "adjusted": ["tp"]}}, "adjusted"),
        ({"deploy_type": "pd_cluster", "node_count": 2}, "single_node"),
        ({"node_count": 2}, "node_count"),
        ({"hardware": "ascend_910c"}, "does not match requested"),
    ],
)
def test_validate_render_rejects_non_smoke_shapes(overrides: dict[str, Any], needle: str) -> None:
    with pytest.raises(rs.RecipeSmokeError, match=needle):
        rs.validate_render(_render(**overrides), "Qwen/Qwen3.8-27B", "ascend_910b", "ascend_w8a8")


def test_runner_for_uses_smallest_adequate_npu_pool() -> None:
    assert rs.runner_for("ascend_910c", 2)[0] == "linux-aarch64-a3-800i-2"
    assert rs.runner_for("ascend_910c", 16)[0] == "linux-aarch64-a3-800i-16"
    assert rs.runner_for("ascend_950dt", 1)[0] == "linux-aarch64-a5-fed-2"
    assert rs.runner_for("ascend_950pr_8x", 8)[0] == "linux-aarch64-a5-8"
    with pytest.raises(rs.RecipeSmokeError, match="exceeds the largest"):
        rs.runner_for("ascend_910b", 16)


def test_resolve_end_to_end_emits_outputs_from_preview(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    metadata = _metadata()
    render = _render()
    fetched: list[str] = []

    def fake_gh(method: str, path: str, token: str, payload: Any = None) -> Any:
        assert token == "tok"
        if path.startswith("/repos/o/r/pulls/42/files"):
            return [{"filename": "recipes/overlays/Qwen/Qwen3.8-27B.yaml"}]
        if path == "/repos/o/r/pulls/42":
            return {"state": "open", "base": {"ref": "main"}, "head": {"sha": "abc123def456"}}
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    def fake_fetch(url: str, timeout: int = 20) -> dict[str, Any]:
        fetched.append(url)
        if url.endswith("/Qwen/Qwen3.8-27B.json"):
            return metadata
        if url.startswith("https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app/"):
            return render
        raise AssertionError(f"unexpected preview fetch {url}")

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("COMMAND_ARGS", "")
    monkeypatch.setattr(rs, "_gh_json", fake_gh)
    monkeypatch.setattr(rs, "fetch_json", fake_fetch)
    spec_path = tmp_path / "spec.json"
    output_path = tmp_path / "github-output.txt"
    rc = rs.main(["resolve", "--output", str(spec_path), "--github-output", str(output_path)])
    assert rc == 0
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    assert spec["head_sha"] == "abc123def456"
    assert spec["runner"] == "linux-aarch64-a2b3-4"
    assert spec["preview_base_url"] == rs.default_preview_url(42)
    assert all(url.startswith(rs.default_preview_url(42)) for url in fetched)
    outputs = dict(line.split("=", 1) for line in output_path.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert json.loads(outputs["spec_json"])["hf_id"] == "Qwen/Qwen3.8-27B"
    decoded_config = yaml.safe_load(base64.b64decode(outputs["config_b64"]).decode("utf-8"))
    assert decoded_config["test_cases"][0]["test_content"] == ["curl_smoke"]
    assert decoded_config["test_cases"][0]["prompts"] == ["你好"]
    assert outputs["display_name"] == "Qwen/Qwen3.8-27B ascend_910b/ascend_w8a8"


def test_resolve_failure_records_error_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("COMMAND_ARGS", "--recipe Qwen/Qwen3.8-27B")
    monkeypatch.setattr(
        rs,
        "_gh_json",
        lambda method, path, token, payload=None: {
            "state": "open",
            "base": {"ref": "main"},
            "head": {"sha": "abc123"},
        },
    )
    monkeypatch.setattr(
        rs,
        "fetch_json",
        lambda url, timeout=20: (_ for _ in ()).throw(rs.RecipeSmokeError("Recipe preview returned HTTP 404")),
    )
    output_path = tmp_path / "github-output.txt"
    rc = rs.main(["resolve", "--github-output", str(output_path)])
    assert rc == 1
    assert "error=Recipe preview returned HTTP 404" in output_path.read_text(encoding="utf-8")


def test_render_writes_minimal_sit_yaml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    metadata = _metadata()
    render = _render()
    spec = rs.build_smoke_spec(
        42,
        "abc123",
        "Qwen/Qwen3.8-27B",
        "ascend_910b",
        "ascend_w8a8",
        rs.default_preview_url(42),
        render,
    )
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    output_file = tmp_path / "config.yaml"

    def fake_fetch(url: str, timeout: int = 20) -> dict[str, Any]:
        assert url == spec["render_url"]
        return render

    monkeypatch.setattr(rs, "fetch_json", fake_fetch)
    assert rs.main(["render", "--spec-file", str(spec_file), "--output", str(output_file)]) == 0
    config = yaml.safe_load(output_file.read_text(encoding="utf-8"))
    assert config["test_cases"][0]["test_content"] == ["curl_smoke"]
    assert config["test_cases"][0]["prompts"] == ["你好"]
    assert metadata["hf_id"] == config["recipe"]["hf_id"]


def test_report_creates_then_updates_single_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    comments: list[dict[str, Any]] = []
    calls: list[tuple[str, str]] = []

    def fake_gh(method: str, path: str, token: str, payload: Any = None) -> Any:
        calls.append((method, path))
        if method == "GET" and "/comments?" in path:
            return list(comments)
        if method == "POST" and path.endswith("/comments"):
            comments.append({"id": 1, "body": payload["body"]})
            return {"id": 1}
        if method == "PATCH" and "/issues/comments/1" in path:
            comments[0]["body"] = payload["body"]
            return {"id": 1}
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "tok")
    monkeypatch.setattr(rs, "_gh_json", fake_gh)
    common = [
        "report",
        "--pr-number",
        "42",
        "--run-url",
        "https://github.com/o/r/actions/runs/9",
        "--head-sha",
        "abc123def456",
        "--hf-id",
        "Qwen/Qwen3.8-27B",
        "--hardware",
        "ascend_910b",
        "--variant",
        "ascend_w8a8",
        "--preview-url",
        rs.default_preview_url(42),
    ]
    assert rs.main([*common, "--result", "failure", "--error", "preview not ready"]) == 0
    assert len(comments) == 1
    body = comments[0]["body"]
    assert body.startswith(rs.RESULT_COMMENT_MARKER)
    assert "failed" in body and "preview not ready" in body and "nightly-failure" in body
    assert rs.main([*common, "--result", "success"]) == 0
    assert len(comments) == 1
    body = comments[0]["body"]
    assert "passed" in body and "nightly-failure" in body
    assert any(method == "PATCH" for method, _ in calls)
