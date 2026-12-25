#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""事后复盘：汇总一次调用中记录的问题 -> issues.json + 复盘报告.md
用法: 事后复盘.py <项目根> [--skill <skill根>] [--task-id ID] [--level S|M|L|C]
问题来源(合并去重):
  1) .csiv/issues.jsonl  调用过程中用 记录问题.py 追加的条目
  2) .csiv/notes/ 下 *.json 里 issues 字段
  3) 证据目录里退出码非 0 的命令记录
退出码: 0=无问题  1=有问题(已记录)  2=参数/环境错误
"""
import argparse, hashlib, json, os, re, sys, glob
from datetime import datetime, timezone
from pathlib import Path

SEV = {"blocker": 3, "major": 2, "minor": 1, "nit": 0}
EMPTY = {"blocker": 0, "major": 0, "minor": 0, "nit": 0}


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(it, src):
    sev = str(it.get("severity", "minor")).lower()
    if sev not in SEV:
        sev = "minor"
    # 问题 ID 必须跨进程稳定：原先用内置 hash()，而 str 哈希受 PYTHONHASHSEED 随机化影响，
    # 同一个问题每次运行都换一个 ID —— 下游「记录问题 <ID>: <摘要>」因此每轮都被当成新提案，
    # references/经验库.md 反复追加同样几行（2026-12-24 实测一轮 +6 行且全为重复）。
    # 改用 sha1 对规范化内容取摘要，同一问题恒定同一个 ID。
    _canon = json.dumps(
        {"severity": sev, "stage": it.get("stage"), "summary": it.get("summary"),
         "detail": it.get("detail")}, ensure_ascii=False, sort_keys=True, default=str)
    _fp = hashlib.sha1(_canon.encode("utf-8")).hexdigest()[:8]
    return {
        "id": str(it.get("id") or "ISS-" + re.sub(r"\W+", "", src)[:12] + "-" + _fp),
        "severity": sev,
        "stage": str(it.get("stage", "unknown")),
        "summary": str(it.get("summary", ""))[:300],
        "detail": str(it.get("detail", ""))[:2000],
        "source": src,
        "target": str(it.get("target", "skill")),  # skill / project / evidence
        "fix_hint": str(it.get("fix_hint", "")),
        # 关闭状态必须带出来：台账是累积的，已关闭的问题不能每轮重新算成「未关」，
        # 否则问题数只增不减、blocking 恒为真，复盘门就失去信号（2026-12-24 实测：
        # 20 条里 19 条已 closed，复盘仍报 counts 22 / blocking=true）。
        "status": str(it.get("status", "open")).lower() or "open",
        "resolution": str(it.get("resolution", "")),
        "at": str(it.get("at") or utc()),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("project")
    ap.add_argument("--skill")
    ap.add_argument("--task-id")
    ap.add_argument("--level")
    a = ap.parse_args()
    proj = Path(a.project).resolve()
    csiv = proj / ".csiv"
    if not proj.exists():
        print("RETRO ERROR 项目不存在", file=sys.stderr); return 2

    issues = []
    # 1) jsonl
    jl = csiv / "issues.jsonl"
    if jl.exists():
        for line in jl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                issues.append(norm(json.loads(line), "issues.jsonl"))
            except Exception:
                issues.append(norm({"summary": line[:200]}, "issues.jsonl"))
    # 2) notes
    for f in glob.glob(str(csiv / "notes" / "*.json")):
        try:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
        except Exception:
            continue
        for it in d.get("issues", []) or []:
            issues.append(norm(it, Path(f).name))
    # 3) 证据目录里非零退出码
    ev = proj / "evid"
    if ev.exists():
        for meta in ev.rglob("*.meta"):
            try:
                d = json.loads(meta.read_text(encoding="utf-8"))
            except Exception:
                continue
            rc = d.get("exit_code", d.get("rc", 0))
            stage = str(d.get("stage", meta.parent.name))
            expected = bool(d.get("expected_nonzero") or d.get("expect") == "fail")
            if rc not in (0, None) and not expected:
                issues.append(norm({"severity": "major", "stage": stage,
                                    "summary": f"证据命令退出码 {rc}: {d.get('cmd', meta.stem)}",
                                    "detail": str(d.get("cmd")) + "\n" + str(d.get("tail", ""))[-800:],
                                    "target": "project"}, "evidence:" + meta.name))

    # 去重 (severity+stage+summary)
    seen, uniq = set(), []
    for it in issues:
        k = (it["severity"], it["stage"], it["summary"])
        if k in seen:
            continue
        seen.add(k); uniq.append(it)
    uniq.sort(key=lambda x: -SEV[x["severity"]])
    # 只把 status=open 的算进 counts / blocking；closed 单列，供人核对「修完了没有」
    open_items = [it for it in uniq if it.get("status", "open") != "closed"]
    closed_items = [it for it in uniq if it.get("status", "open") == "closed"]
    counts = dict(EMPTY)
    for it in open_items:
        counts[it["severity"]] = counts.get(it["severity"], 0) + 1
    closed_counts = dict(EMPTY)
    for it in closed_items:
        closed_counts[it["severity"]] = closed_counts.get(it["severity"], 0) + 1

    csiv.mkdir(parents=True, exist_ok=True)
    rep = {
        "task_id": a.task_id or (a.skill and Path(a.skill).name) or proj.name,
        "level": a.level, "project": str(proj),
        "finished_at": utc(), "counts": counts, "total": len(open_items),
        "closed": len(closed_items), "closed_counts": closed_counts,
        "total_all": len(uniq),
        "blocking": counts["blocker"] > 0 or counts["major"] > 0,
        "issues": uniq,
    }
    (csiv / "issues.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    lines = ["# 事后复盘报告 · " + rep["task_id"], "",
             f"- 时间: {rep['finished_at']}  档位: {a.level or '-'}  未关问题: {len(open_items)}（已关闭 {len(closed_items)}，台账共 {len(uniq)}）",
             f"- 严重度: 阻塞 {counts['blocker']} / 重大 {counts['major']} / 次要 {counts['minor']} / 建议 {counts['nit']}",
             f"- 是否阻断自我迭代: {'是（存在未关闭的阻塞/重大问题）' if rep['blocking'] else '否'}", "",
             "| # | 严重度 | 阶段 | 归属 | 摘要 |", "|---|--------|------|------|------|"]
    for i, it in enumerate(open_items, 1):
        lines.append(f"| {i} | {it['severity']} | {it['stage']} | {it['target']} | {it['summary'].replace('|', '/')} |")
    lines += ["", "## 明细", ""]
    for it in open_items:
        lines += [f"### {it['id']} [{it['severity']}] {it['stage']}", "",
                  it["summary"], "", "```", it["detail"][:1500], "```",
                  f"- 来源: {it['source']}  建议: {it['fix_hint'] or '（无）'}", ""]
    if closed_items:
        lines += ["## 已关闭（不计入上面统计，列出来供核对）", "",
                  "| # | 严重度 | 阶段 | 摘要 | 处置 |", "|---|--------|------|------|------|"]
        for i, it in enumerate(closed_items, 1):
            res = (it.get("resolution") or "（未写处置）").replace("|", "/")
            lines.append(f"| {i} | {it['severity']} | {it['stage']} | {it['summary'].replace('|', '/')} | {res[:120]} |")
        lines += ["", "### 已关闭明细", ""]
        for it in closed_items:
            lines += [f"#### {it['id']} [{it['severity']}] {it['stage']}（closed）", "",
                      it["summary"], "",
                      f"- 处置: {it.get('resolution') or '（未写处置）'}", ""]
    # 存档用**内容指纹**定名，而不是「任务号 + 报错」。
    # 上一版按任务号写、内容不同就退 2，想拦的是「残本」，代价却是正常工作流被拦死：
    # task_id 缺省取项目名，同一项目第二次复盘（新问题进来、旧问题关闭）必然内容不同，
    # 于是「复盘-有阻塞」这条最基本的流程直接退 2（EXIT-001 / CLS-001 抓到的就是它）。
    # 内容指纹同时满足两个要求：同一次复盘重复跑不落第二份（同名同内容），
    # 不同内容必落新文件且永不覆盖，也不必猜 -1/-2 序号。
    body = "\n".join(lines)
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in rep["task_id"])
    sig = hashlib.sha1(body.encode("utf-8")).hexdigest()[:8]
    arch = csiv / f"复盘报告-{safe}-{sig}.md"
    if not arch.exists():
        arch.write_text(body, encoding="utf-8", newline="\n")

    rp = csiv / "复盘报告.md"
    # 滚动里的旧内容（同一项目的上一轮，或别的任务）先按它自己的指纹补存一份，
    # 再覆盖滚动报告——覆盖不是删除，旧内容永远有一份按指纹命名的原文。
    if rp.exists() and rp.read_text(encoding="utf-8").strip():
        old = rp.read_text(encoding="utf-8")
        if old.rstrip() != body.rstrip():
            old_tid = ""
            for ln in old.splitlines()[:1]:
                if ln.startswith("# 事后复盘报告 · "):
                    old_tid = ln.split("· ", 1)[1].strip()
            safe_old = "".join(ch if (ch.isalnum() or ch in "-_") else "_"
                               for ch in (old_tid or rep["task_id"]))
            osig = hashlib.sha1(old.encode("utf-8")).hexdigest()[:8]
            old_arch = csiv / f"复盘报告-{safe_old}-{osig}.md"
            if not old_arch.exists():
                old_arch.write_text(old, encoding="utf-8", newline="\n")
    rp.write_text(body, encoding="utf-8", newline="\n")

    # 更新状态文件
    st = csiv / "state.json"
    if st.exists():
        try:
            d = json.loads(st.read_text(encoding="utf-8"))
            d["retrospective"] = {"status": "done" if not rep["blocking"] else "blocked",
                                  "issues_path": ".csiv/issues.json", "counts": counts}
            st.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        except Exception:
            pass
    print(json.dumps({"issues": len(open_items), "counts": counts, "closed": len(closed_items),
                      "closed_counts": closed_counts, "total_all": len(uniq),
                      "blocking": rep["blocking"], "report": str(csiv / "复盘报告.md")}, ensure_ascii=False))
    # 退出码只由「未关的 blocker/major」决定：台账是累积的，历史问题不该让每轮复盘都红。
    return 1 if rep["blocking"] else 0


if __name__ == "__main__":
    sys.exit(main())
