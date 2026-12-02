# 计划：讨论组、监督、常驻会话与可读上下文

状态：以下保留设计讨论记录。当前可运行入口和默认策略以 [使用说明](../../README.zh-CN.md#独立能力和自动编排) 与 [默认配置](../../skills/foreman/defaults.json) 为准。分支 `feat/foreman`，代码在 `pkg/foreman/skills/foreman/`。

## 1. 已定的决定

| 项 | 决定 |
|---|---|
| 成员写法 | 每项 `{platform?, model, version?, effort?, priority?}`，只有 `model` 必填；`version` 基本不写，默认最新版 |
| 不写平台 | 走模型的原生平台（sonnet/opus→claude，sol/astra→codex，neon/carbon/hydrogen→agy）；原生平台是 host 自己时就是"自己" |
| 非原生平台 | 其它平台也能跑这个模型时自动展开，排在**同级所有原生项之后、下一级之前**（p + ε）；不和原生项均衡，同级展开项之间互相均衡。写了 platform 就只用那个平台，不展开。原因：平台上的第三方模型额度一般很少，应该少用 |
| 档位迁移 | 4 个档位的 `use` 改名为 `platform`，旧写法不留兼容 |
| 平台别名 | 可配置（`claude/anthropic`、`gpt/openai/chatgpt`…）；**不加 `any`**。`claude` 默认指 CLI，带 `api` 才指 API |
| 讨论组 | 按用途分三组：`plan` / `consult` / `approval`，各有成员列表 |
| 选成员 | 按列表顺序取可用的，尽量分散平台和模型，凑够 `min_platforms` 和 `min_models` 就停；不够就有几个用几个 |
| 讨论 | 一轮内成员**并行**读同一份内容，表态：同意，或反对并给理由和修改建议；汇总人改方案进入下一轮 |
| 通过 | 被选中的成员**全部同意**；反对的不踢，继续讨论 |
| 轮数 | 默认 4（审批组默认 2，并单独计时，不受审批 600 秒超时限制） |
| 汇总人 | 默认 host（我），可配成组里第一个模型 |
| host 参与 | 可配置 |
| 无共识 | 默认 host 根据讨论做决定；可配成按多数意见 |
| 中途掉人 | 从列表补下一个可用的（仍尽量满足平台数和模型数），新成员读完整的讨论记录后接着讨论；补不到就用剩下的人继续，在结果里写明 |
| 监督 | 默认开启；成员列表取第一个可用的：`sonnet 中` → `hydrogen 中` → `terra 中` |
| 监督触发 | agent 有新的可读输出（"正在做什么 / 准备怎么做"），并且距上次检查超过最小间隔；把攒下的几段一起发 |
| 跑偏处理 | 默认在下一个节点插话纠正；严重时 `--now` 打断，或交回 host |
| 后台角色命中自己 | 监督、模型汇总的讨论、运行中的审批讨论没法回到 host 开 subagent：用同平台、同账号的命令行常驻会话（额度同一份）。host 汇总的讨论里命中自己的成员交回 host 用自己的 subagent。webhook 做不了（外部进程没法往会话里推消息）；Monitor 只留给"严重跑偏、交回 host" |
| 可读上下文 | 任务原文、brief、`--context`、发给 agent 的消息和答复、agent 自己说的话（计划、过程说明、摘要、回答、提问）。命令、工具输出、文件内容不带 |
| 上下文上限 | `context.max_tokens` 默认 300000，并且不超过参与模型自己的窗口；`context.max_messages` 默认 400。两个限制同时生效，先碰到哪个就在哪里截断 |
| 记忆 | `--memory <文件或文字>`（可多次），host 负责挑选；优先级最高，放最前、不参与按条数裁剪，token 预算先分给它；超出预算直接报错，不悄悄截掉 |
| 常驻会话 | 只在**同一个任务或同一个子任务**内复用；按"任务 × 角色 × 成员"划分；子任务各开各的，不继承上一级；任务结束或空闲超过 `idle_minutes`（默认 60）就关 |
| 缓存命中率 | 会话常驻、内容只往后追加；不变的放前面，会变的放最后（见第 5 节） |
| 防嵌套 | 讨论组成员、监督、答疑模型、审批模型的运行：只读、不开监督、不拉讨论组、不走答疑链 |

## 2. 配置（defaults.json）

```jsonc
{
  "aliases": {                       // 平台别名，可加可删
    "claude": ["claude", "anthropic", "claude-code"],
    "codex":  ["codex", "gpt", "openai", "chatgpt"],
    "agy":    ["agy", "antigravity", "gemini", "google"],
    "grok":   ["grok", "xai"],
    "cursor": ["cursor"]
  },
  "context": {
    "max_tokens": 300000,
    "max_messages": 400,
    "trim_to": 0.7,                  // 超限时一次裁到 70%，之后开头不再变
    "windows": {"sonnet": 1000000, "opus": 1000000, "neon": 1000000, "carbon": 1000000,
                "hydrogen": 1000000, "sol": 400000, "astra": 400000, "terra": 400000}   // 模型列表没给窗口时用；具体值动工时核对
  },
  "sessions": {"idle_minutes": 60},
  "panels": {
    "plan": {
      "members": [{"model": "astra", "effort": "xhigh"}, {"model": "neon", "effort": "xhigh"},
                  {"model": "opus", "effort": "high"}, {"model": "carbon", "effort": "high"}],
      "min_platforms": 2, "min_models": 2, "rounds": 4,
      "chair": "host", "host_joins": true, "on_no_consensus": "host"
    },
    "consult":  {"members": [...], "min_platforms": 2, "min_models": 2, "rounds": 4, "chair": "host", "host_joins": true, "on_no_consensus": "host"},
    "approval": {"members": [...], "min_platforms": 2, "min_models": 2, "rounds": 2, "chair": "host", "host_joins": false, "on_no_consensus": "host",
                 "timeout_seconds": 1800}
  },
  "supervise": {
    "enabled": true,
    "members": [{"model": "sonnet", "effort": "medium"}, {"model": "hydrogen", "effort": "medium"},
                {"model": "terra", "effort": "medium"}],
    "min_interval_seconds": 120,
    "on_drift": "next",              // next | now | host
    "on_severe": "now"               // now | host
  },
  "tiers": { "low": [{"platform": "codex", "model": "sol", "effort": "medium", "priority": 1}, ...] }
}
```

- `chair`：`host` 或 `first`（组里第一个可用模型）。`on_no_consensus`：`host` 或 `majority`。
- 全部可在全局、项目、单次运行三层设置，通过对话 `config set/unset`、`panel show|set|reset <用途>`、`supervise show|set|reset|off` 修改和恢复默认。
- 同步更新：`approval.timeout_seconds` 对 `panel:approval` 不适用（用组自己的 `timeout_seconds`）。

## 3. 模块与改动

| 文件 | 改动 |
|---|---|
| `fm/members.py`（新） | 成员项解析与展开：`expand(config, providers, entry, base_priority)` → 候选列表；不写平台时原生优先、非原生 p+ε；`version` 默认最新。档位、讨论组、监督共用这一份 |
| `fm/routing.py` | `tier_candidates` 改用 `members.expand`；rank 变成 `(priority, ε 标记, 账号优先级)`；`use` → `platform` |
| `fm/request.py` | 平台别名从配置读（替换写死的 `aliases`），确认没有 `any` |
| `fm/readable.py`（新） | 可读上下文：从 transcript 的 Request/Answer 和 progress.log 的 say 行抽取消息；按 `max_messages` / token 估算（中文约 1 字 1 token，其余约 4 字符 1 token）裁剪，超限一次裁到 `trim_to`；记忆放最前、超预算报错 |
| `fm/backends.py` | ProgressLog 给 agent 的可读文字（say）单独打标，便于抽取 |
| `fm/resident.py`（新） | 常驻会话：键为 `(task, role, member)`；claude 走 stream-json 不退出、agy 走 ACP 同一 session、codex 走 app-server 同一 thread；只追加；登记到 `data/resident/`；任务结束或空闲 `idle_minutes` 关闭；`foreman sessions` 列出 |
| `fm/panel.py`（新） | 讨论组引擎：选成员（顺序 + 分散 + 最少数）、并行一轮、收表态（固定格式 `AGREE` / `OBJECT: 理由 / 修改`）、换人补位、轮数和无共识处理；`chair=host` 时每轮返回给 host，`chair=first` 时自己跑完 |
| `fm/supervise.py`（新） | 监督线程：盯 progress.log 的 say 行，按最小间隔批量发给常驻监督会话；输出 `OK` / `DRIFT: …` / `SEVERE: …`；DRIFT 写收件箱（来源标 supervisor），SEVERE 按 `on_severe`；agent 等答复时暂停 |
| `fm/inbox.py` | 消息带来源（host / supervisor / consult），transcript 里标明 |
| `fm/consult.py` | `model:` 答疑改走常驻会话；新增 `panel:consult` |
| `fm/approval.py` | `model:` 审批改走常驻会话；新增 `panel:approval`（单独计时） |
| `fm/run.py` | 任务开始挂监督线程；任务结束关闭名下常驻会话；`--memory` 透传；brief 里易变内容放最后 |
| `foreman.py` | 新命令 `plan "<任务>"`、`discuss <用途> "<议题>"`、`panel show/set/reset`、`supervise show/set/reset/off`、`alias list/add/remove/reset`；`run/send` 加 `--memory`、`--no-supervise`；`sessions` 显示常驻会话 |
| `SKILL.md` / README×2 | 新功能用法、对话设置表、规划流程（先 `plan`，再带结果派子任务） |
| `tests/test_logic.py` | 见第 6 节 |

## 4. 流程

**规划**：`foreman plan "<任务>" [--memory …] [--context …]`
1. 选 plan 组成员；host 汇总时 foreman 把初稿请求发给成员（或 host 自己写初稿，用 `--draft`）。
2. 每轮并行收表态 → 返回给 host（`chair=host`）或交给第一个模型改稿（`chair=first`）。
3. 全部 AGREE 结束；到轮数仍未通过 → `on_no_consensus`。
4. 结果写到 `runs/<plan-name>/plan.md`，`foreman run --context runs/<plan-name>/plan.md` 派子任务。

**答疑**：agent 以 `QUESTION:` 结尾 → 链上 `panel:consult` → 组讨论出答复 → 作为下一轮发回 agent。

**审批**：链上 `panel:approval` → 只在规则和 auto 决定不了时走到；组讨论 allow/deny。

**监督**：run 开始 → 选监督成员 → agent 每有新 say 且过了间隔 → 发增量 → 按结果插话/打断/交回。

## 5. 保住缓存命中率

| 地方 | 做法 |
|---|---|
| 讨论组 | 每个成员整场一个常驻会话，后面几轮只发新方案和他人意见 |
| 上下文裁剪 | 超限时一次裁到 70%，之后开头稳定 |
| 记忆 | 首条消息里固定在最前；中途更新作为新消息追加 |
| 答疑 / 审批模型 | 每任务一个常驻会话，问题和请求追加 |
| 监督 | 常驻会话，只发增量，批量发 |
| brief | 时间、id 等每次不同的内容放最后 |

## 6. 测试（stdlib unittest，不连真实平台）

- 成员展开：不写平台→原生优先；host 是原生时为 self；非原生 p+ε 排在同级原生之后、下一级之前；同级展开项互相均衡；写了平台不展开；`version` 缺省为最新。
- 档位 `platform` 新写法；旧 `use` 报清楚的错。
- 别名可配置；`any` 不命中任何平台。
- 可读上下文：只含消息和 say，不含命令和工具输出；两种上限都生效；一次裁到 70% 后再加消息开头不变；记忆最前且超预算报错。
- 讨论组：选员（顺序、分散、最少数、不够时有几个用几个）；全员同意才过；反对者留下；补位；轮数用尽 → host / majority；审批组单独计时。
- 常驻会话：键按任务×角色×成员隔离；子任务不继承；空闲与任务结束关闭（用假后端）。
- 监督：间隔与批量；DRIFT 写收件箱并标来源；SEVERE 按配置；等答复时暂停。
- 防嵌套：子运行带只读、无监督、无讨论组、无答疑链。

真实验证（动工后）：agy 多账号上跑一次 `plan`（2 平台不够时有几个用几个）、一次 `panel:consult`、监督插话；Claude 走同账号 `claude -p` 常驻会话。Codex app-server 相关路径要等 12-03 16:44 额度恢复。

## 7. 动工顺序

1. `members.py` + 档位迁移 + 别名配置（其余功能都依赖它）
2. `readable.py` + ProgressLog 打标 + `--memory`
3. `resident.py`（三家常驻会话）
4. `panel.py` + `plan` / `discuss` + `panel:` 接入答疑、审批链
5. `supervise.py` + 收件箱来源
6. 测试、SKILL.md、README×2、推送 GitHub（提交等你说）

## 8. 未决 / 待核对

- `context.windows` 各模型窗口的具体值：动工时以各平台模型列表为准，没有再用配置值。
- Codex app-server 的审批、steer、requestUserInput 还没实测（额度 12-03 16:44 恢复）。

## 9. 评审组（所有审批、判定共用）与临时目录审计（2026-12-02 追加）

### 9.1 评审组：一种写法，处处可用
审批（`approval`）、临时目录判定（`scratch`）、答疑、规划、监督都用同一种"评审组"配置，可以是 1 个或 n 个 agent / 模型 / 平台（公司）：

```jsonc
{"members": [{"model": "sonnet", "effort": "medium"}, {"model": "hydrogen"}, {"model": "terra"}],
 "start": 1,            // 先问几个
 "max": 3,              // 拿不准时最多加到几个
 "min_platforms": 1, "min_models": 1,
 "yes": 0.5, "no": -0.5, // 汇总分 ≥ yes 判是，≤ no 判否，中间算拿不准
 "cache_minutes": 0}     // 0 = 只管这一次
```
- 每个成员打分 **-1 … +1**（+1 = 100% 是，0 = 50%，-1 = 0%），附一句理由；布尔是它的特例。
- 汇总：取平均。分数落在 yes 和 no 之间时**逐个加成员**（按列表顺序，尽量换平台、换模型），直到能判或到 max；仍拿不准 → 交给链上下一个（host / 讨论组）。
- 讨论组（第 1 节）是多轮讨论；评审组是一轮打分，两者共用成员选择逻辑（`members.py`）。

### 9.2 两级判定（通则）
1. 配置直接决定：可写位置、`scratch.places` / `scratch.not`（通配符，`not` 优先）、审批 `allow` / `deny`、`CACHEDIR.TAG` 标准标记。
2. 配置没写到的交给评审组；临时目录判定默认缓存 1 小时（按目录前缀，是和否都缓存），命令/编辑审批默认只管一次（`cache_minutes` 可配）。
3. 评审组也拿不准 → host / 讨论组。

### 9.3 临时目录审计
- 候选：要写的路径往上的各级目录（一批几十个），运行开始时预审环境里像缓存的目录（名字带 CACHE/TMP/TEMP 的环境变量、`~/.cache`、`~/Library/Caches` 子目录、"问工具要路径"的结果）。
- 给评审组的材料（foreman 只读收集）：前两层文件结构（每层约 50 项，带大小和时间）、`README*` / `AGENTS.md` / `CLAUDE.md` / `*.md` / `.gitignore` 开头约 2KB、是否有 `CACHEDIR.TAG`。
- 判为是的最上层目录作为根，1 小时内其下路径直接放行；审出的根同时写进平台沙箱的可写列表（Codex 权限配置档、Claude `allowWrite`），让 `go test` 这类命令在只读运行里能跑。
- 硬规则（配置和模型都改不了）：家目录本身、`/`、项目根、含 `.git` 的目录、`~/.ssh`、`~/.config` 等凭据/配置目录永远不是临时目录。

### 9.4 审计日志
- 每次判定一行写进 `data/audit.jsonl`：时间、任务、类别（scratch / approval / …）、对象（目录或命令）、材料摘要、每个成员的分数和理由、汇总分、结论、缓存到何时。
- `foreman audit [--kind scratch] [--since 1d] [--uncertain]` 查看；发现误判用 `foreman audit fix <id> yes|no` 写进配置（`scratch.places` / `scratch.not`，或审批 `allow` / `deny`），之后由配置直接决定。

## 10. 分阶段讨论与约束必带（2026-12-02 追加）

### 10.1 讨论、设计、规划都分阶段推进
- 不一次讨论出全部细节。先讨论**框架 / 架构**（模块划分、边界、主要流程），定下来以后，再按部分逐个讨论**实现细节、要遵守的标准、规范**。
- 节奏是"讨论一步 → 做一步 → 再讨论下一步"：`foreman plan` 产出阶段列表，每个阶段单独过讨论组；做完一步后，下一步的讨论带上上一步的实际结果。
- **明确的步骤不讨论**：标准或已定决定已经说清楚的，直接做；做完交评审组**审计对不对**（是否符合约束、是否跑偏），不对再回到讨论。由汇总人（默认 host）判断一步是否明确，判断写进审计日志。
- 讨论组、评审组、规划、答疑、审批、监督一律适用。

### 10.2 约束必带
- 每次拉起讨论组、评审组、答疑、审批、监督、执行 agent，上下文的最前面固定有两块，优先级最高、不参与裁剪：
  1. **约束**：规范、标准、约束类信息。来源：
     - 项目规则文件：从运行目录往上到仓库根的 `AGENTS.md`、`CLAUDE.md` 以及它们按需引用的规则文件（列表可配 `context.rule_files`，foreman 自动收集，不靠 host 记得）；
     - host 用 `--rules <文件或文字>` 传入的用户规则和已定决定（记忆里的规范、标准、约束类条目，host 负责挑出来）；
     - 适用的标准（RFC 等）由 host 写在 `--rules` 里注明编号和要点。
  2. **记忆**：`--memory` 传入的其它相关记忆。
- 约束块超出 token 预算时报错，不截断（与记忆相同）。
- 评审组、监督的判断都要对照约束块：打分理由里写明依据的约束；违反约束视为跑偏。
