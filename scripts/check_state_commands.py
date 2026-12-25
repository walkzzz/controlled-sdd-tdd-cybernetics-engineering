#!/usr/bin/env python3
"""检查状态是否记录真实RED/回归命令。"""
import json,sys,pathlib
try:
    s=json.loads(pathlib.Path(sys.argv[1] if len(sys.argv)>1 else 'assets/state.json').read_text(encoding='utf-8'))
except Exception:
    raise SystemExit(2)
raise SystemExit(0 if s.get('regression_commands') or s.get('red_command') else 1)
