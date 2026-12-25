#!/usr/bin/env bash
# CSIV 自愈 CLI。恢复逻辑在 scripts/自愈.py；本文件只做解释器选择与自举（引擎被删时从基线拉回）。
# 用法:
#   bash heal.sh verify [--json]
#   bash heal.sh restore <路径|简称> [目标] [--force]
#   bash heal.sh restore-broken
#   bash heal.sh snapshot [--force]
#   bash heal.sh list
#   bash heal.sh integrity [--json]   # 基线指纹，供与发布记录比对
# 退出码: 0 成功/一致 1 有缺失或损坏 2 用法/基线/环境错误 3 仅漂移或恢复失败
set -u
SD="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE="$SD/自愈.py"
BASE_ENGINE="$SD/../assets/baseline/files/scripts/自愈.py"

# 自举：引擎缺失时从基线副本拉回。若连 heal.sh 自己都是基线副本（位于
# assets/baseline/files/scripts/ 下），实时根目录应为 ../../..，否则 ROOT 会算错、
# 恢复动作全部作用在基线内部（v1.3.0 实测缺陷：三件套全缺时自举无效）。
case "$SD" in
  */assets/baseline/files/scripts) LIVE_ROOT="$(cd "$SD/../../../.." && pwd)";;
  *) LIVE_ROOT="$(cd "$SD/.." && pwd)";;
esac
LIVE_SD="$LIVE_ROOT/scripts"

PY=""
for c in python3 python; do command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }; done
[ -n "$PY" ] || { echo "heal: 找不到 python3/python，无法自愈（先安装 Python 3）" >&2; exit 2; }

if [ ! -s "$ENGINE" ]; then
  [ -s "$BASE_ENGINE" ] || { echo "heal: 自愈引擎与基线副本同时缺失，请重装 Skill" >&2; exit 2; }
  mkdir -p "$SD" && cp "$BASE_ENGINE" "$ENGINE" || { echo "heal: 自愈引擎自举失败" >&2; exit 2; }
  echo "heal: 自愈引擎缺失，已从基线自举"
fi

if [ -n "${CSIV_SKILL_ROOT:-}" ]; then
  exec "$PY" "$ENGINE" --skill-root "$CSIV_SKILL_ROOT" "$@"
fi
# 用基线副本启动时，把根目录显式指回实时安装位置
case "$SD" in
  */assets/baseline/files/scripts) exec "$PY" "$ENGINE" --skill-root "$LIVE_ROOT" "$@";;
  *) exec "$PY" "$ENGINE" "$@";;
esac
