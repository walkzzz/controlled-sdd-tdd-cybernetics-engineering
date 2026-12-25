#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""失效诊断：把理论第 8 章的六类失效模式做成一次可跑的体检。

理论 §8 给了六类病，但只有被代码检出过的病才算被管理：

| 失效模式 | 症状 | 检测依据 |
|---|---|---|
| ① 反馈断裂 | 做完不知道有没有用 | 无度量样本 / tfb 超阈 / 单测慢于 5 分钟 |
| ② 结构倒挂 | E2E 多、单测少 | `结构体检.py` 的形状判定 |
| ③ 门禁虚设 | 集体绕过、红灯无人管 | `state.json` 的 `gate_mode` 与 `gate_hits` |
| ④ 指标操纵 | 覆盖达标但缺陷频发 | p、cΔ 双高而 e 超阈（Goodhart） |
| ⑤ 噪声淹没 | 告警疲劳、红构建被忽略 | f（Flaky 率）超阈 |
| ⑥ 局部最优 | 单测全绿、集成崩溃 | 有单测但接口层与 E2E 层为零 |

三态是这条脚本的全部价值：**命中 / 未命中 / 不可测**。数据缺失时必须报「不可测」——
把「没测」显示成「未命中」，等于用沉默给系统发健康证。

用法：
    python3 scripts/失效诊断.py <项目根>                          # 人读
    python3 scripts/失效诊断.py <项目根> --layers 层级统计.json    # 带上分层口径
    python3 scripts/失效诊断.py <项目根> --json                    # 机器可读
退出码：0 无命中；3 有命中；2 数据不足（全部或多数不可测）/参数错误。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
MODES = ("①", "②", "③", "④", "⑤", "⑥")
NAMES = {"①": "反馈断裂", "②": "结构倒挂", "③": "门禁虚设",
         "④": "指标操纵", "⑤": "噪声淹没", "⑥": "局部最优"}
TREAT = {"①": "指标前后对比 / A-B 验证 / 反馈必须有人回应",
         "②": "补底层、削顶层、稳定用例（定律 2）",
         "③": "渐进收紧 + 豁免审计（定律 4）",
         "④": "多指标组合 + 逃逸率反向校准（Goodhart）",
         "⑤": "Flaky 隔离到 quarantine，限期修复（定律 5）",
         "⑥": "补契约测试 + 关键 E2E 主链路（定律 3）"}
SEVERE = ("③", "⑥")


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _load(name: str):
    """按文件路径加载同目录脚本（脚本名带中文，不依赖 sys.path 与 cwd）。"""
    spec = importlib.util.spec_from_file_location("csiv_" + name.replace(".py", ""), HERE / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _read_json(p: Path) -> Optional[Dict[str, Any]]:
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _latest(project: Path) -> Optional[Dict[str, Any]]:
    doc = _read_json(project / ".csiv" / "metrics.json") or {}
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    with_h = [h for h in hist if h.get("H") is not None]
    return with_h[-1] if with_h else None


LAYERS_CANDIDATES = (".csiv/layers.json", ".csiv/层级统计.json", "layers.json", "层级统计.json")


def find_layers(project: Path) -> Optional[Dict[str, Any]]:
    """没给 --layers 时自动找 .csiv/layers.json（与 巡检.py 同一套候选名）。

    每次让用户手传路径，实际上等于「默认不查形状」——②⑥ 就永远停在不可测。
    """
    for rel in LAYERS_CANDIDATES:
        p = project / rel
        if p.exists():
            return _read_json(p)
    return None


def diagnose(project: Path, layers: Optional[Dict[str, Any]] = None,
             risk: str = "internal", explicit_layers: bool = False) -> Dict[str, Any]:
    me = _load("度量.py")
    st = _load("结构体检.py")
    th = me.THRESHOLDS.get(risk) or me.THRESHOLDS["internal"]

    latest = _latest(project)
    state = _read_json(project / ".csiv" / "state.json") or {}
    hits = state.get("gate_hits") or {}
    mode = state.get("gate_mode")
    H = (latest or {}).get("H")
    v = (latest or {}).get("values") or {}
    samples = 0
    doc = _read_json(project / ".csiv" / "metrics.json") or {}
    samples = len([h for h in (doc.get("history") or []) if isinstance(h, dict)])

    found: Dict[str, Dict[str, Any]] = {}

    # ① 反馈断裂：没有度量样本，或者内/外环任一处慢到没人等结果。
    if samples == 0 and not layers:
        found["①"] = {"status": "unknown", "why": "没有任何度量样本，也没有分层统计：做完有没有用，无从判断"}
    else:
        why: List[str] = []
        tfb = v.get("tfb")
        if samples == 0:
            why.append("度量样本为 0：没有可对比的前后状态")
        if tfb is not None and tfb > th["tfb"]:
            why.append("tfb=%.0f min > 阈值 %.0f min" % (tfb, th["tfb"]))
        unit_min = None
        if layers:
            unit_min = st.parse(layers)["unit"]["minutes"]
            if unit_min is not None and unit_min > st.UNIT_SLOW_MIN:
                why.append("单测需 %.0f min > %.0f min，内环慢于「提交即知」"
                           % (unit_min, st.UNIT_SLOW_MIN))
        if why:
            found["①"] = {"status": "hit", "why": "；".join(why)}
        elif samples and (tfb is not None or unit_min is not None):
            found["①"] = {"status": "clear", "why": "有度量样本且内环时长在阈值内"}
        else:
            found["①"] = {"status": "unknown", "why": "tfb 与单测时长都缺：反馈速度不可测"}

    # ② 结构倒挂：直接复用结构体检的判定，避免两套口径。
    if not layers:
        found["②"] = {"status": "unknown", "why": "没有分层统计（--layers），形状无法判定"}
    else:
        r = st.assess(st.parse(layers))
        if r["status"] == "insufficient-data":
            found["②"] = {"status": "unknown", "why": r.get("reason") or "用例数缺失"}
        elif r.get("shape") == "倒挂":
            found["②"] = {"status": "hit",
                          "why": "e2e 占比 %.0f%%（观察线 %.0f%%）" % (r["e2eShare"] * 100, st.E2E_BAD * 100)}
        else:
            found["②"] = {"status": "clear",
                          "why": "形状 %s（e2e %.0f%%）" % (r.get("shape"), r["e2eShare"] * 100)}

    # ③ 门禁虚设：上了门禁却一次没拦过，或者报警从没被看见。
    if not mode:
        found["③"] = {"status": "unknown", "why": "没有 gate_mode：门禁尚未接入，无从谈「虚设」"}
    elif samples < 2:
        found["③"] = {"status": "unknown",
                      "why": "度量样本仅 %d 个：门禁还没来得及遇到任何一次判定，不能算「没拦住」" % samples}
    else:
        blocked = int(hits.get("blocked") or 0)
        alarmed = int(hits.get("alarmed") or 0)
        if mode == "block" and blocked == 0 and samples >= 2:
            found["③"] = {"status": "hit",
                          "why": "block 态、%d 个度量样本、0 次拦截：要么条件永远不触发，要么被人绕过" % samples}
        elif mode == "alarm" and H is not None and H < me.BAND_WATCH and alarmed == 0 and samples >= 2:
            found["③"] = {"status": "hit",
                          "why": "alarm 态、H=%.4f 已在预警线以下，却 0 次告警：告警没人看" % H}
        else:
            found["③"] = {"status": "clear",
                          "why": "门禁 %s 态，blocked=%d / alarmed=%d / passed=%s"
                                 % (mode, blocked, alarmed, hits.get("passed"))}

    # ④ 指标操纵：p、cΔ 都漂亮而 e 超阈，是最经典的 Goodhart 形态。
    p, c, e = v.get("p"), v.get("c"), v.get("e")
    if p is None or c is None or e is None:
        missing = [k for k in ("p", "c", "e") if v.get(k) is None]
        found["④"] = {"status": "unknown",
                      "why": "缺 %s：无法判断「指标好看」是真的还是用例假绿" % "、".join(missing)}
    else:
        gh = me.goodhart_check({"values": v}, risk)
        if gh["suspect_zombie_tests"]:
            found["④"] = {"status": "hit",
                          "why": "p=%.2f、cΔ=%.2f 双高而 e=%.3f > %.2f：按定律 3 先做变异测试" % (p, c, e, th["e"])}
        else:
            found["④"] = {"status": "clear", "why": "p=%.2f / cΔ=%.2f / e=%.3f，无 Goodhart 迹象" % (p, c, e)}

    # ⑤ 噪声淹没：Flaky 率是噪声的直接度量。
    f = v.get("f")
    if f is None:
        found["⑤"] = {"status": "unknown", "why": "没有 f（重跑记录）：噪声水平不可测"}
    elif f > th["f"]:
        found["⑤"] = {"status": "hit", "why": "f=%.3f > 阈值 %.3f：红灯太多，真红灯会被忽略" % (f, th["f"])}
    else:
        found["⑤"] = {"status": "clear", "why": "f=%.3f ≤ 阈值 %.3f" % (f, th["f"])}

    # ⑥ 局部最优：只有单测托底、没有接口/契约层，单测全绿也拦不住集成崩溃。
    if not layers:
        found["⑥"] = {"status": "unknown", "why": "没有分层统计（--layers），看不出是否缺集成层"}
    else:
        cts = st.parse(layers)
        unit = cts["unit"]["count"] or 0
        api = cts["api"]["count"] or 0
        e2e = cts["e2e"]["count"] or 0
        if unit == 0 and api == 0 and e2e == 0:
            # 三层全 0 = 没有数据，不是「三层都有」也不是「缺集成层」。
            found["⑥"] = {"status": "unknown",
                          "why": "分层统计里三层用例数全为空或 0：填了槽位但没填数，形状无从判断"}
        elif unit > 0 and api == 0 and e2e == 0:
            found["⑥"] = {"status": "hit",
                          "why": "单测 %d 条但接口层 0 条、E2E 0 条：只能证明「零件没坏」" % unit}
        elif unit == 0 and (api or e2e):
            found["⑥"] = {"status": "hit",
                          "why": "接口/E2E 有 %d 条但单测 0 条：只能证明「链路通」，定位不到零件" % (api + e2e)}
        else:
            found["⑥"] = {"status": "clear",
                          "why": "单测 %d / 接口 %d / E2E %d，三层都有" % (unit, api, e2e)}

    hit = [k for k in MODES if found[k]["status"] == "hit"]
    unknown = [k for k in MODES if found[k]["status"] == "unknown"]
    clear = [k for k in MODES if found[k]["status"] == "clear"]
    if hit:
        verdict = "hit"
    elif unknown:
        verdict = "insufficient-data"
    else:
        verdict = "ok"
    return {"project": str(project), "risk": risk, "verdict": verdict,
            "counts": {"hit": len(hit), "clear": len(clear), "unknown": len(unknown)},
            "found": {k: dict(found[k], name=NAMES[k], treat=TREAT[k]) for k in MODES},
            "severeHit": [k for k in hit if k in SEVERE],
            "samples": samples, "H": H, "gateMode": mode,
            "layersSource": "auto" if (layers and not explicit_layers) else ("arg" if explicit_layers else None)}


def render(r: Dict[str, Any]) -> str:
    lines = ["失效诊断（理论 §8 六类）· %s" % r["project"],
             "命中 %d / 未命中 %d / 不可测 %d" % (r["counts"]["hit"], r["counts"]["clear"],
                                                r["counts"]["unknown"])]
    mark = {"hit": "命中", "clear": "未命中", "unknown": "不可测"}
    for k in MODES:
        it = r["found"][k]
        lines.append("  %s %s %s —— %s" % (k, mark[it["status"]], it["name"], it["why"]))
        if it["status"] == "hit":
            lines.append("      对策：%s" % it["treat"])
    if r["verdict"] == "insufficient-data":
        lines.append("结论：数据不足，不能判定健康（不可测不等于未命中）")
    elif r["verdict"] == "hit":
        lines.append("结论：命中 %d 项%s" % (len([1 for k in MODES if r["found"][k]["status"] == "hit"]),
                                        "，其中阻断级 " + "、".join(r["severeHit"]) if r["severeHit"] else ""))
    else:
        lines.append("结论：六类均未命中")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="理论 §8 六类失效模式诊断")
    ap.add_argument("project", help="项目根目录")
    ap.add_argument("--layers", help="分层统计 JSON（同 结构体检.py 输入格式）")
    ap.add_argument("--risk", default="internal", choices=("internal", "b2b", "financial"))
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2
    layers = None
    if args.layers:
        layers = _read_json(Path(args.layers))
        if layers is None:
            print(json.dumps({"status": "error", "reason": "分层统计不可解析: %s" % args.layers},
                             ensure_ascii=False))
            return 2
    else:
        layers = find_layers(project)
    r = diagnose(project, layers, args.risk, explicit_layers=bool(args.layers))
    if args.json:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print(render(r))
        print(json.dumps(r, ensure_ascii=False))
    if r["verdict"] == "hit":
        return 3
    if r["verdict"] == "insufficient-data":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
