#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""接线：把一个项目从「只有代码和告警」接到 L1/L2/L3 上，默认只打印计划。

为什么需要它：理论四层里最容易被跳过的是 L1 和 L3——大家都愿意算数，但没人愿意先写
准出判据，也没人愿意把门禁强度定下来。结果是度量算了没人读、门禁想上又怕误伤，
系统永久停在 M2。接线的价值在于把这三件事一次做对，并且**从告警态起步**。

安全原则（本脚本的全部存在理由）：
1. **默认 dry-run**：不带 `--apply` 只打印将要写什么，绝不落盘。
2. **不覆盖已有内容**：`docs/准出判据.md`、`.csiv/metrics.json` 已存在就跳过；
   `.csiv/state.json` 只补缺失的键，已有 `gate_mode` 不覆盖（人已经定过的强度不许被脚本改回）。
3. **定律 4 前置**：请求 `block` 但当前证据不足（`gate_fit != 有效`）时拒绝，退出 4。

用法：
    python3 scripts/接线.py <项目根> [--risk b2b] [--mode alarm]            # 看计划
    python3 scripts/接线.py <项目根> --risk b2b --apply                     # 真正写入
退出码：0 成功/无需改动；4 定律 4 拒绝上 block；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

THRESHOLDS = {
    "internal": {"name": "内部工具 / 低风险", "c": 0.60, "e": 0.15, "tfb": 15, "f": 0.05},
    "b2b": {"name": "B2B SaaS / 中风险", "c": 0.80, "e": 0.08, "tfb": 10, "f": 0.02},
    "financial": {"name": "金融 / 基础设施 / 高风险", "c": 0.90, "e": 0.03, "tfb": 5, "f": 0.01},
}


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _load(name: str):
    import importlib.util
    p = Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location("csiv_wire_" + name.replace(".py", ""), p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def exit_criteria_text(risk: str) -> str:
    th = THRESHOLDS[risk]
    return (
        "# 准出判据（由 接线.py 生成，请按项目实际拍数字）\n\n"
        "> 理论 L1：没有数字阈值的判据，流水线读不了，等于没有。\n"
        "> 档位：%s\n\n"
        "## 数字阈值\n\n"
        "| 指标 | 阈值 | 口径 | 典型失真方式 |\n|---|---|---|---|\n"
        "| 变更覆盖率 cΔ | ≥ %.0f%% | 覆盖行 ÷ 变更行 | 分母排除面与覆盖率工具不一致 |\n"
        "| 逃逸率 e | ≤ %.0f%% | 上线后缺陷 ÷ 总缺陷 | 只统计 P0、漏统计线上小问题 |\n"
        "| 反馈时长 tfb | ≤ %d 分钟 | PR → 结果 | 只掐非高峰时段 |\n"
        "| Flaky 率 f | ≤ %.0f%% | 重跑不一致 ÷ 总数 | 把失败重跑当通过 |\n"
        "| 通过率 p | 记录不设限 | 通过 ÷ 执行（跳过不计） | 大量 skip 稀释分母 |\n\n"
        "## 门禁动作\n\n"
        "- 告警态（alarm）：越界只记录并提示，不阻断（观察期）。\n"
        "- 阻断态（block）：`H < 0.10` 或 H 不可测时阻断——见 `scripts/度量门.py`。\n"
        "- 升级条件：告警态连续两周命中率 ≥ 50%% 且误报 ≤ 20%%，再改 `gate_mode: block`。\n\n"
        "## 修改纪律\n\n"
        "改阈值必须写依据（引用定律/控制律编号）并记进 `.csiv/metrics.json` 的 `interventions`，\n"
        "否则 `成熟度.py` 不会认为你在做自适应（M5 需要 ≥2 次带依据的调整）。\n"
        % (th["name"], th["c"] * 100, th["e"] * 100, th["tfb"], th["f"] * 100)
    )


def layers_skeleton() -> Dict[str, Any]:
    """分层统计骨架：只给槽位，不给数。

    为什么不预填 0：`结构体检.py` 遇到 0 会判「用例数全为 0 → 数据不足」，但人看到 0
    很容易以为「这层没有用例」，于是把「没填」读成「没有」，最后形状结论凭空变健康。
    null 才是诚实的空——它逼着填数的人先想清楚这层的用例数从哪儿来。
    """
    return {"schema": 1,
            "_note": "由 接线.py 生成。count/minutes/asserts 填实测值；取不到就保持 null，"
                     "不要填 0（0 会被读成「这层没有用例」）。",
            "unit": {"count": None, "minutes": None, "asserts": None},
            "api": {"count": None, "minutes": None, "asserts": None},
            "e2e": {"count": None, "minutes": None, "asserts": None}}


def plan(project: Path, risk: str, mode: str) -> Dict[str, Any]:
    writes: List[Dict[str, str]] = []
    skip: List[Dict[str, str]] = []

    ec = project / "docs" / "准出判据.md"
    (skip if ec.exists() else writes).append(
        {"path": "docs/准出判据.md",
         "why": "已存在，保持人工口径不动" if ec.exists() else "L1：写数字阈值，否则流水线读不了"})

    mj = project / ".csiv" / "metrics.json"
    (skip if mj.exists() else writes).append(
        {"path": ".csiv/metrics.json",
         "why": "已存在，保留历史" if mj.exists() else "L2：建空档案，等 度量.py --write 填数"})

    lj = project / ".csiv" / "layers.json"
    (skip if lj.exists() else writes).append(
        {"path": ".csiv/layers.json",
         "why": "已存在，保留人工口径" if lj.exists()
                else "L2 补充：建分层统计骨架（值为 null，等 CI 或人工填），"
                     "巡检/失效诊断会自动读它判形状"})

    st = project / ".csiv" / "state.json"
    cur: Dict[str, Any] = {}
    if st.exists():
        try:
            cur = json.loads(st.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            cur = {}
    if str(cur.get("gate_mode") or ""):
        skip.append({"path": ".csiv/state.json",
                     "why": "已有 gate_mode=%s，不覆盖人定过的强度" % cur.get("gate_mode")})
    else:
        writes.append({"path": ".csiv/state.json",
                       "why": "L3：写入 gate_mode=%s 并初始化 gate_hits" % mode})
    return {"project": str(project), "risk": risk, "mode": mode,
            "writes": writes, "skipped": skip,
            "stateMerge": {k: v for k, v in cur.items()},
            "nextSteps": [
                "观测一次：python scripts/度量.py %s --input 观测.json --write" % project.name,
                "体检一次：python scripts/成熟度.py %s" % project.name,
                "跑门禁：bash scripts/gate.sh S %s" % project.name,
            ]}


def apply_plan(p: Dict[str, Any]) -> List[str]:
    proj = Path(p["project"])
    done: List[str] = []
    for w in p["writes"]:
        target = proj / w["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if w["path"].endswith("准出判据.md"):
            target.write_text(exit_criteria_text(p["risk"]), encoding="utf-8", newline="\n")
        elif w["path"].endswith("metrics.json"):
            target.write_text(json.dumps({"schema": 1, "history": []}, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8", newline="\n")
        elif w["path"].endswith("layers.json"):
            target.write_text(json.dumps(layers_skeleton(), ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8", newline="\n")
        elif w["path"].endswith("state.json"):
            st = dict(p["stateMerge"])
            st.setdefault("gate_mode", p["mode"])
            st.setdefault("gate_hits", {"blocked": 0, "alarmed": 0, "passed": 0, "refused_block": 0})
            st.setdefault("wired_by", "csiv 接线.py")
            target.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8", newline="\n")
        done.append(w["path"])
    return done


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="把项目接到 L1/L2/L3（默认 dry-run）")
    ap.add_argument("project")
    ap.add_argument("--risk", default="b2b", choices=sorted(THRESHOLDS))
    ap.add_argument("--mode", default="alarm", choices=("alarm", "block"))
    ap.add_argument("--apply", action="store_true", help="真正落盘（默认只打印计划）")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2

    if args.mode == "block":
        mo = _load("成熟度.py")
        a = mo.assess(project)
        proj = mo.projected_fit(a["level"], "block")
        if proj != "有效":
            print(json.dumps({"status": "refused-by-maturity", "requested": "block",
                              "level": a["level"], "gate_fit": a["gate_fit"], "projectedFit": proj,
                              "reason": "定律 4：%s 上 block 会变成「%s」；先用 alarm 攒证据"
                                        % (a["level"], proj)},
                             ensure_ascii=False))
            return 4

    p = plan(project, args.risk, args.mode)
    p["applied"] = apply_plan(p) if args.apply else []
    p["status"] = "applied" if args.apply else "dry-run"
    print(json.dumps(p, ensure_ascii=False, indent=None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
