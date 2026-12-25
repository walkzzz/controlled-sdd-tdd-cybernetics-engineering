#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""反馈采集器：把定律 5 的 f（噪声）与定律 1 的 tfb（反馈延迟）从「人工填」变成「跑出来」。

理论口径（§6.1 / 定律 5）：f = 不稳定用例数 ÷ 用例总数。它的定义里就含「同一条用例
跑多次结果不一致」，所以 f 不可能从单次运行里读出来——这是它一直只能人工填的原因。

本脚本给两条路：
  1) `--junit "runs/run*.xml"`：解析现成的多份 junit/cobertura 风格 XML（CI 天然会产出多份），
     逐用例比对多次结果，得到**用例级** f（真值）。
  2) `--cmd "<命令>" --repeat N`：只有退出码可用时，给**命令级**不一致率 `fCmd`。
     命令级不一致 ≠ 用例级 Flaky：可能是构建超时、依赖抖动、甚至磁盘满。所以这条路上
     绝不写 `f`（写 null），并且必须把理由一起写进输出——把下界当 f 填进 S(t) 是造假。

区分「一直红」与「忽红忽绿」是这个脚本最要紧的一件事：
  - 一直失败（flip 次数 0，全 fail）→ 是坏用例，不是 flaky，不进 f 的分子；
  - 忽红忽绿 → flaky，进分子；
  - 一直通过 → 正常。
把「一直红」算进 f 会让噪声指标虚高，进而让人去隔离真正需要修的用例。

用法：
  python scripts/采集.py <项目根> --junit ".csiv/runs/run*.xml" [--write]
  python scripts/采集.py <项目根> --cmd "moon test --target js" --repeat 3 [--write]
  python scripts/采集.py <项目根> --tfb-log ".csiv/ci_runs.jsonl" [--write]        # tfb：通用导出
  python scripts/采集.py <项目根> --github-runs runs.json [--write]                # tfb：API 转储
  python scripts/采集.py <项目根> --github-tfb --repo o/n [--workflow ci.yml] [--write]  # tfb：实时

tfb（定律 1 反馈延迟）为什么必须自己采：`--cmd` 量的只是**单次命令时长**，不含提交排队、
调度、环境拉起。拿它当 tfb 会把真实反馈延迟低估一个量级，然后「定律 1 已满足」的结论
就这么写进周报了。tfb 的唯一正当口径是 **提交时刻 → 第一次结论性反馈时刻**。

退出码：0 = 采到可用的值；2 = 输入不足以判定（不猜）；3 = 用例级 f 超阈，
**或**命令全部轮次失败，**或** tfb 超阈。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util as _ilu


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _load(name: str):
    p = Path(__file__).with_name(name)
    spec = _ilu.spec_from_file_location("csiv_" + name.replace(".", "_"), p)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_junit(path: Path) -> Dict[str, str]:
    """从一份 junit XML 里取出 {用例名: pass|fail|skip}。

    只看 `<testcase>`：失败/错误的判定按 `<failure>` / `<error>` 子节点，跳过按 `<skipped>`。
    用例名用 `classname::name`，两份报告之间靠它对齐——只按 `name` 对齐会把不同类的
    同名用例并成一条，凭空制造或抹掉 flaky。
    """
    out: Dict[str, str] = {}
    try:
        root = ET.parse(str(path)).getroot()
    except (ET.ParseError, OSError):
        return out
    for tc in root.iter("testcase"):
        cls = tc.get("classname") or tc.get("file") or ""
        name = tc.get("name") or ""
        key = "%s::%s" % (cls, name) if cls else name
        if not key:
            continue
        state = "pass"
        for child in tc:
            tag = child.tag.lower()
            if tag in ("failure", "error"):
                state = "fail"
                break
            if tag == "skipped":
                state = "skip"
        out[key] = state
    return out


def classify(runs: List[Dict[str, str]]) -> Dict[str, Any]:
    """把 N 次运行的结果逐用例分类。只把「有效结果里既有 pass 又有 fail」算 flaky。"""
    keys = sorted({k for r in runs for k in r})
    flaky: List[str] = []
    always_fail: List[str] = []
    always_pass = 0
    never_ok: List[str] = []
    for k in keys:
        states = [r[k] for r in runs if k in r and r[k] != "skip"]
        if not states:
            continue
        has_p, has_f = "pass" in states, "fail" in states
        if has_p and has_f:
            flaky.append(k)
        elif has_f:
            always_fail.append(k)
        else:
            always_pass += 1
        if len(states) < len([r for r in runs if k in r]):
            never_ok.append(k)
    counted = len(flaky) + len(always_fail) + always_pass
    return {"total": counted, "flaky": flaky, "alwaysFail": always_fail,
            "alwaysPass": always_pass, "partial": never_ok,
            "f": (round(len(flaky) / counted, 4) if counted else None)}


def run_cmd(cmd: str, repeat: int, cwd: Path) -> Dict[str, Any]:
    """跑同一命令 N 次，只看退出码。这条路只能给下界，绝不能当用例级 f。"""
    fixed = _load("命令行.py").quote_exe(cmd)
    codes: List[int] = []
    durs: List[float] = []
    for _ in range(max(1, repeat)):
        t0 = time.time()
        r = subprocess.run(fixed, shell=True, cwd=str(cwd), capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        durs.append(round(time.time() - t0, 2))
        codes.append(int(r.returncode))
    ok = sum(1 for c in codes if c == 0)
    minor = max(ok, len(codes) - ok)
    return {"cmd": fixed, "codes": codes, "durations": durs,
            "durationMedian": round(statistics.median(durs), 2) if durs else None,
            "fCmd": round((len(codes) - minor) / len(codes), 4) if codes else None}


def _parse_iso(value: Any) -> Optional[_dt.datetime]:
    """解析 ISO 时间戳（含 `2026-12-25T12:36:45Z`、带毫秒、带 +08:00）。

    返回带时区的 datetime；解析不出来返回 None——绝不用「当前时间」兜底，
    那会把一条坏记录变成 0 分钟延迟。
    """
    if value in (None, ""):
        return None
    s = str(value).strip().replace("Z", "+0000").replace("z", "+0000")
    if re.search(r"[+-]\d{2}:\d{2}$", s):
        s = s[:-3] + s[-2:]
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z",
                "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = _dt.datetime.strptime(s, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=_dt.timezone.utc)
        except ValueError:
            continue
    return None


# tfb 的最小样本数。2 个样本也能算出一个数，但它只配作趋势：
# 一次夜间 E2E 就能把中位数从 8 分钟拉到 40 分钟，凭它判「定律 1 不成立」是噪声当结论。
MIN_TFB_SAMPLES = 3
# 这些结论不算「反馈」：取消/跳过/启动失败都没跑出任何结论，把它们算进 tfb 等于
# 用一个「没测」的时长冒充「测了」的时长。
NO_FEEDBACK = {"cancelled", "canceled", "skipped", "stale", "startup_failure", "neutral"}


def gh_runs_to_rows(doc: Any) -> List[Dict[str, Any]]:
    """把 GitHub Actions `workflow_runs` 响应转成统一记录（也是离线转储的解析入口）。

    `commitAt` 取 `head_commit.timestamp`：它是**提交时间**，含推送排队；
    退而求其次用 `created_at`（run 建立时刻）会把排队时间抹掉，所以要在 note 里体现。
    """
    runs = doc.get("workflow_runs") if isinstance(doc, dict) else None
    if not isinstance(runs, list):
        raise ValueError("不是 GitHub Actions 响应（缺 workflow_runs 数组）")
    rows: List[Dict[str, Any]] = []
    for r in runs:
        if not isinstance(r, dict):
            continue
        hc = r.get("head_commit") if isinstance(r.get("head_commit"), dict) else {}
        rows.append({
            "sha": str(r.get("head_sha") or "")[:12],
            "commitAt": hc.get("timestamp") or r.get("created_at"),
            "commitFromFallback": not hc.get("timestamp"),
            "startedAt": r.get("run_started_at") or r.get("created_at"),
            "finishedAt": r.get("updated_at") or r.get("completed_at"),
            "status": r.get("status"),
            "conclusion": r.get("conclusion"),
            "name": r.get("name") or r.get("path") or "",
            "event": r.get("event"),
            "attempt": r.get("run_attempt"),
        })
    return rows


def _row_get(row: Dict[str, Any], names: List[str]) -> Any:
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return v
    return None


def compute_tfb(rows: List[Dict[str, Any]], threshold: Optional[float] = None) -> Dict[str, Any]:
    """算 tfb = 第一次结论性反馈 − 提交时刻（分钟）。七个必须显式区分的出口：

    `pending`（未完成）、`noCommitTime`（没有提交时刻，只有启动时刻）、
    `noFeedback`（取消/跳过：跑了但没有结论）、`skew`（反馈早于提交：时钟或改签）、
    `badTime`（时间戳解析不出来）、`deduped`（同一提交多次运行，只取最早一次结论）、
    `used`（进入统计的样本）。这六类都被**排除**，但必须逐个报数——
    否则「样本 3 个」和「样本 30 个只留 3 个」在报告里长得一模一样。
    """
    used: List[Dict[str, Any]] = []
    pending: List[str] = []
    no_commit: List[str] = []
    no_feedback: List[str] = []
    skew: List[str] = []
    bad_time: List[str] = []
    per_commit: Dict[str, Dict[str, Any]] = {}
    deduped = 0

    for row in rows:
        if not isinstance(row, dict):
            continue
        sha = str(row.get("sha") or "")
        tag = sha or "%s→%s" % (row.get("startedAt"), row.get("finishedAt"))
        status = str(row.get("status") or "").lower()
        concl = str(row.get("conclusion") or "").lower()
        finished = _parse_iso(row.get("finishedAt"))
        if status and status != "completed":
            pending.append(tag)
            continue
        if not finished:
            # completed 却没有结束时刻，或干脆没有 status 也没有 finishedAt
            bad_time.append(tag) if row.get("finishedAt") else pending.append(tag)
            continue
        if concl in NO_FEEDBACK:
            no_feedback.append("%s(%s)" % (tag, concl))
            continue
        commit_at = _parse_iso(row.get("commitAt"))
        if not commit_at:
            no_commit.append(tag)
            continue
        started = _parse_iso(row.get("startedAt"))
        if finished < commit_at:
            skew.append("%s(-%.1fmin)" % (tag, (commit_at - finished).total_seconds() / 60.0))
            continue
        rec = {
            "sha": sha, "tfb": round((finished - commit_at).total_seconds() / 60.0, 2),
            "queue": (round((started - commit_at).total_seconds() / 60.0, 2)
                      if started and started >= commit_at else None),
            "exec": (round((finished - started).total_seconds() / 60.0, 2)
                     if started and finished >= started else None),
            "conclusion": concl or "unknown", "name": str(row.get("name") or ""),
            "commitFromFallback": bool(row.get("commitFromFallback")),
            "_fin": finished,
        }
        key = sha or tag
        prev = per_commit.get(key)
        if prev is None:
            per_commit[key] = rec
        else:
            deduped += 1
            if rec["_fin"] < prev["_fin"]:
                per_commit[key] = rec

    used = list(per_commit.values())
    for r in used:
        r.pop("_fin", None)
    used.sort(key=lambda r: r["tfb"])

    base = {"samples": len(used), "pending": len(pending), "noCommitTime": len(no_commit),
            "noFeedback": len(no_feedback), "skew": len(skew), "badTime": len(bad_time),
            "deduped": deduped, "rows": len(rows),
            "excluded": {"pending": pending[:5], "noCommitTime": no_commit[:5],
                         "noFeedback": no_feedback[:5], "skew": skew[:5],
                         "badTime": bad_time[:5]}}
    if not used:
        base.update({"tfb": None, "status": "insufficient-data",
                     "reason": "没有一条可算 tfb 的记录（共 %d 行）：未完成 %d / 无提交时刻 %d / "
                               "跑完无结论 %d / 反馈早于提交 %d / 时间戳坏 %d"
                               % (len(rows), len(pending), len(no_commit), len(no_feedback),
                                  len(skew), len(bad_time))})
        return base

    tfbs = [r["tfb"] for r in used]
    queues = [r["queue"] for r in used if r["queue"] is not None]
    execs = [r["exec"] for r in used if r["exec"] is not None]
    median = round(statistics.median(tfbs), 2)
    concl: Dict[str, int] = {}
    for r in used:
        concl[str(r.get("conclusion"))] = concl.get(str(r.get("conclusion")), 0) + 1
    decidable = concl.get("success", 0) + concl.get("failure", 0)
    success_rate = round(concl.get("success", 0) / decidable, 4) if decidable else None
    base.update({
        "tfb": median, "mean": round(statistics.fmean(tfbs), 2),
        "min": min(tfbs), "max": max(tfbs),
        "queueMedian": round(statistics.median(queues), 2) if queues else None,
        "execMedian": round(statistics.median(execs), 2) if execs else None,
        "conclusions": concl, "successRate": success_rate,
        "slowest": used[-3:][::-1],
        "status": "small-sample" if len(used) < MIN_TFB_SAMPLES else "ok",
        "note": ("tfb 取**中位数**（%d 个样本）：均值会被一次夜间全量任务拖垮，"
                 "而定律 1 关心的是「平时多久能拿到反馈」" % len(used)),
    })
    # 「快而红」是最像健康的一种坏：失败比成功结束得早，于是 tfb 越红越好看。
    # 实测在 skill 自己的仓库上撞到过——20 次运行里 12 次 failure，tfb 只有 0.88 min，
    # 单看数字「定律 1 完全达标」，真相是 CI 在第一步就挂了。
    # 所以延迟达标必须和成功率一起报，成功率的洞不许被延迟的漂亮数字盖住。
    if success_rate is not None and len(used) >= MIN_TFB_SAMPLES and success_rate < 0.9:
        base["qualityCaveat"] = True
        base["caveat"] = ("tfb 达标不代表反馈可用：%d/%d 次运行是红的（成功率 %.0f%%）。"
                          "失败往往比成功结束得更早，所以「红得多」会把 tfb 拉得更好看——"
                          "先修红（定律 5：红灯不可信时绿灯也不可信），再拿 tfb 谈延迟"
                          % (concl.get("failure", 0), decidable, success_rate * 100))
    if len(used) < MIN_TFB_SAMPLES:
        base["note"] += "；样本 < %d，只作趋势，不许据此判定律 1 成立或不成立" % MIN_TFB_SAMPLES
    if base["queueMedian"] is not None and base["execMedian"] is not None:
        base["split"] = ("排队 %.1f min + 执行 %.1f min —— 定律 1 的改进点在大的那一半"
                         % (base["queueMedian"], base["execMedian"]))
    if any(r.get("commitFromFallback") for r in used):
        base["note"] += "；有样本用 created_at 顶替提交时刻（缺 head_commit），会低估排队时间"
    if threshold is not None:
        base["threshold"] = threshold
        if base["status"] == "small-sample":
            base["overThreshold"] = None
            base["hint"] = "样本不足，不与阈值比（拿小样本判越界等于自欺）"
        else:
            base["overThreshold"] = median > threshold
            if base["overThreshold"]:
                base["action"] = ("分层执行：单测秒级、接口回归合入级、E2E 夜间；拆小流水线，"
                                  "先砍排队（并行/自托管 runner）再砍执行")
    return base


def _load_rows(args: Any, project: Path) -> Dict[str, Any]:
    """按模式取记录：--tfb-log（通用导出）/ --github-runs（API 转储）/ --github-tfb（实时）。

    `--tfb-log` 的相对路径先按**项目根**解析，再按当前目录——否则在别的目录里调用脚本时
    一条也匹配不到，报告会写着「共 0 行」，读起来像「项目没有 CI 记录」。
    """
    if args.tfb_log:
        pat = str(args.tfb_log)
        files = (sorted(glob.glob(str(project / pat))) or sorted(glob.glob(pat)))
        if not files:
            raise ValueError("--tfb-log 没有匹配到任何文件（试过 %s 与 %s）："
                             "路径写错时不许静默当成「没有 CI 记录」" % (project / pat, pat))
        rows: List[Dict[str, Any]] = []
        for f in files:
            text = Path(f).read_text(encoding="utf-8", errors="replace")
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if data is None:
                # jsonl：一行一条。**不能靠首字符判断**——多行 jsonl 同样以 `{` 开头，
                # 按首字符分流会让整份记录报 "Extra data" 然后被当成「没有 CI 记录」。
                for line in text.splitlines():
                    if line.strip():
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            rows.append(obj)
            elif isinstance(data, list):
                rows.extend(x for x in data if isinstance(x, dict))
            elif isinstance(data, dict):
                rows.extend(gh_runs_to_rows(data) if "workflow_runs" in data
                            else [data.get("run") or data])
        return {"mode": "tfb-log", "rows": rows, "source": files}
    if args.github_runs:
        gp = Path(args.github_runs)
        if not gp.is_absolute() and not gp.exists():
            gp = project / args.github_runs
        doc = json.loads(gp.read_text(encoding="utf-8"))
        return {"mode": "github-runs", "rows": gh_runs_to_rows(doc), "source": [str(gp)]}
    if not args.repo or "/" not in args.repo:
        raise ValueError("--github-tfb 需要 --repo owner/name")
    doc = fetch_github_runs(args.repo, args.token, args.limit, args.workflow, args.api)
    return {"mode": "github-tfb", "rows": gh_runs_to_rows(doc),
            "source": ["%s/repos/%s/actions/runs" % (args.api, args.repo)]}


def fetch_github_runs(repo: str, token: Optional[str], limit: int,
                      workflow: Optional[str], api: str) -> Dict[str, Any]:
    """实时拉 CI 运行记录。**只读**，不改仓库任何状态。"""
    import urllib.error
    import urllib.parse
    import urllib.request

    base = api.rstrip("/")
    if workflow:
        base += "/repos/%s/actions/workflows/%s/runs" % (repo, urllib.parse.quote(workflow))
    else:
        base += "/repos/%s/actions/runs" % repo
    q = urllib.parse.urlencode({"per_page": str(max(1, min(limit, 100)))})
    req = urllib.request.Request("%s?%s" % (base, q))
    req.add_header("Accept", "application/vnd.github+json")
    # HTTP 头只能装 latin-1：这里写中文会直接抛 'latin-1' codec can't encode…
    # （实测踩过一次，表现为「取 CI 记录失败」而不是「连不上」）。
    req.add_header("User-Agent", "csiv-collector")
    if token:
        req.add_header("Authorization", "Bearer %s" % token)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200] if exc.fp else ""
        hint = {401: "token 无效/过期", 403: "权限不足或触发限流",
                404: "仓库不存在或无权访问（私有库要带 repo scope）"}.get(exc.code, "HTTP 错误")
        raise ValueError("GitHub API %s：%s %s" % (exc.code, hint, detail))
    except urllib.error.URLError as exc:
        raise ValueError("连不上 GitHub API（%s）：离线环境请改用 --tfb-log 或 --github-runs 喂转储" % exc.reason)


def _tfb_main(args: Any, project: Path, out: Dict[str, Any]) -> int:
    """tfb 三个入口共用一条出口：算完 → 落 `.csiv/采集-tfb.json` → 按阈值给退出码。"""
    try:
        fetched = _load_rows(args, project)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "reason": "取 CI 记录失败: %s" % exc},
                         ensure_ascii=False))
        return 2
    th = _load("度量.py").THRESHOLDS.get(args.risk) or {}
    res = compute_tfb(fetched["rows"], th.get("tfb"))
    out.update(res)
    out.update({"mode": fetched["mode"], "source": fetched["source"], "risk": args.risk})
    if args.write:
        p = project / ".csiv" / "采集-tfb.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8", newline="\n")
        out["written"] = str(p)
    print(json.dumps(out, ensure_ascii=False))
    if res.get("tfb") is None:
        return 2
    return 3 if res.get("overThreshold") else 0


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    ap = argparse.ArgumentParser(description="定律 5/1：重跑实测 flaky 率 f，或从 CI 记录采反馈延迟 tfb")
    ap.add_argument("project")
    ap.add_argument("--junit", help="多份 junit XML 的通配（如 '.csiv/runs/run*.xml'），按文件顺序当作多轮")
    ap.add_argument("--cmd", help="没有 junit 时重跑的命令（只给命令级下界，不给 f）")
    ap.add_argument("--repeat", type=int, default=3, help="--cmd 的重跑次数（默认 3）")
    ap.add_argument("--tfb-log", help="CI 运行记录（jsonl 或 json；字段 sha/commitAt/startedAt/finishedAt/conclusion）")
    ap.add_argument("--github-runs", help="GitHub Actions workflow_runs 响应的离线转储")
    ap.add_argument("--github-tfb", action="store_true", help="实时拉 GitHub Actions 运行记录算 tfb")
    ap.add_argument("--repo", help="owner/name（--github-tfb 必填）")
    ap.add_argument("--workflow", help="只拉某个 workflow 文件，如 ci.yml")
    ap.add_argument("--limit", type=int, default=20, help="拉取条数（1..100，默认 20）")
    ap.add_argument("--api", default="https://api.github.com", help="API 根（GitHub Enterprise 可换）")
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
                    help="GitHub token；默认取 $GITHUB_TOKEN / $GH_TOKEN")
    ap.add_argument("--risk", default="b2b", help="阈值档位（决定 tfb 阈值），默认 b2b")
    ap.add_argument("--write", action="store_true", help="写入 .csiv/采集-flaky.json / .csiv/采集-tfb.json")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2
    out: Dict[str, Any] = {"at": utcnow(), "project": str(project)}

    if args.tfb_log or args.github_runs or args.github_tfb:
        return _tfb_main(args, project, out)

    if args.junit:
        files = sorted(glob.glob(str(project / args.junit))) or sorted(glob.glob(args.junit))
        if len(files) < 2:
            print(json.dumps({"status": "insufficient-data",
                              "reason": "只找到 %d 份 junit：flaky 的定义要求同一提交至少跑 2 次，"
                                        "1 份报告里读不出「忽红忽绿」" % len(files),
                              "files": files}, ensure_ascii=False))
            return 2
        runs = [parse_junit(Path(f)) for f in files]
        runs = [r for r in runs if r]
        if len(runs) < 2:
            print(json.dumps({"status": "insufficient-data",
                              "reason": "junit 解析后有效轮次不足 2：%d" % len(runs)}, ensure_ascii=False))
            return 2
        c = classify(runs)
        out.update({"mode": "junit", "runs": len(runs), "files": [Path(f).name for f in files],
                    "f": c["f"], "total": c["total"], "flaky": c["flaky"],
                    "alwaysFail": c["alwaysFail"], "alwaysPass": c["alwaysPass"],
                    "note": "用例级 f：分子只含「同一用例多次结果不一致」；"
                            "一直红的用例进 alwaysFail，不算噪声（那是坏用例，要修不要隔离）"})
    elif args.cmd:
        r = run_cmd(args.cmd, args.repeat, project)
        out.update({"mode": "cmd", "runs": len(r["codes"]), "resolvedCmd": r["cmd"],
                    "codes": r["codes"], "durations": r["durations"],
                    "durationMedian": r["durationMedian"],
                    "f": None, "fCmd": r["fCmd"],
                    "note": "只有退出码，给的是**命令级**不一致率 fCmd，不是用例级 f；"
                            "构建超时/依赖抖动都会让它抖，所以 f 留空不填"})
        if all(c != 0 for c in r["codes"]):
            # 全部失败时，fCmd=0 会被读成「没有噪声」。可它同样可能只是「命令根本没跑起来」
            # （路径被空格切断、解释器不存在）。这两种情况的处置完全不同，所以不许沉默。
            out["status"] = "all-runs-failed"
            out["action"] = ("先确认这条命令本身能跑通（看 resolvedCmd 与 exit code），"
                             "再谈 flaky：全部失败时 fCmd=0 不代表健康")
    else:
        print(json.dumps({"status": "error",
                          "reason": "需要 --junit（多份报告，给真值）或 --cmd（重跑命令，给下界）"},
                         ensure_ascii=False))
        return 2

    e = _load("度量.py")
    th = e.THRESHOLDS["b2b"]["f"]
    out["threshold"] = th
    if out.get("status") == "all-runs-failed":
        # 命令级下界不参与「噪声是否超阈」的判定：拿它比用例级阈值是拿错尺子量。
        out["overThreshold"] = None
    else:
        # 只有用例级 f 才配和阈值比。命令级 fCmd 无论多高都只记录，不判。
        f = out.get("f")
        out["overThreshold"] = (f is not None and f > th)
        if out["overThreshold"]:
            out["action"] = ("噪声超标：隔离到 quarantine 并限期修复；先治理再谈覆盖率"
                             "（定律 5：红灯不可信时，绿灯也不可信）")
        elif f is None and out.get("fCmd"):
            out["hint"] = ("命令级不一致率 %.3f 已记录，但它不是 f；要拿到真值请给 --junit "
                           "多份报告（同一提交跑 ≥2 次）" % out["fCmd"])

    if args.write:
        p = project / ".csiv" / "采集-flaky.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        out["written"] = str(p)

    print(json.dumps(out, ensure_ascii=False))
    return 3 if (out.get("overThreshold") or out.get("status") == "all-runs-failed") else 0


if __name__ == "__main__":
    sys.exit(main())
