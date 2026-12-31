# SPDX-License-Identifier: Apache-2.0
"""Test the exact #26556 PR CI head in a temporary worktree, without the AI or the publisher."""

import json
import os
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from main2main_flow import flow
from main2main_flow.scripts.utils.final_quality_gate import run_final_quality_gate
from main2main_flow.scripts.utils.run_tests import detect_free_npu_chips, run_tests
from main2main_flow.scripts.utils.utils import tag_test_pythonpath

BASE = "9017cfb2355e240aba719be6dc9534a1cc9c1eaf"
PR_HEAD = "0d740252405d5b3c2f70ff669f07bc1163c3bd35"
TREE = "864e197ed919a7b91c49d73374789df324c8c7fc"
MAIN = "a2bf3a188a584643c9e5ef558afa33badbae3959"
TARGET = "770a0d5eab903ce8c34f7fd24334cb190dabae94"

# The single-card model cache on the A2 pool covers these exact PR selectors.
ONE_CARD = "tests/e2e/pull_request/one_card/"
A2_CASES = {
    ONE_CARD + "lora/test_olmoe_lora.py": 1,
    ONE_CARD + "lora/test_qwen3_multi_loras.py": 2,
    ONE_CARD + "model_runner_v2/test_llama3_1_8b_eagle.py::test_eagle_spec_decoding": 3,
    ONE_CARD + "pooling/test_classification.py": 1,
    ONE_CARD + "test_qwen3_8b_w8a8.py": 1,
    ONE_CARD + "test_mla_precision.py": 11,
    ONE_CARD + "test_sfa_v1_precision.py": 66,
    ONE_CARD + "test_vlm.py": 4,
}


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE, check=True, timeout=300).stdout


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def prepare(workspace, source):
    upstream = source / "vllm-upstream"
    require(git(source, "rev-parse", "HEAD").decode().strip() == PR_HEAD, "Unexpected PR head")
    require(git(source, "rev-parse", "HEAD^{tree}").decode().strip() == TREE, "Unexpected PR CI tree")
    require(git(source, "merge-base", PR_HEAD, BASE).decode().strip() == BASE, "Wrong PR CI base")
    require(flow.Main2MainFlow._pinned_main_available(upstream, MAIN), "Expected clean installed main")
    workspace.mkdir(parents=True, exist_ok=False)
    plugin = workspace / "plugin"
    git(upstream, "worktree", "add", "--detach", str(workspace / "new"), TARGET)
    git(source, "worktree", "add", "--detach", str(plugin), PR_HEAD)
    flow.Main2MainFlow._copy_release_build(source, plugin, PR_HEAD)
    # Only the disposable worktree uses the CI base as the diff reference.
    # Leave its index and files exactly as built from the tested PR head.
    git(plugin, "reset", "--soft", BASE)
    print(f"[control] #26556 CI head={PR_HEAD} base={BASE} tree={TREE}", flush=True)


def verify(workspace, upstream):
    require(flow.Main2MainFlow._pinned_main_available(upstream, MAIN), "Installed main changed")
    for name, sha in (("new", TARGET), ("plugin", BASE)):
        repo = workspace / name
        require(git(repo, "rev-parse", "HEAD").decode().strip() == sha, f"{name} checkout changed")
        git(repo, "diff", "--quiet", PR_HEAD if name == "plugin" else sha, "--")
    require(git(workspace / "plugin", "write-tree").decode().strip() == TREE, "PR CI tree changed")
    pins = workspace / "plugin" / ".github"
    require((pins / "vllm-release-tag.commit").read_text().strip() == "v0.36.0", "Wrong target tag")
    require((pins / "vllm-main-verified.commit").read_text().strip() == MAIN, "Wrong main pin")


def static(workspace, upstream, focused):
    gate = workspace / "quality_gate"
    required = {"format", "mypy", "mypy-tests-imports", "vllm-imports", "security-shapes"}
    passed, _ = run_final_quality_gate(
        ascend_path=workspace / "plugin",
        vllm_path=upstream,
        log_dir=gate,
        release_tag="0.36.0",
        vllm_release_path=workspace / "new",
        release_upgrade=True,
        verified_commit=TARGET,
        scope={"checks": sorted(required), "fresh_mypy": True} if focused else None,
    )
    result = json.loads((gate / "quality_gate.json").read_text())
    checks = result["checks"]
    for check in checks:
        print(f"[control] {check['name']} passed={check['passed']} skipped={check.get('skipped')}")
    if focused:
        completed = {c["name"] for c in checks if c["passed"] and not c.get("skipped")}
        require(
            passed and result["reduced"] and completed == required, f"Static checks missing: {required - completed}"
        )
        return
    lanes = next(c for c in checks if c["name"] == "ut").get("lanes", [])
    for lane in lanes:
        print(
            f"[control] UT {lane['lane']} exit={lane['exit']} passed={lane.get('passed')} "
            f"failed={lane.get('failed')} errors={lane.get('error')} version={lane.get('version')}"
        )
    require(passed and result["all_passed"] and not result["reduced"], f"Failed checks {result['failed_checks']}")
    require(
        [lane["lane"] for lane in lanes] == ["main", "release"]
        and all(
            lane.get("workers") == 8
            and lane.get("targets") == 931
            and lane.get("exit") == 0
            and not lane.get("problem")
            and not lane.get("not_run")
            for lane in lanes
        ),
        "Missing full dual-version UT evidence",
    )
    missing = [check["name"] for check in checks if check.get("skipped")]
    require(not missing, f"Checks not executed: {missing}")


def check_runtime(plugin, tree, release):
    # Probe in a fresh process exactly where the test interpreter will look.
    code = """
import importlib.util, json, sys, vllm
print(f"[control] imported {vllm.__file__} version={vllm.__version__}", file=sys.stderr)
import vllm_ascend
from vllm_ascend.utils import vllm_version_is
tool = importlib.util.find_spec("tools.send_mm_request")
print(json.dumps([vllm.__file__, vllm_ascend.__file__, vllm.__version__, vllm_version_is('0.36.0'), tool.origin]))
"""
    raw = subprocess.check_output([sys.executable, "-c", code], cwd=plugin, text=True, timeout=120)
    upstream, ascend, version, is_target, tool = json.loads(raw.strip().splitlines()[-1])
    require(Path(tool).resolve() == plugin / "tools/send_mm_request.py", "Wrong E2E tools package")
    print(f"[control] probe upstream={upstream} plugin={ascend} version={version} target={is_target}")
    require(Path(upstream).resolve().is_relative_to(tree / "vllm"), "Wrong vLLM source")
    require(Path(ascend).resolve().is_relative_to(plugin / "vllm_ascend"), "Wrong plugin source")
    require(
        is_target is release and (not release or version.split("+")[0] in ("dev", "0.36.0")),
        "Version predicate does not match the requested lane",
    )


def split_main(cases, pool):
    require(pool in ("a2", "a3"), "Missing or invalid hardware pool")
    require(len(cases) == len(set(cases)) == 48 and A2_CASES.keys() <= set(cases), "Unexpected main selection")
    return [case for case in cases if (case in A2_CASES) == (pool == "a2")]


def verify_a2_reports(workspace):
    reports = []
    for path in (workspace.parent / "progress").glob("pytest-main-*.log"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if " a2-result " in line:
                reports.append(line.split(" a2-result ", 1)[1].split(" ", 1))
    nodes = [node for _, node in reports]
    expected = {case.split("::")[0]: count for case, count in A2_CASES.items()}
    require(
        len(nodes) == len(set(nodes)) and Counter(node.split("::")[0] for node in nodes) == expected,
        f"Incorrect A2 coverage: {len(nodes)} reports",
    )
    skipped = [node for status, node in reports if status != "passed"]
    require(skipped == [ONE_CARD + "test_vlm.py::test_multimodal_vl[hunyuan-vl]"], f"Unexpected non-passes: {skipped}")
    print("[control] A2 88 passed, Hunyuan-VL skipped")


def hardware(workspace, upstream, lane, focused):
    release = lane == "release"
    tree = workspace / "new" if release else upstream
    plugin = workspace / "plugin"
    cases = json.loads((workspace.parent / "selectors.json").read_text())[lane]
    require(len(set(cases)) == len(cases) == (8 if release else 48), f"Unexpected {lane} coverage")
    if release:
        os.environ["VLLM_VERSION"] = "0.36.0"
    check_runtime(plugin, tree, release)
    pool = os.environ["CONTROL_POOL"]
    if not release and not focused:
        cases = split_main(cases, pool)
    if focused:
        if release:
            print("[control] Target imports checked only, no release smoke")
            return
        selected = [
            "tests/e2e/pull_request/two_card/test_disaggregated_encoder.py",
            "tests/e2e/pull_request/four_card/test_pipeline_parallel.py",
        ]
        require(set(selected).issubset(cases), "Incorrect focused E2E selectors")
        cases = selected
    if pool == "a2":
        require(not focused and not release, "Only the main single-card suites run on A2")
        # A2 npu-smi has no Phy-ID column. Verify the single device exposed to
        # the container via the runtime instead of using its host card number.
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import torch, torch_npu; assert torch.npu.device_count() == 1; print(torch.npu.get_device_name(0))",
            ],
            cwd=plugin,
            timeout=120,
            check=True,
        )
        os.environ["ASCEND_RT_VISIBLE_DEVICES"] = "0"
    else:
        free, total = detect_free_npu_chips()
        require(free and total, "No free NPU")
        os.environ.setdefault("ASCEND_RT_VISIBLE_DEVICES", ",".join(map(str, free)))
    batches = [(cases, False)]
    if pool == "a3" and not release and not focused:
        # Two DPVllmRunner suites failed at worker startup on a reused A3
        # window. Run all such suites without co-tenants for this PR control.
        # Both fusion tests also bind MASTER_PORT=12345 on the same host.
        sources = {case: (plugin / case.split("::")[0]).read_text(encoding="utf-8") for case in cases}
        dp = [case for case, source in sources.items() if "DPVllmRunner(" in source]
        fixed_port = [case for case, source in sources.items() if '"MASTER_PORT": "12345"' in source]
        isolated = dp + fixed_port
        require(len(dp) == 4 and len(fixed_port) == 2 and len(set(isolated)) == 6, "Unexpected A3 resource groups")
        print(f"[control] isolated selectors: {isolated}")
        batches = [(isolated, True), ([case for case in cases if case not in isolated], False)]

    suites = {}
    complete = True
    for number, (batch, serial) in enumerate(batches, 1):
        result = run_tests(
            vllm_path=str(upstream),
            vllm_commit=MAIN,
            ascend_path=str(plugin),
            ascend_commit=BASE,
            step_id="final-quality-gate-release-smoke" if release else "gate-e2e",
            test_cases=batch,
            sequential=serial,
            round_number=number,
            test_timeouts=None if release else flow._resolve_test_timeouts(),
            log_dir=str(workspace / "quality_gate"),
            skip_setup=True,
            use_vllm_source=not release,
        )
        reported = result.get("suite_results", {})
        print(f"[control] {pool} {lane} batch={number} serial={serial} reported={len(reported)}/{len(batch)}")
        if (
            not result.get("can_commit")
            or result.get("device_skipped")
            or set(reported) != set(batch)
            or suites.keys() & reported.keys()
        ):
            complete = False
        suites.update(reported)
    failed = [
        name
        for name in cases
        if suites.get(name, {}).get("ci_result") != "passed" or suites[name].get("run_suite_exit_code") != 0
    ]
    print(f"[control] {lane} expected={len(cases)} reported={len(suites)} failed or missing={len(failed)}")
    require(
        complete and set(suites) == set(cases) and not failed,
        f"{lane} failed or missing suites: {failed}",
    )
    if pool == "a2":
        verify_a2_reports(workspace)


def main(stage):
    workspace = Path(os.environ["MAIN2MAIN_WORKSPACE"]).resolve()
    source = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    require(
        os.environ["PLUGIN_SHA"] == PR_HEAD and os.environ["MAIN_PIN"] == MAIN and os.environ["TARGET_SHA"] == TARGET,
        "Control pins do not match",
    )
    require(
        os.environ["PUSH_TO_GITHUB"] == "false" and os.environ["MAIN2MAIN_PR_WATCH"] == "0",
        "Control requires publishing and monitoring disabled",
    )
    upstream = source / "vllm-upstream"
    if stage == "prepare":
        prepare(workspace, source)
    verify(workspace, upstream)
    os.environ.pop("VLLM_VERSION", None)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    focused = os.environ.get("CHECK_STATIC_IMPORTS") == "true"
    try:
        with ExitStack() as stack:
            os.environ["PYTHONPATH"] = tag_test_pythonpath(
                stack,
                workspace / "plugin",
                workspace / "new" if stage == "release" else upstream,
                os.getenv("PYTHONPATH", ""),
            )
            if stage == "static":
                static(workspace, upstream, focused)
            elif stage in ("main", "release"):
                hardware(workspace, upstream, stage, focused)
            else:
                require(stage == "prepare", "Unknown control stage")
    finally:
        verify(workspace, upstream)
    print(f"[control] {stage} passed, source verified")


if __name__ == "__main__":
    main(sys.argv[1])
