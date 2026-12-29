#!/usr/bin/env python3
"""Trusted /ci recipe probe: launch one single-node server and send one curl 你好 request."""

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

PROMPT = "你好"
MAX_TOKENS = 16
CURL_TIMEOUT = 120
STARTUP_TIMEOUT = 1800
EVIDENCE_SCHEMA = "recipe-smoke-evidence/v1"
DUMMY_API_KEY = "token-abc123"


class ProbeError(Exception):
    pass


def build_chat_payload(model: str, prompt: str = PROMPT, max_tokens: int = MAX_TOKENS) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": int(max_tokens),
        "stream": False,
    }


def build_curl_command(
    url: str, payload: dict[str, Any], *, timeout_seconds: int = CURL_TIMEOUT, api_key: str = DUMMY_API_KEY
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
        "-H",
        "Content-Type: application/json",
        "-H",
        f"Authorization: Bearer {api_key}",
        "--data-binary",
        json.dumps(payload, ensure_ascii=False),
        url,
    ]


def parse_curl_output(stdout: str) -> tuple[int, dict[str, Any] | None, str]:
    body, sep, status_text = stdout.rpartition("\n")
    if not sep:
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


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "".join(
            item["text"].strip() for item in value if isinstance(item, dict) and isinstance(item.get("text"), str)
        ).strip()
    return ""


def extract_response_text(payload: dict[str, Any]) -> str:
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            for key in ("content", "reasoning_content", "reasoning"):
                text = _text(message.get(key))
                if text:
                    return text
        for key in ("text", "delta"):
            text = _text(choice.get(key))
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


def probe_server_argv(spec: dict[str, Any], port: int) -> tuple[list[str], dict[str, str]]:
    raw_env = spec.get("env") or {}
    if not isinstance(raw_env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()):
        raise ProbeError("Smoke spec env must map strings to strings.")
    env = recipe_common.expand_env_references(raw_env)
    env["SERVER_PORT"] = str(port)
    serve_args = spec.get("serve_args")
    if not isinstance(serve_args, list) or not all(isinstance(arg, str) for arg in serve_args):
        raise ProbeError("Smoke spec serve_args must be a list of strings.")
    argv = ["vllm", "serve", str(spec["model"]), *recipe_common.expand_placeholders(serve_args, env)]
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
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_seconds
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ProbeError(f"vllm serve exited before /health became ready (exit {proc.returncode}).")
        remaining = max(0.1, deadline - time.monotonic())
        request = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        try:
            with opener.open(request, timeout=min(request_timeout, remaining)) as response:
                if response.status == 200:
                    return
                last = f"HTTP {response.status}"
        except urllib.error.HTTPError as error:
            last = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last = str(error)
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    raise ProbeError(f"/health did not return HTTP 200 within {timeout_seconds}s (last: {last}).")


def terminate_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


def run_probe(
    spec: dict[str, Any],
    *,
    evidence_path: Path,
    log_path: Path,
    startup_timeout: float = STARTUP_TIMEOUT,
    poll_interval: float = 2.0,
    curl_timeout: int = CURL_TIMEOUT,
) -> int:
    evidence: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        **{
            key: spec.get(key)
            for key in (
                "repo",
                "pr_number",
                "head_sha",
                "request_id",
                "preview_url",
                "preview_pr",
                "preview_commit",
                "preview_digest",
                "recipe_id",
                "hardware",
                "variant",
                "model",
            )
        },
        "ok": False,
        "requests": 0,
    }
    started = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    proc: subprocess.Popen | None = None
    with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
        try:
            port = pick_free_port()
            argv, env = probe_server_argv(spec, port)
            print(f"Starting Recipe server: {' '.join(argv)}", flush=True)
            proc = subprocess.Popen(argv, env=env, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True)
            wait_for_health(proc, port, timeout_seconds=startup_timeout, poll_interval=poll_interval)
            smoke = spec.get("smoke") or {}
            payload = build_chat_payload(
                str(spec["model"]),
                str(smoke.get("prompt") or PROMPT),
                int(smoke.get("max_tokens") or MAX_TOKENS),
            )
            timeout_seconds = int(smoke.get("curl_timeout_seconds") or curl_timeout)
            command = build_curl_command(
                f"http://127.0.0.1:{port}/v1/chat/completions", payload, timeout_seconds=timeout_seconds
            )
            completed = subprocess.run(command, capture_output=True, timeout=timeout_seconds + 15, check=False)
            stdout = completed.stdout.decode("utf-8", errors="replace")
            stderr = completed.stderr.decode("utf-8", errors="replace")
            evidence["requests"] = 1
            if completed.returncode != 0:
                raise ProbeError(
                    f"curl smoke request failed (exit {completed.returncode}): {stderr.strip() or stdout[:500]}"
                )
            text = validate_smoke_response(stdout)
            status, _, _ = parse_curl_output(stdout)
            evidence.update(
                {
                    "ok": True,
                    "http_status": status,
                    "non_empty": bool(text.strip()),
                    "response_chars": len(text),
                    "response_preview": text[:80],
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            )
            print(f"Recipe smoke request succeeded (HTTP {status}, {len(text)} chars).", flush=True)
            return 0
        except (ProbeError, subprocess.TimeoutExpired, OSError, KeyError, ValueError) as error:
            evidence["error"] = str(error)
            evidence["duration_seconds"] = round(time.monotonic() - started, 3)
            if proc is not None and proc.poll() is not None:
                evidence["server_exit_code"] = proc.returncode
            print(f"::error::{error}", file=sys.stderr, flush=True)
            tail = _tail(log_path)
            if tail:
                print(tail, file=sys.stderr, flush=True)
            return 1
        finally:
            if proc is not None:
                terminate_process_tree(proc)
            evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")


def verify_evidence(evidence_path: Path, expected: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ProbeError(f"Recipe smoke evidence is missing or unreadable: {error}") from None
    if not isinstance(evidence, dict) or evidence.get("schema") != EVIDENCE_SCHEMA:
        raise ProbeError("Recipe smoke evidence has an unexpected schema.")
    if evidence.get("ok") is not True:
        raise ProbeError(f"Recipe smoke evidence reports failure: {evidence.get('error') or 'unknown'}")
    if evidence.get("requests") != 1 or evidence.get("http_status") != 200 or evidence.get("non_empty") is not True:
        raise ProbeError(
            "Recipe smoke must prove exactly one HTTP 200 non-empty request; "
            f"got requests={evidence.get('requests')!r}, status={evidence.get('http_status')!r}, "
            f"non_empty={evidence.get('non_empty')!r}"
        )
    for key, value in (expected or {}).items():
        if value is not None and evidence.get(key) != value:
            raise ProbeError(f"Recipe smoke evidence {key} mismatch: {evidence.get(key)!r} != {value!r}")
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    probe = sub.add_parser("probe")
    probe.add_argument("--spec-file", required=True)
    probe.add_argument("--evidence-file", required=True)
    probe.add_argument("--log-file", required=True)
    verify = sub.add_parser("verify")
    verify.add_argument("--evidence-file", required=True)
    for flag in ("--head-sha", "--request-id", "--recipe-id", "--preview-digest"):
        verify.add_argument(flag, default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "probe":
            spec = json.loads(Path(args.spec_file).read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                raise ProbeError("Recipe smoke spec is not a JSON object.")
            return run_probe(spec, evidence_path=Path(args.evidence_file), log_path=Path(args.log_file))
        expected = {
            "--head-sha": args.head_sha or None,
            "--request-id": args.request_id or None,
            "--recipe-id": args.recipe_id or None,
            "--preview-digest": args.preview_digest or None,
        }
        verify_evidence(
            Path(args.evidence_file),
            expected={
                "head_sha": expected["--head-sha"],
                "request_id": expected["--request-id"],
                "recipe_id": expected["--recipe-id"],
                "preview_digest": expected["--preview-digest"],
            },
        )
        print("Recipe smoke evidence verified: one HTTP 200 non-empty response.")
        return 0
    except (ProbeError, OSError, json.JSONDecodeError, KeyError, ValueError) as error:
        print(f"::error::{error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
