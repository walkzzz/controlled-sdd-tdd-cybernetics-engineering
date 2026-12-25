#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补字段：把台账里「历史条目缺 found_at / closed_at」这件事变成一张待填表，而不是一次猜数。

为什么需要它：`度量.py --derive-e` 要 `found_at`（缺陷是上线前还是上线后发现），
`--derive-tau` 要 `closed_at`（关闭时间）。新条目已经由 `记录问题.py` / `关闭问题.py`
自动写入，但**历史条目**两条都没有——于是 e 和 τ 永久不可测，H 也就永久是 null。

三条现实约束决定了这个脚本只能长成这样：
1. **不许从现有字段推断**。台账里的 `stage`（INIT/VERIFY/RELEASE/RETRO）是流程阶段，
   不是「发现阶段」；拿它推 `found_at` 是最典型的口径窜改，会让 e 变成自己编的数。
2. **不许批量填同一个值**。历史条目不是同一天发现的，全填 `2026-12-01` 等于造数据。
   所以模板里每个 id 都是 null，谁真知道就填谁，剩下的保持 null。
3. **推断值不许入库**。填充文件里出现 `derivedFrom` / `inferred` / `estimated` 之类的
   来源标记，整份拒绝——这些字段的语义就是「这是实测时间」，掺进推断值之后没人再分得清。

用法：
    python3 scripts/补字段.py <项目根>                    # 只读：列出缺什么、缺多少
    python3 scripts/补字段.py <项目根> --template 表.json  # 生成待填模板（值为 null）
    python3 scripts/补字段.py <项目根> --apply 表.json     # 校验后写回 issues.json
退出码：0 成功；2 参数错误或填充文件校验失败（此时一个字节都不写）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

FIELDS = ("found_at", "closed_at")
# 这些键一旦出现，说明填的是推断值而不是观测值。
FORBIDDEN_MARKERS = ("derivedFrom", "derived_from", "inferred", "estimated", "guess", "source")
# 这些字面量不算填了。
PLACEHOLDERS = {"", "null", "none", "unknown", "tbd", "?", "待填", "未知"}


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _ledger(project: Path) -> Tuple[Path, Any]:
    p = project / ".csiv" / "issues.json"
    if not p.exists():
        return p, None
    try:
        return p, json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return p, None


def _rows(doc: Any) -> List[Dict[str, Any]]:
    if isinstance(doc, dict):
        return [i for i in (doc.get("issues") or []) if isinstance(i, dict)]
    if isinstance(doc, list):
        return [i for i in doc if isinstance(i, dict)]
    return []


def gaps(project: Path) -> Dict[str, Any]:
    """只读体检：哪条缺哪个字段、缺多少、补上之后能推出什么。"""
    path, doc = _ledger(project)
    if doc is None:
        return {"status": "no-ledger", "path": str(path),
                "note": "没有可解析的 .csiv/issues.json：先跑 记录问题.py 建台账"}
    rows = _rows(doc)
    missing = {f: [r.get("id") for r in rows if not str(r.get(f) or "").strip()] for f in FIELDS}
    closed = [r for r in rows if str(r.get("status")) == "closed"]
    return {"status": "ok", "path": str(path), "total": len(rows), "closed": len(closed),
            "missing": {f: len(v) for f, v in missing.items()},
            "missingIds": missing,
            "effects": {
                "e": ("可推（上线后发现条数 ÷ 已标注条数）"
                      if missing["found_at"] else "仍缺：无一条标注 found_at"),
                "tau": ("可推（closed_at − at 均值）"
                        if closed and len(missing["closed_at"]) < len(rows)
                        else "仍缺：没有 closed_at，且已关闭 %d 条" % len(closed)),
            }}


def template(project: Path) -> Dict[str, Any]:
    """给一张表：每个 id 一行，两个字段都是 null。不预填、不批量。"""
    _, doc = _ledger(project)
    rows = _rows(doc)
    return {"schema": 1,
            "_hint": "只填你真知道的时间，形如 2026-12-24T15:00:00+08:00。"
                     "不知道就保持 null —— null 会继续算「未标注」，而编一个时间会让 e/τ 从此不可信。"
                     "不要写 derivedFrom/inferred/source 之类的来源标记，写了整份会被拒绝。",
            "fills": {str(r.get("id")): {"found_at": None, "closed_at": None,
                                         "_summary": str(r.get("summary") or "")[:60]}
                      for r in rows}}


def _parse_time(v: Any) -> Optional[dt.datetime]:
    s = str(v).strip().replace("Z", "+00:00")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def validate(fill: Dict[str, Any]) -> List[str]:
    """返回问题清单。空清单才允许写盘——半份写进去比不写更糟。"""
    bad: List[str] = []
    if not isinstance(fill.get("fills"), dict):
        return ["填充文件缺少 fills 对象"]
    for marker in FORBIDDEN_MARKERS:
        if marker in json.dumps(fill, ensure_ascii=False):
            bad.append("填充文件里出现 %s：这些字段只收实测时间，推断值不许入库" % marker)
    for iid, vals in fill["fills"].items():
        if not isinstance(vals, dict):
            bad.append("%s：值必须是对象" % iid)
            continue
        parsed: Dict[str, dt.datetime] = {}
        for f in FIELDS:
            if f not in vals:
                continue
            raw = vals[f]
            if raw is None or str(raw).strip().lower() in PLACEHOLDERS:
                continue
            t = _parse_time(raw)
            if t is None:
                bad.append("%s.%s = %r 不是可解析时间（要 ISO 8601，如 2026-12-24T15:00:00+08:00）"
                           % (iid, f, raw))
            else:
                parsed[f] = t
        if len(parsed) == 2 and parsed["closed_at"] < parsed["found_at"]:
            bad.append("%s：closed_at 早于 found_at，时间线自相矛盾" % iid)
    return bad


def apply(project: Path, fill: Dict[str, Any]) -> Dict[str, Any]:
    path, doc = _ledger(project)
    if doc is None:
        return {"status": "error", "reason": "没有可解析的 .csiv/issues.json"}
    rows = _rows(doc)
    by_id = {str(r.get("id")): r for r in rows}
    written, unknown = 0, []
    for iid, vals in fill["fills"].items():
        row = by_id.get(iid)
        if row is None:
            unknown.append(iid)
            continue
        for f in FIELDS:
            raw = (vals or {}).get(f)
            if raw is None or str(raw).strip().lower() in PLACEHOLDERS:
                continue
            row[f] = str(raw).strip()
            written += 1
    if written:
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8", newline="\n")
    after = gaps(project)
    return {"status": "applied" if written else "no-change", "written": written,
            "unknownIds": unknown, "missingAfter": after.get("missing"),
            "note": "接着跑：度量.py --derive-e 与 --derive-tau，把 e/τ 写进观测再 --write"}


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="台账缺字段补录（默认只读）")
    ap.add_argument("project")
    ap.add_argument("--template", metavar="OUT", help="生成待填模板到这个路径")
    ap.add_argument("--apply", metavar="FILL", help="校验并写回填充文件")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2

    if args.template:
        out = Path(args.template)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(template(project), ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        print(json.dumps({"status": "template-written", "path": str(out),
                          "ids": len(template(project)["fills"])}, ensure_ascii=False))
        return 0

    if args.apply:
        try:
            fill = json.loads(Path(args.apply).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(json.dumps({"status": "error", "reason": "填充文件不可解析: %s" % exc},
                             ensure_ascii=False))
            return 2
        bad = validate(fill)
        if bad:
            print(json.dumps({"status": "rejected", "problems": bad,
                              "reason": "校验未通过，未写入任何字段"}, ensure_ascii=False))
            return 2
        print(json.dumps(apply(project, fill), ensure_ascii=False))
        return 0

    g = gaps(project)
    if args.json or g["status"] != "ok":
        print(json.dumps(g, ensure_ascii=False))
    else:
        print("台账 %s：共 %d 条，已关闭 %d 条" % (g["path"], g["total"], g["closed"]))
        for f in FIELDS:
            print("  缺 %-9s %d 条" % (f, g["missing"][f]))
        print("  补上之后：e = %s；τ = %s" % (g["effects"]["e"], g["effects"]["tau"]))
        print("  生成待填表：python3 scripts/补字段.py %s --template .csiv/待补字段.json" % project)
    return 0 if g["status"] == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
