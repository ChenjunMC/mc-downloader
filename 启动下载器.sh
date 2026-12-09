#!/bin/sh
cd "$(dirname "$0")" || exit 1
if command -v python3 >/dev/null 2>&1; then
  exec python3 -m mcdl "$@"
elif command -v python >/dev/null 2>&1; then
  exec python -m mcdl "$@"
else
  echo "没有找到 Python 3，请先安装。"
  exit 1
fi
