# CSIV · 受控软件工程 Skill

把 SDD 规格、TDD 与工程控制论融合为**按风险裁剪、以真实证据驱动、可审计自迭代**的工程闭环。
本仓库是该 Skill 本体的版本管理副本；入口文档见 [SKILL.md](SKILL.md)。

## 它约束什么

- 加载即自检：`sync_publish.py --mode auto` + `doctor.sh`，不自检就不开跑。
- 风险分档：S/M/L/C 四档各自规定最小产物与审批，禁止用低档流程做高档变更。
- 完成声明必须附**真实命令、退出码**；禁止凭推理宣称完成。
- 收尾必须复盘（`事后复盘.py`）并关闭已修问题（`关闭问题.py`），否则门禁恒红、信号失效。
- 发布链自证：`sync_publish.py --mode audit` 离线核对回执（版本单调、versionId 唯一、无空转版本、字节自洽）。

## 本地运行

```bash
bash scripts/doctor.sh <项目根>
python scripts/换行归一.py --check     # 文本必须 LF，否则基线哈希在两个平台对不上
bash scripts/heal.sh verify
python scripts/运行全套测试.py
python scripts/sync_publish.py --mode audit
```

## 持续集成

`.github/workflows/ci.yml` 在 `ubuntu-latest` 与 `windows-latest` 各跑一次完整流程
（换行检查 → 基线自洽 → 全套回归 → 发布链离线审计），证据作为 artifact 上传。

接 CI 的价值不在「多一个绿标」，而在它把本机看不见的平台差异变成了红灯，且都已修好并有用例钉住：

| 缺陷 | 表现 | 现在的约束 |
|---|---|---|
| 基线落后于提交 | CI `verify` 报 drift 3 条，本地 `git status` 却干净 | `.githooks/pre-commit` 提交前拦 |
| 仓库元数据进了基线 | 基线副本里的 `.github` 让指纹 69 文件、zip 68 条目 | `PKG-003`，按路径段任意深度排除 |
| ubuntu 无 PyYAML | `metadata` 解析成字符串，FMT-003 抛 AttributeError | `FMT-005/006` + `_mini_yaml` |
| windows 控制台非 UTF-8 | 中文 print 抛 `'charmap'`，检测还没开始就崩 | 入口 reconfigure + 工作流 `PYTHONUTF8` |
| 换行 CRLF/LF 混用 | 同一内容两套哈希，表现为「没改却全量漂移」 | `LIN-001` + `.gitattributes` 固定 `eol=lf` |

## 说明

- `scripts/测试与证据/结果.json` 是每次回归重写的产物，已在 `.gitignore` 中排除。
- 发布包同样排除 `.git/`、测试证据与仓库元数据（`.github/`、`.githooks/`），保证「包内内容」=「技能内容」。
- 提交前钩子：`git config core.hooksPath .githooks`（本机已配置；每台机器克隆后各执行一次）。

## 安装

```bash
skillhub install controlled-sdd-tdd-cybernetics-engineering --namespace user_c9c99682
```

## 许可证

[MIT](LICENSE)。`LICENSE` 属于技能内容，会随发布包一并分发（`LIC-001` 双查仓库与 zip）。

## 两条轨道

- 源码与历史：本仓库（`git push`）。
- 分发：SkillHub 上的同名技能（`sync_publish.py --mode publish`）。
两者**不自动同步**：每轮改动须先提交推送，再发布，最后用 `--mode audit` 自证回执。
问题与改进建议走本仓库 Issues。
