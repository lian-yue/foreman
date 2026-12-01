# foreman

[English](README.md)

foreman 让编码智能体像派活给自己的 subagent 一样，把任务交给别的编码智能体，拿回一份干净的报告。它按 [Agent Skills](https://agentskills.io) 格式编写，附一个小的 Python 命令行（Python 3.9+；调用各 CLI 平台只用标准库），支持 Linux、macOS、Windows。

支持的平台：Codex、Claude Code、Google Antigravity（agy）、Grok Build、Cursor，以及 OpenAI / Anthropic / Gemini / xAI API 和任意兼容 OpenAI 的接口（可自定义 base URL）。

Grok 和 Cursor 已支持，但默认关闭（`platforms.<名称>.enabled`）。

## 能做什么

- **按难度路由**：低 / 中 / 高 / 超难四档，每档是一串「平台 + 模型 + 强度」，各带整数 `priority`（0 = 不启用）。数字小的先用；同级的按任务均衡分配，一个对话始终留在开始它的那个目标上。
- **每个平台多账号**：可排序（第一个就是默认）或同级均衡。按名字或邮箱模糊指定：`agy c`、`agy alex.smith`。能从平台读到登录邮箱就自动记下，两个账号像是同一个登录时会提醒。
- **自动用最新模型**：不写版本就用该系列在平台模型列表里的最新版。平台自家模型直接说名字（`sol`、`opus`、`neon`、`grok`），别家模型要带平台名（`cursor grok`、`agy opus`）。
- **按额度自动切换**：额度用完 → 冷却到重置时间 + 1 分钟（不知道时间就按默认小时数），换下一个；429 且等待时间短就等一下重试。模型列表、额度、登录状态、冷却共用一个状态缓存：在 `min(上次检查 + TTL, 重置时间 + 1 分钟)` 之前直接用缓存，过了再实际查一次（TTL 默认 1 小时），所以提前重置也能发现。
- **API 余额**：说一次余额，之后每次调用按 token 估算扣除，低于下限自动停用。API 只在你点名或配置里启用时才用。
- **像 subagent 一样对话**：`send` 接着同一个对话；`show` 显示每一轮的请求、过程和回答；`watch` 实时看进度。
- **靠规划互不影响**：写任务登记自己的可写范围（`--writes`，不给就是整个工作目录；临时目录始终可写）。范围重叠默认允许（规划已经让任务互不影响，比如两个任务都可写整个目录），只提示一句谁也在写；需要时用 `--on-conflict refuse|wait|isolate` 拒绝、排队或隔离运行：独立 git worktree / 分支或目录副本（`--isolate`），`foreman patch` 取它的改动。
- **只读模式**：`--mode read` 用于一切不该改动东西的工作（审计、审查、调研、问答、分析、规划），各平台都真正只读；可以加 `--writes` 指定少数可写的地方（支持通配，如 `'**/.cache/**'` 表示各级目录下的 `.cache`），临时目录始终可写，其他地方的修改一律拒绝。
- **统一审批链**：所有平台的权限请求走同一条链，审批者按你配的顺序：`rules`（规则）、`auto`（信任平台沙箱）、`allow` / `deny`、`model:<任意模型>`（让某个模型审）、`host`（派活的智能体或你本人，用 `foreman approvals / approve / deny`）。agy、Cursor 走 ACP，Claude Code 走它的 host 审批，Codex 走它的 app-server；Grok 没有可接管的接口，在自己的沙箱里运行。
- **认得自己**：foreman 所在的平台加上它登录的那个账号就是「自己」，不分桌面版还是 CLI。请求命中自己（在 Claude Code 里说 `opus`、在 Codex 里说 `sol`）就用宿主自己的 subagent；只有同平台的另一个账号（如 `claude work`）或别的平台才通过 foreman 调用 CLI。
- **实时输出**：任务运行时每一步（执行的命令、智能体说的话、错误）实时打印到 stderr，终端或智能体的命令面板里直接能看到。
- **账号尽量共用配置**：开关 `share_main_setup` 默认开，额外账号通过链接尽量共用主账号的配置、插件、skills、规则和 MCP 设置；登录凭证和聊天记录始终各自独立。关掉（全局，或 `foreman account share <平台> <名字> off` 单个账号）就是完全独立的目录。

- **按三个字段找账号**（run、status、usage、pause、resume、clear 都一样，任意一个字段就能命中，也能组合）：平台（带不带 api，如 `agy`、`gemini api`）、账号目录名（默认那个叫 default / main / 默认）、平台账号本身（邮箱、@ 前面的部分、用户名或你起的名字），不限语言和说法地模糊命中：任意一部分（「大概 hi」「abc 那个」「something like dfg」）、拼写相近，或通配 `hi*`、`*abcd*`；对不上任何名字的词自动忽略。厂商词等于它的平台：「gemini c 那个账号」就是 agy 的 c。命中多个就都算。
- **随时查看**：`status [任意字段…] --quota` 按账号看：邮箱、是否登录、能不能用及原因、剩余额度百分比和重置时间、冷却、最近一次 429 及等待、最近登录失败、上次登录及再次登录日期（设了 `platforms.<平台>.login_max_days` 时）、暂停、余额；`usage` 可按任意时间段（`--hours` / `--days` / `--since`）、按平台 / 账号 / 模型 / 强度 / 对话分组、按小时 / 天 / 周分桶统计 token、缓存占比、运行时长和费用；`config [键]` 看任一设置及它来自默认值还是你的配置，`config <键> <值>` 修改、`--unset` 恢复默认、`--paths` 看文件位置；另有 `tiers`、`models`、`account list`、`sessions`。

- **一切靠配置，对话就能改**：默认值 `defaults.json` < 全局 `~/.config/foreman/config.json` < 项目 `.foreman/config.json`（从任务所在目录往上找）< 单次任务参数。`foreman config list` 列出每项的值和来自哪一层；`config` / `tier` / `approval` 修改（加 `--project` 写项目层），`--unset` / `reset` 恢复下一层的值。改行为不需要改 skill。

安装、用法、配置位置和代码结构见 [README.md](README.md)；智能体读的是 [skills/foreman/SKILL.md](skills/foreman/SKILL.md)。

## 许可

Apache-2.0
