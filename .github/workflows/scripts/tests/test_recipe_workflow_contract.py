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

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2]


def _read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_recipe_chain_has_no_upstream_repository_guard() -> None:
    for name in (
        "bot_nightly_result_label.yaml",
        "recipes-preview.yml",
        "recipes-preview-comment.yml",
        "pr_recipe_command.yml",
        "recipe_smoke.yaml",
    ):
        assert "vllm-project/vllm-ascend" not in _read(name), name


def test_failure_label_writers_share_one_serialization_group() -> None:
    for name in (
        "bot_nightly_result_label.yaml",
        "pr_recipe_command.yml",
        "recipe_smoke.yaml",
    ):
        text = _read(name)
        assert "group: ci-gate-label-writes" in text, name
        assert "cancel-in-progress: false" in text, name


def test_recipe_smoke_uses_trusted_probe_and_verdict_jobs() -> None:
    text = _read("recipe_smoke.yaml")
    assert "recipe_smoke.py probe" in text
    assert "Fail unless prepare and smoke succeeded" in text
    assert "test_single_node.py" not in text
    jobs = yaml.safe_load(text)["jobs"]
    assert jobs["smoke"]["permissions"] == {"contents": "read"}
    assert jobs["smoke"]["env"]["VLLM_USE_MODELSCOPE"] == "True"
    smoke_steps = jobs["smoke"]["steps"]
    upload = next(step for step in smoke_steps if str(step.get("uses", "")).startswith("actions/upload-artifact"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "/tmp/recipe-smoke/"
    assert upload["with"]["retention-days"] == 7
    assert smoke_steps.index(upload) > next(
        i for i, step in enumerate(smoke_steps) if step.get("name") == "Run trusted probe"
    )
    assert '--error "$PREPARE_ERROR"' in text and "smoke probe failed" not in text
    checkout = jobs["prepare"]["steps"][0]
    assert checkout["with"]["persist-credentials"] is False
    assert all(job["steps"][0] == checkout for job in jobs.values())
    assert jobs["report"]["if"] == "always()"


def test_recipe_workflows_use_allowlisted_static_runner_labels() -> None:
    actionlint = yaml.safe_load((WORKFLOWS.parent / "actionlint.yaml").read_text(encoding="utf-8"))
    allowed = set(actionlint["self-hosted-runner"]["labels"])
    for name in ("pr_recipe_command.yml", "recipe_smoke.yaml"):
        jobs = yaml.safe_load(_read(name))["jobs"]
        for job in jobs.values():
            runs_on = job.get("runs-on")
            if isinstance(runs_on, str) and not runs_on.startswith("${{"):
                assert runs_on in allowed, (name, runs_on)


def test_recipe_command_handler_receives_preview_source() -> None:
    jobs = yaml.safe_load(_read("pr_recipe_command.yml"))["jobs"]
    env = jobs["dispatch"]["steps"][1]["env"]
    assert env["RECIPES_PREVIEW_SOURCE"] == "${{ vars.RECIPES_PREVIEW_SOURCE || 'vllm-ascend' }}"
