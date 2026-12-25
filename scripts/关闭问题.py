#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关闭问题：把 .csiv/issues.jsonl 里已修复的条目置为 closed 并写处置。

为什么需要它：`记录问题.py` 只追加、从不写 `status`，也没有任何关闭入口，
于是 `事后复盘.py` 的 `closed` 恒为 0、`blocking` 恒为真 —— 台账是累积的，
几十条早已修完的历史问题会让「阻断自我迭代」永远亮红灯，门禁从此只剩噪声。

三种用法：
  1) 精确关闭    关闭问题.py <项目根> <ID> [<ID>...] --resolution "处置说明" [--dry-run] [--strict]
  2) 关键词关闭  关闭问题.py <项目根> --match 关键词 [--match ...] --resolution "..." [--dry-run]
  3) 批量自动关  关闭问题.py <项目根> --auto [--apply]
     只关 `--triage` 里「可关」那一档：**已有处置说明 且 说明了沉淀物**（用例/回归/规则/门禁/阈值）。
     默认干跑；`--apply` 才写盘，写前先落 `.csiv/issues.jsonl.bak`。
     这条护栏不是保守，是定律 7 的硬要求：没有沉淀的关闭只是把灯关掉，能力没长。
     所以 `--auto` 永远不会关掉一条「连为什么关都没写」的条目——那种只能人来判。

退出码: 0=有改动（或干跑列出计划）  2=参数错误/无匹配/台账缺失  3=匹配到但全部已关闭（幂等）
"""
import argparse
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def _load_retro():
    p = Path(__file__).with_name("事后复盘.py")
    spec = importlib.util.spec_from_file_location("csiv_retro", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def asseted(resolution: str) -> bool:
    """定律 7 闭环增值：处置说明必须落到用例/规则/门禁/阈值，否则这次修复不产生能力。

    只修代码、不沉淀，下一次同样的缺陷还会以另一种形式回来——这就是「白修」。
    默认只提醒（不挡历史台账），`--strict` 时拒绝关闭。
    """
    import re
    return bool(re.search(r"用例|回归|规则|门禁|阈值|检查器", resolution or ""))


def _ledger_json(proj):
    """读另一个台账 .csiv/issues.json —— 它是 度量.py 统计 e/τ/d 的来源。

    两个台账并存是现实（`记录问题.py` 往 jsonl 追加，项目侧另有 json），
    所以关闭动作之前必须先看清：要关的 id 到底在哪个文件里，两边是否已经漂移。
    """
    p = proj / ".csiv" / "issues.json"
    if not p.exists():
        return p, None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return p, None
    if isinstance(doc, dict):
        return p, [i for i in (doc.get("issues") or []) if isinstance(i, dict)]
    return p, [i for i in doc if isinstance(i, dict)] if isinstance(doc, list) else None


def triage(proj):
    """只读三档：可关（处置已含沉淀）/ 待补沉淀 / 待判（连处置都没写）。

    不做的事：不写盘、不猜哪条已修、不把「open 很久了」当已修证据。
    """
    jp, rows = _ledger_json(proj)
    jl = proj / ".csiv" / "issues.jsonl"
    jsonl_ids = []
    if jl.exists():
        retro = _load_retro()
        for line in jl.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                jsonl_ids.append(retro.norm(json.loads(s), "issues.jsonl")["id"])
            except Exception:
                continue
    if rows is None:
        return {"status": "no-ledger", "jsonPath": str(jp), "jsonlCount": len(set(jsonl_ids)),
                "note": "没有可解析的 .csiv/issues.json（度量侧的台账）；jsonl 存在也不足以判"}

    open_rows = [r for r in rows if str(r.get("status")).lower() != "closed"]
    closable, needs_asset, undecided = [], [], []
    for r in open_rows:
        res = str(r.get("resolution") or "").strip()
        item = {"id": r.get("id"), "severity": r.get("severity"),
                "summary": str(r.get("summary") or "")[:60]}
        if res and asseted(res):
            closable.append(dict(item, resolution=res[:80]))
        elif res:
            needs_asset.append(dict(item, resolution=res[:80]))
        else:
            undecided.append(item)
    jset = set(jsonl_ids)
    rset = {str(r.get("id")) for r in rows}
    return {"status": "ok", "jsonPath": str(jp), "jsonCount": len(rows),
            "jsonlCount": len(jset), "open": len(open_rows),
            "closable": closable, "needsAsset": needs_asset, "undecided": undecided,
            "onlyInJson": sorted(rset - jset), "onlyInJsonl": sorted(jset - rset),
            "note": "只读：本报告不写任何文件；关闭动作同时作用于 issues.jsonl 与 issues.json",
            "nextStep": "可关的那批：关闭问题.py <项目根> --auto --apply；"
                        "待补沉淀的补一句用例/规则/门禁；待判的逐条判断是否已修"}


def _full_resolutions(proj):
    """回读台账里的**完整**处置说明——`--auto` 写盘不能用 triage 的 80 字预览。

    2026-12-25 实测缺陷：triage() 为了报告好看把 resolution 截到 res[:80]，
    `--auto` 直接把它当写入值，于是关闭时落盘的处置说明**被截断**——
    审计时看不到证据，同类缺陷下次回来也查不到当初是怎么判的。
    预览只用于展示，写盘必须回读原文。
    """
    jp, rows = _ledger_json(proj)
    out = {}
    for r in rows or []:
        rid = str(r.get("id"))
        if not rid or rid == "None":
            continue
        res = str(r.get("resolution") or "").strip()
        if res:
            out[rid] = res
    return out


def _close(proj, pairs, dry_run, strict, tag=""):
    """把 {id: resolution} 落到两本台账。返回 (payload, exit_code)。"""
    jl = proj / ".csiv" / "issues.jsonl"
    if not jl.exists():
        return {"status": "error", "reason": "台账不存在: %s" % jl}, 2
    retro = _load_retro()
    wanted = set(pairs)
    lines = jl.read_text(encoding="utf-8").splitlines()
    out, hits, already, freshly = [], set(), 0, 0
    for line in lines:
        s = line.strip()
        if not s:
            out.append(line)
            continue
        try:
            obj = json.loads(s)
        except Exception:
            out.append(line)
            continue
        iid = retro.norm(obj, "issues.jsonl")["id"]
        # 两套 ID 并存：norm id 是内容哈希（记录问题.py 产的行没有 id 字段），
        # 项目侧手写的台账则自带 id。只认一种就会「triage 说有 3 条可关、--auto 一条也关不掉」。
        key = iid if iid in wanted else (str(obj.get("id")) if str(obj.get("id")) in wanted else None)
        if key is None:
            out.append(line)
            continue
        hits.add(key)
        if str(obj.get("status", "")).lower() == "closed":
            already += 1
            out.append(line)
            continue
        obj["status"] = "closed"
        obj["resolution"] = pairs[key] or obj.get("resolution") or "（已修复，未写处置）"
        obj["closed_at"] = utc()
        freshly += 1
        out.append(json.dumps(obj, ensure_ascii=False))
    if not hits:
        return {"status": "no-match", "reason": "没有匹配到任何问题（ID 或关键词）",
                "matched": [], "tag": tag}, 2
    payload = {"matched": sorted(hits), "closed_now": freshly, "already_closed": already,
               "dry_run": dry_run, "tag": tag}
    if freshly and strict:
        weak = [i for i in hits if not asseted(pairs.get(i, ""))]
        if weak:
            return dict(payload, status="refused", weakResolution=weak,
                        reason="--strict：处置说明未落到用例/规则/门禁/阈值（定律 7），拒绝关闭"), 3
    if freshly and not all(asseted(pairs.get(i, "")) for i in hits):
        payload["warn"] = ("部分处置说明未落到用例/规则/门禁/阈值（定律 7）：只修代码 = 白修，"
                           "下次同类缺陷会换个样子回来")
    if dry_run:
        return dict(payload, status="dry-run"), 0
    if not freshly:
        return dict(payload, status="no-change"), 3
    # 写前备份：一次批量关闭后要能退回。
    bak = jl.with_suffix(".jsonl.bak")
    bak.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    # newline="\n"：Windows 上 write_text 默认按 os.linesep 翻译，会把整本台账从 LF 改成 CRLF，
    # 于是「关一条问题」的 diff 变成「全文件重写」（S112 实测 158 行全部变更）。
    jl.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    # 双台账同步：度量.py 的 e/τ/d 读的是 issues.json，只改 jsonl 会让「关闭」
    # 对 H 毫无影响——τ 永远算不出来，闭环增值率也永远是 0。这不是两个工具的问题，
    # 是同一个事实被记在两个地方。关的时候两边一起关。
    jp, jrows = _ledger_json(proj)
    synced = []
    if jrows:
        for r in jrows:
            rid = str(r.get("id"))
            if rid in hits and str(r.get("status", "")).lower() != "closed":
                r["status"] = "closed"
                r["resolution"] = pairs.get(rid) or r.get("resolution") or "（已修复，未写处置）"
                r["closed_at"] = utc()
                synced.append(rid)
        if synced:
            doc = json.loads(jp.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                doc["issues"] = jrows
            else:
                doc = jrows
            jp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8", newline="\n")
    return dict(payload, status="closed", syncedToJson=synced, backup=str(bak)), 0


def main():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("project")
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--match", action="append", default=[])
    ap.add_argument("--resolution", required=False, default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="处置说明未沉淀为用例/规则时拒绝关闭（定律 7）")
    ap.add_argument("--triage", action="store_true",
                    help="只读：把未关闭项分成「可关 / 待补沉淀 / 待判」三档，不写盘")
    ap.add_argument("--auto", action="store_true",
                    help="批量关闭 triage 的「可关」那批（默认干跑，--apply 才写盘）")
    ap.add_argument("--apply", action="store_true", help="配合 --auto 真正写盘（写前备份）")
    a = ap.parse_args()
    proj = Path(a.project).resolve()

    if a.triage:
        t = triage(proj)
        print(json.dumps(t, ensure_ascii=False, indent=2))
        return 0 if t.get("status") == "ok" else 2

    if a.auto:
        t = triage(proj)
        if t.get("status") != "ok":
            print(json.dumps(t, ensure_ascii=False))
            return 2
        full = _full_resolutions(proj)
        pairs = {str(c["id"]): (full.get(str(c["id"])) or str(c.get("resolution") or ""))
                 for c in t["closable"]}
        if not pairs:
            print(json.dumps({"status": "nothing-closable", "open": t.get("open"),
                              "needsAsset": len(t.get("needsAsset") or []),
                              "undecided": len(t.get("undecided") or []),
                              "note": "没有「处置已含沉淀」的条目：--auto 不会替你判断哪条已修；"
                                      "先补 resolution（含用例/规则/门禁）再跑"},
                             ensure_ascii=False))
            return 3
        out, code = _close(proj, pairs, not a.apply, False, tag="auto")
        out["skipped"] = {"needsAsset": [c["id"] for c in t.get("needsAsset") or []],
                          "undecided": [c["id"] for c in t.get("undecided") or []]}
        print(json.dumps(out, ensure_ascii=False))
        return code

    if not a.ids and not a.match:
        print("用法: 关闭问题.py <项目根> <ID...> | --match 关键词 | --auto "
              "[--resolution 说明] [--dry-run] [--strict]", file=sys.stderr)
        return 2
    jl = proj / ".csiv" / "issues.jsonl"
    if not jl.exists():
        print("RETRO ERROR 台账不存在: " + str(jl), file=sys.stderr)
        return 2
    retro = _load_retro()
    wanted = {}
    for line in jl.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        iid = retro.norm(obj, "issues.jsonl")["id"]
        body = (obj.get("summary", "") + obj.get("detail", ""))
        if iid in a.ids or any(k and k in body for k in a.match):
            wanted[iid] = a.resolution
    if not wanted:
        print("RETRO ERROR 没有匹配到任何问题（ID 或关键词）", file=sys.stderr)
        return 2
    out, code = _close(proj, wanted, a.dry_run, a.strict, tag="manual")
    print(json.dumps(out, ensure_ascii=False))
    if out.get("warn"):
        print("WARN " + out["warn"], file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
