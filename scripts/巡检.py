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


def laws_table(latest: Optional[Dict[str, Any]], structure: Dict[str, Any],
               mat: Dict[str, Any], loop: Dict[str, Any], cad: Dict[str, Any],
               th: Dict[str, Any], mutation: Optional[Dict[str, Any]] = None,
               project: Optional[Path] = None) -> List[Dict[str, str]]:
    """七定律逐条体检：每条定律映射到一个可算的量，只允许四种结论。

    理论的七定律是判读工具，不是口号。这里最需要防的错是「定律总是对的，所以判成立」——
    那等于把不可观测悄悄记成健康（违背 A1）。因此除 `hold` 外只留三档：
    `violated`（有数据且不成立）、`edge`（有数据但落在边界带）、`unmeasured`（缺数据）。
    """
    laws: List[Dict[str, str]] = []

    def add(no: int, name: str, verdict: str, value: str, detail: str) -> None:
        laws.append({"no": str(no), "name": name, "verdict": verdict,
                     "value": value, "detail": detail})

    L = latest or {}

    # 定律 1：C ≈ C₀·e^(k·Δt)，k 取 0.12/天（理论 §5 图 5-1 同口径）。
    tfb = L.get("tfb")
    if not isinstance(tfb, (int, float)):
        add(1, "反馈延迟", "unmeasured", "Δt=—",
            "缺 tfb：没有一次「提交→红灯」的实测延迟，纠偏成本无法折算（不填 0）")
    else:
        days = float(tfb) / 1440.0
        cost = 2.718281828459045 ** (0.12 * days)
        verdict = "hold" if days <= 3.0 else ("edge" if days <= 10.0 else "violated")
        add(1, "反馈延迟", verdict, "Δt=%.2f 天，C≈%.1f×C₀" % (days, cost),
            "按 C=C₀·e^(0.12Δt) 折算：Δt≤3 天为优，超 10 天说明缺陷在途太久，"
            "该动的是左移/小批量/快构建，不是加人")

    # 定律 2：倒金字塔——e2e 占比是形状的主轴（>20% 判倒挂）。
    if structure.get("status") in ("ok", "structure-suspect") and structure.get("e2eShare") is not None:
        share = float(structure["e2eShare"])
        verdict = "hold" if share <= 0.10 else ("edge" if share <= 0.20 else "violated")
        add(2, "分层经济", verdict,
            "e2e %.0f%% / 单测 %.0f%%" % (share * 100, float(structure.get("unitShare") or 0) * 100),
            "单位缺陷发现成本随层级上升而陡增：底层多而快、顶层少而精；"
            ">20% 即倒挂，反馈速度与成本同时恶化")
    else:
        add(2, "分层经济", "unmeasured", "e2e=—",
            "分层统计缺失或未填数（%s）：形状不判定"
            % (structure.get("reason") or structure.get("note") or "无数据"))

    # 定律 3：覆盖率是下界约束（必要条件），充分性要看「用例会不会因错而红」。
    # 有变异得分 MS 时优先用它判充分性：MS 是唯一直接检验断言有效性的量，
    # 断言密度只是它的廉价代理（密度高但全是 assertTrue(True) 照样是僵尸用例）。
    c, ad = L.get("c"), structure.get("assertDensity")
    ms = (mutation or {}).get("MS")
    c_ok = isinstance(c, (int, float)) and float(c) >= th["c"]
    if not isinstance(c, (int, float)) and ad is None and ms is None:
        add(3, "覆盖必要不充分", "unmeasured", "cΔ=—，断言密度=—，MS=—",
            "既无变更覆盖率、也无断言密度与变异得分：必要与充分两侧都不可测")
    elif not isinstance(c, (int, float)):
        add(3, "覆盖必要不充分", "unmeasured",
            "cΔ=—，断言密度=%s，MS=%s" % (ad if ad is not None else "—",
                                          "%.2f" % ms if isinstance(ms, (int, float)) else "—"),
            "缺 cΔ：低覆盖必然高风险这条能查，但下界是否满足不知道，不判成立")
    elif not c_ok:
        add(3, "覆盖必要不充分", "violated", "cΔ=%.2f < %.2f" % (float(c), th["c"]),
            "覆盖率跌破档位下界，按理论这已是「必然蕴含高风险」，先补覆盖再谈其他")
    elif isinstance(ms, (int, float)):
        if ms >= 0.60:
            add(3, "覆盖必要不充分", "hold", "cΔ=%.2f，MS=%.2f" % (float(c), ms),
                "下界满足且变异得分达标：用例确实会因错误而失败（这是充分性的直接证据）")
        else:
            add(3, "覆盖必要不充分", "violated", "cΔ=%.2f，MS=%.2f < 0.60" % (float(c), ms),
                "覆盖率达标而变异得分不足：代码被跑到过，但注入语义错误后用例仍绿——"
                "断言没盯住，覆盖数是虚的（先补 survivors 的断言，别再堆覆盖率）")
    elif ad is None:
        add(3, "覆盖必要不充分", "edge", "cΔ=%.2f，断言密度=—" % float(c),
            "下界达标，但充分性（断言有效性）不可测：跑一次 `scripts/变异.py` 才能下结论，"
            "否则别据此放行")
    elif float(ad) < 1.0:
        add(3, "覆盖必要不充分", "violated", "cΔ=%.2f，断言密度=%.2f" % (float(c), float(ad)),
            "覆盖率达标而断言密度 <1：用例跑过但没断言，是「僵尸用例」，覆盖数是虚的")
    else:
        add(3, "覆盖必要不充分", "hold", "cΔ=%.2f，断言密度=%.2f" % (float(c), float(ad)),
            "下界满足且有断言支撑；充分性建议用 `scripts/变异.py` 直接验证（断言密度只是代理量）")

    # 定律 4：门禁强度 vs 成熟度，按当前强度的适配判（按请求强度投影在接线/度量门里做）。
    fit = mat.get("gate_fit")
    verdict = "hold" if fit in ("有效", "偏松") else ("unmeasured" if not fit else "violated")
    add(4, "门禁适配", verdict, "%s + %s = %s" % (mat.get("level"), mat.get("gate_strength_name"), fit),
        "门禁强度超过成熟度会被绕过而不是被执行；偏紧先降级为告警，"
        "偏松则按请求强度用 projected_fit 逐档收紧")

    # 定律 4 的后半段（门禁有效性）刻意**不**塞进七定律表：它是适配判断的补充证据，
    # 不是第 8 条定律。放进表里会被读者和「按定律号切段」的检查当成新定律（PAT-002 抓过），
    # 所以只落在周报的成熟度行与 JSON 的 gateEffect 字段里。

    # 定律 5：信噪比——f 是噪声的代理量。
    f = L.get("f")
    if not isinstance(f, (int, float)):
        add(5, "信噪比", "unmeasured", "f=—",
            "缺 Flaky 率：红灯是否可信无从判断，此时「通过」也不能当信号用")
    else:
        verdict = "hold" if float(f) <= th["f"] else "violated"
        add(5, "信噪比", verdict, "f=%.3f / 阈值 %.3f" % (float(f), th["f"]),
            "不稳定用例与重复反馈是噪声：噪声超标时决策质量按比例下降，先隔离再谈覆盖率")

    # 定律 6：逃逸率是召回的度量，不是「代码差」的度量。
    e = L.get("e")
    if not isinstance(e, (int, float)):
        add(6, "逃逸守恒", "unmeasured", "e=—",
            "缺逃逸率：召回能力不可测；此时任何「质量不错」的判断都没有证据")
    else:
        verdict = "hold" if float(e) <= th["e"] else "violated"
        detail = "逃逸率衡量测试系统对真实缺陷的召回：超标说明策略与门禁有盲区，不该只追责实现"
        if verdict == "hold" and isinstance(c, (int, float)) and float(c) >= th["c"] and float(e) > 0:
            detail += "；覆盖率已达标仍有逃逸，盲区在覆盖率维度之外（变异/风险分析）"
        add(6, "逃逸守恒", verdict, "e=%.3f / 阈值 %.3f" % (float(e), th["e"]), detail)

    # 定律 7：缺陷 → 用例 → 回归集 → 门禁，沉淀率是这个复利链条的斜率。
    rate = loop.get("rate")
    if rate is None:
        add(7, "闭环增值", "unmeasured", "沉淀率=—",
            "没有已关闭问题或缺沉淀字段（%s）：复利链条无从计算"
            % (loop.get("note") or "无已关闭项"))
    else:
        verdict = "hold" if float(rate) >= 0.5 else "violated"
        add(7, "闭环增值", verdict, "沉淀率=%.2f（%d/%d）" % (float(rate), loop.get("asseted", 0),
                                                          loop.get("closed", 0)),
            "每次缺陷沉淀为用例/门禁规则，系统能力才单调递增；只修不沉淀等于每次从零开始")

    return laws


def inspect(project: Path, risk: str, layers_raw: Optional[Dict[str, Any]] = None,
            no_drift_record: bool = False) -> Dict[str, Any]:
    mo, me = _load("成熟度.py"), _load("度量.py")
    gate_mod = _load("度量门.py")
    mat = mo.assess(project)
    eff = gate_mod.gate_effect(project)
    corrupt_note = None
    try:
        doc = me.load_history(project)
    except Exception as exc:  # MetricsCorrupted：损坏要报出来，但巡检本身不能崩
        doc = {"schema": 1, "history": []}
        corrupt_note = "metrics.json 损坏：%s" % exc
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

    # 隔离区（定律 5 的标准动作）：只有「隔离」没有「到期复查」时，隔离区会变成垃圾场，
    # 于是整套用例的红灯都不再可信。超期必须进偏差，不能只在文件里躺着。
    quar: Optional[Dict[str, Any]] = None
    try:
        quar = _load("隔离.py").check(project)
    except Exception:
        quar = None

    # 变异得分（定律 3 的充分性）：有就跑进体检，没有就写不可测——不猜。
    mutation: Optional[Dict[str, Any]] = None
    try:
        mp = project / ".csiv" / "变异.json"
        if mp.exists():
            mutation = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mutation = None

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
                         "detail": corrupt_note or
                                   "metrics.json 没有 H 非 null 的样本：按 A1，不可观测不能算健康",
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
    # 历史可复算：H 是数字，可能被手改、算错，或新旧权重混表。
    # 只有「数与证据不符」算硬偏差（必须红）；「没有 evidence」「权重换过」写进脚注——
    # 前者是历史遗留（旧版本就没存证据，每天报红只会训练人忽略红灯，定律 4），
    # 后者是口径变更提示。两者都写进周报，只是不当成「本周出了事」。
    history_note: List[str] = []
    hv: Dict[str, Any] = {}
    try:
        hv = me.verify_history(project)
    except Exception as exc:
        hv = {"status": "unverifiable", "note": "复算失败：%s" % exc, "mismatched": [],
              "unverifiable": [], "entries": 0, "weightDrift": []}
    if hv.get("status") == "mismatch":
        findings.append({"item": "历史 H 与证据不符",
                         "detail": "、".join("%s H=%s 复算=%s" % (
                             (x.get("week") or x.get("at")), x.get("H"), x.get("recomputed"))
                             for x in (hv.get("mismatched") or [])[:3]),
                         "basis": "A1 可观测才可控 / L2 证据必须可复算"})
    if hv.get("status") == "partial":
        history_note.append("%d/%d 条历史没有 evidence，只能当故事；"
                            "要可复算就从下一次 `度量.py --write` 起自动固化"
                            % (len(hv.get("unverifiable") or []), hv.get("entries")))
    if hv.get("weightDrift"):
        history_note.append("%d 条历史按旧权重复算（趋势断代）：跨条目比较需打标，"
                            "不是错误" % len(hv["weightDrift"]))
    if hv.get("caliberDrift"):
        history_note.append("%d 条历史的归一化标尺与当前 SCALE 不同（口径变更）"
                            % len(hv["caliberDrift"]))
    # 结构层（H vs band、周号重复、at 倒序）：判红的进偏差，仅提示的进脚注。
    st = hv.get("structure") or {}
    if st.get("bandMismatch"):
        findings.append({"item": "历史档位与 H 不符",
                         "detail": "、".join("%s H=%s 记录 %s 应为 %s" % (
                             (x.get("week") or x.get("at")), x.get("H"), x.get("band"),
                             x.get("expectedBand")) for x in st["bandMismatch"][:3]),
                         "basis": "A1 可观测才可控 / 改 H 必须重算档位"})
    if st.get("duplicateWeeks"):
        findings.append({"item": "历史周号重复记账",
                         "detail": "、".join("%s 记了 %d 次" % (x["week"], x["count"])
                                            for x in st["duplicateWeeks"][:3]),
                         "basis": "趋势判据（连续两周）依赖一周一条"})
    if st.get("orderIssues"):
        history_note.append("%d 处 at 倒序（latest 未必是最新周，门禁读的可能是旧条目）"
                            % len(st["orderIssues"]))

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

    if quar and quar.get("expired"):
        findings.append({"item": "隔离区超期",
                         "detail": "%d 条已过到期日（%s）：复查后要么修好移出，要么重新给期限"
                                   % (len(quar["expired"]),
                                      "、".join(str(e["id"]) for e in quar["expired"][:5])),
                         "basis": "定律 5 信噪比 / quarantine 限期"}
                        )
    if quar and quar.get("overShare"):
        findings.append({"item": "隔离面积过大",
                         "detail": "隔离 %d 条 / 用例 %d 条 = %.1f%% > 5%%：等于把门禁关掉"
                                   % (quar["count"], quar.get("totalTests") or 0, quar["share"] * 100),
                         "basis": "定律 5 / 附录 B.2 五问④"})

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
         "a": (("隔离 %d 条（超期 %d、临期 %d），占比 %s"
                % (quar["count"], len(quar.get("expired") or []), len(quar.get("expiringSoon") or []),
                   ("%.1f%%" % (quar["share"] * 100)) if quar.get("share") is not None else "未给用例总数"))
               if quar and quar.get("count") else
               ("不可测：无 f 数据" if f_value is None else
                ("是（f=%.3f）" % f_value if f_value > th["f"] else "否（f=%.3f）" % f_value))),
         "auto": bool(quar and quar.get("count")) or f_value is not None},
        {"q": "阈值/规范变更是否记录了依据？",
         "a": "%d 次带 interventions 的调整" % tweaks, "auto": True},
    ]

    # 阈值调整的复核（控制律③ 的闭环后半段）：没有人会记得每周手跑一次 `调参.py --review`，
    # 所以巡检主动问一句「上次调阈值到底管用没」。两类结论分开放：
    #   `rollback-needed` / `escalate` 进偏差（要动手）；`not-due` / `insufficient-post` / `marginal`
    # 进脚注——否则一调完就天天红，人就学会无视这一行，等于把复核也变成噪声。
    tune: Dict[str, Any] = {"status": "unavailable", "reviews": []}
    try:
        tune = _load("调参.py").review_adjustments(project, risk=risk)
    except Exception as exc:                     # noqa: BLE001 - 复核失败不能带崩巡检
        tune = {"status": "unavailable", "reason": str(exc), "reviews": []}
    # 多档全貌：本档判定只看本档（刻意的），但别档调过几次、是否还生效必须有人看得见。
    try:
        slots_ov = _load("调参.py").slots_overview(project)
    except Exception as exc:                     # noqa: BLE001
        slots_ov = {"status": "unavailable", "reason": str(exc), "slots": {}}
    # 观测落账：巡检是外环的心跳，由它记下「这一周看到的样子」。复核本身保持只读——
    # 让 `--review` 写盘会让「查一下」变成「改一下」，那是另一类事故（人不敢查了）。
    # 去重按天：人一天跑三次巡检不该算三次观测，否则「两种不同值」会被自己刷出来。
    drift_rec: List[Dict[str, Any]] = []
    if not no_drift_record:
        try:
            tune_mod = _load("调参.py")
            for rv in (tune.get("reviews") or []):
                ob = rv.get("observation")
                if isinstance(ob, dict) and ob.get("changedAt"):
                    drift_rec.append(dict(tune_mod.record_drift(project, ob),
                                          changedAt=ob.get("changedAt")))
            # 结论本身也要留史：不然「上周红、这周绿」在报告里看不见，
            # 而那里正是假绿最容易发生的位置（没处置，颜色自己变了）。
            drift_rec.append(dict(tune_mod.record_review(project, tune), kind="review"))
        except Exception as exc:                 # noqa: BLE001 - 记账失败不能带崩巡检
            drift_rec.append({"status": "error", "reason": str(exc)})
    for rk, sv in (slots_ov.get("slots") or {}).items():
        if rk != risk and (sv.get("adjusted") or 0) > 0 and not sv.get("inEffect"):
            history_note.append("阈值覆盖 · %s 档：调过 %d 次、最近 %s，但当前生效值不是它"
                                "（别档的事，不打断本档判定，先记账）"
                                % (rk, sv.get("adjusted"), sv.get("lastChangedAt")))
    for rv in (tune.get("reviews") or []):
        dims = rv.get("dims") or {}
        what = "、".join("%s=%.4f（新阈值 %.4f）" % (k, v.get("observed"), v.get("after"))
                         for k, v in dims.items() if v.get("status") == "failed") or "—"
        if rv.get("status") == "rollback-needed":
            findings.append({"item": "阈值放宽无效需回滚",
                             "detail": "%s 那次放宽后实测连新阈值都没守住（%s）："
                                       "`调参.py --review --rollback` 写回旧阈值"
                                       % (rv.get("changedAt"), what),
                             "basis": "控制律③：放宽无效即回滚（只调不评=开环）"})
        elif rv.get("status") == "escalate":
            findings.append({"item": "阈值收紧无效需升级",
                             "detail": "%s 那次收紧后实测仍在新阈值之外（%s）：阈值不是瓶颈，"
                                       "要停线/升级干预，回滚等于把问题盖回去" % (rv.get("changedAt"), what),
                             "basis": "控制律③：收紧无效升级，不许回滚"})
        elif rv.get("status") == "not-in-effect":
            findings.append({"item": "阈值调整未生效",
                             "detail": "%s 那次调整在日志里有、在生效值里没有（当前生效来自 %s）%s："
                                       "`调参.py --rebuild` 按日志重建生效值（保留原时间线），别手改 JSON"
                                       % (rv.get("changedAt"), rv.get("activeChangedAt") or "无任何生效槽",
                                          ("，这个错值已连续被看到 %s 天" % rv.get("persistedDays"))
                                          if rv.get("persistedDays") not in (None, 0, 0.0) else ""),
                             "basis": "控制律③：记录与生效状态必须一致（纸面调整不算调整）"})
        elif rv.get("status") == "state-churn":
            sn = rv.get("snapshot") or {}
            src = rv.get("source") or (["rebuild"] if (rv.get("rebuildCount") or 0) >= 2 else ["drift"])
            how = []
            if "rebuild" in src:
                how.append("被重建 %d 次" % (rv.get("rebuildCount") or 0))
            if "drift" in src:
                how.append("被连着几周看到 %d 种不同的生效值（没人跑过 --rebuild，它自己变的）"
                           % (rv.get("observedValues") or 0))
            sp = rv.get("suspects") or {}
            if sp.get("commit"):
                que = ("可疑写入者：提交 %s（%s，%s）"
                       % (sp["commit"].get("sha"), sp["commit"].get("author"),
                          sp["commit"].get("date"))) 
                if sp.get("dirty"):
                    que += "；工作区还有未提交改动——最可能是手改或脚本在写"
            elif sp.get("status") == "no-commit":
                que = "该文件从未被提交过，改动来自工作区（手改/脚本），看 mtime %s" % sp.get("mtime")
            else:
                que = (sp.get("note") or "取证不可用：只能看 mtime %s" % sp.get("mtime"))
            findings.append({"item": "阈值状态反复被改",
                             "detail": "%s 那次调整%s（差异维度：%s）：值被反复抹掉，"
                                       "说明有别的写入者在改同一个 .csiv/thresholds.json。"
                                       "%s。先查是谁在写（另一条流水线 --apply / 手改 / 分支合并 / git checkout），"
                                       "停掉再重建——否则每周都会重演"
                                       % (rv.get("changedAt"), "、".join(how),
                                          "、".join(sn.get("diffDims") or []) or "—", que),
                             "basis": "控制律③：同一处分歧复发=根因没除，不是检查不够"})
        elif rv.get("verdictJump"):
            jp = rv["verdictJump"]
            spv = (rv.get("recoverySuspects") or {}).get("note") or "取证不可用"
            findings.append({"item": "复核结论无处置地变好",
                             "detail": "%s 上次判 %s、这次判 %s，其间没有任何 rollback/rebuild/apply 记录："
                                       "这不是修好了，是没有证据证明是谁让它变绿的——要么有人手改了状态文件，"
                                       "要么观测被换了（绿是假的）。先查是谁改的，再谈这条调整算不算数。"
                                       "可疑写入者：%s"
                                       % (rv.get("changedAt"), jp.get("from"), jp.get("to"), spv),
                             "basis": "公理 2/3：颜色只能由证据改变，不能由文件改变"})
        elif rv.get("status") == "unreviewed-chain":
            findings.append({"item": "调整链未验证",
                             "detail": "%s 那次调整距下一次只隔 %s 天、其间 %d 周观测就被取代："
                                       "14 天复核窗口都没打开，这条从未被验证（调了又调=全靠感觉）；"
                                       "下次动阈值前先把它写进复盘，别再往上叠"
                                       % (rv.get("changedAt"), rv.get("gapDays"),
                                          rv.get("postWeeksBefore") or 0),
                             "basis": "控制律③：每次调整都要有两周后的实测结论"})
        elif rv.get("status") == "re-materialized":
            history_note.append("阈值调整 %s 是重建记录（按日志重新落成生效值），不算新调整"
                                % rv.get("changedAt"))
        elif rv.get("status") == "superseded":
            history_note.append("阈值调整 %s 已被同档 %s 取代：不评价（评价它等于建议退回旧结论）"
                                % (rv.get("changedAt"), rv.get("supersededBy")))
        elif rv.get("status") == "marginal":
            history_note.append("阈值调整 %s 判 marginal（实测落在新旧阈值之间）：站得住但余量被吃掉，"
                                "继续观察，别急着再动" % rv.get("changedAt"))
        elif rv.get("status") == "insufficient-post":
            history_note.append("阈值调整 %s 调整后观测 %s 周 < 2 周：暂不评价（不拿一周波动判生死）"
                                % (rv.get("changedAt"), rv.get("postWeeks")))
        elif rv.get("status") == "not-due":
            history_note.append("阈值调整 %s 距今 %.1f 天 < 14 天：复核未到期"
                                % (rv.get("changedAt"), float(rv.get("daysSince") or 0)))
        elif rv.get("status") == "log-corrupt":
            history_note.append("阈值调整日志有不可解析的行：这条调整无法复核，需手补")
    # 「调整没写依据」是硬伤且要人补，进偏差；已知无效（pending-action）已由上面两条覆盖。
    if (mat.get("thresholdDiscipline") or {}).get("status") == "no-basis":
        findings.append({"item": "阈值调整缺依据",
                         "detail": "%d 次调整没写 basis：没有依据的调整两周后无法判断该保留还是回滚，"
                                   "等于把阈值当心情（升档证据也不成立）"
                                   % ((mat.get("thresholdDiscipline") or {}).get("withoutBasis") or 0),
                         "basis": "附录 B.1：每次调整留档"})

    # 「观测史被截短」不是某一条调整的问题，而是**所有结论**的地基问题：证据少了，颜色自然好看。
    # 所以它单独成一条，不挂在某条调整下面。
    rew = tune.get("observationRewind")
    if isinstance(rew, dict) and rew:
        findings.append({"item": "观测史被截短",
                         "detail": rew.get("note") or "观测史变短：先补回历史，再谈结论",
                         "basis": "公理 2：测试只能证伪——证据变少时，任何「变好」都不可信"})
    entries = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    val_entries = [h for h in entries
                   if any(h.get(k) is not None for k, _, _ in SERIES)]
    trend = build_trend(val_entries)
    laws = laws_table(latest, structure, mat, loop, cad, th, mutation, project)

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
                         "gate_strength": mat["gate_strength"],
                         "thresholdDiscipline": (mat.get("thresholdDiscipline") or {}).get("status"),
                         "upgradeBlocked": mat.get("upgradeBlocked")},
            "gateEffect": {"status": eff.get("status"), "precision": eff.get("precision"),
                           "falsePositiveRate": eff.get("falsePositiveRate"),
                           "blocked": eff.get("blocked"), "reviewed": eff.get("reviewed"),
                           "upshiftReady": eff.get("upshiftReady"), "note": eff.get("note")},
            "gaps": mat.get("gaps") or [], "structure": structure, "loopValue": loop,
            "cadence": cad, "fiveQuestions": five, "findings": findings,
            "historyVerification": {"status": hv.get("status"),
                                    "entries": hv.get("entries"),
                                    "verified": hv.get("verified"),
                                    "notes": history_note},
            "tuneReview": {"status": tune.get("status"),
                           "reviews": [{k: v for k, v in rv.items() if k != "dims"}
                                       for rv in (tune.get("reviews") or [])],
                           "rollbackCandidates": tune.get("rollbackCandidates") or [],
                           "escalations": tune.get("escalations") or [],
                           "inactive": tune.get("inactive") or [],
                           "churns": tune.get("churns") or [],
                           "unreviewedChain": tune.get("unreviewedChain") or []},
            "thresholdSlots": {"status": slots_ov.get("status"),
                               "slotCount": slots_ov.get("slotCount"),
                               "slots": slots_ov.get("slots") or {}},
            "driftRecord": drift_rec,
            "laws": laws, "quarantine": quar, "mutation": mutation,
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
    ge = r.get("gateEffect") or {}
    eff_line = {"ok": "命中率 %.0f%%、误报 %.0f%%（复核 %d/%d，%s）"
                      % ((ge.get("precision") or 0) * 100, (ge.get("falsePositiveRate") or 0) * 100,
                         ge.get("reviewed") or 0, ge.get("blocked") or 0,
                         "可升档" if ge.get("upshiftReady") else "未达升档判据"),
                "small-sample": "复核样本不足（%d/%d），不给命中率结论"
                                % (ge.get("reviewed") or 0, ge.get("blocked") or 0),
                "insufficient-data": "从未拦截，命中率无分母"}.get(
                    ge.get("status"), "门禁统计不可用（%s）" % (ge.get("status") or "无"))
    L += ["", "成熟度：**%s**；门禁适配：%s；门禁有效性：%s"
          % (r["maturity"]["level"], r["maturity"]["gate_fit"], eff_line)]
    disc_status = r["maturity"].get("thresholdDiscipline")
    if disc_status:
        L[-1] += "；阈值纪律：%s%s" % (
            disc_status, "（**拦升档**）" if r["maturity"].get("upgradeBlocked") else "")
    tr = r.get("tuneReview") or {}
    tr_line = {"effective": "历史调整均有效（放宽没代价 / 收紧已见效）",
               "marginal": "有调整判 marginal：站得住但余量被吃掉，继续观察",
               "rollback-needed": "**有放宽无效的调整，需回滚**",
               "escalate": "**有收紧无效的调整，需停线/升级**",
               "not-in-effect": "**日志里的调整没在生效（状态丢失），需重建**",
               "chain-unverified": "**有调整在复核窗口打开前就被取代（链未验证）**",
               "state-churn": "**阈值状态被反复抹掉（有人在抢同一个文件），先查写入者**",
               "insufficient-post": "调整后观测不足两周，暂不评价",
               "not-due": "调整未满两周，复核未到期",
               "no-adjustments": "从未调整过阈值（按档位起点判）",
               "unavailable": "无法复核（%s）" % (tr.get("status") or "无")}.get(
                   tr.get("status"), "复核状态未知（%s）" % (tr.get("status") or "无"))
    slots_ov_r = r.get("thresholdSlots") or {}
    parts = []
    for rk, sv in sorted((slots_ov_r.get("slots") or {}).items()):
        if not (sv.get("adjusted") or sv.get("hasSlot")):
            parts.append("%s 未调过" % rk)
        else:
            parts.append("%s 调过 %d 次（最近 %s，%s）"
                         % (rk, sv.get("adjusted") or 0,
                            (sv.get("lastChangedAt") or "—")[:10],
                            "生效" if sv.get("inEffect") else "**未生效**"))
    L += ["阈值调整复核：%s" % tr_line,
          "阈值覆盖：%s" % ("；".join(parts) if parts else "本项目没有任何档位的调整"),
          "",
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

    L += ["", "## 七定律体检（理论 §5）", "",
          "| 定律 | 实测 | 结论 |", "|---|---|---|"]
    vword = {"hold": "成立", "edge": "边界", "violated": "不成立", "unmeasured": "不可测"}
    for law in r.get("laws") or []:
        L.append("| %s %s | %s | **%s** |" % (law["no"], law["name"], law["value"],
                                              vword.get(law["verdict"], law["verdict"])))
    bad_laws = [w for w in (r.get("laws") or []) if w["verdict"] == "violated"]
    unk_laws = [w for w in (r.get("laws") or []) if w["verdict"] == "unmeasured"]
    L += ["", ("不成立 %d 条（%s）、不可测 %d 条（%s）——**不可测不是成立**。"
               % (len(bad_laws), "、".join("定律 " + w["no"] for w in bad_laws) or "无",
                  len(unk_laws), "、".join("定律 " + w["no"] for w in unk_laws) or "无"))
          if (bad_laws or unk_laws) else "七条定律均有数据支撑且成立。"]
    if unk_laws:
        L += [""]
        for w in unk_laws:
            L.append("- 定律 %s %s 不可测：%s" % (w["no"], w["name"], w["detail"]))

    L += ["", "## 隔离区（定律 5）", ""]
    quar = r.get("quarantine")
    if not quar or not quar.get("count"):
        L.append("无隔离条目（`.csiv/quarantine.json` 不存在或为空）。flaky 治不过来时用 "
                 "`scripts/隔离.py --add ... --days N --reason ...` 登记，带到期日才算「先别管它」。")
    else:
        L.append("隔离 %d 条；超期 %d、临期（%d 天内）%d%s。"
                 % (quar["count"], len(quar.get("expired") or []), 3,
                    len(quar.get("expiringSoon") or []),
                    ("；占比 %.1f%%（用例 %d）" % (quar["share"] * 100, quar.get("totalTests") or 0))
                    if quar.get("share") is not None else ""))
        if quar.get("expired"):
            L.append("")
            L.append("超期条目：" + "、".join("%s（晚 %d 天）" % (e["id"], e["daysLate"])
                                              for e in quar["expired"][:8]))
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
    hvn = (r.get("historyVerification") or {}).get("notes") or []
    if hvn:
        L += ["", "### 证据完整性（提示，不计偏差）", ""]
        L += ["- " + n for n in hvn]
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
    ap.add_argument("--no-drift-record", action="store_true",
                    help="这次巡检不往 .csiv/threshold-drift.jsonl 记观测（纯读模式，判据仍用已有台账）")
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
    r = inspect(project, args.risk, layers_raw, no_drift_record=args.no_drift_record)
    text = render(r)
    if args.print:
        print(text)
    else:
        out = project / ".csiv" / "周报.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(json.dumps({k: r[k] for k in ("project", "at", "verdict", "H", "band", "samples")}
                         | {"report": str(out), "findings": len(r["findings"]),
                            "lawsBroken": [w["no"] for w in r["laws"] if w["verdict"] == "violated"],
                            "lawsUnmeasured": [w["no"] for w in r["laws"] if w["verdict"] == "unmeasured"]},
                         ensure_ascii=False))
    return 0 if r["verdict"] == "ok" else 3


if __name__ == "__main__":
    sys.exit(main())
