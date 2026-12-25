#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关闭问题：把 .csiv/issues.jsonl 里已修复的条目置为 closed 并写处置。

为什么需要它：`记录问题.py` 只追加、从不写 `status`，也没有任何关闭入口，
于是 `事后复盘.py` 的 `closed` 恒为 0、`blocking` 恒为真 —— 台账是累积的，
几十条早已修完的历史问题会让「阻断自我迭代」永远亮红灯，门禁从此只剩噪声。

用法:
  关闭问题.py <项目根> <ID> [<ID> ...] --resolution "处置说明" [--dry-run]
  关闭问题.py <项目根> --match 关键词 [--match 关键词] --resolution "..." [--dry-run]
退出码: 0=至少关闭一条  2=参数错误或无匹配  3=匹配到但全部已是 closed（幂等，无改动）

ID 算法与 `事后复盘.py` 完全一致（直接复用其 norm()），因此报告里看到的 ID
可以原样粘过来关闭；同一内容被重复追加的多行会一起关闭。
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
            "note": "只读：本报告不写任何文件；关闭动作目前作用于 issues.jsonl，度量统计读 issues.json",
            "nextStep": "可关的那批：关闭问题.py <项目根> <ID...> --resolution \"...\"；"
                        "待补沉淀的补一句用例/规则/门禁；待判的逐条判断是否已修"}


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
    a = ap.parse_args()
    if a.triage:
        proj = Path(a.project).resolve()
        t = triage(proj)
        print(json.dumps(t, ensure_ascii=False, indent=2))
        return 0 if t.get("status") == "ok" else 2
    if not a.ids and not a.match:
        print("用法: 关闭问题.py <项目根> <ID...> | --match 关键词 [--resolution 说明]", file=sys.stderr)
        return 2
    proj = Path(a.project).resolve()
    jl = proj / ".csiv" / "issues.jsonl"
    if not jl.exists():
        print("RETRO ERROR 台账不存在: " + str(jl), file=sys.stderr)
        return 2

    retro = _load_retro()
    wanted = set(a.ids)
    lines = jl.read_text(encoding="utf-8").splitlines()
    out, hits, already = [], [], 0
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
        hit = iid in wanted or any(k and k in (obj.get("summary", "") + obj.get("detail", "")) for k in a.match)
        if not hit:
            out.append(line)
            continue
        if str(obj.get("status", "")).lower() == "closed":
            already += 1
            hits.append(iid)
            out.append(line)
            continue
        obj["status"] = "closed"
        obj["resolution"] = a.resolution or obj.get("resolution") or "（已修复，未写处置）"
        obj["closed_at"] = utc()
        hits.append(iid)
        out.append(json.dumps(obj, ensure_ascii=False))
    hits = sorted(set(hits))
    if not hits:
        print("RETRO ERROR 没有匹配到任何问题（ID 或关键词）", file=sys.stderr)
        return 2
    freshly = 0
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if retro.norm(o, "issues.jsonl")["id"] in hits and str(o.get("status", "")).lower() != "closed":
            freshly += 1
    print(json.dumps({"matched": hits, "closed_now": freshly, "already_closed": already,
                      "assetSink": asseted(a.resolution), "strict": a.strict,
                      "dry_run": a.dry_run}, ensure_ascii=False))
    if freshly and not asseted(a.resolution):
        msg = ("WARN 处置说明未落到用例/规则/门禁/阈值（定律 7）：只修代码 = 白修，"
               "下次同类缺陷会换个样子回来。")
        if a.strict:
            print("CLOSE REFUSED " + msg + " 补 --resolution 里的沉淀项后再关，或去掉 --strict 显式接受。",
                  file=sys.stderr)
            return 3
        print(msg, file=sys.stderr)
    if a.dry_run:
        return 0
    # newline="\n"：Windows 上 write_text 默认按 os.linesep 翻译，会把整本台账从 LF 改成 CRLF，
    # 于是「关一条问题」的 diff 变成「全文件重写」（S112 实测 158 行全部变更）。
    jl.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    # 双台账同步：度量.py 的 e/τ/d 读的是 issues.json，只改 jsonl 会让「关闭」
    # 对 H 毫无影响——τ 永远算不出来，闭环增值率也永远是 0。这不是两个工具的问题，
    # 是同一个事实被记在两个地方。关的时候两边一起关。
    jp, jrows = _ledger_json(proj)
    synced = []
    if jrows:
        targets = set(hits) | set(wanted)
        for r in jrows:
            if str(r.get("id")) in targets and str(r.get("status", "")).lower() != "closed":
                r["status"] = "closed"
                r["resolution"] = a.resolution or r.get("resolution") or "（已修复，未写处置）"
                r["closed_at"] = utc()
                synced.append(str(r.get("id")))
        if synced:
            doc = json.loads(jp.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                doc["issues"] = jrows
            else:
                doc = jrows
            jp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8", newline="\n")
    print(json.dumps({"syncedToJson": synced}, ensure_ascii=False))
    return 0 if freshly else 3


if __name__ == "__main__":
    sys.exit(main())
