#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""flaky 用例隔离区（quarantine）：把「先别管它」变成有到期日、有人复查的动作。

定律 5 的标准动作是「隔离、限期修复」，但只写在文档里就等于没有：没有人记录哪天该回来
复查，隔离区会慢慢变成垃圾场，最后整套用例的红灯都不再可信。所以隔离条目必须带
「到期时间」和「为什么」，并由门禁检查超期。

文件：`<项目根>/.csiv/quarantine.json`
  {"schema": 1, "items": [{"id": "T::B", "until": "2026-12-31", "reason": "...", "addedAt": "..."}]}

三条规矩：
  1. **默认只读**：`--from` 只列候选，`--apply` 才写盘。往隔离区里塞东西会直接降低门禁强度，
     这种动作不该由工具自己决定。
  2. **没有到期日不许进**（`--days` 或 `--until` 二选一，缺一即拒绝）：无期限的隔离等于删除用例。
  3. **超期就是红灯**：`--check` 发现 any(until < 今天) 即退出 3，并点名每一条——
     「已经隔离了」不能成为它一直待在那里的理由。

用法：
  python scripts/隔离.py <项目根> --from .csiv/采集-flaky.json            # 只列候选（dry-run）
  python scripts/隔离.py <项目根> --add "T::B" --days 14 --reason "偶发超时"
  python scripts/隔离.py <项目根> --check [--total 用例总数]
退出码：0 = 无超期；2 = 输入不合法（不写盘）；3 = 有超期条目。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

QUARANTINE_FILE = ".csiv/quarantine.json"
NEAR_DAYS = 3
MAX_SHARE = 0.05


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def today() -> date:
    return datetime.now(timezone.utc).date()


def load(project: Path) -> Dict[str, Any]:
    p = project / QUARANTINE_FILE
    if not p.exists():
        return {"schema": 1, "items": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": 1, "items": [], "_error": "quarantine.json 不可解析"}
    if not isinstance(d.get("items"), list):
        d["items"] = []
    return d


def save(project: Path, doc: Dict[str, Any]) -> str:
    p = project / QUARANTINE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return str(p)


def _parse_day(s: str) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def check(project: Path, total: Optional[int] = None) -> Dict[str, Any]:
    """超期 / 临期 / 隔离率。超期必须点名，不能只给一个计数。"""
    doc = load(project)
    items = [i for i in doc.get("items") or [] if isinstance(i, dict)]
    t = today()
    expired, near, unknown = [], [], []
    for i in items:
        d = _parse_day(i.get("until") or "")
        if d is None:
            unknown.append(i.get("id"))
            continue
        left = (d - t).days
        if left < 0:
            expired.append({"id": i.get("id"), "until": i.get("until"), "daysLate": -left})
        elif left <= NEAR_DAYS:
            near.append({"id": i.get("id"), "until": i.get("until"), "daysLeft": left})
    out: Dict[str, Any] = {"at": utcnow(), "project": str(project), "count": len(items),
                           "expired": expired, "expiringSoon": near, "noUntil": unknown,
                           "verdict": "expired" if expired else ("ok" if items else "empty")}
    if total:
        share = round(len(items) / total, 4)
        out["totalTests"] = total
        out["share"] = share
        out["overShare"] = share > MAX_SHARE
        if out["overShare"]:
            out["action"] = ("隔离区占比 %.1f%% > 5%%：隔离面积过大等于把门禁关掉，"
                             "要么修要么删，不能靠挂起维持绿灯" % (share * 100))
    if unknown:
        out["action"] = (out.get("action") or "") + (
            " 有 %d 条没有可解析的 until——无期限隔离等于删除用例，补上或移除" % len(unknown))
    if expired:
        out["action"] = "超期 %d 条：逐条复查（修好 → 移出；确实要留 → 重新给期限与理由）" % len(expired)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="flaky 隔离区：带到期日的「先别管它」，超期即红灯")
    ap.add_argument("project")
    ap.add_argument("--add", help="要隔离的用例 id（如 pytest 的 classname::name）")
    ap.add_argument("--until", help="到期日 YYYY-MM-DD（与 --days 二选一）")
    ap.add_argument("--days", type=int, help="今天起多少天后到期")
    ap.add_argument("--reason", help="为什么隔离（必填，空理由的隔离无法复查）")
    ap.add_argument("--from", dest="from_file", help="从 采集.py --write 的 JSON 里取 flaky 列表作候选")
    ap.add_argument("--apply", action="store_true", help="真的写盘（默认只读）")
    ap.add_argument("--check", action="store_true", help="检查超期 / 临期 / 隔离率")
    ap.add_argument("--total", type=int, help="用例总数，用于算隔离率（>5% 即提示）")
    ap.add_argument("--list", action="store_true", help="列出当前隔离条目")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2

    if args.check:
        out = check(project, args.total)
        print(json.dumps(out, ensure_ascii=False))
        return 3 if out["verdict"] == "expired" else 0

    doc = load(project)
    items = [i for i in (doc.get("items") or []) if isinstance(i, dict)]

    if args.list:
        print(json.dumps({"count": len(items), "items": items}, ensure_ascii=False))
        return 0

    if args.from_file:
        p = Path(args.from_file)
        if not p.is_absolute():
            p = project / p
        try:
            src = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(json.dumps({"status": "error", "reason": "采集结果不可解析: %s" % exc}, ensure_ascii=False))
            return 2
        flaky = [str(x) for x in (src.get("flaky") or [])]
        have = {str(i.get("id")) for i in items}
        cand = [x for x in flaky if x not in have]
        out = {"candidates": cand, "alreadyQuarantined": [x for x in flaky if x in have],
               "source": str(p), "applied": False}
        if args.apply:
            if not cand:
                out["note"] = "没有新候选，未写盘"
            elif not (args.days or args.until):
                print(json.dumps({"status": "error",
                                  "reason": "隔离必须带到期日：给 --days 或 --until（无期限隔离等于删除用例）"},
                                 ensure_ascii=False))
                return 2
            else:
                until = (date.fromisoformat(args.until) if args.until
                         else today() + timedelta(days=max(1, int(args.days or 0))))
                reason = args.reason or "由采集结果自动登记，待定根因"
                for cid in cand:
                    items.append({"id": cid, "until": until.isoformat(), "reason": reason,
                                  "addedAt": utcnow(), "source": p.name})
                doc["items"] = items
                out["written"] = save(project, doc)
                out["applied"] = True
                out["count"] = len(items)
        else:
            out["note"] = "dry-run：加 --apply 才写盘（隔离会降低门禁强度，不由工具自己决定）"
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.add:
        if not args.reason:
            print(json.dumps({"status": "error", "reason": "缺少 --reason：空理由的隔离无法复查"},
                             ensure_ascii=False))
            return 2
        if not (args.days or args.until):
            print(json.dumps({"status": "error",
                              "reason": "缺少到期日：给 --days 或 --until（无期限隔离等于删除用例）"},
                             ensure_ascii=False))
            return 2
        until = (date.fromisoformat(args.until) if args.until
                 else today() + timedelta(days=max(1, int(args.days or 0))))
        row = {"id": args.add, "until": until.isoformat(), "reason": args.reason,
               "addedAt": utcnow()}
        items = [i for i in items if str(i.get("id")) != args.add] + [row]
        if args.apply:
            doc["items"] = items
            print(json.dumps({"added": row, "count": len(items), "written": save(project, doc)},
                             ensure_ascii=False))
        else:
            print(json.dumps({"added": row, "count": len(items),
                              "note": "dry-run：加 --apply 才写盘"}, ensure_ascii=False))
        return 0

    print(json.dumps({"status": "error",
                      "reason": "需要 --add / --from / --check / --list 之一"}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    sys.exit(main())
