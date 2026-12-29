"""Stdlib-only recipe helpers shared by the CPU resolver and NPU probe."""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import quote, urlencode

RECIPE_SITE = "https://recipes.vllm.ai"
SIT_SERVICE_FLAGS = {"--host", "--port", "--served-model-name"}
ENV_REFERENCE_KEYS = {"LD_PRELOAD", "LD_LIBRARY_PATH"}
ENV_REFERENCE_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
PLACEHOLDER_RE = re.compile(r"\$(\w+)|\$\{(\w+)\}")


def recipe_url(recipe: dict[str, Any], site: str = RECIPE_SITE) -> str:
    base = site.rstrip("/")
    model = quote(recipe["hf_id"], safe="/")
    if recipe.get("deploy_type") == "pd_cluster":
        return f"{base}/{model}/presets/{quote(recipe['preset'], safe='')}.json"
    query = urlencode(
        {
            "hardware": recipe["hardware"],
            "variant": recipe["variant"],
            "frontend": "python",
            "nodes": recipe.get("nodes", 1),
        }
    )
    return f"{base}/{model}.json?{query}"


def sit_server_args(args: list[str], port_var: str = "$SERVER_PORT") -> list[str]:
    result: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        flag, equals, _ = arg.partition("=")
        if flag.replace("_", "-") in SIT_SERVICE_FLAGS:
            if not equals:
                next(remaining, None)
        else:
            result.append(arg)
    return [*result, "--port", port_var]


def expand_env_references(env: dict[str, str]) -> dict[str, str]:
    def repl(match: re.Match[str]) -> str:
        return os.environ.get(match.group(1) or match.group(2), "")

    return {
        key: ENV_REFERENCE_RE.sub(repl, value) if key in ENV_REFERENCE_KEYS else value for key, value in env.items()
    }


def expand_placeholders(args: list[str], env: dict[str, str]) -> list[str]:
    return [PLACEHOLDER_RE.sub(lambda m: str(env.get(m.group(1) or m.group(2), m.group(0))), arg) for arg in args]
