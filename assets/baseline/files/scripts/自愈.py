#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CSIV 自愈引擎：以 assets/baseline 为基线，检测并恢复被删除或损坏的脚本 / 模板 / 文档。

用法:
  自愈.py verify [--json]                  # 0=一致 1=有缺失或损坏 3=仅内容漂移 2=基线不可用
  自愈.py restore <路径|简称> [目标] [--force]
  自愈.py restore-broken                   # 恢复全部「缺失 / 损坏」项（不动仅漂移项）
  自愈.py snapshot [--force]               # 用当前文件重建基线（先做语法校验）
  自愈.py list                             # 列出基线覆盖的文件

三条不可破坏的约束:
  1. 只自动恢复「缺失」与「损坏」，不覆盖「语法正常但内容不同」的文件——那可能是本地定制。
  2. 恢复前校验基线副本自身的 sha256，恢复后再校验目标；任一步不一致即报错，绝不静默成功。
  3. 写入走临时文件 + os.replace，避免留下半截文件把状态从「缺失」变成「损坏」。

跨平台注意: Git Bash 的 `bash -n` 不认 `C:\\a b` 形式路径（反斜杠 + 空格），
检测 .sh 语法前必须先转成 `/c/a b`，否则会把所有 shell 脚本误判为损坏。
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 从基线副本启动时（heal.sh 传 --skill-root），恢复目标必须指向实时安装目录，
# 否则会作用在 assets/baseline 内部，把「自愈」变成自我复制。
for _i, _a in enumerate(sys.argv):
    if _a == "--skill-root" and _i + 1 < len(sys.argv):
        ROOT = Path(sys.argv[_i + 1]).resolve()
        sys.argv.pop(_i); sys.argv.pop(_i)
        break
BASE = ROOT / "assets" / "baseline"
STORE = BASE / "files"
MANIFEST = BASE / "MANIFEST.json"

TRACK_SUFFIX = {".sh", ".py", ".json", ".yml", ".yaml", ".md"}
SKIP_DIRS = {"assets/baseline", "scripts/测试与证据",
             # 仓库元数据不是技能内容：纳入基线后会随基线副本被打进发布包，
             # 且每次 CI/钩子改动都制造一次「伪漂移」（2026-12-25 实测：基线 34 文件里
             # 混进 .github/workflows/ci.yml，打包 69 vs 68 条、指纹对不上）。
             ".git", ".github", ".githooks", ".csiv", "skills_publish", "__pycache__"}
BASH = shutil.which("bash")


def sh_path(path: Path) -> str:
    """Windows 绝对路径 -> Git Bash 可识别的 /c/... 形式；其余平台原样。"""
    s = str(path)
    if os.name == "nt":
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
        if m:
            return "/" + m.group(1).lower() + "/" + m.group(2).replace("\\", "/")
    return s.replace("\\", "/")


def sha(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def tracked_files() -> list[str]:
    out = []
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in TRACK_SUFFIX:
            continue
        rel = p.relative_to(ROOT).as_posix()
        if any(rel == d or rel.startswith(d + "/") for d in SKIP_DIRS):
            continue
        # _meta.json 由平台回执改写（publishedAt/version 在发布过程中变化），
        # 基线若把它纳入跟踪，打出来的包里「基线副本」必然落后于同包的 _meta.json：
        # 任何一次全新安装的副本一落地就自带 1 条漂移（2026-12-24 实测 31 一致 / 1 漂移），
        # 用户第一次 doctor 就看到 drift，随后 restore 又会把 publishedAt 覆盖回旧值。
        # 结论：平台可变元数据不进基线。
        if rel == "_meta.json":
            continue
        out.append(rel)
    return out


def load_manifest():
    if not MANIFEST.exists():
        return None
    try:
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data.get("files"), dict) else None


def health(path: Path) -> str:
    """missing / broken / ok —— broken 指语法或结构已不可用，与内容是否被改无关。"""
    if not path.exists():
        return "missing"
    if path.stat().st_size == 0:
        return "broken"
    suffix = path.suffix.lower()
    try:
        if suffix == ".sh":
            if not BASH:
                return "ok"  # 无 bash 时不臆断损坏，交由 doctor 的「bash 可用」检查兜底
            if subprocess.run([BASH, "-n", sh_path(path)], capture_output=True).returncode != 0:
                return "broken"
        elif suffix == ".py":
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        elif suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
        elif suffix in (".yml", ".yaml", ".md"):
            if not path.read_text(encoding="utf-8").strip():
                return "broken"
    except Exception:
        return "broken"
    return "ok"


def resolve_rel(arg: str, files: dict) -> str | None:
    arg = arg.replace("\\", "/").lstrip("./")
    if arg in files:
        return arg
    hits = [rel for rel in files if Path(rel).name == arg]
    return hits[0] if len(hits) == 1 else None


def restore_one(arg: str, dest: str | None = None, force: bool = False):
    """返回 (ok, msg, code)；code 2=用法/基线问题，3=恢复失败（含拒绝覆盖漂移）。"""
    man = load_manifest()
    if not man:
        return False, "基线缺失（assets/baseline/MANIFEST.json 不存在）：先运行 bash scripts/heal.sh snapshot", 2
    rel = resolve_rel(arg, man["files"])
    if not rel:
        return False, f"基线里没有 {arg}：无法自愈，请重装 Skill", 2
    src = STORE / rel
    if not src.exists():
        return False, f"基线副本缺失 {rel}：请重装 Skill", 2
    want = man["files"][rel]
    if sha(src) != want:
        return False, f"基线副本自身校验失败（{rel}）：拒绝用被污染的源恢复", 2
    dst = Path(dest) if dest else ROOT / rel
    if dst.exists() and not force:
        if health(dst) == "ok" and sha(dst) != want:
            return False, f"{rel} 语法正常但内容与基线不同（疑似本地定制）：确属损坏请加 --force", 3
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".heal.tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except OSError as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False, f"无法覆盖 {dst}（{e}）：文件可能正被占用", 3
    if sha(dst) != want:
        return False, f"恢复后校验不一致 {rel}", 3
    return True, f"已恢复 {rel} -> {dst}", 0


def cmd_verify(as_json: bool) -> int:
    man = load_manifest()
    if not man:
        if as_json:
            print(json.dumps({"error": "no-baseline"}, ensure_ascii=False))
        print("自愈: 基线不可用，运行 bash scripts/heal.sh snapshot 生成", file=sys.stderr)
        return 2
    res = {"missing": [], "broken": [], "drift": [], "untracked": [], "ok": 0}
    for rel, want in man["files"].items():
        p = ROOT / rel
        state = health(p)
        if state == "missing":
            res["missing"].append(rel)
        elif state == "broken":
            res["broken"].append(rel)
        elif sha(p) != want:
            res["drift"].append(rel)
        else:
            res["ok"] += 1
    res["untracked"] = [r for r in tracked_files() if r not in man["files"]]
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"基线 {man.get('generated', '-')}：一致 {res['ok']} / 缺失 {len(res['missing'])} / "
              f"损坏 {len(res['broken'])} / 漂移 {len(res['drift'])} / 未纳入 {len(res['untracked'])}")
        for k in ("missing", "broken", "drift", "untracked"):
            for rel in res[k]:
                print(f"  [{k}] {rel}")
    if res["missing"] or res["broken"]:
        return 1
    return 3 if res["drift"] else 0


def cmd_restore_broken() -> int:
    man = load_manifest()
    if not man:
        print("自愈: 基线不可用，无法恢复", file=sys.stderr)
        return 2
    targets = [rel for rel in man["files"] if health(ROOT / rel) in ("missing", "broken")]
    if not targets:
        print("自愈: 无缺失或损坏项，无需恢复")
        return 0
    failed = 0
    for rel in targets:
        ok, msg, code = restore_one(rel, force=True)
        print(("heal: " if ok else "heal FAIL: ") + msg)
        failed += 0 if ok else 1
    return 0 if failed == 0 else 3


def cmd_snapshot(force: bool) -> int:
    files = tracked_files()
    broken = [rel for rel in files if health(ROOT / rel) != "ok"]
    if broken and not force:
        print("自愈: 当前有损坏文件，拒绝建基线（会把坏文件存成参考）：" + ", ".join(broken), file=sys.stderr)
        print("      先用 heal.sh restore <文件> 修好，或加 --force 明确承担风险", file=sys.stderr)
        return 2
    # 防「静默缩基线」：旧基线里有、磁盘上已消失的条目，snapshot 绝不能悄悄丢掉。
    # 一旦丢掉，该文件永久不可自愈（v1.3.0 实测缺陷：删掉 gate.sh 后 snapshot 把基线 29 静默缩成 28）。
    prev = load_manifest() or {}
    dropped = sorted(set(prev.get("files", {})) - set(files))
    if dropped and not force:
        print("自愈: 拒绝建基线——下列文件在旧基线中存在、当前磁盘已消失，"
              "重建会使它们永久不可自愈：", file=sys.stderr)
        print("      " + ", ".join(dropped), file=sys.stderr)
        if prev.get("generated"):
            print(f"      旧基线：生成于 {prev['generated']}，条目 {len(prev['files'])} 个", file=sys.stderr)
        print("      先 `bash scripts/heal.sh restore <文件>` 找回；确属有意删除再加 --force", file=sys.stderr)
        return 1
    # 幂等：内容与基线逐字节相同且副本完好时，不要重写 MANIFEST。
    # 原先每次 snapshot 都刷新 generated，导致「发布链自己跑一次 snapshot」就把
    # assets/baseline/MANIFEST.json 改成脏文件（实测：发布 1.4.22 后 git 立刻多出一处
    # 仅 generated 变化的 diff），每次发布都要额外交付一次无意义提交。
    new = {rel: sha(ROOT / rel) for rel in files}
    store_ok = STORE.exists() and all(
        (STORE / rel).exists() and sha(STORE / rel) == new[rel] for rel in files)
    if prev.get("files") == new and store_ok:
        print(f"自愈: 基线内容未变（{len(new)} 个文件），保持不变"
              f"（generated 仍为 {prev.get('generated', '-')}）")
        return 0
    if STORE.exists():
        shutil.rmtree(STORE)
    STORE.mkdir(parents=True)
    manifest = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "skill": ROOT.name, "files": {}}
    for rel in files:
        dst = STORE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)
        manifest["files"][rel] = new[rel]
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n" 不是洁癖：Windows 上 text 模式会把 \n 写成 CRLF，
    # 于是 MANIFEST.json 在 Windows 是 CRLF、在 Linux/CI 是 LF，
    # `换行归一.py --check` 在 CI 里必然报它，且 diff 噪声掩盖真实改动。
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8", newline="\n")
    print(f"自愈: 基线已重建，覆盖 {len(manifest['files'])} 个文件 -> {MANIFEST}")
    return 0


def cmd_integrity(as_json: bool) -> int:
    """输出基线指纹，供与发布说明中的期望值比对。

    诚实边界：基线与 MANIFEST 都在 Skill 目录内，能改写整个目录的攻击者也能同步改掉哈希，
    所以 sha256 校验只防「未同步的篡改/意外损坏」，不是防投毒。本命令提供一个可对外固定的
    锚点：把 manifest_sha256 抄进发布记录，事后比对即可发现基线被整体重写过。
    """
    man = load_manifest()
    if not man:
        print(json.dumps({"error": "no-baseline"}) if as_json
              else "自愈: 基线不可用（MANIFEST.json 缺失或不可解析）", file=sys.stderr)
        return 2
    blob = json.dumps({k: man[k] for k in sorted(man) if k != "generated"},
                      ensure_ascii=False, sort_keys=True).encode("utf-8")
    fp = hashlib.sha256(blob).hexdigest()
    mismatched = []
    for rel, want in man["files"].items():
        p = STORE / rel
        if not p.exists() or sha(p) != want:
            mismatched.append(rel)
    if as_json:
        print(json.dumps({"manifest_sha256": fp, "generated": man.get("generated"),
                          "files": len(man["files"]), "copy_mismatch": mismatched}, ensure_ascii=False))
    else:
        print(f"基线指纹 manifest_sha256={fp}")
        print(f"  生成于 {man.get('generated','-')}，条目 {len(man['files'])} 个，"
              f"副本校验不符 {len(mismatched)} 个")
        for rel in mismatched[:20]:
            print(f"  [copy-mismatch] {rel}")
    return 1 if mismatched else 0


def main() -> int:
    argv = list(sys.argv[1:])
    flags = {a for a in argv if a.startswith("--")}
    args = [a for a in argv if not a.startswith("--")]
    cmd = args[0] if args else "verify"
    if cmd == "verify":
        return cmd_verify("--json" in flags)
    if cmd in ("restore", "restore-one"):
        if len(args) < 2:
            print("用法: 自愈.py restore <路径|简称> [目标] [--force]", file=sys.stderr)
            return 2
        ok, msg, code = restore_one(args[1], args[2] if len(args) > 2 else None, "--force" in flags)
        print(("heal: " if ok else "heal FAIL: ") + msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else code
    if cmd == "restore-broken":
        return cmd_restore_broken()
    if cmd == "snapshot":
        return cmd_snapshot("--force" in flags)
    if cmd == "integrity":
        return cmd_integrity("--json" in flags)
    if cmd == "list":
        man = load_manifest()
        if not man:
            print("自愈: 基线不可用", file=sys.stderr)
            return 2
        for rel in sorted(man["files"]):
            print(rel)
        return 0
    print(f"自愈: 未知子命令 {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
