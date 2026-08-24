@echo off
title Antigravity CLI OpenAI Bridge for Shinsekai
cd /d "%~dp0"

echo ========================================================
echo    Antigravity CLI OpenAI-Compatible Local Bridge
echo ========================================================
echo.
echo [1] Shinsekai Settings:
echo     - Provider: ChatGPT or Ollama
echo     - Base URL: http://127.0.0.1:8000/v1
echo     - API Key:  none
echo     - Model:    antigravity-local or gemini-3.7-flash-medium
echo.
echo [2] Note: Please disable all tool groups in Shinsekai.
echo.

if exist "runtime\python.exe" (
    echo [INFO] Starting bridge with embedded Python runtime...
    "runtime\python.exe" "tools\antigravity_bridge.py"
) else (
    echo [INFO] Starting bridge with system Python...
    python "tools\antigravity_bridge.py"
)

pause
