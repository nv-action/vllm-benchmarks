#!/usr/bin/env python3
"""Register, resolve and report the lightweight /ci recipe preview smoke gate."""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import nightly_result_label
import recipe_common

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
PREVIEW_URL_TEMPLATE = "https://vllm-recipes-git-preview-{source}-pr-{pr}-inferact-inc.vercel.app"
PREVIEW_HOST_RE = re.compile(
    r"^vllm-recipes-git-preview-([a-z0-9][a-z0-9-]*)-pr-([1-9][0-9]*)-inferact-inc\.vercel\.app$"
)
SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
HF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
RECIPE_FILE_RE = re.compile(r"^recipes/(?:overlays|models)/([^/]+)/([^/]+)\.ya?ml$")
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
STATE_MARKER = "<!-- recipe-smoke-state:vllm-ascend -->"
STATE_META_PREFIX = "<!-- recipe-smoke-meta:"
STATE_META_SUFFIX = " -->"
BOT_LOGIN = "github-actions[bot]"
RECIPE_LABEL = "recipe-failure"
LABEL_COLOR = "d73a4a"
LABEL_DESCRIPTION = (
    "A PR-triggered /ci recipe run failed, is pending verification, or was cancelled, timed out, or failed to start."
)
MAX_JSON_BYTES = 2_000_000
MAX_COMMAND_ARGS = 512
MAX_SPEC_CHARS = 48_000
SMOKE_PROMPT = "你好"
SMOKE_MAX_TOKENS = 16
CURL_TIMEOUT = 120
OPTION_KEYS = {
    "--recipe": "recipe",
    "--hardware": "hardware",
    "--variant": "variant",
    "--preview-url": "preview_url",
    "--recipe-pr": "recipe_pr",
}
HARDWARE_PREFERENCE = (
    "ascend_910b",
    "ascend_910c",
    "ascend_950dt",
    "ascend_950pr",
    "ascend_950dt_8x",
    "ascend_950pr_8x",
)
RUNNER_FAMILIES = {
    "ascend_910b": {
        "chip": "a2",
        "runners": {
            1: "linux-aarch64-a2b3-1",
            2: "linux-aarch64-a2b3-2",
            4: "linux-aarch64-a2b3-4",
            8: "linux-aarch64-a2b3-8",
        },
    },
    "ascend_910c": {
        "chip": "a3",
        "runners": {
            2: "linux-aarch64-a3-800i-2",
            4: "linux-aarch64-a3-800i-4",
            8: "linux-aarch64-a3-800i-8",
            16: "linux-aarch64-a3-800i-16",
        },
    },
    "ascend_950dt": {"chip": "a5", "runners": {2: "linux-aarch64-a5-fed-2", 8: "linux-aarch64-a5-8"}},
}
for _name in ("ascend_950pr", "ascend_950dt_8x", "ascend_950pr_8x"):
    RUNNER_FAMILIES[_name] = RUNNER_FAMILIES["ascend_950dt"]


class RecipeSmokeError(Exception):
    pass


def validate_repo(repo: str) -> str:
    if not REPO_RE.fullmatch(repo):
        raise RecipeSmokeError(f"Invalid repository name: {repo!r}")
    return repo


def validate_sha(value: str, what: str = "SHA") -> str:
    normalized = value.strip().lower()
    if not SHA_RE.fullmatch(normalized):
        raise RecipeSmokeError(f"Invalid {what}: {value!r}")
    return normalized


def validate_request_id(value: str) -> str:
    if not REQUEST_ID_RE.fullmatch(value):
        raise RecipeSmokeError(f"Invalid request id: {value!r}")
    return value


def normalize_hf_id(value: str) -> str:
    hf_id = value.strip()
    if not HF_ID_RE.fullmatch(hf_id) or ".." in hf_id.split("/"):
        raise RecipeSmokeError(f"Invalid Recipe id {value!r}; expected '<org>/<model>'.")
    return hf_id


def preview_source() -> str:
    source = (os.environ.get("RECIPES_PREVIEW_SOURCE") or "vllm-ascend").strip().lower()
    if not SOURCE_RE.fullmatch(source):
        raise RecipeSmokeError(f"Invalid RECIPES_PREVIEW_SOURCE: {source!r}")
    return source


def default_preview_url(source: str, preview_pr: int) -> str:
    if preview_pr <= 0:
        raise RecipeSmokeError(f"Invalid preview PR number: {preview_pr}")
    return PREVIEW_URL_TEMPLATE.format(source=source, pr=preview_pr)


def validate_preview_url(url: str, source: str) -> tuple[str, int]:
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError as error:
        raise RecipeSmokeError(f"--preview-url is malformed ({error}).") from None
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or port is not None
    ):
        raise RecipeSmokeError("--preview-url must be an https origin without path, query, userinfo or port.")
    host = (parsed.hostname or "").lower()
    match = PREVIEW_HOST_RE.fullmatch(host)
    if match is None or match.group(1) != source:
        raise RecipeSmokeError(
            f"--preview-url must be a Recipes PR preview for source {source!r}; production recipes.vllm.ai is rejected."
        )
    return f"https://{host}", int(match.group(2))


def parse_command_args(raw: str) -> dict[str, Any]:
    raw = (raw or "").strip()
    if len(raw) > MAX_COMMAND_ARGS:
        raise RecipeSmokeError(f"/ci recipe arguments are too long (max {MAX_COMMAND_ARGS}).")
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
        key = OPTION_KEYS.get(flag)
        if key is None:
            raise RecipeSmokeError(f"Unknown /ci recipe argument {flag!r}.")
        if equals:
            value = inline
        else:
            index += 1
            value = tokens[index] if index < len(tokens) else ""
        if not value or value.startswith("--"):
            raise RecipeSmokeError(f"{flag} requires a value.")
        if parsed[key] is not None:
            raise RecipeSmokeError(f"{flag} was provided more than once.")
        parsed[key] = value
        index += 1
    if parsed["recipe"] is not None:
        parsed["recipe"] = normalize_hf_id(str(parsed["recipe"]))
    if parsed["recipe_pr"] is not None:
        try:
            parsed["recipe_pr"] = int(str(parsed["recipe_pr"]))
        except ValueError:
            raise RecipeSmokeError(f"--recipe-pr must be a positive integer, got {parsed['recipe_pr']!r}.") from None
        if parsed["recipe_pr"] <= 0:
            raise RecipeSmokeError(f"--recipe-pr must be a positive integer, got {parsed['recipe_pr']}.")
    for key in ("hardware", "variant"):
        if parsed[key] is not None and not IDENTIFIER_RE.fullmatch(str(parsed[key])):
            raise RecipeSmokeError(f"Invalid --{key} value {parsed[key]!r}.")
    return parsed


def recipe_ids_from_changed_files(files: list[dict[str, Any]]) -> list[str]:
    ids = set()
    for item in files:
        if not isinstance(item, dict) or item.get("status") == "removed":
            continue
        match = RECIPE_FILE_RE.fullmatch(str(item.get("filename") or ""))
        if match and not match.group(2).startswith("recipe-overlay-template"):
            ids.add(normalize_hf_id(f"{match.group(1)}/{match.group(2)}"))
    return sorted(ids)


def _gh(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": API_VERSION,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"{API_ROOT}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b"null")
        except json.JSONDecodeError:
            return error.code, None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RecipeSmokeError(f"GitHub API {method} {path} failed: {error}") from None


def _gh_ok(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> Any:
    status, data = _gh(method, path, token, payload)
    if status >= 300:
        raise RecipeSmokeError(f"GitHub API {method} {path} failed with HTTP {status}.")
    return data


def fetch_pr_files(repo: str, pr_number: int, token: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for page in range(1, 11):
        batch = _gh_ok("GET", f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}", token)
        if not isinstance(batch, list):
            raise RecipeSmokeError(f"Unexpected pull request file list for PR #{pr_number}.")
        files.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            return files
    raise RecipeSmokeError(f"PR #{pr_number} changes too many files to infer Recipes; pass --recipe <hf_id>.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def fetch_json(url: str, timeout: int = 20) -> dict[str, Any]:
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "vllm-ascend-recipe-smoke"}
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise RecipeSmokeError(f"Recipe preview returned HTTP {response.status} for {url}.")
            if response.geturl() != url:
                raise RecipeSmokeError(
                    f"Recipe preview changed URL to {response.geturl()}; refusing redirect/origin change."
                )
            raw = response.read(MAX_JSON_BYTES + 1)
    except urllib.error.HTTPError as error:
        hint = "redirect; redirects are refused" if 300 <= error.code < 400 else "preview may not be ready"
        raise RecipeSmokeError(f"Recipe preview returned HTTP {error.code} for {url} ({hint}).") from None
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


def metadata_url(preview_base: str, hf_id: str) -> str:
    return f"{preview_base.rstrip('/')}/{urllib.parse.quote(hf_id, safe='/')}.json"


def render_url(preview_base: str, hf_id: str, hardware: str, variant: str) -> str:
    return recipe_common.recipe_url({"hf_id": hf_id, "hardware": hardware, "variant": variant}, site=preview_base)


def _variant_catalog(
    metadata: dict[str, Any], meta: dict[str, Any]
) -> tuple[dict[str, list[str]], dict[str, str], dict[str, Any]]:
    hardware_status: dict[str, Any] = dict(meta.get("hardware") or {}) if isinstance(meta.get("hardware"), dict) else {}
    supported: dict[str, list[str]] = {}
    if isinstance(meta.get("supported_variants"), dict):
        for hw, names in meta["supported_variants"].items():
            if isinstance(hw, str) and isinstance(names, list):
                cleaned = [n for n in names if isinstance(n, str) and IDENTIFIER_RE.fullmatch(n)]
                if cleaned:
                    supported[hw] = cleaned
    defaults = (
        {
            hw: v
            for hw, v in (meta.get("default_variant") or {}).items()
            if isinstance(hw, str) and isinstance(v, str) and IDENTIFIER_RE.fullmatch(v)
        }
        if isinstance(meta.get("default_variant"), dict)
        else {}
    )
    derived: dict[str, list[str]] = {}
    if isinstance(metadata.get("variants"), dict):
        for name, spec in metadata["variants"].items():
            if not (isinstance(name, str) and IDENTIFIER_RE.fullmatch(name) and isinstance(spec, dict)):
                continue
            hws: list[str] = []
            if isinstance(spec.get("supported_hardware"), list):
                hws += [h for h in spec["supported_hardware"] if isinstance(h, str)]
            if isinstance(spec.get("hardware_overrides"), dict):
                hws += [h for h in spec["hardware_overrides"] if isinstance(h, str)]
            for hw in dict.fromkeys(hws):
                derived.setdefault(hw, []).append(name)
    for hw, names in derived.items():
        if not supported.get(hw):
            ordered = ["default"] if "default" in names else []
            ordered += [n for n in names if n not in ordered]
            supported[hw] = ordered
    rec = metadata.get("recommended_command") if isinstance(metadata.get("recommended_command"), dict) else {}
    for hw, names in supported.items():
        hardware_status.setdefault(hw, "supported")
        if hw not in defaults:
            if rec.get("hardware") == hw and rec.get("variant") in names:
                defaults[hw] = rec["variant"]
            else:
                defaults[hw] = "default" if "default" in names else names[0]
    return supported, defaults, hardware_status


def select_recipe_selection(
    metadata: dict[str, Any], hf_id: str, requested_hardware: str | None, requested_variant: str | None
) -> tuple[str, str]:
    if metadata.get("hf_id") != hf_id:
        raise RecipeSmokeError(f"Recipe preview metadata is for {metadata.get('hf_id')!r}, expected {hf_id!r}.")
    meta = metadata.get("meta")
    if not isinstance(meta, dict):
        raise RecipeSmokeError("Recipe preview metadata is missing 'meta'.")
    supported, defaults, hardware_status = _variant_catalog(metadata, meta)
    if not hardware_status:
        raise RecipeSmokeError("Recipe preview metadata is missing hardware information.")
    available = [
        hw
        for hw in HARDWARE_PREFERENCE
        if hardware_status.get(hw) in ("verified", "supported") and (supported.get(hw) or hw in defaults)
    ]
    if requested_hardware:
        if not requested_hardware.startswith("ascend_"):
            raise RecipeSmokeError(f"/ci recipe only supports Ascend hardware, got {requested_hardware!r}.")
        status = hardware_status.get(requested_hardware)
        if status is None:
            raise RecipeSmokeError(f"Recipe preview does not declare hardware {requested_hardware!r}.")
        if status == "unsupported":
            raise RecipeSmokeError(f"Recipe preview marks {requested_hardware!r} as unsupported.")
        if not (supported.get(requested_hardware) or requested_hardware in defaults):
            raise RecipeSmokeError(f"Recipe preview exposes no variants for hardware {requested_hardware!r}.")
        hardware = requested_hardware
    else:
        if not available:
            raise RecipeSmokeError("Recipe preview declares no supported Ascend hardware with variants.")
        preferred = meta.get("default_hardware")
        hardware = preferred if preferred in available else available[0]
    if not IDENTIFIER_RE.fullmatch(hardware):
        raise RecipeSmokeError(f"Invalid hardware identifier: {hardware!r}")
    variants = list(supported.get(hardware) or [])
    if requested_variant:
        if variants and requested_variant not in variants:
            raise RecipeSmokeError(
                f"Variant {requested_variant!r} is not offered for {hardware}; choices: {', '.join(variants)}."
            )
        if not variants and requested_variant != defaults.get(hardware):
            raise RecipeSmokeError(f"Variant {requested_variant!r} is not listed for {hardware}.")
        variant = requested_variant
    else:
        variant = defaults.get(hardware) or (
            "default" if "default" in variants else (variants[0] if variants else "default")
        )
    if not isinstance(variant, str) or not IDENTIFIER_RE.fullmatch(variant):
        raise RecipeSmokeError(f"Invalid variant identifier: {variant!r}")
    return hardware, variant


def _flag_values(argv: list[str], flags: tuple[str, ...]) -> list[str]:
    wanted = {f.replace("_", "-") for f in flags}
    values: list[str] = []
    index = 0
    while index < len(argv):
        flag, eq, inline = (argv[index].replace("_", "-") if argv[index].startswith("--") else argv[index]).partition(
            "="
        )
        if flag in wanted:
            if eq:
                value = inline
            else:
                if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                    raise RecipeSmokeError(f"Recipe flag {flag} requires a value.")
                index += 1
                value = argv[index]
            values.append(value)
        index += 1
    return values


def _flag_int(argv: list[str], flags: tuple[str, ...]) -> int:
    values = _flag_values(argv, flags)
    if not values:
        return 1
    if len(set(values)) != 1:
        raise RecipeSmokeError(f"Recipe launch sets conflicting values for {flags[0]}.")
    try:
        result = int(values[0])
    except ValueError:
        raise RecipeSmokeError(f"Recipe flag {flags[0]} must be an integer, got {values[0]!r}.") from None
    if result <= 0:
        raise RecipeSmokeError(f"Recipe flag {flags[0]} must be positive.")
    return result


REMOTE_FLAGS = (
    "--data-parallel-address",
    "--data-parallel-multi-port-external-lb",
    "--data-parallel-start-rank",
    "--node-rank",
    "--headless",
)


def required_device_count(argv: list[str]) -> int:
    normalized = [a.replace("_", "-") if a.startswith("--") else a for a in argv]
    for arg in normalized:
        if any(arg == flag or arg.startswith(f"{flag}=") for flag in REMOTE_FLAGS):
            raise RecipeSmokeError("Recipe launch uses a remote topology flag; /ci recipe is single-node only.")
    has_dp = any(a == "--data-parallel-size" or a.startswith("--data-parallel-size=") for a in normalized)
    has_local = any(
        a == "--data-parallel-size-local" or a.startswith("--data-parallel-size-local=") for a in normalized
    )
    if has_dp and has_local:
        raise RecipeSmokeError("Recipe launch sets both --data-parallel-size and --data-parallel-size-local.")
    return (
        _flag_int(argv, ("--tensor-parallel-size",))
        * _flag_int(argv, ("--data-parallel-size-local", "--data-parallel-size"))
        * _flag_int(argv, ("--pipeline-parallel-size",))
        * _flag_int(argv, ("--prefill-context-parallel-size",))
    )


def runner_for(hardware: str, required_npus: int) -> tuple[str, str]:
    family = RUNNER_FAMILIES.get(hardware)
    if family is None:
        raise RecipeSmokeError(f"/ci recipe does not support hardware {hardware!r}.")
    for size in sorted(family["runners"]):
        if size >= required_npus:
            return family["runners"][size], family["chip"]
    raise RecipeSmokeError(
        f"Recipe needs {required_npus} NPUs on {hardware}, exceeding /ci recipe runner pools; use /ci nightly <case>."
    )


def validate_render(render: dict[str, Any], hf_id: str, hardware: str, variant: str) -> list[str]:
    if render.get("hf_id") != hf_id or render.get("hardware") != hardware or render.get("variant") != variant:
        raise RecipeSmokeError("Recipe render identity does not match the requested Recipe/hardware/variant.")
    if render.get("deploy_type") != "single_node" or render.get("node_count") != 1:
        raise RecipeSmokeError(
            "/ci recipe supports only single_node Recipes; use /ci nightly <case> for PD/multi-node."
        )
    selection = render.get("selection")
    if not isinstance(selection, dict):
        raise RecipeSmokeError("Recipe preview is missing the selection object.")
    if selection.get("adjusted") or selection.get("pd"):
        raise RecipeSmokeError("Recipe preview adjusted selection or chose PD; refusing fallback configuration.")
    if selection.get("hardware") != hardware or selection.get("variant") != variant:
        raise RecipeSmokeError("Recipe preview selection does not match requested hardware/variant.")
    argv, env = render.get("argv"), render.get("env")
    if (
        not isinstance(argv, list)
        or len(argv) < 3
        or argv[:2] != ["vllm", "serve"]
        or not all(isinstance(arg, str) for arg in argv)
        or not isinstance(env, dict)
        or not all(isinstance(value, str) for value in env.values())
    ):
        raise RecipeSmokeError("Malformed Recipe render launch.")
    if len(argv) > 256 or any(len(a) > 8192 or any(c in a for c in "\x00\n\r") for a in argv):
        raise RecipeSmokeError("Recipe launch contains invalid or overlong arguments.")
    if not isinstance(env, dict) or len(env) > 128:
        raise RecipeSmokeError("Recipe environment is invalid or too large.")
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key) or not isinstance(value, str):
            raise RecipeSmokeError(f"Recipe environment entry is invalid: {key!r}")
        if len(value) > 4096 or any(c in value for c in "\x00\n\r"):
            raise RecipeSmokeError(f"Recipe environment value for {key} is invalid or overlong.")
    required_device_count(argv)
    return argv


def _commit_from(obj: Any, source: str) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("preview_commit", "preview_sha", "commit", "revision", "git_sha"):
        value = obj.get(key)
        if isinstance(value, str) and SHA_RE.fullmatch(value.lower()):
            return value.lower()
    preview = obj.get("preview")
    if isinstance(preview, dict):
        for key in ("sha", "commit", "revision"):
            value = preview.get(key)
            if isinstance(value, str) and SHA_RE.fullmatch(value.lower()):
                return value.lower()
    source_obj = obj.get("source")
    if isinstance(source_obj, dict):
        for overlay in source_obj.get("overlays") or []:
            if isinstance(overlay, dict) and overlay.get("source") == source:
                value = overlay.get("sha")
                if isinstance(value, str) and SHA_RE.fullmatch(value.lower()):
                    return value.lower()
        for key in ("sha", "commit", "revision"):
            value = source_obj.get(key)
            if isinstance(value, str) and SHA_RE.fullmatch(value.lower()):
                return value.lower()
    return None


def extract_preview_commit(metadata: dict[str, Any], render: dict[str, Any], source: str) -> str | None:
    return _commit_from(render, source) or _commit_from(metadata, source)


def sha_matches(candidate: str, expected: str) -> bool:
    candidate, expected = candidate.lower(), expected.lower()
    return (
        len(candidate) >= 7
        and len(expected) >= 7
        and (candidate.startswith(expected) or expected.startswith(candidate))
    )


def preview_digest(metadata: dict[str, Any], render: dict[str, Any], source: str, preview_url: str) -> str:
    raw = json.dumps(
        {"metadata": metadata, "render": render, "source": source, "preview_url": preview_url},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_probe_spec(
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    request_id: str,
    comment_id: int,
    preview_url: str,
    preview_pr: int,
    source: str,
    preview_commit: str,
    digest: str,
    hf_id: str,
    hardware: str,
    variant: str,
    render: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    argv = validate_render(render, hf_id, hardware, variant)
    required = required_device_count(argv)
    visible = (render.get("env") or {}).get("ASCEND_RT_VISIBLE_DEVICES")
    if isinstance(visible, str) and re.fullmatch(r"\d+(,\d+)*", visible.strip()) and len(visible.split(",")) < required:
        raise RecipeSmokeError(f"ASCEND_RT_VISIBLE_DEVICES exposes fewer than the {required} NPUs this Recipe needs.")
    runner, chip = runner_for(hardware, required)
    spec = {
        "repo": repo,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "request_id": request_id,
        "comment_id": comment_id,
        "preview_url": preview_url,
        "preview_pr": preview_pr,
        "preview_source": source,
        "preview_commit": preview_commit,
        "preview_digest": digest,
        "recipe_id": hf_id,
        "hardware": hardware,
        "variant": variant,
        "model": argv[2],
        "serve_args": recipe_common.sit_server_args(argv[3:]),
        "env": dict(render["env"]),
        "smoke": {"prompt": SMOKE_PROMPT, "max_tokens": SMOKE_MAX_TOKENS, "curl_timeout_seconds": CURL_TIMEOUT},
    }
    return spec, runner, chip


def encode_spec(spec: dict[str, Any]) -> str:
    encoded = base64.b64encode(json.dumps(spec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode(
        "ascii"
    )
    if len(encoded) > MAX_SPEC_CHARS:
        raise RecipeSmokeError(f"Encoded Recipe smoke spec is too large ({len(encoded)} > {MAX_SPEC_CHARS}).")
    return encoded


def parse_state_comment(body: str) -> dict[str, Any] | None:
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != STATE_MARKER:
            continue
        if index + 1 >= len(lines):
            raise RecipeSmokeError("Recipe smoke state comment is missing metadata.")
        meta_line = lines[index + 1].strip()
        if not meta_line.startswith(STATE_META_PREFIX) or not meta_line.endswith(STATE_META_SUFFIX):
            raise RecipeSmokeError("Recipe smoke state metadata is malformed.")
        try:
            meta = json.loads(meta_line[len(STATE_META_PREFIX) : -len(STATE_META_SUFFIX)])
        except json.JSONDecodeError as error:
            raise RecipeSmokeError(f"Recipe smoke state metadata is invalid JSON: {error}") from None
        if not isinstance(meta, dict):
            raise RecipeSmokeError("Recipe smoke state metadata is not an object.")
        return meta
    return None


def state_comment_body(meta: dict[str, Any], visible: str) -> str:
    meta_line = json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "\n".join([STATE_MARKER, f"{STATE_META_PREFIX}{meta_line}{STATE_META_SUFFIX}", visible.rstrip()])


def find_state_comment(repo: str, pr_number: int, token: str) -> dict[str, Any] | None:
    for page in range(1, 11):
        comments = _gh_ok("GET", f"/repos/{repo}/issues/{pr_number}/comments?per_page=100&page={page}", token)
        if not isinstance(comments, list):
            raise RecipeSmokeError(f"Could not list comments on PR #{pr_number}.")
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            user = comment.get("user") or {}
            body = comment.get("body") or ""
            if body.startswith(STATE_MARKER) and user.get("login") == BOT_LOGIN and user.get("type") == "Bot":
                meta = parse_state_comment(body)
                if meta is not None:
                    return {"comment_id": int(comment["id"]), "meta": meta}
        if len(comments) < 100:
            break
    return None


def write_state_comment(
    repo: str, pr_number: int, token: str, meta: dict[str, Any], visible: str, comment_id: int | None
) -> None:
    body = state_comment_body(meta, visible)
    if comment_id is None:
        _gh_ok("POST", f"/repos/{repo}/issues/{pr_number}/comments", token, {"body": body})
    else:
        _gh_ok("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", token, {"body": body})


def ensure_label(repo: str, token: str, label: str = RECIPE_LABEL) -> None:
    status, _ = _gh("GET", f"/repos/{repo}/labels/{urllib.parse.quote(label)}", token)
    if status == 200:
        return
    if status != 404:
        raise RecipeSmokeError(f"Reading label {label!r} returned HTTP {status}.")
    status, _ = _gh(
        "POST",
        f"/repos/{repo}/labels",
        token,
        {"name": label, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
    )
    if status not in (201, 422):
        raise RecipeSmokeError(
            f"Creating label {label!r} returned HTTP {status}; a repository admin must "
            "pre-create it or allow label management."
        )


def add_blocking_label(repo: str, pr_number: int, token: str) -> None:
    ensure_label(repo, token, RECIPE_LABEL)
    status, _ = _gh("POST", f"/repos/{repo}/issues/{pr_number}/labels", token, {"labels": [RECIPE_LABEL]})
    if status not in (200, 201):
        raise RecipeSmokeError(f"Adding label {RECIPE_LABEL!r} returned HTTP {status}.")


def nudge_gate(repo: str, token: str, pull: dict[str, Any]) -> None:
    error = nightly_result_label.nudge_gate(repo, token, pull)
    if error:
        raise RecipeSmokeError(f"Could not request ci-gate re-evaluation: {error}")


def command_env() -> tuple[str, str]:
    return validate_repo(os.environ["GITHUB_REPOSITORY"]), os.environ["GH_TOKEN"]


def fetch_pull(repo: str, pr_number: int, token: str) -> dict[str, Any]:
    pull = _gh_ok("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if not isinstance(pull, dict):
        raise RecipeSmokeError(f"Could not read pull request #{pr_number}.")
    if pull.get("state") != "open":
        raise RecipeSmokeError(f"Pull request #{pr_number} is not open.")
    if (pull.get("base") or {}).get("ref") != "main":
        raise RecipeSmokeError(
            f"/ci recipe previews require a PR targeting main; got {(pull.get('base') or {}).get('ref')!r}."
        )
    head = (pull.get("head") or {}).get("sha")
    if not isinstance(head, str) or not head:
        raise RecipeSmokeError(f"Pull request #{pr_number} has no head SHA.")
    validate_sha(head, "PR head SHA")
    return pull


def _meta_for(existing: dict[str, Any] | None, repo: str, pr_number: int) -> dict[str, Any]:
    meta = dict(existing or {})
    meta.update({"repo": repo, "pr_number": pr_number})
    meta.setdefault("request", {})
    meta.setdefault("scopes", {})
    return meta


def _scope_key(hf_id: str | None, hardware: str | None, variant: str | None) -> str:
    return f"{hf_id}|{hardware}|{variant}" if hf_id and hardware and variant else "_preflight"


def cmd_register(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number, comment_id = int(args.pr_number), int(args.comment_id)
    head_sha, request_id = validate_sha(args.head_sha, "requested head SHA"), validate_request_id(args.request_id)
    pull = fetch_pull(repo, pr_number, token)
    if (pull["head"]["sha"]).lower() != head_sha:
        raise RecipeSmokeError(f"PR #{pr_number} head moved before registration; re-comment /ci recipe.")
    existing = find_state_comment(repo, pr_number, token)
    if existing and isinstance((existing["meta"].get("request") or {}).get("comment_id"), int):
        if existing["meta"]["request"]["comment_id"] > comment_id:
            print("A newer /ci recipe request is already registered; ignoring stale comment.")
            return 0
    meta = _meta_for(existing["meta"] if existing else None, repo, pr_number)
    meta["request"] = {
        "request_id": request_id,
        "comment_id": comment_id,
        "head_sha": head_sha,
        "state": "queued",
    }
    visible = (
        f"### /ci recipe smoke: ⏳ queued\n"
        f"- Request `{request_id}` · head `{head_sha}`\n"
        f"- Pending `{RECIPE_LABEL}` blocks merging until the fixed-image smoke probe succeeds."
    )
    write_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"] if existing else None)
    add_blocking_label(repo, pr_number, token)
    nudge_gate(repo, token, pull)
    print(f"Registered /ci recipe request {request_id} for PR #{pr_number} @ {head_sha[:12]}.")
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number, comment_id = int(os.environ["PR_NUMBER"]), int(os.environ["COMMENT_ID"])
    head_sha, request_id = (
        validate_sha(os.environ["HEAD_SHA"], "requested head SHA"),
        validate_request_id(os.environ["REQUEST_ID"]),
    )
    source = preview_source()
    parsed = parse_command_args(os.environ.get("COMMAND_ARGS", ""))
    pull = fetch_pull(repo, pr_number, token)
    if pull["head"]["sha"].lower() != head_sha:
        raise RecipeSmokeError("PR head moved after the trigger; this request is stale. Re-comment /ci recipe.")
    existing = find_state_comment(repo, pr_number, token)
    if existing is None:
        raise RecipeSmokeError("No registered /ci recipe request exists; manual dispatches never affect the gate.")
    meta = existing["meta"]
    request = meta.get("request") or {}
    if request.get("request_id") != request_id:
        raise RecipeSmokeError(f"Request {request_id} was superseded by newer request {request.get('request_id')!r}.")

    if parsed["preview_url"] is not None:
        preview_url, preview_pr = validate_preview_url(str(parsed["preview_url"]), source)
        if parsed["recipe_pr"] is not None and preview_pr != parsed["recipe_pr"]:
            raise RecipeSmokeError("--preview-url and --recipe-pr point at different preview PRs.")
    else:
        preview_pr = parsed["recipe_pr"] or pr_number
        preview_url = default_preview_url(source, preview_pr)

    hf_id = parsed["recipe"]
    if hf_id is None:
        recipes = recipe_ids_from_changed_files(fetch_pr_files(repo, pr_number, token))
        if not recipes:
            raise RecipeSmokeError(
                "PR changes no existing Recipe YAML; pass --recipe <hf_id> to test a preview Recipe."
            )
        if len(recipes) > 1:
            raise RecipeSmokeError(
                f"PR changes multiple Recipes ({', '.join(recipes)}); re-comment with --recipe <hf_id>."
            )
        hf_id = recipes[0]

    metadata = fetch_json(metadata_url(preview_url, hf_id))
    hardware, variant = select_recipe_selection(metadata, hf_id, parsed["hardware"], parsed["variant"])
    render = fetch_json(render_url(preview_url, hf_id, hardware, variant))
    meta_commit, render_commit = _commit_from(metadata, source), _commit_from(render, source)
    if meta_commit and render_commit and not sha_matches(meta_commit, render_commit):
        raise RecipeSmokeError("Recipe preview changed between metadata and render reads; retry after it settles.")
    preview_commit = render_commit or meta_commit
    if not preview_commit:
        raise RecipeSmokeError(
            "Recipe preview does not expose its rendered source commit SHA; cannot bind preview to PR head."
        )
    if not sha_matches(preview_commit, head_sha):
        raise RecipeSmokeError(
            f"Recipe preview render is for commit {preview_commit[:12]}, but PR head is "
            f"{head_sha[:12]}; wait for rebuild."
        )
    digest = preview_digest(metadata, render, source, preview_url)
    spec, runner, chip = build_probe_spec(
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        request_id=request_id,
        comment_id=comment_id,
        preview_url=preview_url,
        preview_pr=preview_pr,
        source=source,
        preview_commit=preview_commit,
        digest=digest,
        hf_id=hf_id,
        hardware=hardware,
        variant=variant,
        render=render,
    )
    spec_b64 = encode_spec(spec)
    request.update(
        {
            "request_id": request_id,
            "comment_id": comment_id,
            "head_sha": head_sha,
            "state": "prepared",
            "recipe_id": hf_id,
            "hardware": hardware,
            "variant": variant,
            "preview_url": preview_url,
            "preview_pr": preview_pr,
            "preview_commit": preview_commit,
            "preview_digest": digest,
        }
    )
    meta["request"] = request
    visible = (
        f"### /ci recipe smoke: ⏳ prepared\n"
        f"- Request `{request_id}` · head `{head_sha}`\n"
        f"- Recipe `{hf_id}` (`{hardware}` / `{variant}`), preview PR #{preview_pr} commit `{preview_commit}`"
    )
    write_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"])
    outputs = {
        "spec_b64": spec_b64,
        "head_sha": head_sha,
        "request_id": request_id,
        "hf_id": hf_id,
        "hardware": hardware,
        "variant": variant,
        "preview_url": preview_url,
        "preview_pr": str(preview_pr),
        "preview_commit": preview_commit,
        "preview_digest": digest,
        "runner": runner,
        "chip": chip,
    }
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            for key, value in outputs.items():
                if "\n" in value or "\r" in value:
                    raise RecipeSmokeError(f"Refusing to write multiline output {key}.")
                handle.write(f"{key}={value}\n")
    print(f"Resolved {hf_id} ({hardware}/{variant}) preview PR #{preview_pr} commit={preview_commit[:12]} -> {runner}.")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number, comment_id, request_id = args.pr_number, int(args.comment_id), validate_request_id(args.request_id)
    if args.result == "cancelled":
        print("Recipe-Smoke run was cancelled/superseded; leaving state unchanged.")
        return 0
    pull = fetch_pull(repo, pr_number, token)
    existing = find_state_comment(repo, pr_number, token)
    if existing is None:
        print("No registered /ci recipe request; ignoring unregistered run result.")
        return 0
    meta = _meta_for(existing["meta"], repo, pr_number)
    request = meta.get("request") or {}
    if request.get("request_id") != request_id:
        print(f"Report for request {request_id} is stale; skipping.")
        return 0
    if isinstance(request.get("comment_id"), int) and request["comment_id"] > comment_id:
        print("Report belongs to an older trigger comment; skipping.")
        return 0
    head_sha = validate_sha(args.head_sha or str(request.get("head_sha") or ""), "request head SHA")
    live_head = ((pull.get("head") or {}).get("sha") or "").lower()
    if live_head and live_head != head_sha:
        request.update({"state": "stale", "error": f"PR head advanced to {live_head[:12]}; retrigger /ci recipe."})
        meta["request"] = request
        visible = (
            f"### /ci recipe smoke: ⚠️ stale request\n"
            f"- Request `{request_id}` tested `{head_sha[:12]}` but PR head is `{live_head[:12]}`; "
            f"re-comment `/ci recipe` on the new head."
        )
        write_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"])
        return 0

    result, error = args.result, args.error or ""
    if result == "success" and (not args.hf_id or not args.hardware or not args.variant or not args.preview_digest):
        result, error = "failure", error or "smoke result is missing recipe/preview identity"
    scope = _scope_key(args.hf_id or None, args.hardware or None, args.variant or None)
    scope_data = {
        "status": "success" if result == "success" else "failure",
        "request_id": request_id,
        "head_sha": head_sha,
        "recipe_id": args.hf_id or None,
        "hardware": args.hardware or None,
        "variant": args.variant or None,
        "preview_url": args.preview_url or "",
        "preview_pr": args.preview_pr or None,
        "preview_commit": args.preview_commit or None,
        "preview_digest": args.preview_digest or "",
        "run_url": args.run_url or "",
    }
    if result != "success":
        scope_data["error"] = error
    meta["scopes"][scope] = scope_data
    if result == "success":
        meta["scopes"].pop("_preflight", None)
    request.update({"state": result, "error": error, "run_url": args.run_url or ""})
    for key in ("recipe_id", "hardware", "variant", "preview_url", "preview_pr", "preview_commit", "preview_digest"):
        value = (
            getattr(args, key if key != "recipe_id" else "hf_id") if key != "preview_pr" else (args.preview_pr or None)
        )
        if value:
            request[key] = value
    meta["request"] = request
    failed = sorted(k for k, v in meta["scopes"].items() if isinstance(v, dict) and v.get("status") == "failure")
    lines = [
        f"### /ci recipe smoke: {'✅ passed' if result == 'success' else '❌ failed'}",
        f"- Request `{request_id}` · head `{head_sha}` · Recipe `{args.hf_id or 'unknown'}` "
        f"(`{args.hardware or 'unknown'}` / `{args.variant or 'unknown'}`)",
        f"- Preview {args.preview_url or 'unknown'} "
        f"(PR #{args.preview_pr or '?'}, commit `{args.preview_commit or 'unknown'}`) "
        f"· run {args.run_url or 'unknown'}",
    ]
    if result == "success":
        lines.append(
            f"- `{RECIPE_LABEL}` is cleared only if this request's scope has no failures; "
            "`nightly-failure` is independent."
        )
    else:
        lines.append(f"- Failure: {error or 'unknown'}")
        lines.append(f"- `{RECIPE_LABEL}` blocks until a later `/ci recipe` run for the same commit succeeds.")
    if failed:
        lines.append(f"- Unresolved scoped failures: {', '.join(f'`{k}`' for k in failed)}")
    write_state_comment(repo, pr_number, token, meta, "\n".join(lines), existing["comment_id"])
    print(f"Recorded /ci recipe result {result} for request {request_id} scope={scope}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    register = sub.add_parser("register")
    register.add_argument("--pr-number", type=int, required=True)
    register.add_argument("--head-sha", required=True)
    register.add_argument("--request-id", required=True)
    register.add_argument("--comment-id", type=int, required=True)
    register.set_defaults(func=cmd_register)
    resolve = sub.add_parser("resolve")
    resolve.add_argument("--github-output")
    resolve.set_defaults(func=cmd_resolve)
    report = sub.add_parser("report")
    report.add_argument("--pr-number", type=int, required=True)
    report.add_argument("--request-id", required=True)
    report.add_argument("--comment-id", type=int, required=True)
    report.add_argument("--result", choices=("success", "failure", "cancelled", "skipped"), required=True)
    report.add_argument("--head-sha", default="")
    report.add_argument("--hf-id", default="")
    report.add_argument("--hardware", default="")
    report.add_argument("--variant", default="")
    report.add_argument("--preview-url", default="")
    report.add_argument("--preview-pr", type=int, default=0)
    report.add_argument("--preview-commit", default="")
    report.add_argument("--preview-digest", default="")
    report.add_argument("--run-url", default="")
    report.add_argument("--error", default="")
    report.set_defaults(func=cmd_report)
    return parser


def _write_error_output(args: argparse.Namespace, message: str) -> None:
    path = getattr(args, "github_output", None)
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"error={message.replace(chr(10), ' ')[:500]}\n")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except RecipeSmokeError as error:
        print(f"::error::{error}", file=sys.stderr)
        _write_error_output(args, str(error))
        return 1
    except (OSError, KeyError, ValueError, TypeError, AttributeError, json.JSONDecodeError) as error:
        print(f"::error::{error}", file=sys.stderr)
        _write_error_output(args, str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
