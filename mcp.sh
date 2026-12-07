#!/usr/bin/env bash
# 源码版 MCP stdio；共用受哈希锁保护的虚拟环境，安装信息只写 stderr。
exec bash "$(dirname "$0")/start.sh" --mcp "$@"
