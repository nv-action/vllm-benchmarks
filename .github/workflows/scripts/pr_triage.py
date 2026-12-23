# Copyright (c) 2026 vLLM Ascend contributors.
# Licensed under the Apache License, Version 2.0.
"""Maintain review-queue labels from PR Create, CI Gate Status and conflict scans."""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from itertools import count
from pathlib import Path

MIN_MERGED_PRS = 5
# Lowercase PR author logins. The denylist takes precedence.
FAST_TRACK_ALLOWLIST: frozenset[str] = frozenset()
FAST_TRACK_DENYLIST: frozenset[str] = frozenset()

FIRST = "first-time-contributor"
FAST = "fast-track"
FIRST_ASSOCIATIONS = {"FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR"}
LABELS = {
    FIRST: ("BFD4F2", "First-time contributor to this repository. Extra guidance welcome."),
    FAST: ("0E8A16", "Tests passed for a trusted author or review follow-up. Prioritize for review."),
}


class GitHub:
    def __init__(self, repo, token):
        self.repo = repo
        self.token = token

    def request(self, method, path, body=None):
        # All paths except issue search belong to the event's base repository.
        endpoint = path if path.startswith("search/") else f"repos/{self.repo}/{path}"
        request = urllib.request.Request(
            f"https://api.github.com/{endpoint}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            if method == "GET":
                return json.load(response)

    def pages(self, path, *, key=None, **query):
        for page in count(1):
            params = urllib.parse.urlencode(dict(query, per_page=100, page=page))
            data = self.request("GET", f"{path}?{params}")
            items = data[key] if key else data
            yield from items
            if len(items) < 100:
                break

    def merged_count(self, login):
        query = urllib.parse.urlencode({"q": f"repo:{self.repo} is:pr is:merged author:{login}", "per_page": 1})
        path = f"search/issues?{query}"
        try:
            return self.request("GET", path)["total_count"]
        except urllib.error.HTTPError as error:
            # One bounded retry for the shared search quota during a rebase burst.
            retry_after = error.headers.get("Retry-After")
            exhausted = error.headers.get("X-RateLimit-Remaining") == "0"
            if error.code != 429 and not (error.code == 403 and (retry_after or exhausted)):
                raise
            delay = int(retry_after or 60)
            if not retry_after and exhausted and "X-RateLimit-Reset" in error.headers:
                delay = max(1, int(error.headers["X-RateLimit-Reset"]) - int(time.time()) + 1)
            if delay > 65:
                raise
            print(f"Search rate limited, retrying in {delay}s")
            time.sleep(delay)
            return self.request("GET", path)["total_count"]

    def ensure_label(self, label):
        try:
            self.request("GET", f"labels/{label}")
            return
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        color, description = LABELS[label]
        try:
            self.request("POST", "labels", {"name": label, "color": color, "description": description})
        except urllib.error.HTTPError as error:
            # Another PR may have provisioned this label concurrently.
            if error.code != 422 or not any(e["code"] == "already_exists" for e in json.load(error)["errors"]):
                raise


def is_bot(user):
    return user["type"] == "Bot" or user["login"].casefold().endswith("[bot]")


def label_names(pr):
    return {label["name"] for label in pr["labels"]}


def human_override(events, label):
    """Any manual change hands this label on this PR to humans permanently."""
    return any(
        event["event"] in ("labeled", "unlabeled")
        and event["label"]["name"] == label
        and (not event["actor"] or not is_bot(event["actor"]))
        for event in events
    )


def change_label(api, number, label, add, reason, can_apply):
    """Only mutate this label, after checking its full history and the live PR."""
    if human_override(api.pages(f"issues/{number}/events"), label):
        print(f"PR #{number}: {label} is managed by a human")
        return
    pr = api.request("GET", f"pulls/{number}")
    if pr["state"] != "open" or (label in label_names(pr)) == add or not can_apply(pr):
        print(f"PR #{number}: {label} already correct or event superseded")
        return
    if add:
        api.ensure_label(label)
        api.request("POST", f"issues/{number}/labels", {"labels": [label]})
    else:
        api.request("DELETE", f"issues/{number}/labels/{label}")
    print(f"PR #{number}: {'added' if add else 'removed'} {label} ({reason})")


def on_pr(api, event):
    pr = event["pull_request"]
    number = pr["number"]
    if event["action"] == "opened":
        if pr["author_association"] in FIRST_ASSOCIATIONS and not is_bot(pr["user"]):
            # This is an opening-time fact even if the author has since pushed.
            change_label(api, number, FIRST, True, "first contribution", lambda live: True)
    elif event["action"] == "synchronize":
        change_label(api, number, FAST, False, "new head", lambda live: live["head"]["sha"] == pr["head"]["sha"])


def has_review_followup(api, pr):
    """Match an author synchronize event to a submitted human review on an earlier head."""
    number = pr["number"]
    author = pr["user"]["id"]
    sha = pr["head"]["sha"]
    # Fork runs can have an empty pull_requests list. PR Create names each
    # run with the trusted event number and action so we can distinguish a
    # synchronize from an open, even when several PRs share the same SHA.
    runs = api.pages(
        "actions/workflows/bot_pr_create.yaml/runs", key="workflow_runs", event="pull_request_target", head_sha=sha
    )
    push = next((run for run in runs if run["display_title"] == f"PR #{number} · synchronize"), None)
    if not push or push["actor"]["id"] != author:
        return False
    return any(
        review.get("submitted_at")
        and review["submitted_at"] < push["created_at"]
        and review["commit_id"] != sha
        and review["user"]
        and review["user"]["id"] != author
        and not is_bot(review["user"])
        for review in api.pages(f"pulls/{number}/reviews")
    )


def qualification(api, pr):
    login = pr["user"]["login"].casefold()
    if login in FAST_TRACK_DENYLIST:
        return None
    if login in FAST_TRACK_ALLOWLIST:
        return "allowlisted author"
    merged = api.merged_count(login)
    if merged >= MIN_MERGED_PRS:
        return f"{merged} merged PRs"
    if has_review_followup(api, pr):
        return "author followed up after review"
    return None


def conflicted(pr):
    return pr["mergeable"] is False or "merge-conflicts" in label_names(pr)


def on_tests(api, number, sha, result, scope):
    # Only the gate job checks out the other workflow scripts. PR Create
    # and the conflict scanner run this file in isolation.
    from pr_ci_prepare import test_scope

    def current(live):
        labels = label_names(live)
        return live["head"]["sha"] == sha and scope == test_scope(
            has_ready_precise="ready-precise" in labels, has_main2main="main2main" in labels
        )

    if result == "failed":
        change_label(api, number, FAST, False, "required tests failed", current)
        return

    pr = api.request("GET", f"pulls/{number}")
    if pr["state"] != "open" or not current(pr):
        return
    if FAST in label_names(pr):
        # The conflict scan can have seen UNKNOWN while GitHub was computing
        # mergeability. A later test result may be the first confirmed conflict.
        if conflicted(pr):
            change_label(api, number, FAST, False, "merge conflict", lambda live: current(live) and conflicted(live))
        return

    def ready(live):
        return (
            not live["draft"]
            and not conflicted(live)
            and FIRST not in label_names(live)
            and live["author_association"] not in FIRST_ASSOCIATIONS
        )

    if not ready(pr) or is_bot(pr["user"]):
        print(f"PR #{number}: no fast-track addition needed")
        return
    reason = qualification(api, pr)
    if reason:
        change_label(api, number, FAST, True, reason, lambda live: current(live) and ready(live))
    else:
        print(f"PR #{number}: author does not qualify for fast-track")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pr")
    tests = commands.add_parser("tests")
    tests.add_argument("--pr", type=int, required=True)
    tests.add_argument("--head-sha", required=True)
    tests.add_argument("--result", choices=("passed", "failed"), required=True)
    tests.add_argument("--scope", required=True)
    conflicts = commands.add_parser("conflicts")
    conflicts.add_argument("--prs-file", type=Path, required=True)
    args = parser.parse_args()

    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    if args.command == "pr":
        on_pr(api, json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
    elif args.command == "tests":
        on_tests(api, args.pr, args.head_sha, args.result, args.scope)
    else:
        for number in args.prs_file.read_text().splitlines():
            try:
                change_label(api, int(number), FAST, False, "merge conflict", conflicted)
            except OSError as error:
                print(f"::warning::Could not update fast-track on PR #{number}: {error}")


if __name__ == "__main__":
    main()
