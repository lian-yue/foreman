# foreman

<a href="https://skills.sh/lian-yue/foreman"><img alt="skills.sh" src="https://skills.sh/b/lian-yue/foreman?style=for-the-badge" height="28"></a>

[中文说明](README.zh-CN.md)

Foreman lets a host agent delegate tasks across providers, hold a discussion, review a decision or carry a task through staged delivery. It is an [Agent Skills](https://agentskills.io) skill with a small Python CLI (Python 3.9+, standard library only for the CLI platforms), for Linux, macOS and Windows. Install it any of these ways (see [Install](#install)):

- with one command through the skills CLI of [skills.sh](https://skills.sh);
- tell your agent "Install https://github.com/lian-yue/foreman for me" and let it install itself;
- run `install.py` from a clone;
- or copy the skill folder by hand.

| Platform | CLI | Accounts kept apart by |
| --- | --- | --- |
| Codex | `codex` | `CODEX_HOME` |
| Claude Code | `claude` | `CLAUDE_CONFIG_DIR` |
| Google Antigravity | `agy` | a HOME of its own (own keychain on macOS) |
| Grok Build | `grok` | `GROK_HOME` |
| Cursor (renamed Grok Build) | `cursor-agent` | a HOME of its own, file credential store |
| OpenAI / Anthropic / Gemini / xAI APIs, any OpenAI-compatible endpoint | — | one key per account, optional base URL |

Grok and Cursor are supported but turned off by default (`platforms.<name>.enabled`).


## Relay: Dot and other agents

Three one-liners (or say them to an agent with the skill):

```
foreman relay deploy p2                          # 帮我把中继安装到 p2: installs the relay, prints the credential
foreman relay connect CREDENTIAL                 # 以发送端接入 CREDENTIAL: this machine sends tasks
foreman relay connect CREDENTIAL dot work        # 订阅 CREDENTIAL 作为 dot 账号 work: resident receiver
```

`dot` (also `chatgpt dot`, `openai dot`, `gpt dot`) is then a platform like the others: `foreman run --use "dot astra 高" "task"`
streams the receiver's output; `--async` returns the task and conversation IDs at once; `foreman send NAME` continues the
conversation; `foreman relay status|tail|cancel TASK_ID`. The relay is plain HTTP on one port with Oblivious HTTP (RFC 9458,
HPKE RFC 9180) encryption and RFC 9421 Ed25519 signatures; one shared credential, no certificates. Any agent can be a receiver
platform through config alone. See [Relay](docs/relay.md).

## Cloud machines: Ubuntu, Windows, macOS

```
foreman cloud key                                # store a Cursor user API key
foreman cloud add ubuntu --platform ubuntu       # open a machine (any name, any number)
foreman cloud run ubuntu 'go test ./...'         # its own output, errors and exit code
```

The machines are kept and reused. Any foreman command keeps the unused ones alive in the background, without installing anything
in the operating system, and one that was cleaned up is opened again when needed. See [Cloud machines](docs/cloud.md).

## What it does

- **Routing by difficulty.** Four tiers (low, medium, high, ultra); each is a list of provider + model + effort entries with an integer `priority` (0 = off). Lower priorities are tried first; candidates with the same priority share the work per task, and a conversation stays where it started.
- **Several accounts per platform**, ordered (first = default) or sharing work. Requests name them by name or email, fuzzily: `agy c`, `agy alex.smith`. foreman reads the signed-in email where the platform keeps it and warns about two accounts that are the same sign-in.
- **Newest models by themselves.** A model given without a version resolves to the family's newest in the platform's own model list. Own models need no platform name (`sol`, `opus`, `neon`, `grok`); another vendor's model on a platform needs the platform (`cursor grok`, `agy opus`).
- **Quota-aware fallback.** Out of quota → cooldown until the reset + 1 minute (or default hours) and the next candidate; a 429 with a short wait is waited out. Model lists, quota, sign-in state and cooldowns share one status cache: an entry is reused until `min(checked + TTL, reset + 1 min)` (TTL 1 h by default), then checked again, so quotas that come back early are noticed.
- **API balances.** State a balance once; every call's estimated cost is subtracted and the API stops below the reserve. APIs run only when asked for or routed to in config.
- **Conversations like subagents.** `send` continues the same agent conversation; `show` prints every turn's request, steps and answer; `watch` follows a run live.
- **Parallel work kept apart by plan.** Each writing run records its write scope (`--writes`, else its folder; temp folders always writable). Overlap is allowed by default (the plan keeps tasks apart) and noted; `--on-conflict refuse|wait|isolate` refuses, queues, or runs it in its own git worktree/branch or a copy (`--isolate`), with `foreman patch` for its diff.
- **Read-only work.** `--mode read` for audits, reviews, research, questions, planning: no project file changes on any platform. Temp folders and caches (system, application, tool or project) stay writable, so tests and headless Chrome run (Grok's sandbox allows only the temp folders); `--writes 'reports/**'` (globs) adds places; edits elsewhere are refused. Reviewers and supervisors follow the same rule.
- **One approval chain for every platform.** `rules`, `auto`, `allow`/`deny`, `model:<any model>` and `host` (you or the dispatching agent, via `foreman approvals / approve / deny`), in the order you configure. agy and Cursor are asked over ACP, Claude Code over its host permission prompts, Codex over its app-server (commands stay in its sandbox; only requests to leave it are asked, and `auto` never allows those); Grok runs under its own sandbox.
- **Knows its host.** The platform foreman runs inside, signed in as its own account (desktop app or CLI alike), is "self": a request for it (`opus` inside Claude Code, `sol` inside Codex) goes to the host's own subagent. Only another account of that platform (`claude work`) or another platform runs through foreman.
- **Context and questions, like a subagent.** `--context <file>` hands it what you know (a summary, decisions, findings). When it needs a decision it ends with `QUESTION: ...`; a chain you set (`consult set`, `--consult`) answers: another model at once, or the dispatching agent (the run pauses, exit 9, and continues with `foreman send`), who may first talk it over with the user, its own subagent or other agents.
- **Messages while it runs.** `foreman send <name>` on a running task: by default at its next point (Codex: inside the current turn; others: right after the current turn, same conversation), or `--now` to interrupt the current turn and take it at once.
- **Live output.** While a task runs, its steps (tools run, what the agent says, errors) stream to stderr, so a terminal or an agent host's command panel shows them as they happen.

## Requirements

- Python 3.9 or newer (`python3`; on Windows `py` or `python`). The CLI platforms need nothing else from Python.
- The agent CLIs you want to hand work to, installed and signed in as usual: `codex`, `claude`, `agy` (and `grok`, `cursor-agent` if you turn them on). Each is optional; foreman skips what is missing.
- `git` for change reports and `--isolate worktree|copy`.
- Only for the OpenAI and Anthropic APIs: their Python SDKs in foreman's own venv (see [First-time setup](#first-time-setup)). The Gemini API needs none.

## Install

### Install with an agent

Tell your coding agent (Claude Code, Codex, Antigravity and others):

```text
Install https://github.com/lian-yue/foreman for me
```

An agent reading this should install it as follows:

1. **Pick the scope.** If the user does not say, install for the current user so every project can use it; if the user asks for the current project only, install into the project.
2. **With Node.js available, use the skills CLI.** Set `-a` to your own agent ID (such as `claude-code` or `codex`); drop `-g` to install into the project:

   ```sh
   npx skills add https://github.com/lian-yue/foreman --skill foreman -a claude-code -g -y
   ```

3. **Without Node.js, install from a clone.** Clone the repository to a place that stays (the skill runs its scripts from there), then link it in with `install.py` (below); or copy the whole `skills/foreman` folder into your skills folder.
4. **Check and report.** Confirm the target folder contains `SKILL.md` and `scripts/foreman.py`, run `python3 <that folder>/scripts/foreman.py status`, and tell the user where it was installed, whether the agent needs a restart, which platforms are ready, and how to use it (see [Usage](#usage)).

Installing runs none of the skill's code. Using it runs `scripts/foreman.py` on your machine, which starts the agent CLIs you route work to.

### skills CLI

Install it with the [skills CLI](https://github.com/vercel-labs/skills) ([skills.sh](https://skills.sh)):

```sh
npx skills add lian-yue/foreman --skill foreman
```

Common options:

| Option | Effect |
| --- | --- |
| `-l`, `--list` | List the skills in the repository without installing |
| `-g`, `--global` | Install for your user instead of the current project |
| `-a`, `--agent <agent>` | Target a specific agent, for example `claude-code` or `codex` |
| `--copy` | Copy the files instead of symlinking them into the agent folder |
| `-y`, `--yes` | Skip the prompts |

After installing:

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

From a clone, `install.py` links (or copies) `skills/foreman` into the skills folder of every agent it finds:

```sh
git clone https://github.com/lian-yue/foreman ~/foreman
python3 ~/foreman/install.py
```

| Agent | Skills folder |
| --- | --- |
| Claude Code | `~/.claude/skills/` |
| Codex | `~/.codex/skills/` (or `$CODEX_HOME/skills/`) |
| Grok Build | `~/.grok/skills/` (or `$GROK_HOME/skills/`) |
| Antigravity and other Agent Skills hosts | `~/.agents/skills/` |

| Option | Effect |
| --- | --- |
| `--agents claude,codex` | Only these (`claude`, `codex`, `grok`, `agents`); default: every one found |
| `--copy` | Copy instead of linking (Windows without symlink rights) |
| `--force` | Replace an existing skill of the same name (otherwise it is left alone) |
| `--name <name>` | Install under another folder name |
| `--dry-run` | Show what it would do |

With links, `git -C ~/foreman pull` updates every agent at once.

### Manual install

Copy the whole `skills/foreman` folder into your agent's skills folder (for example `~/.claude/skills/foreman`).

### Agents that do not load skills automatically

The skill is a `SKILL.md` and a Python script, so any agent that can read files and run commands can use it. Put `skills/foreman` where it can read it and say:

```text
Read skills/foreman/SKILL.md and use foreman to hand this task to another agent.
```

### Uninstall

Remove the skill folder (or `npx skills remove foreman`). foreman's own data stays until you delete it: settings in `~/.config/foreman/`, data in `~/.local/share/foreman/` (keys, balances, conversations, extra-account sign-ins), the cache in `~/Library/Caches/foreman` or `~/.cache/foreman`.

## First-time setup

Run the CLI as `python3 <skills folder>/foreman/scripts/foreman.py` (below `foreman`; an alias or a link in `~/.local/bin` is handy).

1. **See what is ready:** `foreman status --quota` lists every platform, its accounts, sign-in, quota and anything blocking it.
2. **The default accounts** are each CLI's own sign-in, used as they are: sign in to `codex`, `claude`, `agy` the usual way if you haven't.
3. **More accounts of a platform** (optional): `foreman account add agy b`, then `foreman account login agy b` in a terminal and sign in with that account (on a machine without a browser the CLI prints a link: open it on any computer, then paste the code back). `foreman account label agy b` records its email; `foreman status` and `foreman account list` show each account's subscription (Codex, Claude Code and agy report it; `foreman account plan <platform> <name> <plan>` sets one where the platform doesn't); `foreman status` warns if two accounts are the same sign-in.
4. **APIs** (optional, used only when asked for): pipe each key in, never on the command line: `echo "$KEY" | foreman key openai-api` (optionally `--base-url` for a gateway or compatible endpoint). For the OpenAI and Anthropic APIs create the SDK venv once:

   ```sh
   python3 -m venv ~/.local/share/foreman/venv && ~/.local/share/foreman/venv/bin/pip install anthropic openai
   ```

   State a balance if you want spending tracked: `foreman balance openai-api 50`.
5. **Coming from the earlier foreman** (`~/.claude/foreman`): `foreman migrate` imports its extra agy accounts (their sign-ins stay where they are), API keys and balances, without changing the old setup.

## Usage

Ask your agent in plain language, for example:

- "Use foreman to fix the failing test in `pkg/x`." (difficulty chosen by the agent, routed by the tier table)
- "用 agy c neon 高 review `pkg/y` for races, read-only."
- "Hand this to sol 超高; it may only write `internal/cache`."
- "Audit `./server` read-only with foreman; it may write reports under `.cache/`."
- "Ask cursor opus… / gemini api carbon… / anthropic api opus…" (APIs only when you ask)
- "How much quota is left?" · "What did agy c do in the last 24 hours?" · "Pause agy b." · "b has quota again."
- "Approvals: auto, then your own opus." · "For this project use astra for the hardest tier." · "Restore the default routing."

The agent maps these to foreman commands (SKILL.md has the table). Directly:

```sh
foreman run --tier medium -C /abs/repo "fix the failing test in pkg/x; end with the diff summary and test output"
foreman run --use "agy c neon 高" --mode read "review pkg/y for races"
foreman run --use "sol 超高" --writes internal/cache "..."
foreman send <name> "also add a regression test";  foreman show <name>;  foreman watch <name> -f
foreman status --quota;  foreman status "gemini c 那个账号";  foreman usage --days 7 --by account,model
foreman config list;  foreman tier set ultra "astra 超高, agy neon 超高";  foreman approval set "auto, 自己的 opus"
foreman account add agy d;  foreman account order agy c,main;  foreman pause agy/b;  foreman clear agy/b
```

## Independent capabilities and automatic tasks

### Concurrency and batch queries

Before acting, the host states its interpretation of the goal, key constraints and next action. Share this summary with the live conversation using `--understanding`. Automatic planning reports its understanding before execution. Independent reads and edits with disjoint declared write scopes can share a parallel group. Dependent milestones consume the group's completed results.

Each activity type defaults to eight concurrent workers. Inspect the effective limits with `foreman concurrency`. Set `foreman concurrency subagent=16` for the current host conversation or `foreman send NAME --concurrency approval=16` for a named task and its descendants. Standalone CLI hosts can supply a stable `FOREMAN_AGENT_SCOPE`. Change `foreman config concurrency.subagent 16` for a saved default. Quorum settings remain independent.

`account list` and `status` use fresh observations and fill missing or expired login, plan and quota fields in parallel. Use `--login`, `--plan` or `--quota` for specific fields, `--cached` for an offline view, and `--refresh` to force the selected checks. Account probes share a 30-second deadline.

Metadata and decision caches expire within one hour, or earlier at a known reset plus one minute. Native quota updates, quota warnings, authentication changes and model rejections affect the corresponding account. Normal usage triggers an earlier quota check when at least ten minutes have passed and either 20 million input plus output tokens or 32 successful calls have accumulated. See `quota_recheck`. Concurrent metadata probes share work; repeated signals and temporary failures have a short backoff. Approval reuse follows the current authorization, and directory reviews track purpose markers and evidence documents. Usage ledgers remain available independently of cache expiry.

### Plans, quota windows and remaining tokens

`foreman status --quota` and `--json` show the windows actually supplied by each account. Codex reads app-server metadata with a dated local fallback, Claude Code uses the structured `get_usage` control when available, and Antigravity uses `/usage`. An API account can carry a custom plan label with `foreman account plan openai-api main "Monthly credits"` and a stated balance with `foreman balance openai-api 50`.

Metered runs and explicit quota probes sample after the status TTL. Subscription estimates compare Foreman input plus output to percentage changes for the same account, pool and reset window. Defaults require two measured intervals of at least two percentage points each. The range accounts for percentage rounding. Outside activity or a change in model, caching or effort can shift it. Insufficient evidence leaves the estimate empty. API estimates use recent per-model input, cache and output mixes and configured prices to show tokens for the entire stated balance and the amount above reserve. The default lookback is 30 days. See `foreman config quota_estimates`, `foreman usage --hours 5` and `foreman usage --days 7`.

`foreman audit --kind scratch` records the directory entries, document names, lengths and evidence digest seen by the review, together with the votes. Document bodies stay in their original files. Use `--kind discussion` for the outcome and final ballots and `--kind stage` for the basis of direct or discussed execution, its executor and mode. An uncertain directory remains read-only.

Foreman validates roadmap and stage proposals before voting. It accepts a complete JSON object surrounded by explanatory text or Markdown fences when its fields satisfy the current role. Conflicting valid permission answers pass to the next approver. Resumed Codex conversations record usage for the turns Foreman actually starts. The cache percentage is cached input divided by total input.

Carry agreed requirements from the host conversation into a task by topic, e.g. `foreman do --name report --requirement 'audience=product managers' --requirement 'format=CSV' 'Prepare the report'`. Revise just the format with `foreman send report --requirement 'format=PDF'`, or withdraw it with `--requirement 'format='`. The latest confirmation on the task's branch applies to its workers and reviewers. Proposals stay in ordinary conversation. New conversations receive the effective requirements; resumable provider threads receive changes, and stateless calls retain a stable prefix. Inspect reported input and cached tokens with `foreman usage --json`.

Use `run` for one assignment, `discuss` for a choice, `plan` for an outline, `review` for a scored judgment, or `do` to combine them. A document, research question and software change can use different stages. A `do` run starts with the owner's objective, constraints and milestones. Members choose the approach and executor for the current milestone using actual results from earlier stages. A settled step can go directly to execution. The last review checks the original deliverable.

```sh
foreman discuss "Choose an outline for the field report"
foreman plan --rules "Write for a general audience" "Prepare the field report"
foreman do --mode read "Compare the two proposals against the agreed requirements"
foreman review "Does the revised introduction explain the target audience?"
foreman show NAME --dialogue
foreman watch NAME --dialogue -f
foreman watch NAME --json --after 0 -f
```

A discussion starts from one supplied or chair-written draft. Members review it independently and give reasons and concrete revisions. The chair can incorporate compatible revisions in the next round. In `do`, a milestone settled by an existing API, framework or confirmed decision can go straight to execution. For an open milestone the chair checks prior results. A material disagreement or multiple viable directions trigger independent read-only proposals from at least two vendors and two models in the planning panel. Their authors see the alternatives together during screening and discussion. The agreed brief can select one or combine compatible parts. If diversity is unavailable or the decision remains unresolved, execution of that milestone stops.

When a task waits, use the identifier printed with the request. Answer a worker question with `send NAME "answer"`, a host question listed by `questions` with `reply ID "answer"`, and a tool permission listed by `approvals` with `approve NAME ID` or `deny NAME ID`.

The event stream contains the initial request, selected members, public messages, stage decisions and final answers. JSON events carry a parent, member, root task and resumable cursor. A host with a native subagent launcher can start a coordinating command with `--native`, follow dispatch events and run `foreman work TICKET` inside a native subagent. Each ticket can be claimed once. Unclaimed work falls back to the local runner. The terminal and desktop use the same event protocol. Steer a live workflow with `foreman send NAME "additional requirement"` and use `--now` for an immediate interruption of an active worker. The host controls the placement of its subagent view. See the [Claude Code](https://code.claude.com/docs/en/sub-agents), [Codex](https://developers.openai.com/codex/subagents/) and [Antigravity](https://antigravity.google/docs/subagents) subagent guides.

The host changes policy using ordinary configuration commands. `foreman config reviews.approval.max_members 3 --project` sets a project override; `foreman config --unset reviews.approval.max_members --project` restores the lower layer. See `foreman config panels`, `reviews`, `context`, `scratch`, `display`, `supervise` and `workflow` for the effective settings. For a scored approval chain use `foreman approval set "rules,review:approval,host"`. A cached directory classification normally lasts one hour. Command approvals apply once by default; set `approval.cache_minutes` to reuse identical requests within the same task and policy. Read judgments with `foreman audit` and make an exact correction using `foreman audit fix ID yes|no`.

## Settings and data

`skills/foreman/SKILL.md` is what the agent reads; behaviour lives in settings, layered: [defaults.json](skills/foreman/defaults.json) < global `~/.config/foreman/config.json` < project `.foreman/config.json` (from the run's folder upward) < the run's flags. `foreman config list` shows every value and its layer; `config`, `tier`, `approval` change them (`--project` for the project layer), `--unset` / `reset` restores the layer below. Other data: keys, balances, sessions and extra-account sign-ins in `~/.local/share/foreman/`; the status cache in the user cache folder (`~/Library/Caches/foreman`, `~/.cache/foreman`). `FOREMAN_HOME` puts all three under one folder. `foreman migrate` imports the previous `~/.claude/foreman` setup without changing it.

Extra accounts share, as far as they safely can, the platform's main setup (config, plugins, skills, rules, MCP servers) through links; an account's sign-in and its conversations are always its own. `share_main_setup` (default true) or `foreman account share <platform> <name> off` gives an account a fully separate folder instead.

## Known limits

Read-only shell writes depend on native isolation. Codex can mount recognised concrete cache directories within its read-only profile. Exclusion globs restrict access inside those roots. On macOS, Codex runs under the default `auto` approval use Foreman's own write-limiting sandbox instead, so that Chrome can start (`sandbox.chrome`, on by default): the cache folders in `sandbox.caches` and `scratch.places` are writable, project files are not. It is looser than Codex's own sandbox in what it leaves readable and reachable (system services, and Codex's state folder is writable apart from its settings), and Chrome runs with `--no-sandbox` inside it. Without an enforcing read-only shell sandbox Foreman permits commands that write nothing, or only temp folders and caches; what the text cannot tell (a test run, Chrome) one model judges. Reviewers follow the same rule. File edits go through their own permission checks.

- agy and Cursor take the prompt as a command-line argument: very long briefs can hit the OS argument limit (the run then moves on to the next candidate), and local users can see the prompt in `ps`. Pass long material as files the agent reads.
- "Files changed" is the repository's `git status` before and after: parallel runs in one repository see each other's edits.
- An API agent run gets its key in its environment (the vendor CLI needs it there); a command the agent runs could print it.
- Shared files (the per-platform whitelist) are the main setup's own files: a CLI that rewrites its settings changes them for every sharing account. Use `account share ... off` for an account that must not.
- agy write runs with an approval chain go over ACP, where its terminal sandbox has no network (ACP can't pass the `read_url` grant that opens it). Every other run, read-only or writing, may use the network.
- Same machine, same network: platforms can still see that accounts share a device and an IP; separating files does not change that.

## Layout

`scripts/foreman.py` (commands) on top of `scripts/fm/`: `store` (layered settings, files, locking), `status` (TTL cache, cooldowns), `providers` (per-platform accounts, identity, models, quota, account folders), `catalog` (per-account model lists), `models` (id → vendor/family/version, resolution), `request` (free text → provider/accounts/model/effort, account selector, host detection), `accounts`, `routing` (candidates, availability, balancing), `run` (attempts, fallback, transcripts, reports), `backends` (per-CLI command and output parsing), `approval` (the approval chain, writable places, read-only rules), `scratch` (which folders are caches), `shell_effects` (what a command writes, read from its text), `seatbelt` (foreman's macOS sandbox for Codex, where Chrome starts), `acp` (agy and Cursor over the Agent Client Protocol), `claude_host` (Claude Code host permission prompts), `codex_server` (Codex app-server), `workspace` (write scopes, conflict policy, worktree / copy isolation, patches), `apis` + `api_call.py` (keys, balances, one-shot calls), `errors` (quota / 429 / reset times), `panel`, `roles`, `supervise`, `workflow` (discussions, reviews, supervision, staged delivery), `relay_*` ([relay](docs/relay.md)), `cloud` ([cloud machines](docs/cloud.md)).

Tests: `python3 -m unittest discover -s tests` (they start no real agent; the cloud, relay and protocol tests use local stand-ins).

## License

[Apache-2.0](LICENSE)
