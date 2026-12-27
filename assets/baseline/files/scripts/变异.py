#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""最小可用的变异测试运行器：用「注入语义变化」检验断言是否真的在断言。

为什么需要它：定律 3 说覆盖率是**必要不充分**条件。cΔ 达标只说明代码被「跑到过」，
不说明用例会因错误而失败——中间差的就是断言有效性，而检验断言有效性的唯一便宜办法
是变异：把 `a + b` 改成 `a - b`，如果用例还绿，说明没有用例真的盯着这个加法。

三条安全纪律：
  1. **绝不在项目目录里变异**。整棵树先复制到临时目录，在副本上改、在副本上跑命令；
     崩了、被 Ctrl-C 了，原项目一个字节都不动。
  2. **语法不成立的变异不算数**。改了之后 `py_compile` 失败的直接记 `invalid`，
     不进分母——否则「一改就语法错、命令当然失败」会把 MS（变异得分）刷到 100%。
  3. **超时算 killed 但要留痕**。超时通常意味着变异导致死循环，这是测试抓住了它；
     记 `killed(timeout)` 便于回看，不静默。

口径：MS = killed ÷ (killed + survived)，invalid 与超时分开计。阈值 60%（理论 §6.4）。

用法：
  python scripts/变异.py <项目根> --files "src/**/*.py" --cmd "python -m unittest -q" [--max 20] [--write]
  python scripts/变异.py <项目根> --files "core/*.mbt" --cmd "moon test --target wasm core" \
      --syntax-cmd "moon check --target wasm"      # 非 Python：交给项目自己的语法/类型检查
退出码：0 = MS ≥ 阈值；3 = MS < 阈值或有效变异为 0（不可测也要亮出来，不当通过）。
"""
from __future__ import annotations

import argparse
import json
import os
import py_compile
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MS_THRESHOLD = 0.60
MIN_VALID = 5   # 有效变异少于这个数，MS 只作趋势（分母太小时 100% 没有统计意义）
SKIP_DIRS = {".git", ".csiv", "node_modules", "__pycache__", "_build", "target", "dist", "build"}

# 只做「语义明确可变」的替换：比较符、布尔连接、算术、真假常量。
OPERATORS: List[Tuple[str, str]] = [
    ("==", "!="), ("!=", "=="), ("<=", "<"), (">=", ">"),
    (" and ", " or "), (" or ", " and "),
    ("True", "False"), ("False", "True"),
    (" + ", " - "), (" - ", " + "), (" * ", " / "),
]
_TOKEN_RE = re.compile(r"(==|!=|<=|>=|\s+and\s+|\s+or\s+|\bTrue\b|\bFalse\b|\s[+\-*/]\s)")

# 注释行不是可变异点：改注释文字不会改变行为，跑出来必然「存活」，
# 只会把 MS 稀释成一个既不反映断言强度、也不反映代码质量的数字。
# 2026-12-25 实测（cann.mbt 的 MoonBit 代码）：原过滤只认 `#`，于是 `core/acl_api.mbt`
# 第 5/6/8 行的 `/// - 返回 ...` 文档注释被当成变异点，三个变异全部存活，MS 报 0.0——
# 而同一仓库 python 侧 MS 是 100%。报告写着「断言很弱」，真相是「变异器找错了地方」。
COMMENT_PREFIXES = ("#", "//", "--", "/*", "*", ";", "%")


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _token_outside_string(line: str, token: str) -> bool:
    """token 的首次出现是否在字符串字面量**之外**。

    为什么需要：把错误提示里的 `"期望 3 个输入" + x` 改成 `- x` 会直接类型错误（被判 invalid），
    把 `"a + b"` 里的加号改掉则什么行为都没变（必然 survived）——两种都不是「断言强度」的证据。
    2026-12-25 实测（cann.mbt 的 MoonBit 代码）：core/cann_error.mbt 第 41-44 行的消息拼接
    全被判 invalid，分母只剩 1 个有效变异，MS=1.0 却只由一个样本支撑——数字对，证据薄。
    判据：数 token 之前的引号个数，奇数说明它在字符串里。
    """
    n = line.count('"', 0, line.find(token))
    return n % 2 == 0


def iter_candidates(root: Path, pattern: str) -> List[Tuple[Path, int, str, str]]:
    """列出可变异位置：(文件, 行号, 原文, 变异后)。只取每行第一个可替换 token。"""
    out: List[Tuple[Path, int, str, str]] = []
    for f in sorted(root.glob(pattern)):
        if not f.is_file() or any(p in SKIP_DIRS for p in f.parts):
            continue
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            # 注释行跳过（多语言前缀，见 COMMENT_PREFIXES 的实测成因）
            if not stripped or stripped.startswith(COMMENT_PREFIXES) or not _TOKEN_RE.search(line):
                continue
            for old, new in OPERATORS:
                if old in line and _token_outside_string(line, old):
                    out.append((f, i, old, new))
                    break
    return out


def apply_mutation(path: Path, lineno: int, old: str, new: str) -> Optional[str]:
    """把第 lineno 行的 old 换成 new，返回原行；该行已不含 old 时返回 None。"""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    idx = lineno - 1
    if idx < 0 or idx >= len(lines) or old not in lines[idx]:
        return None
    original = lines[idx]
    lines[idx] = original.replace(old, new, 1)
    path.write_text("".join(lines), encoding="utf-8", newline="")
    return original


def restore(path: Path, lineno: int, original: str) -> None:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    idx = lineno - 1
    if 0 <= idx < len(lines):
        lines[idx] = original
        path.write_text("".join(lines), encoding="utf-8", newline="")


def _load_module(name: str):
    import importlib.util as _ilu
    p = Path(__file__).with_name(name)
    spec = _ilu.spec_from_file_location("csiv_" + name.replace(".", "_"), p)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod



def _module_name(project: Path) -> Optional[str]:
    mod = project / "moon.mod"
    if not mod.is_file():
        return None
    try:
        text = mod.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def scope_report(project: Path, pattern: str, cmd: str) -> Optional[Dict[str, Any]]:
    """变异落在一个包上时，`--cmd` 是不是也只跑这个包的用例？

    实测（2026-12-26，torch.mbt 的 `tensor/view.mbt`）：第 277 行 `chunk * t.shape[0]`
    的 `*`→`/`，在 `--cmd "moon test -p walkzzz/torch/tensor"` 下 **survived**，
    换成 `-p walkzzz/torch/ops` 立刻 **killed**——盯住这一行的两条断言都在 ops 包里。
    反方向同样成立：同一个文件在 ops 口径下 MS 0.625、在 tensor 口径下 MS 0.875，
    两个数字都不是这个文件的 MS，只是各自口径的 MS。

    所以口径必须随结论一起报：survivor 先问「我的命令跑到了谁」，再问「断言是不是真的弱」。
    """
    module = _module_name(project)
    if not module:
        return None
    pkgs = set()
    for f in project.glob(pattern):
        if any(p in SKIP_DIRS for p in f.parts):
            continue
        d = f.parent
        if (d / "moon.pkg").is_file():
            pkgs.add(d.relative_to(project).as_posix())
    if not pkgs:
        return None
    if len(pkgs) > 1:
        return {"packages": sorted(pkgs), "restricted": False, "hint": None}
    pkg = pkgs.pop()
    import_path = "%s/%s" % (module, pkg)
    consumers: List[str] = []
    for pkgfile in project.glob("*/moon.pkg"):
        owner = pkgfile.parent.relative_to(project).as_posix()
        if owner == pkg:
            continue
        try:
            text = pkgfile.read_text(encoding="utf-8")
        except OSError:
            continue
        if '"%s"' % import_path in text:
            consumers.append(owner)
    pflags = re.findall(r"-p\s+([^\s]+)", cmd)
    restricted = any(p == import_path for p in pflags)
    hint = None
    if restricted and consumers:
        hint = ("--cmd 只跑 %s 自己的用例，但 %s 还被 %s 引用：这些包里的断言看不见本次变异，"
                "survivor 可能只是口径产物，MS 也只是这个口径的 MS。要结论就换最宽的口径复跑"
                "（整仓用例），并在报告里写清跑了谁。"
                % (import_path, import_path, "、".join(sorted(consumers))))
    elif pflags and not restricted:
        restricted = True
        hint = ("--cmd 的 -p 指的是 %s，被变异的 %s 自己的用例没跑：两边都看不见的地方照样算"
                "「存活」。口径与变异对象必须对得上，否则 MS 既不是上界也不是下界。"
                % ("、".join(sorted(set(pflags))), import_path))
    return {"package": import_path, "consumers": sorted(consumers),
            "restricted": restricted, "hint": hint}


def append_history(csiv: Path, out: Dict[str, Any]) -> Path:
    """把一次运行追加到 `.csiv/变异.jsonl`（一条一行），返回路径。

    为什么要有历史：`MS` 的用途是**趋势**（理论 §6.4：单点数字没有意义，分母小的时候
    100% 也不说明断言硬），而 `--write` 只覆盖 `.csiv/变异.json` —— 上一轮的落点被下一轮
    盖掉，趋势永远只有最新一个点。2026-12-27 实测：连跑五轮（ops/util、ops/pool、
    core/shape、tensor/view、optim/scheduler），每一轮都把前一轮的数字冲掉，只有 `at`
    字段留在回话里。
    追加而不是重写：历史是可核对的证据，删改它等价于改结论。
    """
    csiv.mkdir(parents=True, exist_ok=True)
    p = csiv / "变异.jsonl"
    row = {k: out.get(k) for k in ("at", "pattern", "cmd", "candidates", "sampled",
                                   "killed", "survived", "invalid", "MS", "status") if k in out}
    scope = out.get("scope") or {}
    row["package"] = scope.get("package")
    row["restricted"] = scope.get("restricted")
    row["survivorLines"] = [s.get("line") for s in out.get("survivors") or []]
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return p


def clear_pycache(root: Path) -> int:
    """删掉副本里的字节码缓存，返回删了几个目录。

    实测（2026-12-25）：把 `return a + b` 改成 `return a - b` 是**同字节数、同一秒内**的改写，
    CPython 的 pyc 校验用 (mtime, size) —— 两者都没变，于是它继续用旧字节码，变异被静默忽略：
    三个变异全部「活下来」，MS 算成 0.0。报告的结论是「断言很弱」，实际情况是「变异没生效」。
    所以每次变异前后都清缓存，并用 PYTHONDONTWRITEBYTECODE=1 跑命令。
    """
    n = 0
    for c in root.rglob("__pycache__"):
        if c.is_dir():
            shutil.rmtree(c, ignore_errors=True)
            n += 1
    for f in root.rglob("*.pyc"):
        try:
            f.unlink()
        except OSError:
            pass
    return n


def run_mutants(project: Path, pattern: str, cmd: str, limit: int, timeout: int,
                seed: Optional[int] = None, syntax_cmd: Optional[str] = None) -> Dict[str, Any]:
    scope = scope_report(project, pattern, cmd)
    cands = iter_candidates(project, pattern)
    if not cands:
        return {"status": "insufficient-data",
                "reason": "没有找到可变异位置（pattern=%s）：没变异对象时 MS 不可测，不是 100%%" % pattern,
                "candidates": 0}
    if seed is not None:
        random.Random(seed).shuffle(cands)
    picked = cands[:max(1, limit)]
    results = []
    killed = survived = invalid = 0
    cmd = _load_module("命令行.py").quote_exe(cmd)
    syntax = _load_module("命令行.py").quote_exe(syntax_cmd) if syntax_cmd else None
    with tempfile.TemporaryDirectory() as d:
        work = Path(d) / "mutant"
        shutil.copytree(project, work, ignore=shutil.ignore_patterns(*SKIP_DIRS), dirs_exist_ok=False)
        # 前提检查：用例在**原始代码**上必须是绿的。基线若红，后面每个变异都会「失败」，
        # MS 会算出 100%——那是「命令根本没跑通」而不是「断言很硬」，必须当场拒答。
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        try:
            base = subprocess.run(cmd, shell=True, cwd=str(work), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=max(1, timeout) * 3,
                                  env=env)
        except subprocess.TimeoutExpired:
            return {"status": "baseline-red", "reason": "基线命令超时：%s" % cmd, "cmd": cmd}
        if base.returncode != 0:
            return {"status": "baseline-red", "cmd": cmd, "baselineExit": int(base.returncode),
                    "reason": ("用例在原始代码上就没通过（exit=%d）：此时任何变异都会被算成 "
                               "killed，MS 会假性满分。先让基线变绿，或检查 --cmd 能不能跑起来"
                               % int(base.returncode)),
                    "baselineTail": (base.stdout + base.stderr)[-400:]}
        for f, lineno, old, new in picked:
            target = work / f.relative_to(project)
            # 先确认副本里这一行还在（副本与原件同源，理论上一致；不一致就跳过不猜）
            original = apply_mutation(target, lineno, old, new) if target.exists() else None
            if original is None:
                results.append({"file": str(f), "line": lineno, "mutation": "%s→%s" % (old, new),
                                "verdict": "skipped", "note": "该行在副本中不含目标 token"})
                continue
            bad = False
            note_bad = "变异后语法不成立，不计入分母"
            try:
                if target.suffix == ".py":
                    try:
                        py_compile.compile(str(target), doraise=True, cfile=str(Path(d) / "m.pyc"))
                    except py_compile.PyCompileError:
                        bad = True
                if not bad and syntax:
                    # 非 Python 语言没有内置编译器：把「语法/类型是否还成立」外包给项目自己的
                    # 检查器（moon check / go build / tsc --noEmit）。它非 0 就说明这个变异
                    # 连编译都过不去，跑用例只会得到「命令失败」，那不是断言抓住了它。
                    clear_pycache(work)
                    try:
                        chk = subprocess.run(syntax, shell=True, cwd=str(work), capture_output=True,
                                             text=True, encoding="utf-8", errors="replace",
                                             timeout=max(1, timeout), env=env)
                        if chk.returncode != 0:
                            bad = True
                            note_bad = ("语法/类型检查不通过（%s exit=%d），不计入分母"
                                        % (syntax_cmd, int(chk.returncode)))
                    except subprocess.TimeoutExpired:
                        bad = True
                        note_bad = "语法/类型检查超时（%s），不计入分母" % syntax_cmd
                if bad:
                    invalid += 1
                    results.append({"file": str(f), "line": lineno, "mutation": "%s→%s" % (old, new),
                                    "verdict": "invalid", "note": note_bad})
                else:
                    clear_pycache(work)
                    try:
                        r = subprocess.run(cmd, shell=True, cwd=str(work), capture_output=True,
                                           text=True, encoding="utf-8", errors="replace",
                                           timeout=max(1, timeout), env=env)
                        if r.returncode != 0:
                            killed += 1
                            results.append({"file": str(f), "line": lineno,
                                            "mutation": "%s→%s" % (old, new), "verdict": "killed"})
                        else:
                            survived += 1
                            results.append({"file": str(f), "line": lineno,
                                            "mutation": "%s→%s" % (old, new), "verdict": "survived"})
                    except subprocess.TimeoutExpired:
                        killed += 1
                        results.append({"file": str(f), "line": lineno, "mutation": "%s→%s" % (old, new),
                                        "verdict": "killed", "note": "timeout：多半被变异改成死循环"})
            finally:
                restore(target, lineno, original)
                clear_pycache(work)
    valid = killed + survived
    ms = round(killed / valid, 4) if valid else None
    out: Dict[str, Any] = {"at": utcnow(), "project": str(project), "pattern": pattern, "cmd": cmd,
                           "syntaxCmd": syntax_cmd, "candidates": len(cands), "sampled": len(picked),
                           "killed": killed, "survived": survived, "invalid": invalid,
                           "valid": valid, "MS": ms, "threshold": MS_THRESHOLD,
                           "survivors": [r for r in results if r["verdict"] == "survived"][:10],
                           "results": results}
    if scope:
        out["scope"] = scope
    # 分母太小就别让 MS 冒充结论：MS=1.0 可能只是「2 个变异都死了」，
    # 这既不能说断言硬，也不该拿去做门禁证据（理论 §6.4 要的是趋势，不是单点）。
    if ms is not None and valid < MIN_VALID:
        out["smallSample"] = True
        out["note"] = ("有效变异只有 %d 个（<%d）：MS=%.2f 仅作趋势，不能当定律 3 的达标证据；"
                       "加大 --files 覆盖面或换更强的用例集" % (valid, MIN_VALID, ms))
    if ms is None:
        out["status"] = "insufficient-data"
        out["note"] = "有效变异为 0：MS 不可测（不进分母的东西不能变成「满分」）"
    elif ms >= MS_THRESHOLD:
        out["status"] = "ok"
    else:
        out["status"] = "weak"
        out["note"] = ("MS=%.2f < %.2f：断言没盯住代码。先给 survivors 补断言，"
                       "别急着加覆盖率——覆盖率在这里帮不上忙" % (ms, MS_THRESHOLD))
    return out


def _selftest() -> int:
    """自检口径自报与历史的五个分支：整仓 / `-p` 本包且有消费方 / `-p` 别的包 / 跨多包 / 追加历史。

    夹具是临时目录里手搭的最小 MoonBit 工程（`moon.mod` + 两个包 + 一个 `_build` 副本），
    不依赖 torch.mbt 这种真实项目——否则「口径判断对」会与「项目正好长这样」绑死。
    最后一个分支同时验 `SKIP_DIRS`：`*/core.mbt` 会匹配到 `_build/*/core.mbt`，
    若构建产物被当成包，多包分支就退化成单包，这条会红。
    """
    failures: List[str] = []
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "moon.mod").write_text('name = "demo/mod"\n', encoding="utf-8")
        for pkg, deps in (("alpha", ['"demo/mod/beta"']), ("beta", [])):
            p = root / pkg
            p.mkdir()
            body = "import {\n  %s\n}\n" % ",\n  ".join(deps) if deps else "import {\n}\n"
            (p / "moon.pkg").write_text(body, encoding="utf-8")
            (p / "core.mbt").write_text("fn f() -> Int { 1 + 2 }\n", encoding="utf-8")
            (root / "_build" / pkg).mkdir(parents=True)
            (root / "_build" / pkg / "core.mbt").write_text("fn f() -> Int { 1 + 2 }\n", encoding="utf-8")
        cases: List[Tuple[str, str, bool, Optional[str]]] = [
            ("beta/core.mbt", "moon test --target native", False, None),
            ("beta/core.mbt", "moon test -p demo/mod/beta", True, "只跑"),
            ("beta/core.mbt", "moon test -p demo/mod/alpha", True, "-p 指的是"),
            ("*/core.mbt", "moon test -p demo/mod/beta", False, None),
        ]
        for pattern, cmd, want_restricted, want_hint in cases:
            got = scope_report(root, pattern, cmd)
            if got is None:
                failures.append("%s | %s -> scope 为 None" % (pattern, cmd))
                continue
            if bool(got.get("restricted")) != want_restricted:
                failures.append("%s | %s -> restricted=%s，期望 %s"
                                % (pattern, cmd, got.get("restricted"), want_restricted))
            hint = got.get("hint")
            if want_hint is None and hint is not None:
                failures.append("%s | %s -> 不该有 hint，却给了：%s" % (pattern, cmd, hint))
            if want_hint is not None and (hint is None or want_hint not in hint):
                failures.append("%s | %s -> hint 里没有「%s」：%s" % (pattern, cmd, want_hint, hint))
        # 单包且无 `-p`：consumers 必须是 alpha（beta 被引用），否则报告读不出「谁看不见」
        single = scope_report(root, "beta/core.mbt", "moon test") or {}
        if single.get("consumers") != ["alpha"]:
            failures.append("consumers 期望 ['alpha']，实得 %s" % (single.get("consumers"),))
        # 历史是追加的：两次 append 必须留两行，且每行都能解析回同一条 MS
        csiv = root / ".csiv"
        for ms, line in ((1.0, 69), (0.5, 132)):
            append_history(csiv, {"at": "t", "pattern": "beta/core.mbt", "cmd": "moon test",
                                  "killed": 1, "survived": 1, "MS": ms, "status": "ok",
                                  "scope": {"package": "demo/mod/beta", "restricted": False},
                                  "survivors": [{"line": line}]})
        rows = (csiv / "变异.jsonl").read_text(encoding="utf-8").splitlines()
        if len(rows) != 2:
            failures.append("变异.jsonl 期望 2 行，实得 %d 行" % len(rows))
        else:
            parsed = [json.loads(r) for r in rows]
            if [r.get("MS") for r in parsed] != [1.0, 0.5]:
                failures.append("变异.jsonl 的 MS 序列期望 [1.0, 0.5]，实得 %s"
                                % ([r.get("MS") for r in parsed],))
            if [r.get("survivorLines") for r in parsed] != [[69], [132]]:
                failures.append("变异.jsonl 的 survivorLines 没按轮落到各自那行")
    print(json.dumps({"status": "ok" if not failures else "fail", "cases": 8,
                      "failures": failures}, ensure_ascii=False))
    return 0 if not failures else 3


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return _selftest()
    ap = argparse.ArgumentParser(description="变异测试：注入语义变化看用例是否失败（定律 3 的充分性）")
    ap.add_argument("project")
    ap.add_argument("--files", default="**/*.py", help="要变异的文件通配（相对项目根）")
    ap.add_argument("--cmd", required=True, help="跑用例的命令（在副本目录里执行）")
    ap.add_argument("--max", type=int, default=20, help="最多跑多少个变异（默认 20，够看趋势）")
    ap.add_argument("--timeout", type=int, default=120, help="单个变异的超时秒数")
    ap.add_argument("--seed", type=int, help="抽样种子（可复现）")
    ap.add_argument("--syntax-cmd", default=None,
                    help="变异后的语法/类型自检命令（如 'moon check --target wasm'、'tsc --noEmit'）；"
                         "非 0 判 invalid、不进分母。Python 文件始终另有 py_compile 兜底")
    ap.add_argument("--write", action="store_true", help="写 .csiv/变异.json")
    args = ap.parse_args(argv)

    project = Path(args.project).resolve()
    if not project.is_dir():
        print(json.dumps({"status": "error", "reason": "项目根不存在: %s" % project}, ensure_ascii=False))
        return 2
    out = run_mutants(project, args.files, args.cmd, args.max, args.timeout, args.seed,
                      args.syntax_cmd)
    if args.write:
        p = project / ".csiv" / "变异.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        out["written"] = str(p)
        out["history"] = str(append_history(project / ".csiv", out))
    print(json.dumps(out, ensure_ascii=False))
    if out.get("status") == "ok":
        return 0
    # 基线红是「前提不成立」，不是「断言弱」：前者退 2（不猜），后者退 3（有结论但不好）。
    return 2 if out.get("status") == "baseline-red" else 3


if __name__ == "__main__":
    sys.exit(main())
