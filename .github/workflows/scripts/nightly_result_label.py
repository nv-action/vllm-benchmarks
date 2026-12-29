#!/usr/bin/env python3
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
"""Maintain the ``nightly-failure`` and ``recipe-failure`` merge-gating labels
from nightly and Recipe-Smoke results.

Run by the ``Nightly Result Label`` bot (``bot_nightly_result_label.yaml``, a
``workflow_run`` trigger on the five PR-dispatchable nightly workflows and the
``Recipe-Smoke`` workflow, which always executes in the base-repository
context with a writable token). A PR-triggered ``/nightly`` or ``/ci recipe``
run is a pre-merge validation: once one has been requested on a PR, a
non-presmoke run that did not pass blocks merging until a later one passes.
The two families are independent and use separate labels: Nightly-* runs only
touch ``nightly-failure``, Recipe-Smoke runs only touch ``recipe-failure``;
``ci-gate`` blocks while either label is present.

Recipe results are bound to the trusted request state comment written by
``pr_recipe_command.yml`` / ``recipe_smoke.py``: the repository, PR, request id,
head SHA, preview commit/digest and selected Recipe scope must match the
current PR head. Stale, superseded, cancelled or missing-evidence Recipe runs
carry no clear verdict; scoped failures stay sticky until the same scope
succeeds on the current head.

The label is read live by the ``ci-gate`` job in ``pr_test.yaml`` (the event
payload's label snapshot is stale after an in-place job re-run), so this
script owns the label lifecycle and re-runs that gate job to project the
label onto the required check:

- aggregate the newest non-presmoke run per watched workflow for the PR;
- block when any newest run concluded ``failure``, ``cancelled``,
  ``timed_out`` or ``startup_failure``;
- clear only when every workflow that ran for this PR has a newest ``success``
  and nothing is still in flight;
- keep the current state in every other case (no run yet, a non-success
  conclusion such as ``skipped``, or an in-flight run).

Every decisive verdict (``block`` or ``clear``) re-runs the gate job, not only
label changes: writing the label and re-running the job are separate API
calls, so a nudge lost to a transient API error, a cancelled bot run or a
concurrent re-run would otherwise leave a green gate under a blocking label
(or a red gate without one) with no later event willing to fix it - the label
matching the verdict says nothing about the check. Only the ``ci-gate`` job is
ever re-run: re-running failed jobs or the whole run would put the NPU suites
back on the queue. The ``ci-gate`` failure comment on the PR is produced by
the existing gate comment bot from the job's own failure reason; this script
never posts comments itself. A closed or merged PR is skipped entirely: there
is no merge gate left to protect.

Two cancellation cases need special care. A run superseded by a *newer run of
the same workflow and PR* is never the newest and therefore ignored: this is
the normal ``/nightly`` retry path, and presmoke runs also use a distinct
concurrency group so they cannot cancel a normal run. A run cancelled by the
scheduled drain (``drain_pr_runs=true``) *is* the newest PR run and would
otherwise block every PR that happened to be running at drain time; such a
cancellation carries no verdict, so it keeps the previous state instead of
blocking. The drain is identified from the ``Cancel PR nightly runs`` step of
the scheduled run's ``setup-vars`` job, never from the run's start time: that
step runs after ``parse-trigger`` (an NPU job that can queue for a long time),
so a PR run dispatched after the scheduled run started is drained just the
same. Daily subsets dispatch without ``drain_pr_runs`` and a manual dispatch
leaves the step skipped, so neither ever exempts a cancellation.

Environment inputs: ``GITHUB_REPOSITORY``, ``GH_TOKEN``, ``DISPLAY_TITLE``
(the triggering run's display title, which carries the PR number and the
``[presmoke]`` marker).

"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_ROOT = "https://api.github.com"

NIGHTLY_LABEL = "nightly-failure"
RECIPE_LABEL = "recipe-failure"
LABEL = NIGHTLY_LABEL  # backwards-compatible alias
LABEL_COLOR = "d73a4a"
LABEL_DESCRIPTIONS = {
    NIGHTLY_LABEL: ("A PR-triggered /nightly run failed, was cancelled, timed out, or failed to start."),
    RECIPE_LABEL: (
        "A PR-triggered /ci recipe run failed, is pending verification, "
        "or was cancelled, timed out, or failed to start."
    ),
}
LABEL_DESCRIPTION = LABEL_DESCRIPTIONS[NIGHTLY_LABEL]  # backwards-compatible alias

FAILURE_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})
IN_FLIGHT_STATUSES = frozenset({"queued", "requested", "waiting", "in_progress", "pending"})

# Workflow file -> display name, used to key and log the aggregate. Run
# identity itself comes from the display title, not from this table.
NIGHTLY_WORKFLOWS = (
    ("schedule_nightly_test_a2.yaml", "Nightly-A2"),
    ("schedule_nightly_test_a3.yaml", "Nightly-A3"),
    ("schedule_nightly_test_a3_560t.yaml", "Nightly-A3-560T"),
    ("schedule_nightly_test_a5.yaml", "Nightly-A5"),
    ("schedule_nightly_test_310p.yaml", "Nightly-310P"),
)
RECIPE_WORKFLOW = ("recipe_smoke.yaml", "Recipe-Smoke")
WORKFLOWS = (*NIGHTLY_WORKFLOWS, RECIPE_WORKFLOW)

# Nightly display titles carry only the PR number; /ci recipe titles also carry
# the target head SHA and trusted request id so results can be bound to a
# specific trigger and commit.
PR_TITLE_RE = re.compile(r"^Nightly-[A-Za-z0-9-]+ \(PR\) (\d+)(?: \[presmoke\])?$")
RECIPE_TITLE_RE = re.compile(r"^Recipe-Smoke \(PR\) (\d+) sha=([0-9a-f]{7,40}) req=([A-Za-z0-9_.-]{1,80})$")
STATE_MARKER = "<!-- recipe-smoke-state:vllm-ascend -->"
STATE_META_PREFIX = "<!-- recipe-smoke-meta:"
STATE_META_SUFFIX = " -->"
BOT_LOGIN = "github-actions[bot]"
PRESMOKE_MARKER = "[presmoke]"
IGNORED_E2E_PREFIX = "E2E (ignored label): "
E2E_WORKFLOW_PATH = ".github/workflows/pr_test.yaml"
GATE_JOB_NAME = "ci-gate"
# The setup-vars step that force-cancels in-flight PR runs when the external
# scheduler dispatches a scheduled run (request_id empty, drain_pr_runs=true).
# A manual dispatch and a Daily subset dispatch leave this step skipped.
DRAIN_STEP_NAME = "Cancel PR nightly runs before scheduled test"

# Each API page holds 100 items. The nightly run list is paginated back only
# as far as the PR's creation (a run older than the PR cannot carry its
# number in the title). Both job-list consumers find their target on the
# first page (the E2E run's ci-gate job, and the scheduled run's drain step,
# which lives in its second job); the cap only guards a pathological run.
MAX_RUN_PAGES = 10
MAX_JOB_PAGES = 5
# The rerun POST is the one call whose failure leaves the required check
# stale, so it gets a few short retries. Nothing here ever waits for a CI
# result; the delay only smooths transient API errors.
NUDGE_ATTEMPTS = 3
NUDGE_RETRY_DELAY_SECONDS = 2


def github(path: str, token: str, method: str = "GET", payload=None):
    """Call the GitHub REST API; return ``(status, data, headers)``.

    HTTP error statuses are returned instead of raised so callers can treat
    expected ones (404 label, 409 in-flight re-run) as results.
    """
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    elif method != "GET":
        data = b""
    else:
        data = None
    request = urllib.request.Request(
        f"{API_ROOT}{path}",
        method=method,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            return response.status, (json.loads(body) if body else None), response.headers
    except urllib.error.HTTPError as error:
        body = error.read()
        try:
            parsed = json.loads(body) if body else None
        except json.JSONDecodeError:
            parsed = None
        return error.code, parsed, error.headers


def parse_pr_number(title: str) -> int | None:
    """The PR number in a nightly or Recipe-Smoke display title, else None."""
    match = PR_TITLE_RE.match(title or "")
    if match:
        return int(match.group(1))
    recipe = RECIPE_TITLE_RE.match(title or "")
    return int(recipe.group(1)) if recipe else None


def parse_recipe_run(title: str) -> dict | None:
    """Parse ``Recipe-Smoke (PR) <n> sha=<sha> req=<id>`` into its identity."""
    match = RECIPE_TITLE_RE.match(title or "")
    if not match:
        return None
    return {
        "pr_number": int(match.group(1)),
        "head_sha": match.group(2).lower(),
        "request_id": match.group(3),
    }


def select_pr_runs(runs: list, pr_number: int) -> list:
    """Runs for ``pr_number``, excluding presmoke (gating-exempt) runs."""
    selected = []
    for run in runs:
        title = run.get("display_title") or ""
        if PRESMOKE_MARKER in title:
            continue
        if parse_pr_number(title) != pr_number:
            continue
        selected.append(run)
    return selected


def latest_per_workflow(runs_by_workflow: dict) -> dict:
    """The newest run per workflow; a workflow without a run is omitted."""
    latest = {}
    for name, runs in runs_by_workflow.items():
        if not runs:
            continue
        newest = max(runs, key=lambda run: (run.get("created_at") or "", run.get("id") or 0))
        latest[name] = {**newest, "workflow": name}
    return latest


def drain_step_window(repo: str, token: str, run_id: int) -> tuple[str | None, tuple[str, str] | None]:
    """The execution window of the drain step of nightly run ``run_id``.

    Returns ``(error, window)``. ``window`` is ``(started_at,
    completed_at)`` of the ``Cancel PR nightly runs`` step - ``completed_at``
    is empty while the step is still running - or ``None`` when the run has
    no such step that executed: a manual dispatch and a Daily subset leave
    it skipped, so they never drain. ``error`` is set when the listing
    itself failed, so a transient API error is never mistaken for "this run
    did not drain" (which would turn a drain cancellation into a merge
    block).
    """
    page = 1
    while page <= MAX_JOB_PAGES:
        status, data, _ = github(
            f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={page}",
            token,
        )
        if status != 200:
            return f"listing jobs of run {run_id} (page {page}) returned HTTP {status}", None
        jobs = data.get("jobs", [])
        if not jobs:
            break
        for job in jobs:
            for step in job.get("steps") or []:
                if step.get("name") != DRAIN_STEP_NAME:
                    continue
                if not step.get("started_at"):
                    # Present but never executed: this dispatch did not opt
                    # into the drain, so it cancelled nothing.
                    return None, None
                return None, (step["started_at"], step.get("completed_at") or "")
        if len(jobs) < 100:
            break
        page += 1
    return None, None


def drain_cancelled(repo: str, token: str, runs: list, cancelled_run: dict) -> bool:
    """Whether the scheduled drain cancelled this cancelled PR run.

    The drain is not "a non-PR run was alive while this run was": the drain
    runs inside the scheduled run's ``setup-vars`` job, after
    ``parse-trigger`` (an NPU job that can queue for a long time), so a PR
    run dispatched after the scheduled run started is cancelled just the
    same, while a manual cancellation during the hours the scheduled run
    tests must not be exempted. The exemption is therefore keyed to the
    drain step itself: the cancelled run must have been alive while a step
    that actually executed was running - created before the step finished,
    finished after the step began. PR runs and Daily subsets never drain,
    so they are excluded without an API call.
    """
    created = cancelled_run.get("created_at") or ""
    finished = cancelled_run.get("updated_at") or ""
    if not created or not finished:
        return False
    for other in runs:
        if other.get("id") == cancelled_run.get("id"):
            continue
        title = other.get("display_title") or ""
        if "(PR)" in title or "(Daily)" in title:
            continue
        if (other.get("created_at") or "") > finished:
            # Created after this run was cancelled: its drain, if any,
            # happened too late to have cancelled it.
            continue
        error, window = drain_step_window(repo, token, other["id"])
        if error:
            raise RuntimeError(error)
        if window is None:
            continue
        began, ended = window
        if created <= (ended or finished) and began <= finished:
            return True
    return False


def decide(latest: dict) -> str:
    """Aggregate verdict: ``block``, ``clear`` or ``keep``."""
    if not latest:
        return "keep"
    if any(run.get("conclusion") in FAILURE_CONCLUSIONS and not run.get("drain_cancelled") for run in latest.values()):
        return "block"
    if any(
        run.get("drain_cancelled") or run.get("keep") or run.get("status") in IN_FLIGHT_STATUSES
        for run in latest.values()
    ):
        return "keep"
    if all(run.get("conclusion") == "success" for run in latest.values()):
        return "clear"
    return "keep"


def ensure_label(repo: str, token: str, label: str = NIGHTLY_LABEL) -> None:
    status, _, _ = github(f"/repos/{repo}/labels/{urllib.parse.quote(label)}", token)
    if status == 200:
        return
    if status != 404:
        raise RuntimeError(f"reading label {label!r} returned HTTP {status}")
    status, _, _ = github(
        f"/repos/{repo}/labels",
        token,
        method="POST",
        payload={
            "name": label,
            "color": LABEL_COLOR,
            "description": LABEL_DESCRIPTIONS.get(label, LABEL_DESCRIPTIONS[NIGHTLY_LABEL]),
        },
    )
    if status not in (201, 422):
        raise RuntimeError(
            f"creating label {label!r} returned HTTP {status}; a repository admin must "
            f"pre-create the {label!r} label or allow the bot token to manage labels"
        )


def add_label(repo: str, token: str, pr_number: int, label: str = NIGHTLY_LABEL) -> None:
    ensure_label(repo, token, label)
    status, _, _ = github(f"/repos/{repo}/issues/{pr_number}/labels", token, method="POST", payload={"labels": [label]})
    if status not in (200, 201):
        raise RuntimeError(f"adding label {label!r} returned HTTP {status}")
    print(f"added {label!r} to PR {pr_number}")


def remove_label(repo: str, token: str, pr_number: int, label: str = NIGHTLY_LABEL) -> None:
    status, _, _ = github(
        f"/repos/{repo}/issues/{pr_number}/labels/{urllib.parse.quote(label)}", token, method="DELETE"
    )
    if status not in (200, 204, 404):
        raise RuntimeError(f"removing label {label!r} returned HTTP {status}")
    print(f"removed {label!r} from PR {pr_number}")


def workflow_runs(repo: str, token: str, workflow_file: str, created_before: str) -> tuple[list, bool]:
    """Runs of one nightly workflow, newest first, paginating backwards.

    ``created_before`` is the PR's ``created_at``: a run older than the PR
    cannot carry its number in the title, so pagination can stop once a page's
    oldest run predates it. Without pagination, other PRs' ``/nightly`` runs
    plus the daily scheduled runs can push this PR's runs past the first page
    and silently drop a failure from the aggregate.
    """
    workflow_id = urllib.parse.quote(workflow_file)
    runs = []
    page = 1
    truncated = False
    while page <= MAX_RUN_PAGES:
        status, data, _ = github(
            f"/repos/{repo}/actions/workflows/{workflow_id}/runs?per_page=100&page={page}",
            token,
        )
        if status != 200:
            raise RuntimeError(f"listing {workflow_file} runs (page {page}) returned HTTP {status}")
        batch = data.get("workflow_runs", [])
        if not batch:
            break
        runs.extend(batch)
        if len(batch) < 100:
            break
        if created_before and (batch[-1].get("created_at") or "") < created_before:
            break
        if page == MAX_RUN_PAGES:
            oldest = batch[-1].get("created_at") or ""
            truncated = not created_before or oldest >= created_before
            break
        page += 1
    return runs, truncated


def mentions_pr(run: dict, pr_number: int) -> bool:
    """Whether the run's ``pull_requests`` array names this PR.

    The array is unreliable and often empty for fork PR runs, so callers
    treat ``False`` as "unknown", never as proof the run is another PR's.
    """
    return any(item.get("number") == pr_number for item in run.get("pull_requests") or [])


def find_gate_job(repo: str, token: str, run_id: int) -> tuple[str | None, dict | None]:
    """The ``ci-gate`` job of E2E run ``run_id``, paginating the job list.

    Returns ``(error, job)``. ``error`` is set when the listing itself failed,
    so a transient API error is never mistaken for "this run has no gate job"
    (which would silently end the nudge instead of retrying it). ``(None,
    None)`` means the run genuinely has no such job.
    """
    page = 1
    while page <= MAX_JOB_PAGES:
        status, data, _ = github(
            f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={page}",
            token,
        )
        if status != 200:
            return f"listing jobs of E2E run {run_id} (page {page}) returned HTTP {status}", None
        jobs = data.get("jobs", [])
        if not jobs:
            break
        gate_job = next((job for job in jobs if job.get("name") == GATE_JOB_NAME), None)
        if gate_job is not None:
            return None, gate_job
        if len(jobs) < 100:
            break
        page += 1
    return None, None


def nudge_gate(repo: str, token: str, pull: dict) -> str | None:
    """Re-evaluate the gate for the PR head after the label changed.

    Returns an error string when the nudge could not be issued, else ``None``.

    Two gate generations are nudged:

    - the commit-status gate (ci_gate_status.py, RFC #26486): a
      ``ci-gate-evaluate`` dispatch makes the CI Gate Status bot re-derive
      the verdict from live state, which it also does on every suite
      completion, so the dispatch only shortens the window;
    - the old check-run gate (release branches on the frozen pr_test.yaml
      flow): the newest E2E run's ``ci-gate`` job is re-run, because it
      may have read the label just before it changed.

    When several PRs share the head SHA, the run belonging to this PR is
    preferred (fork PR runs carry an unreliable, often empty
    ``pull_requests`` array, so a plain head-SHA match remains the fallback).
    An E2E run still in flight projects the label through its own
    not-yet-finished gate job; a gate job that already finished is re-run,
    because it may have read the label just before it changed. A gate job
    still running when the label changed is beyond this nudge (GitHub
    refuses to re-run an unfinished job); the comment bot reconciles that
    residual window once the run finishes. Only that single job is ever
    re-run: re-running failed jobs or the whole run would put the NPU
    suites back on the queue, which the docs promise never happens.
    """
    head_sha = (pull.get("head") or {}).get("sha")
    if not head_sha:
        return "PR has no head SHA"
    pr_number = pull.get("number")

    base_ref = (pull.get("base") or {}).get("ref", "")
    # Route to the gate generation owned by the PR's base branch so frozen
    # release branches (e.g. releases/v0.34.0) do not spawn unused status-gate
    # runs and new-flow branches do not rerun check-run jobs.
    if base_ref:
        flow_status, _, _ = github(
            f"/repos/{repo}/contents/.github/workflows/bot_ci_gate_status.yaml?ref={base_ref}",
            token,
        )
        if flow_status == 200:
            dispatch_status, _, _ = github(
                f"/repos/{repo}/dispatches",
                token,
                method="POST",
                payload={
                    "event_type": "ci-gate-evaluate",
                    "client_payload": {
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "base_ref": base_ref,
                    },
                },
            )
            if dispatch_status == 204:
                print("dispatched ci-gate-evaluate for the commit-status gate.")
                return None
            return f"dispatching ci-gate-evaluate returned HTTP {dispatch_status}"
        if flow_status != 404:
            return f"checking gate generation on {base_ref} returned HTTP {flow_status}"

    status, runs_data, _ = github(f"/repos/{repo}/actions/runs?head_sha={head_sha}&per_page=100", token)
    if status != 200:
        return f"could not list CI runs: HTTP {status}"
    candidates = [
        run
        for run in runs_data.get("workflow_runs", [])
        if run.get("path") == E2E_WORKFLOW_PATH
        and run.get("event") == "pull_request"
        and not (run.get("display_title") or "").startswith(IGNORED_E2E_PREFIX)
    ]
    if not candidates:
        print("no E2E pull_request run for the current head; nothing to nudge.")
        return None
    # The head SHA is shared by every PR whose branch points at this commit
    # (stacked PRs, one branch retargeted at several bases), so prefer the
    # run that belongs to this PR when the API says which one does.
    ours = [run for run in candidates if mentions_pr(run, pr_number)]
    run = max(ours or candidates, key=lambda item: (item.get("created_at") or "", item.get("id") or 0))

    error, gate_job = find_gate_job(repo, token, run["id"])
    if error:
        return error

    if run.get("status") in IN_FLIGHT_STATUSES:
        if gate_job is None or gate_job.get("status") in IN_FLIGHT_STATUSES:
            # A queued gate reads the live label when it starts. One already
            # running may have read the label just before it changed, and
            # GitHub refuses to re-run an unfinished job; that residual
            # window is repaired by the comment bot once the run finishes
            # (it re-runs this job when the nightly block is the only
            # failure left and the label is gone).
            print("the E2E run is still in flight; its ci-gate job runs last and will read the live label.")
            return None
        # The run is wrapping up, but its gate job already produced a
        # verdict - possibly right before the label changed above. Fall
        # through and re-run the finished job so that verdict cannot stay
        # stale; GitHub refusing a re-run of a job in an unfinished run is
        # an ordinary error the caller retries.
        print("the E2E run is finishing but its ci-gate job already ran; re-running it so it re-reads the label.")

    if gate_job is None:
        print(f"E2E run {run['id']} has no ci-gate job to re-run; the required check is left unchanged.")
        return None

    status, _, _ = github(f"/repos/{repo}/actions/jobs/{gate_job['id']}/rerun", token, method="POST")
    if status in (201, 202):
        print(f"re-ran the ci-gate job of E2E run {run['id']} (HTTP {status}).")
        return None
    if status == 409:
        print(f"the ci-gate job of E2E run {run['id']} is already being re-run (HTTP 409).")
        return None
    if status == 403:
        # The platforms of one /nightly can complete together, and every
        # decisive verdict re-runs this same job, so a concurrent re-run can
        # answer 403. Confirm the job really is running again before treating
        # that as an error; never fall back to re-running failed jobs or the
        # whole run.
        job_status, job, _ = github(f"/repos/{repo}/actions/jobs/{gate_job['id']}", token)
        if job_status == 200 and job.get("status") in IN_FLIGHT_STATUSES:
            print(f"the ci-gate job of E2E run {run['id']} is already re-running (HTTP 403).")
            return None
    return f"re-running the ci-gate job of E2E run {run['id']} returned HTTP {status}"


def fetch_recipe_state(repo: str, token: str, pr_number: int) -> dict | None:
    """Read the trusted bot-authored /ci recipe request/result state comment."""
    for page in range(1, MAX_RUN_PAGES + 1):
        status, data, _ = github(
            f"/repos/{repo}/issues/{pr_number}/comments?per_page=100&page={page}",
            token,
        )
        if status != 200:
            raise RuntimeError(f"listing PR {pr_number} comments (page {page}) returned HTTP {status}")
        comments = data if isinstance(data, list) else []
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            user = comment.get("user") or {}
            body = comment.get("body") or ""
            if not body.startswith(STATE_MARKER):
                continue
            if user.get("login") != BOT_LOGIN or user.get("type") != "Bot":
                continue
            lines = body.splitlines()
            for index, line in enumerate(lines):
                if line.strip() != STATE_MARKER:
                    continue
                if index + 1 >= len(lines):
                    raise RuntimeError("Recipe smoke state comment is missing metadata")
                meta_line = lines[index + 1].strip()
                if not meta_line.startswith(STATE_META_PREFIX) or not meta_line.endswith(STATE_META_SUFFIX):
                    raise RuntimeError("Recipe smoke state comment has malformed metadata")
                raw = meta_line[len(STATE_META_PREFIX) : -len(STATE_META_SUFFIX)]
                try:
                    meta = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise RuntimeError(f"Recipe smoke state metadata is invalid JSON: {error}") from None
                if not isinstance(meta, dict):
                    raise RuntimeError("Recipe smoke state metadata is not an object")
                return meta
        if len(comments) < 100:
            break
    return None


def evaluate_recipe_state(
    state: dict | None,
    recipe_runs: list,
    repo: str,
    pr_number: int,
    current_head_sha: str,
) -> dict | None:
    """Bind the Recipe-Smoke verdict to the current request, head and scope."""
    if state is None:
        if recipe_runs:
            return {"status": "in_flight", "conclusion": None, "keep": True}
        return None
    state_repo = state.get("repo")
    state_pr = state.get("pr_number")
    if state_repo not in (None, repo) or state_pr not in (None, pr_number):
        raise RuntimeError(f"Recipe smoke state comment belongs to {state_repo}#{state_pr}, not {repo}#{pr_number}")
    request = state.get("request") or {}
    if not isinstance(request, dict):
        raise RuntimeError("Recipe smoke state request is not an object")
    if not request:
        return {"status": "in_flight", "conclusion": None, "keep": True} if recipe_runs else None

    request_state = request.get("state")
    request_head = str(request.get("head_sha") or "").lower()
    current = current_head_sha.lower()
    if request_state == "stale" or (
        request_head and not (current.startswith(request_head) or request_head.startswith(current))
    ):
        # The PR moved past the recorded trigger (or the report marked the run
        # stale): neither clear an existing failure nor pass the new version.
        return {"status": "in_flight", "conclusion": None, "keep": True}

    matching = []
    for run in recipe_runs:
        info = parse_recipe_run(run.get("display_title") or "")
        if info is None or info["request_id"] != request.get("request_id"):
            continue
        if request_head and not (
            info["head_sha"].startswith(request_head) or request_head.startswith(info["head_sha"])
        ):
            continue
        matching.append(run)
    newest = max(matching, key=lambda item: (item.get("created_at") or "", item.get("id") or 0)) if matching else None

    if request_state == "dispatch_failed":
        return {"status": "completed", "conclusion": "failure"}
    if request_state == "failure":
        return {"status": "completed", "conclusion": "failure"}
    if request_state in ("queued", "prepared"):
        if newest is not None and newest.get("conclusion") in FAILURE_CONCLUSIONS:
            return {"status": "completed", "conclusion": newest.get("conclusion")}
        # A registered request without a recorded final result must stay
        # blocked (fail closed): this also re-adds a manually removed label if
        # the report job failed or never completed.
        return {"status": "completed", "conclusion": "failure", "pending": True}
    if request_state != "success":
        return {"status": "in_flight", "conclusion": None, "keep": True}

    scopes = state.get("scopes") or {}
    if not isinstance(scopes, dict):
        raise RuntimeError("Recipe smoke state scopes is not an object")
    failed_scopes = sorted(
        key for key, value in scopes.items() if isinstance(value, dict) and value.get("status") == "failure"
    )
    if failed_scopes:
        return {"status": "completed", "conclusion": "failure", "failed_scopes": failed_scopes}
    if newest is None:
        return {"status": "in_flight", "conclusion": None, "keep": True}
    if newest.get("conclusion") in FAILURE_CONCLUSIONS:
        return {"status": "completed", "conclusion": newest.get("conclusion")}
    if newest.get("status") in IN_FLIGHT_STATUSES or newest.get("conclusion") != "success":
        return {"status": "in_flight", "conclusion": None, "keep": True}
    return {"status": "completed", "conclusion": "success"}


def apply_label_verdict(repo: str, token: str, pull: dict, pr_number: int, label: str, action: str) -> int:
    """Apply one label family's verdict and nudge the ci-gate check."""
    if action == "keep":
        return 0
    status, labels, _ = github(f"/repos/{repo}/issues/{pr_number}/labels?per_page=100", token)
    if status != 200:
        raise RuntimeError(f"reading PR labels returned HTTP {status}")
    has_label = any(item.get("name") == label for item in labels or [])
    if action == "block":
        if not has_label:
            add_label(repo, token, pr_number, label)
    elif action == "clear":
        if has_label:
            remove_label(repo, token, pr_number, label)

    # Project every decisive verdict onto the required check, not only label
    # changes: writing the label and nudging the gate are separate API calls,
    # and a nudge lost to a transient error/cancellation/concurrent 403 would
    # leave a green gate under a blocking label or a red gate without one.
    error = None
    for attempt in range(1, NUDGE_ATTEMPTS + 1):
        error = nudge_gate(repo, token, pull)
        if error is None:
            break
        print(f"nudge attempt {attempt}/{NUDGE_ATTEMPTS} failed: {error}")
        if attempt < NUDGE_ATTEMPTS:
            time.sleep(NUDGE_RETRY_DELAY_SECONDS)
    if error:
        print(f"::error::{error}")
        return 1
    return 0


def evaluate_nightly_event(
    repo: str,
    token: str,
    pr_number: int,
    created_before: str,
    current_head_sha: str,
) -> str:
    runs_by_workflow = {}
    all_runs_by_workflow = {}
    errors: list[str] = []
    for workflow_file, name in NIGHTLY_WORKFLOWS:
        try:
            all_runs, truncated = workflow_runs(repo, token, workflow_file, created_before)
        except RuntimeError as error:
            errors.append(str(error))
            continue
        if truncated:
            errors.append(f"{name} run history was truncated at {MAX_RUN_PAGES * 100} entries")
        all_runs_by_workflow[name] = all_runs
        runs_by_workflow[name] = select_pr_runs(all_runs, pr_number)
    latest = latest_per_workflow(runs_by_workflow)
    for name, run in latest.items():
        if run.get("conclusion") == "cancelled" and drain_cancelled(repo, token, all_runs_by_workflow[name], run):
            run["drain_cancelled"] = True
    summary = {name: (run.get("conclusion"), run.get("status")) for name, run in latest.items()}
    print(f"PR {pr_number}: newest nightly runs per workflow: {summary}")
    action = decide(latest)
    print(f"nightly verdict: {action}")
    if errors and action != "block":
        # Never clear/guess when any workflow history could not be read. A
        # known failure still writes the block label; otherwise keep the label.
        raise RuntimeError("cannot compute nightly gate verdict safely: " + "; ".join(errors))
    return action


def evaluate_recipe_event(
    repo: str,
    token: str,
    pr_number: int,
    created_before: str,
    current_head_sha: str,
) -> str:
    errors: list[str] = []
    recipe_state = fetch_recipe_state(repo, token, pr_number)
    recipe_runs = []
    try:
        all_runs, truncated = workflow_runs(repo, token, RECIPE_WORKFLOW[0], created_before)
    except RuntimeError as error:
        errors.append(str(error))
    else:
        if truncated:
            errors.append(f"Recipe-Smoke run history was truncated at {MAX_RUN_PAGES * 100} entries")
        recipe_runs = [
            run
            for run in all_runs
            if (info := parse_recipe_run(run.get("display_title") or "")) is not None and info["pr_number"] == pr_number
        ]
    entry = evaluate_recipe_state(recipe_state, recipe_runs, repo, pr_number, current_head_sha)
    latest = {"Recipe-Smoke": entry} if entry is not None else {}
    summary = {name: (run.get("conclusion"), run.get("status")) for name, run in latest.items()}
    print(f"PR {pr_number}: newest Recipe-Smoke state: {summary}")
    action = decide(latest)
    print(f"recipe verdict: {action}")
    if errors and action != "block":
        raise RuntimeError("cannot compute Recipe gate verdict safely: " + "; ".join(errors))
    return action


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    title = os.environ.get("DISPLAY_TITLE", "")

    if PRESMOKE_MARKER in title:
        print("presmoke run; it neither sets nor clears the nightly-failure label.")
        return 0
    pr_number = parse_pr_number(title)
    if pr_number is None:
        print(f"not a PR-triggered nightly or Recipe-Smoke run ({title!r}); nothing to do.")
        return 0

    # The PR record anchors both the pagination bound for the run lists and
    # the head SHA the gate job must be re-run on. Failing here means nothing
    # has been written yet, so the next completion retries cleanly.
    status, pull, _ = github(f"/repos/{repo}/pulls/{pr_number}", token)
    if status != 200:
        raise RuntimeError(f"reading PR {pr_number} returned HTTP {status}")
    if pull.get("state") == "closed":
        print(f"PR {pr_number} is closed or merged; nothing to gate. Leaving labels as they are.")
        return 0
    created_before = pull.get("created_at") or ""
    current_head_sha = ((pull.get("head") or {}).get("sha") or "").lower()

    if parse_recipe_run(title) is not None:
        action = evaluate_recipe_event(repo, token, pr_number, created_before, current_head_sha)
        return apply_label_verdict(repo, token, pull, pr_number, RECIPE_LABEL, action)

    action = evaluate_nightly_event(repo, token, pr_number, created_before, current_head_sha)
    return apply_label_verdict(repo, token, pull, pr_number, NIGHTLY_LABEL, action)


if __name__ == "__main__":
    sys.exit(main())
