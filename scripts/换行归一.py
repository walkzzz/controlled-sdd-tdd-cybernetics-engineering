#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""【中】换行归一：把技能目录里的文本文件统一成 LF，并支持只检查不修改。

为什么必须有这个脚本（2026-12-25 真实故障链）：
  1. 基线（assets/baseline/MANIFEST.json）记的是**磁盘字节**的 sha256；
  2. Windows 上的编辑器/脚本常常写成 CRLF，而 git 提交后按 LF 存、CI 检出又是 LF；
  3. 于是同一份内容在「本机 CRLF」与「CI LF」下哈希不同，`heal.sh verify` 一律报 drift，
     GitHub Actions 第一次跑就红在「基线自洽」这一步。
  → 结论：换行不是风格问题，是**指纹口径问题**。要么统一字节，要么放弃跨平台可比。
     这里选统一字节：仓库与磁盘都 LF，`.gitattributes` 固定 `eol=lf`。

用法：
  python scripts/换行归一.py --check   # 只报不合规文件，退出 3（有 CRLF）/ 0（干净）
  python scripts/换行归一.py --fix     # 就地改成 LF，退出 0
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT_SUFFIX = {".sh", ".py", ".md", ".json", ".yml", ".yaml", ".txt", ".html", ".css", ".js"}
SKIP_DIRS = {".git", ".github", ".githooks", ".csiv", "skills_publish", "__pycache__",
             "scripts/测试与证据"}


def text_files() -> list[Path]:
    out = []
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIX:
            continue
        rel = p.relative_to(ROOT).as_posix()
        if any(rel == d or rel.startswith(d + "/") for d in SKIP_DIRS):
            continue
        if any(part in SKIP_DIRS for part in rel.split("/")):
            continue
        out.append(p)
    return out


def has_crlf(p: Path) -> bool:
    return b"\r\n" in p.read_bytes()


def _utf8_stdio() -> None:
    """【中】Windows 上输出被重定向时默认按 ANSI 代码页编码，中文 print 会抛
    UnicodeEncodeError: 'charmap' codec can't encode —— GitHub Actions 的
    windows-latest 就是这样在「换行一致」这一步崩的（不是检测逻辑错）。"""
    import sys as _sys
    for stream in (_sys.stdout, _sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str]) -> int:
    _utf8_stdio()
    fix = "--fix" in argv
    check = "--check" in argv or not fix
    bad = [p for p in text_files() if has_crlf(p)]
    if not bad:
        print("换行归一: 全部 %d 个文本文件已是 LF" % len(text_files()))
        return 0
    for p in bad:
        print("  [crlf] %s" % p.relative_to(ROOT).as_posix())
    if check and not fix:
        print("换行归一: %d 个文件不是 LF；修法：python scripts/换行归一.py --fix" % len(bad))
        return 3
    for p in bad:
        data = p.read_bytes().replace(b"\r\n", b"\n")
        p.write_bytes(data)
    print("换行归一: 已改为 LF，共 %d 个文件" % len(bad))
    if "--check" in argv:
        left = [p for p in text_files() if has_crlf(p)]
        return 3 if left else 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
