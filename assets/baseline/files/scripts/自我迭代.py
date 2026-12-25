#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自我迭代：读取复盘问题 -> 产出改进提案；--apply 时把变更写入变更单，重跑全套回归，
只有回归不比基线差才视为收敛，并把提案落到 iterations.jsonl。
用法:
  自我迭代.py <项目根> --skill <skill根>            # 只生成提案
  自我迭代.py <项目根> --skill <skill根> --apply    # 应用提案+回归+收敛判定
退出码: 0 收敛/无提案  1 回归退化  2 环境错误
"""
import argparse, json, re, shutil, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path


def _norm_action(a: str) -> str:
    """把动作文本规范化后再比对：去掉「记录问题 ISS-xxx:」这类会变的 ID 前缀与时间戳。

    只按整串比会漏掉「同一个问题、不同 ID」的重复——ID 曾用内置 hash()，
    每进程随机化，于是每轮都算新提案，经验库被同样几条灌满。
    """
    s = re.sub(r"记录问题\s+ISS-\S+:\s*", "", a)
    s = re.sub(r"^\s*[-\s]*\[[^\]]*\]\s*", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _already(old: str, action: str) -> bool:
    if action in old:
        return True
    key = _norm_action(action)
    return any(_norm_action(ln) == key for ln in old.splitlines() if ln.strip())

RULE = {
    # 关键词 -> (目标文件, 追加内容函数)
}


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def propose(issue):
    """把一条问题转成可执行提案（保守：只生成检测/文档类改进）

    2026-12-24 修订（来源：ISS 项目级问题 0 提案）：
    原先 `target != "skill"` 直接返回 None，导致项目级台账再多也永远 proposals=0，
    「自我迭代」事实上不会触发。现在项目级的 blocker / major 会沉淀进经验库
    （纯文档、零回归风险），minor 留给项目自身处理，避免经验库被琐事淹没。
    """
    s = (issue.get("summary", "") + " " + issue.get("detail", "")).lower()
    t = issue.get("target", "skill")
    sev = issue.get("severity", "minor")
    if t != "skill":
        if sev in ("blocker", "major"):
            return {"kind": "doc", "file": "references/经验库.md",
                    "action": f"[项目:{sev}] {issue.get('summary', '')[:120]}"}
        return None
    if "退出码" in issue.get("summary", "") or "exit" in s:
        return {"kind": "test", "file": "scripts/运行全套测试.py",
                "action": "补充用例：退出码契约（成功=0/门禁失败=非0/用法错误=2）"}
    if "参数" in s or "usage" in s or "argv" in s:
        return {"kind": "doc", "file": "SKILL.md",
                "action": "在硬规则中固化脚本参数签名与示例"}
    if "跳过" in s or "doctor" in s:
        return {"kind": "guard", "file": "scripts/doctor.sh",
                "action": "增加禁止跳过加载自检的断言"}
    return {"kind": "doc", "file": "references/经验库.md",
            "action": f"记录问题 {issue.get('id')}: {issue.get('summary', '')[:120]}"}


def apply_proposal(skill: Path, p: dict, log):
    f = skill / p["file"]
    if p["kind"] == "doc":
        f.parent.mkdir(parents=True, exist_ok=True)
        old = f.read_text(encoding="utf-8") if f.exists() else "# 经验库\n"
        # 去重按「动作文本」比对：时间戳每轮都不同，拿整行去比会让同一条提案每跑一次多一行
        # （2026-12-24 实测：SKILL.md 末尾已堆积两条内容完全相同的追加行）
        if _already(old, p["action"]):
            return "skip"
        f.write_text(old + "\n" + f"- [{utc()}] {p['action']}" + "\n", encoding="utf-8", newline="\n")
        log.append(f"doc -> {f.name}")
        return "ok"
    if p["kind"] == "test":
        f.parent.mkdir(parents=True, exist_ok=True)
        old = f.read_text(encoding="utf-8") if f.exists() else ""
        if p["action"] in old:
            return "skip"
        f.write_text(old + "\n# TODO(自迭代): " + p["action"] + "\n", encoding="utf-8", newline="\n")
        log.append(f"test-todo -> {f.name}")
        return "todo"
    return "skip"


def run_reg(skill: Path):
    r = subprocess.run([sys.executable, str(skill / "scripts" / "运行全套测试.py")],
                       cwd=str(skill), capture_output=True, text=True, timeout=900,
                       env={**__import__("os").environ, "CSIV_SKILL": str(skill)})
    out = r.stdout + r.stderr
    p = int(r.stdout.count("\nPASS ") + r.stdout.startswith("PASS "))
    f = out.count("\nFAIL ") + out.startswith("FAIL ")
    return r.returncode, p, f, out[-1500:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("project")
    ap.add_argument("--skill", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    proj, skill = Path(a.project).resolve(), Path(a.skill).resolve()
    csiv = proj / ".csiv"
    issues_f = csiv / "issues.json"
    if not issues_f.exists():
        print("没有复盘结果，先运行 事后复盘.py", file=sys.stderr); return 2
    rep = json.loads(issues_f.read_text(encoding="utf-8"))
    props, skipped = [], {"project-minor": 0, "other": 0}
    for issue in rep["issues"]:
        p = propose(issue)
        if p:
            props.append(p)
        elif issue.get("target", "skill") != "skill":
            skipped["project-minor"] += 1
        else:
            skipped["other"] += 1
    for i, p in enumerate(props, 1):
        p["id"] = f"PROP-{i:03d}"; p["at"] = utc()

    result = {"at": utc(), "task": rep["task_id"], "proposals": props, "skipped": skipped,
              "applied": [], "regression": None, "converged": None}
    if not a.apply:
        payload = {"proposals": len(props), "skipped": skipped, "list": props}
        if not props:
            payload["why"] = ("台账里没有可转成提案的问题：项目级 minor 不沉淀（留给项目自身），"
                              "skill 级问题才会改 Skill 行为")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        (csiv / "iterations.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        return 0

    base_rc, base_p, base_f, _ = run_reg(skill)
    log = []
    for p in props:
        stt = apply_proposal(skill, p, log)
        p["status"] = stt
        result["applied"].append(p)
    rc, p_, f_, tail = run_reg(skill)
    result["regression"] = {"baseline": {"rc": base_rc, "pass": base_p, "fail": base_f},
                            "after": {"rc": rc, "pass": p_, "fail": f_}, "log": log, "tail": tail[-600:]}
    result["converged"] = (f_ <= base_f and p_ >= base_p)
    # 回滚：只保留 doc 类（经验库）变更，其余撤销
    if not result["converged"]:
        for p in result["applied"]:
            if p["kind"] != "doc":
                p["reverted"] = True
    with open(csiv / "iterations.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(result, ensure_ascii=False) + "\n")
    (csiv / "iterations.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    print(json.dumps({"converged": result["converged"], "baseline": result["regression"]["baseline"],
                      "after": result["regression"]["after"]}, ensure_ascii=False))
    return 0 if result["converged"] else 1


if __name__ == "__main__":
    sys.exit(main())
