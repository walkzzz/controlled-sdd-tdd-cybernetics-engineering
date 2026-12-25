#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调用过程中记录问题: 记录问题.py <项目根> <严重度> <阶段> <摘要> [target] [detail文件]
严重度: blocker|major|minor|nit
环境变量 CSIV_FOUND_AT=pre-release|post-release 标记「上线前发现 / 上线后发现」。
逃逸率 e 只认这个字段：`stage` 是流程阶段（INIT/VERIFY/RELEASE），拿它当逃逸口径是错的。
"""
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path

FOUND_AT = ("pre-release", "post-release")


def main():
    if len(sys.argv) < 5:
        print("用法: 记录问题.py <项目根> <severity> <stage> <summary> [target] [detail]", file=sys.stderr); return 2
    proj = Path(sys.argv[1]).resolve(); csiv = proj / ".csiv"; csiv.mkdir(parents=True, exist_ok=True)
    sev, stage, summary = sys.argv[2], sys.argv[3], sys.argv[4]
    target = sys.argv[5] if len(sys.argv) > 5 else "skill"
    detail = ""
    if len(sys.argv) > 6 and Path(sys.argv[6]).exists():
        detail = Path(sys.argv[6]).read_text(encoding="utf-8", errors="replace")[-2000:]
    found_at = (os.environ.get("CSIV_FOUND_AT") or "pre-release").strip().lower()
    if found_at not in FOUND_AT:
        print("ERROR CSIV_FOUND_AT 只能是 pre-release 或 post-release（收到 %r）" % found_at, file=sys.stderr)
        return 2
    item = {"severity": sev, "stage": stage, "summary": summary, "target": target,
            "found_at": found_at,
            "detail": detail, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with open(csiv / "issues.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")
    print("recorded:", json.dumps(item, ensure_ascii=False)[:200]); return 0

if __name__ == "__main__":
    sys.exit(main())
