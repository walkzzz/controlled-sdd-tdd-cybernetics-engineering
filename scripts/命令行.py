#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令行的最小公共件：把带空格的可执行路径补上引号。

为什么值得单独成文件：`subprocess.run(cmd, shell=True)` 在 Windows 上交给 cmd.exe，
路径里只要有空格（`C:\\Users\\...\\Doubao User Data\\...`）就会被切成两段，命令压根没起来、
进程却正常返回一个非 0/0——于是「采集」把没跑起来的命令算成「没有噪声」，「变异」把
没跑起来的用例算成「全部被杀」。两个脚本各写一份实现迟早会分叉，所以只留这一份。
"""
from __future__ import annotations

from pathlib import Path

_SHELL_SUFFIXES = (".exe", ".cmd", ".bat")


def quote_exe(cmd: str) -> str:
    """按「最长可执行前缀」给命令首段加引号；找不到可执行文件时原样返回。

    只动首段（可执行文件），不动参数：参数里的空格由调用方自己负责加引号。
    """
    cmd = (cmd or "").strip()
    if not cmd or cmd[0] in "\"'":
        return cmd
    toks = cmd.split()
    for i in range(len(toks), 0, -1):
        cand = " ".join(toks[:i])
        if (Path(cand).exists() or any(Path(cand + s).exists() for s in _SHELL_SUFFIXES)):
            rest = " ".join(toks[i:])
            return ('"%s" %s' % (cand, rest)).strip()
    return cmd
