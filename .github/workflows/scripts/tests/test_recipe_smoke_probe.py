from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import recipe_smoke_probe as probe

SERVER = r"""
import http.server, json, socketserver, sys
port, count_file, mode = int(sys.argv[1]), sys.argv[2], sys.argv[3]
state = {"health": 0, "chat": 0}
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        state["health"] += 1
        code = 503 if self.path == "/health" and state["health"] <= 2 else 200
        self.send_response(code)
        self.end_headers()
    def do_POST(self):
        state["chat"] += 1
        open(count_file, "w").write(str(state["chat"]))
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if mode == "http500":
            self.send_response(500); self.end_headers(); self.wfile.write(b"err"); return
        text = "" if mode == "empty" else "你好！"
        data = json.dumps({"choices": [{"message": {"content": text}}]}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
with socketserver.TCPServer(("127.0.0.1", port), H) as srv:
    srv.serve_forever()
"""


def _spec() -> dict[str, Any]:
    return {
        "repo": "o/r",
        "pr_number": 42,
        "head_sha": "abc123def456",
        "request_id": "comment-7",
        "preview_url": "https://vllm-recipes-git-preview-vllm-ascend-pr-42-inferact-inc.vercel.app",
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


def test_curl_command_and_response_validation() -> None:
    payload = probe.build_chat_payload("Eco-Tech/model")
    cmd = probe.build_curl_command("http://127.0.0.1:8000/v1/chat/completions", payload, timeout_seconds=90)
    assert cmd[0] == "curl" and "--noproxy" in cmd and cmd[cmd.index("--max-time") + 1] == "90"
    body = cmd[cmd.index("--data-binary") + 1]
    assert json.loads(body)["messages"] == [{"role": "user", "content": "你好"}] and "你好" in body
    good = json.dumps({"choices": [{"message": {"content": "你好！"}}]}, ensure_ascii=False)
    assert probe.validate_smoke_response(f"{good}\n200") == "你好！"
    reasoning = json.dumps({"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]})
    assert probe.validate_smoke_response(f"{reasoning}\n200") == "thinking"
    for stdout, needle in [
        ("oops", "no HTTP status"),
        ("err\n500", "HTTP 500"),
        (json.dumps({"choices": [{"message": {"content": " "}}]}) + "\n200", "empty text"),
        ("not-json\n200", "not a JSON object"),
    ]:
        with pytest.raises(probe.ProbeError, match=needle):
            probe.validate_smoke_response(stdout)


def test_probe_expands_npu_env_only_on_runner(monkeypatch: pytest.MonkeyPatch) -> None:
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
    assert env["HCCL_BUFFSIZE"] == "512" and env["SERVER_PORT"] == "18080"
    assert argv[-2:] == ["--port", "18080"]


def test_verify_evidence_fails_closed(tmp_path: Path) -> None:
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
        ({"requests": 0}, "exactly one HTTP 200"),
        ({"http_status": 500}, "exactly one HTTP 200"),
        ({"non_empty": False}, "exactly one HTTP 200"),
        ({"request_id": "comment-8"}, "mismatch"),
    ]:
        path.write_text(json.dumps({**good, **update}), encoding="utf-8")
        with pytest.raises(probe.ProbeError, match=needle):
            probe.verify_evidence(path, expected={"request_id": "comment-7"})
    path.unlink()
    with pytest.raises(probe.ProbeError, match="missing or unreadable"):
        probe.verify_evidence(path)


@pytest.mark.parametrize(("mode", "ok"), [("ok", True), ("empty", False), ("http500", False)])
def test_run_probe_counts_exactly_one_request_and_retries_503(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, ok: bool
) -> None:
    script = tmp_path / "server.py"
    script.write_text(SERVER, encoding="utf-8")
    count_file = tmp_path / "count.txt"
    monkeypatch.setattr(
        probe,
        "probe_server_argv",
        lambda spec, port: ([sys.executable, str(script), str(port), str(count_file), mode], os.environ.copy()),
    )
    evidence = tmp_path / "evidence.json"
    rc = probe.run_probe(
        _spec(),
        evidence_path=evidence,
        log_path=tmp_path / "server.log",
        startup_timeout=15,
        poll_interval=0.05,
        curl_timeout=10,
    )
    data = json.loads(evidence.read_text(encoding="utf-8"))
    assert rc == (0 if ok else 1) and data["requests"] == 1 and data["ok"] is ok
    if ok:
        assert data["http_status"] == 200 and data["non_empty"] is True and count_file.read_text() == "1"
        probe.verify_evidence(evidence, expected={"head_sha": "abc123def456", "request_id": "comment-7"})
    else:
        assert data["error"]


def test_run_probe_fails_when_server_exits_before_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        probe,
        "probe_server_argv",
        lambda spec, port: ([sys.executable, "-c", "raise SystemExit(3)"], os.environ.copy()),
    )
    evidence = tmp_path / "evidence.json"
    assert (
        probe.run_probe(
            _spec(), evidence_path=evidence, log_path=tmp_path / "server.log", startup_timeout=5, poll_interval=0.05
        )
        == 1
    )
    data = json.loads(evidence.read_text(encoding="utf-8"))
    assert data["ok"] is False and data["requests"] == 0 and "exited before /health" in data["error"]
