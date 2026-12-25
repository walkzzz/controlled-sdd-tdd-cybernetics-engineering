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


def main():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("project")
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--match", action="append", default=[])
    ap.add_argument("--resolution", required=False, default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="处置说明未沉淀为用例/规则时拒绝关闭（定律 7）")
    a = ap.parse_args()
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
    return 0 if freshly else 3


if __name__ == "__main__":
    sys.exit(main())
