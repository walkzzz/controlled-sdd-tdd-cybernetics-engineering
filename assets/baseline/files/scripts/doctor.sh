#!/usr/bin/env bash
# CSIV doctor：Skill 加载时的自检。任一检查失败即非零退出，调用方必须停止。
# 用法: bash doctor.sh [项目根目录] [--heal [--heal-log <文件>]]
# 退出码: 0=健康 1=检查失败 2=用法/环境错误
set -u
HEAL=0; LOG=""; ARGS=()
while [ $# -gt 0 ]; do case "$1" in
  --heal) HEAL=1;; --heal-log) LOG="${2:-}"; shift;;
  -h|--help) echo "usage: doctor.sh [项目根目录] [--heal [--heal-log <文件>]]"; exit 0;;
  -*) echo "DOCTOR FAIL: 未知选项 $1"; exit 2;; *) ARGS+=("$1");; esac; shift; done
ROOT="${ARGS[0]:-.}"
SD="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_ROOT="$(cd "$SD/.." && pwd)"
cd "$ROOT" 2>/dev/null || { echo "DOCTOR FAIL: 无法进入项目根目录 $ROOT"; exit 2; }
echo "== CSIV doctor v1.20 skill=$SKILL_ROOT root=$(pwd) =="
fail=0
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
json_ok(){ "$PY" -c "import json,sys;json.load(open(sys.argv[1]))" "$1" 2>/dev/null; }

# 自愈：--heal 时先整体修一轮缺失/损坏项，再由每个检查自行复验
if [ "$HEAL" = 1 ]; then
  echo "-- 自愈前置修复（restore-broken）"
  out="$(bash "$SD/heal.sh" restore-broken 2>&1)"; echo "$out" | sed 's/^/   /'
  [ -n "$LOG" ] && echo "$(date -Iseconds) restore-broken: $out" >> "$LOG"
fi

chk(){ name="$1"; shift; echo "-- $name"; if "$@"; then echo "   ok"; return 0; fi
  if [ "$HEAL" = 1 ]; then
    # 通用恢复：不按检查名映射，直接按基线修，避免再出现"源=目标"的自引用
    bash "$SD/heal.sh" restore-broken >/dev/null 2>&1
    if "$@"; then echo "   healed"; [ -n "$LOG" ] && echo "$(date -Iseconds) $name healed" >> "$LOG"; return 0; fi
  fi
  echo "   FAIL"; fail=1; return 1; }

# --- 环境 ---
chk "Python 可用"    bash -c 'command -v python3 >/dev/null && python3 -V || { command -v python >/dev/null && python -V; }'
chk "bash 可用"      bash -c 'command -v bash >/dev/null'
echo "-- Python 探测: $({ command -v python3 && python3 -V; } 2>/dev/null || { command -v python && python -V; } 2>/dev/null || command -v py || echo 无)"
echo "-- 平台: $(uname -s 2>/dev/null || echo unknown)"

# --- Skill 自身完整性（相对 skill 根目录）---
chk "SKILL.md 存在"        test -s "$SKILL_ROOT/SKILL.md"
chk "gate.sh 存在"          test -s "$SD/gate.sh"
chk "doctor.sh 存在"        test -s "$SD/doctor.sh"
chk "heal.sh 存在"          test -s "$SD/heal.sh"
chk "自愈引擎存在"          test -s "$SD/自愈.py"
chk "自愈基线存在"          test -s "$SKILL_ROOT/assets/baseline/MANIFEST.json"
chk "自愈基线副本齐全"      bash -c "bash '$SD/heal.sh' integrity >/dev/null 2>&1"
chk "check_traceability.py" test -s "$SD/check_traceability.py"
chk "check_state_commands.py" test -s "$SD/check_state_commands.py"
chk "collect_evidence.sh"   test -s "$SD/collect_evidence.sh"
chk "state.json 模板存在"    test -s "$SKILL_ROOT/assets/state.json"
chk "references 目录非空"    bash -c "test -d '$SKILL_ROOT/references' && ls '$SKILL_ROOT/references' | grep -q ."

# --- state.json 合法性（若项目已初始化）---
chk "state.json 可解析" "$PY" - "$SKILL_ROOT/assets/state.json" <<'PY'
import json,sys
try: json.load(open(sys.argv[1])); raise SystemExit(0)
except Exception as e: print(e); raise SystemExit(1)
PY

# --- 基线完整性（自愈能力的前提）---
echo "-- 基线与文件一致性"
VOUT="$(bash "$SD/heal.sh" verify --json 2>/dev/null)"; VRC=$?
case "$VRC" in
  0) echo "   ok";;
  3) echo "   告警（不阻断）：以下文件内容与基线不同，属本地定制可忽略；确属损坏用 bash scripts/heal.sh restore <文件>"
     printf '%s\n' "$VOUT" | "$PY" -c 'import json,sys;d=json.load(sys.stdin);print("     drift:", ", ".join(d.get("drift") or []) or "-")' 2>/dev/null || echo "     $VOUT";;
  2) echo "   FAIL：自愈基线不可用（MANIFEST.json 缺失/损坏），此时 --heal 无法工作，别反复重试"
     echo "        处置：① 有完好副本时 bash scripts/heal.sh snapshot --force 重建基线；② 否则重装 Skill 取回 assets/baseline"
     fail=1;;
  *) echo "   FAIL：文件缺失或已损坏"
     printf '%s\n' "$VOUT" | "$PY" -c 'import json,sys;d=json.load(sys.stdin);print("     missing:", d.get("missing") or "-", "| broken:", d.get("broken") or "-")' 2>/dev/null || echo "     $VOUT"
     echo "        处置：bash scripts/doctor.sh <项目根> --heal 自动恢复；报「基线里没有/副本缺失」才允许重装"
     fail=1;;
esac

# --- 项目侧（可选，缺失仅告警不阻断）---
if [ -f assets/state.json ]; then
  chk "项目 state.json 可解析" "$PY" - "assets/state.json" <<'PY'
import json,sys
try: json.load(open(sys.argv[1])); raise SystemExit(0)
except Exception as e: print(e); raise SystemExit(1)
PY
else
  echo "-- 项目 assets/state.json 未初始化（告警，不阻断）"
fi

if [ "$fail" = 0 ]; then echo "DOCTOR PASS"; exit 0; else echo "DOCTOR FAIL"; exit 1; fi
