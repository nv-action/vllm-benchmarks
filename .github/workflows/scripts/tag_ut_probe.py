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
FILES = (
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
    if item.path.name not in {Path(path).name for path in FILES}:
        return
    if "devices_and_store" in item.funcargs:
        import vllm.envs as envs

        detail = f"fixture={item.funcargs['devices_and_store']} resolved={envs.VLLM_RPC_BASE_PATH}"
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
    if mode == "package":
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
    if mode in ("child", "package"):
        env.pop("PYTHONSAFEPATH", None)
    # -P preserves the same path for the pytest parent even when children use Python defaults.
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
        *FILES,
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


def main():
    root = Path.cwd()
    (root / "probe-results").mkdir()
    fake = ut_check._make_fake_npu_smi()
    with ThreadPoolExecutor(max_workers=2) as pool:
        shared = list(pool.map(lambda lane: run(root, fake, "shared", lane), ("main", "release")))
    if any(not data.get("passed") for _, data in shared):
        raise RuntimeError("Cannot compare lanes without the initial pytest reports")
    serial = run(root, fake, "serial", "main")
    child = run(root, fake, "child", "main")
    final = [run(root, fake, "package", lane) for lane in ("main", "release")]
    for code, data in [*shared, serial, child, *final]:
        if code not in (0, 1) or not data.get("passed") or data.get("not_run"):
            raise RuntimeError("Incomplete probe, inspect artifacts")
    for (code, data), tree in zip(final, ("upstream", "target")):
        source = Path(data["vllm_file"]).resolve()
        if code or not source.is_relative_to(root / tree / "vllm"):
            raise RuntimeError(f"Isolated {tree} still failing or incorrect vLLM source")


if __name__ == "__main__":
    main()
