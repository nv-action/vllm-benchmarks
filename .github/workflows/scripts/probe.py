"""Isolated integration checks. Only the PR on our two temporary branches is in scope."""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import ci_gate_status as gate
import pr_labeler as labels

repo = os.environ["GITHUB_REPOSITORY"]
assert repo == "nv-action/vllm-benchmarks"
base = "triage-check/12a4276-04srqn4y-base"
case = "triage-check/12a4276-04srqn4y-case"
token = os.environ["GH_TOKEN"]
api = labels.GitHub(repo, token)
event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
on_push = os.environ["GITHUB_EVENT_NAME"] == "push"
target = json.loads(Path("probe.json").read_text()) if on_push else event["pull_request"]
number = int(target["number"])
head = target["head"]["sha"]
phase = target["phase"] if on_push else event["action"]
fast, first, conflict = labels.FAST_TRACK_LABEL, labels.FIRST_TIME_LABEL, labels.CONFLICT_LABEL
managed = {fast, first, conflict, "ready-precise", "main2main"}


def live():
    pr = api.read("GET", f"pulls/{number}")
    assert pr["state"] == "open" and pr["user"]["login"] == "MrZ20"
    assert pr["base"]["ref"] == base and pr["head"]["ref"] == case
    assert pr["head"]["repo"]["full_name"] == repo and pr["head"]["sha"] == head
    return pr


def check(note, *expected):
    for _ in range(6):
        actual = labels.label_names(live()) & managed
        if actual == set(expected):
            print(f"PASS #{number} {note} -> {sorted(actual)}", flush=True)
            return
        time.sleep(1)
    raise AssertionError(f"{note} expected {expected} got {actual}")


def payload(data):
    dest = Path(os.environ["RUNNER_TEMP"]) / "fixture.json"
    dest.write_text(json.dumps(data))
    os.environ["GITHUB_EVENT_PATH"] = str(dest)


def cli(*args):
    sys.argv = ["pr_labeler.py", *args]
    labels.main()


def update(result="passed", scope="basic", sha=head):
    cli("update-fast-track", "--pr", str(number), "--head-sha", sha, "--result", result, "--scope", scope)


def allow():
    labels.FAST_TRACK_ALLOWLIST = frozenset({"mrz20"})


def scope_label(name, add):
    live()
    if add:
        api.request("POST", f"issues/{number}/labels", {"labels": [name]})
    else:
        api.request("DELETE", f"issues/{number}/labels/{name}")


def evaluate(scope, outcome):
    url = f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    assert os.environ["BASIC"] == "success"
    suites = {"ci-basic": gate.SuiteInput(state=os.environ["BASIC"], target_url=url)}
    if scope == "precise" and outcome == "skipped":
        scope_label("ready-precise", True)
        check("scope expanded before E2E", fast, "ready-precise")
    if scope == "main2main" and outcome == "failure":
        scope_label("main2main", True)
        check("main2main supersedes precise", fast, "ready-precise", "main2main")
    if scope != "basic" and outcome != "skipped":
        key = "ci-e2e" if scope == "precise" else "ci-e2e-main2main"
        suites[key] = gate.SuiteInput(state=outcome, target_url=url)
        payload({"client_payload": {"target_url": url}})
    else:
        payload({"workflow_run": {"html_url": url}})
    # Keep current_pull, build_verdict, result publication guard and output writes real.
    gate.get_commit_statuses = Mock(return_value=(suites, True))
    gate.find_suite_runs = Mock(return_value={})
    gate.attach_suite_results = Mock()
    gate.read_pr_path_facts = Mock(return_value={"ci_pipeline_logic": "false"})
    gate.read_nightly_label = Mock(return_value=(False, False))
    gate.verify_waiver = Mock(return_value=(False, ""))
    gate.run_codeowners_checks = Mock(return_value=(False, ["Simulated owner approval pending"], []))
    gate.read_codeowner_notices = Mock(return_value=([], []))
    gate.post_or_update_report = Mock(return_value="")
    gate.write_status = Mock()
    rc = gate.gather_and_evaluate(repo, number, head, url, token)
    assert rc == 1 and gate.write_status.called
    print(f"PASS simulated {scope}={outcome}, expected red merge gate due to pending approval")
    # The gate returns nonzero. The next step still reads GITHUB_OUTPUT.
    sys.exit(rc)


def verify(scope, outcome):
    result = os.environ["RESULT"]
    actual_scope = os.environ["SCOPE"]
    assert os.environ["GATE"] == "failure"
    print(f"Observed scope={actual_scope!r}, result={result!r}, label step={os.environ['APPLY']}")
    if outcome == "skipped":
        assert not result and not actual_scope and os.environ["APPLY"] == "skipped"
        check("missing E2E result is inert", fast, "ready-precise")
        return
    assert (actual_scope, result) == (scope, "passed" if outcome == "success" else "failed")
    assert os.environ["APPLY"] == "success"
    expected = [] if scope == "basic" else ["ready-precise"]
    if scope == "main2main":
        expected.append("main2main")
    if result == "passed":
        expected.append(fast)
    check(f"{scope} {outcome}", *expected)
    if scope == "main2main" and result == "passed":
        scope_label("main2main", False)
        scope_label("ready-precise", False)
        check("scope restored", fast)


def review_followup():
    # The commit date and PR come from GitHub. Simulate only the missing external reviewer.
    original = labels.GitHub.query
    def query(client, document, **variables):
        assert document == labels.REVIEW_FOLLOWUP
        data = original(client, document, **variables)
        actual = data["repository"]
        when = datetime.fromisoformat(actual["head"]["committedDate"].replace("Z","+00:00"))
        reviews = actual["pullRequest"]["reviews"]["nodes"]
        assert not reviews
        for delta, kind in [(-60, "User"), (60, "Bot")]:
            reviews.append({"author": {"id": 999, "login": "simulated", "type": kind},
                            "submittedAt": (when + timedelta(seconds=delta)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        return data
    labels.GitHub.query = query
    update()


def probe():
    pr = live()
    print(f"#{number}, phase={phase}, head={head}, author={pr['author_association']}", flush=True)
    if phase == "opened":
        cli("label-first-timer")
        check("returning contributor")
        assert api.merged_count("mrz20") < 5
        assert not labels.has_review_followup(api, pr)
        update()
        check("below merge threshold and no human review")
        return
    if phase == "synchronize":
        assert fast in labels.label_names(target)
        os.environ["GITHUB_EVENT_NAME"] = "pull_request_target"
        cli("sync")
        if target["head"]["ref"] == case and event["before"] == json.loads(Path("probe.json").read_text()).get("previous"):
            check("resolved conflict and retained manually added fast-track", fast)
            update("failed")
            check("manual fast-track survives failed tests", fast)
            payload({"action": "opened", "pull_request": {**live(), "author_association": "FIRST_TIMER"}})
            cli("label-first-timer")
            check("manually removed first-time label stays absent", fast)
        else:
            check("new head clears fast-track")
            allow()
            update(sha=event["before"])
            update(scope="precise")
            check("previous head and wrong scope cannot re-add fast-track")
            labels.FAST_TRACK_ALLOWLIST = frozenset()
            review_followup()
            check("follow-up commit after simulated human review, newer bot ignored", fast)
        return
    if phase == "conflict":
        assert os.environ["GITHUB_REF_NAME"] == base
        assert [p["number"] for p in api.read("GET", f"pulls?state=open&base={base}")] == [number]
        for _ in range(12):
            if live()["mergeable"] is False:
                break
            time.sleep(2)
        assert live()["mergeable"] is False
        check("real conflict without a PR head change", fast)
        cli("sync")
        check("conflict added and fast-track removed", conflict)
        comments = api.read("GET", f"issues/{number}/comments")
        assert sum(c["body"] == labels.CONFLICT_REMINDER for c in comments) == 1
        print("PASS one conflict reminder")
        allow()
        update()
        check("green cannot override a conflict", conflict)
        payload({"action": "opened", "pull_request": {**live(), "author_association": "FIRST_TIME_CONTRIBUTOR"}})
        cli("label-first-timer")
        check("simulated first contribution", conflict, first)
        return
    if phase == "manual":
        assert os.environ["GITHUB_REF_NAME"] == base
        check("human control before rerun")
        allow()
        update()
        check("human removal survives a new pass")
        return
    raise AssertionError(phase)


cmd, *args = sys.argv[1:]
live()
if cmd == "probe":
    probe()
elif cmd == "evaluate":
    evaluate(*args)
elif cmd == "apply":
    allow()
    update(os.environ["RESULT"], os.environ["SCOPE"])
elif cmd == "verify":
    verify(*args)
else:
    raise AssertionError(cmd)
