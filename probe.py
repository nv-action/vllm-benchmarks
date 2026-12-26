"""Compare real opened event data with read-only PR queries. No mutations."""
import json
import os
import runpy
import urllib.error
import urllib.request
from unittest.mock import Mock

labeler = runpy.run_path("pr_labeler.py")
event = labeler["read_event"]()
opened = event["pull_request"]
repo = os.environ["GITHUB_REPOSITORY"]
upstream = "vllm-project/vllm-ascend"
print("event:", os.environ["GITHUB_EVENT_NAME"], event["action"])
print("PR author:", opened["user"]["login"], "fork:", opened["head"]["repo"]["full_name"])


def observe(source, project, pr):
    # Call the production entry point with the original PR object, intercepting
    # only the mutation helper so this experiment cannot update a PR.
    changes = Mock()
    entry = labeler["label_first_timer"]
    entry.__globals__["change_label"] = changes
    entry(None, pr)
    print(f"{project}#{pr['number']} {source}: actor={pr['user']['type']} "
          f"association={pr['author_association']} eligible={changes.called}")
    return pr["author_association"]


def live(project, number, auth):
    req = urllib.request.Request(f"https://api.github.com/repos/{project}/pulls/{number}")
    if auth:
        req.add_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    source = "GITHUB_TOKEN" if auth else "anonymous"
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        print(f"{project}#{number} {source}: HTTP {exc.code}")
        return None
    return observe(source, project, data)


opened_association = observe("opened", repo, opened)
for project, number in [(repo, opened["number"]), (repo, 524), (upstream, 28672)]:
    auth = live(project, number, True)
    public = live(project, number, False)
    if project == repo and number == opened["number"]:
        assert auth is not None
        print("Same PR, event matches GITHUB_TOKEN:", opened_association == auth)
    if project == upstream and number == 28672:
        print("Target PR read with GITHUB_TOKEN:", auth is not None)
