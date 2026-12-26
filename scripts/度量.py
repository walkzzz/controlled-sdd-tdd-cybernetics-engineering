#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""度量：把测试系统理论第 6/11 章落成可执行的状态向量与健康度计算。

理论口径（`references/system-theory.md`）：
    S(t) = (p, cΔ, d, e, τ, tfb, f)
    p̂=p, ĉ=cΔ, d̂=min(d/10,1), ê=min(e/0.20,1), τ̂=min(τ/72,1), t̂=min(tfb/60,1), f̂=min(f/0.05,1)
    H = 0.15·p̂ + 0.25·ĉ − 0.15·d̂ − 0.25·ê − 0.10·τ̂ − 0.05·t̂ − 0.05·f̂
    分级：H ≥ 0.18 健康；0.10 ≤ H < 0.18 观察；H < 0.10 预警。

两条纪律是本脚本存在的理由（都来自真实翻车）：
1. **缺失不等于 0**。`cΔ` 拿不到时按 0 算，H 会从 0.3791 掉到 0.15（cann.mbt 台账 ISS-…-8e573ea8），
   从此预警线永远红，人也就再也不看它。缺数据只能「沿用最近有效值并标注 carriedFrom」，
   没有历史值就 `H=null` + `status=insufficient-data`。
2. **口径不同源就不许比**。cΔ 的分母必须与覆盖率工具的排除面一致，
   否则「发布提交被判硬约束失败」这类假红会反复发生（台账 ISS-…-5eddeeac）。

用法：
    python3 scripts/度量.py <项目根> --input m.json            # 只算
    python3 scripts/度量.py <项目根> --input m.json --write    # 追加进 .csiv/metrics.json
    python3 scripts/度量.py <项目根> --report                  # 由 metrics.json 出周报
    python3 scripts/度量.py <项目根> --input m.json --derive-c --derive-d --derive-tau --derive-tfb
        # 四个派生入口：cΔ 来自 diff∩覆盖率、d 来自台账÷源码千行、τ 来自 at/closed_at、
        # tfb 来自 采集.py 的产物（只认「提交 → 结论性反馈」口径，样本 <3 不进 H）
退出码：0 正常；3 预警（H < 0.10）或缺数据；2 参数/输入错误。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---- 理论常量：改这里等于改口径，必须同时改 references/system-theory.md ----
W = {"p": 0.15, "c": 0.25, "d": 0.15, "e": 0.25, "tau": 0.10, "tfb": 0.05, "f": 0.05}
SCALE = {"d": 10.0, "e": 0.20, "tau": 72.0, "tfb": 60.0, "f": 0.05}
BAND_HEALTHY, BAND_WATCH = 0.18, 0.10

# 附录 B.1 阈值建议（按风险类型）
THRESHOLDS = {
    "internal": {"name": "内部工具 / 低风险", "c": 0.60, "e": 0.15, "tfb": 15.0, "f": 0.05},
    "b2b": {"name": "B2B SaaS / 中风险", "c": 0.80, "e": 0.08, "tfb": 10.0, "f": 0.02},
    "financial": {"name": "金融 / 基础设施 / 高风险", "c": 0.90, "e": 0.03, "tfb": 5.0, "f": 0.01},
}

ALIASES = {
    "p": ("p", "pass_rate", "passRate", "通过率"),
    "c": ("c", "cdelta", "c_delta", "cΔ", "diff_coverage", "diffCoverage", "变更覆盖率"),
    "d": ("d", "defect_density", "defectDensity", "缺陷密度"),
    "e": ("e", "escape_rate", "escapeRate", "逃逸率"),
    "tau": ("tau", "τ", "mttr", "MTTR", "修复时长"),
    "tfb": ("tfb", "feedback_minutes", "feedbackMinutes", "反馈时长"),
    "f": ("f", "flaky_rate", "flakyRate", "Flaky率", "不稳定用例率"),
}

LABELS = {"p": "通过率 p", "c": "变更覆盖率 cΔ", "d": "缺陷密度 d/千行",
          "e": "逃逸率 e", "tau": "MTTR τ/小时", "tfb": "反馈时长 tfb/分钟",
          "f": "Flaky 率 f"}


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def utcnow() -> str:
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def pick(raw: Dict[str, Any], key: str) -> Optional[float]:
    """按别名取值；显式 None / 空串 / 'n/a' 都算「没有数据」，不当 0。"""
    for alias in ALIASES[key]:
        if alias in raw:
            v = raw[alias]
            if v is None:
                return None
            if isinstance(v, bool):
                continue
            if isinstance(v, str):
                s = v.strip().lower()
                if s in ("", "na", "n/a", "null", "none", "-", "—"):
                    return None
                try:
                    return float(s.rstrip("%")) / (100.0 if s.endswith("%") else 1.0)
                except ValueError:
                    return None
            if isinstance(v, (int, float)):
                # 百分数口径容错：通过率/覆盖率/逃逸率/FLAKY 写 96 表示 96%
                if key in ("p", "c", "e", "f") and float(v) > 1.0:
                    return float(v) / 100.0
                return float(v)
    return None


def norm(key: str, v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    if key in ("p", "c"):
        return max(0.0, min(1.0, v))
    return max(0.0, min(1.0, v / SCALE[key]))


def compute(raw: Dict[str, Any], carried: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """算 H 与分级。`carried` 是最近一次有效测量，只在缺项时沿用并标注。"""
    carried = carried or {}
    values: Dict[str, Optional[float]] = {k: pick(raw, k) for k in W}
    used: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []
    for k in W:
        v = values[k]
        if v is None and carried.get(k) is not None:
            v = float(carried[k])
            used[k] = {"value": v, "carriedFrom": carried.get("week") or carried.get("at") or "previous"}
        elif v is None:
            missing.append(k)
        values[k] = v
    if any(k in missing for k in ("p", "c", "e")):
        # p 通过率、cΔ 变更覆盖率、e 逃逸率是 H 的三个骨架项：缺任一项，H 不成立。
        # cΔ 必须算骨架——它权重 0.25 与 e 并列，是「改动被验证了多少」的唯一直接信号；
        # 少了它还按剩余项归一化，等于「没测覆盖率」反而更容易得到健康结论。
        return {"status": "insufficient-data", "H": None, "missing": missing,
                "values": values, "carried": used,
                "hint": "补 p（通过率）、cΔ（变更覆盖率）与 e（逃逸率）后再算；"
                        "理论 11.4：不把「无数据」填成 0，也不许少一项就重新归一化"}
    total_w = sum(W[k] for k in W if values[k] is not None)
    H = 0.0
    for k in W:
        w = W[k]
        if values[k] is None:
            continue  # 权重按可用项重新归一，避免变相把缺失当 0
        nv = norm(k, values[k])
        sign = 1.0 if k in ("p", "c") else -1.0
        H += sign * (w / total_w) * (nv or 0.0)
    band = "healthy" if H >= BAND_HEALTHY else ("watch" if H >= BAND_WATCH else "alert")
    return {"status": "ok", "H": round(H, 4), "band": band, "values": values,
            "missing": missing, "carried": used, "weightRenormalized": total_w < 1.0,
            "weightsUsed": {k: round(W[k] / total_w, 4) for k in W if values[k] is not None}}


_THRESHOLD_OVERRIDE: Dict[str, float] = {}


def active_thresholds(risk: str) -> Dict[str, float]:
    """当前生效阈值 = 理论起点（附录 B.1）+ 本项目已落盘的调整（`.csiv/thresholds.json`）。

    为什么要有覆盖：理论说「阈值是起点不是终点」，但如果调整只写在文档里，脚本仍按
    起点判，那「调过阈值」就是一句空话——红还是那样红，绿还是那样绿。覆盖表让调整真的生效，
    同时保留 `THRESHOLDS` 作为档位起点（换档位时旧覆盖不沿用，见 load_threshold_overrides）。
    """
    base = dict(THRESHOLDS[risk])
    base.update({k: float(v) for k, v in _THRESHOLD_OVERRIDE.items() if k in base})
    return base


def threshold_slots(doc: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """状态文件里的「按档位分开的覆盖槽」：`byRisk` 是 schema 2 的正本，schema 1 用顶层当单槽。

    为什么必须分槽：schema 1 只有一个槽，写 fin 就把 b2b 的调整**整块抹掉**——而抹掉是静默的：
    日志里还留着「b2b 调过」，实际却按理论起点判。这种「记录说调了、生效值不是它」的分歧
    正是本 Skill 最该抓的一类失效，不能由自己制造。
    """
    slots = doc.get("byRisk")
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(slots, dict):
        out = {str(k): v for k, v in slots.items() if isinstance(v, dict)}
    if not out and str(doc.get("risk") or "") and isinstance(doc.get("thresholds"), dict):
        out = {str(doc["risk"]): {k: doc.get(k) for k in
                                  ("thresholds", "before", "changedAt", "basis", "status")}}
    return out


def threshold_slot(doc: Dict[str, Any], risk: str) -> Optional[Dict[str, Any]]:
    """取本档的覆盖槽；没有就是没有——绝不拿别档的槽顶上来。"""
    return threshold_slots(doc).get(str(risk))


def load_threshold_overrides(project: Path, risk: str) -> Dict[str, Any]:
    """读 `.csiv/thresholds.json` 并把**本档**的覆盖灌进模块级 `_THRESHOLD_OVERRIDE`。

    换档位（`--risk` 变了）时**不沿用**旧覆盖：金融档的阈值套到内部工具上是两回事，
    沿用的后果是「看着更严」而实际放行了本该拦的改动。缺文件/坏文件都不算错（还没调过）。
    schema 2 的 `byRisk` 让各档各占一格，换档不再销毁别档的调整（见 threshold_slots）。
    """
    global _THRESHOLD_OVERRIDE
    _THRESHOLD_OVERRIDE = {}
    p = project / ".csiv" / "thresholds.json"
    if not p.exists():
        return {"status": "absent"}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"status": "corrupt", "reason": str(exc),
                "note": "thresholds.json 不可解析：按理论起点判，先修好它"}
    if not isinstance(d, dict):
        return {"status": "corrupt", "reason": "顶层不是对象"}
    slots = threshold_slots(d)
    slot = slots.get(str(risk))
    if slot is None:
        if slots:
            return {"status": "risk-mismatch", "fileRisk": sorted(slots), "risk": risk,
                    "note": "覆盖表里没有本档的槽：不沿用别档的值，按本档起点判"}
        return {"status": "absent"}
    vals = slot.get("thresholds") if isinstance(slot.get("thresholds"), dict) else {}
    _THRESHOLD_OVERRIDE = {k: float(v) for k, v in vals.items()
                           if k in THRESHOLDS[risk] and isinstance(v, (int, float))}
    return {"status": "applied", "risk": risk, "thresholds": dict(_THRESHOLD_OVERRIDE),
            "changedAt": slot.get("changedAt"), "basis": slot.get("basis"),
            "slots": sorted(slots)}


def control_actions(m: Dict[str, Any], risk: str) -> List[Dict[str, str]]:
    """第 7.1 节控制律：只看观测到的偏差，给出带依据的动作。"""
    th = active_thresholds(risk)
    v, acts = m["values"], []
    e, c, tfb, f = v.get("e"), v.get("c"), v.get("tfb"), v.get("f")

    def add(cond: bool, action: str, basis: str) -> None:
        if cond:
            acts.append({"action": action, "basis": basis})

    add(e is not None and e > th["e"],
        "提高 cΔ 阈值 + 增加集成层用例 + 对逃逸缺陷启动 RCA",
        "控制律①（定律 6 逃逸守恒）：e=%.3f > 阈值 %.2f" % (e or 0, th["e"]))
    add(c is not None and c < th["c"],
        "补变更分支的断言用例，而不是刷全量历史覆盖率",
        "控制律②（定律 3）：cΔ=%.2f < 阈值 %.2f" % (c or 0, th["c"]))
    add(tfb is not None and tfb > th["tfb"],
        "分层执行：单测秒级、接口回归合入级、E2E 夜间；拆小流水线",
        "控制律④（定律 1 反馈延迟）：tfb=%.0f min > 阈值 %.0f" % (tfb or 0, th["tfb"]))
    add(f is not None and f > th["f"],
        "Flaky 用例隔离到 quarantine 区并限期修复，超 5% 冻结新增 E2E",
        "控制律⑤（定律 5 信噪比）：f=%.3f > 阈值 %.3f" % (f or 0, th["f"]))
    if m.get("band") == "alert":
        acts.append({"action": "本周不做新特性扩量，先按上式收紧；两周后再评估",
                     "basis": "H=%.4f < %.2f 预警线" % (m["H"], BAND_WATCH)})
    if not acts:
        acts.append({"action": "维持现状，阈值不动（连续两周 H 上升才允许小幅放宽）",
                     "basis": "全部指标在阈值内，H=%.4f" % (m["H"] or 0)})
    return acts


def goodhart_check(m: Dict[str, Any], risk: str) -> Dict[str, Any]:
    """覆盖率与通过率都很漂亮、逃逸率却偏高 → 疑似「只执行不断言」的僵尸用例。"""
    th = active_thresholds(risk)
    p, c, e = m["values"].get("p"), m["values"].get("c"), m["values"].get("e")
    suspect = (p is not None and p >= 0.95 and c is not None and c >= th["c"]
               and e is not None and e > th["e"])
    return {"suspect_zombie_tests": bool(suspect),
            "note": ("p、cΔ 双高而 e 超阈值：按定律 3，先抽样变异测试验断言有效性（MS ≥ 60%），"
                     "再谈提高覆盖率") if suspect else "无 Goodhart 迹象"}


PHASE_TOKENS = {
    "pre-release": "pre", "pre_release": "pre", "prerelease": "pre", "pre": "pre",
    "post-release": "post", "post_release": "post", "postrelease": "post", "post": "post",
}
# e 的分母覆盖率下限。低于它只给参考值 ePartial，不让它进 H——
# 「38 条里 5 条可判」算出来的 e 不是观测值，是抽样噪声。
MIN_E_COVERAGE = 0.8


def _ledger_rows(project: Path) -> Optional[List[Dict[str, Any]]]:
    """读台账：优先 issues.json（度量侧），没有就用 issues.jsonl。"""
    p = project / ".csiv" / "issues.json"
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, dict):
            return [i for i in (data.get("issues") or []) if isinstance(i, dict)]
        if isinstance(data, list):
            return [i for i in data if isinstance(i, dict)]
        return None
    jl = project / ".csiv" / "issues.jsonl"
    if not jl.exists():
        return None
    rows: List[Dict[str, Any]] = []
    try:
        for line in jl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    except (OSError, ValueError):
        return None
    return rows


def phase_of(row: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """一条问题的发现阶段：返回 (phase, source)。

    phase ∈ {"pre", "post", None}；source ∈ {"found_phase", "found_at", "misplaced", "none"}。
    `misplaced` 指 found_at 里放的是时间戳——那是发现时间，不是发现阶段，
    它既不能当 post，也绝不能当 pre（v1.25 前就是把它当 pre 吞进分母，e 恒为 0）。
    """
    ph = str(row.get("found_phase") or "").strip().lower()
    if ph:
        return PHASE_TOKENS.get(ph), "found_phase"
    raw = str(row.get("found_at") or "").strip().lower()
    if not raw:
        return None, "none"
    if raw in PHASE_TOKENS:
        return PHASE_TOKENS[raw], "found_at"
    return None, "misplaced"


def derive_escape_rate(project: Path) -> Dict[str, Any]:
    """从台账推逃逸率 e（上线后发现 ÷ 已标注发现阶段），只认可解释的口径。

    为什么必须显式：台账里的 `stage` 是流程阶段（INIT/VERIFY/RELEASE），不是「上线前/后」。
    拿 RELEASE 当「上线后发现」算出一个漂亮的 e，是最典型的口径窜改（理论 §11.4 统计纪律）。

    覆盖不足时给 ePartial 而不是 e：**参考值可以看，但不许驱动 H**。
    没有可判条目就老实说「不可测」，并指出去补哪个字段。
    """
    rows = _ledger_rows(project)
    if rows is None:
        return {"e": None, "note": "没有可解析的 .csiv/issues.json 或 .csiv/issues.jsonl，无法推 e"}
    total = len(rows)
    if not total:
        return {"e": None, "total": 0, "tagged": 0, "coverage": 0.0,
                "note": "台账为空：e 不可测（空台账不是零逃逸）"}
    counts = {"pre": 0, "post": 0}
    misplaced, no_phase = [], []
    legacy_field = 0
    for r in rows:
        phase, source = phase_of(r)
        if phase:
            counts[phase] += 1
            if source == "found_at":
                legacy_field += 1
            continue
        (misplaced if source == "misplaced" else no_phase).append(str(r.get("id") or "")[:40])
    tagged = counts["pre"] + counts["post"]
    coverage = tagged / total
    base = {"total": total, "tagged": tagged, "coverage": round(coverage, 4),
            "preRelease": counts["pre"], "postRelease": counts["post"],
            "misplacedTimeInFoundAt": len(misplaced),
            "noPhase": len(no_phase), "legacyPhaseInFoundAt": legacy_field}
    hint = ("补法：新条目用 CSIV_FOUND_AT=pre-release|post-release 记录，"
            "历史条目在 补字段.py --template 生成的表里填 found_phase")
    if not tagged:
        note = ("台账 %d 条里没有一条带可判的发现阶段（found_phase 为空、found_at 也不是阶段标签）："
                "e 不可测，不许拿 stage 顶替" % total)
        if misplaced:
            note += ("；另有 %d 条的 found_at 里放的是时间戳——时间是发现时刻，不是发现阶段，"
                     "既不当 post 也不当 pre" % len(misplaced))
        return dict(base, e=None, note=note + "。" + hint)
    partial = round(counts["post"] / tagged, 4)
    if coverage < MIN_E_COVERAGE:
        return dict(base, e=None, ePartial=partial,
                    note="可判 %d/%d 条（覆盖 %.0f%% < %.0f%%）：e 只给参考值 %.4f，不进 H。%s"
                         % (tagged, total, coverage * 100, MIN_E_COVERAGE * 100, partial, hint))
    return dict(base, e=partial,
                note="" if tagged == total else "%d 条未标发现阶段，未计入分母" % (total - tagged))


def _git_exe() -> Optional[str]:
    """找到 git：先 PATH，再找 Windows 的默认安装位置。

    subprocess 不继承「刚才在 shell 里临时加的 PATH」——脚本被别的东西调用时（CI、其它脚本、
    双击运行）常常找不到 git，于是 diff 与代码行数双双失败，最后表现为「cΔ/d 不可测」。
    这类失败最容易被误读成「项目没数据」，所以必须自己找一遍。
    """
    import shutil
    found = shutil.which("git")
    if found:
        return found
    for cand in (r"C:\Program Files\Git\cmd\git.exe",
                 r"C:\Program Files (x86)\Git\cmd\git.exe",
                 "/usr/bin/git", "/usr/local/bin/git", "/opt/homebrew/bin/git"):
        if Path(cand).exists():
            return cand
    return None


COVERAGE_CANDIDATES = (".csiv/coverage.json", "coverage.json",
                       "coverage/coverage.json", "htmlcov/coverage.json",
                       ".csiv/coverage.xml", "coverage.xml", "cobertura.xml",
                       "target/site/cobertura.xml")


def _find_coverage(project: Path) -> Optional[Path]:
    for rel in COVERAGE_CANDIDATES:
        p = project / rel
        if p.exists():
            return p
    return None


def _unquote_c(name: str) -> str:
    """解开 git 的 C 风格引号路径（`"b/\\346\\226\\207.md"`）。

    git 默认对非 ASCII 路径做 quotepath 转义，不还原的话中文文件名会被当成「另一个文件」，
    在 files 明细里变成一串八进制——报告能读，但没人愿意读。
    """
    if not (len(name) >= 2 and name.startswith('"') and name.endswith('"')):
        return name
    body = name[1:-1]
    out = bytearray()
    i = 0
    simple = {'n': 10, 't': 9, 'r': 13, '"': 34, '\\': 92, 'a': 7, 'b': 8, 'f': 12, 'v': 11}
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt.isdigit() and i + 3 < len(body):
                try:
                    out.append(int(body[i + 1:i + 4], 8) & 0xFF)
                    i += 4
                    continue
                except ValueError:
                    pass
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _parse_changed_lines(diff_text: str) -> Dict[str, set]:
    """从 unified diff 取「新侧被改动的行号」。只看 @@ 头，不依赖 +/- 逐行状态。

    为什么只算新增侧：cΔ 的分母是「这次改动引入的行」，删掉的旧行没有可覆盖性，
    把它们算进分母等于用不可能被测试覆盖的行稀释覆盖率（理论 §11.4 口径必须同源）。
    """
    out: Dict[str, set] = {}
    cur: Optional[str] = None
    newno = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            name = line[4:].strip()
            if name == "/dev/null":
                cur = None
                continue
            cur = name[2:] if name.startswith("b/") else name
            cur = _unquote_c(cur)
            if cur.startswith("b/"):
                cur = cur[2:]
            out.setdefault(cur, set())
            continue
        if line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
            newno = int(m.group(1)) if m else 0
            continue
        if cur is None or line.startswith("diff --git") or line.startswith("\\"):
            continue
        # 逐行判状态：只认 '+' 新增行。这样即使上游给的是 -U3 的 diff，
        # 上下文行也不会被算成「变更」（否则分母被上下文稀释，cΔ 假低）。
        if line.startswith("+"):
            out[cur].add(newno)
            newno += 1
        elif line.startswith(" "):
            newno += 1
        elif line.startswith("-"):
            pass
    return out


def _norm_rel(name: Any, project: Path) -> str:
    """把报告里的文件名归一成相对项目的 posix 路径。

    必须做这一步：Windows 上 cobertura 写的是 `acl\\extern.mbt`，git diff 写的是 `acl/extern.mbt`。
    不归一就一条都对不上，cΔ 会变成「变更文件全都未度量」——看着像「没测」，其实是路径没对齐。
    """
    s = str(name).replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    p = Path(s)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(project).as_posix()
        except ValueError:
            return p.as_posix()
    return s


def _parse_coverage(path: Path, project: Path) -> Dict[str, Dict[str, set]]:
    """读覆盖率报告：支持 coverage.py JSON（`coverage json`）与 cobertura XML。

    cobertura 跨语言通用（`moon coverage report -f cobertura`、Java/JS/Rust 工具链都出这个格式），
    所以不必为每种语言各写一个适配器。
    """
    text = path.read_text(encoding="utf-8")
    out: Dict[str, Dict[str, set]] = {}
    if path.suffix.lower() in (".xml", ".cobertura"):
        import xml.etree.ElementTree as ET
        root = ET.fromstring(text)
        for cls in root.iter("class"):
            name = cls.get("filename") or cls.get("name")
            if not name:
                continue
            rel = _norm_rel(name, project)
            execs: set = set()
            stmts: set = set()
            for ln in cls.iter("line"):
                num = ln.get("number")
                if num is None:
                    continue
                try:
                    n = int(num)
                except ValueError:
                    continue
                stmts.add(n)
                try:
                    if int(float(ln.get("hits") or 0)) > 0:
                        execs.add(n)
                except ValueError:
                    pass
            if stmts:
                bucket = out.setdefault(rel, {"exec": set(), "stmt": set()})
                bucket["exec"] |= execs
                bucket["stmt"] |= stmts
        return out

    data = json.loads(text)
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        raise ValueError("不是 coverage.py JSON 报告（缺 files 字段），也不是 cobertura XML")
    for raw_name, info in files.items():
        if not isinstance(info, dict):
            continue
        out[_norm_rel(raw_name, project)] = {
            "exec": {int(x) for x in (info.get("executed_lines") or [])},
            "stmt": {int(x) for x in (info.get("executed_lines") or [])}
                    | {int(x) for x in (info.get("missing_lines") or [])},
        }
    return out


def derive_change_coverage(project: Path, coverage_path: Optional[str] = None,
                           diff_path: Optional[str] = None,
                           diff_base: Optional[str] = None) -> Dict[str, Any]:
    """从「真实 diff + 真实覆盖率报告」推 cΔ（覆盖的变更语句 ÷ 变更语句）。

    只算三种东西的交集：diff 新侧行号 ∩ 覆盖率报告里的语句行 ∩ 有覆盖率数据的文件。
    三处任一缺失都不许补 0：
      - 没有覆盖率报告 → 完全没有观测（A1：不可观测就不可控），c 不可测；
      - 变更文件不在报告里 → 这些行「未度量」，单独计入 unmeasuredLines，不混进分母；
      - 变更行全是空行/注释（不在语句集）→ 分母为 0，直接说「无可判定变更行」。
    """
    cov = Path(coverage_path) if coverage_path else _find_coverage(project)
    if cov is None or not Path(cov).exists():
        return {"c": None, "coverageSource": None,
                "note": "没有覆盖率报告（找过 %s）：先跑 coverage json，或用 --coverage 指定；"
                        "按 A1 不采信任何估算值" % " / ".join(COVERAGE_CANDIDATES)}

    diff_text, diff_source = None, None
    if diff_path:
        dp = Path(diff_path)
        if not dp.exists():
            return {"c": None, "coverageSource": str(cov), "note": "diff 文件不存在: %s" % dp}
        diff_text, diff_source = dp.read_text(encoding="utf-8", errors="replace"), str(dp)
    elif (project / ".csiv" / "changes.diff").exists():
        dp = project / ".csiv" / "changes.diff"
        diff_text, diff_source = dp.read_text(encoding="utf-8", errors="replace"), str(dp)
    else:
        import subprocess
        base = diff_base or "HEAD"   # 支持 "HEAD"（工作区未提交）与 "A..B"（区间）
        git = _git_exe()
        if not git:
            return {"c": None, "coverageSource": str(cov),
                    "note": "找不到 git 可执行文件：diff 不可得，cΔ 不可测"}
        cmd = [git, "-c", "core.quotepath=false", "-C", str(project),
               "diff", "--unified=0", "--no-color", base]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=60)
        except (OSError, ValueError) as exc:
            return {"c": None, "coverageSource": str(cov), "note": "取 diff 失败: %s" % exc}
        if proc.returncode != 0:
            return {"c": None, "coverageSource": str(cov),
                    "note": "git diff 失败（%s）：用 --diff 指定 diff 文件或 --diff-base 指定基线"
                            % (proc.stderr or "").strip()[:120]}
        diff_text, diff_source = proc.stdout, "git diff --unified=0 %s" % base

    try:
        cov_map = _parse_coverage(Path(cov), project)
    except (OSError, ValueError) as exc:
        return {"c": None, "coverageSource": str(cov), "diffSource": diff_source,
                "note": "覆盖率报告不可解析: %s" % exc}

    changed = _parse_changed_lines(diff_text or "")
    if not changed:
        return {"c": None, "coverageSource": str(cov), "diffSource": diff_source,
                "note": "diff 里没有新增侧改动行（空 diff 或纯删除）：分母为 0，cΔ 不可测"}

    measurable = covered = unmeasured = 0
    files: List[Dict[str, Any]] = []
    for name, lines in sorted(changed.items()):
        info = cov_map.get(name)
        if info is None:
            unmeasured += len(lines)
            files.append({"file": name, "changed": len(lines), "measurable": 0,
                          "covered": 0, "note": "覆盖率报告里没有这个文件"})
            continue
        inter = lines & info["stmt"]
        hit = inter & info["exec"]
        measurable += len(inter)
        covered += len(hit)
        files.append({"file": name, "changed": len(lines), "measurable": len(inter),
                      "covered": len(hit),
                      "note": "" if inter else "变更行不在语句集（空行/注释/纯格式）"})

    if measurable == 0:
        return {"c": None, "coverageSource": str(cov), "diffSource": diff_source,
                "changedFiles": len(changed), "unmeasuredLines": unmeasured, "files": files,
                "note": "没有可判定的变更语句（变更行全是空行/注释，或变更文件都没有覆盖率数据）"}

    note = "分母只含「有覆盖率数据的变更语句」%d 行" % measurable
    if unmeasured:
        note += "；另有 %d 行变更所在文件不在覆盖率报告里，未计入（未度量不等于未覆盖）" % unmeasured
    return {"c": round(covered / measurable, 4), "coverageSource": str(cov),
            "diffSource": diff_source, "changedFiles": len(changed),
            "changedLines": sum(len(v) for v in changed.values()),
            "measurableLines": measurable, "coveredLines": covered,
            "unmeasuredLines": unmeasured, "files": files, "note": note}


CODE_EXTS = (".mbt", ".py", ".js", ".mjs", ".ts", ".tsx", ".c", ".h", ".cc", ".cpp",
             ".rs", ".go", ".java", ".kt", ".swift", ".hs", ".sh", ".rb", ".php", ".scala")
TEST_MARKS = ("test", "tests", "spec", "specs", "__tests__", "_test.", "_wbtest.", ".test.")


def _is_test_path(rel: str) -> bool:
    low = rel.lower()
    return any(m in low for m in TEST_MARKS)


def derive_defect_density(project: Path, window_days: Optional[int] = None,
                          min_severity: Optional[str] = None) -> Dict[str, Any]:
    """推缺陷密度 d（每千行代码的缺陷数）：分子来自台账，分母来自 git 里的真实代码行。

    两处口径必须写明，否则 d 可以随便被调成任何数：
    - **分子**：台账条目（可只数 `major` 以上），按 `at` 落在窗口内计数；
    - **分母**：`git ls-files` 里按扩展名筛出的源码行，默认**不含**测试文件（另有 allLines 供对照）。
    窗口短于 7 天时照实数返回但标 `comparable=false`：一天 38 个缺陷的密度无法和「每千行每季度」
    这种口径直接比，这属于口径不可比，不属于数据缺失。
    """
    ledger = project / ".csiv" / "issues.json"
    rows: List[Dict[str, Any]] = []
    if ledger.exists():
        try:
            data = json.loads(ledger.read_text(encoding="utf-8"))
            rows = [i for i in ((data.get("issues") if isinstance(data, dict) else data) or [])
                    if isinstance(i, dict)]
        except (OSError, ValueError):
            return {"d": None, "note": "issues.json 不可解析"}
    else:
        jl = project / ".csiv" / "issues.jsonl"
        if not jl.exists():
            return {"d": None, "note": "没有 .csiv/issues.json / issues.jsonl：缺陷数无从统计"}
        try:
            rows = [json.loads(x) for x in jl.read_text(encoding="utf-8").splitlines() if x.strip()]
        except (OSError, ValueError):
            return {"d": None, "note": "issues.jsonl 不可解析"}
    if not rows:
        return {"d": None, "note": "台账为空：没有缺陷可数，d 不可测（未记录不等于零缺陷）"}

    severities = ("blocker", "critical", "major", "minor", "trivial")
    if min_severity and min_severity not in severities:
        return {"d": None, "note": "min_severity 只能是 %s" % "/".join(severities)}
    floor = severities.index(min_severity) if min_severity else None
    window = [r for r in rows
              if not floor or (str(r.get("severity") or "").lower() in severities
                               and severities.index(str(r.get("severity")).lower()) <= floor)]
    stamps = sorted(str(r.get("at")) for r in window if r.get("at"))
    if not stamps:
        return {"d": None, "note": "台账条目没有 at 时间戳：无法确定统计窗口"}

    import datetime as _dt
    def _parse(s: str) -> Optional[_dt.datetime]:
        try:
            return _dt.datetime.strptime(s.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            return None

    span_start = _parse(stamps[0])
    span_end = _parse(stamps[-1])
    if window_days and span_end:
        cut = span_end - _dt.timedelta(days=window_days)
        window = [r for r in window
                  if (_parse(str(r.get("at"))) or cut) >= cut]
        span_start = cut
    days = 0.0
    if span_start and span_end:
        days = max(0.0, (span_end - span_start).total_seconds() / 86400.0)

    import subprocess
    git = _git_exe()
    if not git:
        return {"d": None, "note": "找不到 git 可执行文件：数不了代码行，d 不可测"}
    try:
        proc = subprocess.run([git, "-c", "core.quotepath=false", "-C", str(project),
                               "ls-files"], capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
    except (OSError, ValueError) as exc:
        return {"d": None, "note": "数代码行失败（git ls-files）: %s" % exc}
    if proc.returncode != 0:
        return {"d": None, "note": "git ls-files 失败：d 的分母不可得，不许估一个行数"}
    src_lines = all_lines = 0
    files = 0
    for rel in (proc.stdout or "").splitlines():
        if not rel.lower().endswith(CODE_EXTS):
            continue
        fp = project / rel
        try:
            n = fp.read_text(encoding="utf-8", errors="replace").count("\n")
        except OSError:
            continue
        files += 1
        all_lines += n
        if not _is_test_path(rel):
            src_lines += n
    if src_lines <= 0:
        return {"d": None, "note": "没有可数的源码行（扩展名 %s 一个都没匹配上）" % " ".join(CODE_EXTS[:6])}

    d = len(window) / (src_lines / 1000.0)
    note = "分子=台账 %d 条（%s），分母=%d 行源码（%d 个文件，不含测试）；台账跨度 %.1f 天" % (
        len(window), ("severity ≥ %s" % min_severity) if floor is not None else "全部严重度",
        src_lines, files, days)
    comparable = days >= 7.0
    if not comparable:
        note += "；窗口短于 7 天，d 只作趋势参考，不与阈值直接比（口径不可比，不是数据缺失）"
    return {"d": round(d, 2), "issues": len(window), "sourceLines": src_lines,
            "allLines": all_lines, "sourceFiles": files, "windowDays": round(days, 1),
            "comparable": comparable, "note": note}


def derive_mttr(project: Path, min_severity: str = "major") -> Dict[str, Any]:
    """推 MTTR τ：必须同时有「记录时间」与「关闭时间」，只有其一就是不可测。

    τ 是最容易被拍脑袋填的量（「大概两三天吧」）。没有 `closed_at` 时不估算、不取中位数，
    直接报不可测并给出补法——否则 H 里会混进一个凭感觉的数，而且没人看得出它是感觉。
    """
    ledger = project / ".csiv" / "issues.json"
    if not ledger.exists():
        return {"tau": None, "note": "没有 .csiv/issues.json：无法统计修复时长"}
    try:
        data = json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tau": None, "note": "issues.json 不可解析"}
    rows = [i for i in ((data.get("issues") if isinstance(data, dict) else data) or [])
            if isinstance(i, dict)]
    severities = ("blocker", "critical", "major", "minor", "trivial")
    floor = severities.index(min_severity) if min_severity in severities else 2

    import datetime as _dt
    def _parse(s: Any) -> Optional[_dt.datetime]:
        try:
            return _dt.datetime.strptime(str(s).replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")
        except (TypeError, ValueError):
            return None

    pairs: List[float] = []
    for r in rows:
        sev = str(r.get("severity") or "").lower()
        if sev in severities and severities.index(sev) > floor:
            continue
        a = _parse(r.get("at"))
        b = _parse(r.get("closed_at") or r.get("resolved_at") or r.get("fixed_at"))
        if a and b and b >= a:
            pairs.append((b - a).total_seconds() / 3600.0)
    if not pairs:
        closed = [r for r in rows if str(r.get("status")) == "closed"]
        return {"tau": None, "closedWithoutTime": len(closed),
                "note": "台账缺 closed_at/resolved_at（现有字段只有记录时间 at）：τ 不可测；"
                        "补法：关闭问题时写入 closed_at，脚本即可自动算 MTTR"}
    return {"tau": round(sum(pairs) / len(pairs), 2), "samples": len(pairs),
            "note": "按 severity ≥ %s 的 %d 条已关闭条目取均值" % (min_severity, len(pairs))}


def derive_feedback_latency(project: Path, path: Optional[str] = None) -> Dict[str, Any]:
    """读 `采集.py` 的产物给 tfb（定律 1）。**只认「提交 → 结论性反馈」口径**。

    为什么不让调用方自己填 tfb：填进去的多半是「跑一次测试要多久」，那不含排队与调度，
    比真实反馈延迟小一个量级（`采集.py` 的 `--cmd` 也只给单次命令时长）。所以这里只读
    采集器落盘的结果，并且：
      - `insufficient-data`（没有可算样本）→ tfb 留空，不许 0；
      - `small-sample`（样本 < 3）→ 有值但**不进 H**：小样本只作趋势；
      - 只有 `ok` 才返回数值。
    """
    p = Path(path) if path else project / ".csiv" / "采集-tfb.json"
    if not p.exists():
        return {"tfb": None, "note": "没有 %s：先跑 采集.py --tfb-log/--github-tfb --write；"
                                    "tfb 只能是「提交 → 第一次结论性反馈」的时长，"
                                    "不接受单次命令耗时冒充" % p.as_posix()}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"tfb": None, "note": "%s 不可解析: %s" % (p.name, exc)}
    if not isinstance(doc, dict):
        return {"tfb": None, "note": "%s 不是对象：期望 采集.py 的 JSON 结构" % p.name}
    status = str(doc.get("status") or "")
    keep = {k: doc.get(k) for k in ("samples", "pending", "noCommitTime", "noFeedback",
                                    "skew", "badTime", "deduped", "queueMedian", "execMedian",
                                    "successRate", "conclusions", "qualityCaveat", "caveat")}
    if status == "ok" and isinstance(doc.get("tfb"), (int, float)):
        note = ("来源 %s：%s 个样本的中位数（排队 %s min / 执行 %s min）"
                % (p.as_posix(), doc.get("samples"), doc.get("queueMedian"),
                   doc.get("execMedian")))
        if doc.get("caveat"):
            # 延迟达标但大半运行是红的：这条必须跟着 tfb 一起进结论，否则「tfb=0.9 min」
            # 会被单独摘出来当成绩——快红恰恰最容易冒充达标。
            note += "；" + str(doc["caveat"])
        return dict(keep, tfb=float(doc["tfb"]), status=status, note=note)
    return dict(keep, tfb=None, status=status or "unknown",
                tfbPartial=doc.get("tfb"),
                note="采集器判 %s（样本 %s）：%s"
                     % (status or "unknown", doc.get("samples"),
                        doc.get("reason") or doc.get("note") or ""))


def threshold_gaps(m: Dict[str, Any], risk: str) -> List[Dict[str, Any]]:
    th = active_thresholds(risk)
    out = []
    for k, sign in (("c", ">="), ("e", "<="), ("tfb", "<="), ("f", "<=")):
        v = m["values"].get(k)
        if v is None:
            out.append({"metric": LABELS[k], "value": None, "threshold": th[k],
                        "ok": None, "note": "无数据"})
            continue
        ok = v >= th[k] if sign == ">=" else v <= th[k]
        out.append({"metric": LABELS[k], "value": v, "threshold": th[k],
                    "ok": ok, "note": "" if ok else "越界"})
    return out


def loop_value_rate(project: Path) -> Dict[str, Any]:
    """定律 7 闭环增值：已关闭的问题里，有多少真的沉淀成用例/规则/门禁/阈值。"""
    p = project / ".csiv" / "issues.json"
    if not p.exists():
        return {"rate": None, "closed": 0, "asseted": 0, "note": "没有 .csiv/issues.json"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"rate": None, "closed": 0, "asseted": 0, "note": "issues.json 不可解析"}
    items = data.get("issues") or []
    closed = [i for i in items if str(i.get("status")) == "closed"]
    pat = re.compile(r"用例|回归|规则|门禁|阈值|检查器|用例钉住")
    asseted = [i for i in closed if pat.search(str(i.get("resolution") or ""))]
    rate = round(len(asseted) / len(closed), 4) if closed else None
    note = "无已关闭问题，闭环增值率不可测" if not closed else (
        "闭环增值率偏低：关闭了问题却没沉淀成用例/规则，按定律 7 等于白修" if rate is not None and rate < 0.5
        else "闭环增值良好")
    return {"rate": rate, "closed": len(closed), "asseted": len(asseted), "note": note}


def verify_history(project: Path) -> Dict[str, Any]:
    """把历史条目按**当时记录的输入与权重**重算一遍，看 H 是不是「算出来的」。

    为什么需要：`metrics.json` 里的 H 是一个数，它可以被手改、被脚本 bug 改，也可以因为
    `W` / `SCALE` 改了而**新旧口径混在一张表里**。三种情况都会让趋势图看起来正常，
    但只有第一种是篡改。所以校验要分三层：

      1. **可复算**：用条目自带的 `evidence.values` + `evidence.weightsUsed` + `normalized`
         重算 H，容差 1e-4。对不上 = 数与证据不符（手改或算错）。
      2. **口径漂移**：用**当前** `SCALE` 把 `evidence.values` 重新归一化，与记录的
         `normalized` 比。对不上 = 归一化口径变过（旧条目没错，但跨条目比较要打标）。
      3. **权重漂移**：记录权重 vs 当前 `W` 归一化后比。变了 = 权重表改过，
         趋势断代要说明，不是错误。

    没有 `evidence` 的旧条目一律进 `unverifiable`，**不计为通过**：没有证据的历史只能当
    故事，不能当数据（A1 可观测才可控）。
    """
    doc = load_history(project)  # 损坏直接抛，交主流程统一报
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    measured = [h for h in hist if h.get("H") is not None]
    if not measured:
        return {"status": "no-history", "entries": 0, "verified": 0,
                "mismatched": [], "unverifiable": [], "caliberDrift": [],
                "note": "没有 H 非 null 的历史条目：先跑 度量.py --input … --write"}

    verified, mismatched, unverifiable = 0, [], []
    caliber_drift, weight_drift = [], []
    tol = 1e-4
    for e in measured:
        ev = e.get("evidence")
        if not isinstance(ev, dict) or not isinstance(ev.get("values"), dict) \
                or not isinstance(ev.get("weightsUsed"), dict):
            unverifiable.append({"at": e.get("at"), "week": e.get("week"),
                                 "reason": "无 evidence（v1.29 及更早写入的条目）"})
            continue
        values, weights = ev["values"], ev["weightsUsed"]
        normed = ev.get("normalized") if isinstance(ev.get("normalized"), dict) else None
        recomputed, ok = 0.0, True
        for k, w in weights.items():
            v = values.get(k)
            if v is None:
                ok = False
                continue
            nv = normed.get(k) if normed else norm(k, float(v))
            if nv is None:
                ok = False
                continue
            recomputed += (1.0 if k in ("p", "c") else -1.0) * float(w) * float(nv)
        recomputed = round(recomputed, 4)
        h = e.get("H")
        if not ok or not isinstance(h, (int, float)) or abs(float(h) - recomputed) > tol:
            mismatched.append({"at": e.get("at"), "week": e.get("week"),
                               "H": h, "recomputed": recomputed,
                               "delta": None if not isinstance(h, (int, float))
                                        else round(float(h) - recomputed, 4)})
        else:
            verified += 1
        # 口径漂移：当前 SCALE 归一化后是否还与记录一致
        if normed:
            now = {k: norm(k, float(values[k])) for k in normed if values.get(k) is not None}
            diff = [k for k in normed if values.get(k) is not None
                    and now.get(k) is not None and abs(float(now[k]) - float(normed[k])) > tol]
            if diff:
                caliber_drift.append({"at": e.get("at"), "week": e.get("week"),
                                      "metrics": diff})
        # 权重漂移：记录权重 vs 当前权重（按同一组可用项归一）
        avail = [k for k in weights if values.get(k) is not None]
        if avail:
            tot = sum(W[k] for k in avail)
            cur = {k: round(W[k] / tot, 4) for k in avail} if tot else {}
            if any(abs(float(cur.get(k, 0)) - float(weights.get(k, 0))) > 1e-3 for k in avail):
                weight_drift.append({"at": e.get("at"), "week": e.get("week")})

    bad = bool(mismatched)
    partial = bool(unverifiable)
    status = "mismatch" if bad else ("partial" if partial else "ok")
    note = ("全部条目可用自带证据复算" if status == "ok" else
            ("有 %d 条 H 与证据不符（手改或算错）：先查清再谈趋势" % len(mismatched) if bad else
             "%d 条没有 evidence，只能当故事不能当数据" % len(unverifiable)))
    return {"status": status, "entries": len(measured), "verified": verified,
            "mismatched": mismatched, "unverifiable": unverifiable,
            "caliberDrift": caliber_drift, "weightDrift": weight_drift,
            "note": note}


def verify_history_structure(project: Path) -> Dict[str, Any]:
    """历史表的**结构**自洽：H 与 band 是否一致、周号有没有重复、at 是否单调。

    为什么单独一层：`verify_history` 只验「H 是不是按证据算出来的」，验不到三件更隐蔽的事——
    H 和 band 是两条独立字段，改了 H 不重算 band，报告就仍显示「观察」而实际已跌破预警；
    同一周记两条，趋势图会把同一个数字数两遍（自迭代把它读成「连续两周上升」还会放阈值）；
    `at` 乱序则「最近一条」不再是最近（`latest` 取末条，门禁读的就是它）。

    判红与提示分开，理由和 weightDrift 一样：**能自动判定的错**与**需要人解释的异常**不能混。
      - `bandMismatch`：按当前阈值 H 该属哪档、记录写的哪档，不符即错（政策没变就只能是手改）。
      - `duplicateWeeks`：同一 week 出现 >1 条，判错——重复记账会让「连续两周」类判据失真。
      - `orderIssues`：`at` 不减反增的相邻对，只做提示（合并两个历史文件属正常操作，
        但必须让人知道 `latest` 可能不是最新的）。
    """
    doc = load_history(project)
    hist = [h for h in (doc.get("history") or []) if isinstance(h, dict)]
    measured = [h for h in hist if isinstance(h.get("H"), (int, float))]
    if not measured:
        return {"status": "no-history", "bandMismatch": [], "duplicateWeeks": [],
                "orderIssues": [], "note": "没有可判结构的历史条目"}

    band_mismatch, order_issues = [], []
    seen_week: Dict[str, int] = {}
    dup: List[Dict[str, Any]] = []
    prev_at = None
    for e in measured:
        h, band = float(e["H"]), e.get("band")
        want = "healthy" if h >= BAND_HEALTHY else ("watch" if h >= BAND_WATCH else "alert")
        if band and str(band) != want:
            band_mismatch.append({"at": e.get("at"), "week": e.get("week"), "H": round(h, 4),
                                  "band": band, "expectedBand": want})
        wk = e.get("week")
        if wk:
            seen_week[str(wk)] = seen_week.get(str(wk), 0) + 1
            if seen_week[str(wk)] == 2:
                dup.append({"week": str(wk), "count": 2})
            elif seen_week[str(wk)] > 2:
                dup[-1]["count"] = seen_week[str(wk)]
        at = e.get("at")
        if isinstance(at, str) and isinstance(prev_at, str) and at < prev_at:
            order_issues.append({"at": at, "after": prev_at})
        if isinstance(at, str):
            prev_at = at

    status = "mismatch" if (band_mismatch or dup) else ("warn" if order_issues else "ok")
    notes = []
    if band_mismatch:
        notes.append("%d 条 H 与 band 不符（改 H 没重算档位：报告会显示得比实际好）" % len(band_mismatch))
    if dup:
        notes.append("%d 个周号重复记账（趋势会把同一周数两遍）" % len(dup))
    if order_issues:
        notes.append("%d 处 at 倒序（latest 不再是最新，门禁读到的可能不是最后一周）" % len(order_issues))
    return {"status": status, "bandMismatch": band_mismatch, "duplicateWeeks": dup,
            "orderIssues": order_issues, "note": "；".join(notes) or "结构自洽"} 


def build_evidence(m: Dict[str, Any]) -> Dict[str, Any]:
    """把一次测量的输入固化成可复算证据，随条目一起落盘。

    只存「重算 H 需要的全部东西」：原始项、归一化结果、实际使用的权重、归一化标尺与分级线。
    这样三个月后 `W` 或 `SCALE` 改了，旧条目仍能按当时口径复算，口径变更是另一条报告。
    """
    values = {k: m["values"].get(k) for k in W}
    return {"values": values,
            "normalized": {k: norm(k, float(values[k])) if values[k] is not None else None
                           for k in W},
            "weightsUsed": dict(m.get("weightsUsed") or {}),
            "scalesUsed": dict(SCALE),
            "bands": {"healthy": BAND_HEALTHY, "watch": BAND_WATCH},
            "carried": m.get("carried") or {}}


class MetricsCorrupted(Exception):
    """`.csiv/metrics.json` 存在但解析不了 —— 必须与「还没有历史」区分开。

    2026-12-25 混沌实测：`write_metrics` 直接覆盖写，进程在中途挂掉会留下半截 JSON；
    而旧的 `load_history` 把「解析失败」当成「没有历史」返回空 doc，紧接着 `--write`
    就把 52 周历史**整份覆盖成 1 条**——数据丢了，还一片绿。
    「损坏 ≠ 没有」是本技能的核心纪律（A1 可观测才可控），读取侧也必须守。
    """


def load_history(project: Path) -> Dict[str, Any]:
    p = project / ".csiv" / "metrics.json"
    if not p.exists():
        return {"schema": 1, "history": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MetricsCorrupted("metrics.json 存在但读不出：%s" % exc)
    if not (isinstance(data, dict) and isinstance(data.get("history"), list)):
        raise MetricsCorrupted("metrics.json 结构不对：缺 history 数组")
    return data


def write_metrics(project: Path, entry: Dict[str, Any]) -> Path:
    """原子写 + 留一份 .bak。

    直接 `write_text` 的窗口期是「文件已截断、内容还没写完」——这时候崩溃/断电就得到
    半截 JSON，而半截 JSON 一旦被当成「没有历史」，下一次写就把全部历史清掉。
    先写 `metrics.json.tmp` 再 `os.replace`（同盘原子），并把旧文件复制成 `.bak`。
    """
    csiv = project / ".csiv"
    csiv.mkdir(parents=True, exist_ok=True)
    doc = load_history(project)  # 损坏时这里直接抛，绝不拿空 doc 覆盖
    doc.setdefault("history", []).append(entry)
    doc["history"] = doc["history"][-52:]
    doc["latest"] = entry
    doc["schema"] = 1
    path = csiv / "metrics.json"
    if path.exists():
        (csiv / "metrics.json.bak").write_bytes(path.read_bytes())
    tmp = csiv / "metrics.json.tmp"
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    os.replace(str(tmp), str(path))
    return path


def week_report(project: Path, risk: str) -> str:
    doc = load_history(project)
    hist = doc.get("history") or []
    if not hist:
        return "# 度量周报\n\n没有 .csiv/metrics.json 历史，先用 `--input` + `--write` 采一次数。\n"
    cur = hist[-1]
    prev = hist[-2] if len(hist) > 1 else None
    th = active_thresholds(risk)

    def fmt(v, nd=3):
        return "—" if v is None else (("%." + str(nd) + "f") % v)

    lines = ["# 度量周报 · %s" % (cur.get("week") or cur.get("at", "")), "",
             "| 字段 | 口径 | 本周 | 上周 | 数据来源 |", "|---|---|---|---|---|"]
    rows = [("p 通过率", "通过 ÷ 执行（跳过不计）", fmt(cur.get("p"), 2), fmt((prev or {}).get("p"), 2), "CI 用例结果"),
            ("cΔ 变更覆盖率", "覆盖行 ÷ 变更行", fmt(cur.get("c"), 2), fmt((prev or {}).get("c"), 2), "覆盖率工具 diff"),
            ("d 缺陷密度", "缺陷 ÷ 千行", fmt(cur.get("d"), 1), fmt((prev or {}).get("d"), 1), "缺陷系统"),
            ("e 逃逸率", "上线后缺陷 ÷ 总缺陷", fmt(cur.get("e"), 2), fmt((prev or {}).get("e"), 2), "缺陷系统"),
            ("τ MTTR", "P0/P1 修复时长均值（h）", fmt(cur.get("tau"), 1), fmt((prev or {}).get("tau"), 1), "工单时间戳"),
            ("tfb 反馈时长", "PR → 结果（min）", fmt(cur.get("tfb"), 1), fmt((prev or {}).get("tfb"), 1), "CI 日志"),
            ("f Flaky 率", "重跑不一致 ÷ 总数", fmt(cur.get("f"), 3), fmt((prev or {}).get("f"), 3), "重跑记录"),
            ("H 健康度", "11.3 归一化公式", fmt(cur.get("H"), 4), fmt((prev or {}).get("H"), 4), "计算"),
            ("分级", "0.18 健康 / 0.10 观察", str(cur.get("band")), str((prev or {}).get("band")), "计算")]
    for r in rows:
        lines.append("| %s | %s | %s | %s | %s |" % r)
    lines += ["", "本周干预（阈值 / 规则 / 用例变更）：%s" % (cur.get("interventions") or "无记录"), "",
              "阈值档位：%s（cΔ ≥ %.2f、e ≤ %.2f、tfb ≤ %.0f min、f ≤ %.3f）"
              % (th["name"], th["c"], th["e"], th["tfb"], th["f"]), "",
              "> 两条硬要求：每个数字可下钻到具体构建/PR/缺陷单；每条干预带依据（引用定律或控制律编号）。", ""]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="测试系统状态向量 S(t) 与健康度 H 计算")
    ap.add_argument("project", help="项目根目录")
    ap.add_argument("--input", help="本次观测 JSON（可 - 表示 stdin）")
    ap.add_argument("--write", action="store_true", help="把本次结果追加进 .csiv/metrics.json")
    ap.add_argument("--report", action="store_true", help="生成/打印度量周报")
    ap.add_argument("--risk", default="b2b", choices=sorted(THRESHOLDS), help="风险档位，决定阈值表")
    ap.add_argument("--week", help="统计周（ISO，如 2026-W52）")
    ap.add_argument("--intervention", action="append", default=[],
                    help="本周做的阈值/规则/用例变更及依据，可重复；不写就永远到不了 M5")
    ap.add_argument("--derive-e", action="store_true",
                    help="e 从 .csiv/issues.json 的 found_at 推（缺字段则报不可测，不猜）")
    ap.add_argument("--derive-c", action="store_true",
                    help="cΔ 从真实 diff ∩ coverage.py JSON 报告推（缺报告则报不可测，不估算）")
    ap.add_argument("--coverage", help="覆盖率报告路径（默认找 .csiv/coverage.json 等）")
    ap.add_argument("--diff", help="diff 文件路径（默认 .csiv/changes.diff，或 git diff）")
    ap.add_argument("--diff-base", help="git diff 基线，如 HEAD（工作区）或 main..HEAD（区间）")
    ap.add_argument("--derive-d", action="store_true",
                    help="d 从台账缺陷数 ÷ git 源码千行推（台账缺失或有窗口不可比时如实标注）")
    ap.add_argument("--derive-tau", action="store_true",
                    help="τ 从台账 at 与 closed_at 推（缺关闭时间则报不可测，不估中位数）")
    ap.add_argument("--derive-tfb", action="store_true",
                    help="tfb 从 采集.py 的 .csiv/采集-tfb.json 读（只认提交→结论性反馈，样本 <3 不进 H）")
    ap.add_argument("--tfb-file", help="tfb 采集结果路径（默认 .csiv/采集-tfb.json）")
    ap.add_argument("--window-days", type=int, help="d 的统计窗口（天），默认用台账全期")
    ap.add_argument("--min-severity", choices=("blocker", "critical", "major", "minor", "trivial"),
                    help="d/τ 只统计该严重度及以上")
    ap.add_argument("--verify-history", action="store_true",
                    help="把历史 H 按条目自带证据重算一遍：手改/算错=退 3；无 evidence=不可复算，也算未通过")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2

    # 损坏必须是显式失败：既不能当成「没有历史」继续写（会清空历史），
    # 也不能崩出一堆 traceback（读者只会去改代码，不会去恢复数据）。
    def _corrupt(exc: Exception) -> int:
        bak = project / ".csiv" / "metrics.json.bak"
        print(json.dumps({"status": "metrics-corrupted",
                          "reason": str(exc),
                          "recover": ("有备份可恢复：copy %s -> metrics.json" % bak) if bak.exists()
                                     else "无 .bak 备份，需人工确认用哪份历史继续"},
                         ensure_ascii=False))
        return 2

    try:
        if args.verify_history and not args.input:
            vh = verify_history(project)
            st = verify_history_structure(project)
            # 两层分开报：`recalc` 判「H 是不是算出来的」，`structure` 判「表本身自不自洽」。
            # 合成一个 status 会让「手改 H」和「周号重复」混成同一句话，修的人不知道从哪下手。
            vh["structure"] = st
            if st.get("status") == "mismatch":
                vh["status"] = "mismatch"
            elif st.get("status") == "warn" and vh["status"] == "ok":
                vh["status"] = "warn"
            print(json.dumps(vh, ensure_ascii=False))
            # 「复算不过」和「没法复算」都不许算通过：一个是数与证据不符，一个是根本没证据。
            # 只倒序（warn）退 0：合并历史文件本来就会乱序，提示到位即可，别把正常操作判成失败。
            if vh["status"] in ("ok", "warn"):
                return 0
            return 2 if vh["status"] == "no-history" else 3
        if args.report and not args.input:
            text = week_report(project, args.risk)
            out = project / ".csiv" / "周报.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8", newline="\n")
            print(text)
            return 0
    except MetricsCorrupted as exc:
        return _corrupt(exc)

    if not args.input:
        print(json.dumps({"status": "error", "reason": "需要 --input（观测 JSON）或 --report"}, ensure_ascii=False))
        return 2
    try:
        raw_text = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "reason": "观测 JSON 不可解析: %s" % exc}, ensure_ascii=False))
        return 2
    if not isinstance(raw, dict):
        print(json.dumps({"status": "error", "reason": "观测 JSON 必须是对象"}, ensure_ascii=False))
        return 2

    try:
        doc = load_history(project)
    except MetricsCorrupted as exc:
        return _corrupt(exc)
    # 阈值覆盖：调参.py --apply 落盘的 `.csiv/thresholds.json` 在这里生效，
    # 否则「调过阈值」只是文档里的一句话（控制律②/①判的还是起点值）。
    th_override = load_threshold_overrides(project, args.risk)
    last = None
    for entry in reversed(doc.get("history") or []):
        if entry.get("H") is not None:
            last = entry
            break
    escape: Dict[str, Any] = {}
    change: Dict[str, Any] = {}
    density: Dict[str, Any] = {}
    mttr: Dict[str, Any] = {}
    feedback: Dict[str, Any] = {}
    if args.derive_e and pick(raw, "e") is None:
        escape = derive_escape_rate(project)
        if escape.get("e") is not None:
            raw = dict(raw, e=escape["e"])
    if args.derive_c and pick(raw, "c") is None:
        change = derive_change_coverage(project, args.coverage, args.diff, args.diff_base)
        if change.get("c") is not None:
            raw = dict(raw, c=change["c"])
    if args.derive_d and pick(raw, "d") is None:
        density = derive_defect_density(project, args.window_days, args.min_severity)
        if density.get("d") is not None:
            raw = dict(raw, d=density["d"])
    if args.derive_tau and pick(raw, "tau") is None:
        mttr = derive_mttr(project, args.min_severity or "major")
        if mttr.get("tau") is not None:
            raw = dict(raw, tau=mttr["tau"])
    if args.derive_tfb and pick(raw, "tfb") is None:
        feedback = derive_feedback_latency(project, args.tfb_file)
        if feedback.get("tfb") is not None:
            raw = dict(raw, tfb=feedback["tfb"])
    m = compute(raw, last)
    result: Dict[str, Any] = {"status": m["status"], "risk": args.risk,
                              "thresholds": active_thresholds(args.risk),
                              "thresholdSource": th_override, "measured_at": utcnow(),
                              "week": args.week, "H": m["H"], "band": m.get("band"),
                              "values": m["values"], "missing": m["missing"],
                              "carried": m["carried"],
                              "weightsUsed": m.get("weightsUsed"),
                              "weightRenormalized": m.get("weightRenormalized", False)}
    if m["status"] == "ok":
        result["thresholdGaps"] = threshold_gaps(m, args.risk)
        result["controls"] = control_actions(m, args.risk)
        result["goodhart"] = goodhart_check(m, args.risk)
    else:
        result["hint"] = m.get("hint")
    result["loopValue"] = loop_value_rate(project)
    if escape:
        result["escapeDerivation"] = escape
    if change:
        result["changeCoverageDerivation"] = change
        if change.get("c") is None:
            # 推不出来就要说清楚为什么，否则下一个人只会看到「H 是 null」而不知道卡在哪。
            result["hint"] = ((result.get("hint") or "") +
                              " cΔ 不可测：" + str(change.get("note") or "")).strip()
    if density:
        result["defectDensityDerivation"] = density
        if density.get("d") is None:
            result["hint"] = ((result.get("hint") or "") +
                              " d 不可测：" + str(density.get("note") or "")).strip()
    if mttr:
        result["mttrDerivation"] = mttr
        if mttr.get("tau") is None:
            result["hint"] = ((result.get("hint") or "") +
                              " τ 不可测：" + str(mttr.get("note") or "")).strip()
    if feedback:
        result["feedbackLatencyDerivation"] = feedback
        if feedback.get("tfb") is None:
            result["hint"] = ((result.get("hint") or "") +
                              " tfb 不进 H：" + str(feedback.get("note") or "")).strip()

    if args.write and m["status"] == "ok":
        entry = {"at": result["measured_at"], "week": args.week, "risk": args.risk,
                 "H": m["H"], "band": m["band"]}
        try:
            entry.update({k: m["values"].get(k) for k in W})
            # 证据随条目落盘：没有 evidence 的历史只能当故事，`--verify-history` 会把它算未通过。
            entry["evidence"] = build_evidence(m)
            if args.intervention:
                # 不记录干预，`成熟度.py` 的自适应证据永远是 0，M5 结构上不可达——
                # 「改变了什么、凭什么」必须是数据的一部分，不是复盘里的口头补充。
                entry["interventions"] = "；".join(args.intervention)
            result["written"] = str(write_metrics(project, entry))
        except MetricsCorrupted as exc:
            return _corrupt(exc)

    print(json.dumps(result, ensure_ascii=False))
    if m["status"] != "ok":
        return 3
    return 3 if m.get("band") == "alert" else 0


if __name__ == "__main__":
    sys.exit(main())
