#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""结构体检：把理论第 8 章的「结构倒挂」和第 2 章的分层经济做成可算的检查。

为什么需要它：定律 2 说「层级越高，单位缺陷成本越高、反馈越慢」，所以健康的形状是金字塔——
大量秒级单测托底、少量接口回归、极少量 E2E 兜端到端。倒过来（E2E 多、单测少）就是
理论 §8 的第一号失效模式「结构倒挂」：看着测了很多，反馈却慢到没人等，缺陷也定位不到。

只看得出三件事，但它们都能证伪：
1. **形状**：E2E 用例占比。≤10% 健康；10–20% 观察；>20% 倒挂。
2. **内环速度**：单测总时长。>5 分钟时，内环已经慢于「提交即知」的节奏（定律 1 的前兆）。
3. **断言密度**：断言数 ÷ 用例数。<1 说明有用例没有断言——跑绿了也什么都没证明（定律 3）。

用法：
    python3 scripts/结构体检.py 层级统计.json           # 只算
    python3 scripts/结构体检.py 层级统计.json --json    # 机器可读
输入（JSON，字段名可用中英文）：
    {"unit": {"count": 300, "minutes": 40, "asserts": 900},
     "api":  {"count": 80,  "minutes": 12, "asserts": 240},
     "e2e":  {"count": 40,  "minutes": 60, "asserts": 90}}
退出码：0 健康/观察；3 结构倒挂或断言密度不足；2 输入错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

LAYERS = (("unit", "单元"), ("api", "接口"), ("e2e", "端到端"))
ALIASES = {
    "unit": ("unit", "units", "单测", "单元", "单元测试"),
    "api": ("api", "integration", "接口", "集成", "接口回归"),
    "e2e": ("e2e", "end2end", "ui", "端到端", "E2E"),
}
COUNT_KEYS = ("count", "total", "cases", "用例", "数量")
MIN_KEYS = ("minutes", "min", "duration_minutes", "分钟", "时长")
ASSERT_KEYS = ("asserts", "assertions", "断言", "断言数")

E2E_WATCH, E2E_BAD = 0.20, 0.10   # 倒挂线 / 观察线（占比越高越差）
UNIT_SLOW_MIN = 5.0
MIN_ASSERT_DENSITY = 1.0


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _num(d: Dict[str, Any], keys) -> Optional[float]:
    for k in keys:
        if k in d:
            v = d[k]
            if v is None or isinstance(v, bool):
                continue
            if isinstance(v, str):
                s = v.strip().lower()
                if s in ("", "na", "n/a", "null", "none", "-", "—"):
                    continue
                try:
                    return float(s.rstrip("%"))
                except ValueError:
                    continue
            if isinstance(v, (int, float)):
                return float(v)
    return None


def parse(raw: Dict[str, Any]) -> Dict[str, Dict[str, Optional[float]]]:
    out: Dict[str, Dict[str, Optional[float]]] = {}
    for key, _ in LAYERS:
        block: Dict[str, Any] = {}
        for alias in ALIASES[key]:
            if isinstance(raw.get(alias), dict):
                block = raw[alias]
                break
            if isinstance(raw.get(alias), (int, float)) and key == "unit" and alias in ("unit", "单测", "单元"):
                block = {"count": raw[alias]}
                break
        out[key] = {"count": _num(block, COUNT_KEYS), "minutes": _num(block, MIN_KEYS),
                    "asserts": _num(block, ASSERT_KEYS)}
    return out


def assess(counts: Dict[str, Dict[str, Optional[float]]]) -> Dict[str, Any]:
    total = sum((v["count"] or 0) for v in counts.values())
    if total <= 0:
        return {"status": "insufficient-data",
                "reason": "三层用例数全缺或为 0：先给出 unit/api/e2e 的用例数，再谈形状",
                "counts": counts}
    e2e_share = (counts["e2e"]["count"] or 0) / total
    unit_share = (counts["unit"]["count"] or 0) / total
    shape = ("倒挂" if e2e_share > E2E_WATCH else
             ("观察" if e2e_share > E2E_BAD else "健康"))

    asserts = sum((v["asserts"] or 0) for v in counts.values())
    density = (asserts / total) if asserts else None
    unit_min = counts["unit"]["minutes"]
    minutes = sum((v["minutes"] or 0) for v in counts.values())

    actions: List[Dict[str, str]] = []
    if e2e_share > E2E_BAD:
        actions.append({
            "action": "把 E2E 里最慢的用例下沉为接口层或单测层；E2E 只留跨服务关键路径",
            "basis": "定律 2 分层经济：e2e 占比 %.0f%%（观察线 %.0f%%），层级越高单缺陷成本越高"
                     % (e2e_share * 100, E2E_BAD * 100)})
    if unit_share < 0.6 and total >= 20:
        actions.append({
            "action": "补单元层：新代码先写单测，接口回归只覆盖契约，E2E 只覆盖主流程",
            "basis": "定律 2：单测占比仅 %.0f%%，底部太薄必然靠上层兜，反馈随之变慢"
                     % (unit_share * 100)})
    if unit_min is not None and unit_min > UNIT_SLOW_MIN:
        actions.append({
            "action": "单测分层执行：受影响模块优先、其余并行；目标单测总时长 ≤ %.0f 分钟" % UNIT_SLOW_MIN,
            "basis": "定律 1 反馈延迟：单测已需 %.0f 分钟，内环慢于「提交即知」" % unit_min})
    if density is not None and density < MIN_ASSERT_DENSITY:
        actions.append({
            "action": "抽查断言：每个用例至少一个业务断言；只跑不断的用例按僵尸用例处理",
            "basis": "定律 3 覆盖必要不充分：断言密度 %.2f < %.1f，跑绿不等于验证过"
                     % (density, MIN_ASSERT_DENSITY)})
    if not actions:
        actions.append({"action": "维持当前形状，按季度复核 E2E 占比",
                        "basis": "定律 2：形状健康（e2e %.0f%%、单测 %.0f%%）"
                                 % (e2e_share * 100, unit_share * 100)})

    failures: List[str] = []
    if shape == "倒挂":
        failures.append("结构倒挂（§8 失效模式②）")
    if density is not None and density < MIN_ASSERT_DENSITY:
        failures.append("指标操纵风险（§8 失效模式④）：有用例缺断言")
    if unit_min is not None and unit_min > UNIT_SLOW_MIN:
        failures.append("反馈断裂风险（§8 失效模式①）：内环过慢")

    return {"status": "structure-suspect" if (shape == "倒挂" or
                                              (density is not None and density < MIN_ASSERT_DENSITY))
            else "ok",
            "total": int(total), "shape": shape, "e2eShare": round(e2e_share, 4),
            "unitShare": round(unit_share, 4), "assertDensity": None if density is None else round(density, 3),
            "unitMinutes": unit_min, "totalMinutes": round(minutes, 1) if minutes else None,
            "counts": counts, "failureModes": failures, "actions": actions}


LAYERS_CANDIDATES = (".csiv/layers.json", ".csiv/层级统计.json", "layers.json", "层级统计.json")


def resolve_input(target: str) -> Optional[str]:
    """允许直接给项目根：去里面找已知的分层统计文件名。

    为什么不让用户自己拼路径：路径拼错会得到「输入不可解析: Permission denied」——
    看着像权限问题，其实是指着一个目录去读文件。工具该自己认路。
    """
    p = Path(target)
    if not p.exists():
        return None
    if p.is_dir():
        for rel in LAYERS_CANDIDATES:
            cand = p / rel
            if cand.is_file():
                return str(cand)
        return None
    return str(p)


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="测试层级结构体检（定律 2 + §8 结构倒挂）")
    ap.add_argument("input", help="层级统计 JSON、项目根目录（自动找 .csiv/layers.json），或 - 表示 stdin")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args(argv)
    try:
        if args.input == "-":
            text = sys.stdin.read()
        else:
            path = resolve_input(args.input)
            if path is None:
                print(json.dumps({"status": "error",
                                  "reason": "路径不存在或目录里没有分层统计文件（候选：%s）：%s"
                                            % (" / ".join(LAYERS_CANDIDATES), args.input)},
                                 ensure_ascii=False))
                return 2
            text = Path(path).read_text(encoding="utf-8")
        raw = json.loads(text)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "reason": "输入不可解析: %s" % exc}, ensure_ascii=False))
        return 2
    if not isinstance(raw, dict):
        print(json.dumps({"status": "error", "reason": "输入必须是对象"}, ensure_ascii=False))
        return 2
    r = assess(parse(raw))
    if args.json:
        print(json.dumps(r, ensure_ascii=False))
        return 2 if r["status"] == "insufficient-data" else (0 if r["status"] == "ok" else 3)
    if r["status"] == "insufficient-data":
        print("结构体检：数据不足 —— " + r["reason"])
        print(json.dumps(r, ensure_ascii=False))
        return 2
    print("结构体检：%s（e2e %.0f%% / 单测 %.0f%% / 断言密度 %s）"
          % (r["shape"], r["e2eShare"] * 100, r["unitShare"] * 100,
             "—" if r["assertDensity"] is None else "%.2f" % r["assertDensity"]))
    for a in r["actions"]:
        print("  · %s  ← %s" % (a["action"], a["basis"]))
    if r["failureModes"]:
        print("涉及失效模式：" + "；".join(r["failureModes"]))
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r["status"] == "ok" else 3


if __name__ == "__main__":
    sys.exit(main())
