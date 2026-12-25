#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""混沌实验：主动把系统弄坏，验证它「不静默、不假绿、可恢复」。

为什么要有这个脚本（理论位置）
--------------------------------
定律 6 说「逃逸率只能靠抽样下降，不能靠宣称下降」。被动统计 e 有个结构性漏洞：
**没被观测到的故障根本不会进分母**。混沌工程正是把「抽样」从被动等故障改主动造故障：
在受控副本里注入真实可能的坏状态，看系统给出的是「明确失败」还是「一片正常」。

判定口径只有一条：**坏状态下必须显式失败**。
- 崩出 traceback：不合格（读者只会去改代码，不会去恢复数据）。
- 退出 0 / 报「未接线」「还没有测量」：更坏（把损坏解释成正常状态，等于静默放行）。
- 报出 `corrupted` / `corrupt-state` / 非零退出，且不改动原件：合格。

纪律
----
1. 只在临时副本里动手，绝不碰真实 `.csiv/`：混沌实验本身就是一次「变更」，必须可回滚。
2. 每个场景都要断言「原件字节未变」——注入故障的目的是验证检测，不是制造数据损坏。
3. 场景是**可执行的期望**，不是清单：新增一条失效模式，就应该能在这里加一个场景。

用法
----
    python3 scripts/混沌.py                 # 跑全部场景
    python3 scripts/混沌.py --json          # 机器可读
    python3 scripts/混沌.py --only CHA-003  # 单条
退出码：0 全部通过；1 有场景不通过；2 环境/用法错误。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL_ROOT / "scripts"
HALF = '{"schema": 1, "history": [{"at": "2026-12-01T00:00:00Z", "H": 0.31'


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass


def _run(script: str, args: List[str], env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    if env:
        e.update(env)
    p = subprocess.run([sys.executable, str(SCRIPTS / script)] + args,
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, str(SCRIPTS / filename))
    m = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(m)
    return m


def _ok_entry(week: str = "2026-W48") -> Dict[str, Any]:
    return {"at": "2026-12-01T00:00:00Z", "week": week, "risk": "medium",
            "H": 0.31, "band": "healthy", "p": 0.9, "c": 0.8, "d": 0.05,
            "e": 0.02, "tau": 6.0, "tfb": 4.0, "f": 0.01}


def _proj(tmp: Path, metrics: Optional[str] = None, state: Optional[str] = None) -> Path:
    root = tmp / "proj"
    (root / ".csiv").mkdir(parents=True, exist_ok=True)
    if metrics is not None:
        (root / ".csiv" / "metrics.json").write_text(metrics, encoding="utf-8")
    if state is not None:
        (root / ".csiv" / "state.json").write_text(state, encoding="utf-8")
    return root


def _obs(tmp: Path) -> Path:
    p = tmp / "obs.json"
    p.write_text(json.dumps({"p": 0.95, "c": 0.85, "d": 0.04, "e": 0.01,
                             "tau": 5.0, "tfb": 3.0, "f": 0.0}), encoding="utf-8")
    return p


# ---------------------------------------------------------------- 场景

def cha_001(tmp: Path) -> Dict[str, Any]:
    """metrics.json 半截（模拟写盘中崩溃）：--write 必须拒绝覆盖，且原件字节不变。"""
    root = _proj(tmp, metrics=HALF)
    mpath = root / ".csiv" / "metrics.json"
    before = mpath.read_bytes()
    code, out = _run("度量.py", [str(root), "--input", str(_obs(tmp)), "--write"])
    after = mpath.read_bytes()
    payload: Dict[str, Any] = {}
    try:
        payload = json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1])
    except Exception:
        pass
    passed = (code == 2 and payload.get("status") == "metrics-corrupted"
              and before == after)
    return {"id": "CHA-001", "title": "半截 metrics.json 不许被覆盖",
            "expect": "退出 2 + status=metrics-corrupted + 原件字节不变",
            "actual": {"exit": code, "status": payload.get("status"),
                       "bytesUnchanged": before == after},
            "passed": passed,
            "basis": "A1 可观测才可控 / 定律 6 抽样"}


def cha_002(tmp: Path) -> Dict[str, Any]:
    """原子写 + .bak：坏在「写到一半」，所以要么旧文件完整，要么新文件完整。"""
    me = _load("chaos_duliang", "度量.py")
    root = _proj(tmp, metrics=json.dumps({"schema": 1, "history": [_ok_entry("2026-W47")]}))
    csiv = root / ".csiv"
    first = json.loads((csiv / "metrics.json").read_text(encoding="utf-8"))
    me.write_metrics(root, _ok_entry("2026-W48"))
    doc = json.loads((csiv / "metrics.json").read_text(encoding="utf-8"))
    bak_ok = (csiv / "metrics.json.bak").exists() and \
        json.loads((csiv / "metrics.json.bak").read_text(encoding="utf-8")) == first
    passed = (len(doc["history"]) == 2 and bak_ok
              and not (csiv / "metrics.json.tmp").exists())
    return {"id": "CHA-002", "title": "写历史必须原子且留 .bak",
            "expect": "history 追加成功、.bak = 上一版、无 .tmp 残留",
            "actual": {"history": len(doc.get("history") or []),
                       "bakMatchesPrev": bak_ok,
                       "tmpLeft": (csiv / "metrics.json.tmp").exists()},
            "passed": passed, "basis": "A3 无反馈不成系统（证据不能丢）"}


def cha_003(tmp: Path) -> Dict[str, Any]:
    """state.json 半截：门禁不许「凭空消失」（旧行为：no-gate + 退出 0）。"""
    root = _proj(tmp, metrics=json.dumps({"schema": 1, "history": [_ok_entry()]}),
                 state=HALF)
    code, out = _run("度量门.py", [str(root)])
    payload: Dict[str, Any] = {}
    try:
        payload = json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1])
    except Exception:
        pass
    passed = (code == 3 and payload.get("status") == "corrupt-state"
              and payload.get("verdict") == "block")
    return {"id": "CHA-003", "title": "state.json 损坏不许降档放行",
            "expect": "退出 3 + status=corrupt-state + verdict=block",
            "actual": {"exit": code, "status": payload.get("status"),
                       "verdict": payload.get("verdict")},
            "passed": passed, "basis": "定律 4 门禁适配 / 定律 7 自指"}


def cha_004(tmp: Path) -> Dict[str, Any]:
    """metrics.json 半截：必须显式标出损坏，不许把「坏了」说成「还没测量」。"""
    root = _proj(tmp, metrics=HALF, state=json.dumps({"gate_mode": "alarm"}))
    code, out = _run("度量门.py", [str(root), "--no-record"])
    payload: Dict[str, Any] = {}
    try:
        payload = json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1])
    except Exception:
        pass
    note = str(payload.get("metricsNote") or "")
    passed = (code == 0 and payload.get("metricsCorrupted") is True
              and "损坏" in note and "先跑" not in note)
    return {"id": "CHA-004", "title": "metrics.json 损坏必须显式标出、不装成「还没测量」",
            "expect": "metricsCorrupted=true 且说明写「损坏」而不是「先跑 --write」",
            "actual": {"exit": code, "verdict": payload.get("verdict"),
                       "metricsCorrupted": payload.get("metricsCorrupted"),
                       "note": note},
            "passed": passed, "basis": "A1 / A2 测试只能证伪"}


def cha_005(tmp: Path) -> Dict[str, Any]:
    """基线字节被翻转一位：heal verify 必须非零并指出是哪份文件。"""
    copy = tmp / "skillcopy"
    shutil.copytree(SKILL_ROOT, copy,
                    ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    man = json.loads((copy / "assets" / "baseline" / "MANIFEST.json").read_text(encoding="utf-8"))
    raw = man.get("files") or {}
    # MANIFEST.files 是 {路径: sha256} 字典；兼容未来可能改成列表
    rels = list(raw.keys()) if isinstance(raw, dict) else [
        (e.get("path") if isinstance(e, dict) else e) for e in raw]
    target_rel = None
    for rel in rels:
        if isinstance(rel, str) and (copy / rel).is_file():
            target_rel = rel
            break
    if target_rel is None:
        return {"id": "CHA-005", "title": "基线字节翻转必须被 verify 抓住",
                "expect": "heal.sh verify 非零", "actual": {"error": "MANIFEST 无可翻转文件"},
                "passed": False, "basis": "A2 测试只能证伪"}
    victim = copy / target_rel
    data = bytearray(victim.read_bytes())
    idx = len(data) // 2
    data[idx] = data[idx] ^ 0x01
    victim.write_bytes(bytes(data))
    heal = copy / "scripts" / "heal.sh"
    bash = None
    for cand in (shutil.which("bash"), shutil.which("sh"),
                 r"C:\Program Files\Git\bin\bash.exe", "/usr/bin/bash", "/bin/bash"):
        if cand and Path(cand).exists():
            bash = cand
            break
    if bash is None:
        return {"id": "CHA-005", "title": "基线字节翻转必须被 verify 抓住",
                "expect": "heal.sh verify 非零", "actual": {"error": "本机无 bash，跳过"},
                "passed": False, "basis": "A2 测试只能证伪", "skipped": True}
    p = subprocess.run([bash, str(heal), "verify", "--json"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace",
                       env=dict(os.environ, CSIV_SKILL_ROOT=str(copy),
                                PYTHONIOENCODING="utf-8"))
    out = (p.stdout or "") + (p.stderr or "")
    passed = p.returncode != 0 and target_rel in out
    return {"id": "CHA-005", "title": "基线字节翻转必须被 verify 抓住",
            "expect": "heal.sh verify 非零且点名该文件",
            "actual": {"exit": p.returncode, "named": target_rel in out,
                       "file": target_rel},
            "passed": passed, "basis": "A2 测试只能证伪 / 定律 2 分层经济"}


def cha_006(tmp: Path) -> Dict[str, Any]:
    """损坏时也不许产出「看起来正常」的周报。"""
    root = _proj(tmp, metrics=HALF)
    code, out = _run("度量.py", [str(root), "--report"])
    low = out.lower()
    passed = code == 2 and "corrupt" in low and "周报" not in out[:200]
    return {"id": "CHA-006", "title": "损坏时不许拿空历史编周报",
            "expect": "退出 2 且不输出正文",
            "actual": {"exit": code, "hasCorruptWord": "corrupt" in low},
            "passed": passed, "basis": "定律 3 反馈必须真（假绿比没数据更贵）"}


def cha_007(tmp: Path) -> Dict[str, Any]:
    """门禁把自己写坏之后必须能自愈：`.bak` 存在 → 恢复原档位，而不是让人删了重建成 alarm。"""
    root = _proj(tmp, metrics=json.dumps({"schema": 1, "history": [_ok_entry()]}),
                 state=json.dumps({"gate_mode": "alarm"}))
    csiv = root / ".csiv"
    code1, _ = _run("度量门.py", [str(root)])          # 正常判一次，产生 .bak
    bak = csiv / "state.json.bak"
    (csiv / "state.json").write_text(HALF, encoding="utf-8")   # 模拟写盘崩溃
    code2, out2 = _run("度量门.py", [str(root)])
    payload2: Dict[str, Any] = {}
    try:
        payload2 = json.loads([ln for ln in out2.splitlines() if ln.startswith("{")][-1])
    except Exception:
        pass
    code3, out3 = _run("度量门.py", [str(root), "--repair-state"])
    payload3: Dict[str, Any] = {}
    try:
        payload3 = json.loads([ln for ln in out3.splitlines() if ln.startswith("{")][-1])
    except Exception:
        pass
    code4, _ = _run("度量门.py", [str(root)])          # 恢复后应回到正常判定
    passed = (code1 == 0 and bak.exists() and code2 == 3
              and payload2.get("status") == "corrupt-state"
              and "--repair-state" in str(payload2.get("recover"))
              and code3 == 0 and payload3.get("status") == "repaired"
              and payload3.get("gate_mode") == "alarm" and code4 == 0)
    return {"id": "CHA-007", "title": "门禁写坏自己后可从 .bak 自愈，不靠猜档位",
            "expect": "corrupt-state(退3) → recover 指向 --repair-state → repaired → 判定恢复",
            "actual": {"first": code1, "corrupt": code2,
                       "recover": payload2.get("recover"),
                       "repair": payload3.get("status"), "after": code4},
            "passed": passed, "basis": "定律 4 门禁适配 / 定律 7 自指（门禁也是被治理对象）"}


SCENARIOS = [cha_001, cha_002, cha_003, cha_004, cha_005, cha_006, cha_007]


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="混沌实验：主动注入故障，验证不静默/不假绿/可恢复")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--only", default="", help="只跑某条（CHA-003）")
    ap.add_argument("--keep", action="store_true", help="保留临时目录便于复现")
    args = ap.parse_args(argv)

    results: List[Dict[str, Any]] = []
    tmp = Path(tempfile.mkdtemp(prefix="csiv-chaos-"))
    try:
        for fn in SCENARIOS:
            if args.only and args.only not in fn.__doc__ and args.only not in fn.__name__:
                continue
            sub = tmp / fn.__name__
            sub.mkdir(parents=True, exist_ok=True)
            try:
                results.append(fn(sub))
            except Exception as exc:  # 场景自身崩了也要有结论，不能吞
                results.append({"id": fn.__name__, "title": "场景异常",
                                "expect": "场景自身不崩", "actual": {"error": str(exc)},
                                "passed": False, "basis": "-"})
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)

    total = len(results)
    passed = sum(1 for r in results if r.get("passed"))
    skipped = sum(1 for r in results if r.get("skipped"))
    # 环境缺件（如无 bash）不算失败，但必须显式记 skipped：不许悄悄当成通过。
    status = "chaos-pass" if passed == total - skipped else "chaos-fail"
    doc = {"status": status, "passed": passed, "total": total, "skipped": skipped,
           "tmp": str(tmp) if args.keep else None, "scenarios": results}
    if args.json:
        print(json.dumps(doc, ensure_ascii=False))
    else:
        for r in results:
            print("%s %s  %s" % ("PASS" if r.get("passed") else "FAIL", r["id"], r["title"]))
            if not r.get("passed"):
                print("     期望: %s" % r.get("expect"))
                print("     实测: %s" % json.dumps(r.get("actual"), ensure_ascii=False))
        print("混沌实验：%d/%d 通过（%d 跳过，%s）" % (passed, total, skipped, status))
    return 0 if passed == total - skipped else 1


if __name__ == "__main__":
    sys.exit(main())
