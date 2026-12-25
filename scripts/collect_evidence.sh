#!/usr/bin/env bash
# 收集证据：命令版本、测试日志、diff、哈希
# 用法: bash collect_evidence.sh <输出目录> <描述> <命令...>
set -u
OUT="${1:?缺少输出目录}"; DESC="${2:?缺少描述}"; shift 2
mkdir -p "$OUT"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
BASE="$OUT/${TS}_$(echo "$DESC" | tr -cs '[:alnum:]' '_')"
{
  echo "time_utc: $TS"
  echo "cwd: $(pwd)"
  echo "desc: $DESC"
  echo "command: $*"
  echo "git_head: $(git rev-parse --short HEAD 2>/dev/null || echo n/a)"
} > "$BASE.meta"
echo "== 执行: $* =="
"$@" >"$BASE.log" 2>&1
CODE=$?
echo "exit_code: $CODE" >> "$BASE.meta"
echo "log_sha256: $(sha256sum "$BASE.log" | cut -d' ' -f1)" >> "$BASE.meta"
git diff --stat >"$BASE.diffstat" 2>/dev/null
tail -40 "$BASE.log"
echo "exit_code=$CODE"
echo "evidence: $BASE.{meta,log,diffstat}"
exit "$CODE"
