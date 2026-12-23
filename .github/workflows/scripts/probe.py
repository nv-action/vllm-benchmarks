"""Isolated label smoke probe. No CI dispatches, no commit status writes."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pr_triage as triage

repo = os.environ["GITHUB_REPOSITORY"]
assert repo == "nv-action/vllm-benchmarks"
api = triage.GitHub(repo, os.environ["GH_TOKEN"])
event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
is_pr = os.environ["GITHUB_EVENT_NAME"] == "pull_request"
target = event["pull_request"] if is_pr else json.loads(Path("probe.json").read_text())
number = int(target["number"])
head = target["head"]["sha"]
phase = event["action"] if is_pr else target["phase"]
scripts = Path(__file__).parent
fast, first = triage.FAST, triage.FIRST


def live():
    pr = api.request("GET", f"pulls/{number}")
    assert pr["state"] == "open"
    assert pr["base"]["ref"] == "triage-check/149b11c-one7khpu-base"
    assert pr["head"]["ref"] == "triage-check/149b11c-one7khpu-case" and pr["head"]["repo"]["full_name"] == repo
    assert pr["head"]["sha"] == head and pr["user"]["login"] == "MrZ20"
    return pr


def check(note, present=(), absent=()):
    for _ in range(6):
        labels = triage.label_names(live())
        if set(present) <= labels and not set(absent) & labels:
            print(f"PASS {note} on #{number}: {sorted(labels)}", flush=True)
            return
        time.sleep(1)
    raise AssertionError(f"{note}: {labels}")


def verdict(result, sha=head, scope="basic"):
    print(f"Simulating {result} on {sha[:9]} with scope {scope}", flush=True)
    triage.on_tests(api, number, sha, result, scope)


def run(script, *args, **env):
    subprocess.run([sys.executable, str(scripts / script), *args], check=True, env={**os.environ, **env})


def probe():
    pr = live()
    print(f"PR #{number} {phase} {head} association={pr['author_association']}", flush=True)
    if is_pr:
        if phase == "synchronize":
            assert fast in triage.label_names(target)
            check("new commit still carries previous label", [fast])
        run("pr_triage.py", "pr")
        check("real " + phase, absent=[first, fast])
        if phase == "opened":
            print("Actual merged PRs:", api.merged_count(pr["user"]["login"].lower()), flush=True)
        print("Enable the test author's allowlist entry in this process only", flush=True)
        triage.FAST_TRACK_ALLOWLIST = frozenset({pr["user"]["login"].lower()})
        verdict("passed")
        check("green adds fast-track", [fast], [first])
        if phase == "opened":
            verdict("passed")
            verdict("failed", sha=pr["base"]["sha"])
            verdict("failed", scope="precise")
            check("duplicate pass and stale failures preserve fast-track", [fast])
            verdict("failed")
            check("same-head failure removes fast-track", absent=[fast])
            verdict("passed")
            check("green restores fast-track", [fast])
        return

    assert phase in ("conflict", "override")
    if len(sys.argv) == 1:
        check("candidate on unchanged PR head", [fast])
        for _ in range(10):
            if live()["mergeable"] is False:
                break
            time.sleep(2)
        else:
            raise AssertionError("Expected a real base-only merge conflict")
        print("PASS real conflict, using single-PR scan to isolate this test", flush=True)
        run(
            "merge_conflict_label.py",
            GITHUB_EVENT_NAME="pull_request_target",
            GITHUB_EVENT_PATH=str(Path("probe.json").resolve()),
        )
        candidates = Path(os.environ["RUNNER_TEMP"]) / "fast-track-conflicts.txt"
        assert candidates.read_text() == f"{number}\n"
        check("conflict labeled and single candidate exported", [fast, "merge-conflicts"])
    elif phase == "conflict":
        check("conflict removes fast-track", ["merge-conflicts"], [fast])
        print("Simulate FIRST_TIME_CONTRIBUTOR on an opened payload for this same real PR", flush=True)
        pr = live()
        pr["author_association"] = "FIRST_TIME_CONTRIBUTOR"
        triage.on_pr(api, {"action": "opened", "pull_request": pr})
        check("first-time-contributor created and applied", [first], [fast])
    else:
        check("manual fast-track preserved on conflict", [fast, "merge-conflicts"])
        verdict("failed")
        triage.on_pr(api, {"action": "synchronize", "pull_request": live()})
        check("manual fast-track preserved on failure and sync", [fast])
        pr = live()
        pr["author_association"] = "FIRST_TIMER"
        triage.on_pr(api, {"action": "opened", "pull_request": pr})
        check("manually removed first-time-contributor stays absent", [fast], [first])


probe()
