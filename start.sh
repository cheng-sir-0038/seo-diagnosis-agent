#!/bin/sh
set -eu

ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$ROOT_DIR"

if command -v python3.11 >/dev/null 2>&1; then
  PYTHON_BIN=$(command -v python3.11)
elif command -v uv >/dev/null 2>&1 && uv python find 3.11 >/dev/null 2>&1; then
  PYTHON_BIN=$(uv python find 3.11)
else
  PYTHON_BIN=$(command -v python3 || true)
fi
if [ -z "$PYTHON_BIN" ] || ! "$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 11)' 2>/dev/null; then
  printf '%s\n' '需要 Python 3.11 或更新版本。' >&2
  exit 1
fi
if ! command -v npm >/dev/null 2>&1; then
  printf '%s\n' '需要安装 Node.js 和 npm。' >&2
  exit 1
fi

# Check both loopback addresses so an older localhost listener cannot be opened by mistake.
"$PYTHON_BIN" - <<'PY'
from socket import create_connection

for port in (8000, 5173):
    for address in ("127.0.0.1", "::1"):
        try:
            with create_connection((address, port), timeout=0.5):
                raise SystemExit(f"端口 {port} 已被占用。请停止占用该端口的服务，再启动此项目。")
        except OSError:
            continue
PY

if [ ! -x .venv/bin/python ]; then
  "$PYTHON_BIN" -m venv .venv
fi
if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
  .venv/bin/python -m ensurepip --upgrade
fi
.venv/bin/python -m pip install -r requirements.txt
if [ ! -d frontend/node_modules ]; then
  npm ci --prefix frontend
fi

.venv/bin/python -m uvicorn src.server:app --host 127.0.0.1 --port 8000 &
BACKEND_PID=$!
trap 'kill "$BACKEND_PID" 2>/dev/null || true' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

.venv/bin/python - "$BACKEND_PID" <<'PY'
import json
import os
import sys
import time
from urllib.request import ProxyHandler, build_opener

pid = int(sys.argv[1])
opener = build_opener(ProxyHandler({}))
deadline = time.monotonic() + 45
while time.monotonic() < deadline:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        raise SystemExit("后端未能启动，请检查上面的错误信息。") from None
    try:
        with opener.open("http://127.0.0.1:8000/api/v1/workspace/sources", timeout=1) as response:
            sources = json.load(response)
    except (OSError, ValueError):
        time.sleep(0.5)
        continue
    ids = {source["id"] for source in sources if isinstance(source, dict) and "id" in source}
    if {"agent_model", "openai"} <= ids and any(item.startswith("specialist_model:") for item in ids):
        break
    raise SystemExit("当前后端缺少 OpenAI 或专员模型配置。请确认启动的是本项目的新版后端。")
else:
    raise SystemExit("等待模型配置接口超时，请检查上面的后端日志。")
PY

printf '%s\n' '访问 http://localhost:5173，按 Ctrl+C 停止服务。'
cd frontend
set -- --host 127.0.0.1 --strictPort
if [ "${WORKSPACE_OPEN_BROWSER:-0}" = "1" ]; then
  set -- "$@" --open 'http://localhost:5173/'
fi
npm run dev -- "$@"
