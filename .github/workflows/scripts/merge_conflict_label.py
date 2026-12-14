# Copyright (c) 2026 vLLM Ascend contributors.
# Licensed under the Apache License, Version 2.0.
"""Maintain the merge-conflicts label without checking out PR code."""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

LABEL = "merge-conflicts"
COMMENT = "This pull request has conflicts, please resolve those before we can evaluate the pull request."
PAGE_SIZE = 100
RETRY_DELAYS = (10, 10, 10)

PR_FIELDS = """
fragment ConflictStatus on PullRequest {
  id
  number
  state
  mergeable
  labels(first: 100) { nodes { name } }
}
"""
OPEN_PRS = (
    """
query($owner: String!, $repo: String!, $base: String, $after: String, $first: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, baseRefName: $base, first: $first, after: $after) {
      nodes { ...ConflictStatus }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
    + PR_FIELDS
)
PENDING_PRS = (
    """
query($ids: [ID!]!) {
  nodes(ids: $ids) { ...ConflictStatus }
}
"""
    + PR_FIELDS
)


def github(method, path, body=None):
    request = urllib.request.Request(
        f"https://api.github.com/{path}",
        method=method,
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def graphql(query, **variables):
    result = github("POST", "graphql", {"query": query, "variables": variables})
    if result.get("errors"):
        raise RuntimeError(result["errors"])
    return result["data"]


def open_prs(repo, base):
    owner, name = repo.split("/")
    cursor = None
    while True:
        data = graphql(OPEN_PRS, owner=owner, repo=name, base=base, after=cursor, first=PAGE_SIZE)
        page = data["repository"]["pullRequests"]
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]


def reconcile(repo, number):
    """Read the live PR immediately before writing. Return its node ID if GitHub is still computing mergeability."""
    pr = github("GET", f"repos/{repo}/pulls/{number}")
    if pr["state"] != "open":
        return
    if pr["mergeable"] is None:
        return pr["node_id"]

    labeled = any(label["name"] == LABEL for label in pr["labels"])
    issue = f"repos/{repo}/issues/{number}"
    if not pr["mergeable"] and not labeled:
        github("POST", f"{issue}/labels", {"labels": [LABEL]})
        print(f"Added {LABEL} to #{number}")
        github("POST", f"{issue}/comments", {"body": COMMENT})
    elif pr["mergeable"] and labeled:
        try:
            github("DELETE", f"{issue}/labels/{LABEL}")
            print(f"Removed {LABEL} from #{number}")
        except urllib.error.HTTPError as error:
            # A concurrent PR update may already have removed the label.
            if error.code != 404:
                raise


def scan(repo, prs):
    """Use the scan only to find candidates. A concurrent push can invalidate any earlier decision."""
    pending = {}
    for pr in prs:
        if pr["state"] != "OPEN":
            continue
        number = pr["number"]
        if pr["mergeable"] == "UNKNOWN":
            pending[pr["id"]] = number
            continue
        labeled = any(label["name"] == LABEL for label in pr["labels"]["nodes"])
        if labeled != (pr["mergeable"] == "CONFLICTING"):
            node_id = reconcile(repo, number)
            if node_id:
                pending[node_id] = number
    return pending


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    event = os.environ["GITHUB_EVENT_NAME"]
    if event == "pull_request_target":
        number = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["number"]
        node_id = reconcile(repo, number)
        pending = {node_id: number} if node_id else {}
    else:
        base = os.environ["GITHUB_REF_NAME"] if event == "push" else None
        pending = scan(repo, open_prs(repo, base))

    # Finish every page before waiting. Retry only unresolved PRs, in batches.
    for delay in RETRY_DELAYS:
        if not pending:
            break
        time.sleep(delay)
        ids = list(pending)
        pending = {}
        for start in range(0, len(ids), PAGE_SIZE):
            data = graphql(PENDING_PRS, ids=ids[start : start + PAGE_SIZE])
            pending.update(scan(repo, data["nodes"]))
    if pending:
        print(f"::warning::Mergeability still unknown for PRs {list(pending.values())}. Labels left unchanged.")


if __name__ == "__main__":
    main()
