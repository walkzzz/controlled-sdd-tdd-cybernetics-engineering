#!/usr/bin/env bash
# v1.1 确定性门禁：任何证据缺失或检查失败均必须非零退出
# 用法: bash gate.sh <S|M|L|C> [项目根目录]
set -u
# v1.4.12：档位不再默认成 M。原写法 `TIER="${1:-M}"` 让「忘传档位」与「M 档证据不足」
# 都退到 exit 1，调用方（尤其 CI 里传了空变量的 workflow）永远看不出是自己参数错了。
TIER="${1:-}"
case "$TIER" in
  S|M|L|C) ;;
  *) echo "用法: bash gate.sh <S|M|L|C> [项目根目录]" >&2
     echo "GATE FAIL: 档位缺失或非法（收到 '${TIER}'），exit 2 以区别于证据不足的 exit 1" >&2
     exit 2 ;;
esac
ROOT="${2:-.}"
SD="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 解释器探测（v1.4.6）：Windows 上常见「只有 python、没有 python3」，硬编码 python3 会让
# 门禁自己报「'python3' is not recognized」——那是环境缺命令，不是证据不足，两者混在一起
# 就再也分不清「门禁判失败」和「门禁跑不起来」。与 heal.sh 保持同一探测顺序。
PY=""
for c in python3 python; do command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }; done
[ -n "$PY" ] || { echo "GATE FAIL: 找不到 python3/python，无法执行 Python 检查" >&2; exit 2; }
export PY   # 子 bash -c '...' 里的 "$PY" 需要它；不导出会展开成空串，报「: command not found」
cd "$ROOT" || { echo "GATE FAIL: 无法进入项目根目录 $ROOT"; exit 2; }
echo "== GATE v1.1 tier=$TIER root=$(pwd) =="
fail=0
req(){ name="$1"; shift; echo "-- $name"; if "$@"; then echo "   ok"; else echo "   FAIL"; fail=1; fi; }
have(){ test -e "$1" && test -s "$1"; }
nonempty_file(){ test -f "$1" && test -s "$1"; }
approved(){ "$PY" - "$1" <<'PY'
import re,sys,pathlib
p=pathlib.Path(sys.argv[1])
if not p.exists() or p.stat().st_size==0: raise SystemExit(1)
s=p.read_text(errors='ignore')
bad=['未配置','PENDING','待批准','TODO','批准人：']
good=bool(re.search(r'(批准人|审批人|approver)\s*[:：]\s*([^\s未待T][^\n]*)',s,re.I))
raise SystemExit(0 if good and not re.search(r'(未配置|PENDING|待批准|TODO)',s,re.I) else 1)
PY
}
trace(){ req "追溯检查" "$PY" "$SD/check_traceability.py" --state assets/state.json; }
case "$TIER" in
  S)
    req "S档回归命令存在" "$PY" "$SD/check_state_commands.py" assets/state.json
    req "S档回归命令真实通过" bash -c '
      "$PY" - <<PY
import json,subprocess,sys
s=json.load(open("assets/state.json"))
cmds=s.get("regression_commands") or ([s["red_command"]] if s.get("red_command") else [])
if not cmds: raise SystemExit(1)
for c in cmds:
    if subprocess.run(c,shell=True).returncode!=0: raise SystemExit(1)
PY' ;;
  M)
    trace
    req "M档验证矩阵存在" nonempty_file 验证矩阵.md ;;
  L)
    trace
    req "L档契约存在" nonempty_file 接口契约.md
    req "L档迁移回滚存在" bash -c 'set -- migrations/*_up.sql migrations/*up*.sql; up=$1; set -- migrations/*_down.sql migrations/*down*.sql; down=$1; [ -n "$up" ] && [ -f "$up" ] && [ -n "$down" ] && [ -f "$down" ]' ;;
  C)
    trace
    req "C档验证矩阵存在" nonempty_file 验证矩阵.md
    req "C档风险台账存在" nonempty_file risk-ledger.md
    req "C档威胁模型存在" nonempty_file 威胁模型.md
    req "C档批准记录有效" approved 批准记录.md
    req "C档回滚方案存在" nonempty_file 回滚方案.md
    req "C档故障演练证据存在" nonempty_file 故障演练证据.md ;;
  *) echo "未知档位 $TIER（必须通过S|M|L|C显式选档）"; exit 2 ;;
esac
# v1.6.0：L2 观测接 L3 决策。项目在 .csiv/state.json 写了 gate_mode 才生效——
# 没接线就跳过，门禁不替项目决定强度（那是定律 4 的事，由 成熟度.py 判）。
if [ -f .csiv/state.json ] && grep -q '"gate_mode"' .csiv/state.json 2>/dev/null; then
  echo "-- 度量门（L2 预警线 -> L3 判定）"
  "$PY" "$SD/度量门.py" "$(pwd)"
  mg=$?
  case "$mg" in
    0) echo "   ok" ;;
    3) echo "   BLOCKED：H 低于预警线，block 态拒绝放行"; fail=1 ;;
    4) echo "   REFUSED：定律 4 门禁强度超过成熟度，先降为告警态"; fail=1 ;;
    *) echo "   FAIL：度量门执行错误 exit=$mg"; fail=1 ;;
  esac
fi
if [ "$fail" = 0 ]; then echo "GATE PASS"; exit 0; else echo "GATE FAIL"; exit 1; fi
