#!/bin/sh
set -eu

PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$PROJECT_DIR"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.docker/bin"

if [ ! -f .env.local ]; then
  printf '%s\n' '缺少 .env.local。请按 README 的本地启动说明配置后再打开。' >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  printf '%s\n' 'Docker 未就绪。请打开 Docker Desktop，等它启动后再双击此文件。' >&2
  exit 1
fi

docker compose --env-file .env.local up -d --wait db

export WORKSPACE_OPEN_BROWSER=1
exec sh start.sh
