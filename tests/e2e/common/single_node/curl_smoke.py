"""Pure helpers for the lightweight ``/ci recipe`` curl smoke request.

The helpers here have no vLLM or NPU imports so the same request contract can
be unit-tested on CPU. ``test_single_node.py`` runs the command on the NPU
runner and validates the server response with ``validate_smoke_response``.
"""

from __future__ import annotations

import json
from typing import Any

DUMMY_API_KEY = "token-abc123"
SMOKE_PROMPT = "你好"
DEFAULT_MAX_TOKENS = 16
DEFAULT_TIMEOUT_SECONDS = 120


def build_chat_payload(
    model: str,
    prompt: str = SMOKE_PROMPT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> dict[str, Any]:
    """Build the single non-streaming chat completion request."""
    return {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": int(max_tokens),
        "stream": False,
    }


def build_curl_command(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    api_key: str = DUMMY_API_KEY,
) -> list[str]:
    """Build a dependency-free ``curl`` command with a hard max-time."""
    return [
        "curl",
        "--silent",
        "--show-error",
        "--max-time",
        str(int(timeout_seconds)),
        "--write-out",
        "\n%{http_code}",
        "--header",
        "Content-Type: application/json",
        "--header",
        f"Authorization: Bearer {api_key}",
        "--data-binary",
        json.dumps(payload, ensure_ascii=False),
        url,
    ]


def parse_curl_output(stdout: str) -> tuple[int, dict[str, Any] | None, str]:
    """Split curl's ``<body>\\n<http_code>`` output into status, JSON and raw body."""
    body, separator, status_text = stdout.rpartition("\n")
    if not separator:
        return 0, None, stdout.strip()
    try:
        status = int(status_text.strip())
    except ValueError:
        return 0, None, stdout.strip()
    if status != 200:
        return status, None, body.strip()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return status, None, body.strip()
    return status, parsed if isinstance(parsed, dict) else None, body.strip()


def _message_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"].strip())
        return "".join(parts).strip()
    return ""


def extract_response_text(payload: dict[str, Any]) -> str:
    """Return the first non-empty text field in an OpenAI-compatible response."""
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return ""
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            for key in ("content", "reasoning_content", "reasoning"):
                text = _message_text(message.get(key))
                if text:
                    return text
        for key in ("text", "delta"):
            text = _message_text(choice.get(key))
            if text:
                return text
    return ""


def validate_smoke_response(stdout: str) -> str:
    """Validate one curl smoke response and return its non-empty reply text."""
    status, payload, body = parse_curl_output(stdout)
    if status == 0:
        raise ValueError(f"curl smoke request produced no HTTP status: {body[:500]}")
    if status != 200:
        raise ValueError(f"curl smoke request failed with HTTP {status}: {body[:500]}")
    if payload is None:
        raise ValueError(f"curl smoke response is not a JSON object: {body[:500]}")
    text = extract_response_text(payload)
    if not text:
        raise ValueError(f"curl smoke response returned empty text: {body[:500]}")
    return text
