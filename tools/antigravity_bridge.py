"""
Antigravity CLI OpenAI-Compatible Local Bridge for Shinsekai
============================================================
Exposes a local OpenAI-compatible HTTP API (/v1/chat/completions, /v1/models)
backed by the local Antigravity CLI (`agy.exe`).

Adheres strictly to implementation specifications A1-A5:
- A1: Schema-enforced structured dialog output mapped to agy --json-schema.
- A2: Explicit warnings for ignored tools, safe fallback to structured mode.
- A3: Tree-kill subprocess lifecycle management on timeout and disconnect.
- A4: Working directory sandbox (%LOCALAPPDATA%\\shinsekai_bridge_sandbox),
      --sandbox, --disable-slash-commands, prompt override.
- A5: Neutral model IDs without vision prefixes, host 127.0.0.1:8000.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator

# Ensure UTF-8 output on Windows console
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
import uvicorn

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [AntigravityBridge] %(message)s",
)
logger = logging.getLogger("antigravity_bridge")

# Configuration constants
HOST = "127.0.0.1"
PORT = int(os.environ.get("SHINSEKAI_BRIDGE_PORT", "8000"))
DEFAULT_MODEL = os.environ.get("SHINSEKAI_BRIDGE_MODEL", "gemini-3.8-flash-low")
AGY_TIMEOUT_SECONDS = int(os.environ.get("SHINSEKAI_BRIDGE_AGY_TIMEOUT", "90"))
BRIDGE_TIMEOUT_SECONDS = int(os.environ.get("SHINSEKAI_BRIDGE_TIMEOUT", "120"))

# Known agy models
ALLOWED_MODELS = [
    "antigravity-local",
    "gemini-3.8-flash-low",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-high",
    "gemini-3.7-flash-medium",
    "gemini-3.7-flash-low",
    "gemini-3.7-flash-high",
    "gemini-3.6-flash-medium",
    "gemini-3.5-flash-medium",
    "gemini-3.1-pro-high",
    "claude-sonnet-4-6",
    "claude-opus-4-6-thinking",
    "gpt-oss-120b-medium",
]

# Fixed dialog schema for Shinsekai (A1)
DIALOG_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "dialog": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "character_name": {"type": "string"},
                    "speech": {"type": "string"},
                    "sprite": {"type": "string"},
                },
                "required": ["character_name", "speech", "sprite"],
            },
        }
    },
    "required": ["dialog"],
}

# Prompt override to suppress coding agent persona and prevent tool misuse (A4)
PROMPT_OVERRIDE_PREFIX = (
    "[系统提示与行为限制]\n"
    "你当前作为角色扮演与对话生成模型工作。\n"
    "严禁调用任何内置工具，严禁读取或修改任何文件，严禁执行任何系统命令或终端指令。\n"
    "你的唯一任务是根据上下文与角色设定，直接生成符合指定 schema 格式的角色台词对话 JSON，不输出任何思考过程或额外说明。\n\n"
)


def get_sandbox_dir() -> Path:
    """Return isolated sandbox directory in %LOCALAPPDATA% (A4)."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        sandbox = Path(local_app_data) / "shinsekai_bridge_sandbox"
    else:
        sandbox = Path(tempfile.gettempdir()) / "shinsekai_bridge_sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    return sandbox


def kill_process_tree(pid: int) -> None:
    """Kill process tree on Windows using taskkill /F /T /PID (A3)."""
    if not pid:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            import signal

            os.kill(pid, signal.SIGKILL)
        logger.info(f"Killed process tree for PID {pid}")
    except Exception as e:
        logger.warning(f"Failed to kill process tree for PID {pid}: {e}")


def format_messages_to_prompt(messages: list[dict[str, Any]]) -> str:
    """Convert OpenAI messages list into a single coherent prompt for agy."""
    prompt_parts: list[str] = [PROMPT_OVERRIDE_PREFIX]

    for msg in messages:
        role = str(msg.get("role") or "").strip().lower()
        content = msg.get("content") or ""
        if isinstance(content, list):
            # Flatten multi-part content
            text_blocks = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_blocks.append(str(block.get("text") or ""))
            content = "\n".join(text_blocks)
        else:
            content = str(content)

        if not content.strip():
            continue

        if role == "system":
            prompt_parts.append(f"【系统设定与要求】\n{content}\n")
        elif role == "user":
            prompt_parts.append(f"【用户】\n{content}\n")
        elif role == "assistant":
            prompt_parts.append(f"【助理】\n{content}\n")
        else:
            prompt_parts.append(f"【{role}】\n{content}\n")

    return "\n".join(prompt_parts)


class BridgeError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def validate_dialog(obj: Any) -> str:
    if not isinstance(obj, dict) or not isinstance(obj.get("dialog"), list):
        raise BridgeError("模型未回傳有效的角色對話，請重試。")
    for row in obj["dialog"]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) for key in ("character_name", "speech", "sprite")
        ):
            raise BridgeError("模型回傳的角色對話格式不正確，請重試。")
        # Reject CLI events echoed from previously contaminated history too.
        try:
            speech_obj = json.loads(row["speech"])
        except (ValueError, TypeError):
            speech_obj = None
        if isinstance(speech_obj, dict) and "event" in speech_obj:
            raise BridgeError("模型回傳了執行資訊，請重試。")
    return json.dumps(obj, ensure_ascii=False)


def fallback_extract_dialog_json(raw_text: str, error_msg: str = "") -> str:
    """Accept only dialog JSON; diagnostic output must never become speech."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        return validate_dialog(json.loads(cleaned))
    except (ValueError, TypeError) as exc:
        raise BridgeError("模型未回傳有效的角色對話，請重試。") from exc


async def run_agy_subprocess(prompt, model_name, structured_mode, request) -> str:
    async def run_with_retry():
        for attempt in range(2):
            if await request.is_disconnected():
                raise asyncio.CancelledError("Client disconnected")
            try:
                return await _run_agy_once(prompt, model_name, structured_mode, request)
            except BridgeError as exc:
                if not exc.retryable or attempt == 1:
                    raise
                logger.warning("Temporary agy authentication connection failure; retrying once")
                await asyncio.sleep(0.5)
        raise AssertionError("unreachable")

    # Both attempts share the original request timeout budget.
    return await asyncio.wait_for(run_with_retry(), timeout=BRIDGE_TIMEOUT_SECONDS)


async def _run_agy_once(
    prompt: str,
    model_name: str,
    structured_mode: bool,
    request: Request,
) -> str:
    """Run agy CLI in isolated sandbox, monitor lifecycle and return valid dialog JSON string."""
    schema_file_path: str | None = None
    process: asyncio.subprocess.Process | None = None
    io_task: asyncio.Task | None = None
    sandbox_dir = get_sandbox_dir()

    # Resolve model
    resolved_model = model_name if model_name in ALLOWED_MODELS and model_name != "antigravity-local" else DEFAULT_MODEL

    try:
        cmd: list[str] = [
            "agy",
            "-p",
            "",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--sandbox",
            "--disable-slash-commands",
            "--print-timeout",
            f"{AGY_TIMEOUT_SECONDS}s",
            "--model",
            resolved_model,
        ]

        if structured_mode:
            # Write temp schema file
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                encoding="utf-8",
                delete=False,
            ) as tf:
                json.dump(DIALOG_JSON_SCHEMA, tf, ensure_ascii=False)
                schema_file_path = tf.name
            cmd.extend(["--json-schema", schema_file_path])

        logger.info(f"Spawning agy subprocess (model={resolved_model}, sandbox={sandbox_dir}, structured={structured_mode})")

        # Start child process in sandbox directory
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(sandbox_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        start_time = time.perf_counter()

        # Keep conversation history out of Windows' size-limited command line.
        # agy expects one user event per NDJSON line, followed by EOF.
        input_message = {"event": "user", "message": {"role": "user", "content": prompt}}
        input_bytes = (json.dumps(input_message, ensure_ascii=False) + "\n").encode("utf-8")
        # communicate closes stdin and drains both output pipes concurrently.
        io_task = asyncio.create_task(process.communicate(input=input_bytes))

        # Polling loop to check client disconnect and timeout
        while not io_task.done():
            if await request.is_disconnected():
                logger.warning(f"Client disconnected, aborting agy PID {process.pid}")
                kill_process_tree(process.pid)
                raise asyncio.CancelledError("Client disconnected")

            elapsed = time.perf_counter() - start_time
            if elapsed > BRIDGE_TIMEOUT_SECONDS:
                logger.error(f"Bridge timeout ({BRIDGE_TIMEOUT_SECONDS}s) reached, killing PID {process.pid}")
                kill_process_tree(process.pid)
                raise TimeoutError("Antigravity process timed out")

            await asyncio.sleep(0.1)

        stdout, _stderr = await io_task
        result = None
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(event, dict) and event.get("event") == "result":
                result = event.get("result")
                if isinstance(result, dict) and (
                    result.get("status") == "ERROR" or result.get("error")
                ):
                    detail = str(result.get("error") or "")
                    lower = detail.lower()
                    auth_failure = "eligibility check failed" in lower or "authentication" in lower
                    temporary = any(marker in lower for marker in (
                        "timeout", "timed out", "eof", "connection reset", "temporary failure"
                    ))
                    # Only retry failures before a conversation or model turn started.
                    retryable = (auth_failure and temporary and
                                 result.get("num_turns") == 0 and
                                 result.get("conversation_id") == "")
                    message = ("Antigravity 登入連線失敗，請稍後重試；若持續失敗，請檢查網路與登入狀態。"
                               if auth_failure else "Antigravity 執行失敗，請重試。")
                    raise BridgeError(message, retryable=retryable)

        if process.returncode != 0:
            raise BridgeError("Antigravity 程序執行失敗，請檢查服務後重試。")
        if not isinstance(result, dict) or result.get("status") != "SUCCESS":
            raise BridgeError("Antigravity 未完成回覆，請重試。")
        if result.get("structured_output") is not None:
            return validate_dialog(result["structured_output"])
        return fallback_extract_dialog_json(str(result.get("response") or ""))

    finally:
        # Cleanup temp schema file
        if schema_file_path and os.path.exists(schema_file_path):
            try:
                os.remove(schema_file_path)
            except Exception as e:
                logger.warning(f"Failed to remove temp schema file {schema_file_path}: {e}")
        # Ensure process tree is dead
        if process and process.returncode is None:
            kill_process_tree(process.pid)
        if io_task is not None:
            if not io_task.done():
                io_task.cancel()
            await asyncio.gather(io_task, return_exceptions=True)
        if process is not None:
            await process.wait()


async def handle_models(request: Request) -> JSONResponse:
    """GET /v1/models - Return allowed neutral models without vision prefixes (A5)."""
    data = [
        {
            "id": m,
            "object": "model",
            "created": 1700000000,
            "owned_by": "antigravity-bridge",
        }
        for m in ALLOWED_MODELS
    ]
    return JSONResponse({"object": "list", "data": data})


async def handle_chat_completions(request: Request) -> Response:
    """POST /v1/chat/completions - OpenAI compatible chat endpoint."""
    try:
        body = await request.json()
    except Exception as e:
        return JSONResponse({"error": {"message": f"Invalid JSON body: {e}", "type": "invalid_request_error"}}, status_code=400)

    messages = body.get("messages", [])
    stream = bool(body.get("stream", False))
    tools = body.get("tools")
    response_format = body.get("response_format")
    model_req = str(body.get("model") or DEFAULT_MODEL).strip()

    # A2: Check and warn on tools
    if tools:
        logger.warning("tools ignored: antigravity bridge does not support OpenAI function calling")

    # A1: Determine structured mode
    is_json_object_format = isinstance(response_format, dict) and response_format.get("type") == "json_object"
    # When tools is passed, OpenAIAdapter skips response_format, so force structured mode too (A2.3)
    structured_mode = is_json_object_format or bool(tools) or True

    prompt = format_messages_to_prompt(messages)
    req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created_ts = int(time.time())

    try:
        clean_json_str = await run_agy_subprocess(prompt, model_req, structured_mode, request)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Bridge request failed (%s)", type(exc).__name__)
        status = 504 if isinstance(exc, TimeoutError) else 502
        message = (str(exc) if isinstance(exc, BridgeError) else
                   "Antigravity 回覆逾時，請重試。" if status == 504 else
                   "無法取得 Antigravity 回覆，請檢查橋接服務後重試。")
        return JSONResponse(
            {"error": {"message": message, "type": "bridge_error", "code": "upstream_failure"}},
            status_code=status,
            headers={"x-should-retry": "false"},
        )

    if stream:
        # Pseudo-streaming: buffer complete clean JSON, then stream as chunks (A1.4)
        async def event_generator() -> AsyncGenerator[str, None]:
            try:
                # Slice clean json into small chunks to simulate streaming for live TTS
                chunk_size = 12
                for i in range(0, len(clean_json_str), chunk_size):
                    chunk_text = clean_json_str[i : i + chunk_size]
                    chunk_event = {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_req,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": chunk_text},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk_event, ensure_ascii=False)}\n\n"
                    await asyncio.sleep(0.01)

                # Final finish chunk
                final_event = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_req,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(final_event, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            except asyncio.CancelledError:
                logger.info("Stream cancelled by client disconnect")

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    else:
        # Non-streaming mode
        resp_payload = {
            "id": req_id,
            "object": "chat.completion",
            "created": created_ts,
            "model": model_req,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": clean_json_str,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }
        return JSONResponse(resp_payload)


# Build Starlette application
routes = [
    Route("/v1/models", handle_models, methods=["GET"]),
    Route("/models", handle_models, methods=["GET"]),
    Route("/v1/chat/completions", handle_chat_completions, methods=["POST"]),
    Route("/chat/completions", handle_chat_completions, methods=["POST"]),
]

middleware = [
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
]

app = Starlette(debug=False, routes=routes, middleware=middleware)


def main():
    logger.info(f"Starting Antigravity Bridge on http://{HOST}:{PORT} (Default Model: {DEFAULT_MODEL})")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
