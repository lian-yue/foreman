# foreman

[中文](README.zh-CN.md)

foreman lets a coding agent hand tasks to other coding agents the way it hands them to its own subagents, and get one clean report back. It is an [Agent Skills](https://agentskills.io) skill with a small Python CLI (Python 3.9+, standard library only for the CLI platforms), for Linux, macOS and Windows.

| Platform | CLI | Accounts kept apart by |
| --- | --- | --- |
| Codex | `codex` | `CODEX_HOME` |
| Claude Code | `claude` | `CLAUDE_CONFIG_DIR` |
| Google Antigravity | `agy` | a HOME of its own (own keychain on macOS) |
| Grok Build | `grok` | `GROK_HOME` |
| Cursor | `cursor-agent` | a HOME of its own, file credential store |
| OpenAI / Anthropic / Gemini / xAI APIs, any OpenAI-compatible endpoint | — | one key per account, optional base URL |

Grok and Cursor are supported but turned off by default (`platforms.<name>.enabled`).

## What it does

- **Routing by difficulty.** Four tiers (low, medium, high, ultra); each is a list of provider + model + effort entries with an integer `priority` (0 = off). Lower priorities are tried first; candidates with the same priority share the work per task, and a conversation stays where it started.
- **Several accounts per platform**, ordered (first = default) or sharing work. Requests name them by name or email, fuzzily: `agy c`, `agy alex.smith`. foreman reads the signed-in email where the platform keeps it and warns about two accounts that are the same sign-in.
- **Newest models by themselves.** A model given without a version resolves to the family's newest in the platform's own model list. Own models need no platform name (`sol`, `opus`, `neon`, `grok`); another vendor's model on a platform needs the platform (`cursor grok`, `agy opus`).
- **Quota-aware fallback.** Out of quota → cooldown until the reset + 1 minute (or default hours) and the next candidate; a 429 with a short wait is waited out. Model lists, quota, sign-in state and cooldowns share one status cache: an entry is reused until `min(checked + TTL, reset + 1 min)` (TTL 1 h by default), then checked again, so quotas that come back early are noticed.
- **API balances.** State a balance once; every call's estimated cost is subtracted and the API stops below the reserve. APIs run only when asked for or routed to in config.
- **Conversations like subagents.** `send` continues the same agent conversation; `show` prints every turn's request, steps and answer; `watch` follows a run live.
- **Parallel work kept apart by plan.** Each writing run records its write scope (`--writes`, else its folder; temp folders always writable). Overlap is allowed by default (the plan keeps tasks apart) and noted; `--on-conflict refuse|wait|isolate` refuses, queues, or runs it in its own git worktree/branch or a copy (`--isolate`), with `foreman patch` for its diff.
- **Read-only work.** `--mode read` for audits, reviews, research, questions, planning: read-only on every platform; `--writes '**/.cache/**'` (globs) leaves a few places writable, temp folders always; edits elsewhere are refused.
- **One approval chain for every platform.** `rules`, `auto`, `allow`/`deny`, `model:<any model>` and `host` (you or the dispatching agent, via `foreman approvals / approve / deny`), in the order you configure. agy and Cursor are asked over ACP, Claude Code over its host permission prompts, Codex over its app-server; Grok runs under its own sandbox.
- **Knows its host.** The platform foreman runs inside, signed in as its own account (desktop app or CLI alike), is "self": a request for it (`opus` inside Claude Code, `sol` inside Codex) goes to the host's own subagent. Only another account of that platform (`claude work`) or another platform runs through foreman.
- **Live output.** While a task runs, its steps (tools run, what the agent says, errors) stream to stderr, so a terminal or an agent host's command panel shows them as they happen.

## Install

```sh
python3 install.py            # links skills/foreman into every agent found: ~/.claude/skills, ~/.codex/skills, ~/.grok/skills, ~/.agents/skills
python3 install.py --agents claude --copy
```

Or install it with the [skills CLI](https://skills.sh): `npx skills add lian-yue/foreman --skill foreman`, or copy `skills/foreman` into any agent's skills folder. An existing skill of the same name is not replaced without `--force`.

Extra accounts share, as far as they safely can, the platform's main setup (config, plugins, skills, rules, MCP servers) through links; an account's sign-in and its conversations are always its own. `share_main_setup` (default true) or `foreman account share <platform> <name> off` gives an account a fully separate folder instead.

## Minimal use

```sh
F="python3 skills/foreman/scripts/foreman.py"
$F run --tier medium -C /abs/repo "fix the failing test in pkg/x; end with the diff summary and test output"
$F run --use "agy c neon 高" --mode read "review pkg/y for races"
$F send <name> "also add a regression test";  $F show <name>
$F status --quota;  $F status agy c;  $F status alex.smith;  $F status "gemini c 那个账号";  $F usage --days 7 --by account,model;  $F usage agy --bucket hour --hours 48;  $F config tiers.medium;  $F config cache_ttl_minutes 30;  $F config --paths
$F tiers;  $F models agy;  $F sessions
$F account add agy d;  $F account login agy d;  $F account order agy c,main
echo "$KEY" | $F key openai-api work;  $F balance openai-api 50 --account work
$F pause cursor;  $F resume cursor;  $F clear agy/b
```

`skills/foreman/SKILL.md` is what the agent reads; behaviour lives in settings, layered: [defaults.json](skills/foreman/defaults.json) < global `~/.config/foreman/config.json` < project `.foreman/config.json` (from the run's folder upward) < the run's flags. `foreman config list` shows every value and its layer; `config`, `tier`, `approval` change them (`--project` for the project layer), `--unset` / `reset` restores the layer below. Other data: keys, balances, sessions and extra-account sign-ins in `~/.local/share/foreman/`; the status cache in the user cache folder (`~/Library/Caches/foreman`, `~/.cache/foreman`). `FOREMAN_HOME` puts all three under one folder. `foreman migrate` imports the previous `~/.claude/foreman` setup without changing it.

## Known limits

- agy and Cursor take the prompt as a command-line argument: very long briefs can hit the OS argument limit (the run then moves on to the next candidate), and local users can see the prompt in `ps`. Pass long material as files the agent reads.
- "Files changed" is the repository's `git status` before and after: parallel runs in one repository see each other's edits.
- An API agent run gets its key in its environment (the vendor CLI needs it there); a command the agent runs could print it.
- Shared files (the per-platform whitelist) are the main setup's own files: a CLI that rewrites its settings changes them for every sharing account. Use `account share ... off` for an account that must not.
- Same machine, same network: platforms can still see that accounts share a device and an IP; separating files does not change that.

## Layout

`scripts/foreman.py` (commands) on top of `scripts/fm/`: `store` (layered settings, files, locking), `status` (TTL cache, cooldowns), `providers` (per-platform accounts, identity, models, quota, account folders), `catalog` (per-account model lists), `models` (id → vendor/family/version, resolution), `request` (free text → provider/accounts/model/effort, account selector, host detection), `accounts`, `routing` (candidates, availability, balancing), `run` (attempts, fallback, transcripts, reports), `backends` (per-CLI command and output parsing), `approval` (the approval chain, writable places, read-only rules), `acp` (agy over the Agent Client Protocol), `claude_host` (Claude Code host permission prompts), `codex_server` (Codex app-server), `workspace` (write scopes, conflict policy, worktree / copy isolation, patches), `apis` + `api_call.py` (keys, balances, one-shot calls), `errors` (quota / 429 / reset times).

Tests: `python3 -m unittest discover -s tests` (decision logic only; they start no agent).

## License

Apache-2.0
