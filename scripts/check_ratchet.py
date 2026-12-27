#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档棘轮：模糊承诺与死行号只能变少，不能悄悄变多。

来源（anomalyco/blood `docs/invariants.md` + `AGENTS.md`）：
  - "Enforce rules with types, `compiler/lint/`, `compiler/rewrite/`, and CI diff ratchets
     first; keep prose here to locate owners or guide review judgment."
  - `blood-dev ci ratchet-diff --base REF --ratchet lint` 与 `tools/std-silent-clone-ratchet.tsv`：
    允许清单只许缩短，新增必须显式抵账。
  - "zero `file:line` refs"：行号必漂，抄进文档就是第二份会腐烂的事实。

本脚本量的就是这两件"只会变坏、不会自己变好"的事：
  1. 模糊承诺标记（`后续再` / `待补` / `先不动` / `已知限制` / `TODO` …）
  2. 死行号引用（`foo.mbt:127` 这种写法）
基线在 `assets/ratchet-baseline.json`。数字只许降；要升必须写明理由（`--fix --reason`），
理由连同时间一起进基线的 `raises`，下一次人能看到"这条为什么被允许变多"。

用法：
  python scripts/check_ratchet.py                 # 检查，超基线退 3
  python scripts/check_ratchet.py --json          # 机器可读
  python scripts/check_ratchet.py --fix           # 把降下来的数字写进基线
  python scripts/check_ratchet.py --fix --reason "新增一节 references 说明必须举反例"
  python scripts/check_ratchet.py /path/to/skill  # 指定技能根目录

退出码：0=未超基线（可能带 shrink-available）/ 2=基线损坏或参数错 / 3=棘轮被抬高
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASELINE_REL = Path("assets") / "ratchet-baseline.json"

# 历史类文件是追加型台账，里面的"待补/已知限制"是当时的记录，不是当下的承诺。
EXCLUDED = {"经验库.md"}

MARKERS = [
    "后续再", "以后再", "下轮再", "回头再", "抽空", "待补", "待定", "暂不", "暂时不",
    "先不动", "先不修", "已知限制", "遗留问题", "TODO", "FIXME",
]
MARKER_RE = re.compile("|".join(re.escape(m) for m in MARKERS))

# `foo.mbt:127` / `scripts/x.py:42`；不匹配 http://host:8080 这类，因为要求前面有扩展名。
LINEREF_RE = re.compile(
    r"(?<![\w./-])([\w][\w./-]*\.(?:mbt|py|sh|json|md|yml|yaml|ps1|rs|go|ts)):(\d{1,4})(?!\d)"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scanned_files(root: Path) -> list[Path]:
    out: list[Path] = []
    skill = root / "SKILL.md"
    if skill.is_file():
        out.append(skill)
    refs = root / "references"
    if refs.is_dir():
        for p in sorted(refs.glob("*.md")):
            if p.name in EXCLUDED:
                continue
            out.append(p)
    return out


def scan(root: Path) -> dict:
    markers: dict[str, int] = {}
    markers_hits: dict[str, list[str]] = {}
    linerefs: dict[str, int] = {}
    lineref_hits: dict[str, list[str]] = {}
    for path in scanned_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = path.read_text(encoding="utf-8", errors="replace")
        m_hits: list[str] = []
        l_hits: list[str] = []
        for i, line in enumerate(text.splitlines(), 1):
            for m in MARKER_RE.finditer(line):
                _ = m
                m_hits.append(f"{i}: {line.strip()[:120]}")
            for m in LINEREF_RE.finditer(line):
                l_hits.append(f"{i}: {m.group(0)}")
        if m_hits:
            markers[rel] = len(m_hits)
            markers_hits[rel] = m_hits
        if l_hits:
            linerefs[rel] = len(l_hits)
            lineref_hits[rel] = l_hits
    return {
        "markerFiles": markers,
        "markerTotal": sum(markers.values()),
        "linerefFiles": linerefs,
        "linerefTotal": sum(linerefs.values()),
        "markerHits": markers_hits,
        "linerefHits": lineref_hits,
    }


def load_baseline(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # 损坏不许当"没有基线"（血的教训：损坏≠缺失）
        raise SystemExit(_fail({"status": "baseline-corrupt", "detail": str(exc), "path": str(path)}))
    if not isinstance(doc, dict) or "markerTotal" not in doc or "linerefTotal" not in doc:
        raise SystemExit(_fail({"status": "baseline-corrupt", "detail": "缺少 markerTotal/linerefTotal", "path": str(path)}))
    doc.setdefault("markerFiles", {})
    doc.setdefault("linerefFiles", {})
    doc.setdefault("raises", [])
    return doc


def _fail(payload: dict) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 2


def diff(cur: dict, base: dict) -> list[dict]:
    """逐文件 + 总量两侧都要卡：单文件涨、总量不涨时也不能放过。"""
    out: list[dict] = []
    for kind, files_key, total_key, hits_key in (
        ("marker", "markerFiles", "markerTotal", "markerHits"),
        ("lineref", "linerefFiles", "linerefTotal", "linerefHits"),
    ):
        b = base.get(files_key, {}) or {}
        c = cur[files_key]
        for rel in sorted(set(b) | set(c)):
            bv, cv = int(b.get(rel, 0)), int(c.get(rel, 0))
            if cv > bv:
                out.append({
                    "kind": kind, "file": rel, "from": bv, "to": cv,
                    "delta": cv - bv, "hits": cur[hits_key].get(rel, [])[:8],
                })
        if cur[total_key] > int(base.get(total_key, 0)) and not any(o["kind"] == kind for o in out):
            out.append({"kind": kind, "file": "<total>", "from": int(base.get(total_key, 0)),
                        "to": cur[total_key], "delta": cur[total_key] - int(base.get(total_key, 0)),
                        "hits": []})
    return out


def write_baseline(root: Path, cur: dict, base: dict | None, raises: list[dict]) -> None:
    path = root / BASELINE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": 1,
        "generated": now_iso(),
        "note": "文档棘轮基线：模糊承诺与死行号只许降。由 scripts/check_ratchet.py --fix 维护。",
        "markerTotal": cur["markerTotal"],
        "markerFiles": cur["markerFiles"],
        "linerefTotal": cur["linerefTotal"],
        "linerefFiles": cur["linerefFiles"],
        "raises": list((base or {}).get("raises", [])) + raises,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="文档棘轮：模糊承诺与死行号只许降")
    ap.add_argument("root", nargs="?", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--fix", action="store_true", help="把当前值写成新基线（降可直写，升需 --reason）")
    ap.add_argument("--reason", default="", help="抬高基线时的理由，写进 raises 留史")
    ap.add_argument("--json", action="store_true", help="机器可读输出（始终输出单行 JSON）")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "SKILL.md").is_file():
        return _fail({"status": "no-skill-md", "root": str(root)})

    cur = scan(root)
    base = load_baseline(root / BASELINE_REL)

    if base is None:
        write_baseline(root, cur, None, [{
            "at": now_iso(), "kind": "init", "file": "<all>",
            "from": 0, "to": cur["markerTotal"] + cur["linerefTotal"],
            "reason": "首次建立基线：当前值即起点",
        }])
        print(json.dumps({
            "status": "baseline-created", "root": str(root),
            "markerTotal": cur["markerTotal"], "linerefTotal": cur["linerefTotal"],
            "path": str(root / BASELINE_REL),
        }, ensure_ascii=False))
        return 0

    violations = diff(cur, base)
    shrink = (cur["markerTotal"] < int(base.get("markerTotal", 0))
              or cur["linerefTotal"] < int(base.get("linerefTotal", 0)))

    if not violations:
        payload = {
            "status": "shrink-available" if shrink else "ok",
            "root": str(root),
            "markerTotal": cur["markerTotal"], "baselineMarkerTotal": int(base.get("markerTotal", 0)),
            "linerefTotal": cur["linerefTotal"], "baselineLinererTotal": int(base.get("linerefTotal", 0)),
        }
        if shrink:
            payload["nextStep"] = "数字降了：跑 --fix 把基线收紧，否则下次它还能涨回去。"
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    if args.fix:
        if not args.reason.strip():
            return _fail({
                "status": "reason-required",
                "detail": "棘轮被抬高时必须给 --reason：不许无理由地放宽自己。",
                "violations": violations,
            })
        raises = [{
            "at": now_iso(), "kind": v["kind"], "file": v["file"],
            "from": v["from"], "to": v["to"], "delta": v["delta"],
            "reason": args.reason.strip(),
        } for v in violations]
        write_baseline(root, cur, base, raises)
        print(json.dumps({
            "status": "raised", "root": str(root), "violations": violations,
            "raised": raises, "path": str(root / BASELINE_REL),
        }, ensure_ascii=False))
        return 0

    payload = {
        "status": "ratchet-violated",
        "root": str(root),
        "markerTotal": cur["markerTotal"], "baselineMarkerTotal": int(base.get("markerTotal", 0)),
        "linerefTotal": cur["linerefTotal"], "baselineLinererTotal": int(base.get("linerefTotal", 0)),
        "violations": violations,
        "hint": "要么删掉新增的模糊承诺/死行号（首选），要么 --fix --reason 明确抵账。"
                "「已知限制」不是禁词：它必须带台账 id、可测删除触发器与过期日，否则就是给自己发豁免。",
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
