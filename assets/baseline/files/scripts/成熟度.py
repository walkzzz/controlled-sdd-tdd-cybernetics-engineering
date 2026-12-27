#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""成熟度：按理论第 9 章给系统定级，并按定律 4 检查门禁强度是否适配。

为什么必须能自动定级：定律 4「门禁适配定律」——门禁强度超过成熟度就会被绕过而失效。
在 M2 就上 M4 的自适应阻断，只会得到形同虚设的规则；反之 M4 还在跑告警态，
等于把已知缺陷放进流水线。定级与适配都必须看**证据**，不能自报。

四层证据（L1–L4）只认可核对的事实：
  L1 规范层：项目内有准出判据文件（`docs/准出判据.md` / `.csiv/exit-criteria.md`），且含数字阈值
  L2 观测层：`.csiv/metrics.json` 有 H 非 null 的测量
  L3 决策层：`.csiv/state.json` 记录门禁模式（`gate_mode`: alarm/block）与拦截统计
  L4 进化层：`.csiv/issues.json` 有已关闭问题，且 resolution 落到用例/规则/门禁/阈值

用法：python3 scripts/成熟度.py <项目根> [--json]
退出码：0 适配；3 门禁强度与成熟度不匹配（定律 4）；2 参数错误。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

EXIT_CRITERIA_CANDIDATES = ("docs/准出判据.md", ".csiv/exit-criteria.md",
                            "docs/exit-criteria.md", "docs/quality-gate.md")
# 定律 4 / 图 7-1 的适配矩阵：强度 ∈ 低/中/高，成熟度 ∈ M1..M5
FIT = {
    "M1": {"低": "有效", "中": "流于形式", "高": "被绕过"},
    "M2": {"低": "有效", "中": "流于形式", "高": "被绕过"},
    "M3": {"低": "形同虚设", "中": "有效", "高": "流于形式"},
    "M4": {"低": "形同虚设", "中": "偏松", "高": "有效"},
    "M5": {"低": "形同虚设", "中": "偏松", "高": "有效"},
}
LEVEL_NAME = {"M1": "随机型", "M2": "规范型", "M3": "度量型", "M4": "闭环型", "M5": "自适应型"}
GATE_NAME = {"none": "低（无门禁）", "alarm": "中（告警态）", "block": "高（阻断态）"}


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _read_json(p: Path) -> Optional[Any]:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _json_state(p: Path) -> str:
    """missing / ok / corrupt —— 损坏不能当「没接线」，否则补救动作给错。"""
    if not p.exists():
        return "missing"
    try:
        json.loads(p.read_text(encoding="utf-8"))
        return "ok"
    except (OSError, ValueError):
        return "corrupt"


def probe_l1(project: Path) -> Dict[str, Any]:
    for rel in EXIT_CRITERIA_CANDIDATES:
        f = project / rel
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace")
            has_number = bool(re.search(r"\d+(\.\d+)?\s*(%|分钟|min|小时|h|个|条)", text))
            return {"present": bool(text.strip()), "path": rel, "has_threshold_number": has_number,
                    "note": "" if has_number else "判据里没有可读的数字阈值，流水线读不了"}
    return {"present": False, "path": None, "has_threshold_number": False,
            "note": "没找到准出判据文件（%s）" % " / ".join(EXIT_CRITERIA_CANDIDATES)}


def probe_l2(project: Path) -> Dict[str, Any]:
    """L2 只看「有没有可用的 H 样本」，但缺口文案必须分清两种空。

    「没有 metrics.json」和「有 metrics.json 但 history 为空」的补救动作不同：
    前者是没接线，后者是接了线但每次测量都因骨架项缺失而 status!=ok、没落盘。
    把后者说成前者，会让人去重复已经做过的事，然后以为工具坏了。
    """
    empty_seen: Optional[str] = None
    for rel in (".csiv/metrics.json", "docs/metrics.json", ".csiv/度量.json"):
        p = project / rel
        doc = _read_json(p)
        hist = (doc or {}).get("history") if isinstance(doc, dict) else None
        if hist:
            ok = [h for h in hist if isinstance(h, dict) and h.get("H") is not None]
            if ok:
                return {"present": True, "samples": len(ok), "path": rel,
                        "latestH": (ok[-1] or {}).get("H"), "note": ""}
            return {"present": False, "samples": 0, "path": rel,
                    "note": "%s 有 history 但 H 全为 null" % rel}
        if isinstance(doc, dict) and doc.get("H") is not None:
            return {"present": True, "samples": 1, "path": rel,
                    "latestH": doc.get("H"), "note": "单次样例（%s），无历史趋势" % rel}
        if p.exists():
            empty_seen = rel if empty_seen is None else empty_seen
            if _json_state(p) == "corrupt":
                return {"present": False, "samples": 0, "path": rel, "corrupted": True,
                        "note": "%s 存在但解析失败（损坏）：按不可测处理，"
                                "先恢复 .bak 再谈历史，别当成「还没测量」" % rel}
    if empty_seen:
        return {"present": False, "samples": 0, "path": empty_seen,
                "note": "%s 存在但 history 为空：接线做了，测量还没成功落盘一次"
                        "（度量.py 只在 status=ok 时写历史，看它输出的缺口项）" % empty_seen}
    return {"present": False, "samples": 0,
            "note": "没有 .csiv/metrics.json（先跑 接线.py --apply，再跑 度量.py --write）"}


def probe_l3(project: Path) -> Dict[str, Any]:
    p3 = project / ".csiv" / "state.json"
    if _json_state(p3) == "corrupt":
        return {"present": False, "gate_mode": "corrupt", "corrupted": True,
                "note": ".csiv/state.json 损坏：档位未知，按未接线记账（不许猜成 alarm）"}
    st = _read_json(p3)
    if not isinstance(st, dict):
        return {"present": False, "gate_mode": "none",
                "note": "没有 .csiv/state.json（门禁未接线）"}
    mode = str(st.get("gate_mode") or "").lower()
    if mode not in ("alarm", "block"):
        return {"present": False, "gate_mode": "none",
                "note": "state.json 未记录 gate_mode（alarm|block），门禁强度不可判定"}
    hits = st.get("gate_hits")
    return {"present": True, "gate_mode": mode,
            "gate_hits": hits,
            "note": "" if hits is not None else "没有拦截统计，命中率无法评估"}


def probe_l4(project: Path) -> Dict[str, Any]:
    doc = _read_json(project / ".csiv" / "issues.json")
    items = (doc or {}).get("issues") if isinstance(doc, dict) else None
    if not items:
        return {"present": False, "closed": 0, "asseted": 0,
                "note": "没有 .csiv/issues.json（未跑 事后复盘.py）"}
    closed = [i for i in items if str(i.get("status")) == "closed"]
    pat = re.compile(r"用例|回归|规则|门禁|阈值|检查器")
    asseted = [i for i in closed if pat.search(str(i.get("resolution") or ""))]
    present = bool(asseted)
    return {"present": present, "closed": len(closed), "asseted": len(asseted),
            "note": "" if present else "没有已关闭且沉淀为用例/规则的问题"}


def level_from_layers(layers: Dict[str, Dict[str, Any]], adaptive: bool) -> str:
    l1, l2, l3, l4 = (layers[k]["present"] for k in ("L1", "L2", "L3", "L4"))
    if l1 and l2 and l3 and l4:
        return "M5" if adaptive else "M4"
    if l1 and l2 and l3:
        return "M3"
    if l1:
        return "M2"
    return "M1"


def apply_declare(layers: Dict[str, Dict[str, Any]], declare: Dict[str, Any]) -> Dict[str, Any]:
    """显式申报的层不计为「自动证据」，但也不许沉默缺席：申报项一律标注 source=declared。

    自动探测宁可判缺（缺了会提示下一步），因为「自称 M4」是定律 4 最典型的失效前兆。
    """
    for key in ("L1", "L2", "L3", "L4"):
        if key not in declare:
            continue
        val = declare[key]
        if key == "L3":
            mode = str(val).lower()
            if mode in ("alarm", "block"):
                layers[key] = {"present": True, "gate_mode": mode, "gate_hits": None,
                               "source": "declared", "note": "申报的门禁模式，无拦截统计"}
            continue
        if val in (True, "true"):
            layers[key] = dict(layers[key], present=True, source="declared",
                               note="申报存在，未自动核对")
        elif isinstance(val, str):
            layers[key] = dict(layers[key], present=True, source="declared", path=val,
                               note="申报路径 %s" % val)
    return layers


def projected_fit(level: str, mode: str) -> str:
    """若把门禁调到 mode，该成熟度下会长成什么样。

    必须按「请求的强度」算，不能拿「当前强度的适配」当结论：M1 项目当前没门禁，
    `gate_fit` 是「有效」（低强度对 M1 确实有效），但这不代表可以一步跳到 block——
    那是高对 M1 = 被绕过。接线与度量门都靠这个函数做定律 4 的前置判断。
    """
    return FIT[level][{"none": "低", "alarm": "中", "block": "高"}[mode]]


def threshold_discipline(project: Path) -> Dict[str, Any]:
    """阈值纪律：调整有没有依据、有没有被复核——这是 M4/M5 升档的**前提证据**，不是加分项。

    为什么要接进定级：M4 的判据原话是「按逃逸率调阈值」，但它只数了「有没有干预记录」。
    于是两份完全不同的项目会拿到同一个 M4：一份每次调整都写了依据、两周后复核过、
    放宽无效的回滚了；另一份「觉得太紧就松 5 个点」，没有依据、没人复核，放宽无效也没人管。
    前者是进化环在工作，后者是用调阈值给自己的红灯打麻药——两者不该同级。

    结论克制，只分五态：`absent`（没调过，不是错）/ `ok`（都复核且有效）/ `unreviewed`（还没到
    评价时间，升档证据不足但不判错）/ `pending-action`（已知无效未纠正，硬伤）/ `no-basis`
    （调整没写依据，违反「每次调整留档」）。
    """
    out: Dict[str, Any] = {"status": "absent", "adjusted": 0, "reviewed": 0,
                           "unreviewed": 0, "withoutBasis": 0, "pendingAction": [],
                           "note": "从未调整过阈值：按档位起点判，不构成升档证据也不构成问题"}
    try:
        tune_mod = importlib.util.spec_from_file_location(
            "csiv_调参_disc", Path(__file__).resolve().parent / "调参.py")
        tune = importlib.util.module_from_spec(tune_mod)
        tune_mod.loader.exec_module(tune)          # type: ignore[union-attr]
        log = tune._read_log(project)              # noqa: SLF001 - 同仓脚本共享同一份日志解析
        rev = tune.review_adjustments(project)
    except Exception as exc:                       # noqa: BLE001 - 定级不能因为复核失败而崩
        return dict(out, status="unknown", note="复核不可用：%s" % exc)

    # 重建记录是**元事件**：它证明「有人把值重新落盘」，不证明「又调了一次阈值」。
    # 数进分母会把 3 次调整算成 5 次（1.41.0 前就是这么算的），两档项目的「都复核过」永远不成立。
    real = [a for a in log if not a.get("_corrupt")
            and a.get("status") not in ("rollback", "rebuild")]
    # 已回滚 / 已被同档后一次调整取代的记录不算「现役调整」：数进分母会让「都复核过」永远不成立，
    # 而它们其实已经被处理掉了（处理掉不等于没处理）。
    # 注意：重建记录会为同一个 changedAt 产出 re-materialized 复核项，用 dict 覆盖会把它当成
    # 「这条调整已被处理」，所以这里跳过 re-materialized 的复核项，只看调整本身那条。
    by_at: Dict[Any, Any] = {}
    for r in (rev.get("reviews") or []):
        if r.get("status") == "re-materialized":
            continue
        by_at.setdefault(r.get("changedAt"), r.get("status"))
    real = [a for a in real if by_at.get(a.get("changedAt")) not in
            ("superseded", "rolled-back", "unreviewed-chain", "re-materialized")]
    chain = [r for r in (rev.get("reviews") or []) if r.get("status") == "unreviewed-chain"]
    churn = [r for r in (rev.get("reviews") or []) if r.get("status") == "state-churn"]
    recovered = [r for r in (rev.get("reviews") or []) if r.get("verdictJump")]
    rewound = 1 if isinstance(rev.get("observationRewind"), dict) else 0
    if not real:
        return out
    without = [a for a in real if not str(a.get("basis") or "").strip()]
    reviews = [r for r in (rev.get("reviews") or [])]
    pending = [r for r in reviews if r.get("status") in ("rollback-needed", "escalate")]
    inactive = [r for r in reviews if r.get("status") == "not-in-effect"]
    done = [r for r in reviews if r.get("status") in ("effective", "marginal")]
    waiting = [r for r in reviews if r.get("status") in ("not-due", "insufficient-post")]

    if without:
        status = "no-basis"
        note = ("%d 次调整没写依据：没有依据的调整两周后无法判断该保留还是回滚，"
                "等于把阈值当心情" % len(without))
    elif pending or inactive or churn or recovered or rewound:
        status = "pending-action"
        bits = []
        if pending:
            bits.append("%d 次已知无效的调整未纠正（%s）"
                        % (len(pending), "、".join(str(r.get("changedAt")) for r in pending[:3])))
        if inactive:
            bits.append("%d 次调整只有记录、没有生效（%s）"
                        % (len(inactive), "、".join(str(r.get("changedAt")) for r in inactive[:3])))
        if churn:
            bits.append("%d 次调整的状态被反复抹掉（%s）——有人在抢同一个文件"
                        % (len(churn), "、".join(str(r.get("changedAt")) for r in churn[:3])))
        if recovered:
            bits.append("%d 次复核结论在没有任何处置的情况下从坏变好（%s）——先查是谁改的，"
                        "这条不算数"
                        % (len(recovered), "、".join(str(r.get("changedAt")) for r in recovered[:3])))
        if rewound:
            bits.append("观测史被截短：所有结论都建立在更少的证据上——先补回历史")
        note = ("；".join(bits) + "：升档前必须先回滚/升级/重建，"
                "否则「按逃逸率调阈值」这句话没有兑现")
    elif real and len(done) == len(real) and all(r.get("status") == "effective" for r in done):
        status = "ok"
        note = "%d 次调整全部有依据、已复核且有效" % len(real)
    elif waiting or done:
        status = "unreviewed"
        note = ("%d 次调整里有 %d 次已复核、%d 次还没到评价时间：升档证据不足（不是错，是还没到）"
                % (len(real), len(done), len(waiting)))
    else:
        status = "unreviewed"
        note = "%d 次调整尚未复核" % len(real)

    if chain:
        # 链条漏洞是历史事实，补不回来（那两次调整已经发生）；所以不拦升档，但绝不能不出现在报告里——
        # 一条「链未验证」被静默吞掉，下一个 M4 就又是自己给自己发的。
        note_chain = "；另有 %d 次调整在复核窗口打开前就被取代（链未验证，补不回来但别再叠）" % len(chain)
    else:
        note_chain = ""
    note += note_chain

    return {"status": status, "adjusted": len(real), "reviewed": len(done),
            "unreviewed": len(waiting), "withoutBasis": len(without),
            "notInEffect": len(inactive), "unreviewedChain": len(chain), "churn": len(churn),
            "unexplainedRecovery": len(recovered), "observationRewind": rewound,
            "pendingAction": [r.get("changedAt")
                              for r in pending + inactive + churn + recovered], "note": note}


def assess(project: Path, declare: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    layers = {"L1": probe_l1(project), "L2": probe_l2(project),
              "L3": probe_l3(project), "L4": probe_l4(project)}
    if declare:
        layers = apply_declare(layers, declare)
    # 自适应证据：metrics 历史里出现过 ≥2 次阈值调整记录，或 H 跨越过档位边界
    doc = _read_json(project / ".csiv" / "metrics.json") or {}
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    tweaks = sum(1 for h in hist if (h.get("interventions") or "").strip())
    adaptive = tweaks >= 2
    level = level_from_layers(layers, adaptive)
    strength = layers["L3"]["gate_mode"]
    fit = projected_fit(level, strength)
    gaps = [{"layer": k, "note": v["note"]} for k, v in layers.items()
            if not v["present"] and v.get("note")]
    disc = threshold_discipline(project)
    # M4 的「按逃逸率调阈值」不是「调过阈值」，而是「调得有理、调完有评」。
    # 已知无效未纠正、或调整根本没写依据时，升档证据不成立——这不是扣分，是指标没兑现。
    blocked = disc["status"] in ("pending-action", "no-basis")
    next_step = {
        "M1": "先建 L1：写一页准出判据（数字阈值），其它都别急",
        "M2": "建 L2：跑 度量.py --write，让 H 可见",
        "M3": "接通 L4：缺陷强制 RCA，结论必须落到用例/规则/阈值",
        "M4": "上自适应：按逃逸率调阈值，Flaky 隔离区常态化",
        "M5": "保持：故障注入常态化，别让阈值僵化",
    }[level]
    if blocked:
        next_step = ("先处理阈值纪律（%s）：%s；再谈" % (disc["status"], disc["note"])) + next_step
    elif level in ("M4", "M5") and disc["status"] == "unreviewed":
        next_step = "把已做的阈值调整复核掉（调参.py --review）：升档证据里缺这一块。后接：" + next_step
    return {"project": str(project), "level": level, "level_name": LEVEL_NAME[level],
            "layers": layers, "gate_strength": strength, "gate_strength_name": GATE_NAME[strength],
            "gate_fit": fit, "gaps": gaps, "adaptiveEvidence": adaptive,
            "thresholdDiscipline": disc, "upgradeBlocked": blocked,
            "nextStep": next_step}


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="测试系统成熟度定级与门禁适配（定律 4）")
    ap.add_argument("project")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--declare", help="显式申报 JSON，如 {\"L1\":\"docs/准出判据.md\",\"L3\":\"alarm\"}")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在"}, ensure_ascii=False))
        return 2
    declare = None
    if args.declare:
        try:
            declare = json.loads(Path(args.declare).read_text(encoding="utf-8")) if Path(args.declare).is_file() else json.loads(args.declare)
        except (OSError, ValueError) as exc:
            print(json.dumps({"status": "error", "reason": "申报 JSON 不可解析: %s" % exc}, ensure_ascii=False))
            return 2
        if not isinstance(declare, dict):
            print(json.dumps({"status": "error", "reason": "申报必须是对象"}, ensure_ascii=False))
            return 2
    a = assess(project, declare)
    a["status"] = "ok" if a["gate_fit"] in ("有效", "偏松") else "gate-mismatch"
    if args.json:
        print(json.dumps(a, ensure_ascii=False))
    else:
        print("成熟度：%s（%s）  门禁强度：%s  适配：%s"
              % (a["level"], a["level_name"], a["gate_strength_name"], a["gate_fit"]))
        for k, v in a["layers"].items():
            print("  %s %s" % (k, "有" if v["present"] else "缺 —— " + str(v.get("note") or "")))
        if a["gaps"]:
            print("缺口：" + "；".join("%s %s" % (g["layer"], g["note"]) for g in a["gaps"]))
        print("下一步：" + a["nextStep"])
        print(json.dumps(a, ensure_ascii=False))
    return 0 if a["status"] == "ok" else 3


if __name__ == "__main__":
    sys.exit(main())
