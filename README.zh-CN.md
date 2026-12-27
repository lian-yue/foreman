# foreman

<a href="https://skills.sh/lian-yue/foreman"><img alt="skills.sh" src="https://skills.sh/b/lian-yue/foreman?style=for-the-badge" height="28"></a>

[English](README.md)

Foreman 让宿主智能体跨平台派活、讨论和评审，也可以按阶段自动完成任务。它按 [Agent Skills](https://agentskills.io) 格式编写，附一个小的 Python 命令行（Python 3.9+；调用各 CLI 平台只用标准库），支持 Linux、macOS、Windows。安装方式任选（见[安装](#安装)）：

- 用 [skills.sh](https://skills.sh) 的 skills 命令行一条命令安装；
- 对智能体说一句「帮我安装 https://github.com/lian-yue/foreman」，让它自己装；
- 克隆仓库后运行 `install.py`；
- 或者手工复制技能目录。

支持的平台：Codex、Claude Code、Google Antigravity（agy）、Grok Build、Cursor（已改名 Grok Build），以及 OpenAI / Anthropic / Gemini / xAI API 和任意兼容 OpenAI 的接口（可自定义 base URL）。

Grok 和 Cursor 已支持，但默认关闭（`platforms.<名称>.enabled`）。


## 中继：Dot 和其它智能体

三条命令（也可以直接对装了本技能的智能体说）：

```
foreman relay deploy p2                          # 帮我把中继安装到 p2：安装中继，打印凭据
foreman relay connect 凭据                        # 以发送端接入 凭据：本机发送任务
foreman relay connect 凭据 dot work               # 订阅 凭据 作为 dot 账号 work：常驻接收端
```

之后 `dot`（也可写 `chatgpt dot`、`openai dot`、`gpt dot`）和其它平台一样用：`foreman run --use "dot astra 高" "任务"`
会流式显示接收端的输出；加 `--async` 立即返回任务和对话 ID；`foreman send 名称` 继续同一对话；`foreman relay status|tail|cancel 任务ID`。
中继只用一个端口的明文 HTTP，内容用 Oblivious HTTP（RFC 9458，HPKE RFC 9180）加密、RFC 9421 Ed25519 签名；共用一个凭据，不需要证书。
任何智能体只靠配置即可成为接收端平台。详见 [中继](docs/relay.md)。

## 云端机器：Ubuntu、Windows、macOS

```
foreman cloud key                                # 存 Cursor 的 user API key
foreman cloud add ubuntu --platform ubuntu       # 开一台机器（名字、数量自定）
foreman cloud run ubuntu 'go test ./...'         # 拿回命令自己的输出、报错和退出码
```

机器长期保留、反复使用。运行任何 foreman 命令都会顺带在后台给闲置的机器保活，不往系统里装任何东西；`foreman cloud keepalive`
立即保活并显示每台用时。机器被清理后，用到时自动重开并提示。不需要打开 Cursor 桌面版。详见 [云端机器](docs/cloud.md)。

## 能做什么

- **按难度路由**：低 / 中 / 高 / 超难四档，每档是一串「平台 + 模型 + 强度」，各带整数 `priority`（0 = 不启用）。数字小的先用；同级的按任务均衡分配，一个对话始终留在开始它的那个目标上。
- **每个平台多账号**：可排序（第一个就是默认）或同级均衡。按名字或邮箱模糊指定：`agy c`、`agy alex.smith`。能从平台读到登录邮箱就自动记下，两个账号像是同一个登录时会提醒。
- **自动用最新模型**：不写版本就用该系列在平台模型列表里的最新版。平台自家模型直接说名字（`sol`、`opus`、`neon`、`grok`），别家模型要带平台名（`cursor grok`、`agy opus`）。
- **按额度自动切换**：额度用完 → 冷却到重置时间 + 1 分钟（不知道时间就按默认小时数），换下一个；429 且等待时间短就等一下重试。模型列表、额度、登录状态、冷却共用一个状态缓存：在 `min(上次检查 + TTL, 重置时间 + 1 分钟)` 之前直接用缓存，过了再实际查一次（TTL 默认 1 小时），所以提前重置也能发现。
- **API 余额**：说一次余额，之后每次调用按 token 估算扣除，低于下限自动停用。API 只在你点名或配置里启用时才用。
- **像 subagent 一样对话**：`send` 接着同一个对话；`show` 显示每一轮的请求、过程和回答；`watch` 实时看进度。
- **靠规划互不影响**：写任务登记自己的可写范围（`--writes`，不给就是整个工作目录；临时目录始终可写）。范围重叠默认允许（规划已经让任务互不影响，比如两个任务都可写整个目录），只提示一句谁也在写；需要时用 `--on-conflict refuse|wait|isolate` 拒绝、排队或隔离运行：独立 git worktree / 分支或目录副本（`--isolate`），`foreman patch` 取它的改动。
- **只读模式**：`--mode read` 用于一切不该改动项目文件的工作（审计、审查、调研、问答、分析、规划）。临时目录和各类缓存（系统、应用、工具、项目自己的）始终可写，所以能跑测试和无界面 Chrome（Grok 的沙箱例外，只有临时目录可写）；可以加 `--writes` 指定其它可写的地方（支持通配，如 `'reports/**'`），其他地方的修改一律拒绝。评审和监督规则相同。
- **统一审批链**：所有平台的权限请求走同一条链，审批者按你配的顺序：`rules`（规则）、`auto`（信任平台沙箱）、`allow` / `deny`、`model:<任意模型>`（让某个模型审）、`host`（派活的智能体或你本人，用 `foreman approvals / approve / deny`）。agy、Cursor 走 ACP，Claude Code 走它的 host 审批，Codex 走它的 app-server（命令都在 Codex 自己的沙箱里跑，只有要跳出沙箱时才来问，`auto` 永远不批这种请求）；Grok 没有可接管的接口，在自己的沙箱里运行。
- **认得自己**：foreman 所在的平台加上它登录的那个账号就是「自己」，不分桌面版还是 CLI。请求命中自己（在 Claude Code 里说 `opus`、在 Codex 里说 `sol`）就用宿主自己的 subagent；只有同平台的另一个账号（如 `claude work`）或别的平台才通过 foreman 调用 CLI。
- **像自己的 subagent 一样交接和商量**：`--context <文件>` 把你知道的（对话摘要、已定的事、已有结论）交给它。它需要决定时以 `QUESTION: ...` 结尾提问，由你设定的链来回答（`consult set`、`--consult`）：别的模型马上回答，或者交回派活的智能体（任务暂停，退出码 9，用 `foreman send` 回答后继续），它可以先和你、自己的 subagent 或别的 agent 商量再答。
- **运行中插入消息**：任务在跑时 `foreman send <名字>` 把消息交给它：默认在下一个节点（Codex 插进当前这一轮；其他平台在当前这一轮结束后、同一个对话里接着处理），`--now` 打断当前这一轮立刻处理。
- **实时输出**：任务运行时每一步（执行的命令、智能体说的话、错误）实时打印到 stderr，终端或智能体的命令面板里直接能看到。
- **账号尽量共用配置**：开关 `share_main_setup` 默认开，额外账号通过链接尽量共用主账号的配置、插件、skills、规则和 MCP 设置；登录凭证和聊天记录始终各自独立。关掉（全局，或 `foreman account share <平台> <名字> off` 单个账号）就是完全独立的目录。
- **按三个字段找账号**（run、status、usage、pause、resume、clear 都一样，任意一个字段就能命中，也能组合）：平台（带不带 api，如 `agy`、`gemini api`）、账号目录名（默认那个叫 default / main / 默认）、平台账号本身（邮箱、@ 前面的部分、用户名或你起的名字），不限语言和说法地模糊命中：任意一部分（「大概 hi」「abc 那个」「something like dfg」）、拼写相近，或通配 `hi*`、`*abcd*`；对不上任何名字的词自动忽略。厂商词等于它的平台：「gemini c 那个账号」就是 agy 的 c。命中多个就都算。
- **随时查看**：`status [任意字段…] --quota` 按账号看：邮箱、是否登录、能不能用及原因、剩余额度百分比和重置时间、冷却、最近一次 429 及等待、最近登录失败、上次登录及再次登录日期（设了 `platforms.<平台>.login_max_days` 时）、暂停、余额；`usage` 可按任意时间段（`--hours` / `--days` / `--since`）、按平台 / 账号 / 模型 / 强度 / 对话分组、按小时 / 天 / 周分桶统计 token、缓存占比、运行时长和费用；`config [键]` 看任一设置及它来自默认值还是你的配置，`config <键> <值>` 修改、`--unset` 恢复默认、`--paths` 看文件位置；另有 `tiers`、`models`、`account list`、`sessions`。
- **一切靠配置，对话就能改**：默认值 `defaults.json` < 全局 `~/.config/foreman/config.json` < 项目 `.foreman/config.json`（从任务所在目录往上找）< 单次任务参数。`foreman config list` 列出每项的值和来自哪一层；`config` / `tier` / `approval` 修改（加 `--project` 写项目层），`--unset` / `reset` 恢复下一层的值。改行为不需要改 skill。

## 环境要求

- Python 3.9 或更新（`python3`；Windows 上是 `py` 或 `python`）。调用各 CLI 平台不需要别的 Python 包。
- 想派活过去的智能体 CLI，照常安装并登录：`codex`、`claude`、`agy`（打开 Grok、Cursor 时还有 `grok`、`cursor-agent`）。每个都是可选的，没装的会自动跳过。
- `git`：用于改动报告和 `--isolate worktree|copy`。
- 只有用 OpenAI、Anthropic API 时，才需要在 foreman 自己的 venv 里装它们的 Python SDK（见[首次设置](#首次设置)）；Gemini API 不需要。

## 安装

### 让智能体安装

对你的编码智能体（Claude Code、Codex、Antigravity 等）说一句就行：

```text
帮我安装 https://github.com/lian-yue/foreman
```

智能体读到这里时，按下面的步骤安装：

1. **选范围。** 用户没说时装到当前用户，所有项目都能用；用户说只装到当前项目时，装到项目里。
2. **本机有 Node.js 时用 skills 命令行。** `-a` 填你自己对应的智能体标识（如 `claude-code`、`codex`）；装到项目里时去掉 `-g`：

   ```sh
   npx skills add https://github.com/lian-yue/foreman --skill foreman -a claude-code -g -y
   ```

3. **没有 Node.js 时从克隆安装。** 把仓库克隆到一个会长期保留的位置（技能从那里运行脚本），再用下面的 `install.py` 链接进去；或者把整个 `skills/foreman` 目录复制到技能目录。
4. **核对并告知。** 确认目标目录里有 `SKILL.md` 和 `scripts/foreman.py`，运行 `python3 <该目录>/scripts/foreman.py status`，告诉用户装在哪里、要不要重启智能体、哪些平台已就绪，以及怎么用（见[用法](#用法)）。

安装不会执行技能里的任何代码。使用时会在你的机器上运行 `scripts/foreman.py`，由它启动你派活过去的那些智能体 CLI。

### skills 命令行

用 [skills 命令行](https://github.com/vercel-labs/skills)（[skills.sh](https://skills.sh)）安装：

```sh
npx skills add lian-yue/foreman --skill foreman
```

常用选项：

| 选项 | 作用 |
| --- | --- |
| `-l`、`--list` | 只列出仓库里的技能，不安装 |
| `-g`、`--global` | 装到当前用户，而不是当前项目 |
| `-a`、`--agent <智能体>` | 指定智能体，例如 `claude-code`、`codex` |
| `--copy` | 复制文件，而不是软链接到智能体目录 |
| `-y`、`--yes` | 跳过确认 |

装好之后：

```sh
npx skills list
```

```sh
npx skills update foreman
```

```sh
npx skills remove foreman
```

### install.py

克隆仓库后，`install.py` 会把 `skills/foreman` 链接（或复制）到它找到的每个智能体的技能目录：

```sh
git clone https://github.com/lian-yue/foreman ~/foreman
python3 ~/foreman/install.py
```

| 智能体 | 技能目录 |
| --- | --- |
| Claude Code | `~/.claude/skills/` |
| Codex | `~/.codex/skills/`（或 `$CODEX_HOME/skills/`） |
| Grok Build | `~/.grok/skills/`（或 `$GROK_HOME/skills/`） |
| Antigravity 及其他支持 Agent Skills 的智能体 | `~/.agents/skills/` |

| 选项 | 作用 |
| --- | --- |
| `--agents claude,codex` | 只装这些（`claude`、`codex`、`grok`、`agents`），默认装到找到的全部 |
| `--copy` | 复制而不是链接（Windows 没有软链接权限时） |
| `--force` | 替换已有的同名技能（默认不动它） |
| `--name <名字>` | 换一个目录名安装 |
| `--dry-run` | 只显示会做什么 |

用链接方式安装时，`git -C ~/foreman pull` 一次更新所有智能体。

### 手工安装

把整个 `skills/foreman` 目录复制到智能体的技能目录（例如 `~/.claude/skills/foreman`）。

### 不会自动加载技能的智能体

技能就是一个 `SKILL.md` 加一个 Python 脚本，能读文件、能运行命令的智能体都能用。把 `skills/foreman` 放到它能读的地方，然后说：

```text
读 skills/foreman/SKILL.md，用 foreman 把这个任务交给别的智能体。
```

### 卸载

删掉技能目录（或 `npx skills remove foreman`）。foreman 自己的数据要你自己删：配置在 `~/.config/foreman/`，数据在 `~/.local/share/foreman/`（key、余额、对话、额外账号的登录），缓存在 `~/Library/Caches/foreman` 或 `~/.cache/foreman`。

## 首次设置

命令行是 `python3 <技能目录>/foreman/scripts/foreman.py`（下面写作 `foreman`；建个别名或在 `~/.local/bin` 放个链接会方便些）。

1. **看哪些已就绪：** `foreman status --quota` 列出每个平台、它的账号、登录、额度以及什么挡着它。
2. **默认账号**就是各 CLI 自己的登录，原样使用：没登录的话照常登录 `codex`、`claude`、`agy`。
3. **同一平台再加账号**（可选）：`foreman account add agy b`，然后在终端里 `foreman account login agy b`，用那个账号登录（没有浏览器的机器上 CLI 会打印一个链接：在任意电脑上打开，再把授权码贴回去）。`foreman account label agy b` 记下它的邮箱；`foreman status` 和 `foreman account list` 会显示每个账号的订阅类型（Codex、Claude Code、agy 能自己读出来；读不到的平台可以用 `foreman account plan <平台> <账号> <类型>` 手动设）；两个账号像是同一个登录时 `foreman status` 会提醒。
4. **API**（可选，只在你点名时使用）：key 用管道传入，不要写在命令行上：`echo "$KEY" | foreman key openai-api`（中转或兼容接口可加 `--base-url`）。用 OpenAI、Anthropic API 时先建一次 SDK venv：

   ```sh
   python3 -m venv ~/.local/share/foreman/venv && ~/.local/share/foreman/venv/bin/pip install anthropic openai
   ```

   想跟踪花费就说一下余额：`foreman balance openai-api 50`。
5. **从旧版 foreman（`~/.claude/foreman`）迁移：** `foreman migrate` 导入它的额外 agy 账号（登录留在原处）、API key 和余额，不改动旧版。

## 用法

直接对智能体说，例如：

- 「用 foreman 把 `pkg/x` 里失败的测试修好。」（难度由智能体判断，按难度路由表分配）
- 「用 agy c neon 高 只读审查 `pkg/y` 的并发问题。」
- 「交给 sol 超高，只准写 `internal/cache`。」
- 「用 foreman 只读审计 `./server`，报告可以写到 `.cache/` 下面。」
- 「用 cursor opus… / gemini api carbon… / anthropic api opus…」（API 只在你点名时用）
- 「额度还剩多少？」「agy c 最近 24 小时干了什么？」「暂时不用 agy b。」「b 额度有了。」
- 「审批用 auto，然后你自己的 opus。」「这个项目超难用 astra。」「路由恢复默认。」

智能体会把这些换成 foreman 命令（对照表在 SKILL.md 里）。也可以直接用：

```sh
foreman run --tier medium -C /abs/repo "修好 pkg/x 里失败的测试，最后给出改动摘要和测试输出"
foreman run --use "agy c neon 高" --mode read "审查 pkg/y 的并发问题"
foreman run --use "sol 超高" --writes internal/cache "..."
foreman send <名字> "再补一个回归测试";  foreman show <名字>;  foreman watch <名字> -f
foreman status --quota;  foreman status "gemini c 那个账号";  foreman usage --days 7 --by account,model
foreman config list;  foreman tier set ultra "astra 超高, agy neon 超高";  foreman approval set "auto, 自己的 opus"
foreman account add agy d;  foreman account order agy c,main;  foreman pause agy/b;  foreman clear agy/b
```

## 独立能力和自动编排

### 并发与批量查询

宿主在动手前先说明自己理解的目标、关键条件和下一步，用 `--understanding` 把摘要同步到实时对话。自动规划在执行前报告对任务的理解和选择依据。规划可把独立、只读或写入范围互不重叠的工作放入同一并发组，收齐实际结果后才启动依赖它们的下一阶段。

账号、模型发现、子任务、规划、讨论、评审、审批、答疑、目录审计和监督各自的默认并发上限都是 8。用 `foreman concurrency` 查看当前值，`foreman concurrency subagent=16` 只改变当前宿主会话后续任务的上限。`foreman send NAME --concurrency approval=16` 只作用于这个任务及其后代。独立 CLI 可用 `FOREMAN_AGENT_SCOPE` 标识会话。显式要保存默认值时才用 `foreman config concurrency.subagent 16`。人数门槛和并发上限分别生效。

`account list` 和 `status` 先用有效记录，并发补查缺失或过期的登录、套餐和额度。只查一类用 `--login`、`--plan` 或 `--quota`；`--cached` 只读本地并标出过期项，`--refresh` 强制复查所选字段。账号探测共用 30 秒时间预算。

元数据和判定缓存最长有效 1 小时。已知窗口在重置时间加 1 分钟后复查，二者取早。平台给出新窗口时直接使用；额度警告、耗尽或恢复仅复查对应账号。正常运行默认在至少 10 分钟且累计使用 2000 万输入加输出 token 或 32 次成功调用时提前复查（见 `quota_recheck`）。并发探测按键合并，重复告警和短暂失败有退避。认证或端点变化使该账号的相关记录失效，模型被拒会更新其模型表。审批随任务授权变化，目录判定随用途标记和证据文档变化；普通缓存文件增减继续复用判定。近期实耗用 `usage` 查看，持久账本不随缓存到期清空。

### 套餐、窗口与剩余 token

运行 `foreman status --quota` 或 `foreman status --quota --json` 查看各账号实际报告的额度窗口。Codex 查询 app-server，旧版可回读带日期的本地快照；Claude Code 使用支持的 `get_usage` 控制接口；Antigravity 读取 `/usage`。接口未报告的窗口保持为空。API 账号可用 `foreman account plan openai-api main "月度点数包"` 标记套餐，用 `foreman balance openai-api 50` 录入余额。

成功且有 token 计数的调用，以及显式额度查询，会在缓存到期时采样。订阅估算使用同一账号、额度池和重置周期的占用变化，按 Foreman 记录的输入加输出换算。默认至少两个独立区间，每段至少下降两个百分点。范围包含百分比取整的影响；其他客户端的用量及模型、缓存和推理强度的变化都会影响结果。样本不足时只显示服务商数据。API 按同一账号和模型近期实际的输入、缓存、输出比例与已配置价格，分别估算全部余额及扣除保留额后可用的 token。默认回看 30 天，参数见 `foreman config quota_estimates`；近 5 小时和 7 天实际用量仍用 `foreman usage --hours 5`、`foreman usage --days 7` 查看。

用 `foreman audit --kind scratch` 查看目录判定使用的文件结构、文档名称、实际展示长度及材料摘要指纹。日志保留成员评分和依据，文档正文留在原文件。用 `foreman audit --kind discussion` 看讨论结论和最后一轮成员意见，`foreman audit --kind stage` 看每阶段直接执行或先讨论的依据、执行者和权限模式。目录判定仍不明确时维持只读。

规划和阶段设计先校验输出，再发给成员投票。模型可在 JSON 前后附解释或使用代码围栏，Foreman 按当前角色的字段选取完整对象。多个有效审批结论互相矛盾时，审批链继续寻找有效判断。会话续接的 Codex 用量按实际发起的回合记账，缓存率使用缓存输入除以总输入。

派活前，宿主把此前对话中已经确认的要求按主题传入，例如 `foreman do --name report --requirement '读者=产品经理' --requirement '交付格式=CSV' '整理调研结果'`。运行中改成交付 PDF，可用 `foreman send report --requirement '交付格式=PDF'`；撤销格式限制用 `foreman send report --requirement '交付格式='`。其他主题继续有效。普通讨论和待定提案留在对话里。确认项属于该任务及其后代，同一主题以这条任务分支上的最新确认为准。

新会话收到当前确认项。能续接且稳定上下文一致的原生会话只补发变化；无状态 API 在预算内重建上下文，把稳定前缀和可复用历史放在确认项之前。用 `foreman usage --json` 查看后端实际报告的输入和缓存 token。

单次派活用 `run`，讨论选择用 `discuss`，只规划用 `plan`，独立评审用 `review`。需要自动完成整个任务时用 `do`。初轮确定原始目标、约束和阶段成果。走到某个阶段，成员再根据上一步的实际结果提出方案、比较取舍并选择执行者。已有明确依据的步骤可以直接做，最后一次评审核对主人的原始交付要求。

```sh
foreman discuss "选出适合普通读者的报告结构"
foreman plan --rules "给出可复核的来源" "准备调研报告"
foreman do --mode read "对照原始需求比较这两份方案"
foreman review "修改后的报告是否说明了适用人群"
foreman show NAME --dialogue
foreman watch NAME --dialogue -f
foreman watch NAME --json --after 0 -f
```

讨论从传入的草案或主席起草的一版开始。成员分别给出理由和修改意见，主席可以在下一轮综合相容的修改。使用 `do` 时，已有框架、API 或明确做法能确定的阶段可以直接执行。尚未确定的阶段由主席结合前序结果判断。存在实质分歧或多种可行方向时，规划组中至少两家厂商、两种模型先分别只读提案，再共同审阅候选。主席说明筛选理由，可以选定一种或综合相容的部分。讨论收敛后按选定方案执行并沿用阶段验收。提案成员不足或讨论未能收敛时，该阶段会停止。

等待时按输出中的标识处理。普通执行成员提问用 `send NAME "回答"`，`questions` 列出的主持问题用 `reply ID "回答"`，`approvals` 列出的工具权限请求用 `approve NAME ID` 或 `deny NAME ID`。

实时记录显示任务原文、选用的成员、公开发言、阶段决定及最终回答。JSON 事件带父任务、成员、根任务和续读位置。有原生子代理工具的宿主可用 `--native` 启动协调任务，接收派发事件，在原生子代理里执行 `foreman work TICKET`。同一成员任务只领取一次，超时未领取时由 Foreman 自行执行。终端和桌面使用相同的事件协议。编排运行时可用 `foreman send NAME "补充要求"` 插话，`--now` 会请求正在执行的成员立即处理。原生子任务的展示位置由宿主决定。可查阅三家的子代理说明。[Claude Code](https://code.claude.com/docs/en/sub-agents)、[Codex](https://developers.openai.com/codex/subagents/) 和 [Antigravity](https://antigravity.google/docs/subagents)。

通过对话改配置时，宿主调用 `foreman config`。例如 `foreman config reviews.approval.max_members 3 --project` 修改项目上限，`foreman config --unset reviews.approval.max_members --project` 恢复继承值。用 `config panels`、`reviews`、`context`、`scratch`、`display`、`supervise`、`workflow` 可查看对应设置。最大人数、轮数、上下文预算都是上限；配置的最低人数、模型数、公司数按可用成员计算。目录判定默认缓存一小时。命令审批默认只管本次；设置 `approval.cache_minutes` 后，同一任务、作用域、规则下的相同请求可复用结果。用 `foreman audit` 查依据，用 `foreman audit fix ID yes|no` 将纠错写入配置。

## 已知限制

- agy 和 Cursor 只能通过命令行参数接收任务说明：说明太长会超出系统限制（这时会换下一个候选），同机其他用户也能在 `ps` 里看到。长材料请放进文件让智能体去读。
- 「改动的文件」是按整个仓库前后的 `git status` 对比得出的，同一仓库里并行的任务会看到彼此的改动。
- API 的 agent 模式要把 key 放进智能体的环境变量（厂商 CLI 需要），智能体执行的命令理论上能把它打印出来。
- 共享的文件（各平台的白名单）就是主账号的原文件：CLI 改写自己的设置时，所有共享它的账号都会变。不想受影响的账号用 `account share ... off`。
- 只读阶段由原生沙箱约束 shell 写入。Codex 支持给已经识别的具体缓存目录增加写权限；配置排除的 glob 在这些缓存目录内由原生沙箱限制访问。在 macOS 上，审批链为默认 `auto` 的 Codex 运行改用 Foreman 自己的限写沙箱，这样能启动 Chrome（`sandbox.chrome`，默认开）：`sandbox.caches` 和 `scratch.places` 里的缓存目录可写，项目文件不可写。它比 Codex 自带的沙箱宽：系统服务可以访问，Codex 状态目录除设置文件外可写；Chrome 在其中带 `--no-sandbox` 运行。没有可验证的只读 shell 隔离时，Foreman 放行什么都不写、或只写临时目录和缓存的命令；从命令文字看不出来的（跑测试、Chrome）交给一个模型判断。评审角色规则相同。文件编辑仍单独审批。
- agy 在有审批链时的写任务走 ACP，它的终端沙箱没有网络（ACP 传不了打开网络的 `read_url` 授权）。其它运行不论只读还是写，都可以联网。
- 同一台机器、同一个出口 IP，平台仍能看出这些账号来自同一设备；分开目录改变不了这一点。

目录结构和测试见 [README.md](README.md#layout)；智能体读的是 [skills/foreman/SKILL.md](skills/foreman/SKILL.md)。

## 许可

[Apache-2.0](LICENSE)
