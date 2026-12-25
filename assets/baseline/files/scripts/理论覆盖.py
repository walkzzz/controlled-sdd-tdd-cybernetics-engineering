#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""理论覆盖：每条理论项都必须指向「能跑的用例」，否则就是文档里的一句话。

为什么需要它：这个技能最隐蔽的缺口不是写错，是**理论写了、代码走不到**
（M5 通路曾经就是这样：`adaptiveEvidence` 恒 false，M4→M5 永远做不到，而文档里
M5 写得很完整）。人工核对「哪些理论已经落地」每次都靠记忆，记忆会漏。所以把
理论项做成一张表，用最近一次回归结果来判覆盖：

  覆盖 = 该理论项声明的用例**存在、且最近一次运行 PASS**。
  文档提到、没有用例钉住 → 判「未钉住」，不是「已覆盖」。

反过来也查：用例引用了不存在的 id（改名或删了用例）→ 判「悬空」，避免矩阵自我粉饰。

用法：
    python3 scripts/理论覆盖.py                      # 用默认结果文件
    python3 scripts/理论覆盖.py --results 结果.json  # 指定回归结果
退出码：0 全项覆盖；2 存在未钉住/悬空/未归类实现文件。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
MATRIX = ROOT / "assets" / "理论覆盖.json"
RESULTS = ROOT / "scripts" / "测试与证据" / "结果.json"


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _read_json(p: Path) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def audit(matrix: Dict[str, Any], results: Dict[str, Any], root: Path) -> Dict[str, Any]:
    rows = {str(c.get("id")): c for c in (results.get("results") or []) if isinstance(c, dict)}
    items = [i for i in (matrix.get("items") or []) if isinstance(i, dict)]
    out: List[Dict[str, Any]] = []
    dangling: List[str] = []
    for it in items:
        cases = [str(c) for c in (it.get("cases") or [])]
        states = []
        for cid in cases:
            r = rows.get(cid)
            if r is None:
                dangling.append(cid)
                states.append({"case": cid, "state": "悬空"})
            else:
                states.append({"case": cid, "state": r.get("status") or "?"})
        missing_impl = [f for f in (it.get("impl") or []) if not (root / f).exists()]
        bad = [s for s in states if s["state"] != "PASS"]
        status = "covered" if (cases and not bad and not missing_impl) else (
            "unpinned" if not cases else "weak")
        out.append({"id": it.get("id"), "kind": it.get("kind"), "title": it.get("title"),
                    "status": status, "cases": states, "missingImpl": missing_impl})
    uncovered = [r["id"] for r in out if r["status"] != "covered"]
    gaps = _gaps(root / "references" / "缺口清单.md")
    return {"items": out, "total": len(out),
            "covered": len(out) - len(uncovered), "uncovered": uncovered,
            "danglingCases": sorted(set(dangling)),
            "knownGaps": gaps,
            "resultsSource": str(results.get("_source") or ""),
            "resultsTotal": results.get("total"), "resultsPassed": results.get("passed"),
            "ok": not uncovered and not set(dangling)}


_GAP_EMPTY_TALK = ("后续完善", "后续补充", "TODO", "todo", "待补充", "TBD", "以后再", "有空再")
_GAP_SECTIONS = ("本机不可测", "未实现", "待拍板", "已拍板")


def _gaps(path: Path) -> Dict[str, Any]:
    """数一数缺口清单里登记了多少条——覆盖率高不等于理论全落地。

    覆盖 36/36 只说明「已落地的那部分都有用例钉住」。若不同时报出还有多少条
    明确没落地，读者会把 36/36 读成「理论全实现了」。这是本函数存在的唯一理由。

    v1.22 起不只数行数，还检查每条是否**真的可执行**：补齐条件那一列不许空、
    不许写「后续完善」这类空话、每条必须归入三类状态之一。清单变成空壳表格时，
    「另有 12 条缺口」比不写更误导，所以空壳要能被审计抓住。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {"present": False, "rows": 0, "note": "没有 references/缺口清单.md",
                "problems": ["缺口清单不存在"]}
    rows = 0
    problems: List[str] = []
    section = ""
    fix_col: Optional[int] = None
    lines = text.splitlines()
    for idx, raw in enumerate(lines):
        s = raw.strip()
        if s.startswith("## "):
            section = s[3:].strip()
            fix_col = None
            if not any(k in section for k in _GAP_SECTIONS):
                problems.append("小节「%s」不属于四类状态（本机不可测/未实现/待拍板/已拍板）"
                                % section)
            continue
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.split("|")[1:-1]]
        if all(set(c) <= set("-: ") and c for c in cells):
            continue  # 表头分隔行
        # 表头 = 紧跟分隔行的那一行：只在这里取「补齐条件」列号，不把它当数据行。
        nxt = [x.strip() for x in (lines[idx + 1].strip().split("|")[1:-1]
                                   if idx + 1 < len(lines) else [])]
        if nxt and all(set(c) <= set("-: ") and c for c in nxt):
            fix_col = cells.index("补齐条件") if "补齐条件" in cells else None
            continue
        if not cells or not cells[0]:
            continue
        # 不能用「非空单元格 ≥3」筛数据行：补齐条件空着的那一行正是最该被抓出来的，
        # 按非空数一筛就整行跳过，缺陷清单瞬间变成「没问题」。
        rows += 1
        label = cells[0]
        if fix_col is None:
            problems.append("「%s」所在小节没有「补齐条件」列" % label)
            continue
        fix = cells[fix_col] if fix_col < len(cells) else ""
        if not fix:
            problems.append("「%s」没写补齐条件" % label)
        elif len(fix) < 6:
            problems.append("「%s」的补齐条件太短（「%s」）" % (label, fix))
        else:
            for w in _GAP_EMPTY_TALK:
                if w in fix:
                    problems.append("「%s」的补齐条件是空话（含「%s」）" % (label, w))
                    break
    return {"present": True, "rows": rows, "problems": problems}


def render(r: Dict[str, Any]) -> str:
    L = ["理论覆盖：%d/%d 项有用例钉住（回归 %s/%s）"
         % (r["covered"], r["total"], r["resultsPassed"], r["resultsTotal"]), ""]
    kg = r.get("knownGaps") or {}
    if kg.get("present"):
        L.append("另有 %d 条已登记缺口（`references/缺口清单.md`）——覆盖率高不等于理论全落地。" % kg["rows"])
    else:
        L.append("注意：没有缺口清单（%s），「全项覆盖」可能被读成「理论全实现」。"
                 % (kg.get("note") or "文件缺失"))
    L.append("")
    L.append("| 理论项 | 名称 | 钉住用例 | 状态 |")
    L.append("|---|---|---|---|")
    for it in r["items"]:
        marks = " ".join("%s:%s" % (c["case"], "" if c["state"] == "PASS" else c["state"])
                         for c in it["cases"]) or "—"
        L.append("| %s | %s | %s | %s |" % (it["id"], it["title"], marks,
                                            "✓" if it["status"] == "covered" else it["status"]))
    if r["danglingCases"]:
        L.append("")
        L.append("悬空用例（矩阵引用了但回归结果里没有）：" + "、".join(r["danglingCases"]))
    if r["uncovered"]:
        L.append("")
        L.append("未钉住：" + "、".join(r["uncovered"]) +
                 " —— 这些理论项只有文档，没有能跑的用例")
    return "\n".join(L)


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="理论项覆盖审计：理论 → 实现 → 用例")
    ap.add_argument("--results", default=str(RESULTS))
    ap.add_argument("--matrix", default=str(MATRIX))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    # 允许用环境变量换矩阵：发布审计（AUD-7）走的是子进程，没有参数可传，
    # 用例要验证「覆盖不足时审计必须失败」就得能从外面注入一份坏矩阵。
    matrix_path = os.environ.get("CSIV_COVERAGE_MATRIX") or args.matrix
    matrix = _read_json(Path(matrix_path))
    if not isinstance(matrix, dict):
        print(json.dumps({"status": "error", "reason": "覆盖矩阵不可解析: %s" % matrix_path},
                         ensure_ascii=False))
        return 2
    results = _read_json(Path(args.results))
    if not isinstance(results, dict) or not results.get("results"):
        print(json.dumps({"status": "error",
                          "reason": "回归结果不可解析或为空: %s（先跑 运行全套测试.py）"
                                    % args.results}, ensure_ascii=False))
        return 2
    results["_source"] = args.results
    r = audit(matrix, results, ROOT)
    if args.json:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print(render(r))
    return 0 if r["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
