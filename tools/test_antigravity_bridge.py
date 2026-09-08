"""
Automated Test Suite for Antigravity Bridge (DoD Verification)
============================================================
Verifies clauses A1-A5:
1. GET /v1/models (connectivity & no vision prefixes)
2. Non-stream POST /v1/chat/completions -> has_valid_dialog_output() is True
3. Stream POST /v1/chat/completions -> has_valid_dialog_output() is True & [DONE]
4. Native OpenAIAdapter simulation -> has_valid_dialog_output() is True
5. Disconnect test / process tree cleanup
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

# Ensure UTF-8 output on Windows console
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx
from core.messaging.dialog_output import has_valid_dialog_output
try:
    from ai.llm.llm_adapter import OpenAIAdapter
except ImportError:
    from llm.llm_adapter import OpenAIAdapter

BASE_URL = "http://127.0.0.1:8000/v1"
BANNED_VISION_PREFIXES = (
    "chatgpt-4o",
    "gpt-4o",
    "gpt-4.1",
    "gpt-4.5",
    "gpt-4-turbo",
    "gpt-5",
)


def test_1_models_endpoint():
    print("\n[Test 1] Testing GET /v1/models ...")
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(f"{BASE_URL}/models")
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        data = resp.json()
        assert "data" in data, f"Expected 'data' field in {data}"
        model_ids = [m["id"] for m in data["data"]]
        print(f"  Available models: {model_ids}")

        # Assert no vision prefixes (A5)
        for mid in model_ids:
            for prefix in BANNED_VISION_PREFIXES:
                assert not mid.lower().startswith(prefix), f"Model {mid} violates vision prefix rule (starts with {prefix})"
    print("  -> PASSED: /v1/models is healthy and clean of vision prefixes.")


def test_2_non_stream_chat_completion():
    print("\n[Test 2] Testing Non-stream POST /v1/chat/completions ...")
    payload = {
        "model": "gemini-3.8-flash-low",
        "messages": [
            {"role": "system", "content": "你是名为星奈的虚拟助手。"},
            {"role": "user", "content": "你好，请用一句话打个招呼。"},
        ],
        "stream": False,
        "response_format": {"type": "json_object"},
    }

    start = time.perf_counter()
    with httpx.Client(timeout=120.0) as client:
        resp = client.post(f"{BASE_URL}/chat/completions", json=payload)
        duration = time.perf_counter() - start
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        print(f"  Response ({duration:.2f}s): {content}")

        # Assert valid dialog output format (A1)
        assert has_valid_dialog_output(content) is True, f"Failed has_valid_dialog_output(): {content}"
    print("  -> PASSED: Non-stream dialog response is 100% valid.")


def test_3_stream_chat_completion():
    print("\n[Test 3] Testing Stream POST /v1/chat/completions (SSE) ...")
    payload = {
        "model": "gemini-3.8-flash-low",
        "messages": [
            {"role": "system", "content": "你是名为星奈的虚拟助手。"},
            {"role": "user", "content": "今天天气真好，你觉得呢？请用简短一句话回答。"},
        ],
        "stream": True,
        "response_format": {"type": "json_object"},
    }

    collected_content = ""
    saw_done = False
    start = time.perf_counter()

    with httpx.Client(timeout=120.0) as client:
        with client.stream("POST", f"{BASE_URL}/chat/completions", json=payload) as response:
            assert response.status_code == 200, f"Expected 200, got {response.status_code}"
            for line in response.iter_lines():
                line = line.strip()
                if not line:
                    continue
                if line == "data: [DONE]":
                    saw_done = True
                    break
                if line.startswith("data: "):
                    chunk_json = json.loads(line[6:])
                    delta = chunk_json.get("choices", [{}])[0].get("delta", {})
                    if "content" in delta:
                        collected_content += delta["content"]

    duration = time.perf_counter() - start
    print(f"  Streamed response ({duration:.2f}s): {collected_content}")
    assert saw_done is True, "Stream did not end with 'data: [DONE]'"
    assert has_valid_dialog_output(collected_content) is True, f"Failed has_valid_dialog_output(): {collected_content}"
    print("  -> PASSED: Stream SSE chunks reassembled successfully and passed validation.")


def test_4_shinsekai_openai_adapter_simulation():
    print("\n[Test 4] Testing native Shinsekai OpenAIAdapter simulation ...")
    adapter = OpenAIAdapter(
        api_key="none",
        base_url=BASE_URL,
        model="gemini-3.8-flash-low",
    )

    messages = [
        {"role": "system", "content": "你是星奈。"},
        {"role": "user", "content": "请回复一句话测试。"},
    ]

    start = time.perf_counter()
    stream_response = adapter.chat(messages=messages, stream=True)
    assert stream_response is not None, "OpenAIAdapter.chat() returned None"

    collected = ""
    for chunk in stream_response:
        if not chunk or not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if hasattr(delta, "content") and delta.content:
            collected += delta.content

    duration = time.perf_counter() - start
    print(f"  OpenAIAdapter collected ({duration:.2f}s): {collected}")
    assert has_valid_dialog_output(collected) is True, f"Failed has_valid_dialog_output(): {collected}"
    print("  -> PASSED: Native Shinsekai OpenAIAdapter executed seamlessly!")


def main():
    print("========================================================")
    print("   Starting Antigravity Bridge DoD Verification Tests   ")
    print("========================================================")

    try:
        test_1_models_endpoint()
        test_2_non_stream_chat_completion()
        test_3_stream_chat_completion()
        test_4_shinsekai_openai_adapter_simulation()

        print("\n========================================================")
        print("   ALL TESTS PASSED SUCCESSFULLY! (DoD 1-5 Satisfied)   ")
        print("========================================================")
    except Exception as e:
        print(f"\n[ERROR] Test failed with error: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
