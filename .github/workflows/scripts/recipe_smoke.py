#!/usr/bin/env python3
"""Resolve, register and report the lightweight ``/ci recipe`` PR smoke gate.

Subcommands:
  register          Persist the trusted trigger request (repo, PR, head SHA,
                    comment/request id) and mark the existing merge gate
                    pending before dispatching the NPU workflow.
  resolve           Parse ``/ci recipe`` options, validate the PR preview,
                    bind preview commit/Recipe identity to the request, and
                    emit a compact probe spec for the fixed-image NPU job.
  report            Create/update the single state+result PR comment, keyed
                    by request id and head SHA; stale/superseded results are
                    ignored.
  dispatch-failed   Record a failed ``gh workflow run`` dispatch as a blocking
                    request failure.

The PR preview is the only allowed Recipe source (``recipes.vllm.ai`` and
arbitrary hosts are rejected). Preview responses must not redirect. The NPU
probe executes trusted scripts from the workflow checkout, never PR-tree test
code, and runs exactly one ``curl`` chat request with "你好".
"""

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
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import nightly_result_label
import recipe_common

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
PREVIEW_SOURCE_DEFAULT = "vllm-ascend"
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
RESULT_COMMENT_MARKER = STATE_MARKER  # kept for docs/tests continuity
RECIPE_LABEL = "recipe-failure"
RECIPE_LABEL_COLOR = "d73a4a"
RECIPE_LABEL_DESCRIPTION = (
    "A PR-triggered /ci recipe run failed, is pending verification, or was cancelled, timed out, or failed to start."
)

RENDER_TIMEOUT_SECONDS = 20
MAX_JSON_BYTES = 2_000_000
MAX_PR_FILE_PAGES = 10
MAX_COMMENT_PAGES = 10
MAX_COMMAND_ARGS = 512
MAX_ARG_TOKENS = 16
MAX_CONFIG_B64_CHARS = 48_000
MAX_ARGV_ARGS = 256
MAX_ARG_CHARS = 8192
MAX_ENV_ENTRIES = 128
MAX_ENV_VALUE_CHARS = 4096
SMOKE_PROMPT = "你好"
SMOKE_MAX_TOKENS = 16
CURL_TIMEOUT_SECONDS = 120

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

# Smallest adequate runner per hardware. Only labels actually used in
# .github/workflows/configs/nightly_config.yaml or runner_label.json are kept.
RUNNER_FAMILIES: dict[str, dict[str, Any]] = {
    "ascend_910b": {
        "chip": "a2",
        "soc_version": "a2",
        "runners": {
            1: "linux-aarch64-a2b3-1",
            2: "linux-aarch64-a2b3-2",
            4: "linux-aarch64-a2b3-4",
            8: "linux-aarch64-a2b3-8",
        },
    },
    "ascend_910c": {
        "chip": "a3",
        "soc_version": "a3",
        "runners": {
            2: "linux-aarch64-a3-800i-2",
            4: "linux-aarch64-a3-800i-4",
            8: "linux-aarch64-a3-800i-8",
            16: "linux-aarch64-a3-800i-16",
        },
    },
    "ascend_950dt": {
        "chip": "a5",
        "soc_version": "a5",
        "runners": {
            2: "linux-aarch64-a5-fed-2",
            8: "linux-aarch64-a5-8",
        },
    },
}
for _a5_name in ("ascend_950pr", "ascend_950dt_8x", "ascend_950pr_8x"):
    RUNNER_FAMILIES[_a5_name] = RUNNER_FAMILIES["ascend_950dt"]


class RecipeSmokeError(Exception):
    """User-facing failure of the lightweight Recipe smoke gate."""


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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
        raise RecipeSmokeError(
            f"Invalid Recipe id {value!r}; expected '<org>/<model>' (letters, digits, '.', '_' and '-')."
        )
    return hf_id


def preview_source() -> str:
    source = (os.environ.get("RECIPES_PREVIEW_SOURCE") or PREVIEW_SOURCE_DEFAULT).strip().lower()
    if not SOURCE_RE.fullmatch(source):
        raise RecipeSmokeError(f"Invalid RECIPES_PREVIEW_SOURCE: {source!r}")
    return source


def default_preview_url(source: str, preview_pr: int) -> str:
    if preview_pr <= 0:
        raise RecipeSmokeError(f"Invalid preview PR number: {preview_pr}")
    return PREVIEW_URL_TEMPLATE.format(source=source, pr=preview_pr)


def validate_preview_url(url: str, source: str) -> tuple[str, int]:
    """Accept only this repository's Recipes preview host; reject production."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError as error:
        raise RecipeSmokeError(f"--preview-url is malformed ({error}); expected an https preview origin.") from None
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or port is not None
    ):
        raise RecipeSmokeError(
            "--preview-url must be an https origin without path, query or fragment, "
            f"for example {default_preview_url(source, 42)}."
        )
    host = (parsed.hostname or "").lower()
    match = PREVIEW_HOST_RE.fullmatch(host)
    if match is None or match.group(1) != source:
        raise RecipeSmokeError(
            "--preview-url must be a Recipes PR preview site for source "
            f"{source!r} (https://vllm-recipes-git-preview-{source}-pr-<PR>-inferact-inc.vercel.app); "
            f"got {host or url!r}. The production recipes.vllm.ai site is rejected."
        )
    return f"https://{host}", int(match.group(2))


def parse_command_args(raw: str) -> dict[str, Any]:
    raw = (raw or "").strip()
    if len(raw) > MAX_COMMAND_ARGS:
        raise RecipeSmokeError(f"/ci recipe arguments are too long (max {MAX_COMMAND_ARGS} characters).")
    try:
        tokens = shlex.split(raw)
    except ValueError as error:
        raise RecipeSmokeError(f"Could not parse /ci recipe arguments: {error}") from None
    if len(tokens) > MAX_ARG_TOKENS:
        raise RecipeSmokeError(f"Too many /ci recipe arguments (max {MAX_ARG_TOKENS}).")

    parsed: dict[str, Any] = {
        "recipe": None,
        "hardware": None,
        "variant": None,
        "preview_url": None,
        "recipe_pr": None,
    }
    index = 0
    while index < len(tokens):
        token = tokens[index]
        flag, equals, inline = token.partition("=")
        key = OPTION_KEYS.get(flag)
        if key is None:
            raise RecipeSmokeError(
                f"Unknown /ci recipe argument {token!r}. Supported options: --recipe <hf_id>, "
                "--hardware <hw>, --variant <variant>, --preview-url <url>, --recipe-pr <PR>."
            )
        if equals:
            value = inline
        else:
            index += 1
            if index >= len(tokens) or tokens[index].startswith("--"):
                raise RecipeSmokeError(f"{flag} requires a value.")
            value = tokens[index]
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
            recipe_pr = int(str(parsed["recipe_pr"]))
        except ValueError:
            raise RecipeSmokeError(f"--recipe-pr must be a positive integer, got {parsed['recipe_pr']!r}.") from None
        if recipe_pr <= 0:
            raise RecipeSmokeError(f"--recipe-pr must be a positive integer, got {recipe_pr}.")
        parsed["recipe_pr"] = recipe_pr
    for key in ("hardware", "variant"):
        if parsed[key] is not None:
            value = str(parsed[key])
            if not IDENTIFIER_RE.fullmatch(value):
                raise RecipeSmokeError(f"Invalid --{key} value {value!r}.")
            parsed[key] = value
    return parsed


def recipe_ids_from_changed_files(files: list[dict[str, Any]]) -> list[str]:
    """Recipe ids from added/modified/renamed existing files; deletes ignored."""
    recipe_ids = set()
    for item in files:
        if not isinstance(item, dict):
            continue
        if item.get("status") == "removed":
            continue
        path = item.get("filename")
        if not isinstance(path, str):
            continue
        match = RECIPE_FILE_RE.fullmatch(path)
        if match is None:
            continue
        org, stem = match.groups()
        if stem.startswith("recipe-overlay-template"):
            continue
        recipe_ids.add(normalize_hf_id(f"{org}/{stem}"))
    return sorted(recipe_ids)


def _gh_request(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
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
        raw = error.read()
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = None
        return error.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RecipeSmokeError(f"GitHub API {method} {path} failed: {error}") from None


def _gh_json(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> Any:
    status, data = _gh_request(method, path, token, payload)
    if status >= 300:
        raise RecipeSmokeError(f"GitHub API {method} {path} failed with HTTP {status}.")
    return data


def fetch_pr_files(repo: str, pr_number: int, token: str) -> list[dict[str, Any]]:
    """Return all changed file records; fail on incomplete pagination."""
    files: list[dict[str, Any]] = []
    complete = False
    for page in range(1, MAX_PR_FILE_PAGES + 1):
        batch = _gh_json("GET", f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}", token)
        if not isinstance(batch, list):
            raise RecipeSmokeError(f"Unexpected pull request file list for PR #{pr_number}.")
        files.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            complete = True
            break
    if not complete:
        raise RecipeSmokeError(
            f"Pull request #{pr_number} changes more than {MAX_PR_FILE_PAGES * 100} files; "
            "refusing to infer Recipes from an incomplete file list. Use --recipe <hf_id>."
        )
    return files


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def fetch_json(url: str, timeout: int = RENDER_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Fetch preview JSON with redirects disabled, bounded size and clear errors."""
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "vllm-ascend-recipe-smoke"},
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise RecipeSmokeError(f"Recipe preview returned HTTP {response.status} for {url}.")
            final_url = response.geturl()
            if final_url != url:
                raise RecipeSmokeError(
                    f"Recipe preview changed URL from {url} to {final_url}; redirects or origin changes are refused."
                )
            raw = response.read(MAX_JSON_BYTES + 1)
    except urllib.error.HTTPError as error:
        if 300 <= error.code < 400:
            raise RecipeSmokeError(
                f"Recipe preview redirected (HTTP {error.code}) for {url}; redirects are refused."
            ) from None
        raise RecipeSmokeError(
            f"Recipe preview returned HTTP {error.code} for {url}. "
            "The preview deployment may not be ready for this PR commit; wait for the "
            "Recipes Preview workflow and re-comment /ci recipe."
        ) from None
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
    return recipe_common.recipe_url(
        {"hf_id": hf_id, "hardware": hardware, "variant": variant, "deploy_type": "single_node"},
        site=preview_base,
    )


def _recipe_variant_catalog(
    metadata: dict[str, Any], meta: dict[str, Any]
) -> tuple[dict[str, list[str]], dict[str, str], dict[str, Any]]:
    """Return hardware -> variants / defaults / hardware status for both schemas.

    Newer metadata carries ``meta.supported_variants`` and
    ``meta.default_variant``. Older metadata only lists variants at the top
    level (``variants.<name>.supported_hardware`` / ``hardware_overrides``),
    so derive the equivalent catalog from those fields when the meta maps are
    absent. ``meta.default_hardware`` and ``recommended_command`` provide the
    preferred hardware/variant when present.
    """
    raw_hardware = meta.get("hardware")
    hardware_status: dict[str, Any] = dict(raw_hardware) if isinstance(raw_hardware, dict) else {}
    raw_supported = meta.get("supported_variants")
    supported: dict[str, list[str]] = {}
    if isinstance(raw_supported, dict):
        for hardware, names in raw_supported.items():
            if isinstance(hardware, str) and isinstance(names, list):
                cleaned = [name for name in names if isinstance(name, str) and IDENTIFIER_RE.fullmatch(name)]
                if cleaned:
                    supported[hardware] = cleaned
    defaults: dict[str, str] = {}
    raw_defaults = meta.get("default_variant")
    if isinstance(raw_defaults, dict):
        for hardware, variant in raw_defaults.items():
            if isinstance(hardware, str) and isinstance(variant, str) and IDENTIFIER_RE.fullmatch(variant):
                defaults[hardware] = variant

    derived: dict[str, list[str]] = {}
    variants = metadata.get("variants")
    if isinstance(variants, dict):
        for variant_name, spec in variants.items():
            if not isinstance(variant_name, str) or not IDENTIFIER_RE.fullmatch(variant_name):
                continue
            if not isinstance(spec, dict):
                continue
            hardware_names: list[str] = []
            supported_hardware = spec.get("supported_hardware")
            if isinstance(supported_hardware, list):
                hardware_names.extend(item for item in supported_hardware if isinstance(item, str))
            hardware_overrides = spec.get("hardware_overrides")
            if isinstance(hardware_overrides, dict):
                hardware_names.extend(item for item in hardware_overrides if isinstance(item, str))
            for hardware in dict.fromkeys(hardware_names):
                derived.setdefault(hardware, []).append(variant_name)
    for hardware, names in derived.items():
        if supported.get(hardware):
            continue
        ordered: list[str] = []
        if "default" in names:
            ordered.append("default")
        for name in names:
            if name not in ordered:
                ordered.append(name)
        supported[hardware] = ordered

    recommended = metadata.get("recommended_command")
    recommended_hw = recommended.get("hardware") if isinstance(recommended, dict) else None
    recommended_variant = recommended.get("variant") if isinstance(recommended, dict) else None
    for hardware, names in supported.items():
        if hardware in defaults:
            continue
        if recommended_hw == hardware and isinstance(recommended_variant, str) and recommended_variant in names:
            defaults[hardware] = recommended_variant
        elif "default" in names:
            defaults[hardware] = "default"
        elif names:
            defaults[hardware] = names[0]
        hardware_status.setdefault(hardware, "supported")
    return supported, defaults, hardware_status


def select_recipe_selection(
    metadata: dict[str, Any],
    hf_id: str,
    requested_hardware: str | None,
    requested_variant: str | None,
) -> tuple[str, str]:
    if metadata.get("hf_id") != hf_id:
        raise RecipeSmokeError(f"Recipe preview metadata is for {metadata.get('hf_id')!r}, expected {hf_id!r}.")
    meta = metadata.get("meta")
    if not isinstance(meta, dict):
        raise RecipeSmokeError("Recipe preview metadata is missing the 'meta' object.")
    supported_variants, default_variants, hardware_status = _recipe_variant_catalog(metadata, meta)
    if not hardware_status:
        raise RecipeSmokeError("Recipe preview metadata is missing 'meta.hardware'.")

    def has_variants(hardware: str) -> bool:
        return bool(supported_variants.get(hardware)) or hardware in default_variants

    available = [
        hw for hw in HARDWARE_PREFERENCE if hardware_status.get(hw) in ("verified", "supported") and has_variants(hw)
    ]
    if requested_hardware:
        if not requested_hardware.startswith("ascend_"):
            raise RecipeSmokeError(f"/ci recipe only supports Ascend hardware, got {requested_hardware!r}.")
        status = hardware_status.get(requested_hardware)
        if status is None:
            ascends = sorted(hw for hw in hardware_status if hw.startswith("ascend_"))
            raise RecipeSmokeError(
                f"Recipe preview does not declare hardware {requested_hardware!r}; "
                f"Ascend choices: {', '.join(ascends) or 'none'}."
            )
        if status == "unsupported":
            raise RecipeSmokeError(f"Recipe preview marks {requested_hardware!r} as unsupported.")
        if not has_variants(requested_hardware):
            raise RecipeSmokeError(f"Recipe preview exposes no variants for hardware {requested_hardware!r}.")
        hardware = requested_hardware
    else:
        if not available:
            ascends = sorted(
                hw for hw in hardware_status if hw.startswith("ascend_") and hardware_status[hw] != "unsupported"
            )
            if not ascends and hardware_status:
                ascends = sorted(hw for hw in hardware_status if hw.startswith("ascend_"))
            raise RecipeSmokeError(
                "Recipe preview declares no supported Ascend hardware with variants; "
                f"available Ascend entries: {', '.join(ascends) or 'none'}."
            )
        preferred = meta.get("default_hardware")
        hardware = preferred if preferred in available else available[0]
    if not IDENTIFIER_RE.fullmatch(hardware):
        raise RecipeSmokeError(f"Preview selected an invalid hardware identifier: {hardware!r}")

    variants = list(supported_variants.get(hardware) or [])
    if requested_variant:
        if variants and requested_variant not in variants:
            raise RecipeSmokeError(
                f"Variant {requested_variant!r} is not offered for {hardware}; choices: {', '.join(variants)}."
            )
        if not variants and requested_variant != default_variants.get(hardware):
            raise RecipeSmokeError(
                f"Variant {requested_variant!r} is not listed for {hardware} in the preview metadata."
            )
        variant = requested_variant
    else:
        variant = default_variants.get(hardware)
        if not variant:
            variant = "default" if "default" in variants else (variants[0] if variants else "default")
    if not isinstance(variant, str) or not IDENTIFIER_RE.fullmatch(variant):
        raise RecipeSmokeError(f"Preview selected an invalid variant identifier: {variant!r}")
    return hardware, variant


def launch_flag_int(argv: list[str], flags: tuple[str, ...], default: int = 1) -> int:
    normalized_flags = {flag.replace("_", "-") for flag in flags}
    values: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index].replace("_", "-") if argv[index].startswith("--") else argv[index]
        flag_part, equals, inline = token.partition("=")
        if flag_part in normalized_flags:
            if equals:
                value = inline
            else:
                if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                    raise RecipeSmokeError(f"Recipe flag {flag_part} requires a value.")
                index += 1
                value = argv[index]
            if not value:
                raise RecipeSmokeError(f"Recipe flag {flag_part} requires a non-empty value.")
            values.append(value)
        index += 1
    if not values:
        return default
    if len(set(values)) != 1:
        raise RecipeSmokeError(f"Recipe launch sets conflicting values for {flags[0]}: {sorted(set(values))}.")
    value = values[0]
    try:
        parsed = int(value)
    except ValueError:
        raise RecipeSmokeError(f"Recipe flag {flags[0]} must be an integer, got {value!r}.") from None
    if parsed <= 0:
        raise RecipeSmokeError(f"Recipe flag {flags[0]} must be positive, got {parsed}.")
    return parsed


REMOTE_TOPOLOGY_FLAGS = (
    "--data-parallel-address",
    "--data-parallel-multi-port-external-lb",
    "--data-parallel-start-rank",
    "--node-rank",
    "--headless",
)


def required_device_count(argv: list[str]) -> int:
    for arg in argv:
        normalized = arg.replace("_", "-") if arg.startswith("--") else arg
        for flag in REMOTE_TOPOLOGY_FLAGS:
            if normalized == flag or normalized.startswith(f"{flag}="):
                raise RecipeSmokeError(f"/ci recipe single-node smoke rejects remote topology flag {flag}.")
    has_dp_size = any(arg == "--data-parallel-size" or arg.startswith("--data-parallel-size=") for arg in argv)
    has_dp_local = any(
        arg == "--data-parallel-size-local" or arg.startswith("--data-parallel-size-local=") for arg in argv
    )
    if has_dp_size and has_dp_local:
        raise RecipeSmokeError(
            "Recipe launch sets both --data-parallel-size and --data-parallel-size-local; "
            "refusing to guess the single-node device count."
        )
    tp = launch_flag_int(argv, ("--tensor-parallel-size",))
    dp = launch_flag_int(argv, ("--data-parallel-size-local", "--data-parallel-size"))
    pp = launch_flag_int(argv, ("--pipeline-parallel-size",))
    cp = launch_flag_int(argv, ("--prefill-context-parallel-size",))
    return tp * dp * pp * cp


def runner_for(hardware: str, required_npus: int) -> tuple[str, str, str]:
    family = RUNNER_FAMILIES.get(hardware)
    if family is None:
        raise RecipeSmokeError(f"/ci recipe does not support hardware {hardware!r} yet.")
    for size in sorted(family["runners"]):
        if size >= required_npus:
            return family["runners"][size], family["chip"], family["soc_version"]
    raise RecipeSmokeError(
        f"Recipe needs {required_npus} NPUs on {hardware}, which exceeds the largest /ci recipe "
        f"runner pool ({max(family['runners'])} NPUs). Use /ci nightly <case> for larger deployments."
    )


def validate_render(render: dict[str, Any], hf_id: str, hardware: str, variant: str) -> list[str]:
    if render.get("hf_id") != hf_id:
        raise RecipeSmokeError(f"Recipe render is for {render.get('hf_id')!r}, expected {hf_id!r}.")
    if render.get("hardware") != hardware or render.get("variant") != variant:
        raise RecipeSmokeError(
            f"Recipe render selection ({render.get('hardware')}/{render.get('variant')}) "
            f"does not match requested ({hardware}/{variant})."
        )
    deploy_type = render.get("deploy_type")
    if deploy_type != "single_node":
        raise RecipeSmokeError(
            f"/ci recipe currently supports single_node Recipes only; preview rendered "
            f"deploy_type={deploy_type!r}. Use /ci nightly <case> for multi-node or PD Recipes."
        )
    if render.get("node_count") != 1:
        raise RecipeSmokeError(f"Single-node Recipe preview reported node_count={render.get('node_count')!r}.")
    selection = render.get("selection")
    if not isinstance(selection, dict):
        raise RecipeSmokeError("Recipe preview is missing the selection object.")
    if selection.get("adjusted"):
        raise RecipeSmokeError(
            f"Recipe preview adjusted the requested selection ({selection.get('adjusted')}); "
            "refusing to smoke-test a fallback configuration."
        )
    if selection.get("pd"):
        raise RecipeSmokeError("Recipe preview selected a PD topology; /ci recipe supports single_node Recipes only.")
    if selection.get("hardware") != hardware or selection.get("variant") != variant:
        raise RecipeSmokeError(
            f"Recipe preview selection ({selection.get('hardware')}/{selection.get('variant')}) "
            f"does not match requested ({hardware}/{variant})."
        )
    try:
        argv, env = recipe_common.serve_launch(render)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RecipeSmokeError(f"Malformed Recipe render launch: {error}") from None
    if len(argv) > MAX_ARGV_ARGS:
        raise RecipeSmokeError(f"Recipe launch has too many arguments ({len(argv)} > {MAX_ARGV_ARGS}).")
    for arg in argv:
        if len(arg) > MAX_ARG_CHARS or any(char in arg for char in ("\x00", "\n", "\r")):
            raise RecipeSmokeError("Recipe launch contains an invalid or overlong argument.")
    if len(env) > MAX_ENV_ENTRIES:
        raise RecipeSmokeError(f"Recipe environment has too many entries ({len(env)} > {MAX_ENV_ENTRIES}).")
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key):
            raise RecipeSmokeError(f"Recipe environment has an invalid key: {key!r}")
        if not isinstance(value, str):
            raise RecipeSmokeError(f"Recipe environment value for {key} is not a string.")
        if len(value) > MAX_ENV_VALUE_CHARS or any(char in value for char in ("\x00", "\n", "\r")):
            raise RecipeSmokeError(f"Recipe environment value for {key} is invalid or overlong.")
    required_device_count(argv)
    return argv


def _valid_sha_candidate(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", value):
        return value.lower()
    return None


def _extract_commit_from_object(obj: Any, source: str) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("preview_commit", "preview_sha", "commit", "revision", "git_sha"):
        candidate = _valid_sha_candidate(obj.get(key))
        if candidate:
            return candidate
    preview = obj.get("preview")
    if isinstance(preview, dict):
        for key in ("sha", "commit", "revision"):
            candidate = _valid_sha_candidate(preview.get(key))
            if candidate:
                return candidate
    source_obj = obj.get("source")
    if isinstance(source_obj, dict):
        overlays = source_obj.get("overlays")
        if isinstance(overlays, list):
            for overlay in overlays:
                if isinstance(overlay, dict) and overlay.get("source") == source:
                    candidate = _valid_sha_candidate(overlay.get("sha"))
                    if candidate:
                        return candidate
        for key in ("sha", "commit", "revision"):
            candidate = _valid_sha_candidate(source_obj.get(key))
            if candidate:
                return candidate
    return None


def extract_preview_commit(metadata: dict[str, Any], render: dict[str, Any], source: str) -> str | None:
    """Extract the preview-rendered commit SHA from metadata or render output."""
    return _extract_commit_from_object(render, source) or _extract_commit_from_object(metadata, source)


def sha_matches(candidate: str, expected: str) -> bool:
    candidate = candidate.lower()
    expected = expected.lower()
    if len(candidate) < 7 or len(expected) < 7:
        return False
    return candidate.startswith(expected) or expected.startswith(candidate)


def preview_digest(metadata: dict[str, Any], render: dict[str, Any], source: str, preview_url: str) -> str:
    payload = json.dumps(
        {"metadata": metadata, "render": render, "source": source, "preview_url": preview_url},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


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
    preview_commit: str | None,
    digest: str,
    hf_id: str,
    hardware: str,
    variant: str,
    render: dict[str, Any],
) -> dict[str, Any]:
    argv = validate_render(render, hf_id, hardware, variant)
    required_npus = required_device_count(argv)
    visible = (render.get("env") or {}).get("ASCEND_RT_VISIBLE_DEVICES")
    if isinstance(visible, str) and re.fullmatch(r"\d+(,\d+)*", visible.strip()):
        visible_count = len(visible.split(","))
        if visible_count < required_npus:
            raise RecipeSmokeError(
                f"Recipe launch needs {required_npus} NPUs but ASCEND_RT_VISIBLE_DEVICES exposes {visible_count}."
            )
    runner, chip, soc_version = runner_for(hardware, required_npus)
    return {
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
        "smoke": {
            "prompt": SMOKE_PROMPT,
            "max_tokens": SMOKE_MAX_TOKENS,
            "curl_timeout_seconds": CURL_TIMEOUT_SECONDS,
        },
        "required_npus": required_npus,
        "runner": runner,
        "chip": chip,
        "soc_version": soc_version,
    }


def encode_spec(spec: dict[str, Any]) -> str:
    raw = json.dumps(spec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = base64.b64encode(raw).decode("ascii")
    if len(encoded) > MAX_CONFIG_B64_CHARS:
        raise RecipeSmokeError(f"Encoded Recipe smoke spec is too large ({len(encoded)} > {MAX_CONFIG_B64_CHARS}).")
    return encoded


# ---------------- PR state comment (request registry + result) ----------------


def parse_state_comment(body: str) -> dict[str, Any] | None:
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != STATE_MARKER:
            continue
        if index + 1 >= len(lines):
            raise RecipeSmokeError("Recipe smoke state comment is missing its metadata line.")
        meta_line = lines[index + 1].strip()
        if not meta_line.startswith(STATE_META_PREFIX) or not meta_line.endswith(STATE_META_SUFFIX):
            raise RecipeSmokeError("Recipe smoke state comment has malformed metadata.")
        raw = meta_line[len(STATE_META_PREFIX) : -len(STATE_META_SUFFIX)]
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError as error:
            raise RecipeSmokeError(f"Recipe smoke state metadata is invalid JSON: {error}") from None
        if not isinstance(meta, dict):
            raise RecipeSmokeError("Recipe smoke state metadata is not a JSON object.")
        return meta
    return None


def state_comment_body(meta: dict[str, Any], visible: str) -> str:
    meta_line = json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "\n".join(
        [
            STATE_MARKER,
            f"{STATE_META_PREFIX}{meta_line}{STATE_META_SUFFIX}",
            visible.rstrip(),
        ]
    )


def find_state_comment(repo: str, pr_number: int, token: str) -> dict[str, Any] | None:
    for page in range(1, MAX_COMMENT_PAGES + 1):
        comments = _gh_json("GET", f"/repos/{repo}/issues/{pr_number}/comments?per_page=100&page={page}", token)
        if not isinstance(comments, list):
            raise RecipeSmokeError(f"Could not list comments on PR #{pr_number}.")
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            user = comment.get("user") or {}
            body = comment.get("body") or ""
            if not body.startswith(STATE_MARKER):
                continue
            if user.get("login") != BOT_LOGIN or user.get("type") != "Bot":
                continue
            meta = parse_state_comment(body)
            if meta is None:
                continue
            return {"comment_id": int(comment["id"]), "meta": meta, "body": body}
        if len(comments) < 100:
            break
    return None


def upsert_state_comment(
    repo: str,
    pr_number: int,
    token: str,
    meta: dict[str, Any],
    visible: str,
    existing_id: int | None = None,
) -> int:
    body = state_comment_body(meta, visible)
    if existing_id is None:
        created = _gh_json("POST", f"/repos/{repo}/issues/{pr_number}/comments", token, {"body": body})
        if not isinstance(created, dict) or not created.get("id"):
            raise RecipeSmokeError("GitHub did not return the created Recipe smoke state comment id.")
        return int(created["id"])
    _gh_json("PATCH", f"/repos/{repo}/issues/comments/{existing_id}", token, {"body": body})
    return existing_id


def ensure_label(repo: str, token: str, label: str = RECIPE_LABEL) -> None:
    status, _ = _gh_request("GET", f"/repos/{repo}/labels/{urllib.parse.quote(label)}", token)
    if status == 200:
        return
    if status != 404:
        raise RecipeSmokeError(f"reading label {label!r} returned HTTP {status}")
    status, _ = _gh_request(
        "POST",
        f"/repos/{repo}/labels",
        token,
        {
            "name": label,
            "color": RECIPE_LABEL_COLOR,
            "description": RECIPE_LABEL_DESCRIPTION,
        },
    )
    if status not in (201, 422):
        raise RecipeSmokeError(
            f"creating label {label!r} returned HTTP {status}; a repository admin must "
            f"pre-create the {label!r} label or allow the job token to manage labels"
        )


def add_blocking_label(repo: str, pr_number: int, token: str) -> None:
    ensure_label(repo, token, RECIPE_LABEL)
    status, _ = _gh_request(
        "POST",
        f"/repos/{repo}/issues/{pr_number}/labels",
        token,
        {"labels": [RECIPE_LABEL]},
    )
    if status not in (200, 201):
        raise RecipeSmokeError(f"adding label {RECIPE_LABEL!r} returned HTTP {status}")


def nudge_gate(repo: str, token: str, pull: dict[str, Any]) -> None:
    error = nightly_result_label.nudge_gate(repo, token, pull)
    if error:
        raise RecipeSmokeError(f"could not request ci-gate re-evaluation: {error}")


def new_meta(repo: str, pr_number: int, existing: dict[str, Any] | None) -> dict[str, Any]:
    meta = dict(existing or {})
    meta["repo"] = repo
    meta["pr_number"] = pr_number
    meta.setdefault("request", {})
    meta.setdefault("scopes", {})
    meta["updated_at"] = utc_now()
    return meta


def scope_key(recipe_id: str | None, hardware: str | None, variant: str | None) -> str:
    if recipe_id and hardware and variant:
        return f"{recipe_id}|{hardware}|{variant}"
    return "_preflight"


def command_env() -> tuple[str, str]:
    return validate_repo(os.environ["GITHUB_REPOSITORY"]), os.environ["GH_TOKEN"]


def fetch_pull(repo: str, pr_number: int, token: str) -> dict[str, Any]:
    pull = _gh_json("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if not isinstance(pull, dict):
        raise RecipeSmokeError(f"Could not read pull request #{pr_number}.")
    return pull


def validate_open_main_pull(pull: dict[str, Any], pr_number: int) -> str:
    if pull.get("state") != "open":
        raise RecipeSmokeError(f"Pull request #{pr_number} is not open (state: {pull.get('state')}).")
    base_ref = (pull.get("base") or {}).get("ref", "")
    if base_ref != "main":
        raise RecipeSmokeError(
            f"/ci recipe previews are built for PRs targeting main; PR #{pr_number} targets {base_ref!r}."
        )
    head_sha = (pull.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not head_sha:
        raise RecipeSmokeError(f"Pull request #{pr_number} has no head SHA.")
    return validate_sha(head_sha, "PR head SHA")


def visible_request_body(
    meta: dict[str, Any],
    *,
    title: str,
    lines: list[str],
) -> str:
    header = "\n".join([f"### {title}", ""])
    return header + "\n".join(lines)


def cmd_register(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number = int(args.pr_number)
    head_sha = validate_sha(args.head_sha, "requested head SHA")
    request_id = validate_request_id(args.request_id)
    comment_id = int(args.comment_id)
    pull = fetch_pull(repo, pr_number, token)
    live_head = validate_open_main_pull(pull, pr_number)
    if live_head != head_sha:
        raise RecipeSmokeError(
            f"PR #{pr_number} head moved to {live_head[:12]} before registration "
            f"(requested {head_sha[:12]}); re-comment /ci recipe on the new commit."
        )
    existing = find_state_comment(repo, pr_number, token)
    existing_meta = existing["meta"] if existing else None
    if existing_meta:
        old_request = existing_meta.get("request") or {}
        old_comment_id = old_request.get("comment_id")
        if isinstance(old_comment_id, int) and old_comment_id > comment_id:
            print(
                f"A newer /ci recipe request (comment {old_comment_id}) is already registered; ignoring stale comment."
            )
            return 0
    meta = new_meta(repo, pr_number, existing_meta)
    meta["request"] = {
        "request_id": request_id,
        "comment_id": comment_id,
        "head_sha": head_sha,
        "actor": args.actor or "",
        "state": "queued",
        "requested_at": utc_now(),
        "preview_url": None,
        "preview_pr": None,
        "preview_commit": None,
        "preview_digest": None,
        "recipe_id": None,
        "hardware": None,
        "variant": None,
        "error": "",
    }
    visible = visible_request_body(
        meta,
        title="/ci recipe smoke: ⏳ queued",
        lines=[
            f"- Request: `{request_id}` (trigger comment `{comment_id}`)",
            f"- PR head: `{head_sha}`",
            "- State: queued; the pending merge gate is fail-closed until this request completes.",
            "",
            "The lightweight preview smoke will render the PR preview Recipe, start its single-node "
            'service, and send one `curl` "你好" chat request.',
        ],
    )
    upsert_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"] if existing else None)
    add_blocking_label(repo, pr_number, token)
    nudge_gate(repo, token, pull)
    print(f"Registered /ci recipe request {request_id} for PR #{pr_number} @ {head_sha[:12]} and marked gate pending.")
    return 0


def cmd_mark_dispatch_failed(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number = int(args.pr_number)
    request_id = validate_request_id(args.request_id)
    comment_id = int(args.comment_id)
    error = args.error or "Recipe-Smoke workflow dispatch failed"
    pull = fetch_pull(repo, pr_number, token)
    existing = find_state_comment(repo, pr_number, token)
    meta = new_meta(repo, pr_number, existing["meta"] if existing else None)
    request = meta.get("request") or {}
    if request.get("request_id") != request_id:
        print("Dispatch failure is for a superseded request; leaving current state unchanged.")
        return 0
    request["state"] = "dispatch_failed"
    request["error"] = error
    request["updated_at"] = utc_now()
    meta["request"] = request
    meta["scopes"]["_preflight"] = {
        "status": "failure",
        "request_id": request_id,
        "head_sha": request.get("head_sha"),
        "error": error,
        "updated_at": utc_now(),
    }
    visible = visible_request_body(
        meta,
        title="/ci recipe smoke: ❌ dispatch failed",
        lines=[
            f"- Request: `{request_id}` (trigger comment `{comment_id}`)",
            f"- Failure: {error}",
            "",
            f"The pending `{RECIPE_LABEL}` gate remains set until a later `/ci recipe` run passes.",
        ],
    )
    upsert_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"] if existing else None)
    add_blocking_label(repo, pr_number, token)
    nudge_gate(repo, token, pull)
    print(f"Recorded dispatch failure for request {request_id} on PR #{pr_number}.")
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number = int(os.environ["PR_NUMBER"])
    head_sha = validate_sha(os.environ["HEAD_SHA"], "requested head SHA")
    request_id = validate_request_id(os.environ["REQUEST_ID"])
    comment_id = int(os.environ["COMMENT_ID"])
    source = preview_source()
    parsed_args = parse_command_args(os.environ.get("COMMAND_ARGS", ""))

    pull = fetch_pull(repo, pr_number, token)
    live_head = validate_open_main_pull(pull, pr_number)
    if live_head != head_sha:
        raise RecipeSmokeError(
            f"PR #{pr_number} head moved from {head_sha[:12]} to {live_head[:12]} after the trigger; "
            "this request is stale. Re-comment /ci recipe on the new commit."
        )
    existing = find_state_comment(repo, pr_number, token)
    if existing is None:
        raise RecipeSmokeError(
            "No registered /ci recipe request exists for this PR; manual or unregistered dispatches "
            "never affect the merge gate. Trigger via a /ci recipe PR comment."
        )
    meta = existing["meta"]
    request = meta.get("request") or {}
    if request.get("request_id") != request_id:
        raise RecipeSmokeError(f"Request {request_id} was superseded by newer request {request.get('request_id')!r}.")
    existing_id = existing["comment_id"]

    if parsed_args["preview_url"] is not None:
        preview_url, preview_pr = validate_preview_url(str(parsed_args["preview_url"]), source)
        if parsed_args["recipe_pr"] is not None and preview_pr != parsed_args["recipe_pr"]:
            raise RecipeSmokeError(
                f"--preview-url points at PR #{preview_pr} preview but --recipe-pr is {parsed_args['recipe_pr']}."
            )
    else:
        preview_pr = parsed_args["recipe_pr"] or pr_number
        preview_url = default_preview_url(source, preview_pr)

    hf_id = parsed_args["recipe"]
    if hf_id is None:
        files = fetch_pr_files(repo, pr_number, token)
        recipes = recipe_ids_from_changed_files(files)
        if not recipes:
            raise RecipeSmokeError(
                "This PR does not add or modify an existing Recipe YAML under recipes/overlays or recipes/models "
                "(removed Recipe files are ignored). Pass --recipe <hf_id> to smoke-test a specific preview Recipe."
            )
        if len(recipes) > 1:
            raise RecipeSmokeError(
                "This PR changes multiple Recipes: "
                + ", ".join(f"`{item}`" for item in recipes)
                + ". Re-comment with --recipe <hf_id> to choose one."
            )
        hf_id = recipes[0]

    metadata = fetch_json(metadata_url(preview_url, hf_id))
    hardware, variant = select_recipe_selection(metadata, hf_id, parsed_args["hardware"], parsed_args["variant"])
    render = fetch_json(render_url(preview_url, hf_id, hardware, variant))
    metadata_commit = _extract_commit_from_object(metadata, source)
    render_commit = _extract_commit_from_object(render, source)
    if metadata_commit and render_commit and not sha_matches(metadata_commit, render_commit):
        raise RecipeSmokeError(
            f"Recipe preview changed between metadata ({metadata_commit[:12]}) and render "
            f"({render_commit[:12]}) reads; wait for the preview deployment to settle and retry."
        )
    preview_commit = render_commit or metadata_commit
    if not preview_commit:
        raise RecipeSmokeError(
            "Recipe preview response does not expose its rendered source commit SHA, so the preview "
            "cannot be bound to the PR head. Wait for the preview rebuild or renderer support and retry."
        )
    if not sha_matches(preview_commit, head_sha):
        raise RecipeSmokeError(
            f"Recipe preview render is for commit {preview_commit[:12]}, but PR head is {head_sha[:12]}. "
            "Wait for the Recipes Preview rebuild and re-comment /ci recipe."
        )
    digest = preview_digest(metadata, render, source, preview_url)
    spec = build_probe_spec(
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

    meta["updated_at"] = utc_now()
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
            "updated_at": utc_now(),
        }
    )
    meta["request"] = request
    visible = visible_request_body(
        meta,
        title="/ci recipe smoke: ⏳ prepared",
        lines=[
            f"- Request: `{request_id}` (trigger comment `{comment_id}`)",
            f"- PR head: `{head_sha}`",
            f"- Recipe: `{hf_id}` (`{hardware}` / `{variant}`)",
            f"- Preview: {preview_url} (PR #{preview_pr}, commit `{preview_commit or 'not exposed'}`)",
            f"- Preview digest: `{digest[:16]}`",
            "",
            f"The pending `{RECIPE_LABEL}` gate stays set until the NPU smoke probe succeeds.",
        ],
    )
    upsert_state_comment(repo, pr_number, token, meta, visible, existing_id)

    if args.output:
        Path(args.output).write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    outputs = {
        "spec_b64": spec_b64,
        "head_sha": head_sha,
        "request_id": request_id,
        "hf_id": hf_id,
        "hardware": hardware,
        "variant": variant,
        "preview_url": preview_url,
        "preview_pr": str(preview_pr),
        "preview_commit": preview_commit or "",
        "preview_digest": digest,
        "runner": spec["runner"],
        "chip": spec["chip"],
        "soc_version": spec["soc_version"],
        "display_name": f"{hf_id} {hardware}/{variant}",
    }
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            for key, value in outputs.items():
                if "\n" in value or "\r" in value:
                    raise RecipeSmokeError(f"Refusing to write multiline output {key}.")
                handle.write(f"{key}={value}\n")
    print(
        f"Resolved /ci recipe smoke for PR #{pr_number} @ {head_sha[:12]} request {request_id}: "
        f"{hf_id} ({hardware}/{variant}) preview PR #{preview_pr} commit={preview_commit or 'unexposed'} "
        f"digest={digest[:12]} -> {spec['runner']} ({spec['required_npus']} NPU(s), chip={spec['chip']}).",
        flush=True,
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    repo, token = command_env()
    pr_number = args.pr_number
    request_id = validate_request_id(args.request_id)
    comment_id = int(args.comment_id)
    if args.result == "cancelled":
        print("Recipe-Smoke run was cancelled/superseded; leaving the PR state comment unchanged.")
        return 0
    pull = fetch_pull(repo, pr_number, token)
    existing = find_state_comment(repo, pr_number, token)
    if existing is None:
        print("No registered /ci recipe request state comment exists; ignoring unregistered run result.")
        return 0
    meta = new_meta(repo, pr_number, existing["meta"])
    request = meta.get("request") or {}
    if request.get("request_id") != request_id:
        print(
            f"Report for request {request_id} is stale "
            f"(current request {request.get('request_id')!r}); skipping update."
        )
        return 0
    if isinstance(request.get("comment_id"), int) and request["comment_id"] > comment_id:
        print("Report belongs to an older trigger comment; skipping update.")
        return 0
    head_sha = validate_sha(args.head_sha or str(request.get("head_sha") or ""), "request head SHA")

    live_head = (pull.get("head") or {}).get("sha") or ""
    if live_head and live_head.lower() != head_sha:
        request.update(
            {
                "state": "stale",
                "error": f"PR head advanced to {live_head[:12]} during the run; retrigger /ci recipe.",
                "updated_at": utc_now(),
            }
        )
        meta["request"] = request
        visible = visible_request_body(
            meta,
            title="/ci recipe smoke: ⚠️ stale request",
            lines=[
                f"- Request: `{request_id}` (trigger comment `{comment_id}`)",
                f"- Recorded head: `{head_sha}`; current PR head: `{live_head}`",
                f"- The run result is not applied to the new head. Re-comment `/ci recipe` on `{live_head[:12]}`.",
            ],
        )
        upsert_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"] if existing else None)
        return 0

    scope = scope_key(args.hf_id or None, args.hardware or None, args.variant or None)
    effective_result = args.result
    error = args.error or ""
    if effective_result == "success" and (
        not args.hf_id or not args.hardware or not args.variant or not args.preview_digest
    ):
        effective_result = "failure"
        error = error or "smoke result is missing recipe/preview identity"
    if effective_result == "success":
        meta["scopes"][scope] = {
            "status": "success",
            "request_id": request_id,
            "head_sha": head_sha,
            "recipe_id": args.hf_id,
            "hardware": args.hardware,
            "variant": args.variant,
            "preview_url": args.preview_url or "",
            "preview_pr": args.preview_pr or None,
            "preview_commit": args.preview_commit or None,
            "preview_digest": args.preview_digest or "",
            "run_url": args.run_url or "",
            "updated_at": utc_now(),
        }
        meta["scopes"].pop("_preflight", None)
    else:
        meta["scopes"][scope] = {
            "status": "failure",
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
            "error": error,
            "updated_at": utc_now(),
        }

    request.update(
        {
            "state": effective_result,
            "error": error,
            "run_url": args.run_url or "",
            "recipe_id": args.hf_id or request.get("recipe_id"),
            "hf_id": args.hf_id or None,
            "hardware": args.hardware or None,
            "variant": args.variant or None,
            "preview_url": args.preview_url or request.get("preview_url"),
            "preview_pr": args.preview_pr or request.get("preview_pr"),
            "preview_commit": args.preview_commit or request.get("preview_commit"),
            "preview_digest": args.preview_digest or request.get("preview_digest"),
            "updated_at": utc_now(),
        }
    )
    meta["request"] = request
    failed_scopes = sorted(
        key
        for key, value in meta.get("scopes", {}).items()
        if isinstance(value, dict) and value.get("status") == "failure"
    )
    passed = effective_result == "success"
    lines = [
        f"- Request: `{request_id}` (trigger comment `{comment_id}`)",
        f"- PR head: `{head_sha}`",
        f"- Recipe: `{args.hf_id or 'unknown'}` (`{args.hardware or 'unknown'}` / `{args.variant or 'unknown'}`)",
        f"- Preview: {args.preview_url or 'unknown'} "
        f"(PR #{args.preview_pr or '?'}, commit `{args.preview_commit or 'not exposed'}`)",
        f"- Preview digest: `{(args.preview_digest or '')[:16] or 'unknown'}`",
        f"- Run: [Recipe-Smoke workflow]({args.run_url})" if args.run_url else "- Run: unknown",
    ]
    if passed:
        lines += [
            "",
            "The lightweight preview smoke request succeeded with HTTP 200 and non-empty text. "
            f"The `{RECIPE_LABEL}` label is cleared by the aggregator only when this request's scope "
            "succeeds and no scoped failure remains; `nightly-failure` is maintained independently.",
        ]
        if failed_scopes:
            lines.append(f"- Unresolved scoped failures remain: {', '.join(f'`{item}`' for item in failed_scopes)}")
        title = "/ci recipe smoke: ✅ passed"
    else:
        lines += [
            f"- Failure: {error or 'unknown'}",
            "",
            f"This `/ci recipe` request failed, so the `{RECIPE_LABEL}` label keeps the PR blocked until "
            "a later `/ci recipe` request for the same commit succeeds. Comment `/ci recipe` again to retry.",
        ]
        if failed_scopes:
            lines.append(f"- Unresolved scoped failures: {', '.join(f'`{item}`' for item in failed_scopes)}")
        title = "/ci recipe smoke: ❌ failed"
    visible = visible_request_body(meta, title=title, lines=lines)
    upsert_state_comment(repo, pr_number, token, meta, visible, existing["comment_id"] if existing else None)
    print(
        f"Recorded /ci recipe result {effective_result} for request {request_id} scope={scope} on PR #{pr_number}.",
        flush=True,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subcommands = parser.add_subparsers(dest="command", required=True)

    register = subcommands.add_parser("register", help="Persist the trigger request and mark gate pending")
    register.add_argument("--pr-number", type=int, required=True)
    register.add_argument("--head-sha", required=True)
    register.add_argument("--request-id", required=True)
    register.add_argument("--comment-id", type=int, required=True)
    register.add_argument("--actor", default="")
    register.set_defaults(func=cmd_register)

    resolve = subcommands.add_parser("resolve", help="Validate the PR preview and emit the probe spec")
    resolve.add_argument("--output", help="Write the resolved JSON probe spec to this path")
    resolve.add_argument("--github-output", help="Append workflow outputs to this GITHUB_OUTPUT file")
    resolve.set_defaults(func=cmd_resolve)

    report = subcommands.add_parser("report", help="Update the PR state/result comment")
    report.add_argument("--pr-number", type=int, required=True)
    report.add_argument("--request-id", required=True)
    report.add_argument("--comment-id", type=int, required=True)
    report.add_argument("--result", choices=("success", "failure", "cancelled", "skipped"), required=True)
    report.add_argument("--head-sha", required=True)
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

    dispatch = subcommands.add_parser("dispatch-failed", help="Record a failed workflow dispatch")
    dispatch.add_argument("--pr-number", type=int, required=True)
    dispatch.add_argument("--request-id", required=True)
    dispatch.add_argument("--comment-id", type=int, required=True)
    dispatch.add_argument("--error", default="")
    dispatch.set_defaults(func=cmd_mark_dispatch_failed)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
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


def _write_error_output(args: argparse.Namespace, message: str) -> None:
    output_path = getattr(args, "github_output", None)
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        handle.write(f"error={message.replace(chr(10), ' ')[:500]}\n")


if __name__ == "__main__":
    sys.exit(main())
