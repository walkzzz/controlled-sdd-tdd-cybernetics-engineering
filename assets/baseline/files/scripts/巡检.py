#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""巡检：把四层证据汇总成一份周报，回答理论附录 B.2 的五问。

为什么需要它：内环（分钟—天）有 RGR 和门禁管着，外环（周—月）却一直是「想起来才看一眼」。
理论的稳定条件是 T_in ≪ T_out：外环必须**定期**跑、结果**落到同一份文件**，
否则复盘靠记忆、改口径没依据、M1 永远升不到 M3。巡检就是那个外环的固定动作：
一次跑完度量、成熟度、结构、闭环增值四项，输出 `.csiv/周报.md`。

五问（附录 B.2）能自动答的自动答，答不了的老实写「需人工」——
这比编一个「本周一切正常」有用得多。

用法：
    python3 scripts/巡检.py <项目根> [--risk b2b] [--layers 层级.json] [--print]
退出码：0 健康；3 有预警 / 不可测（不可确认即不算健康）；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _load(name: str):
    import importlib.util
    p = Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location("csiv_patrol_" + name.replace(".py", ""), p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_at(v: Any) -> Optional[float]:
    """把 'YYYY-MM-DDTHH:MM:SSZ' 之类解析成秒；解析不了返回 None（不猜时间）。"""
    if not isinstance(v, str) or len(v) < 10:
        return None
    import calendar
    s = v.strip().replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return float(calendar.timegm(time.strptime(s[:len("2026-12-25T00:00:00")], fmt)))
        except ValueError:
            continue
    return None


def outer_cadence(doc: Dict[str, Any]) -> Dict[str, Any]:
    """外环节奏：相邻两次度量的间隔（天）。理论 §4 要求 T_in ≪ T_out。"""
    stamps = [t for t in (_parse_at(h.get("at")) for h in (doc.get("history") or [])) if t]
    stamps.sort()
    if len(stamps) < 2:
        return {"days": None, "samples": len(stamps),
                "note": "少于两次带时间戳的度量，外环节奏不可测"}
    gaps = [(b - a) / 86400.0 for a, b in zip(stamps, stamps[1:])][-6:]
    gaps.sort()
    med = gaps[len(gaps) // 2]
    return {"days": round(med, 2), "samples": len(stamps),
            "note": "" if med <= 14 else "外环间隔 %.1f 天，超过两周：复盘已跟不上缺陷产生速度" % med}


SERIES = (("p", "通过率 p", "up"), ("c", "变更覆盖率 cΔ", "up"), ("d", "缺陷密度 d/千行", "down"),
          ("e", "逃逸率 e", "down"), ("tau", "MTTR τ/小时", "down"),
          ("tfb", "反馈时长 tfb/分钟", "down"), ("f", "Flaky 率 f", "down"))
LAYERS_CANDIDATES = (".csiv/layers.json", ".csiv/层级统计.json", "layers.json", "层级统计.json")


def build_trend(entries: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """按最近两个「带数值的」样本给每个分量判方向。

    为什么方向要单独算：H 是加权后的一个数，它涨了不等于每个分量都在好转——
    p 涨 0.05 可以掩盖 e 涨 0.03。周报里必须能看见「谁在拖后腿」，
    否则所有改善都会归结为一句「H 上升了」。
    只有 1 个样本时方向为 None（单点不可判趋势），不当成「持平」。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for key, label, good in SERIES:
        vals = [h.get(key) for h in entries if isinstance(h.get(key), (int, float))]
        now = vals[-1] if vals else None
        prev = vals[-2] if len(vals) > 1 else None
        direction, better = None, None
        if now is not None and prev is not None:
            if now > prev:
                direction = "up"
            elif now < prev:
                direction = "down"
            else:
                direction = "flat"
            if direction != "flat":
                better = (direction == "up") == (good == "up")
        out[key] = {"label": label, "now": now, "prev": prev,
                    "dir": direction, "better": better, "samples": len(vals)}
    return out


def find_layers_file(project: Path) -> Optional[Path]:
    for rel in LAYERS_CANDIDATES:
        p = project / rel
        if p.exists():
            return p
    return None


def inspect(project: Path, risk: str, layers_raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    mo, me = _load("成熟度.py"), _load("度量.py")
    mat = mo.assess(project)
    doc = me.load_history(project)
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict) and h.get("H") is not None]
    latest = hist[-1] if hist else None
    if latest is not None and not latest.get("band"):
        # 手写的 metrics 条目常常只有 H 没有 band：按理论阈值就地补，别让分级凭空消失。
        h = latest.get("H")
        if isinstance(h, (int, float)):
            latest = dict(latest, band=("healthy" if h >= me.BAND_HEALTHY else
                                        ("watch" if h >= me.BAND_WATCH else "alert")))
    loop = me.loop_value_rate(project)
    tweaks = sum(1 for h in (doc.get("history") or []) if isinstance(h, dict)
                 and str(h.get("interventions") or "").strip())

    structure: Dict[str, Any] = {"status": "unmeasured",
                                 "note": "没给 --layers 统计，形状无法判定（不猜）"}
    layers_source = None
    if layers_raw is None:
        found = find_layers_file(project)
        if found is not None:
            try:
                layers_raw = json.loads(found.read_text(encoding="utf-8"))
                layers_source = str(found)
            except (OSError, ValueError):
                layers_raw = None
    if layers_raw:
        se = _load("结构体检.py")
        structure = se.assess(se.parse(layers_raw))
        if layers_source:
            structure = dict(structure, source=layers_source)

    th = me.THRESHOLDS[risk]
    findings: List[Dict[str, str]] = []
    if latest is None:
        findings.append({"item": "状态向量不可测",
                         "detail": "metrics.json 没有 H 非 null 的样本：按 A1，不可观测不能算健康",
                         "basis": "A1"})
    else:
        if latest.get("band") == "alert":
            findings.append({"item": "H 低于预警线",
                             "detail": "H=%s < 0.10，本周不做新特性扩量" % latest.get("H"),
                             "basis": "定律 1 / 控制律①"})
        f = latest.get("f")
        if isinstance(f, (int, float)) and f > th["f"]:
            findings.append({"item": "Flaky 超阈",
                             "detail": "f=%.3f > %.3f，隔离区需限期清理" % (f, th["f"]),
                             "basis": "定律 5 信噪比"})
    if mat["gate_fit"] in ("被绕过", "流于形式", "形同虚设"):
        findings.append({"item": "门禁适配不成立",
                         "detail": "%s + %s = %s" % (mat["level"], mat["gate_strength_name"], mat["gate_fit"]),
                         "basis": "定律 4 门禁适配"})
    if structure.get("status") == "structure-suspect":
        findings.append({"item": "结构存疑",
                         "detail": "、".join(structure.get("failureModes") or []),
                         "basis": "定律 2 分层经济 / §8 失效模式"})
    if loop.get("rate") is not None and loop["rate"] < 0.5:
        findings.append({"item": "闭环增值偏低",
                         "detail": "已关闭 %d 条中仅 %d 条沉淀成用例/规则（%.2f）"
                                   % (loop["closed"], loop["asseted"], loop["rate"]),
                         "basis": "定律 7 闭环增值"})

    cad = outer_cadence(doc)
    if cad["days"] is not None:
        if cad["days"] > 14:
            findings.append({"item": "外环节奏过慢",
                             "detail": "相邻度量间隔中位 %.1f 天 > 14 天，T_out 太长，复盘基于陈旧数据"
                                       % cad["days"], "basis": "理论 §4.3 双环稳定条件"})
        tfb_min = (latest or {}).get("tfb")
        if isinstance(tfb_min, (int, float)) and cad["days"] > 0 and (tfb_min / 1440.0) >= cad["days"]:
            findings.append({"item": "双环倒置",
                             "detail": "内环 tfb=%.0f 分钟（%.2f 天）已不短于外环间隔 %.1f 天，"
                                       "等于每次巡检拿到的都是过期反馈"
                                       % (tfb_min, tfb_min / 1440.0, cad["days"]),
                             "basis": "理论 §4.3：要求 T_in ≪ T_out"})

    st = _load("成熟度.py")._read_json(project / ".csiv" / "state.json") or {}
    hits = st.get("gate_hits") if isinstance(st, dict) else None
    if (isinstance(st, dict) and str(st.get("gate_mode") or "").lower() == "block"
            and isinstance(hits, dict) and int(hits.get("blocked") or 0) == 0
            and len(hist) >= 2):
        findings.append({"item": "门禁虚设嫌疑",
                         "detail": "block 态已跑 %d 次度量但拦截数为 0：要么阈值宽到永不合格，"
                                   "要么每次都在合入前就被人绕过了——两种都让门禁变成装饰"
                                   % len(hist),
                         "basis": "定律 4 / §8 失效模式③"})

    f_value = (latest or {}).get("f")
    five = [
        {"q": "本周缺陷是否都已沉淀为回归用例？",
         "a": ("不可测：没有已关闭问题" if loop.get("rate") is None
               else "%.0f%%（%d/%d）" % (loop["rate"] * 100, loop["asseted"], loop["closed"])),
         "auto": loop.get("rate") is not None},
        {"q": "有无未完成 RCA 的 P0/P1？", "a": "需人工核对（无 RCA 数据源）", "auto": False},
        {"q": "用例变更是否伴随断言调整？",
         "a": ("不可测：未提供分层统计" if structure.get("status") == "unmeasured"
               else ("不可测：分层统计没填数（%s）" % (structure.get("reason") or "槽位为空")
                     if structure.get("status") == "insufficient-data"
                     else "断言密度 %s" % (structure.get("assertDensity")
                                           if structure.get("assertDensity") is not None else "—"))),
         "auto": structure.get("status") in ("ok", "structure-suspect")},
        {"q": "Flaky 隔离区是否超 5%？",
         "a": ("不可测：无 f 数据" if f_value is None else
               ("是（f=%.3f）" % f_value if f_value > th["f"] else "否（f=%.3f）" % f_value)),
         "auto": f_value is not None},
        {"q": "阈值/规范变更是否记录了依据？",
         "a": "%d 次带 interventions 的调整" % tweaks, "auto": True},
    ]

    entries = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    val_entries = [h for h in entries
                   if any(h.get(k) is not None for k, _, _ in SERIES)]
    trend = build_trend(val_entries)

    if latest is None:
        verdict = "insufficient-data"
    elif findings:
        verdict = "alert"
    else:
        verdict = "ok"
    return {"project": str(project), "at": utcnow(), "risk": risk, "verdict": verdict,
            "H": (latest or {}).get("H"), "band": (latest or {}).get("band"),
            "tfb": (latest or {}).get("tfb"), "samples": len(hist),
            "maturity": {"level": mat["level"], "gate_fit": mat["gate_fit"],
                         "gate_strength": mat["gate_strength"]},
            "gaps": mat.get("gaps") or [], "structure": structure, "loopValue": loop,
            "cadence": cad, "fiveQuestions": five, "findings": findings,
            "trend": trend, "layersSource": layers_source,
            "nextStep": mat.get("nextStep")}


def render(r: Dict[str, Any]) -> str:
    def yn(v):
        return {"ok": "健康", "alert": "预警", "insufficient-data": "不可测"}.get(v, v)

    L = ["# 项目周报 · %s" % (r["project"]), "",
         "- 巡检时间：%s" % r["at"], "- 风险档位：%s" % r["risk"],
         "- 结论：**%s**" % yn(r["verdict"]),
         "- 健康度 H：%s（%s，样本 %d 周）"
         % ("—" if r["H"] is None else r["H"], r["band"] or "无分级", r["samples"]), "",
         "## 四层与成熟度", "",
         "| 层 | 状态 | 缺口 |", "|---|---|---|"]
    for g in (r["gaps"] or []):
        L.append("| %s | 缺 | %s |" % (g["layer"], g["note"]))
    if not r["gaps"]:
        L.append("| L1–L4 | 齐 | 无 |")
    L += ["", "成熟度：**%s**；门禁适配：%s" % (r["maturity"]["level"], r["maturity"]["gate_fit"]), "",
          "## 结构（定律 2）", "",
          ("未提供分层统计，形状不判定。" if r["structure"].get("status") == "unmeasured" else
           ("分层统计已就位但没填数（%s）：形状不判定，回去把 count/minutes/asserts 填上。"
            % (r["structure"].get("reason") or "槽位为空")
            if r["structure"].get("status") == "insufficient-data" else
            "- 形状：%s（e2e %.0f%% / 单测 %.0f%%）\n- 断言密度：%s\n- 单测时长：%s"
            % (r["structure"]["shape"], r["structure"]["e2eShare"] * 100,
               r["structure"]["unitShare"] * 100,
               r["structure"].get("assertDensity"),
               ("未采集（测试框架只报整体耗时时，别拿总时长冒充单测时长）"
                if r["structure"].get("unitMinutes") is None
                else "%.1f 分钟" % r["structure"]["unitMinutes"])))), ""]

    # 状态向量趋势：H 涨了不等于每项都在好转，必须逐项看方向。
    def _fmt(v, key):
        if v is None:
            return "—"
        return ("%.3f" % v) if key in ("p", "c", "e", "f") else ("%.2f" % v)

    if r.get("layersSource"):
        L.insert(len(L) - 1, "（分层统计来源：%s）" % r["layersSource"])

    L += ["## 状态向量 S(t) 趋势（理论 §6.1）", "",
          "| 分量 | 本周 | 上周 | 方向 | 判读 |", "|---|---|---|---|---|"]
    arrow = {"up": "↑", "down": "↓", "flat": "→", None: "—"}
    for key, _label, good in SERIES:
        it = (r.get("trend") or {}).get(key) or {}
        now, prev, d_, better = it.get("now"), it.get("prev"), it.get("dir"), it.get("better")
        if it.get("samples", 0) == 0:
            judge = "不可测：无样本"
        elif d_ is None:
            judge = "单点不可判趋势"
        elif d_ == "flat":
            judge = "持平"
        else:
            judge = "变好" if better else "变差"
        L.append("| %s | %s | %s | %s | %s |"
                 % (it.get("label") or key, _fmt(now, key), _fmt(prev, key), arrow.get(d_, "—"), judge))
    bad = [it for k, it in (r.get("trend") or {}).items() if it.get("better") is False]
    L += ["", ("逐项看：%s 在变差（H 是加权值，单项恶化会被别的改善掩盖）。"
               % "、".join(i["label"] for i in bad)) if bad else
          "逐项看：无单项恶化（或样本不足，不可判）。"]

    L += ["", "## 闭环增值（定律 7）", "",
          "已关闭 %d 条，沉淀 %d 条，率 = %s。%s"
          % (r["loopValue"]["closed"], r["loopValue"]["asseted"],
             "—" if r["loopValue"].get("rate") is None else "%.2f" % r["loopValue"]["rate"],
             r["loopValue"].get("note") or ""), "",
          "## 双环节奏（§4.3）", "",
          ("外环间隔：—（%s）" % r["cadence"]["note"] if r["cadence"].get("days") is None
           else "外环间隔（中位）：%.1f 天；内环 tfb：%s；稳定条件 T_in ≪ T_out：%s"
                % (r["cadence"]["days"],
                   "—" if r.get("tfb") is None else "%.0f 分钟" % r["tfb"],
                   "成立" if not any(f["item"] in ("外环节奏过慢", "双环倒置") for f in r["findings"])
                   else "不成立")), "",
          "## 本周五问（附录 B.2）", ""]
    for q in r["fiveQuestions"]:
        L.append("- %s %s（%s）" % (q["q"], q["a"], "自动" if q["auto"] else "需人工"))
    L += ["", "## 已识别的偏差", ""]
    if r["findings"]:
        for f in r["findings"]:
            L.append("- **%s**：%s（依据 %s）" % (f["item"], f["detail"], f["basis"]))
    else:
        L.append("- 无。")
    L += ["", "## 下一步", "", r["nextStep"] or "—", "",
          "> 纪律：本报表里每个数字都要能下钻到构建/PR/缺陷单；算不出的写「不可测」，不填 0。", ""]
    return "\n".join(L)


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="外环巡检：四层证据汇总成周报（附录 B.2 五问）")
    ap.add_argument("project")
    ap.add_argument("--risk", default="b2b", choices=("internal", "b2b", "financial"))
    ap.add_argument("--layers", help="结构体检用的层级统计 JSON")
    ap.add_argument("--print", action="store_true", help="只打印，不写 .csiv/周报.md")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2
    layers_raw = None
    if args.layers:
        try:
            layers_raw = json.loads(Path(args.layers).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(json.dumps({"status": "error", "reason": "层级统计不可解析: %s" % exc}, ensure_ascii=False))
            return 2
    r = inspect(project, args.risk, layers_raw)
    text = render(r)
    if args.print:
        print(text)
    else:
        out = project / ".csiv" / "周报.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(json.dumps({k: r[k] for k in ("project", "at", "verdict", "H", "band", "samples")}
                         | {"report": str(out), "findings": len(r["findings"])},
                         ensure_ascii=False))
    return 0 if r["verdict"] == "ok" else 3


if __name__ == "__main__":
    sys.exit(main())
