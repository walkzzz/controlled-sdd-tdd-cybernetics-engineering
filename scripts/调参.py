#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调参：按理论控制律判「现在该不该动阈值、往哪动、动多少」，并把调整真正落盘。

为什么需要单独的脚本：理论早写了「阈值是起点不是终点——连续两周 H 上升才允许小幅放宽，
跌破预警线立即收紧，每次调整留档」（§7.2 / 附录 B.1），但**没有任何代码在执行它**：
`度量.py` 一直按 `THRESHOLDS` 的起点值判，文档说「调过」而红绿不变；也没有地方拦住
「本周觉得紧了就松 10 个点、下周又松」这种抖动。

本脚本做三件事：
1. **判方向**：只按观测判，不按心情。跌破预警线 → 立即收紧（`tighten`）；连续 ≥2 周 H 上升
   且本周健康 → 小幅放宽（`relax`）；其余一律 `hold`（含「H 在观察区」——那不是放宽的理由）。
2. **判资格**：调整间隔 < 14 天 → `cooldown`，`--apply` 退 3。每周都调等于没阈值。
3. **落盘并生效**：`--apply` 写 `.csiv/thresholds.json`（含 `changedAt`/`basis`/`before`/`after`），
   `度量.py` 下次计算自动读它（`load_threshold_overrides`）——调整不再只是文档里的一句话。

步长刻意小：放宽/收紧都只动 cΔ 5pp、e 2pp、tfb 5min、f 0.5pp，且 cΔ 不得低于该档起点值
`THRESHOLDS[risk]["c"]` 的 90%——「小幅放宽」不是「放到不红为止」。

用法：
    python3 scripts/调参.py <项目根> [--risk b2b] [--json]      # 只看建议，不写盘
    python3 scripts/调参.py <项目根> --risk b2b --apply        # 落盘（受 cooldown 约束）
退出码：0 有建议（hold 也算）；3 cooldown 拒绝落盘；2 参数/项目错误或样本不足。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SKILL_ROOT = Path(__file__).resolve().parent.parent
MIN_WEEKS = 3          # 少于 3 周的历史只够看趋势，不够改阈值
COOLDOWN_DAYS = 14     # 理论：每次调整后至少观察两周
TREND_LOOKBACK = 4     # 判「连续上升」最多回看几周


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        "csiv_" + name.replace(".", "_"), SKILL_ROOT / "scripts" / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_at(s: Any) -> Optional[datetime]:
    if not isinstance(s, str) or not s:
        return None
    try:
        t = s.replace("Z", "+00:00")
        d = datetime.fromisoformat(t)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _measured(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [h for h in (doc.get("history") or [])
            if isinstance(h, dict) and isinstance(h.get("H"), (int, float))]


def propose(project: Path, risk: str) -> Dict[str, Any]:
    """给出阈值调整建议。方向、幅度、依据、资格四件事分开说，缺一样都不算建议。"""
    me = _load("度量.py")
    me.load_threshold_overrides(project, risk)   # 让 active_thresholds 反映已落盘的调整
    th = me.active_thresholds(risk)
    base = dict(me.THRESHOLDS[risk])

    try:
        doc = me.load_history(project)
    except Exception as exc:                      # noqa: BLE001 - 损坏要明说，不能当空历史
        return {"status": "metrics-corrupted", "reason": str(exc),
                "note": "历史损坏时不给调参建议：看不见数就别动阈值"}
    hist = _measured(doc)
    if len(hist) < MIN_WEEKS:
        return {"status": "insufficient-data", "weeks": len(hist), "need": MIN_WEEKS,
                "note": "%d 周历史不足以判趋势（连续两周上升要有第三周做参照）：先攒数，别调阈值"
                        % len(hist)}

    tail = hist[-TREND_LOOKBACK:]
    hs = [float(h["H"]) for h in tail]
    streak_up = 0
    for i in range(len(hs) - 1, 0, -1):
        if hs[i] > hs[i - 1]:
            streak_up += 1
        else:
            break
    last_h = hs[-1]
    band = "healthy" if last_h >= me.BAND_HEALTHY else (
        "watch" if last_h >= me.BAND_WATCH else "alert")

    # 冷却期：距上次调整不足 14 天，一律不落盘（收紧也等两周：边调边看才叫闭环）
    cooldown: Dict[str, Any] = {"active": False}
    tf = project / ".csiv" / "thresholds.json"
    prev_change: Dict[str, Any] = {}
    if tf.exists():
        try:
            prev_change = json.loads(tf.read_text(encoding="utf-8"))
        except Exception:                          # noqa: BLE001
            prev_change = {}
        changed = _parse_at(prev_change.get("changedAt"))
        if changed is not None:
            days = round((_now() - changed).total_seconds() / 86400.0, 2)
            cooldown = {"active": days < COOLDOWN_DAYS, "daysSince": days,
                        "lastChangedAt": prev_change.get("changedAt")}

    before = {k: th[k] for k in ("c", "e", "tfb", "f")}
    if band == "alert":
        action = "tighten"
        after = {"c": round(th["c"] + 0.05, 4), "e": round(max(th["e"] - 0.02, 0.0), 4),
                 "tfb": round(max(th["tfb"] - 5.0, 1.0), 1), "f": round(max(th["f"] - 0.005, 0.0), 4)}
        basis = ("H=%.4f 跌破 %.2f 预警线：立即收紧（附录 B.1「跌破预警线立即收紧」）"
                 % (last_h, me.BAND_WATCH))
        urgency = "high"
    elif band == "healthy" and streak_up >= 2:
        action = "relax"
        floor_c = round(base["c"] * 0.9, 4)
        after = {"c": round(max(th["c"] - 0.05, floor_c), 4),
                 "e": round(th["e"] + 0.02, 4),
                 "tfb": round(th["tfb"] + 5.0, 1),
                 "f": round(th["f"] + 0.005, 4)}
        basis = ("H 连续 %d 周上升且本周 %.4f ≥ %.2f 健康线：小幅放宽（附录 B.1「连续两周上升才允许」）"
                 % (streak_up, last_h, me.BAND_HEALTHY))
        urgency = "low"
    else:
        action = "hold"
        after = dict(before)
        basis = ("不满足放宽条件（连续上升 %d 周 < 2 或本周 H=%.4f 不在健康区），也不满足收紧条件："
                 "维持现状" % (streak_up, last_h))
        urgency = "none"

    changed = {k: v for k, v in after.items() if abs(v - before[k]) > 1e-9}
    if action != "hold" and not changed:
        # 已经贴到档位下限/上限：再提「放宽」就是空转，如实说。
        action, urgency = "hold", "none"
        basis += "；但已达该档边界，无可调空间"

    return {"status": action, "risk": risk, "band": band, "H": round(last_h, 4),
            "streakUp": streak_up, "weeks": len(hist),
            "before": before, "after": after, "changes": changed,
            "basis": basis, "urgency": urgency,
            "cooldown": cooldown,
            "canApply": action != "hold" and not cooldown.get("active")}


def apply_proposal(project: Path, prop: Dict[str, Any], note: str = "") -> Dict[str, Any]:
    """落盘：写 `.csiv/thresholds.json` 并把依据追加到最新一条历史的 `interventions`。"""
    if prop["status"] == "hold":
        return {"status": "nothing-to-apply", "note": "建议是 hold：不动阈值才是正确的动作"}
    if (prop.get("cooldown") or {}).get("active"):
        return {"status": "cooldown", "cooldown": prop["cooldown"],
                "note": "距上次调整不足 %d 天：先观察，再谈下一次（每周都调等于没阈值）"
                        % COOLDOWN_DAYS}
    me = _load("度量.py")
    csiv = project / ".csiv"
    csiv.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "risk": prop["risk"], "thresholds": prop["after"],
               "before": prop["before"], "changedAt": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
               "basis": prop["basis"], "note": note,
               "appliedBy": "scripts/调参.py"}
    tmp = csiv / "thresholds.json.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    bak = csiv / "thresholds.json.bak"
    if (csiv / "thresholds.json").exists():
        bak.write_bytes((csiv / "thresholds.json").read_bytes())
    tmp.replace(csiv / "thresholds.json")

    # 干预记录进最新一条历史：没有它，两周后没人知道「为什么这个阈值和理论起点不一样」。
    try:
        doc = me.load_history(project)
        hist = doc.get("history") or []
        if hist:
            entry = hist[-1]
            text = "阈值调整（%s）：%s；依据：%s" % (
                prop["status"], "、".join("%s %s→%s" % (k, prop["before"][k], prop["after"][k])
                                          for k in prop["changes"]), prop["basis"])
            entry["interventions"] = ((entry.get("interventions") or "") + "；" + text).strip("；")
            me.write_metrics(project, doc)
    except Exception as exc:                        # noqa: BLE001
        return {"status": "applied-without-record", "reason": str(exc),
                "note": "阈值已落盘，但干预记录写失败：这条调整目前没有依据可查，必须手补"}
    return {"status": "applied", "path": str(csiv / "thresholds.json"),
            "thresholds": prop["after"], "changes": prop["changes"],
            "changedAt": payload["changedAt"]}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="阈值调整纪律（控制律③ / 附录 B.1）")
    ap.add_argument("project")
    ap.add_argument("--risk", default="b2b")
    ap.add_argument("--apply", action="store_true", help="落盘（受 14 天冷却约束）")
    ap.add_argument("--note", default="", help="本次调整的人话说明")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project},
                         ensure_ascii=False))
        return 2
    prop = propose(project, args.risk)
    if args.apply:
        prop["apply"] = apply_proposal(project, prop, args.note)
    print(json.dumps(prop, ensure_ascii=False, indent=None if args.json else 2))
    if prop["status"] in ("insufficient-data", "metrics-corrupted"):
        return 2
    if args.apply and prop.get("apply", {}).get("status") == "cooldown":
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
