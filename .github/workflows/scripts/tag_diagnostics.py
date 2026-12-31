# SPDX-License-Identifier: Apache-2.0
"""Publish diagnostic records from Tag validation. Never copy raw runner files."""

import json
import os
import sys
from collections import deque
from pathlib import Path

import regex as re

# Artifacts are public. Only allow test diagnostics / structured status fields.
# The OpenCode conversation, source lines, diffs and shell environment are private.
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SECRET = re.compile(
    r"(?i)(?:authorization|bearer\s|basic\s+[A-Za-z0-9+/]{12}|cookie|passw(?:or)?d|private[ _-]?key|"
    r"api[ _-]?(?:key|token|secret)|access[ _-]?key|(?:env|secret|credential|token)['\"]?\s*[\[\]:=]|"
    r"gh[pousr]_|github_pat_|sk-[\w-]{12,}|-----BEGIN|(?:key|signature)=|x-amz-|"
    r"\b[A-Z][A-Z0-9_]*(?:_KEY|_TOKEN|_SECRET|_PASSWORD)\b)"
)
_FAILURE = re.compile(
    r"^(?:E\s+|[=>_ ]*(?:FAIL(?:ED|URES?)?|ERROR|Error|error:|WARNING|FATAL|fatal:|Traceback|"
    r"Caused by|During handling|The above exception|ImportError|ExceptionGroup|Timeout|"
    r"no tests ran|collected \d+|pytest:|INTERNALERROR|OSError|Killed|Segmentation fault)|"
    r'File "[^"]+", line \d+|[\w./-]+\.(?:py|pyi|cpp|h|sh):\d+[: ]|'
    r"[\w.]+(?:Error|Exception|Warning|Exit|Interrupt|Timeout)(?:\b|:)|"
    r"\[(?:main|release|\d+\.\d+\.\d+)[^]]*\]|=+ .*?(?:failed|errors?|passed)\b|"
    r"\[rank\d+\]:|_+ (?:test_|ERROR)|\S+\.py:\d+:|pytest .*exit|===.*batch)"
)
_STATUS = re.compile(
    r"^(?:\[control\]|\[(?:final_quality_gate|gate_e2e|pre_ci|release|gate-fix|gate-shape|ai_analysis)\]"
    r".{0,110}(?:failed|error|passed|round|attempt|skipped|unavailable|aborted|REVERTED|probe|exit=|zero-progress))",
    re.I,
)
_FIELDS = (
    "status",
    "name",
    "classification",
    "causes",
    "lane",
    "workers",
    "collected",
    "targets",
    "lanes_parallel",
    "not_run",
    "version",
    "override",
    "source_tag",
    "exit",
    "passed",
    "failed",
    "error",
    "skipped",
    "harness_error",
    "failed_checks",
    "failed_nodes",
    "failed_ut_nodes",
    "blocking_nodes",
    "problem",
    "detail",
    "violations",
    "failures",
    "errors",
    "import_error",
    "ci_result",
    "run_suite_exit_code",
    "device_skipped",
    "all_passed",
    "reduced",
    "vllm_file",
    "plugin_file",
    "timed_out",
    "elapsed_s",
    "missing_cases",
    "hardware",
    "e2e",
    "smoke",
    "kind",
    "failure",
    "precheck_errors",
    "serial_confirmation",
    "checks",
    "lanes",
    "rounds",
    "main_probe",
    "release_probe",
    "repair_nodes",
)


def redact(value):
    text = _ANSI.sub("", str(value)).strip()
    if _SECRET.search(text):
        location = re.match(r"^(?:tests|vllm_ascend|examples)/[\w./-]+\.pyi?:\d+:", text)
        prefix = location[0] + " " if location and not _SECRET.search(location[0]) else ""
        return prefix + "[redacted sensitive diagnostic line]"
    text = re.sub(r"(?i)\b(?:https?|ssh|git|s3)://[^\s'\"<>]+", "[url]", text)
    # Keep file paths and test IDs readable. A path is not one opaque token.
    text = re.sub(r"\b[\w+=-]{64,}\b", "[long value]", text)
    return re.sub(r"[\x00-\x1f\x7f]", " ", text)[:2000]


def structured(obj):
    if isinstance(obj, dict):
        result = {k: structured(obj[k]) for k in _FIELDS if k in obj and k not in ("errors", "failures")}
        for field in ("errors", "failures", "suite_results"):
            if isinstance(obj.get(field), dict):
                result[field] = {redact(k): structured(v) for k, v in obj[field].items() if k.startswith("tests/")}
        return result
    if isinstance(obj, list):
        return [structured(v) for v in obj]
    if isinstance(obj, str):
        return "\n".join(redact(line) for line in obj.splitlines()[:100])
    return obj


_WORKER_ERROR = re.compile(
    r"\b(?:Free memory on device|NPU out of memory|EADDRINUSE|HCCL_E_\w+|"
    r"(?:Runtime|Value|OutOfMemory|DistNetwork|Connection|Timeout|OS)Error:|"
    r"Worker failed to start|Device is busy|ERR[0-9]{5})",
    re.I,
)


def excerpts(path, private=False):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            text = _ANSI.sub("", line[:8192]).strip()
            text = re.sub(r"^\[\d\d:\d\d:\d\d(?:\.\d+)?\]\s*", "", text)
            if not text or text.startswith(("+", "-", ">", "{", "diff ")):
                continue
            if _STATUS.search(text) or (not private and (_FAILURE.search(text) or _WORKER_ERROR.search(text))):
                yield f"{number}: {redact(text)}"


def progress(path):
    # Keep failures plus the last started/finished tests even on SIGTERM.
    recent = deque(maxlen=12)
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.startswith("[pytest] "):
                continue
            if any(marker in line for marker in (" failed ", " collected=", " requested ", " available ")):
                yield redact(line)
            else:
                recent.append(redact(line))
    yield from recent


def sources(root):
    folder = root / "progress"
    if folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.glob("*.log")):
            if (
                path.is_file()
                and not path.is_symlink()
                and re.fullmatch(r"(ut|pytest)-(main|release)-\d+-\d+\.log", path.name)
            ):
                yield path
    for name in (
        "kickoff.log",
        "flow-exception.log",
        "patch-check.log",
        "control-prepare.log",
        "control-static.log",
        "control-main.log",
        "control-release.log",
    ):
        item = root / name
        if item.is_file() and not item.is_symlink():
            yield item
    workspace = root / "workspace"
    if workspace.is_symlink():
        return
    # Do not traverse source checkouts or agent directories, even on a failed step.
    for base, dirs, files in os.walk(workspace, followlinks=False):
        folder = Path(base)
        dirs[:] = [
            d
            for d in dirs
            if d in {"steps", "quality_gate", "gate-e2e", "gate-e2e-statics", "tests"}
            or folder.name == "steps"
            or d.startswith("final-quality-gate-")
        ]
        for name in sorted(files):
            item = folder / name
            if item.is_symlink() or not item.is_file():
                continue
            if (
                name
                in {
                    "quality_gate.json",
                    "pre_ci_check.json",
                    "gate_status.json",
                    "final_status.json",
                    "release_validation.json",
                    "gate_e2e_result.json",
                    "gate_e2e_crash.md",
                    "release_baseline.log",
                }
                or re.fullmatch(r"\.?ut_(?:full|gate|gate_reduced|gate_serial_confirm)\.log(?:\.[\w.-]+)?", name)
                or (folder.name == "tests" and re.fullmatch(r"round-\d+-(?:result\.json|.+\.log)", name))
            ):
                yield item


def collect(root, destination):
    destination.mkdir(parents=True, exist_ok=True)
    manifest = []
    failures = []
    for index, src in enumerate(sources(root)):
        try:
            if src.suffix == ".json":
                data = structured(json.loads(src.read_text(encoding="utf-8")))
                body = json.dumps(data, indent=2, ensure_ascii=False)
            else:
                # Keep the beginning and end when many identical tracebacks accumulate.
                first, last = [], deque(maxlen=3001)
                records = (
                    progress(src)
                    if src.parent == root / "progress"
                    else excerpts(src, private=src.name == "kickoff.log")
                )
                for line in records:
                    if len(first) < 3000:
                        first.append(line)
                    else:
                        last.append(line)
                lines = first + (["[middle omitted]"] if len(last) > 3000 else []) + list(last)[-3000:]
                body = "\n".join(lines)
            if not body:
                continue
            label = redact(src.relative_to(root))
            name = f"{index:04}-{src.suffix[1:]}.txt"
            (destination / name).write_text(body + "\n", encoding="utf-8")
            manifest.append(f"{name}  {label}")
            if src.suffix == ".json":
                print(
                    f"Report {label}: {data.get('failed_checks', data.get('status', 'collected'))}".replace(
                        "##[", "# ["
                    )
                )
            elif src.name != "kickoff.log" and (src.parent != root / "progress" or " exit=0 " not in body):
                print(f"Diagnostics for {label}")
                for line in lines[-12:]:
                    print(line[:500].replace("##[", "# [").replace("::", ": :"))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            failures.append(f"Unreadable {redact(src.relative_to(root))}: {type(exc).__name__}")
    (destination / "index.txt").write_text("\n".join(manifest + failures) + "\n", encoding="utf-8")
    if failures:
        raise RuntimeError(f"{len(failures)} unreadable diagnostic file(s). See index.txt")


if __name__ == "__main__":
    collect(Path(sys.argv[1]), Path(sys.argv[2]))
