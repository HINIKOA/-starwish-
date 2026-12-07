#!/usr/bin/env bash
# 星愿记忆启动脚本（macOS / Linux）。首次运行根据带哈希的锁文件创建 .venv。
set -eu
cd "$(dirname "$0")"
ENTRY=run.py
if [ "${1:-}" = "--mcp" ]; then
  ENTRY=mcp_server.py
  shift
fi
PY=${PYTHON:-python3}
VENV_PY=.venv/bin/python
LOCK=requirements.lock
STAMP=.venv/.starwish-requirements-sha256
SETUP_GUARD=.starwish-venv-setup

if [ ! -f "$LOCK" ]; then
  echo "缺少 $LOCK；请恢复完整源码后再运行。不会回退到未锁定的安装。" >&2
  exit 1
fi

# The web launcher and the MCP launcher share one environment.
STARTED=$SECONDS
until mkdir "$SETUP_GUARD" 2>/dev/null; do
  if [ "$((SECONDS - STARTED))" -ge 60 ]; then
    echo "等待源码环境初始化超时。若没有其他启动进程，可移除残留的 $SETUP_GUARD 空目录后重试。" >&2
    exit 1
  fi
  sleep 1
done
trap 'rmdir "$SETUP_GUARD"' EXIT

if [ ! -x "$VENV_PY" ]; then
  if [ -e .venv ] || [ -L .venv ]; then
    echo "现有 .venv 不可用；请先将其改名备份，再重新运行。" >&2
    exit 1
  fi
  if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "源码运行需要 Python 3.11 或更新版本；可用 PYTHON 指向对应解释器。" >&2
    exit 1
  fi
  "$PY" -m venv .venv >&2
fi
if ! "$VENV_PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "现有 .venv 不适用；请改名备份后用 Python 3.11 或更新版本重新运行。" >&2
  exit 1
fi

# Include the interpreter, so replacing or upgrading it also rechecks the lock.
DIGEST=$("$VENV_PY" -c 'import hashlib, sys; from pathlib import Path; print(hashlib.sha256(Path(sys.argv[1]).read_bytes() + sys.version.encode()).hexdigest())' "$LOCK")
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$DIGEST" ]; then
  "$VENV_PY" -m pip install --require-hashes --force-reinstall -r "$LOCK" >&2
  printf '%s\n' "$DIGEST" > "$STAMP"
fi
rmdir "$SETUP_GUARD"
trap - EXIT
exec "$VENV_PY" "$ENTRY" "$@"
