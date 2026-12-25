#!/usr/bin/env python3
"""CSIV SkillHub 版本同步与自动发布 CLI。

【中】职责：
  1) 调用时主动查询 SkillHub 远端最新版本；远端 > 本地时自动 `skillhub install --force`
     升级并复验 heal/doctor。
  2) 本地版本 > 远端时，先过 doctor/基线/全套回归门禁，重建基线、打包并自动发布。
  3) 版本一致时保持不动；网络不可达时降级为本地继续，不阻断主流程。
【英】Bidirectional SkillHub sync: auto-install newer remote releases on invocation,
  auto-publish newer local releases after passing doctor/baseline/regression gates.
【三级注释】@flow 调用即同步 → 门禁 → 安装或发布 → 复验；@see SKILL.md §零。
"""
from __future__ import annotations

import argparse
import json
import os
import hashlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SLUG = "@user_c9c99682/controlled-sdd-tdd-cybernetics-engineering"
PUBLIC_SLUG = "controlled-sdd-tdd-cybernetics-engineering"
SKILL_DIRNAME = "controlled-sdd-tdd-cybernetics-engineering"
SKILLHUB_CLI = Path(os.environ.get("CSIV_SKILLHUB_CLI") or (Path.home() / ".skillhub" / "skills_store_cli.py"))
RECEIPT_FILE = Path(os.environ.get("CSIV_RECEIPT_FILE")
                    or (Path.home() / ".skillhub" / "csiv_publish_receipts.json"))
SKILLHUB = shutil.which("skillhub") or str(Path.home() / ".local" / "bin" / "skillhub")
WSL = shutil.which("wsl")
# 失败证据落在 ~/.skillhub 而不是技能目录：多个会话共用同一技能目录，只有这里才是「同一份历史」。
FAILURE_LOG = Path(os.environ.get("CSIV_FAILURE_LOG")
                   or (Path.home() / ".skillhub" / "csiv_publish_failures.jsonl"))


def cli(args: List[str]) -> List[str]:
    """【中】优先直调 SkillHub Python CLI（避开 Windows .CMD→WSL 包装在管道下的挂起）。"""
    if SKILLHUB_CLI.exists():
        return [sys.executable, str(SKILLHUB_CLI)] + args
    return [SKILLHUB] + args
VER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def log(msg: str) -> None:
    """【中】向 stderr 输出人读进度，保证 stdout 始终是单份 JSON。"""
    print(msg, file=sys.stderr, flush=True)


def sh_path(path: Path, style: str = "msys") -> str:
    """【中】Windows 路径转 POSIX：style=msys → /c/...；style=wsl → /mnt/c/...。"""
    s = str(path)
    if os.name == "nt":
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
        if m:
            prefix = "/mnt/" if style == "wsl" else "/"
            return prefix + m.group(1).lower() + "/" + m.group(2).replace("\\", "/")
    return s.replace("\\", "/")


def run(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 600) -> Tuple[int, str, str]:
    """【中】统一子进程执行器：捕获输出、超时记为非零，不向 stdout 泄漏子命令噪声。"""
    try:
        r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, "", str(exc)


# ---------- 发布失败分类与有界重试 ----------
# 2026-12-25 实测教训：`400 不允许的文件类型: LICENSE` 与 `WinError 10060` 都落到同一个
# `status: failed`，人只能靠 detail 猜。我先误判成网络问题重试了一次，重试对 400 毫无意义；
# 反过来，网络超时若只试一次就会把「抖动」记成「发布失败」。
# 所以先把失败分成两类：确定性拒绝（改了才能过，禁止重试）/ 可重试（退避重试，有上限）。
_PUBLISH_ATTEMPTS = 3
_PUBLISH_BACKOFF = (5, 15, 30)
_sleep = time.sleep

# 确定性拒绝的特征串 → 可执行的下一步。命中即不重试：同一个包再发一百次也是同一个 400。
_DETERMINISTIC_HINTS = (
    ("不允许的文件类型",
     "包里有平台白名单外的文件（无扩展名最常见，如 LICENSE）；把它加进 pkg_excluded，"
     "不要靠重试，也不要改平台"),
    ("VERSION_EXISTS",
     "同版本号已存在（常见于另一条执行线先发了同号）；升 version 再发，重试无用"),
    ("未登录",
     "未登录或凭据过期：先跑 skillhub auth login --token …；这不是网络问题，重试无用"),
    ("没有权限", "当前账号无权发布到该 namespace；换有权限的账号，重试无用"),
    ("无权限", "当前账号无权发布到该 namespace；换有权限的账号，重试无用"),
    ("不允许的版本", "平台不接受该版本号；按 detail 调整 version，重试无用"),
)


def classify_publish_failure(rc: int, out: str, err: str) -> Tuple[str, str, str]:
    """【中】把发布失败分成 (kind, code, hint)：deterministic / retryable / unknown。

    unknown 明确**不重试**：不认识就宁可视作确定性，也不拿平台的限流去赌。
    """
    text = ((out or "") + "\n" + (err or "")).strip()
    low = text.lower()
    m = re.search(r'"status"\s*:\s*(\d{3})', text)
    code = m.group(1) if m else ""
    for marker, hint in _DETERMINISTIC_HINTS:
        if marker in text:
            return "deterministic", code or marker, hint
    if code.startswith("4"):
        return "deterministic", code, "平台 4xx 拒绝：重试不会变，按 detail 改包或改版本号"
    if code.startswith("5"):
        return "retryable", code, "平台 5xx：可退避重试"
    if rc == 124 or any(k in low for k in ("winerror", "timed out", "timeout", "connection",
                                          "econnreset", "网络错误", "temporarily",
                                          "max retries", "ssl")):
        return "retryable", code or "network", "网络类失败：可退避重试"
    return "unknown", code, "无法归类：按 detail 人工判断（不自动重试）"


def publish_attempt(cmd: List[str], timeout: int = 300) -> Tuple[int, str, str, Dict[str, Any]]:
    """【中】执行发布命令，仅对可重试失败做有界退避重试，并把每次尝试记进 attempts。"""
    attempts: List[Dict[str, Any]] = []
    last = (2, "", "")
    for i in range(_PUBLISH_ATTEMPTS):
        rc, out, err = run(cmd, timeout=timeout)
        if rc == 0:
            attempts.append({"try": i + 1, "rc": 0, "kind": "ok"})
            return rc, out, err, {"attempts": attempts, "kind": "ok"}
        kind, code, hint = classify_publish_failure(rc, out, err)
        attempts.append({"try": i + 1, "rc": rc, "kind": kind, "code": code,
                         "detail": (out + err)[-400:]})
        last = (rc, out, err)
        if kind != "retryable" or i == _PUBLISH_ATTEMPTS - 1:
            return rc, out, err, {"attempts": attempts, "kind": kind, "code": code, "hint": hint}
        _sleep(_PUBLISH_BACKOFF[min(i, len(_PUBLISH_BACKOFF) - 1)])
    return last[0], last[1], last[2], {"attempts": attempts, "kind": "unknown"}


def bash_runtime() -> Tuple[str, str]:
    """【中】探测可用的 bash 运行时与盘符映射风格（msys /c 或 WSL /mnt/c），结果进程内缓存。

    2026-12-25 实测缺陷：Windows 上 `shutil.which("bash")` 可能先命中
    `C:/Windows/System32/bash.exe`（WSL 启动器，未装发行版时只会打印一段中文提示
    并以非 0 退出）。此时旧代码的探测分支把 style 判成 msys 却仍旧用这个 WSL
    `bash` 去执行 `/c/...` 路径 —— 于是 doctor_before 直接 fail，发布被拦下，
    而报错里只有一段乱码的 WSL 提示，看不出根因。先按候选清单找**真 Git Bash**。
    """
    global _BASH_RT
    if _BASH_RT is not None:
        return _BASH_RT
    probe = "/c/Users" if os.name == "nt" else "/tmp"
    candidates = [shutil.which("bash")]
    if os.name == "nt":
        candidates += [r"C:\Program Files\Git\bin\bash.exe",
                       r"C:\Program Files\Git\usr\bin\bash.exe",
                       r"C:\Program Files (x86)\Git\bin\bash.exe",
                       r"C:\Program Files\Git\mingw64\bin\bash.exe"]
    for b in [c for c in candidates if c]:
        # System32\bash.exe 是 WSL 启动器，不是 MSYS：给它 /c/Users 它永远找不到。
        if os.name == "nt" and b.lower().endswith(r"system32\bash.exe"):
            continue
        try:
            rc, _, _ = run([b, "-c", "test -d %s" % probe], timeout=20)
        except (OSError, subprocess.SubprocessError):
            continue
        if rc == 0:
            _BASH_RT = ("msys", b)
            return _BASH_RT
    if WSL:
        rc, _, _ = run([WSL, "-d", "Ubuntu", "-u", "root", "bash", "-lc", "test -d /mnt/c/Users"], timeout=30)
        if rc == 0:
            _BASH_RT = ("wsl", WSL)
            return _BASH_RT
    _BASH_RT = ("msys", shutil.which("bash") or "bash")
    return _BASH_RT


_BASH_RT: Optional[Tuple[str, str]] = None


def bash_call(script: Path, *args: str, cwd: Optional[Path] = None) -> Tuple[int, str, str]:
    """【中】调用 .sh：按探测到的运行时做盘符映射与 POSIX 引号转义。"""
    style, exe = bash_runtime()
    conv = lambda a: sh_path(Path(a), style) if ("/" in a or "\\" in a) else a
    parts = [shlex.quote(sh_path(script, style))] + [shlex.quote(conv(a)) for a in args]
    line = "bash " + " ".join(parts)
    if cwd:
        line = "cd %s && %s" % (shlex.quote(sh_path(cwd, style)), line)
    if style == "wsl":
        return run([exe, "-d", "Ubuntu", "-u", "root", "bash", "-lc", line])
    return run([exe, "-c", line])


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    """【中】解析 x.y.z 语义版本三段整数；非法返回 None。"""
    m = VER_RE.search(text or "")
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def ver_str(v: Tuple[int, int, int]) -> str:
    return "%d.%d.%d" % v


def detect_skill_root(arg: Optional[str]) -> Path:
    """【中】默认脚本上级目录即 Skill 根；支持显式覆盖以便测试隔离副本。"""
    return Path(arg).resolve() if arg else Path(__file__).resolve().parent.parent


def detect_install_dir(skill_root: Path) -> Path:
    """【中】由 Skill 根反推 skillhub 安装根（兼容 @namespace/ 嵌套与扁平布局）。"""
    parent = skill_root.parent
    if parent.name.startswith("@") and parent.parent.exists():
        return parent.parent
    return parent


def local_version(skill_root: Path) -> Tuple[Tuple[int, int, int], Dict[str, Any]]:
    """【中】以 SKILL.md frontmatter 为准，与 _meta.json 交叉核对；不一致即报错早停。"""
    meta_p = skill_root / "_meta.json"
    skill_md = (skill_root / "SKILL.md").read_text(encoding="utf-8")
    fm_block = skill_md.split("---", 2)[1] if skill_md.startswith("---") else ""
    fm_ver = None
    meta_ver = None
    for line in fm_block.splitlines():
        if line.startswith("version:"):
            fm_ver = parse_version(line.split(":", 1)[1])
        elif line.strip().startswith("version:") and fm_ver:
            pass
    meta_data: Dict[str, Any] = {}
    if meta_p.exists():
        try:
            meta_data = json.loads(meta_p.read_text(encoding="utf-8"))
            meta_ver = parse_version(str(meta_data.get("version", "")))
        except (ValueError, OSError):
            meta_ver = None
    if fm_ver is None:
        raise RuntimeError("SKILL.md 缺少合法顶层 version 字段")
    if meta_ver is not None and meta_ver != fm_ver:
        raise RuntimeError("版本元数据不一致: SKILL.md=%s _meta.json=%s" % (ver_str(fm_ver), ver_str(meta_ver)))
    return fm_ver, {"frontmatter": ver_str(fm_ver), "meta": ver_str(meta_ver) if meta_ver else None,
                    "publishedAt": meta_data.get("publishedAt")}


def receipt_same_content(rcpt: Any, fingerprint: Optional[str]) -> Optional[bool]:
    """【中】回执记录的内容指纹与当前内容是否同一份。None = 旧回执没有该字段，无法判定。

    为什么必须能判定：只比「版本号 + versionId」时，同一版本号被另一条开发线用**不同内容**
    占用（2026-12-24 实测：另一会话以 1.4.12 发布半成品），本机仍报
    already-published-pending-review，人就会以为自己的改动已经上线。
    """
    if not rcpt or not fingerprint:
        return None
    old = rcpt.get("contentFingerprint")
    if not old:
        return None
    return old == fingerprint


_PKG_IGNORE_NAMES = ("__pycache__", "*.pyc", "*.heal.tmp", "skills_publish", ".csiv",
                     ".git", ".gitignore", ".gitattributes", ".github", ".githooks")
_PKG_IGNORE_DIRS = ("scripts/测试与证据",)
# 无扩展名文件：SkillHub 打包白名单不接受，真打一次就 400（见 pkg_excluded 注释）。
_PKG_BARE_EXCLUDED = ("LICENSE",)
# 仓库元数据：**任意深度**都不进包。必须按路径段判定，不能只看首段——
# 2026-12-25 实测：`assets/baseline/files/.github/workflows/ci.yml`（基线副本里的同名目录）
# 首段是 `assets`，首段判断放它进包，而 shutil.ignore_patterns 按名字在任何深度排掉它，
# 于是「指纹 69 文件 / zip 68 条目」两套口径打架，REL-005/REL-009 同时报错。
_REPO_META_PARTS = {".git", ".github", ".githooks", ".csiv", "skills_publish", "__pycache__"}


def _meta_in_parts(p: "Path") -> bool:
    """【中】路径里是否出现仓库元数据目录段（任意深度）。"""
    return any(part in _REPO_META_PARTS for part in p.parts)


def pkg_excluded(rel: "Path") -> bool:
    """【中】该相对路径是否不进包：目录类排除 + 名称类排除（测试证据是产物，不是技能内容）。

    v1.4.16：`scripts/测试与证据/结果.json` 原先会被打进包，而它每跑一次回归就重写，
    于是同一份技能内容每次打包字节数都不同（实测 186,887 → 187,189 B），
    内容指纹随之抖动——「这份包是不是我发的」这个判据直接失效。

    v1.4.21：技能目录被纳入 git 之后，`.git/` 若不排除就会被整个打进发布包
    （实测 66 → 137 文件、457,213 → 611,205 B，多出的 69 个全是 git 对象），
    而且每次 commit 都会改写指纹，让「内容没变」这件事再也测不出来。
    """
    posix = rel.as_posix()
    if any(posix == d or posix.startswith(d + "/") for d in _PKG_IGNORE_DIRS):
        return True
    if _meta_in_parts(rel) or rel.name in (".gitignore", ".gitattributes"):
        return True
    if rel.name == "__pycache__" or rel.suffix in (".pyc",) or rel.name.endswith(".heal.tmp"):
        return True
    # 2026-12-25（S107）：`LICENSE` 必须排除。SkillHub 的打包白名单不认无扩展名文件，
    # 真打一次就 400：`{"error": "不允许的文件类型: LICENSE"}`。
    # 上一版为了让 LIC-001 的「zip 内有 LICENSE」变绿把它塞进包，代价是
    # 1.4.27 → 1.4.30 连续四个版本全部发不出去，而本地门禁一路全绿——
    # 门禁要求的产物，被发布平台判定为非法，这种矛盾只能由「不要求它进包」来解。
    # 许可证条款改由包内 `SKILL.md` 的「许可证」段承载，LIC-001 同时守这两头。
    if rel.name in _PKG_BARE_EXCLUDED:
        return True
    return "__pycache__" in rel.parts


def pkg_ignore():
    """【中】打包排除规则，单一定义：内容指纹与 zip 打包必须用同一套，否则指纹对不上包。"""
    base = shutil.ignore_patterns(*_PKG_IGNORE_NAMES)

    def _ignore(src: str, names: List[str]) -> set:
        skip = set(base(src, names))
        for n in names:
            if pkg_excluded(Path(n)) or (Path(src) / n).as_posix().endswith(tuple(_PKG_IGNORE_DIRS)):
                skip.add(n)
        return skip

    return _ignore


def content_fingerprint(skill_root: Path) -> Tuple[str, int, int]:
    """【中】按「实际会进包的文件」算内容指纹：sha256(相对路径 + 文件 sha256 序列)，返回 (指纹, 文件数, 字节数)。

    与 stage_and_pack 内的累加口径完全一致，所以它代表的就是「上传上去的那份内容」，
    而不是「磁盘上碰巧有的东西」——两者在存在排除项时会不同。
    """
    h = hashlib.sha256()
    n = total = 0
    for p in sorted(skill_root.rglob("*")):
        rel = p.relative_to(skill_root)
        if not p.is_file() or pkg_excluded(rel):
            continue
        data = p.read_bytes()
        h.update(rel.as_posix().encode() + b"\0" + hashlib.sha256(data).digest())
        n += 1
        total += len(data)
    return h.hexdigest(), n, total


def load_receipt() -> Optional[Dict[str, Any]]:
    """【中】读取本机最近一次成功发布回执，避免审核索引滞后期间重复发布同版本。"""
    if not RECEIPT_FILE.exists():
        return None
    try:
        return json.loads(RECEIPT_FILE.read_text(encoding="utf-8")).get(SLUG)
    except (ValueError, OSError):
        return None


def receipt_matches(rcpt: Any, local: Tuple[int, int, int], local_meta: Dict[str, Any]) -> bool:
    """【中】判断「本机已成功发布该版本、等待审核」，用于避免重复提交。

    2026-12-24 修复：原先还要求 `rcpt.local_publishedAt == _meta.publishedAt`，
    但 publishedAt 由平台回执/CLI 在发布过程中改写，回执记的是改写**前**的值，
    两者正常流程下就不相等 —— 于是每次 auto 都判定「没发过」，对着同一个版本反复提交。
    现在只认「版本号相同 + 有 versionId」这个事实，时间戳仅作记录不再作判据。
    """
    if not rcpt:
        return False
    if parse_version(str(rcpt.get("version", ""))) != local:
        return False
    if not rcpt.get("versionId"):
        return False
    return True


def save_receipt(published: Dict[str, Any], published_at: Any,
                 pack_info: Optional[Dict[str, Any]] = None,
                 skill_root: Optional[Path] = None) -> None:
    """【中】记录成功发布回执：版本 + versionId + **内容指纹** + 上传来源 + 最近 10 条历史。

    v1.4.15：回执从「只记版本」升级为「记清是哪一份内容、从哪个目录发的」。
    动机是 2026-12-24 的三次翻车：① 同版本号被别人发布了不同内容，本机却报「已发布」；
    ② 事后只能靠回执文件 mtime 猜是哪个会话发的；③ 版本号空转（内容没变只改号）无从发现。
    """
    try:
        data = json.loads(RECEIPT_FILE.read_text(encoding="utf-8")) if RECEIPT_FILE.exists() else {}
    except (ValueError, OSError):
        data = {}
    info = pack_info or {}
    entry: Dict[str, Any] = {
        "version": published.get("version"), "versionId": published.get("versionId"),
        "reviewStatus": published.get("reviewStatus"), "local_publishedAt": published_at,
        "contentFingerprint": info.get("contentFingerprint"),
        "fileCount": info.get("fileCount"),
        # zipBytes 曾误存「解压后内容字节数」（实测 390,773 vs 实际包 182,260），
        # 字段名与含义不符比缺字段更坏；现在字节两分清：contentBytes 内容字节，zipBytes 压缩包大小。
        "contentBytes": info.get("contentBytes"), "zipBytes": info.get("zipBytes"),
        "uploadedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "uploadedFrom": str(skill_root) if skill_root else None,
    }
    prev_hist = [h for h in (data.get(SLUG, {}).get("history") or []) if isinstance(h, dict)]
    # 历史条目必须是 entry 的**副本**：直接把 entry 放进 hist 再赋给 entry["history"]
    # 会造出自引用环，json.dumps 当场报 "Circular reference detected"
    # （2026-12-25 实测：平台已发布成功，本地回执却写不下去，状态变成 error）。
    hist = [h for h in prev_hist if h.get("version") != entry["version"]][-9:] + [dict(entry)]
    entry["history"] = hist
    data[SLUG] = entry
    RECEIPT_FILE.parent.mkdir(parents=True, exist_ok=True)
    RECEIPT_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _namespace() -> str:
    """【中】从 SLUG 取命名空间：`@user_xxx/slug` -> `user_xxx`。"""
    return SLUG.split("/", 1)[0].lstrip("@")


# ---------- 版本号占用申报（跨会话，防同号互踩） ----------
# 本机多个项目会话共用同一个技能目录，已经真实发生过三次抢号：两条线同时升到同一版本号，
# 后发的那条 409 VERSION_EXISTS，或把半成品先占住号。撞车后只能在发布时被动让号，
# 代价是空号与不可信回执。这里让「我要用这个号」在动手前就可见：申报文件放 ~/.skillhub
# （跨技能目录共享），带心跳与 TTL，进程崩掉超时即失效，不需要人工清理。
CLAIM_FILE = Path(os.environ.get("CSIV_CLAIM_FILE")
                  or (Path.home() / ".skillhub" / "csiv_version_claims.json"))
CLAIM_TTL = 900
_now = time.time


def _claim_key() -> str:
    return "%s/%s" % (_namespace(), SLUG.lstrip("@").split("/", 1)[-1])


def _host() -> str:
    return os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "unknown"


def _load_claims() -> Dict[str, Any]:
    try:
        if CLAIM_FILE.exists():
            data = json.loads(CLAIM_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def _save_claims(data: Dict[str, Any]) -> None:
    try:
        CLAIM_FILE.parent.mkdir(parents=True, exist_ok=True)
        CLAIM_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8", newline="\n")
    except OSError:
        pass  # 申报是协作优化，写不下去不能阻断发布本身


def claim_version(skill_root: Path, v_s: str, ttl: int = CLAIM_TTL,
                  force: bool = False) -> Dict[str, Any]:
    """【中】申报版本号；被别的活着的执行线占着就报 held，别发同号。

    判活只认心跳时间：同 pid 同号视为自己（可重入刷新），心跳过期即视为对方已死、可接管。
    """
    claims = _load_claims()
    key = _claim_key()
    cur = claims.get(key) if isinstance(claims.get(key), dict) else None
    now = _now()
    mine = bool(cur) and cur.get("pid") == os.getpid() and cur.get("version") == v_s
    stale = True
    age = None
    if cur and not mine:
        age = now - float(cur.get("heartbeat") or 0)
        stale = age >= ttl
        if not stale and not force:
            # 不变式是「同一时刻只有一条线在发布该技能」：换号段也不行，两个包同时上传
            # 会让回执与索引互相覆盖。同号与异号给不同说法，别让人误以为「跳号就能绕」。
            if cur.get("version") == v_s:
                hint = ("另一条执行线 %ds 前申报了同一个号 %s（pid=%s，目录 %s）：不要发同号，"
                        "等它结束或改号后再发" % (int(age), v_s, cur.get("pid"), cur.get("dir")))
            else:
                hint = ("另一条执行线 %ds 前申报了 %s（pid=%s，目录 %s），正在发布该技能："
                        "等它结束再发，换号段也不能绕（两个包同时上传会互相覆盖回执与索引）"
                        % (int(age), cur.get("version"), cur.get("pid"), cur.get("dir")))
            return {"status": "held", "version": cur.get("version"), "pid": cur.get("pid"),
                    "host": cur.get("host"), "dir": cur.get("dir"),
                    "age_seconds": int(age), "ttl": ttl, "hint": hint}
    claims[key] = {"version": v_s, "pid": os.getpid(), "host": _host(),
                   "dir": str(skill_root), "at": (cur or {}).get("at", now) if mine else now,
                   "heartbeat": now}
    _save_claims(claims)
    return {"status": "claimed", "version": v_s, "took_over_stale": bool(cur and not mine and stale),
            "previous": cur if cur and not mine else None}


def heartbeat_claim(v_s: str) -> None:
    """【中】长门禁期间刷新心跳，避免自己申报的号被别的会话判死接管。"""
    claims = _load_claims()
    cur = claims.get(_claim_key())
    if isinstance(cur, dict) and cur.get("pid") == os.getpid() and cur.get("version") == v_s:
        cur["heartbeat"] = _now()
        _save_claims(claims)


def release_version(v_s: str) -> Dict[str, Any]:
    """【中】发布结束（成功或失败）后释放申报；只释放自己的，不误删别人的。"""
    claims = _load_claims()
    key = _claim_key()
    cur = claims.get(key)
    if isinstance(cur, dict) and cur.get("version") == v_s and cur.get("pid") == os.getpid():
        del claims[key]
        _save_claims(claims)
        return {"status": "released", "version": v_s}
    return {"status": "not-mine", "version": v_s}



def parse_detail_payload(text: str) -> Tuple[Optional[Tuple[int, int, int]], str]:
    """【中】解析技能详情接口返回体，取 latestVersion.version。

    平台详情接口只给版本号、**不给 versionId**（已知限制），拿它判断「远端到底是哪一版」够用。
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None, "详情接口返回非 JSON"
    latest = (data or {}).get("latestVersion") or {}
    v = parse_version(str(latest.get("version", "")).strip())
    if not v:
        return None, "详情接口无 latestVersion.version"
    return v, "api 详情"


def remote_version_api(timeout: int = 25) -> Tuple[Optional[Tuple[int, int, int]], str]:
    """【中】用 HTTP 详情接口查远端版本（CLI search 失败时的回落路径）。

    为什么必须有回落：2026-12-25 实测 `--mode check` 报 `status: offline, remote: null`
    （`skillhub search` 那次请求失败），几分钟后 `--mode publish` 就用同一条 search
    读到了远端 1.4.23。把「一次请求失败」当成「远端没有这个技能」是错的：
    load 阶段的 `--mode auto` 会因此判成「有未发布改动」，做出多余发布。
    """
    import urllib.request

    url = "https://api.skillhub.cn/api/v1/skills/%s?namespace=%s" % (PUBLIC_SLUG, _namespace())
    req = urllib.request.Request(url, headers={"User-Agent": "csiv-sync-publish"})
    cred = Path.home() / ".skillhub" / "credentials.json"
    try:
        if cred.exists():
            tok = (json.loads(cred.read_text(encoding="utf-8")) or {}).get("token")
            if tok:
                req.add_header("Authorization", "Bearer %s" % tok)
    except Exception:
        pass
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return parse_detail_payload(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        return None, "详情接口失败: %s" % str(e)[:160]


def remote_version(override: Optional[str] = None, timeout: int = 40) -> Tuple[Optional[Tuple[int, int, int]], str]:
    """【中】查询 SkillHub 远端版本；override 供离线/模拟测试；失败返回 (None, 原因)。

    v1.4.25：CLI search 失败或没命中时回落到 HTTP 详情接口，避免把网络抖动
    误判成「远端不存在」（实测 check 报 offline、紧接着 publish 就读到 1.4.23）。
    """
    if override:
        v = parse_version(override)
        return (v, "override") if v else (None, "invalid override: %s" % override)
    reason = ""
    if SKILLHUB_CLI.exists() or Path(SKILLHUB).exists() or shutil.which("skillhub"):
        rc, out, err = run(cli(["search", PUBLIC_SLUG, "--json"]), timeout=timeout)
        if rc != 0:
            reason = "skillhub search rc=%d: %s" % (rc, (err or out).strip()[:160])
        else:
            for line in out.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                for item in data.get("results", []):
                    if item.get("slug") == SLUG or item.get("publicSlug") == PUBLIC_SLUG:
                        v = parse_version(str(item.get("version", "")))
                        return (v, "skillhub search") if v else (None, "远端版本不可解析")
            reason = "search 未命中 %s" % PUBLIC_SLUG
    else:
        reason = "skillhub CLI 缺失"
    v, api_reason = remote_version_api()
    if v:
        return v, api_reason
    return None, "%s；回落详情接口也失败：%s" % (reason, api_reason)


def doctor_check(skill_root: Path, project_root: Path, heal: bool = True) -> Tuple[bool, str]:
    """【中】执行 doctor；非 0 时按硬规则先 --heal 再复验。"""
    doctor = skill_root / "scripts" / "doctor.sh"
    rc, out, err = bash_call(doctor, str(project_root), cwd=project_root)
    text = (out + err).strip()
    if rc == 0:
        return True, text
    if heal:
        rc2, out2, err2 = bash_call(doctor, str(project_root), "--heal", cwd=project_root)
        if rc2 == 0:
            return True, (text + "\n" + out2 + err2).strip()
        return False, (text + "\n" + out2 + err2).strip()
    return False, text


def heal_verify(skill_root: Path) -> Tuple[int, str]:
    """【中】基线一致性检查（0=一致/仅漂移，非 0=缺失或损坏）。"""
    rc, out, err = bash_call(skill_root / "scripts" / "heal.sh", "verify", cwd=skill_root)
    return rc, (out + err).strip()


def suite_check(skill_root: Path) -> Tuple[bool, str]:
    """【中】运行技能全套回归；本地 Python 缺 PyYAML 时自动回退 WSL Python。"""
    suite = skill_root / "scripts" / "运行全套测试.py"
    attempts: List[Tuple[str, List[str], Optional[Path]]] = [
        ("local-python3", [sys.executable, str(suite)], skill_root),
    ]
    if WSL:
        wsl_root = sh_path(skill_root, "wsl")
        attempts.append(("wsl-python3", [
            WSL, "-d", "Ubuntu", "-u", "root", "bash", "-lc",
            "cd %s && CSIV_SKILL=%s python3 scripts/运行全套测试.py" % (
                shlex.quote(wsl_root), shlex.quote(wsl_root)),
        ], None))
    last = ""
    for label, cmd, cwd in attempts:
        rc, out, err = run(cmd, cwd=cwd, timeout=900)
        tail = (out + err).strip().splitlines()[-1:] or [""]
        last = "%s rc=%d %s" % (label, rc, tail[0][:200])
        if rc == 0 and '"critical_pass": true' in out:
            return True, last
    return False, "回归门禁失败: " + last


def bump_version(skill_root: Path, old: Tuple[int, int, int], kind: str,
                 apply: bool = True) -> Tuple[int, int, int]:
    """【中】按 patch/minor/major 递增版本号并同步 SKILL.md/_meta.json/doctor/套件。

    `apply=False` 只算出新号、不落盘：`--dry-run` 的意义是「让我先看看会发生什么」，
    而 v1.19.0 之前它照样改写 SKILL.md/_meta.json/doctor.sh/运行全套测试.py 四处——
    看清代价的动作本身就产生了代价。
    """
    major, minor, patch = old
    if kind == "patch":
        new = (major, minor, patch + 1)
    elif kind == "minor":
        new = (major, minor + 1, 0)
    elif kind == "major":
        new = (major + 1, 0, 0)
    else:
        raise ValueError("unknown bump kind: %s" % kind)
    if not apply:
        return new
    old_s, new_s = ver_str(old), ver_str(new)
    short_new = "%d.%d" % (major, minor) if kind == "patch" else "%d.%d" % new[:2]

    def edit_bytes(path: Path, fn) -> None:
        """【中】按字节改写以保留原换行符（Windows 文本模式会把 LF 转成 CRLF 破坏 .sh）。"""
        raw = path.read_bytes()
        path.write_bytes(fn(raw))

    def bump_skill_md(b: bytes) -> bytes:
        # 兼容 LF/CRLF：按行首锚定替换 frontmatter 的 metadata.version 与顶层 version
        b = re.sub(rb'(?m)^(  version: )\d+\.\d+\.\d+',
                   lambda m: m.group(1) + new_s.encode(), b, count=1)
        return re.sub(rb'(?m)^(version: )\d+\.\d+\.\d+',
                      lambda m: m.group(1) + new_s.encode(), b, count=1)
    edit_bytes(skill_root / "SKILL.md", bump_skill_md)
    p = skill_root / "_meta.json"
    d = json.loads(p.read_bytes().decode("utf-8"))
    d["version"] = new_s
    d["publishedAt"] = int(time.time() * 1000)
    p.write_bytes((json.dumps(d, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    edit_bytes(skill_root / "scripts" / "doctor.sh", lambda b: re.sub(
        rb'echo "== CSIV doctor v\d+\.\d+ ', ('echo "== CSIV doctor v%s ' % short_new).encode(), b, count=1))
    edit_bytes(skill_root / "scripts" / "运行全套测试.py", lambda b: b.replace(
        ("'skill_version': '%s'" % old_s).encode(), ("'skill_version': '%s'" % new_s).encode(), 1))
    return new


def bump_then_publish(skill_root: Path, project_root: Path, local: Tuple[int, int, int],
                      kind: str, dry_run: bool, skip_suite: bool) -> Dict[str, Any]:
    """【中】同号内容已变时的唯一合法出路：先升版，再发新版。

    v1.19.0 之前 `--auto-bump` 只挂在 `local <= remote` 一条分支上，而最常见的卡点恰恰是
    `local > remote`（远端索引非单调，SKILL 0.1 第 51 条有实测记录）——那时本机回执里同一号
    的指纹早就变了，代码直接报 `same-version-different-content`，还在 note 里建议
    「先升版本号：--auto-bump patch」：**建议与执行断开了**，用户照着提示加上参数也没有任何效果。
    """
    new = bump_version(skill_root, local, kind, apply=not dry_run)
    out = dict(do_publish(skill_root, project_root, new, dry_run, skip_suite))
    out["local"] = ver_str(new)
    out["bumped_from"] = ver_str(local)
    out["auto_bump"] = kind
    return out


def changelog_for(skill_root: Path, version: str) -> str:
    """【中】从 变更记录.md 提取对应版本小节，缺省给出自动发布说明。"""
    p = skill_root / "变更记录.md"
    if p.exists():
        lines = p.read_text(encoding="utf-8").splitlines()
        head = "## v" + version
        for i, line in enumerate(lines):
            if line.startswith(head):
                block = [line.strip()]
                for nxt in lines[i + 1:i + 9]:
                    if nxt.startswith("## "):
                        break
                    if nxt.strip():
                        block.append(nxt.strip())
                return "；".join(block)[:900]
    return "v%s：本地更新自动发布（doctor/基线/全套回归门禁通过）" % version


def stage_and_pack(skill_root: Path, out_zip: Path) -> Tuple[bool, Dict[str, Any]]:
    """【中】暂存干净副本并用 Python zipfile 打包（强制 UTF-8 标志，兼容 skillhub install 解压）。

    v1.4.2 实测：WSL Info-ZIP 未置通用位 0x800，Python zipfile 按 CP437 解码会把
    「自愈.py」等中文名解成乱码导致安装后 doctor FAIL；故以平台安装器为准，统一 Python 打包。

    v1.4.15：顺带在打包过程中累加内容指纹（口径同 content_fingerprint），
    这样「回执记的指纹」与「真正上传的包」天然一致，不需要事后再猜。
    """
    ignore = pkg_ignore()
    h = hashlib.sha256()
    n = total = 0
    with tempfile.TemporaryDirectory(prefix="csiv_publish_") as tmp:
        staging = Path(tmp) / SKILL_DIRNAME
        shutil.copytree(skill_root, staging, ignore=ignore)
        out_zip.parent.mkdir(parents=True, exist_ok=True)
        import zipfile
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(staging.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(staging)
                arc = p.relative_to(tmp).as_posix()
                data = p.read_bytes()
                h.update(rel.as_posix().encode() + b"\0" + hashlib.sha256(data).digest())
                n += 1
                total += len(data)
                zi = zipfile.ZipInfo(arc)
                zi.compress_type = zipfile.ZIP_DEFLATED
                if any(ord(c) > 127 for c in arc):
                    zi.flag_bits |= 0x800  # UTF-8 文件名标志
                z.writestr(zi, data)
        # 自检：用 Python zipfile 解码全部条目，确保中文名无乱码
        with zipfile.ZipFile(out_zip) as z:
            names = z.namelist()
            for required in ["SKILL.md", "scripts/doctor.sh", "scripts/自愈.py",
                             "scripts/sync_publish.py", "assets/baseline/MANIFEST.json"]:
                if SKILL_DIRNAME + "/" + required not in names:
                    return False, {"desc": "打包自检失败：缺少 %s" % required}
        return True, {"desc": "Python zipfile(UTF-8) %d bytes" % out_zip.stat().st_size,
                      "contentFingerprint": h.hexdigest(), "fileCount": n,
                      "contentBytes": total, "zipBytes": out_zip.stat().st_size}


def failure_signature(kind: str, code: str, text: str) -> str:
    """【中】把一次失败压成可比对的签名：同类同码 + 首行去掉数字与路径。

    目的是让「同一个坑掉第二次」变成可观测事实。数字与时间戳必须抹掉，
    否则每次都是新签名，永远攒不出重复计数。
    """
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    first = re.sub(r"[A-Za-z]:\\[^\s\"']+", "<path>", first)
    first = re.sub(r"\d+", "N", first)
    return ("%s|%s|%s" % (kind or "?", code or "-", first[:120])).strip()


def record_publish_failure(res: Dict[str, Any], limit: int = 2) -> Dict[str, Any]:
    """【中】把失败签名落盘；同一签名累计到 limit 次就建议固化成规则。

    动机：分类表 `_DETERMINISTIC_HINTS` 是我手写的，只覆盖「我已经踩过的坑」。
    没有证据沉淀，新坑第二次出现时仍然靠人眼读 detail —— 而归类的价值恰恰在于「第二次不用再想」。
    """
    sig = failure_signature(res.get("failure_kind", ""), str(res.get("failure_code") or ""),
                            str(res.get("detail") or ""))
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "version": res.get("version"), "status": res.get("status"),
             "kind": res.get("failure_kind"), "code": res.get("failure_code"),
             "signature": sig}
    seen = 0
    try:
        FAILURE_LOG.parent.mkdir(parents=True, exist_ok=True)
        if FAILURE_LOG.exists():
            for ln in FAILURE_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    if json.loads(ln).get("signature") == sig:
                        seen += 1
                except ValueError:
                    continue
        with FAILURE_LOG.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        res["failure_evidence"] = "记录失败证据时出错：%s" % exc
        return res
    seen += 1
    res["failure_signature"] = sig
    res["failure_seen"] = seen
    if seen >= limit and res.get("failure_kind") in ("unknown", "deterministic"):
        res["recurring_failure"] = {
            "signature": sig, "count": seen,
            "suggest": "同一失败已出现 %d 次：把它固化成 classify_publish_failure 的规则"
                       "（确定性 → 加进 _DETERMINISTIC_HINTS 并写 hint；可重试 → 加进重试特征），"
                       "不要每次靠人读 detail" % seen}
    return res


def reconcile_version_exists(res: Dict[str, Any], v_s: str, fp: str) -> Dict[str, Any]:
    """【中】撞 409 时先分「这就是我发的」与「号被别人占了」，再决定要不要升版。

    2026-12-25 实测：发布 1.4.33 成功后，远端搜索索引给出的最新版本竟回落到 1.4.27（非单调）。
    若 `--mode auto` 据索引判「本地更新」再去发同号，会撞 409；而通用 409 hint 写着
    「升 version 再发」—— 照做就会产出一个内容不变的空转版本。判断只能靠本机回执的指纹：
    回执里这个版本号 + 指纹与本次一致 → 已经发过了；版本号相同但指纹不同 → 号被别的内容占了。
    """
    if res.get("failure_kind") != "deterministic":
        return res
    if res.get("failure_code") not in ("409", "VERSION_EXISTS") and "VERSION_EXISTS" not in str(res.get("detail", "")):
        return res
    rcpt = load_receipt() or {}
    if rcpt.get("version") != v_s:
        res["hint"] = ("该版本号在平台上已被别的内容占用：升 version 再发（`--auto-bump patch`），"
                       "不要用同一号硬试")
        return res
    if rcpt.get("contentFingerprint") == fp:
        res["status"] = "already-published"
        res["reason"] = ("远端 %s 上已是本机这份内容（内容指纹一致，versionId=%s）：无需重发。"
                         "平台索引可能滞后甚至非单调，以回执为准确认「发过了」"
                         % (v_s, rcpt.get("versionId")))
        res["hint"] = "不要重发，也不要为了「让索引看起来对」而升一个空号；等审核走完即可"
    else:
        res["status"] = "same-version-different-content"
        res["hint"] = ("回执里同号但内容指纹不同：远端那份不是本机这份内容。先确认哪边是现行版本，"
                       "再决定升版（不要直接覆盖重发）")
    return res


def reconcile_retry_collision(res: Dict[str, Any], v_s: str, version: Tuple[int, int, int],
                              attempt_meta: Dict[str, Any], text: str) -> Dict[str, Any]:
    """【中】识别「假失败」：前一次网络断，重试撞 409，而远端其实已是目标版本。

    WiFi 掉在「服务端已收下、客户端没收到响应」那一秒就会这样。若当成发布失败去升号重发，
    凭空多一个空转版本，把「到底发过什么」搅浑。故以远端版本为裁决：等于目标版本 → 已上传。
    单独成函数是为了能直接测这条判断，不必跑完 doctor/回归/打包整条门禁链。
    """
    if res.get("failure_kind") != "deterministic":
        return res
    kinds = [a.get("kind") for a in (attempt_meta.get("attempts") or [])]
    if "retryable" not in kinds:
        return res
    if attempt_meta.get("code") not in ("409", "VERSION_EXISTS") and "VERSION_EXISTS" not in text:
        return res
    rv, _how = remote_version()
    if rv != version:
        return res
    res["status"] = "published-unconfirmed"
    res["remote_index"] = ver_str(rv)
    res["hint"] = ("包很可能已上传成功，只是回执没取到 versionId：不要改号重发，"
                   "用 --mode audit 与 skillhub install --force 逐文件核对内容")
    res["reason"] = ("第 %d 次尝试网络失败、随后撞 409 VERSION_EXISTS，且远端已是 %s："
                     "这是「上传成功但响应丢失」，不是发布失败"
                     % (kinds.index("retryable") + 1, v_s))
    return res


def do_publish(skill_root: Path, project_root: Path, version: Tuple[int, int, int],
               dry_run: bool, skip_suite: bool) -> Dict[str, Any]:
    """【中】发布入口：先申报版本号，再跑门禁链，结束（无论成败）释放申报。

    申报放在门禁链**之前**：抢号事故都发生在「两条线各自跑完几分钟门禁、然后在同一刻上传」，
    只在真正上传那一秒占号等于没占。门禁期间靠 TTL(900s) 保活，进程崩掉也不会留下死锁。
    """
    v_s = ver_str(version)
    if dry_run:
        return dict(_publish_body(skill_root, project_root, version, dry_run, skip_suite),
                    claim={"status": "skipped-dry-run"})
    claim = claim_version(skill_root, v_s)
    if claim.get("status") == "held":
        return {"action": "publish", "status": "blocked-version-claimed", "version": v_s,
                "claim": claim, "hint": claim.get("hint"),
                "reason": "版本号被另一条执行线占着，未开始跑门禁"}
    heartbeat_claim(v_s)
    try:
        res = _publish_body(skill_root, project_root, version, dry_run, skip_suite)
    finally:
        release_version(v_s)
    res["claim"] = claim
    return res


def _publish_body(skill_root: Path, project_root: Path, version: Tuple[int, int, int],
                  dry_run: bool, skip_suite: bool) -> Dict[str, Any]:
    """【中】发布门禁链：doctor → 基线重建 → verify/integrity → 回归 → dry-run → 发布 → 远端复核。

    基线重建必须先于回归：本地更新（含本脚本自身）会改变 SKILL.md/脚本哈希，
    若先跑回归，HEAL/DOC 用例会因旧基线必然失败（v1.4.1 实测）。
    """
    v_s = ver_str(version)
    gates: Dict[str, Any] = {}
    ok, out = doctor_check(skill_root, project_root)
    gates["doctor_before"] = "pass" if ok else "fail"
    if not ok:
        return {"action": "publish", "status": "blocked", "reason": "doctor 未通过",
                "detail": out[-800:], "gates": gates}
    rc, out = heal_verify(skill_root)
    gates["heal_verify_before"] = "pass" if rc in (0, 3) else "fail"
    if rc not in (0, 3):
        return {"action": "publish", "status": "blocked", "reason": "基线文件缺失或损坏",
                "detail": out[-800:], "gates": gates}
    rc, out, err = bash_call(skill_root / "scripts" / "heal.sh", "snapshot", "--force", cwd=skill_root)
    if rc != 0:
        return {"action": "publish", "status": "blocked", "reason": "重建基线失败",
                "detail": (out + err)[-800:], "gates": gates}
    rc, out = heal_verify(skill_root)
    gates["heal_verify_after"] = "pass" if rc == 0 else "fail"
    if rc != 0:
        return {"action": "publish", "status": "blocked", "reason": "重建基线后 verify 非 0",
                "detail": out[-800:], "gates": gates}
    rc, integ, _ = bash_call(skill_root / "scripts" / "heal.sh", "integrity", "--json", cwd=skill_root)
    gates["integrity"] = integ.strip()[:400]
    ok, out = doctor_check(skill_root, project_root)
    gates["doctor_after"] = "pass" if ok else "fail"
    if not ok:
        return {"action": "publish", "status": "blocked", "reason": "重建基线后 doctor 未通过",
                "detail": out[-800:], "gates": gates}
    if not skip_suite:
        ok, out = suite_check(skill_root)
        gates["suite"] = "pass" if ok else "fail"
        if not ok:
            return {"action": "publish", "status": "blocked", "reason": "技能全套回归未通过",
                    "detail": out[-800:], "gates": gates}

    # 发布前自审：回执脏（版本回退、空转、字节不符）时，先把账理清再发，
    # 否则新条目会叠在一份已经不可信的历史上，事后无从分辨哪条是真的。
    audit_before = audit_release(skill_root)
    gates["audit_before"] = audit_before.get("status")
    if audit_before.get("status") == "audit-fail":
        return {"action": "publish", "status": "blocked-audit-fail", "version": v_s,
                "reason": "发布链自审未通过，先修复回执再发布（清单见 audit.failed）",
                "audit": audit_before, "gates": gates}

    out_dir = skill_root.parent.parent / "skills_publish" if skill_root.parent.name.startswith("@") else skill_root.parent / "skills_publish"
    out_zip = out_dir / ("%s-%s.zip" % (SKILL_DIRNAME, v_s))
    ok, pack_info = stage_and_pack(skill_root, out_zip)
    if not ok:
        return {"action": "publish", "status": "blocked", "reason": "打包失败",
                "detail": pack_info.get("desc", ""), "gates": gates}
    gates["package"] = pack_info.get("desc")
    fp = pack_info.get("contentFingerprint")
    # 版本号空转检测：内容与历史某次发布逐字节相同，则本次只是改了个号（2026-12-24 实测
    # 远端 1.4.14 与 1.4.13 内容完全一致），必须在结果里说出来，否则「发了一版」等于没发。
    prev_hist = (load_receipt() or {}).get("history") or []
    same_as = next((h.get("version") for h in reversed(prev_hist)
                    if isinstance(h, dict) and h.get("contentFingerprint") == fp), None)

    cmd = cli(["publish", str(out_zip), "--version", v_s,
               "--changelog", changelog_for(skill_root, v_s), "--json"])
    if dry_run:
        cmd.append("--dry-run")
    rc, out, err, attempt_meta = publish_attempt(cmd, timeout=300)
    if rc != 0:
        kind = attempt_meta.get("kind", "unknown")
        # 确定性拒绝不要再试：把「该改什么」直接写成 hint，而不是让人从 detail 里猜。
        res = {"action": "publish", "status": "failed",
               "reason": "skillhub publish 失败（%s，共 %d 次尝试）"
                         % (kind, len(attempt_meta.get("attempts") or [])),
               "failure_kind": kind, "failure_code": attempt_meta.get("code"),
               "retryable": kind == "retryable", "hint": attempt_meta.get("hint"),
               "attempts": attempt_meta.get("attempts"),
               "detail": (out + err)[-1200:], "zip": str(out_zip), "gates": gates}
        # 假失败：前一次尝试网络断了，但平台那边其实已经收下；重试才撞到 409 VERSION_EXISTS。
        # 这时若直接报 failed 并升号重发，就会造出一个空转版本，把「发没发过」搅浑。
        res = reconcile_retry_collision(res, v_s, version, attempt_meta, out + err)
        if res.get("status") == "failed":
            # 没走到「假失败」情形，也要先把 409 分成「我发的」与「号被占了」，再谈升版。
            res = reconcile_version_exists(res, v_s, fp)
        res["version"] = v_s
        if res.get("status") == "failed":
            res = record_publish_failure(res)
        return res
    published = None
    for line in out.splitlines():
        if line.strip().startswith("{"):
            try:
                published = json.loads(line.strip())
            except ValueError:
                pass
    if dry_run:
        return {"action": "publish", "status": "dry-run", "version": v_s,
                "zip": str(out_zip), "gates": gates, "published": published}
    # 发布响应是权威回执；search 索引在 reviewStatus=pending 期间可能滞后，仅作参考。
    remote_after, how = remote_version()
    ok_resp = isinstance(published, dict) and published.get("ok") is True and published.get("version") == v_s
    if not ok_resp:
        return {"action": "publish", "status": "verify-failed", "version": v_s,
                "remote_after": ver_str(remote_after) if remote_after else None,
                "detail": out[-800:], "zip": str(out_zip), "gates": gates}
    save_receipt(published, local_version(skill_root)[1].get("publishedAt"), pack_info, skill_root)
    # 发布后自审：此时回执已含新条目，验证「记下来的」与「真上传的」确实自洽。
    # 包已上传，失败不能回滚，只能把状态标红——但绝不允许静默通过。
    audit_after = audit_release(skill_root)
    gates["audit_after"] = audit_after.get("status")
    review = published.get("reviewStatus")
    res = {"action": "publish",
           "status": "published-pending-review" if review == "pending" else "published",
           "version": v_s, "review_status": review,
           "content_fingerprint": fp, "file_count": pack_info.get("fileCount"),
           "remote_index": ver_str(remote_after) if remote_after else None,
           "remote_index_note": "索引尚未刷新（审核中属正常）" if remote_after != version else "索引已同步",
           "zip": str(out_zip), "gates": gates, "published": published,
           "audit": audit_after}
    if audit_after.get("status") == "audit-fail":
        res["status"] = "published-audit-fail"
        res["reason"] = ("包已上传（versionId=%s），但发布后自审未通过：%s —— 回执不可信，"
                         "后续判断不要采信本机回执"
                         % (published.get("versionId"), audit_after.get("failed")))
    if same_as:
        res["content_unchanged_since"] = same_as
        res["warning"] = ("本版本与 %s 内容逐字节相同，只是版本号变了："
                          "这种空转版本会让「发了什么」失去信号" % same_as)
    return res


def do_upgrade(skill_root: Path, project_root: Path, remote: Tuple[int, int, int],
               dry_run: bool) -> Dict[str, Any]:
    """【中】远端较新时自动安装并复验基线/doctor。"""
    cur, _ = local_version(skill_root)
    l_s, r_s = ver_str(cur), ver_str(remote)
    if dry_run:
        return {"action": "upgrade", "status": "dry-run", "from": l_s, "to": r_s,
                "command": cli(["install", SLUG, "--dir", str(detect_install_dir(skill_root)), "--force"])}
    install_dir = detect_install_dir(skill_root)
    rc, out, err, attempt_meta = publish_attempt(
        cli(["install", SLUG, "--dir", str(install_dir), "--force", "--json"]), timeout=300)
    if rc != 0:
        return {"action": "upgrade", "status": "failed", "from": l_s, "to": r_s,
                "failure_kind": attempt_meta.get("kind"), "retryable": attempt_meta.get("kind") == "retryable",
                "hint": attempt_meta.get("hint"), "attempts": attempt_meta.get("attempts"),
                "detail": (out + err)[-1200:]}
    new_ver, _ = local_version(skill_root)
    if new_ver != remote:
        return {"action": "upgrade", "status": "verify-failed", "from": l_s, "to": r_s,
                "actual": ver_str(new_ver), "detail": (out + err)[-800:]}
    ok_d, out_d = doctor_check(skill_root, project_root)
    rc_h, out_h = heal_verify(skill_root)
    status = "upgraded" if (ok_d and rc_h == 0) else "upgraded-with-warning"
    return {"action": "upgrade", "status": status, "from": l_s, "to": ver_str(new_ver),
            "install_dir": str(install_dir), "doctor": "pass" if ok_d else "fail",
            "heal_verify": "pass" if rc_h == 0 else "fail",
            "hint": "升级完成，请重新读取新版本 SKILL.md 后继续执行",
            "detail": (out_d if not ok_d else out_h)[-600:]}


def audit_release(skill_root: Path) -> Dict[str, Any]:
    """【中】离线审计发布链：不联网，只核本机回执自洽与版本链完整性。

    动机（2026-12-25）：审核链比本地发布链慢三四拍（索引还停在 1.4.15，本地已发到 1.4.18），
    平台详情接口又只给 `latestVersion`、不给 versionId，于是「以前到底发过什么、
    是不是空转版本、有没有号被回退」在远端完全查不到 —— 只能靠本机回执自证。
    没有审计时，回执是一堆只写不读的字段；有了审计，它才能当证据用。
    """
    rcpt = load_receipt()
    local, _ = local_version(skill_root)
    findings: List[Dict[str, Any]] = []

    def add(cid: str, ok: bool, detail: str) -> None:
        findings.append({"check": cid, "ok": bool(ok), "detail": detail})

    # 没有回执时**不许整段早退**。早退等于把「本机没发过」当成「发布链没问题」：
    # 覆盖核对（AUD-7）与缺口核对（AUD-8）也随之消失，于是干净检出（CI 每次首跑）
    # 只看到一句 audit-no-receipt 就算过。回执类事实确实无从核对，那就标 skipped
    # 并明说「不算通过」；本地拿得到的事实（覆盖、缺口）照查。
    if not rcpt:
        for _cid, _what in (("AUD-1", "版本不回退"), ("AUD-2", "版本序列递增"),
                            ("AUD-3", "versionId 唯一"), ("AUD-4", "内容指纹互异"),
                            ("AUD-5", "字节自洽")):
            findings.append({"check": _cid, "ok": None, "skipped": True,
                             "detail": "本机无发布回执：%s 无从核对，记为未核对（不算通过）" % _what})

    top_v = parse_version(str((rcpt or {}).get("version", "")))
    # 本地可以领先回执（升了版还没发），但不该落后：落后说明目录被回退过，回执比代码新
    if rcpt:
        add("AUD-1", top_v is not None and local >= top_v,
            "回执顶层版本 %s vs 本地 %s（本地领先=有未发布改动，合格；落后=目录被回退）"
            % (rcpt.get("version"), ver_str(local)))

    if rcpt:
        hist = [h for h in (rcpt.get("history") or []) if isinstance(h, dict)] or [rcpt]
        vers = [parse_version(str(h.get("version", ""))) for h in hist]
        vers_ok = [v for v in vers if v]
        mono = len(vers_ok) < 2 or all(vers_ok[i] < vers_ok[i + 1] for i in range(len(vers_ok) - 1))
        add("AUD-2", mono, "历史版本序列 %s 必须严格递增（回退即版本号被抢注或回滚）"
            % [ver_str(v) for v in vers_ok])

        ids = [h.get("versionId") for h in hist if h.get("versionId")]
        add("AUD-3", len(ids) == len(set(ids)), "versionId 必须互不相同：%s" % ids)

        seen: Dict[str, Any] = {}
        dup: List[List[Any]] = []
        for h in hist:
            fp = h.get("contentFingerprint")
            if not fp:
                continue
            if fp in seen and seen[fp] != h.get("version"):
                dup.append([seen[fp], h.get("version")])
            seen.setdefault(fp, h.get("version"))
        add("AUD-4", not dup, "内容指纹重复的版本对（空转版本）: %s" % (dup or "无"))

        zb, cb = rcpt.get("zipBytes"), rcpt.get("contentBytes")
        add("AUD-5", isinstance(zb, int) and zb > 0 and (not isinstance(cb, int) or cb >= zb),
            "zipBytes=%s / contentBytes=%s（zipBytes 必须是压缩包字节，且不大于内容字节）" % (zb, cb))

    # 与 do_publish 用同一套目录与命名规则：原先按 SLUG 拼（含 "/"）去 glob，
    # 永远匹配不到，AUD-6 于是「没跑过却报合格」—— 又一个自造的假检查。
    out_dir = skill_root.parent.parent / "skills_publish" if skill_root.parent.name.startswith("@") \
        else skill_root.parent / "skills_publish"
    zips = sorted(out_dir.glob("%s-%s.zip" % (SKILL_DIRNAME, (rcpt or {}).get("version"))))
    if zips:
        actual = zips[-1].stat().st_size
        add("AUD-6", actual == zb, "磁盘包 %s = %d B vs 回执 zipBytes=%s" % (zips[-1].name, actual, zb))
    elif not rcpt:
        findings.append({"check": "AUD-6", "ok": None, "skipped": True,
                         "detail": "本机无发布回执：磁盘包字节无从比对，记为未核对（不算通过）"})
    else:
        add("AUD-6", True, "本机无该版本 zip 留存（%s），跳过磁盘核对，不计为失败" % out_dir)

    # AUD-7 把「理论 → 用例」的覆盖也纳入发布前审计：理论项没有 PASS 用例钉住
    # 时，文档写得再全也是没落地的许诺。没有回归结果文件时判「未跑」，不算失败。
    cov_py = Path(__file__).with_name("理论覆盖.py")
    # 允许从外面指定回归结果（`CSIV_RESULTS_FILE`）：这份文件是易变证据、不进包也不入库，
    # 干净检出时根本不存在。用例必须能自备夹具，否则「本机有上次遗留就绿、CI 首跑必红」。
    res_json = Path(os.environ.get("CSIV_RESULTS_FILE")
                    or (Path(__file__).with_name("测试与证据") / "结果.json"))
    _cov: Optional[Dict[str, Any]] = None
    if cov_py.exists() and res_json.exists():
        try:
            import subprocess as _sp
            _r = _sp.run([sys.executable, str(cov_py), "--results", str(res_json), "--json"],
                         capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=120)
            _d = json.loads(_r.stdout or "{}")
            _cov = _d
            add("AUD-7", bool(_d.get("ok")),
                "理论覆盖 %s/%s 项（未钉住：%s；悬空用例：%s）"
                % (_d.get("covered"), _d.get("total"),
                   _d.get("uncovered") or "无", _d.get("danglingCases") or "无"))
        except Exception as exc:  # 覆盖审计自身出错不掩盖发布结论，但必须留痕
            add("AUD-7", False, "理论覆盖审计执行失败：%s" % exc)
    else:
        add("AUD-7", True, "无回归结果或覆盖脚本，跳过理论覆盖核对，不计为失败")

    # AUD-8 缺口清单不许退化成空壳。AUD-7 说「已落地的都有用例钉住」，这句话单独
    # 出现时会被读成「理论全落地」；所以还要有另一侧：多少条明确没落地、凭什么能补齐。
    # 空行数够但补齐条件写「后续完善」的清单，比没有清单更误导，因此查内容不查行数。
    kg = (_cov or {}).get("knownGaps") or {}
    if _cov is None:
        add("AUD-8", True, "无覆盖审计结果，跳过缺口清单核对，不计为失败")
    elif not kg.get("present"):
        add("AUD-8", False, "缺口清单缺失（references/缺口清单.md）：只剩 36/36，等于宣称理论全落地")
    elif not kg.get("rows"):
        add("AUD-8", False, "缺口清单存在但无可执行条目（rows=0）")
    elif kg.get("problems"):
        add("AUD-8", False, "缺口条目不可执行：%s" % "；".join(kg["problems"][:5]))
    else:
        add("AUD-8", True, "缺口 %d 条：均写明补齐条件并归入三类状态（本机不可测/未实现/待拍板）"
            % kg["rows"])

    failed = [f["check"] for f in findings if f["ok"] is False]
    skipped = [f["check"] for f in findings if f.get("skipped")]
    status = "audit-fail" if failed else ("audit-no-receipt" if skipped else "audit-pass")
    out: Dict[str, Any] = {"action": "audit", "status": status, "local": ver_str(local),
                           "findings": findings, "failed": failed, "skipped": skipped}
    if rcpt:
        out.update(version=rcpt.get("version"), versionId=rcpt.get("versionId"))
    out["note"] = ("本机自证；平台侧不提供逐版本 versionId，跨端核对需 skillhub install --force 比对"
                   if not skipped else
                   "本机无发布回执：%s 未核对（不算通过）；覆盖与缺口核对已照常执行"
                   % "/".join(skipped))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="CSIV SkillHub 双向版本同步（调用即检查远端 / 更新即自动发布）")
    ap.add_argument("--mode", choices=["auto", "check", "upgrade", "publish", "audit"], default="auto")
    ap.add_argument("--skill-root", default=None, help="Skill 根目录（默认脚本上级目录）")
    ap.add_argument("--project-root", default=".", help="doctor 检查的项目根目录")
    ap.add_argument("--remote-version", default=None, help="覆盖远端版本查询（离线/测试）")
    ap.add_argument("--auto-bump", choices=["none", "patch", "minor", "major"], default="none",
                    help="本地内容相对基线漂移且版本持平时，自动递增版本再发布")
    ap.add_argument("--dry-run", action="store_true", help="仅输出计划，不安装/不发布")
    ap.add_argument("--force-publish", action="store_true", help="忽略本机发布回执，强制重发同一版本")
    ap.add_argument("--skip-suite", action="store_true", help="仅用于测试：跳过技能回归门禁")
    ap.add_argument("--json", action="store_true", help="stdout 只输出单行 JSON")
    args = ap.parse_args()

    skill_root = detect_skill_root(args.skill_root)
    project_root = Path(args.project_root).resolve()
    local, local_meta = local_version(skill_root)
    # audit 是离线自证：不查远端，避免把「网络可达性」混进发布链证据
    remote, remote_src = (None, "audit 离线模式") if args.mode == "audit" \
        else remote_version(args.remote_version)
    res: Dict[str, Any] = {
        "skill": SLUG, "mode": args.mode, "local": ver_str(local),
        "remote": ver_str(remote) if remote else None, "remote_source": remote_src,
        "local_meta": local_meta, "skill_root": str(skill_root),
    }
    try:
        if args.mode == "audit":
            res.update(audit_release(skill_root))
        elif args.mode == "check":
            if remote is None:
                res.update(action="check", status="offline")
            elif remote > local:
                res.update(action="check", status="upgrade-available", target=ver_str(remote))
            elif local > remote:
                res.update(action="check", status="publish-available", target=ver_str(local))
            else:
                res.update(action="check", status="up-to-date")
        elif args.mode == "upgrade":
            if remote is None:
                res.update(action="upgrade", status="offline")
            elif remote <= local:
                res.update(action="upgrade", status="not-needed")
            else:
                res.update(do_upgrade(skill_root, project_root, remote, args.dry_run))
        elif args.mode == "publish":
            if remote is not None and local <= remote:
                if args.auto_bump != "none":
                    fp_now, _, _ = content_fingerprint(skill_root)
                    last = (load_receipt() or {})
                    hist = last.get("history") or [last]
                    if hist and hist[-1].get("contentFingerprint") == fp_now:
                        res.update(action="publish", status="no-content-change",
                                   reason="本地内容与最近一次已发布版本逐字节相同，只落后版本号；"
                                          "升版只会产生空转版本，故不发布",
                                   last_published=hist[-1].get("version"),
                                   content_fingerprint=fp_now)
                    else:
                        res.update(bump_then_publish(skill_root, project_root, local,
                                                     args.auto_bump, args.dry_run, args.skip_suite))
                else:
                    # 本地版本号 == 远端、但本机回执里没有这个号：不是自己发的，是**别人占了这个号**。
                    # 2026-12-25 实测：同一 skill 被两条线路各自升到 1.28.0（内容互不相交），
                    # 本地 publish 只报一句 not-needed（「本地不高于远端」），读者会读成
                    # 「已经发过了」，实际自己这份根本发不出去，而且差一点用升版把对方的线抹掉。
                    # 判据：回执里有没有这个版本的 versionId —— 有才是「我发的」。
                    if local == remote and not receipt_matches(load_receipt(), local, local_meta):
                        res.update(action="publish", status="version-taken",
                                   version=ver_str(local), remote=ver_str(remote),
                                   reason="远端同号版本已有内容，但本机回执里没有该版本的 versionId："
                                          "这个号不是自己发的（跨机器撞号）。不要改号重发覆盖别人的线；"
                                          "先 skillhub install --force 到临时目录逐文件比对，"
                                          "取并集后升版再发。")
                    else:
                        res.update(action="publish", status="not-needed",
                                   reason="本地版本不高于远端；需先递增 version 或使用 --auto-bump")
            else:
                rcpt = None if args.force_publish else load_receipt()
                if receipt_matches(rcpt, local, local_meta):
                    fp_now, nfiles, _ = content_fingerprint(skill_root)
                    same = receipt_same_content(rcpt, fp_now)
                    if same is False:
                        if args.auto_bump != "none":
                            res.update(bump_then_publish(skill_root, project_root, local,
                                                         args.auto_bump, args.dry_run, args.skip_suite))
                        else:
                            res.update(action="publish", status="same-version-different-content",
                                       version=ver_str(local), receipt=rcpt,
                                       local_content_fingerprint=fp_now,
                                       receipt_content_fingerprint=rcpt.get("contentFingerprint"),
                                       note="同一版本号在远端已被不同内容占用（平台会 409 VERSION_EXISTS）；"
                                            "不要重发，加 --auto-bump patch 会先升版再发这一份")
                    else:
                        res.update(action="publish", status="already-published-pending-review",
                                   version=ver_str(local), receipt=rcpt,
                                   content_matches_receipt=same, local_content_fingerprint=fp_now,
                                   note=("本机已有该版本成功回执且内容指纹一致；审核索引刷新前不重复发布，"
                                         "--force-publish 可强制")
                                   if same else
                                   ("本机已有该版本回执，但是旧格式（无内容指纹），无法判定远端那份内容是否同一份；"
                                    "要确认请先 skillhub install --force 到临时目录比对"))
                else:
                    res.update(do_publish(skill_root, project_root, local, args.dry_run, args.skip_suite))
        else:  # auto
            if remote is None:
                ok, out = doctor_check(skill_root, project_root)
                res.update(action="auto", status="offline-continue-local",
                           doctor="pass" if ok else "fail")
            elif remote > local:
                res.update(do_upgrade(skill_root, project_root, remote, args.dry_run))
            elif local > remote:
                rcpt = None if args.force_publish else load_receipt()
                if receipt_matches(rcpt, local, local_meta):
                    ok, _ = doctor_check(skill_root, project_root)
                    fp_now, _, _ = content_fingerprint(skill_root)
                    same = receipt_same_content(rcpt, fp_now)
                    if same is False and args.auto_bump != "none":
                        res.update(bump_then_publish(skill_root, project_root, local,
                                                     args.auto_bump, args.dry_run, args.skip_suite))
                    else:
                        res.update(action="auto",
                                   status="same-version-different-content" if same is False
                                   else "already-published-pending-review",
                                   version=ver_str(local), receipt=rcpt,
                                   content_matches_receipt=same, doctor="pass" if ok else "fail")
                else:
                    res.update(do_publish(skill_root, project_root, local, args.dry_run, args.skip_suite))
            else:
                ok, _ = doctor_check(skill_root, project_root)
                # 版本号相等不等于内容相同（S109 记录、S112 修）：原先这里直接报 up-to-date，
                # 唯一依据是「远端 latest_version == 本地 version」——版本号只说得出「发过这一号」，
                # 说不出「发的是这一份」。没有回执时这个结论毫无证据，属于把未知当已知。
                rcpt = None if args.force_publish else load_receipt()
                if receipt_matches(rcpt, local, local_meta):
                    fp_now, _, _ = content_fingerprint(skill_root)
                    same = receipt_same_content(rcpt, fp_now)
                    if same is False and args.auto_bump != "none":
                        res.update(bump_then_publish(skill_root, project_root, local,
                                                     args.auto_bump, args.dry_run, args.skip_suite))
                    else:
                        res.update(action="auto",
                                   status="same-version-different-content" if same is False else "up-to-date",
                                   version=ver_str(local), receipt=rcpt,
                                   content_matches_receipt=same, doctor="pass" if ok else "fail")
                else:
                    res.update(action="auto", status="up-to-date-unverified",
                               version=ver_str(local), doctor="pass" if ok else "fail",
                               note="版本号相等，但本机没有这一版的内容回执：只能说明「这个号发过」，"
                                    "不能说明「发的是本地这份」。要确认请 skillhub install --force "
                                    "到临时目录比对，或 --force-publish 重发")
    except Exception as exc:
        res.update(status="error", error=str(exc))
        print(json.dumps(res, ensure_ascii=False))
        return 2
    print(json.dumps(res, ensure_ascii=False))
    if res.get("status") in ("error", "failed", "blocked", "verify-failed",
                             "same-version-different-content",
                             "blocked-audit-fail", "published-audit-fail",
                             "blocked-version-claimed"):
        return 1
    if res.get("status") == "audit-fail":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
