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

import importlib.util
import json
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[4] / "tests/e2e/common/single_node/curl_smoke.py"
SPEC = importlib.util.spec_from_file_location("curl_smoke", HELPER)
assert SPEC is not None and SPEC.loader is not None
curl_smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(curl_smoke)


def test_build_curl_command_sends_unicode_prompt_with_timeout() -> None:
    payload = curl_smoke.build_chat_payload("Eco-Tech/model")
    command = curl_smoke.build_curl_command("http://127.0.0.1:8000/v1/chat/completions", payload, timeout_seconds=90)
    assert command[0] == "curl"
    assert command[command.index("--max-time") + 1] == "90"
    body = command[command.index("--data-binary") + 1]
    decoded = json.loads(body)
    assert decoded["model"] == "Eco-Tech/model"
    assert decoded["messages"] == [{"role": "user", "content": "你好"}]
    assert decoded["max_tokens"] == 16
    assert "你好" in body


def test_validate_smoke_response_accepts_non_empty_content_or_reasoning() -> None:
    body = json.dumps({"choices": [{"message": {"content": "你好！"}}]}, ensure_ascii=False)
    assert curl_smoke.validate_smoke_response(f"{body}\n200") == "你好！"

    reasoning = json.dumps(
        {"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]},
        ensure_ascii=False,
    )
    assert curl_smoke.validate_smoke_response(f"{reasoning}\n200") == "thinking"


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
    with pytest.raises(ValueError, match=needle):
        curl_smoke.validate_smoke_response(stdout)
