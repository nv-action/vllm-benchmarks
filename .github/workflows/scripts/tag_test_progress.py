# SPDX-License-Identifier: Apache-2.0
"""Record progress before pytest can be terminated. No changes to test outcomes."""

import os
import time
from contextlib import suppress
from pathlib import Path

import pytest


class Progress:
    def __init__(self, stream, args):
        self.stream = stream
        self.started = time.monotonic()
        self.finished = 0
        self.errors = 0
        self.requested = [a for a in args if ".py::" in a]
        self.functions = {a.split("[", 1)[0].split("::")[-1] for a in self.requested if "[" in a}
        self.variants = []

    def record(self, event, node="", message=""):
        line = f"[pytest] +{time.monotonic() - self.started:.1f}s {event} {node} {message}".strip()
        # A diagnostic write must not change the test outcome.
        with suppress(OSError):
            self.stream.write(line.replace("\r", " ").replace("\n", " ")[:2200] + "\n")

    def pytest_collection_finish(self, session):
        self.record(f"collected={len(session.items)}")

    def pytest_collectreport(self, report):
        if report.failed:
            self.failure("collection", report)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_make_collect_report(self):
        # A failed selector match can omit the normal pytest_collectreport hook.
        outcome = yield
        if not self.functions or outcome.excinfo is not None:
            return
        report = outcome.get_result()
        if report is not None and report.passed:
            for item in report.result or ():
                if len(self.variants) >= 20:
                    break
                if getattr(item, "originalname", None) in self.functions:
                    self.variants.append(item.nodeid)

    def pytest_runtest_logstart(self, nodeid):
        self.record("starting", nodeid)

    def pytest_runtest_logreport(self, report):
        if os.getenv("CONTROL_POOL") == "a2" and (report.when == "call" or report.skipped):
            self.record("a2-result", report.outcome, report.nodeid)
        if report.failed:
            self.failure(report.when, report)

    def failure(self, phase, report):
        self.errors += 1
        crash = getattr(report.longrepr, "reprcrash", None)
        self.record(f"failed {phase}", report.nodeid, getattr(crash, "message", ""))

    def pytest_runtest_logfinish(self, nodeid):
        self.finished += 1
        self.record(f"finished={self.finished}", nodeid)

    def pytest_sessionfinish(self, exitstatus):
        # A stale parametrized selector can give exit 4 without a test report.
        if exitstatus in (4, 5) and self.finished == 0:
            for node in self.requested[:20]:
                self.record("requested", node)
            for node in self.variants:
                self.record("available", node)
        self.record(f"exit={exitstatus} completed={self.finished} failed_reports={self.errors}")
        with suppress(OSError):
            self.stream.close()


def pytest_configure(config):
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    lane = os.environ.get("MAIN2MAIN_UT_LANE") or ("release" if os.environ.get("VLLM_VERSION") else "main")
    kind = "ut" if os.environ.get("MAIN2MAIN_UT_LANE_REPORT") else "pytest"
    path = Path(__file__).resolve().parent.parent / "progress" / f"{kind}-{lane}-{os.getpid()}-{time.time_ns()}.log"
    try:
        stream = path.open("x", encoding="utf-8", buffering=1, errors="replace")
    except OSError:
        return
    config.pluginmanager.register(Progress(stream, config.args))
