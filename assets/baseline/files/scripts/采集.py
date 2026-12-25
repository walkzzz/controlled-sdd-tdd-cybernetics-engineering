#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""flaky 率采集器：用「同一提交重跑」把定律 5 的噪声实测出来。

理论口径（§6.1 / 定律 5）：f = 不稳定用例数 ÷ 用例总数。它的定义里就含「同一条用例
跑多次结果不一致」，所以 f 不可能从单次运行里读出来——这是它一直只能人工填的原因。

本脚本给两条路：
  1) `--junit "runs/run*.xml"`：解析现成的多份 junit/cobertura 风格 XML（CI 天然会产出多份），
     逐用例比对多次结果，得到**用例级** f（真值）。
  2) `--cmd "<命令>" --repeat N`：只有退出码可用时，给**命令级**不一致率 `fCmd`。
     命令级不一致 ≠ 用例级 Flaky：可能是构建超时、依赖抖动、甚至磁盘满。所以这条路上
     绝不写 `f`（写 null），并且必须把理由一起写进输出——把下界当 f 填进 S(t) 是造假。

区分「一直红」与「忽红忽绿」是这个脚本最要紧的一件事：
  - 一直失败（flip 次数 0，全 fail）→ 是坏用例，不是 flaky，不进 f 的分子；
  - 忽红忽绿 → flaky，进分子；
  - 一直通过 → 正常。
把「一直红」算进 f 会让噪声指标虚高，进而让人去隔离真正需要修的用例。

用法：
  python scripts/采集.py <项目根> --junit ".csiv/runs/run*.xml" [--write]
  python scripts/采集.py <项目根> --cmd "moon test --target js" --repeat 3 [--write]

退出码：0 = 采到可用的 f（或命令级下界，且 f 不参与阈值判定）；2 = 输入不足以判定（不猜）；
3 = 用例级 f 超阈，**或**命令全部轮次失败（此时 fCmd=0 不代表健康，先确认命令能跑通）。
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util as _ilu


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _load(name: str):
    p = Path(__file__).with_name(name)
    spec = _ilu.spec_from_file_location("csiv_" + name.replace(".", "_"), p)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_junit(path: Path) -> Dict[str, str]:
    """从一份 junit XML 里取出 {用例名: pass|fail|skip}。

    只看 `<testcase>`：失败/错误的判定按 `<failure>` / `<error>` 子节点，跳过按 `<skipped>`。
    用例名用 `classname::name`，两份报告之间靠它对齐——只按 `name` 对齐会把不同类的
    同名用例并成一条，凭空制造或抹掉 flaky。
    """
    out: Dict[str, str] = {}
    try:
        root = ET.parse(str(path)).getroot()
    except (ET.ParseError, OSError):
        return out
    for tc in root.iter("testcase"):
        cls = tc.get("classname") or tc.get("file") or ""
        name = tc.get("name") or ""
        key = "%s::%s" % (cls, name) if cls else name
        if not key:
            continue
        state = "pass"
        for child in tc:
            tag = child.tag.lower()
            if tag in ("failure", "error"):
                state = "fail"
                break
            if tag == "skipped":
                state = "skip"
        out[key] = state
    return out


def classify(runs: List[Dict[str, str]]) -> Dict[str, Any]:
    """把 N 次运行的结果逐用例分类。只把「有效结果里既有 pass 又有 fail」算 flaky。"""
    keys = sorted({k for r in runs for k in r})
    flaky: List[str] = []
    always_fail: List[str] = []
    always_pass = 0
    never_ok: List[str] = []
    for k in keys:
        states = [r[k] for r in runs if k in r and r[k] != "skip"]
        if not states:
            continue
        has_p, has_f = "pass" in states, "fail" in states
        if has_p and has_f:
            flaky.append(k)
        elif has_f:
            always_fail.append(k)
        else:
            always_pass += 1
        if len(states) < len([r for r in runs if k in r]):
            never_ok.append(k)
    counted = len(flaky) + len(always_fail) + always_pass
    return {"total": counted, "flaky": flaky, "alwaysFail": always_fail,
            "alwaysPass": always_pass, "partial": never_ok,
            "f": (round(len(flaky) / counted, 4) if counted else None)}


def quote_exe(cmd: str) -> str:
    """把命令里带空格的第一个可执行路径补上引号。

    实测（2026-12-25）：`--cmd "C:\\...\\Doubao User Data\\...\\python.exe x.py"` 经
    `shell=True` 交给 cmd.exe 时，空格把路径切断了，三次运行全部 exit 1、每次 0.03 秒。
    于是 fCmd 算出 0.0——**一个从未跑起来的命令，被读成「没有噪声」**。这比报错危险得多：
    它是绿的。所以这里按「最长可执行前缀」把路径重新加引号，并把最终命令写进输出备查。
    """
    cmd = cmd.strip()
    if not cmd or cmd[0] in "\"'":
        return cmd
    toks = cmd.split()
    for i in range(len(toks), 0, -1):
        cand = " ".join(toks[:i])
        if Path(cand).exists() or Path(cand + ".exe").exists() or Path(cand + ".cmd").exists():
            rest = " ".join(toks[i:])
            return ('"%s" %s' % (cand, rest)).strip()
    return cmd


def run_cmd(cmd: str, repeat: int, cwd: Path) -> Dict[str, Any]:
    """跑同一命令 N 次，只看退出码。这条路只能给下界，绝不能当用例级 f。"""
    fixed = quote_exe(cmd)
    codes: List[int] = []
    durs: List[float] = []
    for _ in range(max(1, repeat)):
        t0 = time.time()
        r = subprocess.run(fixed, shell=True, cwd=str(cwd), capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        durs.append(round(time.time() - t0, 2))
        codes.append(int(r.returncode))
    ok = sum(1 for c in codes if c == 0)
    minor = max(ok, len(codes) - ok)
    return {"cmd": fixed, "codes": codes, "durations": durs,
            "durationMedian": round(statistics.median(durs), 2) if durs else None,
            "fCmd": round((len(codes) - minor) / len(codes), 4) if codes else None}


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="定律 5：用重跑实测 flaky 率（区分「一直红」与「忽红忽绿」）")
    ap.add_argument("project")
    ap.add_argument("--junit", help="多份 junit XML 的通配（如 '.csiv/runs/run*.xml'），按文件顺序当作多轮")
    ap.add_argument("--cmd", help="没有 junit 时重跑的命令（只给命令级下界，不给 f）")
    ap.add_argument("--repeat", type=int, default=3, help="--cmd 的重跑次数（默认 3）")
    ap.add_argument("--write", action="store_true", help="写入 .csiv/采集-flaky.json")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2
    out: Dict[str, Any] = {"at": utcnow(), "project": str(project)}

    if args.junit:
        files = sorted(glob.glob(str(project / args.junit))) or sorted(glob.glob(args.junit))
        if len(files) < 2:
            print(json.dumps({"status": "insufficient-data",
                              "reason": "只找到 %d 份 junit：flaky 的定义要求同一提交至少跑 2 次，"
                                        "1 份报告里读不出「忽红忽绿」" % len(files),
                              "files": files}, ensure_ascii=False))
            return 2
        runs = [parse_junit(Path(f)) for f in files]
        runs = [r for r in runs if r]
        if len(runs) < 2:
            print(json.dumps({"status": "insufficient-data",
                              "reason": "junit 解析后有效轮次不足 2：%d" % len(runs)}, ensure_ascii=False))
            return 2
        c = classify(runs)
        out.update({"mode": "junit", "runs": len(runs), "files": [Path(f).name for f in files],
                    "f": c["f"], "total": c["total"], "flaky": c["flaky"],
                    "alwaysFail": c["alwaysFail"], "alwaysPass": c["alwaysPass"],
                    "note": "用例级 f：分子只含「同一用例多次结果不一致」；"
                            "一直红的用例进 alwaysFail，不算噪声（那是坏用例，要修不要隔离）"})
    elif args.cmd:
        r = run_cmd(args.cmd, args.repeat, project)
        out.update({"mode": "cmd", "runs": len(r["codes"]), "resolvedCmd": r["cmd"],
                    "codes": r["codes"], "durations": r["durations"],
                    "durationMedian": r["durationMedian"],
                    "f": None, "fCmd": r["fCmd"],
                    "note": "只有退出码，给的是**命令级**不一致率 fCmd，不是用例级 f；"
                            "构建超时/依赖抖动都会让它抖，所以 f 留空不填"})
        if all(c != 0 for c in r["codes"]):
            # 全部失败时，fCmd=0 会被读成「没有噪声」。可它同样可能只是「命令根本没跑起来」
            # （路径被空格切断、解释器不存在）。这两种情况的处置完全不同，所以不许沉默。
            out["status"] = "all-runs-failed"
            out["action"] = ("先确认这条命令本身能跑通（看 resolvedCmd 与 exit code），"
                             "再谈 flaky：全部失败时 fCmd=0 不代表健康")
    else:
        print(json.dumps({"status": "error",
                          "reason": "需要 --junit（多份报告，给真值）或 --cmd（重跑命令，给下界）"},
                         ensure_ascii=False))
        return 2

    e = _load("度量.py")
    th = e.THRESHOLDS["b2b"]["f"]
    out["threshold"] = th
    if out.get("status") == "all-runs-failed":
        # 命令级下界不参与「噪声是否超阈」的判定：拿它比用例级阈值是拿错尺子量。
        out["overThreshold"] = None
    else:
        # 只有用例级 f 才配和阈值比。命令级 fCmd 无论多高都只记录，不判。
        f = out.get("f")
        out["overThreshold"] = (f is not None and f > th)
        if out["overThreshold"]:
            out["action"] = ("噪声超标：隔离到 quarantine 并限期修复；先治理再谈覆盖率"
                             "（定律 5：红灯不可信时，绿灯也不可信）")
        elif f is None and out.get("fCmd"):
            out["hint"] = ("命令级不一致率 %.3f 已记录，但它不是 f；要拿到真值请给 --junit "
                           "多份报告（同一提交跑 ≥2 次）" % out["fCmd"])

    if args.write:
        p = project / ".csiv" / "采集-flaky.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        out["written"] = str(p)

    print(json.dumps(out, ensure_ascii=False))
    return 3 if (out.get("overThreshold") or out.get("status") == "all-runs-failed") else 0


if __name__ == "__main__":
    sys.exit(main())
