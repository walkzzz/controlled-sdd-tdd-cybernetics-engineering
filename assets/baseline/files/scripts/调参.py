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

**一格一档**：`.csiv/thresholds.json` 用 `byRisk` 给每个风险档各留一格（schema 2）。理由有两条，
都是真实翻车：① 单槽文件写在 fin 上就把 b2b 的调整整块抹掉，日志还留着「调过」，实际已按起点判；
② 冷却期若不分档，项目从内部工具升到金融档那天，最该立即收紧的动作会被上一档的调整冻住两周。
所以写入只改本档那格，冷却期只看本档上次调整；复核时若发现「日志说调过、生效值不是它」，
判 `not-in-effect`（退 3）——记录与生效状态的分歧，正是本 Skill 最该抓的东西，不该自己制造。
修法是 `--rebuild`（不是手改 JSON）：按日志把本档最后一条调整重新落成生效值，且**保留原时间线**——
把 `changedAt` 改成现在会顺手重置冷却期、把复核窗口整体后移，等于借「重建」偷偷续一次观察期。

还有一类漏洞不在单条调整上，而在链条上：**前一条还没等到 14 天复核就被下一次盖掉**。
这时判 `unreviewed-chain`（`chain-unverified`）——「调了又调、一次没验」，报告里必须点名。

调整本身也是干预，所以还要有**后半段**（v1.35.0 `--review`）：调完两周后用实测值评价这次调整
有没有用，并给出「保留 / 回滚 / 升级」三种结论——只调不评，等于开环发射器：
- `effective`：放宽后实测仍达**旧**阈值（放宽没代价），或收紧后实测已达**新**阈值（收紧推动了改进）。
- `marginal`：实测落在新旧阈值之间（放宽吃掉的只是余量 / 收紧还在改进路上）。
- `rollback-needed`：**放宽**后实测连**新**阈值都不达 → 放宽只换来一次自由落体，回滚（`--rollback`）。
- `escalate`：**收紧**后实测仍在**新**阈值之外 → 阈值不是瓶颈，回滚会把暴露盖回去，必须停线/升级干预。

> 为什么不用 H 判调整效果：H 是七维观测的函数，与阈值无关；阈值只改「判红判绿」。
> 用 H 评价调参，逻辑上就问错了对象——所以这里逐维度比「实测值 vs 新旧阈值」。

用法：
    python3 scripts/调参.py <项目根> [--risk b2b] [--json]      # 只看建议，不写盘
    python3 scripts/调参.py <项目根> --risk b2b --apply        # 落盘（受 cooldown 约束）
    python3 scripts/调参.py <项目根> --review [--rollback]     # 评价历史调整；--rollback 撤销放宽无效那次
    python3 scripts/调参.py <项目根> --rebuild                 # 判了 not-in-effect 之后的修法：按日志重建生效值
退出码：0 有建议（hold 也算）/ 全部调整有效；3 cooldown 拒绝落盘、需回滚/升级/重建；2 参数/项目错误或样本不足。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SKILL_ROOT = Path(__file__).resolve().parent.parent
MIN_WEEKS = 3          # 少于 3 周的历史只够看趋势，不够改阈值
COOLDOWN_DAYS = 14     # 理论：每次调整后至少观察两周
TREND_LOOKBACK = 4     # 判「连续上升」最多回看几周
REVIEW_AFTER_DAYS = 14  # 调整后至少两周才评价，和冷却期同一个道理
POST_MIN_WEEKS = 2      # 至少两周调整后观测才配下结论
HIGHER_BETTER = {"c"}   # 变更覆盖率越高越好；e / tfb / f 越低越好
DRIFT_LOG = "threshold-drift.jsonl"  # 漂移观测台账：记「被观测到的样子」，与记「人做的决定」的日志分开
DRIFT_KEEP = 200        # 台账只留近期证据；审计底稿是 thresholds-log.jsonl，不是它
REVIEW_LOG = "threshold-review.jsonl"  # 复核结论史：判「结论有没有在无处置的情况下变好」（假绿探测）
REVIEW_KEEP = 120       # 结论史按周追加，留两年足够判断翻转；不是数据湖
CHURN_WINDOW_DAYS = 28  # 判「有人在抢」只看近 28 天的观测：更早的当成已处置的历史，否则修好也永不消停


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


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days_between(a: Any, b: Any) -> Optional[float]:
    """两个时刻相差几天（a→b）；任一不可解析就不给数——不给数比给 0 强，0 会被读成「刚刚」。"""
    ta, tb = _parse_at(a), _parse_at(b)
    if ta is None or tb is None:
        return None
    return round((tb - ta).total_seconds() / 86400.0, 1)


def _measured(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [h for h in (doc.get("history") or [])
            if isinstance(h, dict) and isinstance(h.get("H"), (int, float))]


def _read_state(project: Path) -> tuple:
    """读 `.csiv/thresholds.json` 原文。返回 (doc, 错误串)；错误串非空表示「读不懂」。

    只读不猜：读不懂时调用方必须停手，而不是当成空状态继续写——空状态一写，
    别档的调整就被永久删掉，且没有任何地方会报错。
    """
    tf = project / ".csiv" / "thresholds.json"
    if not tf.exists():
        return {}, None
    try:
        d = json.loads(tf.read_text(encoding="utf-8"))
    except Exception as exc:                        # noqa: BLE001
        return {}, "thresholds.json 不可解析（%s）" % exc
    if not isinstance(d, dict):
        return {}, "thresholds.json 顶层不是对象"
    return d, None


def _write_state(project: Path, risk: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """只写**本档那一格**：`byRisk[risk]` 更新，其余档原样保留，顶层镜像最近一次写入。

    为什么不是整文件覆盖：schema 1 只有一个槽，写 fin 会把 b2b 的调整静默抹掉——日志里
    还留着「b2b 调过」，实际已按理论起点判。一个以「发现静默分歧」为业的工具，不该自己造分歧。
    """
    me = _load("度量.py")
    csiv = project / ".csiv"
    tf = csiv / "thresholds.json"
    doc, err = _read_state(project)
    if err:
        return {"status": "state-corrupt", "reason": err,
                "note": "状态文件读不懂就绝不覆盖：覆盖一次等于把别档的调整整块删掉。"
                        "先修好或移走 .csiv/thresholds.json（上一版在 .bak）"}
    slots = me.threshold_slots(doc)
    slots[str(risk)] = {k: payload.get(k) for k in
                        ("thresholds", "before", "changedAt", "basis", "status")
                        if payload.get(k) is not None}
    out: Dict[str, Any] = {"schema": 2, "byRisk": slots, "risk": risk,
                          "thresholds": payload["thresholds"], "before": payload.get("before"),
                          "changedAt": payload["changedAt"], "basis": payload.get("basis"),
                          "appliedBy": payload.get("appliedBy")}
    if payload.get("status"):
        out["status"] = payload["status"]            # 顶层镜像：老读者与回滚判据都看这一行
    csiv.mkdir(parents=True, exist_ok=True)
    tmp = csiv / "thresholds.json.tmp"
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    if tf.exists():
        (csiv / "thresholds.json.bak").write_bytes(tf.read_bytes())
    tmp.replace(tf)
    return {"status": "written", "path": str(tf), "slots": sorted(slots),
            "preserved": sorted(r for r in slots if r != str(risk))}


def drift_history(project: Path) -> List[Dict[str, Any]]:
    """读漂移观测台账 `.csiv/threshold-drift.jsonl`：谁在什么时候看见「记录≠生效」。

    为什么另开一份台账，而不复用 thresholds-log.jsonl：那份日志记的是**人做的决定**
    （调了、回滚了、重建了），这份记的是**系统被观测到的样子**（第 3 周去核对，生效值是 X）。
    混在一起，就无法回答「没人动过它，它是自己变的吗」——而这正是判断「另一个写入者」的唯一线索。

    台账是**追加型观测记录**，坏了不致命：解析不了一行只丢那一行，不因一行手写坏而整份判不出。
    """
    p = project / ".csiv" / DRIFT_LOG
    out: List[Dict[str, Any]] = []
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:                        # noqa: BLE001 - 观测行坏了只丢这一行
                continue
            if isinstance(d, dict) and d.get("changedAt") is not None:
                out.append(d)
    return out


def record_drift(project: Path, obs: Dict[str, Any]) -> Dict[str, Any]:
    """把一次「记录≠生效」的观测落账（同一天、同档、同 changedAt、**同一个错值**只留最后一条）。

    去重理由是防灌水：人一天跑三次巡检看到同一个错值，不该算三次观测，否则「观测到两种不同值」
    会被自己刷出来。所以指纹里带上了生效值本身——**同一天里值真的变了，就是要记两条**：
    一天内 A→B 的翻转不是噪声，是有人正在改文件，恰恰最该被抓。
    台账保留最近 `DRIFT_KEEP` 条：它是判断漂移的近期证据，不是审计底稿（审计底稿是 thresholds-log）。
    """
    if not isinstance(obs, dict) or not obs.get("changedAt"):
        return {"status": "skipped", "reason": "观测缺 changedAt：不记（不知道在说哪次调整）"}
    path = project / ".csiv" / DRIFT_LOG
    rows = drift_history(project)

    def _fp(active: Any) -> str:
        return json.dumps(active or {}, sort_keys=True, ensure_ascii=False)

    day = str(obs.get("at") or "")[:10]
    key = (day, str(obs.get("risk") or ""), str(obs.get("changedAt")), _fp(obs.get("active")))
    same = [r for r in rows
            if (str(r.get("at") or "")[:10], str(r.get("risk") or ""),
                str(r.get("changedAt")), _fp(r.get("active"))) == key]
    if same:
        rows[rows.index(same[-1])] = obs             # 同一天同一件事同一取值：覆盖，不追加
        act = "updated"
    else:
        rows.append(obs)
        act = "appended"
    rows = rows[-DRIFT_KEEP:]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                   encoding="utf-8", newline="\n")
    tmp.replace(path)
    return {"status": act, "path": str(path), "rows": len(rows)}


def suspects(project: Path, risk: str, changedAt: Optional[str] = None) -> Dict[str, Any]:
    """「先查谁在写」要给出嫌疑人，而不是让人自己猜。

    判出 state-churn 之后，最有用的下一句是「去看哪个提交/谁的手改」，而不是「请排查」。
    这里只做**取证**，不做归因：文件 mtime、git 上最后一次改动该文件的提交、工作区是否还有
    未提交改动、以及台账里这个槽出现过的取值时间线。任何一项拿不到就写拿不到——
    取证失败不等于没问题，也不许用「未知」冒充「没有」。
    """
    tf = project / ".csiv" / "thresholds.json"
    out: Dict[str, Any] = {"status": "unavailable", "file": str(tf), "mtime": None,
                           "commit": None, "dirty": None, "observed": [], "note": ""}
    if tf.exists():
        out["mtime"] = datetime.fromtimestamp(tf.stat().st_mtime, timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")
    rel = ".csiv/thresholds.json"
    try:
        log = subprocess.run(["git", "-C", str(project), "log", "-1",
                              "--format=%h%x09%an%x09%ad%x09%s", "--date=iso", "--", rel],
                             capture_output=True, text=True, timeout=10)
        if log.returncode == 0:
            line = (log.stdout or "").strip()
            if line:
                parts = line.split("\t")
                out["commit"] = {"sha": parts[0], "author": parts[1] if len(parts) > 1 else None,
                                 "date": parts[2] if len(parts) > 2 else None,
                                 "subject": parts[3] if len(parts) > 3 else None}
                st = subprocess.run(["git", "-C", str(project), "status", "--porcelain", "--", rel],
                                    capture_output=True, text=True, timeout=10)
                if st.returncode == 0:
                    out["dirty"] = bool((st.stdout or "").strip())
                out["status"] = "ok"
                out["note"] = ("最后一次改动来自提交 %s（%s）%s"
                               % (out["commit"]["sha"], out["commit"]["author"],
                                  "；但工作区还有未提交改动——最可能是手改或脚本在写"
                                  if out["dirty"] else ""))
            else:
                out["status"] = "no-commit"
                out["note"] = ("这个文件从未被提交过：改动只能来自工作区（手改 / 脚本 / 流水线），"
                               "看 mtime %s" % out["mtime"])
        else:
            out["note"] = "git 调用失败（%s）：只能看 mtime" % ((log.stderr or "").strip()[:120])
    except Exception as exc:                          # noqa: BLE001 - 取证失败不能带崩复核
        out["note"] = "没有可用的 git（%s）：只能看 mtime %s" % (exc, out["mtime"])
    out["observed"] = [{"at": o.get("at"), "active": o.get("active")}
                       for o in drift_history(project)
                       if str(o.get("risk") or "") == risk
                       and (changedAt is None or str(o.get("changedAt")) == str(changedAt))]
    return out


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

    # 冷却期：按**本档**算。别档的调整不冻本档——项目从内部工具升到金融档，第一件该做的事
    # 就是立即收紧；若被上一档的冷却期冻住两周，等于升档当天没有门禁（这比误报更坏：
    # 它看上去像「守规矩」）。
    cooldown: Dict[str, Any] = {"active": False}
    doc, st_err = _read_state(project)
    mine = me.threshold_slot(doc, risk)
    if st_err:
        cooldown = {"active": False, "stateUnreadable": st_err,
                    "note": "状态文件读不懂：冷却期无法判定，按「无冷却」看，但落盘会被拒绝（先修文件）"}
    elif mine:
        changed = _parse_at(mine.get("changedAt"))
        if changed is not None:
            days = round((_now() - changed).total_seconds() / 86400.0, 2)
            cooldown = {"active": days < COOLDOWN_DAYS, "daysSince": days,
                        "lastChangedAt": mine.get("changedAt"), "risk": risk}
    others = {r: s.get("changedAt") for r, s in me.threshold_slots(doc).items()
              if r != str(risk) and isinstance(s, dict) and s.get("changedAt")}
    if others and not mine:
        cooldown["otherRiskAdjusted"] = others
        cooldown["note"] = ("上次调整属于 %s 档，与本档无关：冷却期按档算，本档从未调整过"
                            % "、".join(sorted(others)))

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


def _append_log(project: Path, rec: Dict[str, Any]) -> None:
    """把一条调整记录追加到 `.csiv/thresholds-log.jsonl`（只追加，不改旧行）。

    为什么单独记日志：`thresholds.json` 只保留**当前**生效值，旧的一次调整会被下一次覆盖，
    而「调过几次、每次结果如何」正是复核要用的东西——写在单一文件里等于每次都销毁上一次的证据。
    """
    p = project / ".csiv" / "thresholds-log.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _read_log(project: Path) -> List[Dict[str, Any]]:
    p = project / ".csiv" / "thresholds-log.jsonl"
    out: List[Dict[str, Any]] = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                out.append(d if isinstance(d, dict) else {"_corrupt": line[:120]})
            except Exception:                        # noqa: BLE001
                out.append({"_corrupt": line[:120]})
    if not out:
        # 兼容 1.34.0：那时只写 thresholds.json，没有日志。用当前生效值合成一条，
        # 不猜更早的历史（猜出来的时间线比没有时间线更坏）。
        tf = project / ".csiv" / "thresholds.json"
        if tf.exists():
            try:
                d = json.loads(tf.read_text(encoding="utf-8"))
                if isinstance(d.get("thresholds"), dict) and isinstance(d.get("before"), dict):
                    out.append({"schema": 1, "risk": d.get("risk"),
                                "before": d["before"], "thresholds": d["thresholds"],
                                "changedAt": d.get("changedAt"), "basis": d.get("basis"),
                                "synthetic": True})
            except Exception:                        # noqa: BLE001
                pass
    return out


def _passes(dim: str, v: float, th: float) -> bool:
    return v >= th if dim in HIGHER_BETTER else v <= th


def review_adjustments(project: Path, risk: Optional[str] = None,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """评价历史调整：每个维度比「调整后两周实测均值」与「旧阈值 / 新阈值」。

    三种结论刻意分开，因为它们对应三种完全不同的下一步：
    - 放宽无效（`rollback-needed`）→ 回滚，别再自我纵容；
    - 收紧无效（`escalate`）→ 升级干预/停线，**不能回滚**（回滚等于把刚暴露的问题盖回去）；
    - 落在中间（`marginal`）→ 继续观察，别急着再动。

    `risk` 给了就只评价同档记录：不同风险档的阈值不是同一把尺子（内部工具 60% 与金融 90%
    混在一起比，会把「金融档该收紧」读成「内部档放宽过头」）。异档记录标 `risk-mismatch`
    留痕但不评价——和 `度量.py` 换档不沿用旧覆盖是同一条纪律。
    """
    me = _load("度量.py")
    now = now or _now()
    log = _read_log(project)
    if not log:
        return {"status": "no-adjustments", "reviews": [],
                "note": "本项目没有阈值调整记录：没有调整就没有可复核的东西"}
    try:
        doc = me.load_history(project)
    except Exception as exc:                          # noqa: BLE001
        return {"status": "metrics-corrupted", "reason": str(exc), "reviews": [],
                "note": "历史损坏时拒绝评价调整：看不见数就说「有效」是最坏的一种撒谎"}
    hist = [h for h in (doc.get("history") or [])
            if isinstance(h, dict) and isinstance(h.get("H"), (int, float))]
    # 「日志 ↔ 生效值」的一致性前置：复核一份**没在生效**的调整，结论再漂亮也是评纸面。
    state_doc, state_err = _read_state(project)
    rolled_back_at = {a.get("rolledBackAdjustment") for a in log
                      if a.get("status") == "rollback" and a.get("rolledBackAdjustment")}
    latest_by_risk: Dict[str, Any] = {}
    for a in log:
        if a.get("_corrupt") or a.get("status") in ("rollback", "rebuild"):
            continue
        latest_by_risk[str(a.get("risk") or "")] = a.get("changedAt")
    # 同一处调整被重建 ≥2 次 = 有别的写入者在改同一个文件。这不是「一致性」问题，是「谁在写」问题：
    # 再判「有效/无效」都建立在会被抹掉的值上，所以先报冲突，不评价。
    rebuilds: Dict[Any, List[Dict[str, Any]]] = {}
    for a in log:
        if a.get("status") == "rebuild" and not a.get("_corrupt"):
            rebuilds.setdefault(a.get("changedAt"), []).append(a)
    reviews: List[Dict[str, Any]] = []
    for adj in log:
        if adj.get("_corrupt"):
            reviews.append({"status": "log-corrupt", "raw": adj["_corrupt"],
                            "note": "日志行不可解析：这条调整无法复核，必须手补"})
            continue
        if adj.get("status") == "rollback":
            reviews.append({"status": "rolled-back", "changedAt": adj.get("changedAt"),
                            "note": "这条是回滚记录，不再评价"})
            continue
        if adj.get("status") == "rebuild":
            reviews.append({"status": "re-materialized", "changedAt": adj.get("changedAt"),
                            "note": "这条是重建记录（把日志里的调整重新落成生效值），不是新调整，不评价"})
            continue
        rec_risk = str(adj.get("risk") or "")
        if risk and rec_risk and rec_risk != risk:
            reviews.append({"status": "risk-mismatch", "changedAt": adj.get("changedAt"),
                            "recordRisk": rec_risk, "risk": risk,
                            "note": "记录属于 %s 档，当前按 %s 档看：不同档的阈值不是同一把尺子，不评价"
                                    % (rec_risk, risk)})
            continue
        if adj.get("changedAt") in rolled_back_at:
            reviews.append({"status": "rolled-back", "changedAt": adj.get("changedAt"),
                            "note": "这条调整已被回滚记录撤销：阈值已写回旧值，不再评价"})
            continue
        latest = latest_by_risk.get(rec_risk)
        rb_here = rebuilds.get(adj.get("changedAt")) or []
        if len(rb_here) >= 2:
            snap = next((r.get("snapshot") for r in reversed(rb_here)
                         if isinstance(r.get("snapshot"), dict)), {})
            reviews.append({"status": "state-churn", "changedAt": adj.get("changedAt"),
                            "rebuildCount": len(rb_here), "snapshot": snap,
                            "note": "这条调整已被重建 %d 次：值被反复抹掉，说明有别的写入者在改同一个"
                                    "thresholds.json（另一条流水线 / 手改 / 分支合并）。"
                                    "先查谁在写，再谈这条调整有没有用" % len(rb_here)})
            continue
        if latest and latest != adj.get("changedAt"):
            # 「被取代」有两种，必须分开：等到 14 天窗口再被取代（复核过了，只是结论被推翻），
            # 与「窗口还没打开就被下一次盖掉」（这条调整从未被验证——调了又调，全靠感觉）。
            t_a, t_b = _parse_at(adj.get("changedAt")), _parse_at(latest)
            gap = round((t_b - t_a).total_seconds() / 86400.0, 2) if (t_a and t_b) else None
            post_n = len([h for h in hist if t_a and (_parse_at(h.get("at")) or t_a) > t_a
                          and (t_b is None or (_parse_at(h.get("at")) or t_b) <= t_b)])
            unverified = (gap is not None and gap < REVIEW_AFTER_DAYS) or post_n < POST_MIN_WEEKS
            if unverified:
                reviews.append({"status": "unreviewed-chain", "changedAt": adj.get("changedAt"),
                                "supersededBy": latest, "gapDays": gap, "postWeeksBefore": post_n,
                                "note": "距下一次调整只隔 %s 天、其间只有 %d 周观测就被取代："
                                        "14 天复核窗口都没打开，这条调整从未被验证"
                                        % (gap, post_n)})
                continue
            reviews.append({"status": "superseded", "changedAt": adj.get("changedAt"),
                            "supersededBy": latest, "gapDays": gap,
                            "note": "已被同档 %s 的调整取代：评价它等于建议退回一个已被否掉的结论"
                                    % latest})
            continue
        if not state_err and rec_risk:
            slot = me.threshold_slot(state_doc, rec_risk)
            want = adj.get("thresholds") if isinstance(adj.get("thresholds"), dict) else {}
            got = (slot or {}).get("thresholds")
            got = got if isinstance(got, dict) else {}
            same = bool(want) and all(k in got and abs(float(got[k]) - float(v)) <= 1e-9
                                      for k, v in want.items())
            if not same:
                dims_bad = sorted(k for k in want
                                  if k not in got or abs(float(got.get(k, float("nan"))) - float(want[k])) > 1e-9)
                obs = {"at": _now_iso(), "risk": rec_risk, "changedAt": adj.get("changedAt"),
                       "activeChangedAt": (slot or {}).get("changedAt"),
                       "active": dict(got), "recorded": dict(want), "diffDims": dims_bad}
                # 关键判据不在「这一次不一致」，而在「以前是不是另一个错值」：同一处状态先被抹成 A、
                # 又被抹成 B，中间没人跑过 --rebuild，也是**有别的写入者**——只是没人替他记账。
                # 之前的实现只数 rebuild 条数，于是「别人删了文件、没人重建」永远只报 not-in-effect，
                # 一直报到大家习惯为止。
                raw_seen = [o for o in drift_history(project)
                            if str(o.get("risk") or "") == rec_risk
                            and str(o.get("changedAt")) == str(adj.get("changedAt"))]
                # 只看近期：修好之后台账里的旧取值还在，永久累计会让这个项目永远 churn，
                # 那等于把「已处置」的历史当成「还没完」的证据——和伪造历史一样坏，只是方向相反。
                cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=CHURN_WINDOW_DAYS)
                seen = [o for o in raw_seen
                        if (_parse_at(o.get("at")) or cutoff) >= cutoff]
                vals = sorted({json.dumps(o.get("active") or {}, sort_keys=True, ensure_ascii=False)
                               for o in seen} | {json.dumps(dict(got), sort_keys=True, ensure_ascii=False)})
                src = []
                if len(rb_here) >= 2:
                    src.append("rebuild")
                if len(vals) >= 2:
                    src.append("drift")
                if src:
                    reviews.append({"status": "state-churn", "changedAt": adj.get("changedAt"),
                                    "rebuildCount": len(rb_here), "source": src,
                                    "observedValues": len(vals), "observation": obs,
                                    "suspects": suspects(project, rec_risk, adj.get("changedAt")),
                                    "snapshot": (obs if not rb_here else
                                                 next((r.get("snapshot") for r in reversed(rb_here)
                                                       if isinstance(r.get("snapshot"), dict)), obs)),
                                    "note": "这条调整的生效值在变（%s）：%s。值不会自己变，"
                                            "说明有别的写入者在改同一个 thresholds.json"
                                            "（另一条流水线 / 手改 / 分支合并）。先查谁在写，再谈这条调整有没有用"
                                            % ("+".join(src),
                                               "被重建 %d 次" % len(rb_here) if "rebuild" in src else
                                               "被观测到 %d 种不同的生效值" % len(vals))})
                    continue
                persist = _days_between(raw_seen[0].get("at") if raw_seen else obs.get("at"),
                                        obs.get("at"))
                reviews.append({"status": "not-in-effect", "changedAt": adj.get("changedAt"),
                                "activeChangedAt": (slot or {}).get("changedAt"),
                                "active": dict(got), "recorded": dict(want),
                                "observation": obs, "persistedDays": persist,
                                "note": "日志说这条调过，但 %s 档当前生效值不是它（生效来自 %s）："
                                        "调整被覆盖或状态丢失，必须重建——否则「调过阈值」只是纸面事实"
                                        % (rec_risk, (slot or {}).get("changedAt") or "无任何生效槽")})
                continue
        before = adj.get("before") if isinstance(adj.get("before"), dict) else {}
        after = adj.get("thresholds") if isinstance(adj.get("thresholds"), dict) else {}
        dims = [k for k in ("c", "e", "tfb", "f")
                if isinstance(before.get(k), (int, float)) and isinstance(after.get(k), (int, float))
                and abs(float(after[k]) - float(before[k])) > 1e-9]
        changed_at = _parse_at(adj.get("changedAt"))
        if changed_at is None or not dims:
            reviews.append({"status": "unusable", "changedAt": adj.get("changedAt"),
                            "note": "缺少调整时间或没有任何维度真的变了：这条记录证明不了什么"})
            continue
        age = round((now - changed_at).total_seconds() / 86400.0, 2)
        if age < REVIEW_AFTER_DAYS:
            reviews.append({"status": "not-due", "changedAt": adj.get("changedAt"),
                            "daysSince": age, "needDays": REVIEW_AFTER_DAYS,
                            "note": "调整不足两周：现在评价只会评价噪声"})
            continue
        post = [h for h in hist if (_parse_at(h.get("at")) or changed_at) > changed_at]
        if len(post) < POST_MIN_WEEKS:
            reviews.append({"status": "insufficient-post", "changedAt": adj.get("changedAt"),
                            "postWeeks": len(post), "needWeeks": POST_MIN_WEEKS,
                            "note": "调整后观测不足两周：先攒数，别用一周的波动判一次调整的生死"})
            continue
        window = post[-POST_MIN_WEEKS:]
        per: Dict[str, Any] = {}
        for k in dims:
            vals = [float(h[k]) for h in window if isinstance(h.get(k), (int, float))]
            if not vals:
                per[k] = {"status": "missing", "note": "这两周没有该维度实测值"}
                continue
            v = round(sum(vals) / len(vals), 4)
            b, a = float(before[k]), float(after[k])
            stricter = a > b if k in HIGHER_BETTER else a < b
            if stricter:
                st = "effective" if _passes(k, v, a) else (
                    "marginal" if _passes(k, v, b) else "failed")
            else:
                st = "effective" if _passes(k, v, b) else (
                    "marginal" if _passes(k, v, a) else "failed")
            per[k] = {"status": st, "observed": v, "before": b, "after": a,
                      "direction": "stricter" if stricter else "looser"}
        stats = [x["status"] for x in per.values() if x["status"] != "missing"]
        if not stats:
            reviews.append({"status": "insufficient-post", "changedAt": adj.get("changedAt"),
                            "dims": per, "note": "变化维度两周内都没有实测值：无法评价"})
            continue
        failed = [k for k, x in per.items() if x["status"] == "failed"]
        looser_failed = [k for k in failed if per[k]["direction"] == "looser"]
        if failed and looser_failed:
            verdict = "rollback-needed"
        elif failed:
            verdict = "escalate"
        elif "marginal" in stats:
            verdict = "marginal"
        else:
            verdict = "effective"
        rec: Dict[str, Any] = {"status": verdict, "changedAt": adj.get("changedAt"),
                               "daysSince": age, "dims": per, "failed": failed,
                               "windowWeeks": len(window)}
        if verdict == "rollback-needed":
            rec["rollbackTo"] = {k: per[k]["before"] for k in looser_failed if k in per}
            rec["note"] = ("放宽后实测连新阈值都没守住（%s）：放宽只换来一次自由落体，回滚到旧阈值"
                           % "、".join("%s=%.4f" % (k, per[k]["observed"]) for k in looser_failed))
        elif verdict == "escalate":
            rec["action"] = "停线 / 升级干预"
            rec["note"] = ("收紧后实测仍在新阈值之外（%s）：阈值不是瓶颈，回滚会把刚暴露的问题盖回去——"
                           "要停线或升级干预，不要动阈值"
                           % "、".join("%s=%.4f" % (k, per[k]["observed"]) for k in failed))
        elif verdict == "marginal":
            rec["note"] = "实测落在新旧阈值之间：调整站得住但余量被吃掉了，继续观察，别急着再动"
        else:
            rec["note"] = "调整有效：放宽没让指标掉出旧标准 / 收紧已把指标推进到新标准内"
        reviews.append(rec)

    need = [r for r in reviews if r["status"] in ("rollback-needed", "escalate")]
    inactive = [r for r in reviews if r["status"] == "not-in-effect"]
    churn = [r for r in reviews if r["status"] == "state-churn"]
    chain = [r for r in reviews if r["status"] == "unreviewed-chain"]
    short = [r for r in reviews if r["status"] == "insufficient-post"]
    recovered = _recovery_check(project, reviews, log)
    rewind = _obs_rewind_check(project)
    if recovered:
        # 只说「先查是谁改的」等于把排查原样退回给人；变好也要给到具体文件与提交。
        sp = recovery_suspects(project)
        for r in reviews:
            if r.get("verdictJump"):
                r["recoverySuspects"] = sp
    if need:
        status = "rollback-needed" if any(r["status"] == "rollback-needed" for r in need) else "escalate"
    elif churn:
        status = "state-churn"
    elif recovered:
        status = "unexplained-recovery"
    elif inactive:
        status = "not-in-effect"
    elif short:
        status = "insufficient-post"
    elif any(r["status"] in ("log-corrupt", "unusable") for r in reviews):
        status = "partial"
    elif all(r["status"] == "risk-mismatch" for r in reviews):
        status = "risk-mismatch"
    elif chain:
        status = "chain-unverified"
    elif any(r["status"] == "marginal" for r in reviews):
        status = "marginal"
    elif any(r["status"] == "effective" for r in reviews):
        status = "effective"
    else:
        status = "not-due"
    return {"status": status, "at": _now_iso(), "risk": risk, "reviews": reviews,
            "rollbackCandidates": [r["changedAt"] for r in reviews if r["status"] == "rollback-needed"],
            "escalations": [r["changedAt"] for r in reviews if r["status"] == "escalate"],
            "inactive": [r["changedAt"] for r in inactive],
            "churns": [r["changedAt"] for r in churn],
            "recovered": recovered,
            "observationRewind": rewind,
            "unreviewedChain": [r["changedAt"] for r in chain]}


def review_history(project: Path) -> List[Dict[str, Any]]:
    """读复核结论史 `.csiv/threshold-review.jsonl`：每周的结论本身也是证据。

    不复盘结论史，就只能看见「这一周的样子」：上周判 `rollback-needed`、这周判 `effective`，
    报告上一切正常，没人会问「中间做了什么让它变好的」。而答案很可能是「什么都没做，
    只是文件被人换回去了」——那是假绿，最贵的一种绿。
    """
    p = project / ".csiv" / REVIEW_LOG
    out: List[Dict[str, Any]] = []
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:                        # noqa: BLE001 - 坏行只丢该行
                continue
            if isinstance(d, dict) and isinstance(d.get("reviews"), list):
                out.append(d)
    return out


def record_review(project: Path, rev: Dict[str, Any]) -> Dict[str, Any]:
    """把本次复核的结论摘要落史（同一天同一结论只留一条）。

    只存摘要（`changedAt` + `status` + `source`），不存整份 dims：结论史是用来判「翻转」的，
    不是又一个数据湖。真正的证据仍在 metrics 与 thresholds-log 里，需要时按 `changedAt` 回查。
    """
    rows = review_history(project)
    at = str(rev.get("at") or _now_iso())
    entry = {"at": at, "risk": rev.get("risk"), "status": rev.get("status"),
             "obs": _obs_fingerprint(project),
             "reviews": [{"changedAt": r.get("changedAt"), "status": r.get("status"),
                          "source": r.get("source")}
                         for r in (rev.get("reviews") or [])
                         if r.get("changedAt") is not None]}
    key = (at[:10], entry["risk"], entry["status"],
           tuple((x["changedAt"], x["status"]) for x in entry["reviews"]))
    for i, r in enumerate(rows):
        if (str(r.get("at") or "")[:10], r.get("risk"), r.get("status"),
                tuple((x.get("changedAt"), x.get("status"))
                      for x in (r.get("reviews") or []))) == key:
            rows[i] = entry
            break
    else:
        rows.append(entry)
    rows = rows[-REVIEW_KEEP:]
    path = project / ".csiv" / REVIEW_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                   encoding="utf-8", newline="\n")
    tmp.replace(path)
    return {"status": "recorded", "path": str(path), "rows": len(rows)}


def _recovery_check(project: Path, reviews: List[Dict[str, Any]],
                    log: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """结论「无处置地变好」的探测：上周红、这周绿，中间没有任何 rollback/rebuild/apply。

    这不是「修好了」，而是「没有证据证明是谁让它变绿的」。两种可能都必须报：
    ① 有人手改了状态文件（那么下一次它就是新的 churn）；② 观测被换了（那么绿是假的）。
    有处置记录（回滚/重建/重新落盘）就放过——那是有据可查的变好。
    """
    hist = review_history(project)
    last: Dict[str, str] = {}
    for row in hist:                                  # 结论史按时间追加，后者覆盖前者
        for r in row.get("reviews") or []:
            if r.get("changedAt") is not None and r.get("status"):
                last[str(r.get("changedAt"))] = str(r.get("status"))
    if not last:
        return []
    fixed_at = sorted(str(a.get("changedAt")) for a in log
                      if a.get("status") in ("rollback", "rebuild")
                      or a.get("appliedBy") == "scripts/调参.py")
    bad = {"rollback-needed", "escalate", "state-churn", "not-in-effect"}
    good = {"effective", "marginal", "superseded", "unreviewed-chain"}
    out: List[Dict[str, Any]] = []
    for r in reviews:
        at = str(r.get("changedAt"))
        prev, cur = last.get(at), str(r.get("status"))
        if prev in bad and cur in good and not any(f > at for f in fixed_at):
            r["verdictJump"] = {"from": prev, "to": cur}
            out.append({"changedAt": at, "from": prev, "to": cur})
    return out


def _obs_fingerprint(project: Path) -> Dict[str, Any]:
    """观测史指纹：周数 + 最后一期的 `at`/`H`。

    为什么需要它：判「结论无处置地变好」时，第二种可能就是**观测被换了**——
    删掉几周难看的记录，均值自然变好，而阈值一个字都没改。光看「这周判绿」看不见这件事，
    必须把「上周有几周数据」和「这周有几周数据」放在一起比。
    """
    p = project / ".csiv" / "metrics.json"
    out: Dict[str, Any] = {"weeks": None, "lastAt": None, "lastH": None}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:                              # noqa: BLE001 - 读不到就如实报 None，不猜
        out["unreadable"] = True
        return out
    h = doc.get("history") if isinstance(doc, dict) else None
    if isinstance(h, list):
        out["weeks"] = len(h)
        if h and isinstance(h[-1], dict):
            out["lastAt"] = h[-1].get("at")
            out["lastH"] = h[-1].get("H")
    return out


def _obs_rewind_check(project: Path,
                      hist: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """观测史被截短：上次结论史记着 8 周、这次只剩 3 周 —— 绿是「少看了几期」换来的。

    只报**变少**与**最后一期往后退**，不报「变多」：变多是正常的每周累积。
    也不做归因：可能有人清库重建、可能换了数据源——两种都必须先说出来，
    因为在这之后的所有结论（不只是阈值那一条）都建立在更少的证据上。
    """
    hist = hist if hist is not None else review_history(project)
    prev = next((r.get("obs") for r in reversed(hist) if isinstance(r.get("obs"), dict)), None)
    cur = _obs_fingerprint(project)
    if not isinstance(prev, dict) or cur.get("weeks") is None:
        return None
    pw, cw = prev.get("weeks"), cur.get("weeks")
    pa, ca = prev.get("lastAt"), cur.get("lastAt")
    dropped = isinstance(pw, int) and isinstance(cw, int) and cw < pw
    rewound = bool(pa) and bool(ca) and str(ca) < str(pa)
    if not (dropped or rewound):
        return None
    return {"from": prev, "to": cur, "droppedWeeks": (pw - cw) if dropped else 0,
            "note": "观测史被截短（%s 周 -> %s 周，最后一期 %s -> %s）：更少的证据当然更容易变绿——"
                    "先补回历史，再谈任何阈值结论"
                    % (pw, cw, pa or "—", ca or "—")}


def _git_forensics(project: Path, rel: str) -> Dict[str, Any]:
    """单个文件的取证：mtime + 最后一次改动它的提交 + 工作区是否还有未提交改动。"""
    out: Dict[str, Any] = {"file": rel, "mtime": None, "commit": None, "dirty": None}
    f = project / rel
    try:
        if f.exists():
            out["mtime"] = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc) \
                .strftime("%Y-%m-%dT%H:%M:%SZ")
        lg = subprocess.run(["git", "-C", str(project), "log", "-1",
                             "--format=%h%x09%an%x09%ad%x09%s", "--date=iso", "--", rel],
                            capture_output=True, text=True, timeout=10)
        if lg.returncode == 0:
            line = (lg.stdout or "").strip()
            if line:
                parts = line.split("\t")
                out["commit"] = {"sha": parts[0],
                                 "author": parts[1] if len(parts) > 1 else None,
                                 "date": parts[2] if len(parts) > 2 else None,
                                 "subject": parts[3] if len(parts) > 3 else None}
                st = subprocess.run(["git", "-C", str(project), "status", "--porcelain", "--", rel],
                                    capture_output=True, text=True, timeout=10)
                if st.returncode == 0:
                    out["dirty"] = bool((st.stdout or "").strip())
            else:
                out["commit"] = "none"
    except Exception:                              # noqa: BLE001 - 取证失败只留 mtime，不冒充「没问题」
        pass
    return out


def recovery_suspects(project: Path) -> Dict[str, Any]:
    """「变好」也要给嫌疑人：谁最后动了阈值状态、谁最后动了观测数据。

    churn 的取证回答「谁在改阈值」；这一条回答「谁让结论变绿」。两者不是同一个文件：
    变绿更常见的原因是**观测侧**被动过（补录、删段、换数据源），所以两个文件都要看。
    """
    th = _git_forensics(project, ".csiv/thresholds.json")
    ob = _git_forensics(project, ".csiv/metrics.json")
    bits: List[str] = []
    for label, x in (("阈值状态", th), ("观测数据", ob)):
        c = x.get("commit")
        if isinstance(c, dict):
            bits.append("%s最后来自提交 %s（%s）%s"
                        % (label, c.get("sha"), c.get("author"),
                           "，且工作区还有未提交改动" if x.get("dirty") else ""))
        elif c == "none":
            bits.append("%s从未被提交过（只看 mtime %s）" % (label, x.get("mtime") or "—"))
        else:
            bits.append("%s无从取证（只能看 mtime %s）" % (label, x.get("mtime") or "—"))
    return {"thresholds": th, "observation": ob, "note": "；".join(bits)}


def _churn_gate(project: Path, risk: str) -> Optional[Dict[str, Any]]:
    """写盘前的统一守卫：本档正被人抢着改的时候，任何写动作都先停。

    为什么连回滚也要拦：回滚本身是一次写。文件同时有两方在写时，回滚要么被对方覆盖（白做），
    要么覆盖对方（制造新的不一致）——两种都会让下一次巡检判出更乱的 churn，而人只会看到
    「越修越乱」，然后彻底不再看这一行。**先停掉写入者，再动手**，顺序反了做多少都白做。
    """
    try:
        rev = review_adjustments(project, risk)
    except Exception:                                  # noqa: BLE001 - 守卫读不到就别挡路，交给下游守卫
        return None
    churn = [r for r in (rev.get("reviews") or []) if r.get("status") == "state-churn"]
    if not churn:
        return None
    sp = churn[-1].get("suspects") or {}
    return {"status": "state-churn", "risk": risk, "changedAt": churn[-1].get("changedAt"),
            "source": churn[-1].get("source"), "suspects": sp,
            "note": "本档阈值状态正被反复改动（%s）：先按取证把写入者停掉再动手——"
                    "现在写盘只会被覆盖，或者覆盖别人（%s）"
                    % ("、".join(churn[-1].get("source") or []),
                       sp.get("note") or "取证不可用")}


def rollback(project: Path, review: Dict[str, Any], note: str = "") -> Dict[str, Any]:
    """撤销一次「放宽无效」的调整：把阈值写回该次的 `before`，并留档。

    回滚不受 14 天冷却约束——那是防抖动的，回滚是纠错；但同样必须留档，
    否则「为什么阈值又变回去了」两周后会变成一脚悬案。
    """
    cands = [r for r in review.get("reviews") or [] if r["status"] == "rollback-needed"]
    if not cands:
        return {"status": "nothing-to-rollback",
                "note": "没有判为「放宽无效」的调整：收紧无效请升级干预，不要回滚"}
    gate = _churn_gate(project, str(review.get("risk") or "") or
                       str(next((a for a in _read_log(project)
                                 if a.get("changedAt") == cands[-1]["changedAt"]), {}).get("risk") or ""))
    if gate:
        return gate
    target = cands[-1]
    log = _read_log(project)
    src = next((a for a in reversed(log) if a.get("changedAt") == target["changedAt"]), None)
    if src is None:
        return {"status": "record-missing", "note": "日志里找不到这条调整的原始记录：不猜，手补"}
    before = src.get("before") or {}
    after = src.get("thresholds") or {}
    dims = list(target["dims"].keys())
    new_th = {k: (float(before[k]) if k in before else float(after[k])) for k in after}
    csiv = project / ".csiv"
    payload = {"schema": 1, "risk": src.get("risk"), "thresholds": new_th,
               "before": dict(after), "changedAt": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
               "basis": "回滚 %s 的调整：%s" % (target["changedAt"], target.get("note", "")),
               "note": note, "status": "rollback", "appliedBy": "scripts/调参.py"}
    wr = _write_state(project, str(src.get("risk") or ""), payload)
    if wr["status"] != "written":
        return {"status": wr["status"], "reason": wr.get("reason"), "note": wr.get("note")}
    rec = {"status": "rollback", "changedAt": payload["changedAt"], "before": dict(after),
           "thresholds": new_th, "basis": payload["basis"], "note": note,
           "rolledBackAdjustment": target["changedAt"], "dims": dims}
    _append_log(project, rec)
    return {"status": "rolled-back", "path": str(csiv / "thresholds.json"),
            "thresholds": new_th, "rolledBackAdjustment": target["changedAt"]}


def rebuild(project: Path, risk: str, note: str = "") -> Dict[str, Any]:
    """把本档最后一条调整**重新落成生效值**——`not-in-effect` 的唯一合法修法。

    为什么不能手改 JSON：手改等于让状态与日志各说一套，而没人知道改过——下次复核还是判不一致，
    于是这条偏差从此变成「大家都知道它红、都知道是手改的」的一行噪声。
    为什么保留原 `changedAt`：调整发生在那一刻。把时间改成现在会顺手重置 14 天冷却、
    并把复核窗口整体后移，等于用「重建」给自己续一次观察期——这正是本脚本要防的动作。
    """
    log = _read_log(project)
    recs = [a for a in log if not a.get("_corrupt") and a.get("status") not in ("rollback", "rebuild")
            and str(a.get("risk") or "") == risk]
    if not recs:
        return {"status": "no-records", "risk": risk,
                "note": "本档没有任何调整记录：没有可重建的东西（不是「重建成功」）"}
    src = recs[-1]
    want = src.get("thresholds") if isinstance(src.get("thresholds"), dict) else {}
    me = _load("度量.py")
    valid = {k: float(v) for k, v in want.items()
             if k in me.THRESHOLDS[risk] and isinstance(v, (int, float))}
    if not valid:
        return {"status": "record-unusable", "changedAt": src.get("changedAt"),
                "note": "这条记录里没有本档认得的阈值：重建出来的东西会比没有更坏，先修记录"}
    doc, err = _read_state(project)
    if err:
        return {"status": "state-corrupt", "reason": err,
                "note": "状态文件读不懂就绝不覆盖：先修好或移走 .csiv/thresholds.json（上一版在 .bak）"}
    slot = me.threshold_slot(doc, risk)
    got = (slot or {}).get("thresholds") if isinstance((slot or {}).get("thresholds"), dict) else {}
    if got and all(k in got and abs(float(got[k]) - v) <= 1e-9 for k, v in valid.items()):
        return {"status": "nothing-to-rebuild", "changedAt": src.get("changedAt"),
                "note": "生效值已经是这条调整：不需要重建"}
    # 反复重建 = 有人/有进程在和本脚本抢同一个文件。重建照做（值该恢复），但必须把它抬出来：
    # 同一处状态被抹掉两次，问题就不在「一致性检查」，而在「谁在写」。
    prev_rb = [a for a in log if a.get("status") == "rebuild" and str(a.get("risk") or "") == risk
               and a.get("changedAt") == src.get("changedAt")]
    snapshot = {"active": dict(got), "recorded": dict(valid),
                "activeChangedAt": (slot or {}).get("changedAt"),
                "diffDims": sorted(k for k in valid
                                   if k not in got or abs(float(got[k]) - valid[k]) > 1e-9)}
    churn = bool(prev_rb)
    payload = {"risk": risk, "thresholds": valid,
               "before": src.get("before") if isinstance(src.get("before"), dict) else {},
               "changedAt": src.get("changedAt"),
               "basis": src.get("basis") or "重建 %s 的生效值（原调整没有落成生效槽）"
                                             % src.get("changedAt"),
               "status": "rebuild", "appliedBy": "scripts/调参.py"}
    wr = _write_state(project, risk, payload)
    if wr["status"] != "written":
        return wr
    _append_log(project, {"schema": 1, "status": "rebuild", "risk": risk,
                          "before": payload["before"], "thresholds": valid,
                          "changedAt": src.get("changedAt"), "basis": payload["basis"],
                          "note": note, "snapshot": snapshot,
                          "rebuiltAt": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "appliedBy": "scripts/调参.py"})
    out: Dict[str, Any] = {"status": "rebuilt", "changedAt": src.get("changedAt"), "risk": risk,
                           "thresholds": valid, "path": wr["path"], "preserved": wr["preserved"],
                           "snapshot": snapshot,
                           "note": "生效值已按日志重建；时间线保持原样（没有偷续冷却期）"}
    if churn:
        out["status"] = "state-churn"
        out["rebuilt"] = True
        out["churnCount"] = len(prev_rb) + 1
        out["note"] = ("生效值第 %d 次被重建（同一 %s 的调整）：值已恢复，但这说明有别的写入者"
                       "在改同一个 .csiv/thresholds.json（另一条流水线 --apply / 手改 / 分支合并）。"
                       "先停掉那个写入者，否则下周还是这样"
                       % (len(prev_rb) + 1, src.get("changedAt")))
    return out


def slots_overview(project: Path) -> Dict[str, Any]:
    """各风险档的覆盖全貌：调过几次、最近一次、还在不在生效。

    为什么需要它：`--review` 与巡检都按**当前档**看（那是刻意的），于是多档项目只看得见自己那一格——
    别档调过 3 次、最近一次还丢了，报告里一个字都没有。分档看是判断，合起来看才是治理。
    """
    me = _load("度量.py")
    doc, err = _read_state(project)
    if err:
        return {"status": "state-corrupt", "reason": err, "slots": {}}
    slots = me.threshold_slots(doc)
    log = _read_log(project)
    counts: Dict[str, int] = {}
    last: Dict[str, Any] = {}
    for a in log:
        if a.get("_corrupt") or a.get("status") in ("rollback", "rebuild"):
            continue
        r = str(a.get("risk") or "")
        counts[r] = counts.get(r, 0) + 1
        last[r] = a
    out: Dict[str, Any] = {}
    for r in sorted(set(slots) | set(counts)):
        slot = slots.get(r) or {}
        rec = last.get(r) or {}
        rec_th = rec.get("thresholds") if isinstance(rec.get("thresholds"), dict) else {}
        slot_th = slot.get("thresholds") if isinstance(slot.get("thresholds"), dict) else {}
        same = bool(rec_th) and all(k in slot_th and abs(float(slot_th[k]) - float(v)) <= 1e-9
                                   for k, v in rec_th.items())
        out[r] = {"adjusted": counts.get(r, 0),
                  "lastChangedAt": rec.get("changedAt") or slot.get("changedAt"),
                  "hasSlot": bool(slot), "inEffect": bool(slot) and same,
                  "thresholds": slot_th or None}
    return {"status": "ok", "slots": out, "slotCount": len(slots),
            "adjustedRisks": sorted(counts)}


def apply_proposal(project: Path, prop: Dict[str, Any], note: str = "") -> Dict[str, Any]:
    """落盘：写 `.csiv/thresholds.json` 并把依据追加到最新一条历史的 `interventions`。"""
    if prop["status"] == "hold":
        return {"status": "nothing-to-apply", "note": "建议是 hold：不动阈值才是正确的动作"}
    gate = _churn_gate(project, prop["risk"])
    if gate:
        return gate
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
    wr = _write_state(project, prop["risk"], payload)
    if wr["status"] != "written":
        return {"status": wr["status"], "reason": wr.get("reason"), "note": wr.get("note")}
    # 追加调整日志：thresholds.json 只留当前值，旧的一次调整会被下一次覆盖，
    # 而「调过几次、每次结果如何」正是复核要用的证据。
    _append_log(project, {"schema": 1, "status": prop["status"], "risk": prop["risk"],
                          "before": prop["before"], "thresholds": prop["after"],
                          "changedAt": payload["changedAt"], "basis": prop["basis"],
                          "note": note, "appliedBy": "scripts/调参.py"})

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
    ap.add_argument("--review", action="store_true", help="评价历史调整（保留/回滚/升级）")
    ap.add_argument("--rollback", action="store_true", help="撤销判为「放宽无效」的那次调整")
    ap.add_argument("--rebuild", action="store_true",
                    help="把本档最后一条调整重新落成生效值（not-in-effect 的修法，保留原时间线）")
    ap.add_argument("--slots", action="store_true",
                    help="多档全貌：逐档报调过几次/最近日期/是否生效（周报「阈值覆盖」行同源）")
    ap.add_argument("--note", default="", help="本次调整的人话说明")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project},
                         ensure_ascii=False))
        return 2
    if args.slots:
        ov = slots_overview(project)
        print(json.dumps(ov, ensure_ascii=False, indent=None if args.json else 2))
        # 全貌是「看」，不是「判」：不在这里决定任何一档该不该回滚，所以只差状态损坏才退 3。
        return 3 if ov["status"] == "state-corrupt" else 0
    if args.rebuild:
        rb = rebuild(project, args.risk, args.note)
        print(json.dumps(rb, ensure_ascii=False, indent=None if args.json else 2))
        if rb["status"] in ("state-corrupt", "state-churn"):
            return 3
        if rb["status"] in ("no-records", "record-unusable"):
            return 2
        return 0
    if args.review or args.rollback:
        rev = review_adjustments(project, risk=args.risk)
        if args.rollback:
            rev["rollback"] = rollback(project, rev, args.note)
        print(json.dumps(rev, ensure_ascii=False, indent=None if args.json else 2))
        if rev["status"] in ("rollback-needed", "escalate", "not-in-effect", "state-churn",
                             "unexplained-recovery"):
            return 3
        if rev["status"] in ("insufficient-post", "metrics-corrupted"):
            return 2
        return 0
    prop = propose(project, args.risk)
    if args.apply:
        prop["apply"] = apply_proposal(project, prop, args.note)
    print(json.dumps(prop, ensure_ascii=False, indent=None if args.json else 2))
    if prop["status"] in ("insufficient-data", "metrics-corrupted"):
        return 2
    if args.apply and prop.get("apply", {}).get("status") in ("cooldown", "state-churn"):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
