#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""度量门：把 L2 观测接到 L3 决策上，让定律 4 从「建议」变成「拒绝执行」。

为什么需要它：`度量.py` 算得出 H，`成熟度.py` 判得出适配，但 `gate.sh` 两者都不读。
观测层再准，只要决策层不消费它，系统就停在 M2——理论第 3 章说的「结构倒挂」：
标准写着、数字算着、门禁照旧放行，三条线互不相交。

本脚本做三件事：
1. **消费观测**：读 `.csiv/metrics.json` 最新 H，按 `gate_mode` 决定告警还是拦截。
2. **执行定律 4**：请求 `block`（高强度）但成熟度适配不是「有效」时，**拒绝上强度**并退出 4。
   门禁强度超成熟度必被绕过；让它先跑两周告警、攒够证据，比挂一条没人看的红规则强。
3. **回流观测**：把命中/拦截/误报计数写回 `.csiv/state.json` 的 `gate_hits`，
   让 `成熟度.py` 的 L3 有拦截统计可查（否则「命中率无法评估」永远挂在缺口里）。

缺数据不放行：H 为 null（`insufficient-data`）时，`block` 态一律拦截——
A1 说的是不可观测即不可控，观测不到就当没通过，不能用「没测」换「通过」。

用法：
    python3 scripts/度量门.py <项目根>                 # 按 state.json 的 gate_mode 判定
    python3 scripts/度量门.py <项目根> --mode alarm     # 强制告警态（观察期）
    python3 scripts/度量门.py <项目根> --mode block --strict-fit
    python3 scripts/度量门.py <项目根> --no-record      # 不改 state.json（试算）
退出码：0 放行；3 拦截（block 命中）；4 定律 4 拒绝上强度；2 参数/项目错误。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

BAND_WATCH = 0.10


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _load(name: str):
    import importlib.util
    p = Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location("csiv_mg_" + name.replace(".py", ""), p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _read_json(p: Path) -> Optional[Any]:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _json_state(p: Path) -> str:
    """区分「文件不存在」与「文件存在但坏了」。

    2026-12-25 混沌实测：`.csiv/state.json` 被写成半截 JSON 时，`gate_mode` 读出 ""，
    主流程走 `status=no-gate` 并 **退出 0** —— 门禁凭空消失，而且理由是「项目未接线」，
    读者会去接线而不是修文件。损坏必须显式化，按「不可测」处理，绝不当「没配置」。
    """
    if not p.exists():
        return "missing"
    try:
        json.loads(p.read_text(encoding="utf-8"))
        return "ok"
    except (OSError, ValueError):
        return "corrupt"


def latest_metrics(project: Path) -> Dict[str, Any]:
    p = project / ".csiv" / "metrics.json"
    if _json_state(p) == "corrupt":
        return {"H": None, "band": None, "samples": 0, "corrupted": True,
                "note": "metrics.json 损坏（解析失败）：按不可测处理，不许当成「还没有测量」"}
    doc = _read_json(p) or {}
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    measured = [h for h in hist if h.get("H") is not None]
    if not measured:
        return {"H": None, "band": None, "samples": 0,
                "note": "metrics.json 里没有 H 非 null 的测量（先跑 度量.py --write）"}
    cur = measured[-1]
    return {"H": cur.get("H"), "band": cur.get("band"), "samples": len(measured),
            "at": cur.get("at"), "week": cur.get("week"), "note": ""}


def gate_mode(project: Path) -> str:
    st = _read_json(project / ".csiv" / "state.json") or {}
    mode = str((st or {}).get("gate_mode") or "").lower()
    return mode if mode in ("alarm", "block") else ""


def decide(H: Optional[float], mode: str) -> Dict[str, Any]:
    """纯函数：给 H 与门禁模式，判放行还是拦截。分开写是为了能被用例直接测。"""
    if H is None:
        return {"verdict": "block" if mode == "block" else "alarm",
                "reason": "H 不可测（insufficient-data）：观测不到不等于通过，block 态按未通过处理"}
    if H < BAND_WATCH:
        return {"verdict": "block" if mode == "block" else "alarm",
                "reason": "H=%.4f < %.2f 预警线" % (H, BAND_WATCH)}
    return {"verdict": "pass", "reason": "H=%.4f ≥ %.2f" % (H, BAND_WATCH)}


def _write_json_atomic(p: Path, obj: Any) -> None:
    """原子写 + 留 `.bak`。

    门禁自己也会写 `state.json`（`gate_hits` 回流）。这里的风险比指标更硬：写坏之后
    `gate_mode` 读不出来，按 v1.29 的口径整条门禁判 `corrupt-state` 直接拦死——
    **门禁把自己写坏，然后把自己锁死**。所以既要原子写，也要能从 `.bak` 恢复。
    """
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    if p.exists():
        try:
            (p.parent / (p.name + ".bak")).write_bytes(p.read_bytes())
        except OSError:
            pass
    tmp = p.parent / (p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(str(tmp), str(p))


def record_hits(project: Path, verdict: str, mode: str, reason: str, refused: bool) -> None:
    p = project / ".csiv" / "state.json"
    st = _read_json(p)
    if not isinstance(st, dict):
        # 损坏时不覆盖：原件是唯一证据，覆盖掉就再也查不出档位原来是什么。
        # 交给调用方先 `--repair-state`（从 .bak 恢复）或人工处理。
        raise StateCorrupted("state.json 损坏，拒绝写回 gate_hits（否则档位证据丢失）")
    hits = st.get("gate_hits")
    if not isinstance(hits, dict):
        hits = {}
    for k in ("blocked", "alarmed", "passed", "refused_block", "truePositive", "falsePositive"):
        hits.setdefault(k, 0)
    if refused:
        hits["refused_block"] += 1
    elif verdict == "block":
        hits["blocked"] += 1
    elif verdict == "alarm":
        hits["alarmed"] += 1
    else:
        hits["passed"] += 1
    st["gate_hits"] = hits
    st["gate_mode"] = mode or st.get("gate_mode")
    st["last_gate"] = {"at": _now(), "verdict": verdict, "mode": mode, "reason": reason}
    _write_json_atomic(p, st)


def repair_state(project: Path) -> Dict[str, Any]:
    """从 `.bak` 恢复 `state.json`；没有备份就拒绝编一份。

    编一份等于用「默认 alarm」顶替「原来是 block」，把闸门悄悄调松——这正是 v1.29 修掉的
    那个 bug 的另一种写法。所以优先级只有两条：能恢复就恢复，不能恢复就明确报「手工决定」。
    """
    p = project / ".csiv" / "state.json"
    bak = project / ".csiv" / "state.json.bak"
    broken = _json_state(p) == "corrupt"
    if not broken:
        return {"status": "nothing-to-repair", "state": str(p),
                "note": "state.json 可解析，无需恢复"}
    if _json_state(bak) != "ok":
        return {"status": "no-backup", "state": str(p), "backup": str(bak),
                "note": "没有可用的 .bak：请人工确认 gate_mode 原值后再写 state.json；"
                        "脚本不替你猜档位（猜成 alarm 等于偷偷调松闸门）"}
    data = json.loads(bak.read_text(encoding="utf-8"))
    os.replace(str(bak), str(p))
    return {"status": "repaired", "state": str(p), "restoredFrom": str(bak),
            "gate_mode": (data or {}).get("gate_mode"),
            "gate_hits": (data or {}).get("gate_hits")}


class StateCorrupted(Exception):
    """`state.json` 损坏：既不能当「未接线」放行，也不能被静默覆盖。"""


# 定律 4 的升档判据（理论 §7.2）：block 要站得住，得有人工复核过的命中率与误报率。
MIN_REVIEW_SAMPLES = 5
MIN_PRECISION = 0.5      # 拦截里至少一半是真问题
MAX_FALSE_POSITIVE = 0.2  # 误报不超过 20%


def gate_effect(project: Path) -> Dict[str, Any]:
    """门禁有效性：用「拦截 + 人工复核」算命中率/误报率，而不是只看拦了几次。

    坑在哪：`gate_hits.blocked` 只说明拦过，不说明拦对。一个 100% 误报的门禁
    拦得越多越糟——两个星期后所有人都会绕过它（定律 4）。所以命中率的分母必须是
    **人工复核过的拦截**（`--review tp|fp`），不是拦截总数。

    三条不许：
      - 没有拦截 → `insufficient-data`（一次没拦过，谈不上命中率，更谈不上「门禁有效」）；
      - 复核样本 < 5 → `small-sample`，只报计数不给结论（3 次里蒙对 2 次不是 67%）；
      - 复核没做完就报精度 → 只算已复核部分，并明确写「未复核 n 条」。
    """
    p = project / ".csiv" / "state.json"
    if _json_state(p) == "corrupt":
        return {"status": "corrupt-state",
                "note": "state.json 损坏：命中率不可算；先 --repair-state 再从备份恢复"}
    st = _read_json(p)
    if not isinstance(st, dict):
        return {"status": "no-state", "note": "没有可解析的 state.json：门禁未接线或已损坏"}
    hits = st.get("gate_hits") if isinstance(st.get("gate_hits"), dict) else {}
    blocked = int(hits.get("blocked") or 0)
    alarmed = int(hits.get("alarmed") or 0)
    passed = int(hits.get("passed") or 0)
    refused = int(hits.get("refused_block") or 0)
    reviews = [r for r in (st.get("gate_reviews") or []) if isinstance(r, dict)]
    tp = sum(1 for r in reviews if r.get("judgement") == "true-positive")
    fp = sum(1 for r in reviews if r.get("judgement") == "false-positive")
    source = "reviews"
    if not reviews:
        # 兼容手写/旧版 state.json：只有计数没有明细时按计数算，并标明来源（计数无法查重，
        # 也就无法排除重复复核，所以只在明细缺失时兜底）。
        tp, fp = int(hits.get("truePositive") or 0), int(hits.get("falsePositive") or 0)
        source = "counters" if (tp or fp) else "none"
    reviewed = tp + fp
    base = {"blocked": blocked, "alarmed": alarmed, "passed": passed,
            "refused_block": refused, "reviewed": reviewed,
            "truePositive": tp, "falsePositive": fp, "reviewSource": source,
            "unreviewed": max(blocked - reviewed, 0),
            "mode": str(st.get("gate_mode") or "").lower() or None,
            "samples": reviewed}
    if blocked == 0:
        return dict(base, status="insufficient-data", precision=None, falsePositiveRate=None,
                    note="从未拦截过：命中率无分母。先按告警态跑，别急着说门禁有效")
    if reviewed < MIN_REVIEW_SAMPLES:
        return dict(base, status="small-sample", precision=None, falsePositiveRate=None,
                    note="复核样本 %d < %d：只报计数不给结论（蒙对几次不是命中率）"
                         % (reviewed, MIN_REVIEW_SAMPLES))
    precision = round(tp / reviewed, 4)
    fpr = round(fp / reviewed, 4)
    ok = precision >= MIN_PRECISION and fpr <= MAX_FALSE_POSITIVE
    return dict(base, status="ok", precision=precision, falsePositiveRate=fpr,
                upshiftReady=bool(ok),
                note=("命中率 %.0f%%、误报 %.0f%%：达到升档判据（≥50%% / ≤20%%）"
                      % (precision * 100, fpr * 100)) if ok else
                     ("命中率 %.0f%%、误报 %.0f%%：**未达升档判据**（≥50%% / ≤20%%），"
                      "block 会被绕过" % (precision * 100, fpr * 100)))


def review_gate(project: Path, judgement: str, note: str) -> Dict[str, Any]:
    """给最近一次拦截做人工复核。只认最新那条，且不许重复复核。

    不许重复的理由：复核计数直接进命中率，重复记一次等于人为抬高精度
    （「同一次误报点两次」就把 50% 抬到 67%）。
    """
    p = project / ".csiv" / "state.json"
    st = _read_json(p)
    if not isinstance(st, dict):
        return {"status": "no-state",
                "note": "没有可解析的 state.json：先接线（接线.py）或修好（--repair-state）"}
    last = st.get("last_gate") if isinstance(st.get("last_gate"), dict) else {}
    if last.get("verdict") != "block":
        return {"status": "nothing-to-review",
                "note": "最近一次判定不是拦截（verdict=%s）：误报/命中只能记在拦截上"
                        % (last.get("verdict") or "无")}
    reviews = [r for r in (st.get("gate_reviews") or []) if isinstance(r, dict)]
    key = last.get("at")
    if any(r.get("at") == key for r in reviews):
        return {"status": "already-reviewed", "at": key,
                "note": "这条拦截已经复核过：重复记会人为抬高命中率"}
    reviews.append({"at": key, "mode": last.get("mode"), "judgement": judgement,
                    "note": note or ""})
    st["gate_reviews"] = reviews[-200:]
    hits = st.get("gate_hits") if isinstance(st.get("gate_hits"), dict) else {}
    key2 = "truePositive" if judgement == "true-positive" else "falsePositive"
    hits[key2] = int(hits.get(key2) or 0) + 1
    st["gate_hits"] = hits
    _write_json_atomic(p, st)
    return {"status": "recorded", "at": key, "judgement": judgement,
            "truePositive": hits.get("truePositive", 0),
            "falsePositive": hits.get("falsePositive", 0),
            "note": note or ""}


def _now() -> str:
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def main(argv: Optional[list] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="度量门：L2 观测接 L3 决策，并执行定律 4")
    ap.add_argument("project")
    ap.add_argument("--mode", choices=("auto", "alarm", "block"), default="auto",
                    help="auto=读 .csiv/state.json 的 gate_mode；显式指定则覆盖")
    ap.add_argument("--strict-fit", action="store_true",
                    help="定律 4 硬校验：block 前必须 成熟度.gate_fit=有效，否则退出 4")
    ap.add_argument("--no-record", action="store_true", help="不写回 state.json（试算）")
    ap.add_argument("--repair-state", action="store_true",
                    help="state.json 损坏时从 .bak 恢复；没有 .bak 则拒绝（不替人猜档位）")
    ap.add_argument("--effect", action="store_true",
                    help="只读：按拦截 + 人工复核算命中率/误报率，判是否达到升档判据")
    ap.add_argument("--review", choices=("tp", "fp"),
                    help="给最近一次拦截做人工复核：tp=真问题、fp=误报（喂命中率）")
    ap.add_argument("--note", default="", help="--review 的复核说明（为什么判它误报）")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2

    if args.effect:
        eff = gate_effect(project)
        print(json.dumps(eff, ensure_ascii=False))
        return 0 if eff["status"] in ("ok", "small-sample", "insufficient-data", "no-state") else 2

    if args.review:
        judgement = "true-positive" if args.review == "tp" else "false-positive"
        rep = review_gate(project, judgement, args.note)
        print(json.dumps(rep, ensure_ascii=False))
        return 0 if rep["status"] == "recorded" else 2

    if args.repair_state:
        rep = repair_state(project)
        print(json.dumps(rep, ensure_ascii=False))
        # nothing-to-repair / repaired 算过；no-backup 是「需要人决定」，退 2 并给出理由。
        return 2 if rep["status"] == "no-backup" else 0

    state_path = project / ".csiv" / "state.json"
    if args.mode == "auto" and _json_state(state_path) == "corrupt":
        # 损坏不许降档：block 态的项目如果 state.json 坏了，按 no-gate 放行等于把闸门拆了。
        print(json.dumps({"status": "corrupt-state", "verdict": "block", "mode": None,
                          "reason": "state.json 损坏（解析失败）：无法确认门禁档位，按 draft 处理，不放行",
                          "recover": ("从备份恢复：python3 scripts/度量门.py <项目根> --repair-state"
                                      if _json_state(state_path.parent / "state.json.bak") == "ok"
                                      else "无 .bak：人工确认 gate_mode 原值后再写 state.json"),
                          "hint": "修好再跑；别删了重建成 alarm——那等于把闸门调松"},
                         ensure_ascii=False))
        return 3

    mode = gate_mode(project) if args.mode == "auto" else args.mode
    if not mode:
        print(json.dumps({"status": "no-gate",
                          "reason": "项目未接线门禁：.csiv/state.json 没有 gate_mode，或 --mode 未指定",
                          "hint": "先在 state.json 写 {\"gate_mode\": \"alarm\"}，跑两周告警再考虑 block"},
                         ensure_ascii=False))
        return 0

    mat = latest_metrics(project)
    d = decide(mat["H"], mode)

    fit: Dict[str, Any] = {}
    if args.strict_fit or mode == "block":
        mo = _load("成熟度.py")
        a = mo.assess(project)
        fit = {"level": a["level"], "gate_fit": a["gate_fit"],
               "projectedFit": mo.projected_fit(a["level"], mode)}
        if mode == "block" and fit["projectedFit"] != "有效":
            proj = fit["projectedFit"]
            out = {"status": "refused-by-maturity", "mode": mode, "H": mat["H"],
                   "level": a["level"], "gate_fit": a["gate_fit"], "projectedFit": proj,
                   "reason": "定律 4：门禁强度超过成熟度必被绕过（%s 上 block = %s）"
                             % (a["level"], a["gate_fit"]),
                   "nextStep": "先按告警态跑，命中率 ≥ 50%% 且误报 ≤ 20%% 再升阻断；缺口：%s"
                               % ("；".join(g["note"] for g in a["gaps"]) or "见 成熟度.py")}
            if not args.no_record:
                try:
                    record_hits(project, "refused", mode, str(out["reason"]), True)
                except StateCorrupted as exc:
                    out["recordFailed"] = str(exc)
            print(json.dumps(out, ensure_ascii=False))
            return 4

    result = {"status": "ok", "mode": mode, "verdict": d["verdict"], "reason": d["reason"],
              "H": mat["H"], "band": mat["band"], "samples": mat["samples"],
              "metricsNote": mat["note"], "metricsCorrupted": bool(mat.get("corrupted")),
              "maturity": fit or None,
              "recorded": not args.no_record}
    if not args.no_record:
        # 记账失败不改判决：判决是当场的结论，计数是回流统计。但必须报出来——
        # 「静默没记上」会让命中率永远是 0，然后有人据此说「门禁没人被拦，说明没风险」。
        try:
            record_hits(project, d["verdict"], mode, d["reason"], False)
        except StateCorrupted as exc:
            result["recorded"] = False
            result["recordFailed"] = str(exc)
    print(json.dumps(result, ensure_ascii=False))
    if d["verdict"] == "block":
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
