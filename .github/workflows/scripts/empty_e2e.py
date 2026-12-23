"""Map placeholder step outcomes into the production verdict and CLI."""

import os
import sys

import ci_gate_status as gate
import pr_triage as triage

number = 510
head = "efe5524f366ed1a33abfaf89ebdebc2f0ba53a54"
repo = os.environ["GITHUB_REPOSITORY"]
assert repo == "nv-action/vllm-benchmarks"
api = triage.GitHub(repo, os.environ["GH_TOKEN"])


def labels():
    pr = api.request("GET", f"pulls/{number}")
    assert pr["state"] == "open" and pr["base"]["ref"] == "triage-check/149b11c-one7khpu-base"
    assert pr["head"]["sha"] == head and pr["head"]["ref"] == "triage-check/149b11c-one7khpu-case"
    assert pr["user"]["login"] == "MrZ20"
    return triage.label_names(pr)


state = os.environ["E2E"]
cmd = sys.argv[1]
assert state in {"skipped", "failure", "success"}
print("E2E placeholder outcome", state, "live labels", sorted(labels()), flush=True)
if cmd == "evaluate":
    if state == "skipped":
        assert "ready-precise" not in labels() and "fast-track" in labels()
        api.request("POST", f"issues/{number}/labels", {"labels": ["ready-precise"]})
    assert "ready-precise" in labels()
    suites = {"ci-basic": gate.SuiteInput(state=os.environ["BASIC"])}
    if state != "skipped":
        suites["ci-e2e"] = gate.SuiteInput(state=state)
    data = gate.GateInput(
        labels=labels(),
        suites=suites,
        context_facts={"ci_pipeline_logic": "true"},
        codeowners_ok=False,
        codeowners_reasons=["Owner approval pending (simulated)"],
    )
    verdict = gate.build_verdict(data)
    print("suite states", verdict.suite_states, "merge gate", verdict.state, verdict.reasons)
    gate.write_triage_outputs(data, verdict)
elif cmd == "apply":
    scope, result = os.environ["SCOPE"], os.environ["RESULT"]
    print(f"observed scope={scope!r} result={result!r}")
    if state == "skipped":
        assert (scope, result) == ("", "") and "fast-track" in labels()
        print("PASS missing E2E result produces no triage output")
    else:
        assert (scope, result) == ("precise", "passed" if state == "success" else "failed")
        assert ("fast-track" in labels()) == (state == "failure")
        triage.FAST_TRACK_ALLOWLIST = frozenset({"mrz20"})
        sys.argv = [
            "pr_triage.py",
            "tests",
            "--pr",
            str(number),
            "--head-sha",
            head,
            "--result",
            result,
            "--scope",
            scope,
        ]
        triage.main()
        assert ("fast-track" in labels()) == (state == "success")
        print("PASS E2E", state, "->", sorted(labels()))
    if state == "success":
        api.request("DELETE", f"issues/{number}/labels/ready-precise")
        assert "ready-precise" not in labels()
        print("PASS test scope restored to basic")
