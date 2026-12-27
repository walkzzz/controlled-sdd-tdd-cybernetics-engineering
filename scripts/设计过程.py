#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""设计过程台账：把「过程中想过什么、弃了什么、凭什么」逐条落盘，供 AI 与人 review。

为什么要它（规则 14）：
  规格记的是「要做什么」，ADR 记的是「定稿的架构决定」，复盘记的是「问题与教训」。
  三者都不记「中间的岔路」——而 review 最贵的判断恰恰在岔路上：
  这条判据为什么选它、另一个方案为什么弃、当时依赖了什么假设、什么条件下该回头改。
  这些只在对话里存在的那一刻，人和 AI 都只能看结果，无法复核过程。

形态（一条记录一行 JSON，追加式）：
  <项目根>/.csiv/设计过程.jsonl
  {"at","task_id","phase","decision","alternatives","evidence","revisit_if","by"}
  - alternatives 必须写出**被弃的方案与弃它的理由**，写「无 / 略 / 没想过」等于没记；
  - evidence 必须是能重跑的命令或能打开的文件/行（不是「已验证」三个字）；
  - revisit_if 是「什么时候该回来改这条」——没有它，这条决定会变成不可质疑的历史。

用法：
  python scripts/设计过程.py <项目根> --add --decision "…" --alternatives "A：…；弃因：…" --evidence "moon test …：1359/1359" [--revisit-if "…"] [--phase GREEN] [--task-id S211]
  python scripts/设计过程.py <项目根> --check            # 校验台账（缺失/损坏/空弃案/空证据）退 3
  python scripts/设计过程.py <项目根> --render [--out .csiv/设计过程.md]   # 给人读的表
  python scripts/设计过程.py --selftest                  # 临时目录里跑三条自检

退出码：0=合格 / 2=参数错误、台账缺失或损坏 / 3=有条目不合格 / 1=selftest 失败
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

LOG_REL = Path(".csiv") / "设计过程.jsonl"
REQUIRED = ("decision", "alternatives", "evidence")
EMPTY_OK = {"", "-", "—", "无", "略", "n/a", "na", "none", "null", "没想过", "暂无", "待定"}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_path(root: Path) -> Path:
    return root / LOG_REL


def emptyish(s: str) -> bool:
    return (s or "").strip().lower() in EMPTY_OK


def cmd_add(root: Path, args) -> int:
    rec = {
        "at": now_iso(),
        "task_id": args.task_id or "",
        "phase": args.phase or "",
        "decision": (args.decision or "").strip(),
        "alternatives": (args.alternatives or "").strip(),
        "evidence": (args.evidence or "").strip(),
        "revisit_if": (args.revisit_if or "").strip(),
        "by": args.by or "agent",
    }
    bad = [k for k in REQUIRED if emptyish(rec[k])]
    if bad:
        print(json.dumps({
            "status": "rejected",
            "reason": "必填项为空或是空话：" + ", ".join(bad),
            "hint": "alternatives 要写「弃了什么 + 为什么弃」；evidence 要写能重跑的命令或能打开的文件。"
                    "写不出来的那一条，通常说明这个决定还没想清楚。",
        }, ensure_ascii=False))
        return 2
    if not rec["revisit_if"]:
        rec["revisit_if"] = ""
    path = log_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(json.dumps({"status": "appended", "path": str(path), "record": rec}, ensure_ascii=False))
    return 0


def load_records(root: Path) -> tuple[list[dict], list[str]]:
    path = log_path(root)
    if not path.is_file():
        return [], ["no-log"]
    recs: list[dict] = []
    problems: list[str] = []
    for i, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except Exception:
            problems.append(f"L{i}: 不是合法 JSON（损坏与缺失必须分开报：先看一眼原文，别整份丢掉）")
            continue
        if not isinstance(rec, dict):
            problems.append(f"L{i}: 不是对象")
            continue
        rec["_line"] = i
        recs.append(rec)
    return recs, problems


def cmd_check(root: Path, args) -> int:
    recs, problems = load_records(root)
    if "no-log" in problems:
        print(json.dumps({
            "status": "no-log",
            "path": str(log_path(root)),
            "detail": "还没有设计过程台账。没记不等于没问题：M/L/C 档交付前必须至少记下关键岔路。",
        }, ensure_ascii=False))
        return 2
    violations: list[str] = []
    for rec in recs:
        ln = rec.get("_line")
        for k in REQUIRED:
            if emptyish(str(rec.get(k, ""))):
                violations.append(f"L{ln}: `{k}` 为空或是空话")
        if not str(rec.get("at", "")).strip():
            violations.append(f"L{ln}: 缺 `at` 时间（追不了时间线，就等于没有过程）")
        alt = str(rec.get("alternatives", ""))
        if alt and len(alt.strip()) < 8:
            violations.append(f"L{ln}: `alternatives` 太短（{len(alt.strip())} 字），看不出弃了什么")
    status = "ok" if not (problems or violations) else "violated"
    print(json.dumps({
        "status": status,
        "path": str(log_path(root)),
        "records": len(recs),
        "corrupt_lines": [p for p in problems if p != "no-log"],
        "violations": violations,
        "hint": ("每条要能回答三问：定了什么 / 弃了什么及为什么 / 凭什么（可重跑的证据）。"
                 "全长但空洞的台账比没有更难 review。"),
    }, ensure_ascii=False))
    if status == "ok":
        return 0
    return 3


def cmd_render(root: Path, args) -> int:
    recs, problems = load_records(root)
    if "no-log" in problems:
        print(json.dumps({"status": "no-log", "path": str(log_path(root))}, ensure_ascii=False))
        return 2
    lines = ["# 设计过程（自动渲染，勿手改）", ""]
    lines.append(f"来源：`{LOG_REL.as_posix()}`，共 {len(recs)} 条。渲染时间 {now_iso()}。")
    lines.append("")
    lines.append("读法：先看「弃案与理由」——review 的价值在岔路上，不在结论上。")
    lines.append("")
    lines.append("| # | 时间 | 阶段 | 决定 | 弃了什么 · 为什么 | 证据 | 何时该回头改 |")
    lines.append("|---|---|---|---|---|---|---|")
    for i, rec in enumerate(sorted(recs, key=lambda r: str(r.get("at", ""))), 1):
        def cell(k: str) -> str:
            v = str(rec.get(k, "") or "").replace("|", "/").replace("\n", " ").strip()
            return v if v else "—"
        lines.append("| {} | {} | {} | {} | {} | {} | {} |".format(
            i, cell("at"), cell("phase"), cell("decision"), cell("alternatives"),
            cell("evidence"), cell("revisit_if")))
    if problems:
        lines.append("")
        lines.append("> 台账里还有坏行：" + "；".join(problems))
    text = "\n".join(lines) + "\n"
    out = Path(args.out) if args.out else None
    if out:
        if not out.is_absolute():
            out = root / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(json.dumps({"status": "rendered", "out": str(out), "records": len(recs)}, ensure_ascii=False))
    else:
        sys.stdout.write(text)
        print(json.dumps({"status": "rendered", "records": len(recs)}, ensure_ascii=False))
    return 0


def cmd_selftest(_args) -> int:
    ok = True
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # 1) 空弃案必须被拒
        ns = argparse.Namespace(task_id="T1", phase="PLAN", decision="用 A 方案",
                                alternatives="无", evidence="moon test：1/1", revisit_if="", by="selftest")
        rc = cmd_add(root, ns)
        ok &= (rc == 2 and not log_path(root).exists())
        print("selftest 1 空弃案被拒: rc=%d exists=%s" % (rc, log_path(root).exists()))
        # 2) 合格记录能落、能查、能渲染
        ns.alternatives = "B 方案：复用旧判据；弃因：两处实现会漂成两个结论"
        rc = cmd_add(root, ns)
        recs, probs = load_records(root)
        ok &= (rc == 0 and len(recs) == 1 and not probs)
        ns2 = argparse.Namespace(out=str(root / "out" / "设计过程.md"))
        rc2 = cmd_render(root, ns2)
        rendered = (root / "out" / "设计过程.md").read_text(encoding="utf-8")
        ok &= (rc2 == 0 and "弃了什么" in rendered and "B 方案" in rendered)
        print("selftest 2 记录/渲染: add_rc=%d render_rc=%d records=%d" % (rc, rc2, len(recs)))
        # 3) 坏行与空证据都必须判出来（损坏≠缺失）
        with open(log_path(root), "a", encoding="utf-8", newline="\n") as f:
            f.write("{坏行\n")
            f.write(json.dumps({"at": now_iso(), "decision": "随手改了一处", "alternatives": "A：…；弃因：…",
                                "evidence": "", "revisit_if": ""}, ensure_ascii=False) + "\n")
        recs, probs = load_records(root)
        out_lines = []
        for r in recs:
            for k in REQUIRED:
                if emptyish(str(r.get(k, ""))):
                    out_lines.append(f"L{r['_line']}: `{k}` 为空或是空话")
        ok &= (any("不是合法 JSON" in p for p in probs) and any("evidence" in v for v in out_lines))
        print("selftest 3 坏行与空证据: corrupt=%d violations=%d" % (len(probs), len(out_lines)))
    print(json.dumps({"status": "selftest-pass" if ok else "selftest-fail"}, ensure_ascii=False))
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="设计过程台账（追加式 JSONL + 渲染）")
    ap.add_argument("root", nargs="?", default=".", help="项目根目录（台账落在 <root>/.csiv/设计过程.jsonl）")
    ap.add_argument("--add", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--decision", default="")
    ap.add_argument("--alternatives", default="")
    ap.add_argument("--evidence", default="")
    ap.add_argument("--revisit-if", dest="revisit_if", default="")
    ap.add_argument("--phase", default="")
    ap.add_argument("--task-id", dest="task_id", default="")
    ap.add_argument("--by", default="agent")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    if args.selftest:
        return cmd_selftest(args)
    root = Path(args.root).resolve()
    if args.add:
        return cmd_add(root, args)
    if args.check:
        return cmd_check(root, args)
    if args.render:
        return cmd_render(root, args)
    ap.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
