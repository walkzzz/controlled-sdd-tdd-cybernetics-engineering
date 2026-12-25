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
bash scripts/heal.sh verify
python scripts/运行全套测试.py
python scripts/sync_publish.py --mode audit
```

## 说明

- `scripts/测试与证据/结果.json` 是每次回归重写的产物，已在 `.gitignore` 中排除。
- 发布包同样排除 `.git/`、测试证据与仓库元数据，保证「包内内容」= 「技能内容」。

## 安装

```bash
skillhub install controlled-sdd-tdd-cybernetics-engineering --namespace user_c9c99682
```

## 两条轨道

- 源码与历史：本仓库（`git push`）。
- 分发：SkillHub 上的同名技能（`sync_publish.py --mode publish`）。
两者**不自动同步**：每轮改动须先提交推送，再发布，最后用 `--mode audit` 自证回执。
问题与改进建议走本仓库 Issues。
