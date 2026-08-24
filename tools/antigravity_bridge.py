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
DEFAULT_MODEL = os.environ.get("SHINSEKAI_BRIDGE_MODEL", "gemini-3.7-flash-medium")
AGY_TIMEOUT_SECONDS = int(os.environ.get("SHINSEKAI_BRIDGE_AGY_TIMEOUT", "90"))
BRIDGE_TIMEOUT_SECONDS = int(os.environ.get("SHINSEKAI_BRIDGE_TIMEOUT", "120"))

# Known agy models
ALLOWED_MODELS = [
    "antigravity-local",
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


def fallback_extract_dialog_json(raw_text: str, error_msg: str = "") -> str:
    """Fallback extractor when structured_output is missing (A1)."""
    if not raw_text:
        return json.dumps(
            {
                "dialog": [
                    {
                        "character_name": "系统",
                        "speech": error_msg or "（未能获取到有效回复）",
                        "sprite": "-1",
                    }
                ]
            },
            ensure_ascii=False,
        )

    # 1. Strip markdown code fences
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        cleaned = cleaned.strip()

    # 2. Try direct json parse
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict) and "dialog" in obj and isinstance(obj["dialog"], list):
            return json.dumps(obj, ensure_ascii=False)
    except Exception:
        pass

    # 3. Regex balanced {...} extraction
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        candidate = match.group(0)
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and "dialog" in obj and isinstance(obj["dialog"], list):
                return json.dumps(obj, ensure_ascii=False)
            if isinstance(obj, dict):
                # Wrap into dialog if single object or speech
                return json.dumps(
                    {
                        "dialog": [
                            {
                                "character_name": str(obj.get("character_name") or "AI"),
                                "speech": str(obj.get("speech") or candidate),
                                "sprite": str(obj.get("sprite") or "-1"),
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
        except Exception:
            pass

    # 4. Safe minimal valid dialog error object
    return json.dumps(
        {
            "dialog": [
                {
                    "character_name": "系统",
                    "speech": raw_text if len(raw_text) < 200 else raw_text[:200] + "...",
                    "sprite": "-1",
                }
            ]
        },
        ensure_ascii=False,
    )


async def run_agy_subprocess(
    prompt: str,
    model_name: str,
    structured_mode: bool,
    request: Request,
) -> str:
    """Run agy CLI in isolated sandbox, monitor lifecycle and return valid dialog JSON string."""
    schema_file_path: str | None = None
    process: asyncio.subprocess.Process | None = None
    sandbox_dir = get_sandbox_dir()

    # Resolve model
    resolved_model = model_name if model_name in ALLOWED_MODELS and model_name != "antigravity-local" else DEFAULT_MODEL

    try:
        cmd: list[str] = [
            "agy",
            "-p",
            prompt,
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
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stdout_lines: list[str] = []
        structured_output_obj: Any = None
        result_response_text: str = ""

        start_time = time.perf_counter()

        async def read_stdout():
            nonlocal structured_output_obj, result_response_text
            assert process is not None and process.stdout is not None
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").strip()
                if not decoded:
                    continue
                stdout_lines.append(decoded)
                try:
                    event_data = json.loads(decoded)
                    if event_data.get("event") == "result":
                        res = event_data.get("result") or {}
                        structured_output_obj = res.get("structured_output")
                        result_response_text = str(res.get("response") or "")
                except Exception:
                    pass

        read_task = asyncio.create_task(read_stdout())

        # Polling loop to check client disconnect and timeout
        while not read_task.done():
            if await request.is_disconnected():
                logger.warning(f"Client disconnected, aborting agy PID {process.pid}")
                kill_process_tree(process.pid)
                read_task.cancel()
                raise asyncio.CancelledError("Client disconnected")

            elapsed = time.perf_counter() - start_time
            if elapsed > BRIDGE_TIMEOUT_SECONDS:
                logger.error(f"Bridge timeout ({BRIDGE_TIMEOUT_SECONDS}s) reached, killing PID {process.pid}")
                kill_process_tree(process.pid)
                read_task.cancel()
                raise TimeoutError("Antigravity process timed out")

            await asyncio.sleep(0.1)

        await read_task
        await process.wait()

        # Extract result
        if structured_output_obj is not None and isinstance(structured_output_obj, dict):
            # Found clean structured_output from schema
            return json.dumps(structured_output_obj, ensure_ascii=False)

        # Fallback to result_response_text or stdout
        return fallback_extract_dialog_json(result_response_text or "\n".join(stdout_lines))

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

    if stream:
        # Pseudo-streaming: buffer complete clean JSON, then stream as chunks (A1.4)
        async def event_generator() -> AsyncGenerator[str, None]:
            try:
                clean_json_str = await run_agy_subprocess(
                    prompt=prompt,
                    model_name=model_req,
                    structured_mode=structured_mode,
                    request=request,
                )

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
            except Exception as e:
                logger.error(f"Error in stream generator: {e}", exc_info=True)
                err_dialog = fallback_extract_dialog_json("", f"桥接处理异常: {e}")
                err_event = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_req,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": err_dialog},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(err_event, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    else:
        # Non-streaming mode
        clean_json_str = await run_agy_subprocess(
            prompt=prompt,
            model_name=model_req,
            structured_mode=structured_mode,
            request=request,
        )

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
