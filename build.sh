#!/bin/bash
set -e
cd "$(dirname "$0")"
chmod +x cmd/* 2>/dev/null || true
if ! command -v fnpack >/dev/null 2>&1; then
  echo "未找到 fnpack，请先从 https://developer.fnnas.com/docs/cli/fnpack/ 下载并加入 PATH"
  exit 1
fi
fnpack build --nosign
ls -l ./*.fpk 2>/dev/null || true
