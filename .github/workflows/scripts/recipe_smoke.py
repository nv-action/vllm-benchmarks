#!/usr/bin/env python3
"""Handle, resolve, probe and report the lightweight /ci recipe preview smoke gate."""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import nightly_recipe
import nightly_result_label as labels
import regex as re
from nightly_result_label import RECIPE_LABEL, STATE_MARKER, STATE_META_PREFIX, STATE_META_SUFFIX

PREVIEW_URL_TEMPLATE = "https://vllm-recipes-git-preview-{source}-pr-{pr}-inferact-inc.vercel.app"
PREVIEW_HOST_RE = re.compile(
    r"^vllm-recipes-git-preview-([a-z0-9][a-z0-9-]*)-pr-([1-9][0-9]*)-inferact-inc\.vercel\.app$"
)
SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
HF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
RECIPE_FILE_RE = re.compile(r"^recipes/(?:overlays|models)/([^/]+)/([^/]+)\.ya?ml$")
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
PLACEHOLDER_RE = re.compile(r"\$(\w+)|\$\{(\w+)\}")
TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):")
ERROR_LOG_RE = re.compile(r"(?m)^.*\b(?:ERROR|CRITICAL|FATAL)\b.*$")
OPTION_KEYS = {
    "--recipe": "recipe",
    "--preview-repo": "preview_repo",
    "--preview-url": "preview_url",
    "--recipe-pr": "recipe_pr",
}
RUNNER_FAMILIES = {
    "ascend_910b": ("a2", {n: f"linux-aarch64-a2b3-{n}" for n in (1, 2, 4, 8)}),
    "ascend_910c": ("a3", {n: f"linux-aarch64-a3-800i-{n}" for n in (2, 4, 8, 16)}),
    "ascend_950dt": ("a5", {2: "linux-a5-2", 8: "linux-a5-8"}),
}
for _name in ("ascend_950pr", "ascend_950dt_8x", "ascend_950pr_8x"):
    RUNNER_FAMILIES[_name] = RUNNER_FAMILIES["ascend_950dt"]
# Insertion order is the fallback when the preview has no supported default.
HARDWARE_PREFERENCE = tuple(RUNNER_FAMILIES)

PROMPT = "你好"
MAX_TOKENS = 16
CURL_TIMEOUT = 120
STARTUP_TIMEOUT = 1800
MAX_JSON_BYTES = 2_000_000
ERROR_EXCERPT_CHARS = 4000


class RecipeSmokeError(Exception):
    pass


def _gh(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
    try:
        status, data, _ = labels.github(path, token, method, payload)
        return status, data
    except (http.client.HTTPException, OSError) as error:
        raise RecipeSmokeError(f"GitHub API {method} {path} failed: {error}") from None


def _gh_ok(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> Any:
    status, data = _gh(method, path, token, payload)
    if status >= 300:
        raise RecipeSmokeError(f"GitHub API {method} {path} returned HTTP {status}")
    return data


def _flags(argv: list[str]) -> tuple[str, dict[str, str]]:
    if not argv:
        raise RecipeSmokeError("Missing subcommand.")
    command, rest, parsed = argv[0], argv[1:], {}
    for index in range(0, len(rest), 2):
        if not rest[index].startswith("--") or index + 1 >= len(rest):
            raise RecipeSmokeError(f"Invalid argument near {rest[index]!r}.")
        parsed[rest[index][2:]] = rest[index + 1]
    return command, parsed


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _sha(value: str, what: str = "SHA") -> str:
    value = value.strip().lower()
    if not SHA_RE.fullmatch(value):
        raise RecipeSmokeError(f"Invalid {what}: {value!r}")
    return value


def _hf_id(value: str) -> str:
    value = value.strip()
    if not HF_ID_RE.fullmatch(value) or ".." in value.split("/"):
        raise RecipeSmokeError(f"Invalid Recipe id {value!r}; expected '<org>/<model>'.")
    return value


def _repo() -> str:
    repo = _env("GITHUB_REPOSITORY")
    if not REPO_RE.fullmatch(repo):
        raise RecipeSmokeError(f"Invalid GITHUB_REPOSITORY: {repo!r}")
    if not _env("GH_TOKEN"):
        raise RecipeSmokeError("GH_TOKEN is not set.")
    return repo


def _source() -> str:
    source = (_env("RECIPES_PREVIEW_SOURCE") or "vllm-ascend").lower()
    if not SOURCE_RE.fullmatch(source):
        raise RecipeSmokeError(f"Invalid RECIPES_PREVIEW_SOURCE: {source!r}")
    return source


def _preview_url(source: str, pr_number: int) -> str:
    if pr_number <= 0:
        raise RecipeSmokeError(f"Invalid preview PR number: {pr_number}")
    return PREVIEW_URL_TEMPLATE.format(source=source, pr=pr_number)


def _check_preview_url(url: str, source: str) -> tuple[str, int]:
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError as error:
        raise RecipeSmokeError(f"--preview-url is malformed ({error}).") from None
    host = (parsed.hostname or "").lower()
    match = PREVIEW_HOST_RE.fullmatch(host)
    if match is None or match.group(1) != source:
        raise RecipeSmokeError(
            f"--preview-url must be a Recipes preview for source {source!r}; recipes.vllm.ai is rejected."
        )
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
    ):
        raise RecipeSmokeError("--preview-url must be an https origin without path/query/userinfo/port.")
    return f"https://{host}", int(match.group(2))


def _parse_args(raw: str) -> dict[str, Any]:
    raw = (raw or "").strip()
    if len(raw) > 512:
        raise RecipeSmokeError("/ci recipe arguments are too long (max 512 characters).")
    try:
        tokens = shlex.split(raw)
    except ValueError as error:
        raise RecipeSmokeError(f"Could not parse /ci recipe arguments: {error}") from None
    if len(tokens) > 16:
        raise RecipeSmokeError("Too many /ci recipe arguments.")
    parsed: dict[str, Any] = {key: None for key in OPTION_KEYS.values()}
    index = 0
    while index < len(tokens):
        flag, equals, inline = tokens[index].partition("=")
        if flag not in OPTION_KEYS:
            raise RecipeSmokeError(f"Unknown /ci recipe argument {flag!r}.")
        if not equals:
            index += 1
            inline = tokens[index] if index < len(tokens) and not tokens[index].startswith("--") else ""
        if not inline:
            raise RecipeSmokeError(f"{flag} requires a value.")
        if parsed[OPTION_KEYS[flag]] is not None:
            raise RecipeSmokeError(f"{flag} was provided more than once.")
        parsed[OPTION_KEYS[flag]] = inline
        index += 1
    if parsed["recipe"]:
        parsed["recipe"] = _hf_id(str(parsed["recipe"]))
    if parsed["recipe_pr"]:
        try:
            parsed["recipe_pr"] = int(str(parsed["recipe_pr"]))
        except ValueError:
            raise RecipeSmokeError("--recipe-pr must be a positive integer.") from None
        if parsed["recipe_pr"] <= 0:
            raise RecipeSmokeError("--recipe-pr must be a positive integer.")
    if parsed["preview_repo"] and not REPO_RE.fullmatch(str(parsed["preview_repo"])):
        raise RecipeSmokeError(f"Invalid --preview-repo value {parsed['preview_repo']!r}; expected '<owner>/<repo>'.")
    return parsed


def _validate_request_args(raw: str, source: str, repo: str) -> dict[str, Any]:
    """Reject invalid /ci recipe arguments before any PR state changes."""
    parsed = _parse_args(raw)
    if parsed["preview_url"]:
        _, preview_pr = _check_preview_url(str(parsed["preview_url"]), source)
        if parsed["recipe_pr"] is not None and preview_pr != parsed["recipe_pr"]:
            raise RecipeSmokeError("--preview-url and --recipe-pr point at different preview PRs.")
    else:
        preview_repo = str(parsed["preview_repo"] or _env("RECIPES_PREVIEW_REPO") or repo)
        if not REPO_RE.fullmatch(preview_repo):
            raise RecipeSmokeError(f"Invalid preview repo: {preview_repo!r}.")
        if preview_repo != repo and parsed["recipe_pr"] is None:
            raise RecipeSmokeError("--preview-repo requires --recipe-pr <upstream PR>.")
    return parsed


def _changed_recipes(files: list[dict[str, Any]]) -> list[str]:
    ids = set()
    for item in files:
        if not isinstance(item, dict) or item.get("status") == "removed":
            continue
        match = RECIPE_FILE_RE.fullmatch(str(item.get("filename") or ""))
        if match and not match.group(2).startswith("recipe-overlay-template"):
            ids.add(_hf_id(f"{match.group(1)}/{match.group(2)}"))
    return sorted(ids)


def _preview_get(path: str, token: str) -> Any:
    """Retry only preview PR reads without credentials for public mirrors."""
    status, data = _gh("GET", path, token)
    if status in (401, 403, 404) and token:
        status, data = _gh("GET", path, "")
    if status != 200:
        raise RecipeSmokeError(f"Could not read preview {path} (HTTP {status}).")
    return data


def _fetch_pr_files(repo: str, pr_number: int, token: str, *, mirror: bool = False) -> list[dict[str, Any]]:
    path = f"/repos/{repo}/pulls/{pr_number}/files?per_page=100"
    batch = _preview_get(path, token) if mirror else _gh_ok("GET", path, token)
    if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
        raise RecipeSmokeError(f"Unexpected file list for {repo}#{pr_number}.")
    if len(batch) >= 100:
        raise RecipeSmokeError(f"PR {repo}#{pr_number} changes too many files to compare safely.")
    return batch


def _recipe_fingerprint(files: list[dict[str, Any]]) -> dict[str, tuple[Any, Any]]:
    result = {}
    for item in files:
        match = RECIPE_FILE_RE.fullmatch(str(item.get("filename") or ""))
        if match and not match.group(2).startswith("recipe-overlay-template"):
            if not item.get("status") or not item.get("sha"):
                raise RecipeSmokeError("Missing Recipe status or blob SHA in mirror comparison.")
            result[item["filename"]] = (item["status"], item["sha"])
    return result


def _preview_head(repo: str, pr_number: int, token: str) -> str:
    pull = _preview_get(f"/repos/{repo}/pulls/{pr_number}", token)
    if not isinstance(pull, dict) or pull.get("state") != "open":
        raise RecipeSmokeError(f"Preview PR {repo}#{pr_number} is not open.")
    return _sha(str((pull.get("head") or {}).get("sha")), "preview PR head SHA")


def _wait_preview(
    preview_base: str, hf_id: str, expected_commit: str, source: str
) -> tuple[dict[str, Any], str, str, str]:
    wait_seconds = float(_env("RECIPES_PREVIEW_WAIT_SECONDS") or "900")
    poll_seconds = float(_env("RECIPES_PREVIEW_POLL_SECONDS") or "20")
    deadline = time.monotonic() + wait_seconds
    metadata_url = f"{preview_base}/{urllib.parse.quote(hf_id, safe='/')}.json"
    while True:
        try:
            metadata = _fetch_json(metadata_url)
            hardware, variant = select_recipe_selection(metadata, hf_id)
            render = _fetch_json(
                nightly_recipe.recipe_url({"hf_id": hf_id, "hardware": hardware, "variant": variant}, site=preview_base)
            )
            meta_commit, render_commit = _source_commit(metadata, source), _source_commit(render, source)
            if meta_commit and render_commit and not _sha_matches(meta_commit, render_commit):
                raise RecipeSmokeError("Recipe preview changed between metadata and render reads.")
            preview_commit = render_commit or meta_commit
            if not preview_commit:
                raise RecipeSmokeError("Recipe preview does not expose its source commit SHA.")
            if not _sha_matches(preview_commit, expected_commit):
                raise RecipeSmokeError(
                    f"Recipe preview commit {preview_commit[:12]} does not match expected {expected_commit[:12]}."
                )
            return render, hardware, variant, preview_commit
        except RecipeSmokeError as error:
            last = str(error)
            if time.monotonic() >= deadline:
                raise RecipeSmokeError(f"Recipe preview not ready within {wait_seconds:g}s: {last}") from None
            print(f"Waiting for Recipe preview ({last}); retry in {poll_seconds:g}s.", flush=True)
            time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "vllm-ascend-recipe-smoke"}
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=20) as response:
            if response.status != 200:
                raise RecipeSmokeError(f"Recipe preview returned HTTP {response.status} for {url}.")
            if response.geturl() != url:
                raise RecipeSmokeError("Recipe preview changed URL; redirects/origin changes are refused.")
            raw = response.read(MAX_JSON_BYTES + 1)
    except urllib.error.HTTPError as error:
        hint = "redirect; redirects are refused" if 300 <= error.code < 400 else "preview may not be ready"
        raise RecipeSmokeError(f"Recipe preview HTTP {error.code} for {url} ({hint}).") from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
        raise RecipeSmokeError(f"Could not fetch Recipe preview {url}: {error}") from None
    if len(raw) > MAX_JSON_BYTES:
        raise RecipeSmokeError(f"Recipe preview response from {url} is too large.")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise RecipeSmokeError(f"Recipe preview {url} did not return valid JSON.") from None
    if not isinstance(data, dict):
        raise RecipeSmokeError(f"Recipe preview {url} did not return a JSON object.")
    return data


def select_recipe_selection(metadata: dict[str, Any], hf_id: str) -> tuple[str, str]:
    if metadata.get("hf_id") != hf_id:
        raise RecipeSmokeError(f"Recipe preview metadata is for {metadata.get('hf_id')!r}, expected {hf_id!r}.")
    meta = metadata.get("meta")
    if not isinstance(meta, dict):
        raise RecipeSmokeError("Recipe preview metadata is missing 'meta'.")
    status = dict(meta["hardware"]) if isinstance(meta.get("hardware"), dict) else {}
    supported = meta.get("supported_variants") if isinstance(meta.get("supported_variants"), dict) else {}
    defaults = meta.get("default_variant") if isinstance(meta.get("default_variant"), dict) else {}
    if not supported and isinstance(metadata.get("variants"), dict):
        for name, spec in metadata["variants"].items():
            for hardware_name in (spec.get("supported_hardware") or []) if isinstance(spec, dict) else []:
                if hardware_name.startswith("ascend_") and status.get(hardware_name) in ("verified", "supported"):
                    supported.setdefault(hardware_name, []).append(name)
        for hardware_name, names in supported.items():
            defaults.setdefault(hardware_name, "default" if "default" in names else names[0])
    available = [
        name
        for name in HARDWARE_PREFERENCE
        if status.get(name) in ("verified", "supported") and (supported.get(name) or name in defaults)
    ]
    if not available:
        raise RecipeSmokeError("Recipe preview declares no supported Ascend hardware with variants.")
    hardware = meta.get("default_hardware") if meta.get("default_hardware") in available else available[0]
    variants = list(supported.get(hardware) or [])
    variant = defaults.get(hardware) or ("default" if "default" in variants or not variants else variants[0])
    if variants and variant not in variants:
        variant = variants[0]
    if not IDENTIFIER_RE.fullmatch(hardware) or not IDENTIFIER_RE.fullmatch(variant):
        raise RecipeSmokeError("Invalid hardware or variant identifier.")
    return hardware, variant


def _int_flag(argv: list[str], names: tuple[str, ...]) -> int:
    seen = None
    for index, arg in enumerate(argv):
        flag, _, inline = arg.replace("_", "-").partition("=") if arg.startswith("--") else ("", "", "")
        if flag in names:
            value = inline or (argv[index + 1] if index + 1 < len(argv) else "")
            try:
                result = int(value)
            except ValueError:
                raise RecipeSmokeError(f"Recipe flag {flag} must be an integer.") from None
            if result <= 0:
                raise RecipeSmokeError(f"Recipe flag {flag} must be positive.")
            if seen is not None and seen != result:
                raise RecipeSmokeError(f"Conflicting values for {flag}; /ci recipe is single-node only.")
            seen = result
    return seen or 1


def required_device_count(argv: list[str]) -> int:
    normalized = [a.replace("_", "-") if a.startswith("--") else a for a in argv]
    if _int_flag(argv, ("--nnodes",)) != 1 or any(
        a.startswith(("--data-parallel-address", "--node-rank", "--headless")) for a in normalized
    ):
        raise RecipeSmokeError("Recipe launch uses a remote topology flag; /ci recipe is single-node only.")
    count = _int_flag(argv, ("--tensor-parallel-size",)) * _int_flag(
        argv, ("--data-parallel-size-local", "--data-parallel-size")
    )
    return (
        count * _int_flag(argv, ("--pipeline-parallel-size",)) * _int_flag(argv, ("--prefill-context-parallel-size",))
    )


def runner_for(hardware: str, required_npus: int) -> tuple[str, str]:
    family = RUNNER_FAMILIES.get(hardware)
    if family is None:
        raise RecipeSmokeError(f"/ci recipe does not support hardware {hardware!r}.")
    chip, runners = family
    for size in sorted(runners):
        if size >= required_npus:
            return runners[size], chip
    raise RecipeSmokeError(f"Recipe needs {required_npus} NPUs on {hardware}, exceeding /ci recipe runner pools.")


def validate_render(render: dict[str, Any], hf_id: str, hardware: str, variant: str) -> list[str]:
    if render.get("hf_id") != hf_id or render.get("hardware") != hardware or render.get("variant") != variant:
        raise RecipeSmokeError("Recipe render identity does not match the requested Recipe/hardware/variant.")
    if render.get("deploy_type") != "single_node" or render.get("node_count") != 1:
        raise RecipeSmokeError(
            "/ci recipe supports only single_node Recipes; use /ci nightly <case> for PD/multi-node."
        )
    selection = render.get("selection")
    if not isinstance(selection, dict) or selection.get("adjusted") or selection.get("pd"):
        raise RecipeSmokeError("Recipe preview selection adjusted or chose PD; refusing fallback configuration.")
    if selection.get("hardware") != hardware or selection.get("variant") != variant:
        raise RecipeSmokeError("Recipe preview selection does not match requested hardware/variant.")
    argv, env = render.get("argv"), render.get("env")
    if (
        not isinstance(argv, list)
        or len(argv) < 3
        or argv[:2] != ["vllm", "serve"]
        or not all(isinstance(a, str) and len(a) <= 8192 and "\n" not in a and "\x00" not in a for a in argv)
        or not isinstance(env, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        raise RecipeSmokeError("Malformed Recipe render launch.")
    required = required_device_count(argv)
    visible = env.get("ASCEND_RT_VISIBLE_DEVICES")
    if isinstance(visible, str) and re.fullmatch(r"\d+(,\d+)*", visible.strip()) and len(visible.split(",")) < required:
        raise RecipeSmokeError(f"ASCEND_RT_VISIBLE_DEVICES exposes fewer than the {required} NPUs this Recipe needs.")
    return argv


def _source_commit(obj: dict[str, Any], source: str) -> str | None:
    """Prefer the configured overlay over a generic renderer revision."""
    origin, preview = obj.get("source"), obj.get("preview")
    candidates = []
    if isinstance(origin, dict):
        candidates.extend(
            item.get("sha")
            for item in origin.get("overlays") or []
            if isinstance(item, dict) and item.get("source") == source
        )
    candidates.extend(obj.get(k) for k in ("preview_commit", "preview_sha", "commit", "revision", "git_sha"))
    if isinstance(origin, dict):
        candidates.append(origin.get("sha"))
    if isinstance(preview, dict):
        candidates.append(preview.get("sha"))
    return next((s.lower() for s in candidates if isinstance(s, str) and SHA_RE.fullmatch(s.lower())), None)


def _sha_matches(candidate: str, expected: str) -> bool:
    candidate, expected = candidate.lower(), expected.lower()
    return (
        len(candidate) >= 7
        and len(expected) >= 7
        and (candidate.startswith(expected) or expected.startswith(candidate))
    )


def build_probe_spec(identity: dict[str, Any], render: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    hardware = identity["hardware"]
    argv = validate_render(render, identity["recipe_id"], hardware, identity["variant"])
    runner, chip = runner_for(hardware, required_device_count(argv))
    spec = {
        **identity,
        "model": argv[2],
        "serve_args": nightly_recipe.sit_server_args(argv[3:]),
        "env": dict(render["env"]),
        "smoke": {"prompt": PROMPT, "max_tokens": MAX_TOKENS, "curl_timeout_seconds": CURL_TIMEOUT},
    }
    return spec, runner, chip


def _run_url(repo: str) -> str:
    run_id = _env("GITHUB_RUN_ID")
    return f"{_env('GITHUB_SERVER_URL') or 'https://github.com'}/{repo}/actions/runs/{run_id}" if run_id else ""


def _recipe_alert(
    repo: str,
    pr_number: int,
    level: str,
    title: str,
    request: dict[str, Any],
    *,
    handler: bool = False,
    run_url: str = "",
    error: str = "",
    note: str = "",
) -> str:
    """Render only the visible part. The command and smoke run have different IDs."""
    root = f"{_env('GITHUB_SERVER_URL') or 'https://github.com'}/{repo}"
    lines = ["***", f"> [!{level}]", f"> **🤖 vLLM Ascend Bot** · `/ci recipe` {title}"]
    if head := request.get("head_sha"):
        lines.append(f"> - **Commit**: `{head}`")
    scope = "single-node Recipe smoke"
    if model := request.get("recipe_id"):
        scope += f" · `{model}`"
    if request.get("hardware") and request.get("variant"):
        scope += f" · `{request['hardware']}` / `{request['variant']}`"
    lines.append(f"> - **Scopes**: {scope}")
    if request.get("preview_repo") and request.get("preview_pr") and request.get("preview_commit"):
        preview = f"{request['preview_repo']}#{request['preview_pr']}"
        lines.append(f"> - **Preview**: `{preview}` at `{request['preview_commit']}`")
    if request_id := request.get("request_id"):
        lines.append(f"> - **Request**: `{request_id}`")
    if error:
        # Diagnostics may include user input. Keep them inside one inline code span.
        message = " ".join(error.splitlines())
        fence = "`" * (1 + max(map(len, re.findall(r"`+", message)), default=0))
        lines.append(f"> - **Reason**: {fence} {message} {fence}")
    if note:
        lines.append(f"> - **Status**: {note}")
    progress = [f"[PR checks]({root}/pull/{pr_number}/checks)"]
    if handler:
        run_url = _run_url(repo)
    if re.fullmatch(rf"{re.escape(root)}/actions/runs/[1-9][0-9]*", run_url):
        label = "View command run" if handler else "View workflow run"
        progress.insert(0, f"[{label}]({run_url})")
    lines.append("> - **Progress**: " + " · ".join(progress))
    return "\n".join(lines)


def state_comment_body(meta: dict[str, Any], visible: str) -> str:
    meta_line = json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "\n".join([STATE_MARKER, f"{STATE_META_PREFIX}{meta_line}{STATE_META_SUFFIX}", "", visible.rstrip()])


def _write_state(
    repo: str, pr_number: int, token: str, meta: dict[str, Any], visible: str, comment_id: int | None
) -> None:
    body = state_comment_body(meta, visible)
    if comment_id is None:
        _gh_ok("POST", f"/repos/{repo}/issues/{pr_number}/comments", token, {"body": body})
    else:
        _gh_ok("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", token, {"body": body})


def _fetch_pull(repo: str, pr_number: int, token: str) -> dict[str, Any]:
    pull = _gh_ok("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if not isinstance(pull, dict) or pull.get("state") != "open" or (pull.get("base") or {}).get("ref") != "main":
        raise RecipeSmokeError(f"Pull request #{pr_number} must be an open PR targeting main.")
    head = (pull.get("head") or {}).get("sha")
    if not isinstance(head, str) or not head:
        raise RecipeSmokeError(f"Pull request #{pr_number} has no head SHA.")
    _sha(head, "PR head SHA")
    return pull


def _register(repo: str, token: str, pull: dict[str, Any], request_id: str, comment_id: int) -> bool:
    pr_number, head = int(pull["number"]), pull["head"]["sha"].lower()
    state_id, meta = labels.fetch_recipe_state(repo, token, pr_number)
    meta = meta or {"repo": repo, "pr_number": pr_number, "scopes": {}}
    previous = meta.get("request") or {}
    old_comment = previous.get("comment_id")
    if isinstance(old_comment, int) and (
        old_comment > comment_id or (old_comment == comment_id and previous.get("head_sha") != head)
    ):
        print("Ignoring stale /ci recipe comment. Re-comment to test a new head.")
        return False
    meta["request"] = {"request_id": request_id, "comment_id": comment_id, "head_sha": head, "state": "queued"}
    visible = _recipe_alert(
        repo,
        pr_number,
        "NOTE",
        "queued",
        meta["request"],
        handler=True,
        note=f"Pending verification under `{RECIPE_LABEL}`.",
    )
    _write_state(repo, pr_number, token, meta, visible, state_id)
    labels.add_label(repo, token, pr_number, RECIPE_LABEL)
    # repository_dispatch requires contents:write, unlike the state comment.
    error = labels.nudge_gate(repo, _env("DISPATCH_TOKEN") or token, pull)
    if error:
        raise RecipeSmokeError(f"Could not request ci-gate re-evaluation: {error}")
    return True


def _comment(repo: str, pr_number: int, comment_id: int, token: str, body: str, reaction: str) -> None:
    _gh_ok("POST", f"/repos/{repo}/issues/{pr_number}/comments", token, {"body": body})
    with contextlib.suppress(RecipeSmokeError):
        _gh("POST", f"/repos/{repo}/issues/comments/{comment_id}/reactions", token, {"content": reaction})


def cmd_handle(flags: dict[str, str]) -> int:
    repo, token = _repo(), _env("GH_TOKEN")
    dispatch_token = _env("DISPATCH_TOKEN") or token
    pr_number, comment_id = int(flags.get("pr", "0")), int(flags.get("comment", "0"))
    actor, payload_repo, args = flags.get("actor", ""), flags.get("payload-repo", ""), flags.get("args", "").strip()
    if payload_repo != repo or pr_number <= 0 or comment_id <= 0:
        raise RecipeSmokeError("Dispatch payload does not match this repository/PR/comment.")
    rejection = "rejected"
    request: dict[str, Any] = {}
    try:
        comment = _gh_ok("GET", f"/repos/{repo}/issues/comments/{comment_id}", token)
        user = comment.get("user") or {}
        if (user.get("login") or "").lower() != actor.lower() or user.get("type") != "User":
            raise RecipeSmokeError("Live comment author does not match the dispatch payload.")
        words = next((line for line in comment.get("body", "").splitlines() if line.strip()), "").split(maxsplit=2)
        if comment.get("issue_url") != f"{labels.API_ROOT}/repos/{repo}/issues/{pr_number}":
            raise RecipeSmokeError("Trigger comment belongs to another PR.")
        if [word.lower() for word in words[:2]] != ["/ci", "recipe"] or (
            words[2].strip() if len(words) > 2 else ""
        ) != args:
            raise RecipeSmokeError("Live /ci recipe command does not match the dispatch payload.")
        pull = _fetch_pull(repo, pr_number, token)
        request["head_sha"] = pull["head"]["sha"]
        if (user.get("login") or "").lower() != ((pull.get("user") or {}).get("login") or "").lower():
            permission = _gh("GET", f"/repos/{repo}/collaborators/{user['login']}/permission", token)[1] or {}
            role, legacy = (
                str(permission.get("role_name") or "").lower(),
                str(permission.get("permission") or "").lower(),
            )
            if role not in ("triage", "write", "maintain", "admin") and legacy not in ("write", "admin"):
                rejection = "permission denied"
                raise RecipeSmokeError("Only the PR author or users with triage+ permission can trigger `/ci recipe`.")
        # Validate arguments and the preview URL before writing state, labels
        # or dispatching Recipe-Smoke, so an invalid request has no side effects.
        parsed = _validate_request_args(args, _source(), repo)
    except RecipeSmokeError as error:
        with contextlib.suppress(RecipeSmokeError):
            body = _recipe_alert(repo, pr_number, "CAUTION", rejection, request, handler=True, error=str(error))
            _comment(repo, pr_number, comment_id, token, body, "confused")
        raise
    request_id = f"comment-{comment_id}"
    if not _register(repo, token, pull, request_id, comment_id):
        return 0
    request.update(request_id=request_id, recipe_id=parsed["recipe"])
    inputs = {
        "pr_number": str(pr_number),
        "head_sha": pull["head"]["sha"],
        "request_id": request_id,
        "comment_id": str(comment_id),
    }
    if args:
        inputs["command_args"] = args
    status, _ = _gh(
        "POST",
        f"/repos/{repo}/actions/workflows/recipe_smoke.yaml/dispatches",
        dispatch_token,
        {"ref": "main", "inputs": inputs},
    )
    if status != 204:
        with contextlib.suppress(RecipeSmokeError):
            record_result(
                repo, token, pr_number, request_id, comment_id, "failure", error=f"workflow dispatch HTTP {status}"
            )
        body = _recipe_alert(
            repo,
            pr_number,
            "CAUTION",
            "dispatch failed",
            request,
            handler=True,
            error=f"workflow dispatch HTTP {status}",
            note=f"`{RECIPE_LABEL}` remains set.",
        )
        _comment(repo, pr_number, comment_id, token, body, "confused")
        return 1
    body = _recipe_alert(
        repo,
        pr_number,
        "NOTE",
        "accepted",
        request,
        handler=True,
        note="Recipe-Smoke queued. Follow the bot state comment for the smoke run.",
    )
    _comment(repo, pr_number, comment_id, token, body, "rocket")
    return 0


def _registered_request(repo: str, token: str, pr_number: int, head: str, request_id: str, comment_id: int):
    if _fetch_pull(repo, pr_number, token)["head"]["sha"].lower() != head:
        raise RecipeSmokeError("PR head moved after the trigger. Re-comment /ci recipe.")
    state_id, meta = labels.fetch_recipe_state(repo, token, pr_number)
    request = (meta or {}).get("request") or {}
    identity = request.get("request_id"), request.get("comment_id"), request.get("head_sha")
    if identity != (request_id, comment_id, head):
        raise RecipeSmokeError("Unregistered or superseded Recipe request.")
    return state_id, meta


def cmd_resolve(flags: dict[str, str]) -> int:
    repo, token = _repo(), _env("GH_TOKEN")
    pr_number, comment_id = int(os.environ["PR_NUMBER"]), int(os.environ["COMMENT_ID"])
    head_sha = _sha(os.environ["HEAD_SHA"], "requested head SHA")
    request_id = os.environ["REQUEST_ID"]
    if request_id != f"comment-{comment_id}":
        raise RecipeSmokeError(f"Invalid request id: {request_id!r}")
    source = _source()
    parsed = _validate_request_args(os.environ.get("COMMAND_ARGS", ""), source, repo)
    _registered_request(repo, token, pr_number, head_sha, request_id, comment_id)
    preview_repo = str(parsed["preview_repo"] or _env("RECIPES_PREVIEW_REPO") or repo)
    if not REPO_RE.fullmatch(preview_repo):
        raise RecipeSmokeError(f"Invalid preview repo: {preview_repo!r}.")
    if parsed["preview_url"]:
        preview_url, preview_pr = _check_preview_url(str(parsed["preview_url"]), source)
    else:
        preview_pr = parsed["recipe_pr"] or pr_number
        if preview_repo != repo and parsed["recipe_pr"] is None:
            raise RecipeSmokeError("--preview-repo requires --recipe-pr <upstream PR>.")
        preview_url = _preview_url(source, preview_pr)
        _check_preview_url(preview_url, source)
    mirror = preview_repo != repo
    same_pr = not mirror and preview_pr == pr_number
    expected_commit = head_sha if same_pr else _preview_head(preview_repo, preview_pr, token)
    hf_id = parsed["recipe"]
    files = _fetch_pr_files(repo, pr_number, token) if mirror or not hf_id else []
    if mirror:
        local = _recipe_fingerprint(files)
        remote = _fetch_pr_files(preview_repo, preview_pr, token, mirror=True)
        if not local or local != _recipe_fingerprint(remote):
            raise RecipeSmokeError(
                f"Recipe changes in {repo}#{pr_number} do not match mirror {preview_repo}#{preview_pr}; sync both PRs."
            )
    if hf_id is None:
        recipes = _changed_recipes(files)
        if not recipes:
            raise RecipeSmokeError("PR changes no existing Recipe YAML; pass --recipe <hf_id>.")
        if len(recipes) > 1:
            raise RecipeSmokeError(
                f"PR changes multiple Recipes ({', '.join(recipes)}); re-comment with --recipe <hf_id>."
            )
        hf_id = recipes[0]
    render, hardware, variant, preview_commit = _wait_preview(preview_url, hf_id, expected_commit, source)
    # The preview can take minutes. Never reuse a pre-wait state snapshot.
    if not same_pr and _preview_head(preview_repo, preview_pr, token) != expected_commit:
        raise RecipeSmokeError("Preview PR head changed while waiting. Re-comment /ci recipe.")
    state_id, meta = _registered_request(repo, token, pr_number, head_sha, request_id, comment_id)
    identity = {
        "request_id": request_id,
        "comment_id": comment_id,
        "head_sha": head_sha,
        "recipe_id": hf_id,
        "hardware": hardware,
        "variant": variant,
        "preview_repo": preview_repo,
        "preview_pr": preview_pr,
        "preview_url": preview_url,
        "preview_commit": preview_commit,
    }
    spec, runner, chip = build_probe_spec(
        {"repo": repo, "pr_number": pr_number, "preview_source": source, **identity}, render
    )
    outputs = {
        "spec_b64": base64.b64encode(
            json.dumps(spec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii"),
        "runner": runner,
        "chip": chip,
    }
    if len(outputs["spec_b64"]) > 48_000:
        raise RecipeSmokeError("Encoded Recipe smoke spec is too large.")
    if flags.get("github-output"):
        with open(flags["github-output"], "a", encoding="utf-8") as handle:
            for key, value in outputs.items():
                handle.write(f"{key}={value}\n")
    meta["request"] = {**identity, "state": "prepared"}
    visible = _recipe_alert(repo, pr_number, "NOTE", "prepared", meta["request"], run_url=_run_url(repo))
    _write_state(repo, pr_number, token, meta, visible, state_id)
    print(f"Resolved {hf_id} ({hardware}/{variant}) preview PR #{preview_pr} commit={preview_commit[:12]} -> {runner}.")
    return 0


def _fallback_failure_error(request: dict[str, Any]) -> str:
    previous = str(request.get("error") or "").strip()
    if previous:
        return previous
    if request.get("state") == "queued":
        return "Recipe-Smoke prepare failed before resolving the preview; see workflow logs"
    return "Recipe-Smoke smoke probe failed; see workflow logs"


def record_result(
    repo: str,
    token: str,
    pr_number: int,
    request_id: str,
    comment_id: int,
    result: str,
    *,
    run_url: str = "",
    error: str = "",
) -> int:
    if result == "cancelled":
        print("Recipe-Smoke run was cancelled/superseded; leaving state unchanged.")
        return 0
    error = (error or "").strip()
    state_id, meta = labels.fetch_recipe_state(repo, token, pr_number)
    request = (meta or {}).get("request") or {}
    if not meta or request.get("request_id") != request_id or request.get("comment_id") != comment_id:
        print(f"Report for unregistered or stale request {request_id}; skipping.")
        return 0
    head = _sha(request.get("head_sha", ""), "request head SHA")
    live_head = _fetch_pull(repo, pr_number, token)["head"]["sha"].lower()
    if live_head != head:
        request.update({"state": "stale", "error": f"PR head advanced to {live_head[:12]}; retrigger /ci recipe."})
        visible = _recipe_alert(repo, pr_number, "WARNING", "stale", request, run_url=run_url, error=request["error"])
        _write_state(repo, pr_number, token, meta, visible, state_id)
        return 0
    if result != "success" and not error:
        error = _fallback_failure_error(request)
    # Identity comes only from the registered prepare step, never from report flags.
    fields = {
        key: request.get(key)
        for key in ("hardware", "variant", "preview_repo", "preview_url", "preview_commit", "preview_pr")
    }
    fields["hf_id"] = request.get("recipe_id")
    complete = all((fields["hf_id"], fields["hardware"], fields["variant"], fields["preview_commit"]))
    if result == "success" and not complete:
        result, error = "failure", error or "smoke result is missing recipe/preview identity"
    scope = f"{fields['hf_id']}|{fields['hardware']}|{fields['variant']}" if complete else "_preflight"
    scopes = meta.setdefault("scopes", {})
    scopes[scope] = {"status": "success" if result == "success" else "failure", "head_sha": head, **fields}
    if result == "success":
        scopes.pop("_preflight", None)
    else:
        scopes[scope]["error"] = error
    request.update({"state": result, "error": error, "run_url": run_url})
    failed = sorted(k for k, v in meta["scopes"].items() if isinstance(v, dict) and v.get("status") == "failure")
    if result != "success":
        level, title = "CAUTION", "failed"
    elif failed:
        level, title = "WARNING", "passed for this scope"
    else:
        level, title = "TIP", "passed"
    note = "Check `ci-gate` for the merge verdict."
    if failed:
        unresolved = ", ".join(f"`{key}`" for key in failed)
        note = f"`{RECIPE_LABEL}` remains set. Unresolved scopes: {unresolved}."
    visible = _recipe_alert(repo, pr_number, level, title, request, run_url=run_url, error=error, note=note)
    _write_state(repo, pr_number, token, meta, visible, state_id)
    print(f"Recorded /ci recipe result {result} for request {request_id} scope={scope}.")
    return 0


def _record_prepare_failure(error: str) -> None:
    """Write a resolve failure to the PR state comment.

    A failed GitHub Actions job does not export its outputs, so the always()
    report job cannot rely on needs.prepare.outputs.error. Recording the real
    error in the shared state comment here keeps it visible on the PR.
    """
    try:
        repo, token = _repo(), _env("GH_TOKEN")
        pr_number = int(os.environ["PR_NUMBER"])
        comment_id = int(os.environ["COMMENT_ID"])
        request_id = os.environ["REQUEST_ID"]
    except (KeyError, ValueError, RecipeSmokeError):
        return
    with contextlib.suppress(
        RecipeSmokeError, RuntimeError, ValueError, KeyError, TypeError, http.client.HTTPException, OSError
    ):
        record_result(repo, token, pr_number, request_id, comment_id, "failure", run_url=_run_url(repo), error=error)


def cmd_report(flags: dict[str, str]) -> int:
    return record_result(
        _repo(),
        _env("GH_TOKEN"),
        int(flags.get("pr-number", "0")),
        flags.get("request-id", ""),
        int(flags.get("comment-id", "0")),
        flags.get("result", ""),
        run_url=flags.get("run-url", ""),
        error=flags.get("error", ""),
    )


def _probe_server_argv(spec: dict[str, Any], port: int) -> tuple[list[str], dict[str, str]]:
    raw_env = spec.get("env") or {}
    if not isinstance(raw_env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()):
        raise RecipeSmokeError("Smoke spec env must map strings to strings.")
    env = nightly_recipe.expand_env_references(raw_env)
    env["SERVER_PORT"] = str(port)
    # Match the Nightly single-node default so HuggingFace-only recipes do not
    # stall on downloads in the China NPU runner network; a recipe can override.
    env.setdefault("VLLM_USE_MODELSCOPE", "True")
    serve_args = spec.get("serve_args")
    if not isinstance(serve_args, list) or not all(isinstance(a, str) for a in serve_args):
        raise RecipeSmokeError("Smoke spec serve_args must be a list of strings.")
    argv = ["vllm", "serve", str(spec["model"])]
    argv += [PLACEHOLDER_RE.sub(lambda m: str(env.get(m.group(1) or m.group(2), m.group(0))), a) for a in serve_args]
    if "--port" not in argv:
        argv += ["--port", str(port)]
    process_env = os.environ.copy()
    process_env["VLLM_WORKER_MULTIPROC_METHOD"] = process_env.get("VLLM_WORKER_MULTIPROC_METHOD", "spawn")
    process_env.update(env)
    return argv, process_env


def _wait_health(proc: subprocess.Popen, port: int, timeout: float, poll_interval: float) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline, last = time.monotonic() + timeout, ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RecipeSmokeError(f"vllm serve exited before /health became ready (exit {proc.returncode}).")
        try:
            with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/health"), timeout=5) as resp:
                if resp.status == 200:
                    return
                last = f"HTTP {resp.status}"
        except urllib.error.HTTPError as error:
            last = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last = str(error)
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    raise RecipeSmokeError(f"/health did not return HTTP 200 within {timeout}s (last: {last}).")


def validate_smoke_response(stdout: str) -> str:
    body, sep, status_text = stdout.rpartition("\n")
    if not sep:
        raise RecipeSmokeError(f"curl smoke request produced no HTTP status: {stdout[:500]}")
    try:
        status = int(status_text.strip())
    except ValueError:
        raise RecipeSmokeError(f"curl smoke request produced an invalid HTTP status: {status_text!r}") from None
    if status != 200:
        raise RecipeSmokeError(f"curl smoke request failed with HTTP {status}: {body[:500]}")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise RecipeSmokeError(f"curl smoke response is not a JSON object: {body[:500]}") from None
    if not isinstance(payload, dict):
        raise RecipeSmokeError(f"curl smoke response is not a JSON object: {body[:500]}")
    for choice in payload.get("choices") or []:
        message = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(message, dict):
            for key in ("content", "reasoning_content", "reasoning"):
                if isinstance(message.get(key), str) and message[key].strip():
                    return message[key].strip()
        if isinstance(choice, dict) and isinstance(choice.get("text"), str) and choice["text"].strip():
            return choice["text"].strip()
    raise RecipeSmokeError(f"curl smoke response returned empty text: {body[:500]}")


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=10)


def log_error_excerpt(text: str, limit: int = ERROR_EXCERPT_CHARS) -> str:
    """First traceback or ERROR excerpt, falling back to the log tail."""
    positions = [
        match.start() for pattern in (TRACEBACK_RE, ERROR_LOG_RE) if (match := pattern.search(text)) is not None
    ]
    if positions:
        start = min(positions)
        return text[start : start + limit].strip()
    return text[-limit:].strip()


def run_probe(
    spec: dict[str, Any],
    log_path: Path,
    startup_timeout: float = STARTUP_TIMEOUT,
    poll_interval: float = 2.0,
    curl_timeout: int = CURL_TIMEOUT,
) -> int:
    started, proc = time.monotonic(), None
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            argv, env = _probe_server_argv(spec, port)
            print(f"Starting Recipe server on {port}.", flush=True)
            proc = subprocess.Popen(argv, env=env, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
            _wait_health(proc, port, startup_timeout, poll_interval)
            smoke = spec.get("smoke") or {}
            payload = {
                "model": str(spec["model"]),
                "messages": [{"role": "user", "content": str(smoke.get("prompt") or PROMPT)}],
                "max_tokens": int(smoke.get("max_tokens") or MAX_TOKENS),
                "stream": False,
            }
            timeout = int(smoke.get("curl_timeout_seconds") or curl_timeout)
            command = [
                "curl",
                "--silent",
                "--show-error",
                "--noproxy",
                "*",
                "--max-time",
                str(timeout),
                "--write-out",
                "\n%{http_code}",
                "-H",
                "Content-Type: application/json",
                "-H",
                "Authorization: Bearer token-abc123",
                "--data-binary",
                json.dumps(payload, ensure_ascii=False),
                f"http://127.0.0.1:{port}/v1/chat/completions",
            ]
            completed = subprocess.run(command, capture_output=True, timeout=timeout + 15, check=False)
            stdout = completed.stdout.decode("utf-8", errors="replace")
            stderr = completed.stderr.decode("utf-8", errors="replace")
            if completed.returncode != 0:
                raise RecipeSmokeError(
                    f"curl smoke request failed (exit {completed.returncode}): {stderr.strip() or stdout[:500]}"
                )
            text = validate_smoke_response(stdout)
            print(
                f"Recipe smoke request succeeded (HTTP 200, {len(text)} chars, {time.monotonic() - started:.1f}s).",
                flush=True,
            )
            return 0
        except (RecipeSmokeError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as error:
            print(f"::error::{error}", file=sys.stderr, flush=True)
            log_text = ""
            with contextlib.suppress(OSError):
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            excerpt = log_error_excerpt(log_text) if log_text else ""
            tail = log_text[-ERROR_EXCERPT_CHARS:].strip() if log_text else ""
            if excerpt:
                print(f"--- error excerpt from {log_path} ---\n{excerpt}", file=sys.stderr, flush=True)
            if tail and tail != excerpt:
                print(f"--- last {len(tail)} chars of {log_path} ---\n{tail}", file=sys.stderr, flush=True)
            with contextlib.suppress(OSError):
                summary = [f"error: {error}"]
                if excerpt:
                    summary.append(f"error excerpt from {log_path}:\n{excerpt}")
                log_path.with_name("probe-error.log").write_text("\n\n".join(summary) + "\n", encoding="utf-8")
            return 1
        finally:
            if proc is not None:
                _stop(proc)


def cmd_probe(flags: dict[str, str]) -> int:
    spec = json.loads(Path(flags.get("spec-file", "")).read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise RecipeSmokeError("Recipe smoke spec is not a JSON object.")
    return run_probe(spec, Path(flags.get("log-file", "")))


COMMANDS = {"handle": cmd_handle, "resolve": cmd_resolve, "probe": cmd_probe, "report": cmd_report}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        command, flags = _flags(argv)
        if command not in COMMANDS:
            raise RecipeSmokeError(f"Unknown subcommand {command!r}.")
        return int(COMMANDS[command](flags))
    except (
        RecipeSmokeError,
        RuntimeError,
        http.client.HTTPException,
        OSError,
        KeyError,
        ValueError,
        TypeError,
    ) as error:
        print(f"::error::{error}", file=sys.stderr)
        for index, token in enumerate(argv[:-1]):
            if token == "--github-output":
                with open(argv[index + 1], "a", encoding="utf-8") as handle:
                    handle.write(f"error={str(error).replace(chr(10), ' ')[:500]}\n")
        if argv and argv[0] == "resolve":
            _record_prepare_failure(str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
