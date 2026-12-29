#
# Copyright (c) 2026 vLLM Ascend contributors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import recipe_smoke_probe as probe

SERVER_SCRIPT = r"""
import http.server
import json
import socketserver
import sys

port = int(sys.argv[1])
count_file = sys.argv[2]
mode = sys.argv[3]
state = {"health": 0, "chat": 0}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            state["health"] += 1
            if state["health"] <= 2:
                self.send_response(503)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_response(404)
            self.end_headers()
            return
        state["chat"] += 1
        with open(count_file, "w", encoding="utf-8") as handle:
            handle.write(str(state["chat"]))
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        if mode == "http500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"server error")
            return
        payload = {"choices": [{"message": {"content": "" if mode == "empty" else "你好！"}, "finish_reason": "stop"}]}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


with socketserver.TCPServer(("127.0.0.1", port), Handler) as server:
    server.serve_forever()
"""


def _spec() -> dict[str, Any]:
    return {
        "repo": "o/r",
        "pr_number": 42,
        "head_sha": "abc123def456",
        "request_id": "comment-7",
        "preview_url": probe_preview_url(),
        "preview_pr": 42,
        "preview_commit": "abc123def456",
        "preview_digest": "d" * 64,
        "recipe_id": "Qwen/Qwen3.8-27B",
        "hardware": "ascend_910b",
        "variant": "ascend_w8a8",
        "model": "Eco-Tech/Qwen3.8-27B-w8a8",
        "env": {},
        "serve_args": [],
        "smoke": {"prompt": "你好", "max_tokens": 16, "curl_timeout_seconds": 10},
    }


def probe_preview_url() -> str:
    return "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app"


def test_build_curl_command_sends_unicode_prompt_with_timeout() -> None:
    payload = probe.build_chat_payload("Eco-Tech/model")
    command = probe.build_curl_command("http://127.0.0.1:8000/v1/chat/completions", payload, timeout_seconds=90)
    assert command[0] == "curl"
    assert "--noproxy" in command
    assert command[command.index("--max-time") + 1] == "90"
    body = command[command.index("--data-binary") + 1]
    decoded = json.loads(body)
    assert decoded["model"] == "Eco-Tech/model"
    assert decoded["messages"] == [{"role": "user", "content": "你好"}]
    assert "你好" in body


def test_validate_smoke_response_accepts_non_empty_content_or_reasoning() -> None:
    body = json.dumps({"choices": [{"message": {"content": "你好！"}}]}, ensure_ascii=False)
    assert probe.validate_smoke_response(f"{body}\n200") == "你好！"
    reasoning = json.dumps({"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]})
    assert probe.validate_smoke_response(f"{reasoning}\n200") == "thinking"


@pytest.mark.parametrize(
    ("stdout", "needle"),
    [
        ("oops", "no HTTP status"),
        ("server error\n500", "HTTP 500"),
        (json.dumps({"choices": [{"message": {"content": " "}}]}) + "\n200", "empty text"),
        ("not-json\n200", "not a JSON object"),
    ],
)
def test_validate_smoke_response_rejects_failures_and_empty_replies(stdout: str, needle: str) -> None:
    with pytest.raises(probe.ProbeError, match=needle):
        probe.validate_smoke_response(stdout)


def test_probe_expands_npu_env_references_only_on_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/local/Ascend/driver/lib64")
    monkeypatch.setenv("LD_PRELOAD", "/usr/lib/libjemalloc.so.2")
    spec = _spec()
    spec["env"] = {
        "LD_LIBRARY_PATH": "$LD_LIBRARY_PATH:/usr/local/lib",
        "LD_PRELOAD": "/opt/keep.so:$LD_PRELOAD",
        "HCCL_BUFFSIZE": "512",
    }
    spec["serve_args"] = ["--tensor-parallel-size", "2", "--port", "$SERVER_PORT"]
    argv, env = probe.probe_server_argv(spec, 18080)
    assert env["LD_LIBRARY_PATH"] == "/usr/local/Ascend/driver/lib64:/usr/local/lib"
    assert env["LD_PRELOAD"] == "/opt/keep.so:/usr/lib/libjemalloc.so.2"
    assert env["HCCL_BUFFSIZE"] == "512"
    assert env["SERVER_PORT"] == "18080"
    assert argv[-2:] == ["--port", "18080"]


def test_verify_evidence_requires_exactly_one_200_non_empty_response(tmp_path: Path) -> None:
    path = tmp_path / "evidence.json"
    good = {
        "schema": probe.EVIDENCE_SCHEMA,
        "ok": True,
        "requests": 1,
        "http_status": 200,
        "non_empty": True,
        "head_sha": "abc123def456",
        "request_id": "comment-7",
        "recipe_id": "Qwen/Qwen3.8-27B",
        "preview_digest": "d" * 64,
    }
    path.write_text(json.dumps(good), encoding="utf-8")
    assert probe.verify_evidence(path, expected={"request_id": "comment-7"})["ok"] is True

    for update, needle in [
        ({"ok": False, "error": "boom"}, "reports failure"),
        ({"requests": 0}, "exactly one request"),
        ({"requests": 2}, "exactly one request"),
        ({"http_status": 500}, "HTTP 200"),
        ({"non_empty": False}, "not non-empty"),
        ({"request_id": "comment-8"}, "mismatch"),
    ]:
        broken = {**good, **update}
        path.write_text(json.dumps(broken), encoding="utf-8")
        with pytest.raises(probe.ProbeError, match=needle):
            probe.verify_evidence(path, expected={"request_id": "comment-7"})

    path.unlink()
    with pytest.raises(probe.ProbeError, match="missing or unreadable"):
        probe.verify_evidence(path)


@pytest.mark.parametrize(
    ("mode", "expected_ok", "expected_requests"), [("ok", True, 1), ("empty", False, 1), ("http500", False, 1)]
)
def test_run_probe_starts_server_retries_503_and_sends_one_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    expected_ok: bool,
    expected_requests: int,
) -> None:
    script = tmp_path / "fake_server.py"
    script.write_text(SERVER_SCRIPT, encoding="utf-8")
    count_file = tmp_path / "count.txt"
    spec = _spec()

    def fake_argv(_spec: dict[str, Any], port: int) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, str(script), str(port), str(count_file), mode], os.environ.copy()

    monkeypatch.setattr(probe, "probe_server_argv", fake_argv)
    evidence_path = tmp_path / "evidence.json"
    log_path = tmp_path / "server.log"
    rc = probe.run_probe(
        spec,
        evidence_path=evidence_path,
        log_path=log_path,
        startup_timeout=15,
        poll_interval=0.05,
        curl_timeout=10,
    )
    assert rc == (0 if expected_ok else 1)
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["requests"] == expected_requests
    assert evidence["ok"] is expected_ok
    if expected_ok:
        assert evidence["http_status"] == 200
        assert evidence["non_empty"] is True
        assert count_file.read_text(encoding="utf-8") == "1"
        probe.verify_evidence(
            evidence_path,
            expected={
                "head_sha": "abc123def456",
                "request_id": "comment-7",
                "recipe_id": "Qwen/Qwen3.8-27B",
                "preview_digest": "d" * 64,
            },
        )
    else:
        assert evidence.get("error")


def test_run_probe_fails_when_server_exits_before_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spec = _spec()

    def fake_argv(_spec: dict[str, Any], port: int) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", "raise SystemExit(3)"], os.environ.copy()

    monkeypatch.setattr(probe, "probe_server_argv", fake_argv)
    evidence_path = tmp_path / "evidence.json"
    rc = probe.run_probe(
        spec,
        evidence_path=evidence_path,
        log_path=tmp_path / "server.log",
        startup_timeout=5,
        poll_interval=0.05,
    )
    assert rc == 1
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["ok"] is False
    assert evidence["requests"] == 0
    assert "exited before /health" in evidence["error"]
