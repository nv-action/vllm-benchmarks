#!/usr/bin/env python3
"""Resolve, render and report the lightweight ``/ci recipe`` PR smoke gate.

The gate is intentionally small: for a Recipe PR, fetch the *PR preview*
renderer response (never the production recipes.vllm.ai site by default),
derive one minimal single-node SIT config from its ``vllm serve`` argv and
environment, run one basic ``curl`` "你好" chat completion, and report the
result. The ``Nightly Result Label`` bot watches the ``Recipe-Smoke`` workflow
and maintains the existing ``nightly-failure`` label (read by ``ci-gate``), so
a triggered smoke failure blocks merging while an untriggered Recipe PR is
never blocked.

Subcommands:
  resolve  Parse ``/ci recipe`` arguments, validate the PR preview and write
           the compact smoke spec consumed by the workflow job outputs.
  render   Local debug/dry-run: re-fetch the preview render for a resolved
           spec and write the minimal SIT YAML (the workflow passes the same
           YAML from ``resolve`` to the NPU job as base64).
  report   Create or update the single Recipe smoke result comment on the PR.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import nightly_recipe
import regex as re
import yaml

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
PREVIEW_URL_TEMPLATE = "https://vllm-recipes-git-preview-vllm-ascend-pr-{pr}-inferact-inc.vercel.app"
PREVIEW_HOST_RE = re.compile(r"^vllm-recipes-git-preview-vllm-ascend-pr-([1-9][0-9]*)-inferact-inc\.vercel\.app$")
HF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
RECIPE_FILE_RE = re.compile(r"^recipes/(?:overlays|models)/([^/]+)/([^/]+)\.ya?ml$")
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
RENDER_TIMEOUT_SECONDS = 20
MAX_JSON_BYTES = 2_000_000
MAX_PR_FILE_PAGES = 10
MAX_COMMENT_PAGES = 10
MAX_COMMAND_ARGS = 512
MAX_ARG_TOKENS = 16
CURL_TIMEOUT_SECONDS = 120
SMOKE_PROMPT = "你好"
SMOKE_MAX_TOKENS = 16
RESULT_COMMENT_MARKER = "<!-- recipe-smoke-result:vllm-ascend -->"

OPTION_KEYS = {
    "--recipe": "recipe",
    "--hardware": "hardware",
    "--variant": "variant",
    "--preview-url": "preview_url",
}

# Hardware names come from the recipes renderer taxonomy. Preference order is
# used only when the FO does not pass --hardware explicitly.
HARDWARE_PREFERENCE = (
    "ascend_910b",
    "ascend_910c",
    "ascend_950dt",
    "ascend_950pr",
    "ascend_950dt_8x",
    "ascend_950pr_8x",
)

# Smallest adequate runner per hardware. Keep these labels in sync with the
# runner pools referenced by .github/workflows/configs/nightly_config.yaml.
# /ci recipe runs only single-node Recipes; a Recipe needing more NPUs than
# these pools provide must go through /ci nightly <case>.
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
            4: "linux-aarch64-a5-4",
            8: "linux-aarch64-a5-8",
        },
    },
}
for _a5_name in ("ascend_950pr", "ascend_950dt_8x", "ascend_950pr_8x"):
    RUNNER_FAMILIES[_a5_name] = RUNNER_FAMILIES["ascend_950dt"]


class RecipeSmokeError(Exception):
    """User-facing failure of the lightweight Recipe smoke gate."""


def normalize_hf_id(value: str) -> str:
    """Validate a Hugging Face-style Recipe id from a path or comment."""
    hf_id = value.strip()
    if not HF_ID_RE.fullmatch(hf_id) or ".." in hf_id.split("/"):
        raise RecipeSmokeError(
            f"Invalid Recipe id {value!r}; expected '<org>/<model>' (letters, digits, '.', '_' and '-')."
        )
    return hf_id


def default_preview_url(pr_number: int) -> str:
    """The PR preview site URL produced by vllm-project/recipes."""
    if pr_number <= 0:
        raise RecipeSmokeError(f"Invalid PR number: {pr_number}")
    return PREVIEW_URL_TEMPLATE.format(pr=pr_number)


def validate_preview_url(url: str, pr_number: int) -> str:
    """Accept only the trusted Recipe PR preview host for this PR."""
    parsed = urllib.parse.urlsplit(url.strip())
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or parsed.port is not None
    ):
        raise RecipeSmokeError(
            "--preview-url must be an https origin without path, query or fragment, "
            f"for example {default_preview_url(pr_number)}."
        )
    host = (parsed.hostname or "").lower()
    match = PREVIEW_HOST_RE.fullmatch(host)
    if match is None:
        raise RecipeSmokeError(
            "--preview-url must be a Recipe PR preview site "
            f"(https://vllm-recipes-git-preview-vllm-ascend-pr-<PR>-inferact-inc.vercel.app); got {host or url!r}."
        )
    if int(match.group(1)) != pr_number:
        raise RecipeSmokeError(
            f"--preview-url points at PR #{match.group(1)} preview, but this comment is on PR #{pr_number}."
        )
    return f"https://{host}"


def parse_command_args(raw: str) -> dict[str, str | None]:
    """Parse the optional ``/ci recipe`` arguments."""
    raw = (raw or "").strip()
    if len(raw) > MAX_COMMAND_ARGS:
        raise RecipeSmokeError(f"/ci recipe arguments are too long (max {MAX_COMMAND_ARGS} characters).")
    try:
        tokens = shlex.split(raw)
    except ValueError as error:
        raise RecipeSmokeError(f"Could not parse /ci recipe arguments: {error}") from None
    if len(tokens) > MAX_ARG_TOKENS:
        raise RecipeSmokeError(f"Too many /ci recipe arguments (max {MAX_ARG_TOKENS}).")

    parsed: dict[str, str | None] = {"recipe": None, "hardware": None, "variant": None, "preview_url": None}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        flag, equals, inline = token.partition("=")
        key = OPTION_KEYS.get(flag)
        if key is None:
            raise RecipeSmokeError(
                f"Unknown /ci recipe argument {token!r}. "
                "Supported options: --recipe <hf_id>, --hardware <hw>, --variant <variant>, --preview-url <url>."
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
    for key in ("hardware", "variant"):
        if parsed[key] is not None:
            value = str(parsed[key])
            if not IDENTIFIER_RE.fullmatch(value):
                raise RecipeSmokeError(f"Invalid --{key} value {value!r}.")
            parsed[key] = value
    return parsed


def recipe_ids_from_files(files: list[str]) -> list[str]:
    """Derive Recipe ids from changed recipe YAML paths, sorted and unique."""
    recipe_ids = set()
    for path in files:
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


def fetch_pr_files(repo: str, pr_number: int, token: str) -> list[str]:
    """Return all changed file paths (including renames) for ``pr_number``."""
    paths: list[str] = []
    for page in range(1, MAX_PR_FILE_PAGES + 1):
        batch = _gh_json("GET", f"/repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}", token)
        if not isinstance(batch, list):
            raise RecipeSmokeError(f"Unexpected pull request file list for PR #{pr_number}.")
        for item in batch:
            if not isinstance(item, dict):
                continue
            for key in ("filename", "previous_filename"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    paths.append(value)
        if len(batch) < 100:
            break
    return paths


def fetch_json(url: str, timeout: int = RENDER_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Fetch a preview JSON endpoint with a bounded size and clear errors."""
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "vllm-ascend-recipe-smoke"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_JSON_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise RecipeSmokeError(
            f"Recipe preview returned HTTP {error.code} for {url}. "
            "The preview deployment may not be ready for this PR commit; wait for the "
            "Recipes Preview workflow and re-comment /ci recipe."
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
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
    return nightly_recipe.recipe_url(
        {"hf_id": hf_id, "hardware": hardware, "variant": variant, "deploy_type": "single_node"},
        site=preview_base,
    )


def select_recipe_selection(
    metadata: dict[str, Any],
    hf_id: str,
    requested_hardware: str | None,
    requested_variant: str | None,
) -> tuple[str, str]:
    """Choose the Ascend hardware/variant to smoke-test from preview metadata."""
    if metadata.get("hf_id") != hf_id:
        raise RecipeSmokeError(f"Recipe preview metadata is for {metadata.get('hf_id')!r}, expected {hf_id!r}.")
    meta = metadata.get("meta")
    if not isinstance(meta, dict):
        raise RecipeSmokeError("Recipe preview metadata is missing the 'meta' object.")
    hardware_status = meta.get("hardware")
    if not isinstance(hardware_status, dict) or not hardware_status:
        raise RecipeSmokeError("Recipe preview metadata is missing 'meta.hardware'.")
    supported_variants = meta.get("supported_variants")
    if not isinstance(supported_variants, dict):
        supported_variants = {}
    default_variants = meta.get("default_variant")
    if not isinstance(default_variants, dict):
        default_variants = {}

    def has_variants(hardware: str) -> bool:
        return bool(supported_variants.get(hardware)) or hardware in default_variants

    available = [
        hw for hw in HARDWARE_PREFERENCE if hardware_status.get(hw) in ("verified", "supported") and has_variants(hw)
    ]
    if requested_hardware:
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
        hardware = available[0]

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
        if not variant:
            raise RecipeSmokeError(f"Could not choose a variant for {hardware}.")
    return hardware, variant


def launch_flag_int(argv: list[str], flags: tuple[str, ...], default: int = 1) -> int:
    """Read an integer launch flag; return ``default`` when absent."""
    value: str | None = None
    for index, arg in enumerate(argv):
        for flag in flags:
            if arg == flag and index + 1 < len(argv):
                value = argv[index + 1]
            elif arg.startswith(f"{flag}="):
                value = arg.split("=", 1)[1]
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        raise RecipeSmokeError(f"Recipe flag {flags[0]} must be an integer, got {value!r}.") from None
    if parsed <= 0:
        raise RecipeSmokeError(f"Recipe flag {flags[0]} must be positive, got {parsed}.")
    return parsed


def required_device_count(argv: list[str]) -> int:
    """Estimate NPUs required by a single-node Recipe launch command."""
    tp = launch_flag_int(argv, ("--tensor-parallel-size",))
    dp = launch_flag_int(argv, ("--data-parallel-size-local", "--data-parallel-size"))
    pp = launch_flag_int(argv, ("--pipeline-parallel-size",))
    cp = launch_flag_int(argv, ("--prefill-context-parallel-size",))
    return tp * dp * pp * cp


def runner_for(hardware: str, required_npus: int) -> tuple[str, str, str]:
    """Return ``(runner_label, chip, soc_version)`` for the Recipe hardware."""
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
    """Validate the preview renderer response and return its ``vllm serve`` argv."""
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
    argv, _env = nightly_recipe.serve_launch(render)
    return argv


def build_smoke_spec(
    pr_number: int,
    head_sha: str,
    hf_id: str,
    hardware: str,
    variant: str,
    preview_base: str,
    render: dict[str, Any],
) -> dict[str, Any]:
    """Build the compact spec passed from prepare to the NPU smoke job."""
    argv = validate_render(render, hf_id, hardware, variant)
    required_npus = required_device_count(argv)
    runner, chip, soc_version = runner_for(hardware, required_npus)
    return {
        "pr_number": pr_number,
        "head_sha": head_sha,
        "hf_id": hf_id,
        "hardware": hardware,
        "variant": variant,
        "preview_base_url": preview_base,
        "metadata_url": metadata_url(preview_base, hf_id),
        "render_url": render_url(preview_base, hf_id, hardware, variant),
        "deploy_type": "single_node",
        "model": argv[2],
        "required_npus": required_npus,
        "runner": runner,
        "chip": chip,
        "soc_version": soc_version,
    }


def build_sit_config(render: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Convert one single-node Recipe render into the minimal SIT smoke config."""
    argv, env = nightly_recipe.serve_launch(render)
    model = argv[2]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{spec['hf_id']}-{spec['hardware']}-{spec['variant']}").strip("-")
    case = {
        "name": f"recipe-smoke-{slug}",
        "model": model,
        "envs": nightly_recipe.recipe_envs(env),
        "server_cmd": nightly_recipe.sit_server_args(argv[3:]),
        "test_content": ["curl_smoke"],
        "prompts": [SMOKE_PROMPT],
        "api_keyword_args": {"max_tokens": SMOKE_MAX_TOKENS},
        "curl_timeout_seconds": CURL_TIMEOUT_SECONDS,
    }
    return {
        "recipe": {
            "hf_id": spec["hf_id"],
            "hardware": spec["hardware"],
            "variant": spec["variant"],
            "deploy_type": "single_node",
        },
        "test_cases": [case],
    }


def print_smoke_banner(spec: dict[str, Any], config: dict[str, Any]) -> None:
    case = config["test_cases"][0]
    border = "#" * 80
    print(border, flush=True)
    print("#  RECIPE SMOKE: lightweight /ci recipe preview gate", flush=True)
    print(border, flush=True)
    print(f"Recipe  : {spec['hf_id']} ({spec['hardware']} / {spec['variant']})", flush=True)
    print(f"Preview : {spec['preview_base_url']}", flush=True)
    print(f"Render  : {spec['render_url']}", flush=True)
    print(f"Model   : {case['model']}", flush=True)
    print(f"Serve   : vllm serve {case['model']} {' '.join(case['server_cmd'])}", flush=True)
    print(f"Env     : {json.dumps(case['envs'], sort_keys=True)}", flush=True)
    print(f"Smoke   : curl /v1/chat/completions {SMOKE_PROMPT!r} (max_tokens={SMOKE_MAX_TOKENS})", flush=True)
    print(border, flush=True)


def write_github_output(path: str | None, values: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def cmd_resolve(args: argparse.Namespace) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    pr_number = int(os.environ["PR_NUMBER"])
    parsed_args = parse_command_args(os.environ.get("COMMAND_ARGS", ""))
    preview_base = validate_preview_url(parsed_args["preview_url"] or default_preview_url(pr_number), pr_number)

    pull = _gh_json("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if not isinstance(pull, dict):
        raise RecipeSmokeError(f"Could not read pull request #{pr_number}.")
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

    hf_id = parsed_args["recipe"]
    if hf_id is None:
        changed_files = fetch_pr_files(repo, pr_number, token)
        recipes = recipe_ids_from_files(changed_files)
        if not recipes:
            raise RecipeSmokeError(
                "This PR does not change a Recipe YAML under recipes/overlays or recipes/models. "
                "Pass --recipe <hf_id> to smoke-test a different preview Recipe."
            )
        if len(recipes) > 1:
            raise RecipeSmokeError(
                "This PR changes multiple Recipes: "
                + ", ".join(f"`{item}`" for item in recipes)
                + ". Re-comment with --recipe <hf_id> to choose one."
            )
        hf_id = recipes[0]

    meta = fetch_json(metadata_url(preview_base, hf_id))
    hardware, variant = select_recipe_selection(
        meta,
        hf_id,
        parsed_args["hardware"],
        parsed_args["variant"],
    )
    render = fetch_json(render_url(preview_base, hf_id, hardware, variant))
    spec = build_smoke_spec(pr_number, head_sha, hf_id, hardware, variant, preview_base, render)
    config = build_sit_config(render, spec)
    print_smoke_banner(spec, config)
    if args.output:
        Path(args.output).write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    write_github_output(
        args.github_output,
        {
            "spec_json": json.dumps(spec, ensure_ascii=False, separators=(",", ":")),
            "config_b64": base64.b64encode(
                yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")
            ).decode("ascii"),
            "head_sha": head_sha,
            "hf_id": hf_id,
            "hardware": hardware,
            "variant": variant,
            "preview_url": preview_base,
            "runner": spec["runner"],
            "chip": spec["chip"],
            "soc_version": spec["soc_version"],
            "display_name": f"{hf_id} {hardware}/{variant}",
        },
    )
    print(
        f"Resolved /ci recipe smoke for PR #{pr_number} @ {head_sha[:12]}: "
        f"{hf_id} ({hardware}/{variant}) -> {spec['runner']} "
        f"({spec['required_npus']} NPU(s), chip={spec['chip']}).",
        flush=True,
    )
    return 0


def _load_spec_file(path: str) -> dict[str, Any]:
    try:
        spec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RecipeSmokeError(f"Could not read Recipe smoke spec {path}: {error}") from None
    if not isinstance(spec, dict):
        raise RecipeSmokeError(f"Recipe smoke spec {path} is not a JSON object.")
    for key in ("hf_id", "hardware", "variant", "preview_base_url", "pr_number"):
        if not spec.get(key):
            raise RecipeSmokeError(f"Recipe smoke spec is missing {key!r}.")
    preview_base = validate_preview_url(str(spec["preview_base_url"]), int(spec["pr_number"]))
    if preview_base != str(spec["preview_base_url"]).rstrip("/"):
        raise RecipeSmokeError("Recipe smoke spec preview_base_url is not canonical.")
    return spec


def cmd_render(args: argparse.Namespace) -> int:
    spec = _load_spec_file(args.spec_file)
    preview_base = str(spec["preview_base_url"]).rstrip("/")
    render = fetch_json(render_url(preview_base, str(spec["hf_id"]), str(spec["hardware"]), str(spec["variant"])))
    config = build_sit_config(render, spec)
    print_smoke_banner(spec, config)
    Path(args.output).write_text(
        yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return 0


def build_result_comment(
    result: str,
    *,
    run_url: str,
    head_sha: str | None,
    hf_id: str | None,
    hardware: str | None,
    variant: str | None,
    preview_url: str | None,
    error: str | None,
) -> str:
    passed = result == "success"
    icon = "✅" if passed else "❌"
    status = "passed" if passed else "failed"
    lines = [
        RESULT_COMMENT_MARKER,
        f"### /ci recipe smoke: {icon} {status}",
        "",
    ]
    if hf_id:
        selection = f"`{hardware or 'unknown'}` / `{variant or 'unknown'}`" if (hardware or variant) else "default"
        lines.append(f"- Recipe: `{hf_id}` ({selection})")
    if head_sha:
        lines.append(f"- Tested commit: `{head_sha[:12]}`")
    if preview_url:
        lines.append(f"- Recipe preview source: {preview_url}")
    if run_url:
        lines.append(f"- Run: [Recipe-Smoke workflow]({run_url})")
    lines.append("")
    if passed:
        lines.append(
            "The lightweight Recipe smoke request succeeded and returned a non-empty response. "
            "`ci-gate` reflects the live `nightly-failure` label, which stays set only while "
            "another triggered nightly/recipe run is failing."
        )
    else:
        if error:
            lines.append(f"Failure: {error}")
            lines.append("")
        lines.append(
            "This triggered `/ci recipe` run failed, so the `nightly-failure` label blocks merging "
            "until a later `/ci recipe` run passes. Fix the Recipe or preview build, then re-comment "
            "`/ci recipe` (add `--recipe`, `--hardware`, or `--variant` if needed)."
        )
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    pr_number = args.pr_number
    body = build_result_comment(
        args.result,
        run_url=args.run_url,
        head_sha=args.head_sha or None,
        hf_id=args.hf_id or None,
        hardware=args.hardware or None,
        variant=args.variant or None,
        preview_url=args.preview_url or None,
        error=args.error or None,
    )
    existing_id: int | None = None
    for page in range(1, MAX_COMMENT_PAGES + 1):
        comments = _gh_json("GET", f"/repos/{repo}/issues/{pr_number}/comments?per_page=100&page={page}", token)
        if not isinstance(comments, list):
            raise RecipeSmokeError(f"Could not list comments on PR #{pr_number}.")
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            comment_body = comment.get("body") or ""
            if comment_body.startswith(RESULT_COMMENT_MARKER):
                existing_id = int(comment["id"])
                break
        if existing_id is not None or len(comments) < 100:
            break
    if existing_id is None:
        _gh_json("POST", f"/repos/{repo}/issues/{pr_number}/comments", token, {"body": body})
        print(f"Posted /ci recipe smoke result comment on PR #{pr_number}.", flush=True)
    else:
        _gh_json("PATCH", f"/repos/{repo}/issues/comments/{existing_id}", token, {"body": body})
        print(f"Updated /ci recipe smoke result comment {existing_id} on PR #{pr_number}.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subcommands = parser.add_subparsers(dest="command", required=True)

    resolve = subcommands.add_parser("resolve", help="Validate the PR preview and emit the smoke spec")
    resolve.add_argument("--output", help="Write the resolved JSON spec to this path")
    resolve.add_argument("--github-output", help="Append workflow outputs to this GITHUB_OUTPUT file")
    resolve.set_defaults(func=cmd_resolve)

    render = subcommands.add_parser("render", help="Render the minimal SIT smoke config")
    render.add_argument("--spec-file", required=True, help="Resolved smoke spec JSON")
    render.add_argument("--output", required=True, help="Output SIT config YAML path")
    render.set_defaults(func=cmd_render)

    report = subcommands.add_parser("report", help="Create or update the PR result comment")
    report.add_argument("--pr-number", type=int, required=True)
    report.add_argument("--run-url", default="")
    report.add_argument("--result", choices=("success", "failure", "cancelled", "skipped"), required=True)
    report.add_argument("--head-sha", default="")
    report.add_argument("--hf-id", default="")
    report.add_argument("--hardware", default="")
    report.add_argument("--variant", default="")
    report.add_argument("--preview-url", default="")
    report.add_argument("--error", default="")
    report.set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RecipeSmokeError as error:
        print(f"::error::{error}", file=sys.stderr)
        if getattr(args, "github_output", None):
            write_github_output(args.github_output, {"error": str(error).replace("\n", " ")[:500]})
        return 1


if __name__ == "__main__":
    sys.exit(main())
