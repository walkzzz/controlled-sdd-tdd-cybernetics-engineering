#!/usr/bin/env bash
# CSIV preflight：开工前环境/安全检查。发现秘密文件时非零退出，拒绝继续。
# 用法: bash preflight.sh [项目根目录]   退出码: 0=通过 1=发现风险 2=用法错误
set -u
ROOT="${1:-.}"
cd "$ROOT" 2>/dev/null || { echo "PREFAIL: 无法进入项目根目录 $ROOT"; exit 2; }
echo "== CSIV preflight root=$(pwd) =="
fail=0
for f in .env .env.* *.pem *.key id_rsa id_ed25519 credentials *.p12 *.pfx; do
  [ -e "$f" ] || continue
  case "$f" in *.env.example|*.env.sample) continue;; esac
  echo "  发现敏感文件: $f"; fail=1
done
if [ "$fail" = 0 ]; then echo "PRE PASS"; exit 0; else echo "PRE FAIL: 请先移除或加入忽略列表后重试"; exit 1; fi
