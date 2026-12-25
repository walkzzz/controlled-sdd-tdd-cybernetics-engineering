#!/usr/bin/env python3
"""门禁 v1.4 的 S 档回归执行器：读状态文件里的回归命令，在指定根目录逐条执行。
退出码：0=全部通过；1=有命令失败或未声明命令；2=状态文件不可读。"""
import json
import subprocess
import sys
from pathlib import Path

if len(sys.argv) < 2:
    print("用法: run_regression.py <state.json> [项目根]")
    raise SystemExit(2)

state_path = Path(sys.argv[1])
root = Path(sys.argv[2] if len(sys.argv) > 2 else state_path.parent)

try:
    state = json.loads(state_path.read_text())
except Exception as exc:  # noqa: BLE001
    print(f"状态文件不可读: {exc}")
    raise SystemExit(2)

cmds = state.get("regression_commands")
if not cmds:
    red = state.get("red_command")
    cmds = [red] if red else []
if not cmds:
    print("状态文件未声明 regression_commands / red_command，无法执行 S 档回归")
    raise SystemExit(1)

def check_artifacts(root, st):
    pats = st.get("required_artifacts") or []
    if not pats:
        return True, ""
    missing = []
    for pat in pats:
        hits = list(root.glob(pat)) if any(ch in pat for ch in "*?[") else [root / pat]
        if not any(h.exists() for h in hits):
            missing.append(str(pat))
    return (True, "关键产物齐全") if not missing else (False, "缺少关键产物: " + ", ".join(missing))

ok_art, msg_art = check_artifacts(root, state)

for c in cmds:
    print("+ " + str(c))
    rc = subprocess.run(str(c), shell=True, cwd=str(root)).returncode
    if rc != 0:
        print(f"回归命令失败 rc={rc}: {c}")
        raise SystemExit(1)
if not ok_art:
    print("FAIL: " + msg_art)
    raise SystemExit(1)
print("全部回归命令通过" + ("; " + msg_art if msg_art else ""))
raise SystemExit(0)
