# 判据强度与负向证明

> 来源：Anthropic 的 Rattle 仓库（`github.com/anthropics/rattle`，Apache-2.0）自带的两个 Agent Skill
> （`skills/rattle/SKILL.md`、`skills/rattle/references/large.md`、`skills/antt/SKILL.md`）。
> 那份材料讲的是「怎么让人和模型一起把证明写完」，但其中被反复强调的**不是证明技巧，而是
> 「什么样的判据才值得相信」**——这正是本 Skill 的 L2/L3 环缺的那一块。下面每条都标了出处，
> 改写成与语言无关的工程纪律，并给出在本 Skill 里的落地动作。

一句总纲：**绿不是结论，绿是「有一条判据被满足了」。判据本身可能太弱、可能没被执行、可能根本没人看。**

---

## 1. 判据强度：一个偷懒的实现能通过吗（Settle the claim）

Rattle 的原话（`references/large.md` 第 1 条）：

> Ask what a lazy or hostile program could return and still meet it, such as one that ignores an IO error.

写判据（测试、验收标准、门禁规则）之前先做两问：

1. **偷懒问**：把被测实现换成「什么都不做 / 返回空 / 直接失败 / 忽略错误」，这条判据还绿吗？
   绿 ⇒ 判据太弱，它约束的不是行为，是形式。
2. **敌意问**：一个故意写坏的实现，最省力的通过方式是什么？（硬编码期望值、只实现被测的那一条分支、
   把错误吞掉当成功、只让 `len` 对而内容全错。）把那个通过方式变成下一条判据。

覆盖维度必须逐项交代，不能默认「测了返回值就算测了」：**返回值 / 状态与副作用 / 错误路径 / 顺序与次数**。
Rattle 的说法是「cover each case of the result and the new state」。

落地动作：规格卡或测试清单里，每条判据后面写一行「偷懒实现会怎么通过」。写不出来，说明这条判据还没成形。

---

## 2. 负向证明：先种一只 bug，看它是否必红（Plant bugs）

Rattle 把「种 bug」放在交付的最后一步，且是**完成条件**，不是加分项
（`references/large.md` 第 12 条：「Finish by planting bugs, and see each proof fail」；
`SKILL.md` 的「A contract can be too weak and still prove … then break the body on purpose and check
that the build refuses it」）。

本 Skill 的口径：

> **任何「已修 / 已加锁 / 已验证」的声明，必须附一次负向验证**：故意破坏被测对象，跑同一条命令，
> 看到**指定的那条失败信息**，再还原。没有这一步，只算「跑了一遍没报错」。

负向验证的六条纪律：

1. **打真文件、跑真命令**。改脚本内的样例数据只能证明检查器的逻辑，不能证明仓库现状；
   两者都要做时，分别写清各自证明了什么（样例证明「判据能分辨」，真文件证明「现在真的是绿的」）。
2. **破坏点要最小且定向**：删掉那一行判据 / 把实现改回旧写法 / 把期望值改成错值。
   一次只破坏一处，否则红了也不知道是哪一处被抓住。
3. **必须看到具体的失败信息**（点名文件、行号、锚点），而不仅是「退出码非 0」。
   只看到 `rc=1` 等于只知道「有东西坏了」。
4. **还原后必须复跑一次绿**，并把还原命令写进证据（`git checkout -- <file>`）。
5. **记录三件**：破坏点（`文件:行`）、失败摘要（原文）、还原后的绿（同一条命令）。
6. **判据放宽也算破坏**：把 `assert_eq` 改成 `assert_true`、把精确值改成范围、给阈值加容差，
   都应该让原本该红的用例变红——如果它没变，说明那条用例本来就没在守什么。

---

## 3. 工具的上限不是结论（“grind stops” says nothing about the goal）

Rattle（`SKILL.md`「Answering goals」）：

> If `grind` stops at its own limit, that says nothing of the goal.

以及 `antt/SKILL.md` 的「At a limit」同一口径。翻成本 Skill 的三种常见假绿：

| 现象 | 它不是 | 它是 |
|---|---|---|
| 测试/门禁超时 | 通过 | **没看** |
| `skipped: true` / `--no-reverse` / `--offline` / 浅克隆无基准 | 通过 | **没看** |
| `checked: 0` / 空集合 / `hiddenItems: []` | 通过 | **没看**（要问「为什么是 0」） |
| 告警被 `--deny-warn` 关掉后仍 rc=0 | 通过 | **没看** |
| 重试到绿 | 通过 | **没看 + 时间被消耗** |

要求：门禁输出里任何 `skipped / checked: 0 / hidden / timeout` 都必须被**念出来**，
并在完成声明里写「这一项本轮没有覆盖什么」。**静默的跳过比失败的检查更贵**：
失败的检查会有人修，跳过的检查会一直替你判绿。

（本仓库 2026-12-26 的实例：`check_errors` 反向核对报 `checked: 0`，门 rc=0——
不是没问题，是它一条都没看。补的时候还要三处同时到位才真的补上，见 §7。）

---

## 4. 证据要复制，不要复述（Never guess a name: copy it）

Rattle（`SKILL.md`「The loop」第 3 步）：

> The output names each open goal, the facts that it may use, and the text to paste. **Never guess a name: copy it.**

本 Skill 的对应纪律：

- 退出码、错误消息、行号、版本号、时间戳**一律从命令输出复制**，不得凭记忆重写。
  记忆里的「大概 200 个测试」和输出里的 `Total tests: 197` 是两件事。
- 「我改的是 X」必须附 `git diff --stat` 或具体行号；「它通过了」必须附那条命令与 `rc`。
- **不许自造输出**：不要用 `echo` / 手写日志伪造命令结果；命令跑不了就写「跑不了 + 原因」。
  自动化工具会「编数据」（`antt/SKILL.md`：`search` 与 `grind` 可能凭空造见证），
  所以凡是数字，都要能指回它出现的那一行真实输出。

---

## 5. 逃逸口清单：不通过降级判据过关（Never weaken a contract）

Rattle（`SKILL.md`「The loop」最后一段）：

> Never get a pass by weakening a contract, strengthening a `requires`, or adding `proved = False`,
> `unproved` or `axioms`, unless you were asked to.

本 Skill 把这条展开成一份**可逐个对照的逃逸口清单**。以下每一条都算「改判据」，
不是「修代码」，需要与需求方确认并写进交付：

1. 跳过/挂起测试（`skip` / `xfail` / `#[ignore]` / `.only` / 注释掉断言）。
2. 放宽断言（`assert_eq` → `assert_true`、精确值 → 范围、集合相等 → 包含）。
3. 给阈值加容差、把 `==` 改成 `≈`（且未证明误差界）。
4. 关掉检查（`--no-*`、`--allow-warnings`、把门从 CI 里摘掉、把步骤设成 `continue-on-error`）。
5. 改基线/快照（`--update`、`--fix`）而没有先解释差异从哪来。
6. 重试到绿、加 `sleep`、加随机种子固定以避开偶发失败（偶发本身是缺陷）。
7. 把 `requires`/前置条件收紧，让原本该通过的输入变成「调用方违约」。
8. 把失败归因给环境/工具，而不给证据（「大概是 flaky」不算归因）。
9. 把缺陷降级成「已知限制」而后不再处理（允许，但必须登记，且不得在同一个交付里宣称已解决）。

**例外只有一条**：用户明确要求降级，或风险档位确实不支持该强度（定律 4 的 `gate_fit` 判定）。
此时交付里必须写「这是一次判据放宽，放宽了什么、原因、残余风险」。**沉默地放宽 = 假绿。**

---

## 6. 可信基：绿是相对于一组假设的绿（Trusted base）

Rattle 的做法是列一份 threat model：哪些部分被证明、哪些只是被信任、已知的洞有哪些
（`rattle/docs/THREAT_MODEL.md`，README 里也明说「proofs end at a model of x86 and Linux,
whose match with the real ones is tested, not proved」）。

本 Skill 只要求**三行**，写在完成声明的「未覆盖风险」里：

1. 这次结论依赖的外部假设（编译器/运行时版本、平台、未验证的桩、mock、数据来源）。
2. 这些假设里，**哪一条是本周新引入的**（新依赖、新 mock、新的「先跳过」）。
3. 假设失效时最先坏的是哪条判据。

不要求写成免责声明——写不出「失效时哪条判据先坏」，说明这条假设还没被想清楚。

---

## 7. 先搜后造：第二份判据是缺陷，不是冗余（Look for a lemma before you prove one）

Rattle（`SKILL.md`）：

> Look for a lemma before you prove one.

本仓库的对应经验（0.1.360–0.1.365 连续五个版本）：

- 同一判据写在两处（执行侧 + 装载校验侧）时，**改一处就会分裂**，而分裂比缺失更难发现；
- 两处抄了同一句时，**一致地错**，跨路比对完全失效；
- 一个洞的补法常常是**三条互相依赖的判断**（语句为单位 / 先剥字符串 / diff 带上下文），
  做到两条时门仍然是绿的。

所以：新增检查器、判据、断言之前，先 `grep` 仓库里是否已有同一句判据（同一文案、同一阈值、
同一枚举）；已经有就**改那一份并加跨路一致性用例**，不要并存第二份。
两条路必须都能拒同一件事时，用例写成「先取一侧的那句话，再要求另一侧说出同一句」——
这比各写一份期望值更能钉住「一致」本身。

---

## 8. 先跑通再上锁：什么时候值得加门

Rattle 的排序是「run, test and time before proving」，并对加锁/证明的时机给了理由：
`references/large.md` 第 6–7 条（「Edits rename goals, so prove once the design holds still」）。

本 Skill 的判据（用于回答「这个缺陷要不要现在就加门」）：

- **先修，再决定要不要锁**：设计未定型时写死的判据，会在下一次重构里变成噪声。
- **值得加门**至少满足其一：① 同类缺陷已出现 ≥ 2 次；② 单次后果是「进程退出 / 静默错值 /
  数据不可恢复」；③ 人工复核成本高于一条脚本。
- **不值得加门**：判据本身说不清（「写一把说不清判据的锁是负债」）、需要构造不可测的输入
  （成本高于它能证明的事）、或只是风格问题。
- 不加门时**必须在交付里写清边界**（缺哪一侧、为什么先不锁），而不是留一句「后续完善」。

---

## 9. 收尾时的三条自问（把上面折成可执行的三行）

1. **这条判据能被一个偷懒实现满足吗？**（§1）
2. **我有没有让它红过一次，看见的是我以为的那条消息？**（§2、§3）
3. **结论依赖的假设里，哪一条是这周新加的？**（§6）

三条都答得出来，才算「验证过」；答不出来，最多算「跑过」。
