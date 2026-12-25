#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调用过程中记录问题: 记录问题.py <项目根> <严重度> <阶段> <摘要> [target] [detail文件]

两个时间/口径字段严格分开，这是 v1.26 修掉的一个真缺陷：

- `found_at`  = **发现时间戳**（本脚本写入当前 UTC 时刻）。它是时间，给 RCA 与 τ 用。
- `found_phase` = **发现阶段**（pre-release / post-release），只由 `CSIV_FOUND_AT` 显式给出。
  `e`（逃逸率）只认这个字段。

为什么必须分开：旧版 `found_at` 里放的是阶段标签，`补字段.py` 又按「时间」校验它，
两个脚本对同一个字段名各有一套语义；而旧版 `CSIV_FOUND_AT` 的**默认值是 pre-release**，
于是每条记录都被默认记成「上线前发现」，`e` 被别人替你算成了 0 —— 一个从不报警的指标。

现在的规矩：**不给就不填**。没设 `CSIV_FOUND_AT` 时 `found_phase` 为 null，
`e` 的分母不含这条，覆盖率不足时 `度量.py` 直接说「不可测」，而不是当 0 算。
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

FOUND_PHASES = ("pre-release", "post-release")


def utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    if len(sys.argv) < 5:
        print("用法: 记录问题.py <项目根> <severity> <stage> <summary> [target] [detail]",
              file=sys.stderr)
        return 2
    proj = Path(sys.argv[1]).resolve()
    csiv = proj / ".csiv"
    csiv.mkdir(parents=True, exist_ok=True)
    sev, stage, summary = sys.argv[2], sys.argv[3], sys.argv[4]
    target = sys.argv[5] if len(sys.argv) > 5 else "skill"
    detail = ""
    if len(sys.argv) > 6 and Path(sys.argv[6]).exists():
        detail = Path(sys.argv[6]).read_text(encoding="utf-8", errors="replace")[-2000:]
    raw_phase = (os.environ.get("CSIV_FOUND_AT") or "").strip().lower()
    if raw_phase and raw_phase not in FOUND_PHASES:
        print("ERROR CSIV_FOUND_AT 只能是 pre-release 或 post-release（收到 %r）；"
              "不确定就别设，留空会记为未标注而不是 pre-release" % raw_phase, file=sys.stderr)
        return 2
    item = {"severity": sev, "stage": stage, "summary": summary, "target": target,
            "found_at": utc(),
            "found_phase": raw_phase or None,
            "detail": detail}
    with open(csiv / "issues.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")
    print("recorded:", json.dumps(item, ensure_ascii=False)[:200])
    if not raw_phase:
        print("NOTE found_phase 未标注：e 的分母不会算这条。事后补法："
              "python3 scripts/补字段.py <项目根> --template .csiv/待补字段.json 里填 found_phase",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
