# SPDX-License-Identifier: Apache-2.0
"""Replay the reviewed patch in temporary worktrees, without the AI or the publisher."""

import json
import os
import subprocess
import sys
from pathlib import Path

from main2main_flow import flow
from main2main_flow.scripts.utils.final_quality_gate import run_final_quality_gate
from main2main_flow.scripts.utils.run_tests import detect_free_npu_chips, run_tests

BASE = "0e25eaf160e568aadf3de187e25d9b78f2ccbab9"
MERGED = "86f638ed289d480cac305f2a94b1fdbfbe74f3b5"
TREE = "7bf9289827ec7bdda4927ab382e7f3ad3a1db77f"
MAIN = "a2bf3a188a584643c9e5ef558afa33badbae3959"
TARGET = "770a0d5eab903ce8c34f7fd24334cb190dabae94"


def git(repo, *args, data=None):
    return subprocess.run(["git", *args], cwd=repo, input=data, stdout=subprocess.PIPE, check=True, timeout=300).stdout


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def prepare(workspace, source):
    upstream = source / "vllm-upstream"
    require(git(source, "rev-parse", MERGED + "^").decode().strip() == BASE, "Unexpected patch parent")
    require(git(source, "rev-parse", MERGED + "^{tree}").decode().strip() == TREE, "Unexpected reference tree")
    workspace.mkdir(parents=True, exist_ok=False)
    for name, repo, sha in (("main", upstream, MAIN), ("new", upstream, TARGET), ("plugin", source, BASE)):
        git(repo, "worktree", "add", "--detach", str(workspace / name), sha)
    plugin = workspace / "plugin"
    flow.Main2MainFlow._copy_release_build(source, plugin, BASE)
    patch = git(source, "diff", "--binary", "--full-index", BASE, MERGED)
    git(plugin, "apply", "--index", "--whitespace=nowarn", "-", data=patch)
    require(git(plugin, "write-tree").decode().strip() == TREE, "Applied tree differs from #26556")
    print(f"[control] Applied #26556, {len(patch)} patch bytes, tree={TREE}", flush=True)


def verify(workspace):
    for name, sha in (("main", MAIN), ("new", TARGET), ("plugin", BASE)):
        repo = workspace / name
        require(git(repo, "rev-parse", "HEAD").decode().strip() == sha, f"{name} checkout changed")
        git(repo, "diff", "--quiet", MERGED if name == "plugin" else sha, "--")
    pins = workspace / "plugin" / ".github"
    require((pins / "vllm-release-tag.commit").read_text().strip() == "v0.36.0", "Wrong target tag")
    require((pins / "vllm-main-verified.commit").read_text().strip() == MAIN, "Wrong main pin")


def static(workspace):
    gate = workspace / "quality_gate"
    passed, _ = run_final_quality_gate(
        ascend_path=workspace / "plugin",
        vllm_path=workspace / "main",
        log_dir=gate,
        release_tag="0.36.0",
        vllm_release_path=workspace / "new",
        release_upgrade=True,
        verified_commit=TARGET,
    )
    result = json.loads((gate / "quality_gate.json").read_text())
    checks = result["checks"]
    for check in checks:
        print(f"[control] {check['name']} passed={check['passed']} skipped={check.get('skipped')}")
    lanes = next(c for c in checks if c["name"] == "ut").get("lanes", [])
    for lane in lanes:
        print(
            f"[control] UT {lane['lane']} exit={lane['exit']} passed={lane.get('passed')} "
            f"failed={lane.get('failed')} errors={lane.get('error')} version={lane.get('version')}"
        )
    require(passed and result["all_passed"] and not result["reduced"], f"Failed checks {result['failed_checks']}")
    require(
        {lane["lane"] for lane in lanes} == {"main", "release"} and not any(lane.get("problem") for lane in lanes),
        "Missing full dual-version UT evidence",
    )
    missing = [check["name"] for check in checks if check.get("skipped")]
    require(not missing, f"Checks not executed: {missing}")


def check_runtime(plugin, tree, release):
    # Probe in a fresh process exactly where the test interpreter will look.
    code = """
import json, sys, vllm
print(f"[control] imported {vllm.__file__} version={vllm.__version__}", file=sys.stderr)
import vllm_ascend
from vllm_ascend.utils import vllm_version_is
print(json.dumps([vllm.__file__, vllm_ascend.__file__, vllm.__version__, vllm_version_is('0.36.0')]))
"""
    raw = subprocess.check_output([sys.executable, "-c", code], cwd=plugin, text=True, timeout=120)
    upstream, ascend, version, is_target = json.loads(raw.strip().splitlines()[-1])
    print(f"[control] probe upstream={upstream} plugin={ascend} version={version} target={is_target}")
    require(Path(upstream).resolve().is_relative_to(tree / "vllm"), "Wrong vLLM source")
    require(Path(ascend).resolve().is_relative_to(plugin / "vllm_ascend"), "Wrong plugin source")
    require(
        is_target is release and (not release or version.split("+")[0] in ("dev", "0.36.0")),
        "Version predicate does not match the requested lane",
    )


def hardware(workspace, lane):
    release = lane == "release"
    tree = workspace / ("new" if release else "main")
    plugin = workspace / "plugin"
    cases = json.loads((workspace.parent / "selectors.json").read_text())[lane]
    require(len(set(cases)) == len(cases) == (8 if release else 48), f"Unexpected {lane} coverage")
    if release:
        os.environ["VLLM_VERSION"] = "0.36.0"
        os.environ["PYTHONPATH"] = str(tree) + os.pathsep + os.environ["PYTHONPATH"]
    try:
        check_runtime(plugin, tree, release)
    except subprocess.CalledProcessError:
        # Compare the installed main checkout to the same SHA in the clean worktree.
        # Do not substitute this probe for a failed lane or fabricate a version.
        if not release:
            built = Path(os.environ["GITHUB_WORKSPACE"]).resolve() / "vllm-upstream"
            require(git(built, "rev-parse", "HEAD").decode().strip() == MAIN, "Installed main moved")
            os.environ["PYTHONPATH"] = os.pathsep.join([str(plugin), str(built)])
            print("[control] isolated main import failed, probing installed checkout for diagnosis only")
            check_runtime(plugin, built, False)
        raise
    free, total = detect_free_npu_chips()
    require(free and total, "No free NPU")
    os.environ.setdefault("ASCEND_RT_VISIBLE_DEVICES", ",".join(map(str, free)))
    result = run_tests(
        vllm_path=str(workspace / "main"),
        vllm_commit=MAIN,
        ascend_path=str(plugin),
        ascend_commit=BASE,
        step_id="final-quality-gate-release-smoke" if release else "gate-e2e",
        test_cases=cases,
        test_timeouts=None if release else flow._resolve_test_timeouts(),
        log_dir=str(workspace / "quality_gate"),
        skip_setup=True,
        use_vllm_source=not release,
    )
    suites = result.get("suite_results", {})
    failed = [name for name in cases if suites.get(name, {}).get("ci_result") not in ("passed", "precision_pass")]
    print(f"[control] {lane} expected={len(cases)} reported={len(suites)} failed or missing={len(failed)}")
    require(
        result.get("can_commit") and set(suites) == set(cases) and not result.get("device_skipped") and not failed,
        f"{lane} failed or missing suites: {failed}",
    )


def main(stage):
    workspace = Path(os.environ["MAIN2MAIN_WORKSPACE"]).resolve()
    source = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    require(
        os.environ["PLUGIN_SHA"] == BASE and os.environ["MAIN_PIN"] == MAIN and os.environ["TARGET_SHA"] == TARGET,
        "Control pins do not match",
    )
    require(
        os.environ["PUSH_TO_GITHUB"] == "false" and os.environ["MAIN2MAIN_PR_WATCH"] == "0",
        "Control requires publishing and monitoring disabled",
    )
    if stage == "prepare":
        prepare(workspace, source)
    verify(workspace)
    os.environ.pop("VLLM_VERSION", None)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTHONPATH"] = os.pathsep.join(
        [str(workspace / "plugin"), str(workspace / "main"), os.getenv("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    try:
        if stage == "static":
            static(workspace)
        elif stage in ("main", "release"):
            hardware(workspace, stage)
        else:
            require(stage == "prepare", "Unknown control stage")
    finally:
        verify(workspace)
    print(f"[control] {stage} passed, source verified")


if __name__ == "__main__":
    main(sys.argv[1])
