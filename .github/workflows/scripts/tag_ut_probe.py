# SPDX-License-Identifier: Apache-2.0
"""CPU-only diagnostic control for PR 26556. No adaptation, retries or publication."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import regex as re
from main2main_flow.scripts.utils import ut_check
from tag_diagnostics import redact

STORE = "tests/ut/distributed/ascend_store"
PROXY = "tests/ut/examples/disaggregated_prefill_v1"
# The full suite imports the connector test first. It installs the test backend
# registry before pool_worker binds it. Keep this order for the comparison.
CONNECTOR = f"{STORE}/test_ascend_store_connector.py"
BULK = "test_bulk_memcache_keeps_mtp_prefix_in_hbm"
SPEC = "tests/ut/worker/v2/test_speculator.py::test_mtp_load_records_expert_layouts"
FILES = (
    CONNECTOR,
    f"{STORE}/test_bounded_prefix.py",
    f"{STORE}/test_request_lifecycle.py",
    f"{PROXY}/test_decoder_append_prefill_proxy.py",
    f"{PROXY}/test_load_balance_proxy_layerwise_server.py",
    f"{PROXY}/test_load_balance_proxy_server.py",
)


def stage(message):
    with Path(os.environ["PROBE_LOG"]).open("a") as stream:
        print(f"{time.time():.3f} {message}", file=stream)


def pytest_load_initial_conftests():
    stage("loading conftests")


def pytest_sessionstart():
    stage("session start")


def pytest_collection_finish(session):
    stage(f"collected {len(session.items)}")


def pytest_keyboard_interrupt(excinfo):
    stage(f"interrupted {redact(excinfo.value)}")


def pytest_runtest_call(item):
    # Observe the path *after* the fixture sets it. Never change test state.
    if "test_mtp_load_records_expert_layouts" in item.name:
        stage(item.name)
    if item.path.name not in {Path(path).name for path in FILES}:
        return
    if "devices_and_store" in item.funcargs:
        import vllm.envs as envs

        detail = f"fixture={item.funcargs['devices_and_store']} resolved={envs.VLLM_RPC_BASE_PATH}"
        if BULK in item.name:
            same = item.module.backend_map is item.module.pool_worker.backend_map
            detail += f" {item.name} same_registry={same}"
    elif hasattr(item.module, "PROXY_PORT"):
        detail = f"port={item.module.PROXY_PORT}"
    else:
        return
    stage(f"{item.path.name} {detail}")


def run(root, fake, mode, lane):
    label = f"{mode}-{lane}"
    out = root / "probe-results"
    tree = root / ("target" if lane == "release" else "upstream")
    plugin = root / "plugin"
    path = tree
    if mode in ("package", "subset"):
        # Expose vllm itself without also exposing the unrelated examples package.
        path = root / label
        path.mkdir()
        (path / "vllm").symlink_to(tree / "vllm", target_is_directory=True)
    env = ut_check._build_ut_env(plugin, path, fake, release_upgrade=True)
    if lane == "release":
        env["VLLM_VERSION"] = "0.36.0"
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[key] = "1"
    basetemp = root / f"pytest-{label}"
    report = out / f"{label}.json"
    trace = out / f"{label}-paths.txt"
    env["MAIN2MAIN_UT_LANE_REPORT"] = str(report)
    env["PROBE_LOG"] = str(trace)
    env["PYTHONPATH"] += os.pathsep + str(Path(__file__).resolve().parent)
    if mode in ("child", "package", "subset"):
        env.pop("PYTHONSAFEPATH", None)
    # -P preserves the same path for the pytest parent even when children use Python defaults.
    targets = [*FILES, SPEC]
    if mode == "subset":
        # Reproduce the earlier reduced file list, which started at bounded_prefix.
        targets = [FILES[1], f"{FILES[2]}::{BULK}"]
    cmd = [
        sys.executable,
        "-P",
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        "--no-header",
        "--continue-on-collection-errors",
        "-p",
        "main2main_flow.scripts.utils.ut_namespace",
        "-p",
        "tag_ut_probe",
        *targets,
        "--basetemp",
        str(basetemp),
    ]
    print(f"Starting {label}", flush=True)
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(cmd, cwd=plugin, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=480)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = 124
        log.seek(0)
        lines = [redact(line.decode(errors="replace")) for line in log]
    data = json.loads(report.read_text()) if report.is_file() else {}
    counts = Counter(Path(k.split("::")[0]).name for k in data.get("errors", {}))
    summary = {k: data.get(k) for k in ("passed", "failed", "skipped", "error", "vllm_file", "version", "override")}
    summary.update(code=code, files=dict(counts), missing=len(data.get("not_run", [])))
    message = f"{label} {json.dumps(summary)}"
    print(message, flush=True)
    # Only publish filtered diagnostics, never the environment or raw process transcript.
    errors = re.compile(
        r"^([EF] |ERROR |FAILED |tests/ut/|.*(?:ImportError|ModuleNotFoundError|No module named|"
        r"Could not import module|Address already in use|error during collection|passed,|passed in))"
    )
    relevant = [line for line in lines if errors.match(line)]
    if not data or not data.get("passed"):
        relevant.extend(lines[:25] + lines[-100:])
        print(f"{label}: no complete report. {len(lines)} lines. Last diagnostics:", flush=True)
        for line in lines[-18:]:
            print(f"[probe] {line}", flush=True)
    for path in basetemp.rglob("*.log"):
        for line in path.read_text(errors="replace").splitlines():
            if errors.match(line):
                relevant.append(f"{path.name} {redact(line)}")
    (out / f"{label}.txt").write_text("\n".join([message, *relevant]) + "\n")
    return (code, data)


def full():
    """Exercise the actual Tag gate, with no smoke, AI or baseline publication."""
    import hashlib

    root = Path.cwd()
    work = Path(os.environ["MAIN2MAIN_WORKSPACE"])
    out = root / "probe-results"
    out.mkdir(exist_ok=True)
    plugin = root / "plugin"
    targets = ut_check._collect_cpu_ut_files(plugin)
    # Both CPU jobs in upstream run 52098613535 selected this exact file set.
    digest = hashlib.sha256("\n".join(sorted(targets)).encode()).hexdigest()
    if len(targets) != 931 or digest != "a928e8d84693bf1f591178101e1a4f0632910162eb26b83ffc0cc5c47f3ebb2f":
        raise RuntimeError(f"Unexpected CPU selection {len(targets)} {digest}")
    result = ut_check.check_ut(
        repo=plugin,
        vllm_path=root / "upstream",
        vllm_release_path=root / "target",
        release_tag="0.36.0",
        verified_commit="770a0d5eab903ce8c34f7fd24334cb190dabae94",
        log_path=work / "ut_gate.log",
        release_upgrade=True,
    )
    (work / "quality_gate.json").write_text(json.dumps(result), encoding="utf8")
    lanes = result.get("lanes", [])
    fields = (
        "lane",
        "version",
        "override",
        "vllm_file",
        "plugin_file",
        "workers",
        "targets",
        "collected",
        "passed",
        "skipped",
        "failed",
        "error",
        "exit",
        "elapsed_s",
    )
    summary = [{key: lane.get(key) for key in fields} for lane in lanes]
    for row in summary:
        print(f"[control] {json.dumps(row)}", flush=True)
    (out / "full.txt").write_text(json.dumps(summary, indent=2), encoding="utf8")
    if (
        result.get("reduced")
        or result.get("lanes_parallel") is not False
        or result.get("harness_error")
        or result.get("violations")
        or [lane["lane"] for lane in lanes] != ["main", "release"]
    ):
        raise RuntimeError("Incomplete or failed full dual-version CPU run")
    for lane in lanes:
        if (
            lane.get("problem")
            or lane["exit"]
            or lane["failed"]
            or lane["error"]
            or lane["not_run"]
            or lane["workers"] != 8
            or lane["targets"] != len(targets)
            or not lane["passed"]
        ):
            raise RuntimeError(f"Failed CPU lane {lane['lane']}")


def main():
    if "--full" in sys.argv:
        return full()
    root = Path.cwd()
    (root / "probe-results").mkdir()
    fake = ut_check._make_fake_npu_smi()
    if "--confirm" in sys.argv:
        comparison = [run(root, fake, "subset", "main")]
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            comparison = list(pool.map(lambda lane: run(root, fake, "shared", lane), ("main", "release")))
        if any(not data.get("passed") for _, data in comparison):
            raise RuntimeError("Cannot compare lanes without the initial pytest reports")
        comparison.extend(run(root, fake, mode, "main") for mode in ("serial", "child"))
    final = [run(root, fake, "package", lane) for lane in ("main", "release")]
    for code, data in [*comparison, *final]:
        if code not in (0, 1) or not data.get("passed") or data.get("not_run"):
            raise RuntimeError("Incomplete probe, inspect artifacts")
    for (code, data), tree in zip(final, ("upstream", "target")):
        source = Path(data["vllm_file"]).resolve()
        expected = "0.36.0" if tree == "target" else ""
        if code or data["override"] != expected or not source.is_relative_to(root / tree / "vllm"):
            raise RuntimeError(f"Isolated {tree} still failing or incorrect vLLM source")


if __name__ == "__main__":
    main()
