# CSIV · 受控软件工程 Skill

把 SDD 规格、TDD 与工程控制论融合为**按风险裁剪、以真实证据驱动、可审计自迭代**的工程闭环。
本仓库是该 Skill 本体的版本管理副本；入口文档见 [SKILL.md](SKILL.md)。

## 它约束什么

- 加载即自检：`sync_publish.py --mode auto` + `doctor.sh`，不自检就不开跑。
- 风险分档：S/M/L/C 四档各自规定最小产物与审批，禁止用低档流程做高档变更。
- 完成声明必须附**真实命令、退出码**；禁止凭推理宣称完成。
- 收尾必须复盘（`事后复盘.py`）并关闭已修问题（`关闭问题.py`），否则门禁恒红、信号失效。
- 发布链自证：`sync_publish.py --mode audit` 离线核对回执（版本单调、versionId 唯一、无空转版本、字节自洽）。

## 理论基线：测试系统理论

本 Skill 的「标准—度量—门禁—反馈」骨架不是拍出来的，全部对齐《测试系统理论》（系统论 / 控制论 / 信息论 / 双环反馈），
全文与融合映射见 [references/system-theory.md](references/system-theory.md)，要点如下：

- 三公理：不可观测即不可控（先建度量）· 测试只能证伪（输出置信度）· 无反馈不成系统（缺陷必须回流）。
- 四层结构 L1 规范 → L2 观测 → L3 决策 → L4 进化，缺层即降级，`scripts/成熟度.py` 按证据判定你停在哪一层。
- 状态向量 `S(t)=(p, cΔ, d, e, τ, tfb, f)` 与健康度 `H = 0.15p̂ + 0.25ĉ − 0.15d̂ − 0.25ê − 0.10τ̂ − 0.05t̂ − 0.05f̂`；
  `H ≥ 0.18` 健康、`0.10–0.18` 观察、`< 0.10` 预警，由 `scripts/度量.py` 计算并给出对应控制律动作。
- 七定律：反馈延迟（晚发现成本指数放大）· 分层经济 · 覆盖必要不充分 · 门禁适配（强度超成熟度必被绕过）·
  信噪比（Flaky 淹没信号）· 逃逸守恒（逃逸率测的是召回）· 闭环增值（缺陷不沉淀就等于白修）。
- 成熟度 M1 随机 → M2 规范 → M3 度量 → M4 闭环 → M5 自适应，每格只跨一级；落地按 P0 立标 → P5 自适应。
- 缺失数据一律 `insufficient-data`，**不填 0** —— 把「没测」当「测得差」会让预警线永久变红，然后再没人看。

## 本地运行

```bash
bash scripts/doctor.sh <项目根>
python scripts/换行归一.py --check     # 文本必须 LF，否则基线哈希在两个平台对不上
bash scripts/heal.sh verify
python scripts/运行全套测试.py
python scripts/sync_publish.py --mode audit
```

理论闭环的两条命令（L2 观测 → L3 决策）：

```bash
python scripts/度量.py <项目根> --input 观测.json --write   # 算 H 并留档，缺数据报 insufficient-data
python scripts/度量.py <项目根> --input 观测.json --write --intervention "cΔ 80→75，依据控制律②"  # 记干预才有 M5
python scripts/度量.py <项目根> --input 观测.json --derive-e   # e 从台账的 found_at 推（无标注则报不可测）
python scripts/度量.py <项目根> --input 观测.json --derive-c   # cΔ 从 git diff -U0 ∩ coverage.json/cobertura.xml 推
#   Python：coverage json -o .csiv/coverage.json
#   MoonBit：moon coverage analyze && moon coverage report -f cobertura -o .csiv/coverage.xml
python scripts/度量.py <项目根> --input 观测.json --derive-c --diff-base main..HEAD  # 区间口径
python scripts/度量.py <项目根> --input 观测.json --derive-d   # d = 台账条数 ÷ git 源码千行
python scripts/度量.py <项目根> --input 观测.json --derive-tau # τ 需 closed_at，缺则报不可测
python scripts/成熟度.py <项目根>                            # 定级 M1-M5 并判门禁适配（定律 4）
python scripts/结构体检.py 层级.json                         # 判金字塔形状 / 内环速度 / 断言密度（定律 2）
python scripts/巡检.py <项目根> --risk b2b                   # 外环：四层证据 + S(t) 逐项趋势 + 七定律体检 + 五问 -> .csiv/周报.md（自动读 .csiv/layers.json）
python scripts/采集.py <项目根> --junit ".csiv/runs/run*.xml"  # 定律 5：多份 junit → 用例级 f（真值）；--cmd "命令" --repeat 3 只给下界 fCmd，f 留空
python scripts/采集.py <项目根> --github-tfb --repo owner/name --write  # 定律 1：tfb = 提交→第一次结论性反馈（中位数）；成功率<90% 带 qualityCaveat
python scripts/度量.py <项目根> --input 观测.json --derive-tfb # tfb 从 .csiv/采集-tfb.json 入 S(t)；样本<3 不进 H
python scripts/隔离.py <项目根> --from .csiv/采集-flaky.json  # 定律 5：隔离候选（默认只读）；--apply 写盘、--check 超期退 3、--total 算隔离率
python scripts/变异.py <项目根> --files "src/**/*.py" --cmd "python -m unittest -q"  # 定律 3 充分性：MS = killed/(killed+survived)，基线红拒答
python scripts/度量.py <项目根> --verify-history    # L2 证据完整性：H 按自带证据复算（手改=退3）+ 结构自洽（band 不符/周号重复=退3，倒序=warn）
python scripts/度量门.py <项目根> --repair-state    # state.json 损坏时从 .bak 恢复（无备份则拒跑，不猜档位）
python scripts/度量门.py <项目根> --review tp|fp --note "为什么"  # 给最近一次拦截做人工复核（喂命中率；同一条不许复核两次）
python scripts/度量门.py <项目根> --effect          # 门禁有效性：命中率 ≥50% 且误报 ≤20% 才判可升档；样本<5 只报计数
python scripts/调参.py <项目根> --risk b2b         # 控制律③：连续两周上升才放宽、跌破预警立即收紧、14 天冷却（按档算）；--apply 落盘并让度量.py 生效
python scripts/调参.py <项目根> --review --rollback # 两周后复核：放宽无效回滚、收紧无效升级（回滚被拒）；日志↔生效值不符判 not-in-effect
python scripts/调参.py <项目根> --rebuild          # not-in-effect 的修法：按日志重建本档生效值，保留原时间线（不偷续冷却期）；同一条被重建第二次 -> state-churn 退 3（有别的写入者在改文件）
python scripts/调参.py <项目根> --slots --json     # 多档全貌：逐档「调过几次 / 最近日期 / 是否生效」，周报「阈值覆盖」行同源
python scripts/调参.py <项目根> --review --json    # 复核结论留史：上次坏、这次好且无任何 rollback/rebuild/apply -> unexplainable-recovery（退 3）+ verdictJump（结论史 .csiv/threshold-review.jsonl）；verdictJump 附两份取证（thresholds.json / metrics.json 的提交与 mtime），观测史被截短（周数变少或最后一期回退）另报 observationRewind
python scripts/巡检.py <项目根> --print      # 周报自动复核阈值调整：无效进偏差，未到期/证据不足只进脚注；顺带把「记录≠生效」的观测记进 .csiv/threshold-drift.jsonl、把本轮复核结论记进 .csiv/threshold-review.jsonl（--no-drift-record 纯读，两个台账都不写）
python scripts/混沌.py                       # 定律 6 主动抽样：临时副本里注入坏状态，判「不静默/不假绿/可恢复」；--only CHA-003 单跑
python scripts/失效诊断.py <项目根> --layers 层级.json        # 六类失效模式：命中 / 未命中 / 不可测
python scripts/接线.py <项目根> --risk b2b                   # dry-run 看计划；--apply 落 L1/L2/L3 + .csiv/layers.json 骨架（空槽位为 null）
python scripts/补字段.py <项目根>                             # 历史台账缺 found_at/closed_at/found_phase？列出缺口；--template 出待填表，--apply 回填
python scripts/补字段.py <项目根> --mark-legacy --write         # 没人记得时间的旧条目：只打 legacy-unknown 来源标记，不造假时间
python scripts/关闭问题.py <项目根> --auto [--apply]            # 批量关「处置已含沉淀」的那批；默认干跑，写前备份 .jsonl.bak
python scripts/理论覆盖.py                                   # 理论项 → 实现 → 用例 覆盖审计（发布审计 AUD-7 会跑同一件事）
bash scripts/gate.sh M <项目根>                              # 有 gate_mode 时自动过 度量门.py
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
