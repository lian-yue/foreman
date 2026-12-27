---
name: foreman
description: Delegate tasks to other agents and models, namely Claude Code, Codex, Antigravity (agy), Grok, Cursor, Dot over a relay, and configured APIs. Use when the user names a platform, account or model to do the work, asks for difficulty routing, discussions or independent reviews between agents, automatic staged delivery, or the quota, balance and sign-in of those accounts. Also runs commands and tests on the user's Ubuntu, Windows and macOS machines in Cursor's cloud and keeps them alive. Trigger words are foreman, delegate, dispatch, 派活, 委派, 让某个模型或账号去做, 额度, 讨论组, 全自动编排, 中继, 云端机器, 保活. Not for the host's own subagents or for approval features in the user's own code.
---

# foreman: other agents as subagents

You dispatch: judge the task, pick a difficulty tier (or what the user named), write the brief, run it, check the result, follow up. foreman picks the platform, account, model and effort, skips whatever is out of quota, paused or signed out, and returns one report.

Run it as `python3 <this skill's folder>/scripts/foreman.py` (below: `foreman`). Grok and Cursor are turned off by default (`foreman config platforms.grok.enabled true` turns one on). Cursor was renamed Grok Build in November 2026; here `cursor` is still the Cursor account through `cursor-agent`, and `grok` the `grok` CLI. Python 3.9+; nothing else to install for the CLI platforms.

## Relay: Dot and other agents

Tasks for relay platforms (`dot`, also `chatgpt dot`, `openai dot`, `gpt dot`; any `platforms.NAME` with `"kind": "relay"`) go through the owner's encrypted relay to a receiver agent and stream back. Do these requests without asking (HOST, CREDENTIAL, PLATFORM, ACCOUNT are whatever the owner named; a saved relay name or host works wherever a credential does; the commands need `cryptography`, install it with `python3 -m pip install --user cryptography` if Foreman says it is missing):

| The owner says | Run |
| --- | --- |
| 帮我把中继安装到 HOST（绑定域名 NAME:PORT）/ install (deploy) the relay on HOST (ssh alias, user@host, host:port), bound to NAME:PORT | `foreman relay deploy HOST` (a DNS name or port to bind: `--url http://NAME:PORT`), then show the printed credential and lines |
| 以发送端接入 CREDENTIAL / connect as a sender to CREDENTIAL | `foreman relay connect CREDENTIAL` |
| 订阅 CREDENTIAL 作为 PLATFORM 账号 ACCOUNT / subscribe to CREDENTIAL as PLATFORM account ACCOUNT | start the resident receiver: `foreman relay connect CREDENTIAL PLATFORM ACCOUNT [--models ID,...]` (as below) |
| 中继的凭据 / the relay credential again | `foreman relay credential --host HOST` |
| 换中继密钥 / rotate the relay keys | `foreman relay rotate HOST` (old credential stops working) |

Sending: like any platform, `foreman run --use "dot [ACCOUNT] [MODEL] [EFFORT]" "task"` (streams output, then the report) or with `--async` (prints task and conversation IDs at once); `foreman send NAME` continues the conversation; `foreman relay status|tail|cancel TASK_ID`; `foreman status dot` / `foreman models dot`. A task waits in the relay until a receiver of its account is online. Never substitute another platform for a named relay platform.

When you are the receiver (after 订阅/subscribe): on hosts that support resident processes, a single background receiver is enough, stdin held open (e.g. `exec 3<>FIFO`), stdout to a file you follow with `tail -n +1 -f`. It prints a `ready` line (its `rules` are the contract), then `task` lines. Each receiver may hold up to 8 unfinished tasks by default (`platforms.<name>.watch_max_active`); this is not a cap on the number of receivers or the number of available execution agents. For each task line, at once: dispatch it to a subagent with exactly its model and effort (one subagent per `conversation_id`; `previous_agent_id` set means send it to that same subagent), then go back to reading — never wait for a task to finish, never dispatch a task_id twice. Push output as it is produced on the receiver's stdin, `{"task_id","conversation_id","seq":N,"output":"..."}` with seq 1, 2, 3... per task, then exactly one `{"task_id","conversation_id","answer":"...","agent_id":"..."}` (or `"done":true`) or `{"task_id","conversation_id","error":"..."}`; both IDs always from that task's own line (a wrong conversation_id is refused). Check your subagents every few minutes and push their progress. On a `cancel` line stop that subagent. The same pushes work from any shell: `foreman relay output|done|fail TASK_ID --conversation-id ID [--seq N] < text`. On a turn-based Dot host, run the receiver in a dedicated native subagent and start one successor per five-minute tick for the same queue, with no fixed concurrent receiver cap. Stop new claims 300 s from process startup; exit only after 315 s from process startup and when currently idle. If still busy then, drain accepted work and exit as soon as it is idle, without restarting the timer. Never use a fixed `--timeout 315` for this. See the rolling policy in `docs/relay.md`. After Foreman is updated, restart completely: stop the receiver and its `tail -f`, start fresh files, a new receiver and a new `tail -f`. Never print the credential into shared logs. Details: `docs/relay.md` in this package.

## Cloud machines: Ubuntu, Windows, macOS

`foreman cloud` runs commands on long-term machines in Cursor's cloud (a plan with Cloud Agents and a user API key). Raw output, errors and the exit code come back; no SSH.

| The owner says | Run |
| --- | --- |
| 加一台云端机器 / add a machine | `foreman cloud add NAME --platform ubuntu\|windows\|macos` (`--agent bc-...` registers one they already have). First time: ask them to create a key at https://cursor.com/dashboard/api-keys and run `foreman cloud key` themselves |
| 在 Windows 上跑测试 / run X on ubuntu | `foreman cloud run MACHINE 'COMMAND'` or `-f script` (Windows: PowerShell, the others: bash) |
| 保活一下 / keep them alive now | `foreman cloud keepalive [NAME...]`: runs now, waits, and prints how long each machine took; report those times |
| 有哪些机器 / which machines | `foreman cloud list` |
| 取回文件、看桌面 / files, desktop | `foreman cloud get MACHINE [PATH...] -o DIR` (what it left in `/opt/cursor/artifacts`), `foreman cloud desktop MACHINE 'TASK' -o DIR` (returns a screenshot) |

MACHINE is a registered name, or a platform for its first registered machine. Reuse that machine: add another only when the owner asks for a new one. Several machines run at the same time; one machine takes one command at a time. A command starts in the folder where the last one ended: begin with `cd`. A command over ten minutes loses its exit code: start it detached with its output in a file, and read the file every few minutes, which keeps the machine awake (an idle one sleeps after about 13 minutes). On macOS detach with a session of its own (Python `start_new_session=True`), not `nohup`. There is no upload: have the machine fetch code from its Git host. Machines keep their disk. If Cursor has cleaned one up, the next `run` or `desktop` opens a new, empty one by itself and says so on stderr; it says so too when the machine is still there but its disk was cleared: tell the owner that the machine was cleaned up and is being opened again, and set up again what the task needs (its earlier files are lost).

Keep-alive is automatic: with machines registered, any foreman command on any host starts a detached one for those unused for `cloud.keepalive_hours` (24); `cloud.keepalive false` turns it off, `cloud.log` in the data folder has its results. It installs nothing in the operating system, so machines nobody uses foreman for in 30 days can lose their disk.

## Choose the capability and surface

Before acting, tell the owner in your own words what outcome they want, the important scope or constraints, and what you will do next. Give a short public rationale for material choices. Proceed when the ordinary meaning is clear. When the owner changes a requirement, state its impact before continuing. Pass that short summary as `--understanding TEXT` to the chosen Foreman command so the same understanding appears in the task's live conversation. Keep it separate from the final deliverable and the owner's authoritative requirements.

For a single assignment use `run`. For a choice, plan or independent judgment use `discuss`, `plan` or `review`. For autonomous work through delivery use `do`. It executes settled milestones directly by default. For a material open choice it obtains independent proposals from different vendors and models, then discusses a selection or synthesis before execution and review. Pass the owner's original brief, and use repeatable `--rules` and `--memory` for agreed constraints and relevant prior context. Read the effective `workflow`, `panels`, `reviews`, `supervise`, `display` and `context` settings with `config`. For conversational changes, set or unset the appropriate global or project config keys. Keep user-specific policy in the configuration.

When the host offers native subagents and the user wants visible tasks, check `foreman config display.native_subagents`. With `auto`, use the host's own subagent launcher for a single assignment. For a composed task run the coordinator with `--native`, keep it running, and follow `foreman watch NAME --json --after 0 -f`. On a `dispatch` event ask one native subagent to run `foreman work TICKET` in the same Foreman environment. Give the subagent the actual role and brief. Reuse its native conversation for later tickets with the same child name. Ask it to relay public progress in its own conversation while the command runs. Continue consuming new events at the returned cursor. The worker command takes ownership once and prints the member's real messages. This uses Claude Code's agent tool, Codex's native subagents, or Antigravity's subagent tool when the host exposes one. If the host has no launcher or `display.native_subagents` is `off`, run Foreman directly and relay significant events from the same dialogue stream.

Show the owner what members are doing, which choice they made and its stated basis, and the final result. Use `show NAME --dialogue` to inspect the complete public conversation. Standard output contains the result. Live human-readable progress appears on standard error in both terminals and desktop command panels. Keep deliberation private unless the model emitted it as a public message.

Carry forward requirements the owner confirmed in the host conversation, including accepted deliverables, constraints and acceptance criteria. At dispatch pass each as `--requirement 'topic=value'` on the applicable Foreman command. Use short, stable topic names across turns. Keep proposals and unanswered questions in ordinary conversation. When a later exchange confirms a change, issue `foreman send NAME --requirement 'topic=new value'`; to withdraw that topic use `--requirement 'topic='`. Relay just the affected topics. Foreman pins the effective set for new members, reviews and final checks. Reuse the existing named task for follow-ups.

## Your own subagent first, when it names you

You are "self": the platform you run in, signed in as your own account — desktop app or CLI makes no difference. If the request names you ("opus 高" inside Claude Code, "sol" inside Codex) or says "own subagent / 自己", do not use foreman: start your own subagent. `foreman resolve <request>` says `"self": true` when that is the case (it finds its host from the process tree). Not self, so through foreman: another platform ("cursor opus" is Cursor's Opus), or another account of your platform ("claude work opus", an account signed in as a different email).

While `foreman run` / `send` works, its steps stream to stderr live; run it in the background (or follow `foreman watch <name> -f`) to keep an eye on it.

Use `status` or `account list` for an overview. They fill missing or expired observations in parallel and reuse fresh fields for at most one hour. For a specific question select `--login`, `--plan` or `--quota`; for usage counts use `usage`. Use `--cached` when the owner wants offline data and `--refresh` when they ask to force a check. Keep last-known timestamps visible and unknown results unknown.

Interpret “subagent 16 个” as `foreman concurrency subagent=16` in this host conversation. If the host supplies no conversation id, provide its stable id with `FOREMAN_AGENT_SCOPE` or use `--agent NAME` for a named task. For an existing Foreman task use `foreman send NAME --concurrency subagent=16`. Only change `foreman config concurrency.subagent 16` when the owner asks to save a setting. Dispatch independent assignments concurrently within this allowance. Keep dependent stages and ordered fallback attempts in order.

## Picking

For subscription windows or a token runway, read `foreman status --quota --json` and report the provider percentage, reset and the sample count behind any estimated range. Report missing estimates as insufficient evidence. Treat 5-hour/week usage from `foreman usage` as measured Foreman traffic. API balances are user-stated; use their per-model estimates and identify the reserve. For an audit explanation, use `foreman audit --kind scratch|discussion|stage` with one kind per invocation.

- **By difficulty** (the default): `foreman run --tier low|medium|high|ultra "<brief>"`. low = small, well-defined changes or lookups; medium = ordinary feature/bug work (the default); high = hard debugging, cross-module design, subtle concurrency; ultra = the hardest problems. The tier's routing table is in config (`foreman tiers` shows it).
- **What the user named**: `foreman run --use "<their words>" "<brief>"`, e.g. `--use "agy c neon 高"`, `--use "cursor grok"`, `--use "sol 超高"`. Effort words: 中 / medium, 高 / high, 超高 / xhigh. Never low.
  - A platform's own models need no platform name: sol/astra/gpt → codex, opus/fable/sonnet → claude, neon/carbon/gemini → agy, grok → grok.
  - Another vendor's model on a platform needs the platform: "cursor grok", "agy opus", "cursor opus".
  - Accounts by name or email, fuzzy: "agy c", "agy alex.smith". Several matches are all usable.
  - Not sure what a request means? `foreman resolve <words>` prints provider, accounts, model id and effort.
- **APIs** ("openai api", "anthropic api opus", "gemini api carbon 中") cost money: use them only when the user asks (`--user-asked`), unless the user's config routes a tier to them. `--oneshot` gives one text answer with no tools (cheaper); without it the vendor's CLI runs as a full agent on the key.

## Running and talking to it

```
foreman run --tier medium -C /abs/repo "<brief>"            # writes by default; --mode read | full
foreman run --use "agy c neon 高" --mode read -f brief.md
foreman send <name> "<follow-up>"                            # same agent, account, model, conversation
foreman show <name>                                          # the whole conversation: requests, steps, answers
foreman watch <name> -f                                      # live progress
foreman sessions
```

Run long tasks in the background and read `foreman show` / `watch` instead of waiting blind. To add something while it runs, `foreman send <name> "..."` hands it over at its next point (Codex: inside the current turn; agy, Claude Code and plain runs: right after the current turn, same conversation); `--now` interrupts the current turn and takes the message at once. Exit codes: 0 ok · 1 failed / timed out · 3 nothing available (the report says why each candidate was skipped: use your own subagent) · 4 quota hit · 5 not signed in · 6 API not asked for · 7 names your own platform · 8 write scope overlaps a running task (with --on-conflict refuse, or wait that ran out of time) · 9 paused: the agent asked you a question (answer with `foreman send`).

## Quota, accounts, availability

- Out of quota → that account cools down until its reset + 1 minute (or the default hours when no reset is given) and the task moves on by itself. Cooldowns are still checked once per cache TTL (default 1 h): quotas come back early.
- Status is cached (TTL); `foreman status [provider] [--quota]` reads it, `--refresh` checks now, `foreman refresh` forgets the cache ("更新下缓存").
- "X 额度有了" / "X 可以用了" → `foreman clear <provider>[/<account>]`, then it gets one try.
- "暂时不用 X" → `foreman pause X` (provider, provider/account, or model family); "继续用 X" → `foreman resume X`. "不要用 X" for one task → `--exclude X`.
- Accounts: `foreman account list`, `account add <provider> <name>`, the user signs in with `account login <provider> <name>` in a terminal (never enter codes or passwords for them), `account order <provider> c,main` (first = default), `account priority <provider> <name> <n>` (same number = share the work per task), `account label <provider> <name> [email]`, `account plan <provider> <name> <plan|->` (the subscription shown by `status` / `account list` is read from the platform — Codex app-server, Claude Code's profile, agy's ACP session tier — and this sets one only for a platform that doesn't report it), `account share <provider> <name> on|off` (on, the default from `share_main_setup`: the account links to the main setup's config, plugins, skills and MCP servers, never its sign-in or conversations; off: a fully separate folder). `status` warns when two accounts look like the same sign-in.
- API keys: the user pipes the key into `foreman key <api> [account] [--base-url URL]`; never put a key on a command line or in a file yourself. Balances: "openai api 有 50 刀" → `foreman balance openai-api 50 [--account a]`; foreman subtracts each call's estimated cost and stops below the reserve.
- Naming accounts anywhere (run --use, status, usage, pause, resume, clear): three fields, each enough on its own and combinable — the platform ("agy", "gemini api"), the account's folder name (the unnamed default one is "default" / "main" / "默认"), and the platform account itself (email, the part before @, a user name or label), matched loosely in any language and phrasing: any part of it ("大概 hi", "abc 那个", "something like dfg"), a close spelling, or a glob (`hi*`, `*abcd*`); words that name nothing are ignored. Vendor words count as their platform ("gemini c 那个账号" = agy account c). Several matches are all meant. `foreman account label <platform> <folder> <name or email>` adds a name to match.
- Looking things up ("看下额度 / 用量 / 配置"): `foreman status [who...] --quota [--json]` (per account: email, signed in or not, ready or why not, quota left in % with reset times, cooldowns, last 429 and wait, last sign-in failure, last login and the re-login date when `platforms.<p>.login_max_days` is set, pause, balance), `foreman usage [who...] [--hours N | --days N | --since DATE] [--by provider,account,model,effort,conversation] [--bucket hour|day|week] [--json]` (tokens, cache share, hours run and cost), `foreman config [dotted.key]` (every setting and whether it is yours or the default; `config <key> <value>` sets, `--unset <key>` restores, `--paths` shows where files live), `foreman tiers`, `foreman models`, `foreman account list`, `foreman sessions`.
- Newer model versions are picked up by themselves (a family without a version = its newest); `foreman models [provider]` lists own and third-party models.

## Read-only work

`--mode read` for anything that must change no project file: audits, reviews, research, answering questions, analysis, planning. Every platform runs it read-only (agy over ACP so each edit request is refused); where no sandbox enforces read-only (agy), a command runs only when everything it writes lies in the writable places or a cache: foreman reads that from the command text itself (pipes, `&&`, redirections, `cd`, heredocs, `sh -c`, `find -exec`...), and only what the text cannot tell (a Python script, an unknown program) goes to one model (`reviews.commands`) that answers what it writes and where. Read-only runs take no write lock, so they run alongside anything, and the report says whether git saw any change. Read-only except some places: add `--writes` with folders or globs, e.g. `--mode read --writes 'reports/**'` (`**` = any number of folders, `*` = within one name); temp folders and caches of any kind (system, application, tool, project: `sandbox.caches`, `scratch.places`, tagged with CACHEDIR.TAG, or named by the project's rules) are always writable, so tests and headless Chrome run. Reviewers and supervisors follow the same rule. Edits anywhere else are refused outright. Grok is the exception: its sandbox allows only the temp folders, neither caches nor `--writes` places.

Chrome in Codex runs (macOS): read and write mode start headless Chrome by default, and cache folders are writable even in read mode. Codex's own sandbox can't allow Chrome, so Foreman runs the Codex process in its own sandbox (`fm/seatbelt.py`): it limits file writes, and refuses `open`, `launchctl` and Apple events. The agent is told to use the run's `chrome` launcher, which adds `--no-sandbox`; briefs that name a Chrome path (e.g. a test's environment variable) should leave that to it. Settings: `sandbox.chrome` (false = Codex's own sandbox, no Chrome), `sandbox.caches`, `scratch.places`. Runs with an approval chain other than `auto` keep Codex's own sandbox; review roles run in Foreman's.

## Planning parallel work: no conflicts

Plan writing tasks so they don't step on each other, the way you brief your own subagents: say in each brief what it touches, and narrow it with `--writes <subfolder or glob>` when it should only write there (default: its whole folder; the temp folders always). Overlapping scopes are fine when the plan keeps the work apart — two runs may both be allowed the whole folder; foreman only notes who else writes there (`conflict.on_conflict` = `allow`). When work can't be kept apart by planning, choose:
- `--on-conflict refuse`: stop (exit 8) if a running task writes the same place;
- `--on-conflict wait`: queue behind the other run;
- `--isolate worktree`: its own git worktree on branch `foreman/<name>` (from the current commit), merged back afterwards (`foreman patch <name> | git apply`, or commit there and merge);
- `--isolate copy`: a copy of the folder (uncommitted changes included); `foreman patch <name>` gives its diff;
- `--on-conflict isolate`: isolate only when it would clash (config `conflict.isolate` says how).
The report flags any file written outside the run's writable folders.

## Permissions and approvals

What an agent may do is decided by one approval chain for every platform (config `approval.chain`, or `--approve` per run): approvers in order, each allows, denies or passes on.
- `rules`: config `approval.allow` / `approval.deny` (`cmd:<glob>`, `edit:<glob>`, `fetch:<glob>`; the default deny list catches `git push`, `sudo`, `rm -rf /` and the like — glob patterns, not a sandbox), reads pass, edits inside the writable folders pass; anything else is passed on.
- `auto`: the clear cases like `rules`; in the middle of a chain it passes the rest on, last in the chain it allows the rest within the platform's sandbox (never a command in a read-only run, unless the platform's sandbox is truly read-only). `allow` / `deny`: always.
- `model:<request>`: a model judges it — any platform, account or model you can name (`model:sol`, `model:grok`, `model:anthropic api opus 中`).
- `host`: you decide. The request shows in the run's live output and in `foreman approvals`; review it yourself or with your own subagent, then `foreman approve <name> <id|all> [--always]` or `foreman deny <name> <id|all> [reason]`. The user can answer the same way. Unanswered after `approval.timeout_seconds` → `on_timeout` (deny).
Read-only limits writing, not the network: in read and write mode alike the sandboxes let commands reach any host (curl, wget -O-, dig... write nothing), except agy write runs with an approval chain (over ACP), whose sandbox stays offline because ACP can't open it.

Example: `--approve rules,model:sol,host`. The default chain `auto` intercepts nothing (each platform's own sandbox, as before). agy and Cursor are asked over ACP, Claude Code over its host permission prompts, Codex over its app-server (every command runs inside its sandbox, Codex's own or on macOS under `auto` Foreman's, so the deny rules apply only to requests to leave it; `auto` never allows those); Grok has no interface foreman can answer, so it runs under its own sandbox and the report says so. When an agent says it needs something outside its permissions, it asks through this chain; decide it there rather than widening the run.

## Settings: change them by conversation, never by editing this skill

Everything foreman does is configured, not written here: routing, accounts, approvals, sharing, conflicts, timeouts, cache TTL, prices. Settings are layered: defaults.json < global (`~/.config/foreman/config.json`) < project (`.foreman/config.json` in the repository or folder the run works in) < a run's flags. Add `--project` to any setting command when the user means "here / in this project / for this repo"; otherwise it is global. "Restore default" removes the user's value at that layer.

| The user says | Run |
|---|---|
| "列出配置 / 现在怎么配置的" | `foreman config list` (each value and its layer), `foreman config <key>` for one |
| "超难用 astra 超高，然后 agy neon 超高" | `foreman tier set ultra "astra 超高, agy neon 超高"` (`,` / `然后` = next priority, `=` / `或` = same priority: shared per task) |
| "中等再加上 cursor opus" / "级别恢复默认" | `foreman tier add medium "cursor opus"` / `foreman tier reset [tier]` |
| "审批用 auto，然后自己的 opus" / "审批用自己的 sonnet" | `foreman approval set "auto, 自己的 opus"` / `foreman approval set "自己的 sonnet"` |
| "审批恢复默认" | `foreman approval reset` |
| "它的问题先问 gemini，再问你" / "问题你来答" / "别让它问" | `foreman consult set "agy neon 高, 你来"` / `foreman consult reset` / `foreman consult set none` |
| "删除 agy d 账户" / "优先用 c" / "c 和 d 均衡" | `foreman account remove agy d` / `foreman account order agy c,main` / `foreman account priority agy c 2` + `... d 2` |
| "暂时不用 X" / "X 额度有了" | `foreman pause X` / `foreman clear X` |
| "清理模型缓存 / 刷新 agy c 的模型" | `foreman refresh` / `foreman refresh agy c` (model lists are per account, cached 1 h; a family without a version is always that account's newest) |
| any other setting ("缓存改成 30 分钟", "冲突时排队", "默认超时 1 小时") | `foreman config <dotted.key> <value>` (find the key with `foreman config list`), `foreman config --unset <key>` to restore |

## Keep tasks small

One clear goal per run, scoped to named files or a folder. Split big jobs into several runs, which also spreads them across agents. Don't send one task to several agents unless the user wants a comparison.

## Context and questions: work with it like your own subagent

- **Context:** it receives the task and applicable project rules. When it needs what you know from this conversation (decisions, findings, the user's wishes), write that to a file and pass `--context <file>` (repeatable): it goes before the task, like forking your context into a subagent.
- **Questions:** every brief tells the agent to stop and end with `QUESTION: ...` when it needs a decision or information it can't find. Who answers is a chain (config `consult.chain`, `foreman consult set "..."`, or `--consult` per run): `model:<request>` answers at once (e.g. `--consult "agy d neon 高, 你来"`), `host` (default) or `self[:model]` pauses the run with exit **9** and the question in the report. Then answer it: from what you know, after asking the user, or after talking it over with your own subagent (`self:opus`) or another agent (`foreman run --use ... --mode read`), and continue with `foreman send <name> "<answer>"`. `--consult none` tells it not to ask.

## Writing the brief

The agent starts with zero context. Give it: the goal and what "done" means; absolute paths, commands, constraints; what is already known or ruled out; what to return ("end with what you changed and the test output", "file:line for each finding").

## After it returns

The report is a claim, not proof. Look at the diff, run the tests or spot-check the file:line references you rely on. If it fell short, `foreman send <name>` first, then a higher tier. Tell the user which platform, account and model did the work.
