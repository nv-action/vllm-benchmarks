#!/usr/bin/env python3
"""Trusted single-node Recipe smoke probe for ``/ci recipe``.

This script comes from the default-branch checkout and never imports or runs
PR-tree test code. It starts the Recipe's ``vllm serve`` command, waits for
``/health`` to return HTTP 200, sends exactly one ``curl`` chat request with
the prompt "你好", validates HTTP 200 + non-empty text, and writes a small
evidence JSON that a separate always-run verification step checks.

The server process is terminated in a ``finally`` block. Only environment
references for ``LD_PRELOAD`` / ``LD_LIBRARY_PATH`` are expanded here, on the
NPU runner, matching the existing Nightly Recipe behaviour.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import recipe_common

SMOKE_PROMPT = "你好"
SMOKE_MAX_TOKENS = 16
CURL_TIMEOUT_SECONDS = 120
DEFAULT_STARTUP_TIMEOUT_SECONDS = 1800
EVIDENCE_SCHEMA = "recipe-smoke-evidence/v1"
DUMMY_API_KEY = "token-abc123"


class ProbeError(Exception):
    """A failed smoke probe with a concise human-readable reason."""


def build_chat_payload(
    model: str,
    prompt: str = SMOKE_PROMPT,
    max_tokens: int = SMOKE_MAX_TOKENS,
) -> dict[str, Any]:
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
    timeout_seconds: int = CURL_TIMEOUT_SECONDS,
    api_key: str = DUMMY_API_KEY,
) -> list[str]:
    return [
        "curl",
        "--silent",
        "--show-error",
        "--noproxy",
        "*",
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
    status, payload, body = parse_curl_output(stdout)
    if status == 0:
        raise ProbeError(f"curl smoke request produced no HTTP status: {body[:500]}")
    if status != 200:
        raise ProbeError(f"curl smoke request failed with HTTP {status}: {body[:500]}")
    if payload is None:
        raise ProbeError(f"curl smoke response is not a JSON object: {body[:500]}")
    text = extract_response_text(payload)
    if not text:
        raise ProbeError(f"curl smoke response returned empty text: {body[:500]}")
    return text


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def expand_serve_args(args: list[str], env: dict[str, str]) -> list[str]:
    """Expand ``$VAR`` / ``${VAR}`` command placeholders from the Recipe env."""
    return recipe_common.expand_placeholders(args, env)


def probe_server_argv(spec: dict[str, Any], port: int) -> tuple[list[str], dict[str, str]]:
    """Build the ``vllm serve`` argv and process environment for the probe."""
    raw_env = spec.get("env") or {}
    if not isinstance(raw_env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw_env.items()
    ):
        raise ProbeError("Smoke spec env must map strings to strings.")
    env = recipe_common.expand_env_references(raw_env)
    env["SERVER_PORT"] = str(port)
    serve_args = spec.get("serve_args")
    if not isinstance(serve_args, list) or not all(isinstance(arg, str) for arg in serve_args):
        raise ProbeError("Smoke spec serve_args must be a list of strings.")
    argv = ["vllm", "serve", str(spec["model"]), *expand_serve_args(serve_args, env)]
    if "--port" not in argv:
        argv.extend(["--port", str(port)])
    process_env = os.environ.copy()
    process_env["VLLM_WORKER_MULTIPROC_METHOD"] = process_env.get("VLLM_WORKER_MULTIPROC_METHOD", "spawn")
    process_env.update(env)
    return argv, process_env


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError:
        return ""


def wait_for_health(
    proc: subprocess.Popen,
    port: int,
    *,
    timeout_seconds: float,
    poll_interval: float = 2.0,
    request_timeout: float = 5.0,
) -> None:
    """Wait until ``/health`` returns HTTP 200 or fail on exit/timeout."""
    health_url = f"http://127.0.0.1:{port}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_seconds
    last_error = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ProbeError(f"vllm serve exited before /health became ready (exit {proc.returncode}).")
        remaining = max(0.1, deadline - time.monotonic())
        request = urllib.request.Request(health_url, method="GET")
        try:
            with opener.open(request, timeout=min(request_timeout, remaining)) as response:
                if response.status == 200:
                    return
                last_error = f"HTTP {response.status}"
        except urllib.error.HTTPError as error:
            last_error = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = str(error)
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    raise ProbeError(f"/health did not return HTTP 200 within {timeout_seconds}s (last: {last_error}).")


def terminate_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                return
    else:
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
        else:
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


def _identity_evidence(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": EVIDENCE_SCHEMA,
        "repo": spec.get("repo"),
        "pr_number": spec.get("pr_number"),
        "head_sha": spec.get("head_sha"),
        "request_id": spec.get("request_id"),
        "preview_url": spec.get("preview_url"),
        "preview_pr": spec.get("preview_pr"),
        "preview_commit": spec.get("preview_commit"),
        "preview_digest": spec.get("preview_digest"),
        "recipe_id": spec.get("recipe_id"),
        "hardware": spec.get("hardware"),
        "variant": spec.get("variant"),
        "model": spec.get("model"),
    }


def write_evidence(path: Path, evidence: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")


def run_probe(
    spec: dict[str, Any],
    *,
    evidence_path: Path,
    log_path: Path,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
    poll_interval: float = 2.0,
    curl_timeout: int = CURL_TIMEOUT_SECONDS,
) -> int:
    """Run one Recipe service and exactly one inference request."""
    evidence = {**_identity_evidence(spec), "ok": False, "requests": 0}
    start_time = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc: subprocess.Popen | None = None
    log_handle = log_path.open("w", encoding="utf-8", errors="replace")
    try:
        port = pick_free_port()
        argv, env = probe_server_argv(spec, port)
        print(f"Starting Recipe server: {' '.join(argv)}", flush=True)
        proc = subprocess.Popen(
            argv,
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        wait_for_health(proc, port, timeout_seconds=startup_timeout, poll_interval=poll_interval)
        smoke = spec.get("smoke") or {}
        prompt = str(smoke.get("prompt") or SMOKE_PROMPT)
        max_tokens = int(smoke.get("max_tokens") or SMOKE_MAX_TOKENS)
        timeout_seconds = int(smoke.get("curl_timeout_seconds") or curl_timeout)
        payload = build_chat_payload(str(spec["model"]), prompt=prompt, max_tokens=max_tokens)
        url = f"http://127.0.0.1:{port}/v1/chat/completions"
        command = build_curl_command(url, payload, timeout_seconds=timeout_seconds)
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout_seconds + 15,
            check=False,
        )
        curl_stdout = completed.stdout.decode("utf-8", errors="replace")
        curl_stderr = completed.stderr.decode("utf-8", errors="replace")
        evidence["requests"] = 1
        if completed.returncode != 0:
            raise ProbeError(
                f"curl smoke request failed (exit {completed.returncode}): {curl_stderr.strip() or curl_stdout[:500]}"
            )
        text = validate_smoke_response(curl_stdout)
        status, payload_obj, _ = parse_curl_output(curl_stdout)
        evidence.update(
            {
                "ok": True,
                "http_status": status,
                "non_empty": bool(text.strip()),
                "response_chars": len(text),
                "response_preview": text[:80],
                "finish_reason": (payload_obj.get("choices", [{}])[0].get("finish_reason") if payload_obj else None),
                "duration_seconds": round(time.monotonic() - start_time, 3),
            }
        )
        print(f"Recipe smoke request succeeded (HTTP {status}, {len(text)} chars).", flush=True)
        return 0
    except (ProbeError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as error:
        evidence["error"] = str(error)
        evidence["duration_seconds"] = round(time.monotonic() - start_time, 3)
        if proc is not None and proc.poll() is not None:
            evidence["server_exit_code"] = proc.returncode
        print(f"::error::{error}", file=sys.stderr, flush=True)
        tail = _tail(log_path)
        if tail:
            print("--- vllm serve log tail ---", file=sys.stderr, flush=True)
            print(tail, file=sys.stderr, flush=True)
        return 1
    finally:
        if proc is not None:
            terminate_process_tree(proc)
        log_handle.close()
        write_evidence(evidence_path, evidence)


def verify_evidence(
    evidence_path: Path,
    *,
    expected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail closed unless the evidence proves exactly one successful request."""
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ProbeError(f"Recipe smoke evidence is missing or unreadable: {error}") from None
    if not isinstance(evidence, dict):
        raise ProbeError("Recipe smoke evidence is not a JSON object.")
    if evidence.get("schema") != EVIDENCE_SCHEMA:
        raise ProbeError(f"Unexpected Recipe smoke evidence schema: {evidence.get('schema')!r}")
    if evidence.get("ok") is not True:
        raise ProbeError(f"Recipe smoke evidence reports failure: {evidence.get('error') or 'unknown'}")
    if evidence.get("requests") != 1:
        raise ProbeError(f"Recipe smoke must execute exactly one request, evidence has {evidence.get('requests')!r}")
    if evidence.get("http_status") != 200:
        raise ProbeError(f"Recipe smoke request did not return HTTP 200: {evidence.get('http_status')!r}")
    if evidence.get("non_empty") is not True:
        raise ProbeError("Recipe smoke response was not non-empty.")
    for key, value in (expected or {}).items():
        if value is None:
            continue
        if evidence.get(key) != value:
            raise ProbeError(f"Recipe smoke evidence {key} mismatch: {evidence.get(key)!r} != {value!r}")
    return evidence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subcommands = parser.add_subparsers(dest="command", required=True)

    probe = subcommands.add_parser("probe", help="Start the Recipe service and run one curl request")
    probe.add_argument("--spec-file", required=True)
    probe.add_argument("--evidence-file", required=True)
    probe.add_argument("--log-file", required=True)
    probe.add_argument("--startup-timeout", type=float, default=DEFAULT_STARTUP_TIMEOUT_SECONDS)
    probe.add_argument("--poll-interval", type=float, default=2.0)

    verify = subcommands.add_parser("verify", help="Fail closed unless evidence proves one valid request")
    verify.add_argument("--evidence-file", required=True)
    verify.add_argument("--head-sha", default="")
    verify.add_argument("--request-id", default="")
    verify.add_argument("--recipe-id", default="")
    verify.add_argument("--preview-digest", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "probe":
            spec = json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                raise ProbeError("Recipe smoke spec is not a JSON object.")
            return run_probe(
                spec,
                evidence_path=Path(args.evidence_file),
                log_path=Path(args.log_file),
                startup_timeout=args.startup_timeout,
                poll_interval=args.poll_interval,
            )
        expected = {
            "head_sha": args.head_sha or None,
            "request_id": args.request_id or None,
            "recipe_id": args.recipe_id or None,
            "preview_digest": args.preview_digest or None,
        }
        verify_evidence(Path(args.evidence_file), expected=expected)
        print("Recipe smoke evidence verified: exactly one HTTP 200 non-empty response.", flush=True)
        return 0
    except ProbeError as error:
        print(f"::error::{error}", file=sys.stderr, flush=True)
        return 1
    except (OSError, json.JSONDecodeError, KeyError, ValueError) as error:
        print(f"::error::{error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
