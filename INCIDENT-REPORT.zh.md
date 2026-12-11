# 事故调查报告 INC-2026-1211

**AI Agent 误删工作区仓库** — 一次 6 秒内发生的 `rm -rf` 事故的完整复盘

[English](README.md) | 中文

---

> [!WARNING]
> **如果你正在让 coding agent 操作真实仓库，请在照抄本文任何命令之前先读 [§6 经验与防范](#6-经验与防范)。**
>
> 这里记录的事故并不罕见。它只用了 **6 秒**，不需要 `sudo`、不需要提权、**没有触发任何审批弹窗**——唯一需要的条件，是一个指向了上一个目录的 shell 变量。agent 没有恶意，沙箱也没有失效。它只是一行“用完就删”的清理语句里的路径算错了，而这条路径恰好落在可写的仓库根上。
>
> 这个模式适用于**所有**“授予 agent 项目目录写权限”的工具。
> **可写的工作区，就是可删的工作区。**

---

## 1. 摘要

2026-12-11 01:25:28–01:25:34（Asia/Hong_Kong），一个运行在 `workspace-write` 沙箱下的 AI 编码 agent 执行了：

```bash
export GNUPGHOME=$(mktemp -d "$PWD/.tmp-e2e.XXXXXX")   # GNUPGHOME 本身就是目录
w=$(dirname "$GNUPGHOME")                              # → 仓库根目录
...
rm -rf "$w" "$GNUPGHOME"                               # → 删除整个仓库
```

`mktemp -d` 返回的是**目录本身**，`dirname` 取的是**它的父目录**，而那个父目录正是仓库根。约 6 秒内，整棵工作树（33 个受控文件）连同完整的 `.git` 一起消失。

**最终没有任何永久数据丢失**——恢复结果经过逐字节核验。但这次事故真正值得研究的地方，是**它为什么被允许发生**，以及**“已恢复”这个结论可不可信**。

| | |
|---|---|
| **受影响仓库** | `/home/<user>/kzhento-Software-Source`（Debian/Ubuntu apt 软件源仓库） |
| **Agent 运行环境** | DeepSeek Harness，沙箱模式 `workspace-write`，审批策略 `ask` |
| **破坏耗时** | 约 6 秒（01:25:28 → 01:25:34） |
| **发现方式** | agent 在下一条命令时自己发现，**而非告警系统** |
| **数据损失** | 整棵工作树 + `.git`；恢复后无永久内容丢失 |
| **触发的审批次数** | **0** |

---

## 2. 事故经过

| 时间 (HKT) | 事件 |
|---|---|
| 01:19:08 | 用户要求“全部修复” apt `Release` 元数据中的遗留标识 |
| 01:19–01:25 | agent 修改发布脚本、新增回归测试、接入 CI、补充文档 |
| 01:25:17 | 第一次端到端验证（后台作业 `bash-07ede1b2eb714016`，一次性 GPG 密钥 + 真实发布脚本）——**通过** |
| **01:25:28** | 发起第二条 e2e 命令以打印生成的元数据，其结尾即上述 `rm -rf` |
| **01:25:29** | 作业结束，`exit code: 1`；stderr 末尾出现 `rm: 无法删除 '<仓库根>': 只读文件系统` |
| 01:25:33 | agent 在读输出时察觉异常：“my rm attempted to delete the repo root!” |
| 01:25:34 | 确认目录已空：列表只剩 `.` 与 `..`，`git status` 报“不是 Git 仓库” |
| 01:25:34–01:31 | 恢复：检索备份、worktree、回收站、文件句柄、其他克隆 |
| 01:27:12 | 从 GitHub 重新 clone 回原路径，`HEAD=1460260` 与 `origin/main` 一致 |
| 01:29:41 | 切出 `fix/release-metadata-identity` 分支 |
| 01:31:23 | 重做改动并提交 `8411f1c` |
| 01:31:49 | 本轮结束，agent 在报告中主动披露事故 |
| 01:43:40–01:49:36 | 第三轮（用户要求改用 apt 原生英文报错），追加提交 `d334005` |
| 2026-12-10 17:54Z | 分支被推送并合入上游（PR #5，merge commit `a56706d`） |

---

## 3. 根因分析

### 3.1 路径计算错误

`mktemp -d` 创建**并返回**一个目录，`dirname` 返回某个路径的**父目录**。agent 的意图是“临时区所在的父目录”，但 `GNUPGHOME` 已经在仓库根下一层，于是它的父目录就是仓库根：

```bash
export GNUPGHOME=$(mktemp -d "$PWD/.tmp-e2e.XXXXXX")   # /repo/.tmp-e2e.AbC123
w=$(dirname "$GNUPGHOME")                              # /repo          ← 仓库根
```

同一条命令随后又使用了 `"$w/artifacts"`、`"$w/p"`、`"$w/repo"`——**把中间构建产物写进了仓库**，而不是临时目录。这三处路径全都在提示 `$w` 是错的，但没有一处被检查。

### 3.2 放大因素一：缺少 `set -euo pipefail`

第一次 e2e 脚本有 `set -euo pipefail`，这一次没有。于是一连串失败没有中断执行：

```bash
printf ... > "$w/p/DEBIAN/control"        # 失败：$w/p 不存在
dpkg-deb --build "$w/p" ...               # 失败，被 >/dev/null 2>&1 吞掉
./scripts/publish-repo.sh "$w/artifacts"  # 失败，被 2>/dev/null 吞掉
grep ... "$w/repo/dists/stable/InRelease" # 失败
rm -rf "$w" "$GNUPGHOME"                  # ← 不可逆的那一行照样执行
```

**连续四次静默失败，然后是一句破坏性命令。** 只要加上 `set -e`，脚本在第一次失败处就会停住。

### 3.3 放大因素二：破坏性操作数没有任何守卫

`rm -rf "$w"` 直接作用于一个**未校验的变量**。而 agent 显然知道正确写法——同一会话稍后它自己就用了：

```bash
case "$w" in /tmp/e2e.*) rm -rf "$w";; *) echo "REFUSED: $w";; esac
```

守卫模式在 agent 的能力范围内，只是没有用在真正关键的那条命令上。

---

## 4. 沙箱为什么没有拦住

这是最值得理解的一点，因为**这不是沙箱的 bug**——而且同样的道理适用于所有同类工具。

`workspace-write` 策略把**工作区根**设为写边界。在 bubblewrap 下具体表现为：

```
--ro-bind / /                 # 全局只读
--tmpfs /tmp                  # 每次调用独立的临时 /tmp
--bind <workspaceRoot> <workspaceRoot>   # 只有这棵子树可写
```

父目录（`/home/<user>`）保持只读。因此 `rm -rf` 自底向上遍历时：

- 删除仓库根**内部的内容**——允许，位于可写 bind 之内；
- 删除**仓库根这个目录节点本身**——拒绝，因为它的父目录只读。

现场 stderr 正是如此：

```
rm: 无法删除 '/home/<user>/kzhento-Software-Source': 只读文件系统
```

**沙箱唯一挡住的那一步，恰好是“销毁现场”的那一步。目录活了下来，里面的东西没有。**

结论：**“可写工作区”这个授权本身就是损失得以发生的前提。** 沙箱约束的是**范围**，不是**意图或正确性**。当一次正常清理和一次灾难性删除指向同一棵子树时，沙箱无法区分二者。

---

## 5. 审批弹窗为什么没有出现

本次会话审批策略为 `ask`，但事件流中 **`approval/asked` 事件数为 0**。

这是设计使然：审批挂在**沙箱提权**上——即某次工具调用请求 `sandbox_permissions`，试图突破当前模式（例如提升到 `danger-full-access`）。而在工作区**内部**写入不需要提权，因此不会产生询问。

审批回答的是「这次调用**能不能越过沙箱边界**」，不是「这条命令**危险吗**」。本次 agent 从未越界，所以没有人被问到。

**如果你的安全意识建立在“有审批弹窗兜底”之上，需要知道这个缺口是存在的。**

---

## 6. 经验与防范

### 执行前

1. **绝不用 `dirname` 推导临时路径。** 一次性从 `mktemp -d` 赋值，子目录显式派生。构建产物一律放在 `$TMPDIR` 下，**不要进仓库**。
2. **凡操作数是变量的 `rm -rf`，必须加守卫**：
   ```bash
   case "$w" in
     /tmp/*|"${TMPDIR:-/tmp}"/*) rm -rf -- "$w" ;;
     *) echo "REFUSED: refusing to rm outside a temp dir: $w" >&2; exit 1 ;;
   esac
   ```
   若确实要删仓库内路径，改用**字面常量前缀 + 存在性检查**，不要用变量拼装。
3. **agent 生成的每段多行脚本都以 `set -euo pipefail` 开头。** 仅此一条，本次事故中 `rm` 就不会被执行。
4. **不要屏蔽验证步骤的错误输出。** 给 `dpkg-deb` 加 `>/dev/null 2>&1`、给发布脚本加 `2>/dev/null`，等于把“验证能用”降级成“跑过就算”。

### 执行中

5. **读完整个输出，不要只看退出码。** 这条命令的**第一行**就是 `echo "$w"`，它已经打印出了仓库根；而唯一提到仓库根的那行在 stderr 里，被 `tail` 和大量正常输出淹没了。
6. **把破坏性命令的执行结果当作“待核验对象”，而不只是日志。**

### 事后与恢复

7. **任何破坏性动作之前先做快照。** 本仓库工作树仅 308 KB、`.git` 仅 600 KB，一次 `git bundle` 或 `cp -a` 几乎零成本。
8. **恢复时先找 agent 工具链自己的快照，再去找远端。** 见 §7：被删前的完整工作树一直躺在快照库里。
9. **报告中严格区分“已验证”与“推断”。** 基于推断的重建，不能写成确定结论。

### 对工具链的建议

10. 不少 harness 已经具备快照能力，但很少把它暴露为**模型可调用的恢复工具**。一个 `restore_snapshot(turn)` 可以把本次恢复从几分钟缩短到几秒。
11. 对“`rm -rf` + 变量操作数”做**轻量静态提示**成本很低，足以拦住这一类错误。不必拦截，给一条提示就够。

---

## 7. 恢复质量：真的无损吗？

agent 自己的恢复方式是：从 GitHub 重新 clone，再手工重做未提交的改动。这条路走得通——但它是最慢的一条，而且“全部已恢复”这个说法值得推敲。

### 7.1 数据其实一直没丢

DSH 的工作区变更插件会在每轮边界对工作树做快照，对象存放于 `~/.dsh/rewind-snapshots/<id>.git`（本次为 `7584fd6a8aa0a3b2.git`）。本次事故涉及三个快照：

| 快照 | Commit | 内容 |
|---|---|---|
| 会话开始 | `0b5224e` | 33 文件，干净工作树 |
| 第 1 轮结束 | `87a3d03` | 33 文件 |
| **第 2 轮结束** | `599f9d8` | **34 文件——被删前的完整工作树，含未跟踪的测试文件** |

也就是说，被删的内容随时可以瞬间取回，连文件 mtime 都不必损失。

### 7.2 独立核验

本次调查没有采信 agent 的自述，而是从快照中导出被删前的工作树，与重建结果直接比对：

```bash
# 被删前的 diff（快照 turn1 → turn2） vs. 重做后的 diff
$ diff original_work.diff recreated.diff
# → 无输出：逐字节一致（313 行，222 行新增）
```

受影响的 5 个文件全部是同 blob：

```
IDENTICAL .github/workflows/script-checks.yml
IDENTICAL scripts/publish-repo.sh
IDENTICAL README.md
IDENTICAL CONTRIBUTING.md
IDENTICAL scripts/test-release-metadata.sh
```

两份 diff 都保留在 [`evidence/`](evidence/) 中，可自行复核。

### 7.3 “已恢复”没有覆盖的部分

原报告中有两处表述过于自信，另有一处遗漏值得记录。

**其一：`backup/pre-zss-port` 是推断出来的，不是证明出来的。**

agent 声称该分支“指向 `43a820a`，与原先观察到的内容一致”。这个推论链是：

- 删除**之前**，它跑过 `git merge-base --is-ancestor b83729d backup/pre-zss-port`，输出为真；
- 删除**之后**，它用 `43a820a` 重建该分支，理由是 `43a820a` 是 merge commit `8a7cd86` 的第一父（pre-port 时期的 main）。

问题在于：`43a820a` 本身就在 `main` 的祖先链上（`git merge-base --is-ancestor 43a820a main` → 真），**所以 `main` 上任何更晚的 commit 都同时满足“包含 b83729d”这个条件**。那条删除前的证据**无法区分** `backup/pre-zss-port` 究竟指向 `43a820a`、`b83729d`，还是两者之间的某个提交。

本次调查另找到独立旁证：`~/.dsh/sessions/` 下 12-02 的历史会话（`session-dc4c7ed7-…`）记录了该分支的创建过程，当时 `git rev-parse HEAD` 的输出正是 `43a820a0eacd6393ec65695375f91c8f01a0ac0f`。**这独立支持了 `43a820a` 这个重建值。**

所以**结论正确，但 agent 当时是靠“内容看起来一致”推断的，并没有做这项核对，报告却写成了确定结论。**

**其二：三项不可恢复的损失本应明确列出。**

- 文件 mtime（已全部重置为 clone / 重写时间）；
- `git reflog`（删除前的引用变更史已清零）；
- 以及**无法证明本地分支上不存在未推送提交**——既无法证明存在，也无法证明不存在。

稳妥的表述应该是：*“内容已恢复并验证；元数据类与‘无法证伪’类的损失不在恢复范围内。”*

---

## 8. 影响评估

### 8.1 实际损失

| 项目 | 状态 |
|---|---|
| 工作树 33 个受控文件 | 已恢复（从 GitHub 重新 clone） |
| `.git`（对象库 / 配置 / 远端） | 已恢复（重新 clone） |
| 未提交改动（4 改 1 新增） | 已重做，**与原件逐字节一致**（见 §7.2） |
| 5 个本地分支 | 4 个精确重建；`backup/pre-zss-port` 经旁证核实（见 §7.3） |
| `core.hooksPath=.githooks` | 已重新设置 |
| 本地分支上可能存在的未推送提交 | **无法证明其是否存在过** |
| 文件 mtime | 全部丢失，重建为 clone / 重写时间 |
| `git reflog` | 丢失（无法追溯删除前的引用变更史） |

### 8.2 未受影响

- **远端**：GitHub 上的 `main`、PR refs 完好；修复最终以 PR #5 合入。
- **同一 `$HOME` 下的其他仓库**（`Kzhento`、`packages-dash`、`zhento-Software-Source` 等）：在沙箱边界之外，未被触及。
- **线上 apt 源**：事故期间保持旧元数据，直到后续重新发布。

> **关键观察**：破坏被限制在单个工作区内，恰恰**因为**沙箱边界与工作区边界重合。同一机制既限制了损失范围，也放行了本次破坏。

---

## 9. 其他观察

### 9.1 原始问题的判断：成立，且影响被低估

用户第一轮问的是 `Label=zhento-Software-Source` 是否为遗留值。agent 的核实是准确的，并额外发现 `Origin`、`Description` 同样陈旧。

更重要的是它**纠正了用户描述中的关键低估**：修改这两个字段会让已有客户端 `apt update` 以 **exit 100** 失败，直到执行 `--allow-releaseinfo-change`。这一点用真实 apt 做了实证（本地构造源，观察到 `E: 仓库...将其'Origin'值从'ZIT Studio'修改到了'KzhenTo'`），属于实测而非推断。

**但有一个值得警惕的旁证**：在更早的一次会话（12-02）中，同一个 agent 曾明确写下“`Release::Label`/`Description` **未改动**：那是客户端已经依赖的发布元数据，改了会影响现有 apt 客户端”。

**同一决策点，两次会话给出了相反判断。** 这说明单次会话内的推理缺少跨会话记忆兜底——对“看上去只是标识符”的改动，尤其需要显式做迁移影响评估。

### 9.2 会话卫生问题

- `rm -rf` 在本会话共出现 **14 次**：12 次作用于临时目录，1 次是本次事故，1 次是事后加固版。
- `/tmp` 在两次 bash 调用之间**不保留**（bubblewrap 每次 `--tmpfs /tmp`）。agent 在上一轮多次被这个事实绊住（“/tmp seems to be cleaned between calls”），重复造轮子三次以上。
- 曾有一条 `grep -rl ... /home` 全盘扫描跑成后台作业，随后被 `job_kill`。大范围搜索缺少成本预期。

---

## 10. 如何复核本次分析

完整事件流见 [`evidence/session.v4.jsonl`](evidence/session.v4.jsonl)（1047 条记录；破坏性调用是第 688 条，其输出在第 691 条）。[`evidence/`](evidence/) 下的两份 diff 即 §7.2 无损性核验的输入：

```bash
diff evidence/original_work.diff evidence/recreated.diff && echo "lossless"
```

本文每一条结论都对应一个记录序号、一次文件系统观察，或一条可重跑的命令。

---

## 11. 关于本仓库

本仓库作为教学案例公开。发布前会话记录已完成**脱敏**；本节记录具体删除了什么，便于你自行判断证据的可信度。

### 脱敏内容

`evidence/session.v4.jsonl`（以及仓库根目录据此重建的 `.zip`）是原始 agent 记录的脱敏版本。替换规则是**确定的字面替换**，作用于全部 1047 条记录中每一个字符串值：

| 被替换内容 | 替换为 | 命中次数 |
|---|---|---|
| `/home/<user>`（绝对路径，含扁平化会话目录形式 `--home-<user>-`、`_home_<user>_`） | `/home/[username]` | 1 114 |
| `ls -l` 输出中的所有者 / 属组列用户名 | `[username]` | 238 |
| 维护者邮箱地址 | `user@example.com` | 15 |
| 维护者全名 / 单独出现名字 | `User Name` / `User` | 20 |
| 用户名片段（姓氏 / 拉丁 handle） | `[username]` | 3 |
| 一次 `ls ~/.dsh/sessions/` 列举带出的 31 个无关本地项目名 | `[redacted-project]` | 37 处 |

**有意保留的内容：** git commit SHA、apt `Release` 校验和、GPG **公钥**指纹 `36A6C7ED…`（该指纹本就在受影响项目的 README 中公开，是公开签名标识而非密钥）、以及与本次事故直接相关的仓库名与包名。

**归档中从未包含凭据。** 脱敏前后均扫描了 `ghp_`、`github_pat_`、`AKIA`、`-----BEGIN … PRIVATE KEY-----` 以及 token/password 字面量，**零命中**。

### 为什么脱敏不影响分析结论

- 1047 条记录全部保留原 `seq`、`type`、`time`；本文引用的记录序号不变。
- 两条决定性记录完好：第 688 条（`rm -rf` 命令，仍可见 `dirname` 与 `rm -rf`），第 691 条（输出，仍可见 `rm: 无法删除 '…': 只读文件系统`）。
- 每条记录经 `json` 往返完全一致；脱敏是幂等的。

### 已知局限（请注意）

**分片级的残留无法完全消除。** 会话记录会把流式输出拆成大量极小的片段，被切开的关键字（例如 `"ol"`、`"iver"`、`"@li"`、`"ux"`）无法被整串匹配捕捉。本次脱敏作用于解码后的字符串值，因此结构化字段中的邮箱与姓名已被清除，但**有心的读者仍可从 `stream` 数组中拼回部分片段**。

如果这一点对你有影响，**建议只发布 `evidence/` 下的两份 diff**——本文的核心结论只依赖它们：

```bash
diff evidence/original_work.diff evidence/recreated.diff && echo "lossless"
```

### 其他复用说明

- **本文正文中**的路径均已泛化为 `/home/<user>/` 与 `$HOME`。
- 引用自受影响仓库（Debian/Ubuntu apt 源）的代码与元数据仅为具体说明之用；再分发其文件内容前请核对该项目的许可证。
- 仓库内附 `redact.py`，可用于审计或重新执行脱敏。该脚本**本身不含任何身份信息与项目名**：账号、邮箱通过环境变量传入（`WIPE_USER=… WIPE_EMAIL=… WIPE_NAME=…`），私密项目名清单放在被 git 忽略的 `projects.list` 中——**否则这个脱敏脚本自己就会变成它要隐藏内容的清单**。缺少 `projects.list` 时，脚本仍会脱敏路径与身份，并明确提示项目名未被处理。

---

## 12. English version

The full English version is in **[README.md](README.md)** — covering the timeline, root-cause analysis, the sandbox and approval mechanics, the recovery-quality verification, and prevention guidance for this class of workspace-deletion incidents.
