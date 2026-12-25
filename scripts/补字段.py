#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补字段：把台账里「历史条目缺时间/缺发现阶段」这件事变成一张待填表，而不是一次猜数。

为什么需要它：`度量.py --derive-e` 要 **发现阶段**（上线前还是上线后发现），
`--derive-tau` 要 `at` 与 `closed_at`。新条目已经由 `记录问题.py` / `关闭问题.py`
自动写入，但**历史条目**没有——于是 e 和 τ 永久不可测，H 也就永久是 null。

四个字段，语义各不相同，混用一次就再也分不清（v1.26 修掉的真缺陷）：

    found_at     时间戳   什么时候发现的（RCA / 时间线用）
    closed_at    时间戳   什么时候关闭的（τ 用）
    found_phase  枚举     pre-release | post-release  —— e 只认这个
    at           时间戳   记录时刻，由 记录问题.py 自动写，不归本脚本管

三条现实约束决定了这个脚本只能长成这样：
1. **不许从现有字段推断**。台账里的 `stage`（INIT/VERIFY/RELEASE）是流程阶段，
   不是「发现阶段」；拿它推 found_phase 是最典型的口径窜改，会让 e 变成自己编的数。
2. **不许批量填同一个值**。历史条目不是同一天发现的，全填 `2026-12-01` 等于造数据。
   所以模板里每个 id 都是 null，谁真知道就填谁，剩下的保持 null。
3. **推断值不许入库**。填充文件里出现 `derivedFrom` / `inferred` / `estimated` 之类的
   来源标记，整份拒绝——这些字段的语义就是「这是实测值」，掺进推断值之后没人再分得清。

用法：
    python3 scripts/补字段.py <项目根>                       # 只读：列出缺什么、缺多少
    python3 scripts/补字段.py <项目根> --template 表.json     # 生成待填模板（值为 null）
    python3 scripts/补字段.py <项目根> --apply 表.json        # 校验后写回
    python3 scripts/补字段.py <项目根> --mark-legacy [--apply] # 给缺时间的行打「无人知道」来源标记
退出码：0 成功；2 参数错误或填充文件校验失败（此时一个字节都不写）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TIME_FIELDS = ("found_at", "closed_at")
PHASE_FIELD = "found_phase"
FIELDS = TIME_FIELDS + (PHASE_FIELD,)
PHASES = ("pre-release", "post-release")
# 这些键一旦出现，说明填的是推断值而不是观测值。
FORBIDDEN_MARKERS = ("derivedFrom", "derived_from", "inferred", "estimated", "guess", "source")
# 这些字面量不算填了。
PLACEHOLDERS = {"", "null", "none", "unknown", "tbd", "?", "待填", "未知"}
# 来源标记只由本脚本写，用来区分「真没人知道」和「还没人填」。
SOURCE_FIELD = "found_at_source"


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


def _has(row: Dict[str, Any], f: str) -> bool:
    return bool(str(row.get(f) or "").strip().lower() not in PLACEHOLDERS)


def _phase_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    c = {"pre-release": 0, "post-release": 0, "missing": 0}
    for r in rows:
        v = str(r.get(PHASE_FIELD) or "").strip().lower()
        if v in PHASES:
            c[v] += 1
        else:
            c["missing"] += 1
    return c


def gaps(project: Path) -> Dict[str, Any]:
    """只读体检：哪条缺哪个字段、缺多少、补上之后能推出什么。"""
    path, doc = _ledger(project)
    if doc is None:
        return {"status": "no-ledger", "path": str(path),
                "note": "没有可解析的 .csiv/issues.json：先跑 记录问题.py 建台账"}
    rows = _rows(doc)
    missing = {f: [r.get("id") for r in rows if not _has(r, f)] for f in FIELDS}
    closed = [r for r in rows if str(r.get("status")) == "closed"]
    phases = _phase_counts(rows)
    return {"status": "ok", "path": str(path), "total": len(rows), "closed": len(closed),
            "missing": {f: len(v) for f, v in missing.items()},
            "missingIds": missing, "phases": phases,
            "effects": {
                "e": ("可推（上线后发现 ÷ 已标注阶段）" if phases["missing"] == 0
                      else "仍缺：%d 条没有 found_phase（e 的分母不含它们）" % phases["missing"]),
                "tau": ("可推（closed_at − found_at 均值）"
                        if closed and all(_has(r, "closed_at") for r in closed)
                        else "仍缺：已关闭 %d 条里有 %d 条没有 closed_at"
                             % (len(closed), sum(1 for r in closed if not _has(r, "closed_at")))),
            }}


def template(project: Path) -> Dict[str, Any]:
    """给一张表：每个 id 一行，三个字段都是 null。不预填、不批量。"""
    _, doc = _ledger(project)
    rows = _rows(doc)
    return {"schema": 2,
            "_hint": "只填你真知道的值。时间形如 2026-12-24T15:00:00+08:00；"
                     "found_phase 只能是 pre-release 或 post-release。"
                     "不知道就保持 null —— null 会继续算「未标注」，而编一个值会让 e/τ 从此不可信。"
                     "不要写 derivedFrom/inferred/source 之类的来源标记，写了整份会被拒绝。",
            "fills": {str(r.get("id")): {f: None for f in FIELDS} | {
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
    # 只扫真实填充值：`_hint`、`_summary` 这类下划线键是说明文字，而说明文字里
    # 恰好会写着「不要写 derivedFrom/source」——把它们一起扫，模板原样提交也会被拒。
    payload = json.dumps({k: v for k, v in fill["fills"].items()
                          if not str(k).startswith("_")}, ensure_ascii=False)
    for marker in FORBIDDEN_MARKERS:
        if marker in payload:
            bad.append("填充文件里出现 %s：这些字段只收实测值，推断值不许入库" % marker)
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
            if f == PHASE_FIELD:
                if str(raw).strip().lower() not in PHASES:
                    bad.append("%s.%s = %r 不是发现阶段（只能是 pre-release 或 post-release）"
                               % (iid, f, raw))
                continue
            t = _parse_time(raw)
            if t is None:
                bad.append("%s.%s = %r 不是可解析时间（要 ISO 8601，如 2026-12-24T15:00:00+08:00）；"
                           "发现阶段请填 found_phase，不要塞进时间字段" % (iid, f, raw))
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
            "phasesAfter": after.get("phases"),
            "note": "接着跑：度量.py --derive-e 与 --derive-tau，把 e/τ 写进观测再 --write"}


def mark_legacy(project: Path, write: bool) -> Dict[str, Any]:
    """给缺 found_at 的历史条目打 `found_at_source=legacy-unknown`。

    为什么要有这一步：空字段和「确认无人知道」在报告里长得一样。
    `--mark-legacy` **不写任何时间**，只把「这里真的没有观测值」这件事写进台账，
    于是下一次看 H=null 的人能一眼分清是「没填」还是「补不了」——
    决断（v1.26）：**不把记录时间 `at` 复制成 `found_at`**。记录时刻 ≠ 发现时刻，
    尤其批量补录时，那等于给 RCA 造一条假时间线。
    """
    path, doc = _ledger(project)
    if doc is None:
        return {"status": "error", "reason": "没有可解析的 .csiv/issues.json"}
    rows = _rows(doc)
    legacy, recorded, already = [], [], 0
    for r in rows:
        src = str(r.get(SOURCE_FIELD) or "").strip()
        if src:
            already += 1
            continue
        rid = str(r.get("id"))
        if _has(r, "found_at"):
            if write:
                r[SOURCE_FIELD] = "recorded"
            recorded.append(rid)
        else:
            if write:
                r[SOURCE_FIELD] = "legacy-unknown"
            legacy.append(rid)
    if write and (legacy or recorded):
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8", newline="\n")
    return {"status": "marked" if write else "dry-run",
            "wouldMarkOrMarked": {"legacy-unknown": len(legacy), "recorded": len(recorded)},
            "alreadyMarked": already, "ids": {"legacy-unknown": legacy, "recorded": recorded},
            "note": "只打来源标记，不写时间。e/τ 仍要靠 found_phase / closed_at 才能算"}


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="台账缺字段补录（默认只读）")
    ap.add_argument("project")
    ap.add_argument("--template", metavar="OUT", help="生成待填模板到这个路径")
    ap.add_argument("--apply", metavar="FILL", help="校验并写回填充文件")
    ap.add_argument("--mark-legacy", action="store_true",
                    help="给缺 found_at 的行打 legacy-unknown 来源标记（不加 --apply 只干跑）")
    ap.add_argument("--write", action="store_true", help="配合 --mark-legacy 真正写盘")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project},
                         ensure_ascii=False))
        return 2

    if args.mark_legacy:
        out = mark_legacy(project, bool(args.write))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("status") in ("marked", "dry-run") else 2
    if args.template:
        out = Path(args.template)
        out.parent.mkdir(parents=True, exist_ok=True)
        tpl = template(project)
        out.write_text(json.dumps(tpl, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        print(json.dumps({"status": "template-written", "path": str(out),
                          "ids": len(tpl["fills"])}, ensure_ascii=False))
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
            print("  缺 %-11s %d 条" % (f, g["missing"][f]))
        print("  发现阶段：pre-release %d / post-release %d / 未标注 %d"
              % (g["phases"]["pre-release"], g["phases"]["post-release"], g["phases"]["missing"]))
        print("  补上之后：e = %s；τ = %s" % (g["effects"]["e"], g["effects"]["tau"]))
        print("  生成待填表：python3 scripts/补字段.py %s --template .csiv/待补字段.json" % project)
    return 0 if g["status"] == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
