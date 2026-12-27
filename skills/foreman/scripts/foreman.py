#!/usr/bin/env python3
"""foreman: hand a task to a third-party coding agent (Codex, Claude Code, Antigravity, Grok, Cursor)
or an API, and get one clean report back, the way a subagent would return.

  run       run a task: by difficulty tier (routing) or on what a request names ("agy c neon 高")
  send      continue a conversation by name;  show: read it;  watch: follow its progress
  discuss   compare a draft and revisions; plan: agree on milestones; review: score a decision
  do        plan, execute and review the milestones; use run for a single assignment
  waiting   agent question: send NAME "answer"; host question: questions then reply ID "answer"
            tool permission: approvals then approve NAME ID or deny NAME ID
  resolve   turn a request into provider / accounts / model / effort (or "use your own subagent")
  status    providers, accounts, quota, cooldowns, balances, pauses (cached; --refresh checks now)
  usage     tokens and cost per provider / account / model over the last N hours
  config    every setting and where it comes from; set / unset your own; --paths
  models    model lists (cached);  refresh: forget the status cache so everything is checked again
  account   list / add / login / remove / order / priority / label
  key       store an API key (read from stdin);  balance: state an API balance
  pause / resume   stop / allow a provider, account or model;  clear: lift cooldowns / API blocks
  tiers     the routing table;  migrate: import the old ~/.claude/foreman setup
"""
import argparse
import json
import os
import re
import sys
import uuid
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fm import accounts, activity, apis, catalog, cloud, operations, parallel, readable, roles, routing, status, store, supervise, workspace  # noqa: E402
from fm import relay_cli, relay_client  # noqa: E402
from fm import request as req_mod  # noqa: E402
from fm import run as runner  # noqa: E402
from fm.providers import ACCOUNT_RE, MAIN, all_providers  # noqa: E402


def die(msg, code=2):
    print(f"foreman: {msg}", file=sys.stderr)
    sys.exit(code)


def setup():
    config = store.load_config()
    return config, all_providers(config)


def provider_or_die(providers, name):
    p = providers.get(name) or next((x for x in providers.values() if name in x.aliases), None)
    if not p:
        die(f"unknown provider '{name}' (known: {', '.join(providers)})")
    return p


# ---------------------------------------------------------------- run / send

def cmd_run(args):
    config, providers = setup()
    if args.name and any(p.kind == "relay" and args.name in (p.name, *p.aliases) for p in providers.values()):
        die(f"--name {args.name}: `foreman watch {args.name}` is that platform's watcher; pick another name")
    prompt = runner.read_prompt(args.prompt, args.prompt_file)
    if not prompt:
        die("no task given (pass text, pipe stdin, or use --prompt-file)")
    if args.role_input or args.context_input:
        if args.role_input and (args.mode != "read" or args.writes or args.add_dir or args.isolate):
            die("a review role requires a read-only run")
        envelope = json.loads(prompt)
        fixed, prompt = envelope["context"], envelope["request"]
        if args.role_input:
            args.approve, args.consult = "rules,deny", "none"
    else:
        fixed = readable.blocks(config, args.cd, args.rules, args.memory, prompt, args.requirement)
    for f in args.context or []:
        # What the dispatcher knows that the agent can't find in the folder: a summary of the
        # conversation, decisions, findings so far (like forking a subagent with context).
        try:
            text = Path(f).expanduser().read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            die(f"--context {f}: {e}")
        prompt = f"## Context from the dispatcher ({Path(f).name})\n\n{text.strip()}\n\n## Task\n\n{prompt}"
    efforts = config.get("efforts", ["medium", "high", "xhigh"])
    spec = None
    if args.model_version and not (args.use or args.agent):
        die("--model-version requires --use or --agent")
    if args.use or args.agent:
        spec = req_mod.parse(args.use or "", config, providers) if args.use else \
            {"provider": None, "accounts": [], "family": None, "version": None, "effort": None, "fast": False,
             "self": False, "api": False}
        if args.agent:
            spec["provider"] = provider_or_die(providers, args.agent).name
        if args.model:
            spec["family"] = args.model
        if args.model_version:
            spec["version"] = args.model_version
        if args.account:
            p = providers[spec["provider"]] if spec.get("provider") else None
            spec["accounts"] = accounts.match(config, p, args.account.split(",")) if p else []
            if p and not spec["accounts"]:
                die(f"no {p.name} account matches '{args.account}' (see `foreman account list {p.name}`)")
        p = providers[spec["provider"]] if spec.get("provider") else None
        if (args.role_input or args.context_input) and p:
            spec["self"] = False
        elif p and p.kind == "cli" and not spec.get("self"):
            names = spec["accounts"] or [n for n, _ in accounts.accounts(config, p)]
            names = [n for n in names if not req_mod.is_self(config, providers, p.name, n)]
            if not names:
                spec["self"] = True
            spec["accounts"] = names
        if spec.get("self"):
            print(json.dumps({"self": True, "model": spec.get("family"), "effort": args.effort or spec.get("effort")}))
            die("that names the platform this runs inside: use your own subagent instead", runner.EXIT_SELF)
        if not spec.get("provider"):
            die(f"'{args.use}' names no provider or model foreman knows; see `foreman resolve` / `foreman models`")
    effort = args.effort or (spec or {}).get("effort")
    if effort and effort not in efforts:
        die(f"effort {effort} is not allowed (allowed: {', '.join(efforts)})")

    if spec:
        p = providers[spec["provider"]]
        if not p.enabled:
            die(f"{p.name} is turned off; turn it on with `foreman config "
                f"{'platforms' if p.kind == 'cli' else 'apis'}.{p.name}.enabled true`", runner.EXIT_NONE)
        if p.kind == "api" and not args.user_asked:
            die(f"{p.name} is used only when the user asks for it; pass --user-asked once they have", runner.EXIT_NOT_ASKED)
        cands = routing.named_candidates(config, p, spec, effort or "high")
        if p.kind == "api" and not args.role_input:
            # The user asked for this API again: that lifts a quota block on the accounts asked for.
            keys = {c.key for c in cands}
            store.update_state(lambda st: [st.get("api_blocked", {}).pop(k) for k in list(st.get("api_blocked", {}))
                                           if k in keys])
        if args.exact_model:
            for c in cands:
                c.exact = True
        tier = None
    else:
        tier = routing.TIER_WORDS.get((args.tier or "medium").lower())
        if not tier:
            die(f"unknown tier '{args.tier}' (low / medium / high / ultra)")
        cands = routing.tier_candidates(config, providers, tier)
        if effort:
            for c in cands:
                c.effort = effort
    if args.exclude:
        # "不要用 X": X through the same selector (platform, vendor word, account, fuzzy) plus model families.
        words = [w for w in re.split(r"[,，\s]+", args.exclude) if w]
        families = set(req_mod.family_words(providers))
        fams = {w.lower() for w in words if w.lower() in families}
        rest = [w for w in words if w.lower() not in families]
        keys = {f"{p}/{a}" for p, a in req_mod.select(" ".join(rest), config, providers)} if rest else set()
        cands = [c for c in cands if c.key not in keys and c.model.lower() not in fams]
    if not cands:
        die("no candidate for this task (check `foreman tiers`, accounts and --exclude)", runner.EXIT_NONE)

    name = args.name or runner.unique_name(tier or spec["provider"].removesuffix("-api"))
    if args.name and runner.is_running(runner.load_sessions().get(args.name) or {}):
        die(f"'{args.name}' is still running; pick another name or wait for it (foreman watch {args.name} -f)")
    job = argparse.Namespace(mode=args.mode, cd=str(Path(args.cd).expanduser().resolve()), add_dir=args.add_dir,
                             image=args.image, schema=args.schema, resume=None, quiet=args.quiet,
                             oneshot=args.oneshot, files=args.file, approve=args.approve, writes=args.writes,
                             allow_rules=[], consult=consult_chain(args.consult) if args.consult else None,
                             timeout=args.timeout or (config.get("tier_timeout_seconds", {}).get(tier) if tier else
                                                      int(config.get("default_timeout_seconds", 1800))))
    job.background = args.background
    if job.background and not (spec and providers[spec["provider"]].kind == "relay"):
        die("--async is for relay platforms (e.g. foreman run --use dot --async ...)")
    if not Path(job.cd).is_dir():
        die(f"--cd {job.cd} is not a directory")
    job.fixed_context, job.role_input = fixed, args.role_input
    job.single_turn = args.single_turn
    job.allow_host_account = args.role_input or args.context_input
    job.role_history = envelope.get("history", []) if args.role_input or args.context_input else []
    job.run_name = name
    kind = (envelope.get("concurrency_kind") or parallel.role_kind(fixed.get("role", "work"))) if args.role_input else "subagent"
    if kind not in config["concurrency"]:
        die("unknown concurrency type")
    parallel.set_limits(config, args.concurrency, name)
    job.live_dialogue = config["display"]["live_dialogue"]
    job.supervise = config["supervise"]["enabled"] if args.supervise is None else args.supervise
    if args.mode == "read" and args.writes:
        # Read-only except some places (e.g. **/.cache/**): a writing sandbox, and every edit is checked
        # against those places (approvals), anything else refused.
        job.mode, job.read_only = "write", True
        # The agent has to know where it may write and how: some sandboxes (Codex read-only) let
        # the file-editing tool write there after approval, but never a shell redirection.
        prompt += ("\n\nThis is a read-only task: change no files, except that you may write in "
                   + ", ".join(args.writes) + ". Write those files with your file-editing tool, "
                   "not with shell commands (a shell write may be blocked by the sandbox).")
    if not args.quiet:
        print(f"started: {name}  (watch: foreman watch {name} · conversation: foreman show {name})",
              file=sys.stderr, flush=True)
    job.copy_ignore = (config.get("conflict") or {}).get("copy_ignore")
    note, err = workspace.acquire(config, job, name, args.on_conflict, args.isolate, job.timeout,
                                  lambda m: print(m, file=sys.stderr, flush=True))
    if err:
        die(err, workspace.EXIT_CONFLICT)
    from fm import consult as consult_mod
    if consult_mod.chain_of(config, job) != ["none"]:
        prompt = f"{prompt}\n\n{consult_mod.preamble(config, job)}"
    if not (args.role_input or args.context_input or args.understanding or args.oneshot or args.schema):
        prompt += ("\n\nBefore using tools or starting the work, give one short public progress message in your own words "
                   "stating the deliverable, applicable constraints and your first action. Keep the requested final answer format.")
    runner.note_session(name, approve=args.approve, writes=args.writes, cd=job.cd, add_dir=args.add_dir, consult=job.consult,
                        read_only=getattr(job, "read_only", False), home_folder=str(store.START[0].resolve()),
                        isolation=getattr(job, "isolation", None), fixed_context=fixed, role_input=args.role_input, single_turn=args.single_turn, allow_host_account=job.allow_host_account,
                        supervise=job.supervise, objective=prompt, confirmed_changes={}, delivered_context={},
                        role_schema=(args.schema or "") if args.role_input else "", concurrency_kind=kind, host_scope=parallel.host())
    try:
        with parallel.slot(config, name, kind, job.timeout), activity.live(name, not job.quiet and config["display"]["live_dialogue"]), roles.lifetime(job), supervise.monitor(config, providers, job):
            if args.understanding:
                activity.publish(name, "Understanding and next action", args.understanding)
            out, tried = runner.run_task(config, job, cands, prompt, name, quiet=args.quiet)
            activity.publish(name, "Status", out.kind if out else "No eligible candidate")
    finally:
        workspace.unlock(name)
    _notes(out, job, note)
    runner.report(out, tried, name, job, store.load_state())
    if args.out and out and out.res.final:
        Path(args.out).expanduser().write_text(out.res.final, encoding="utf-8")
    sys.exit(runner.exit_code(out))


def cmd_send(args):
    """Continue a conversation like SendMessage to a subagent: same provider, account, model,
    effort, folder and agent conversation."""
    config, providers = setup()
    from fm import inbox
    changes_to_limits = getattr(args, "concurrency", None)
    if changes_to_limits:
        if args.name not in runner.load_sessions():
            die(f"unknown conversation {args.name}")
        parallel.set_limits(config, changes_to_limits, args.name)
        if not args.prompt and not args.prompt_file and not args.requirement and not args.rules and not args.memory:
            print(json.dumps(parallel.limits(config, args.name)))
            return
    requested = readable.confirmations(args.requirement)
    message = runner.read_prompt(args.prompt, args.prompt_file)
    if not message and not requested:
        die("no message or confirmed requirement given")
    additions = {"rules": readable.inputs(args.rules), "memory": readable.inputs(args.memory)}
    # Serialize an owner's revision and its live notifications in the same order across senders.
    with store.locked():
        sessions = runner.load_sessions()
        rec = sessions.get(args.name)
        if not rec:
            die(f"no conversation named '{args.name}' (see `foreman sessions`)")
        composed = rec.get("kind") in ("do", "discuss", "plan", "review")
        if composed and not store.pid_alive(rec.get("activity_pid")):
            die(f"{args.name} has finished; start a new task with the follow-up brief")
        running = runner.is_running(rec)
        fixed = rec.setdefault("fixed_context", {})
        changes = readable.confirm(sessions, args.name, requested)
        if not message and not changes and not any(additions.values()):
            print("confirmed requirements are already current")
            return
        for key, values in additions.items():
            if values:
                fixed.setdefault(key, []).extend(values)
        if composed and message:
            fixed.setdefault("directions", []).append(message)
        effective = roles.fixed_context(argparse.Namespace(run_name=args.name, fixed_context=fixed), sessions)
        readable.render(config, effective, [], message, rec.get("model"))
        update = readable.requirement_text(changes, update=True)
        live_message = readable.render(config, additions, [], "\n\n".join(s for s in (update, message) if s))
        if running:
            rec["last_instruction"] = uuid.uuid4().hex
        if changes or running or composed or any(additions.values()):
            store.write_atomic(store.SESSIONS_FILE, json.dumps(sessions, indent=1, ensure_ascii=False))
        if running:
            inbox.put(args.name, live_message, now=args.now)
        if composed or changes:
            for child, state in sessions.items():
                if child == args.name or not runner.is_running(state):
                    continue
                if args.name not in readable.ancestry(sessions, state.get("parent")):
                    continue
                if state.get("role_input"):
                    if changes:
                        inbox.put(child, live_message + "\nRe-evaluate the pending question in its requested format.", now=args.now)
                else:
                    inbox.put(child, live_message, now=args.now)
    if composed:
        activity.publish(args.name, "Owner", live_message)
        print(f"received by {args.name}")
        return
    if running:
        print(f"sent to running '{args.name}' " + ("now (its current turn is interrupted)" if args.now else
              "for its next point (Codex: in the current turn; others: right after it)")
              + f"; follow it with foreman watch {args.name} -f")
        return
    p = provider_or_die(providers, rec["provider"])
    oneshot = rec.get("mode") == "oneshot"
    if not Path(rec["cd"]).is_dir():
        die(f"'{args.name}' worked in {rec['cd']}, which no longer exists")
    if rec.get("single_turn"):
        die(f"'{args.name}' gave a single answer and keeps no conversation; start a new run")
    if not oneshot and not rec.get("session"):
        die(f"'{args.name}' stopped before the agent opened a conversation; start a new run")
    prompt = message or "Continue under the updated requirements."
    cand = routing.Candidate(p, rec["account"], rec["model"], rec["effort"], (0, 0), exact=True)
    job = argparse.Namespace(mode=args.mode or rec.get("mode", "write"), cd=rec["cd"], add_dir=None, image=None,
                             schema=rec.get("role_schema") or None, resume="history" if oneshot else rec["session"], quiet=args.quiet,
                             oneshot=oneshot, files=args.file, timeout=args.timeout,
                             approve=args.approve or rec.get("approve"), writes=rec.get("writes"), allow_rules=[],
                             read_only=bool(rec.get("read_only")) and not args.mode,
                             consult=consult_chain(args.consult) if args.consult else rec.get("consult"))
    job.add_dir = rec.get("add_dir")
    job.background = args.background
    if job.background and p.kind != "relay":
        die("--async is for relay platforms")
    job.fixed_context, job.role_input = fixed, rec.get("role_input", False)
    job.allow_host_account = rec.get("allow_host_account", job.role_input)
    job.run_name = args.name
    job.live_dialogue = config["display"]["live_dialogue"]
    job.supervise = rec.get("supervise", config["supervise"]["enabled"]) if args.supervise is None else args.supervise
    if job.role_input and job.mode not in ("read", "oneshot"):
        die("a review conversation is read-only")
    if p.name == "grok" and job.mode != rec.get("mode", "write"):
        die(f"grok keeps a conversation's sandbox ({rec.get('mode')}); start a new run for --mode {job.mode}")
    note, err = workspace.acquire(config, job, args.name, args.on_conflict, None, job.timeout,
                                  lambda m: print(m, file=sys.stderr, flush=True))
    if err:
        die(err, workspace.EXIT_CONFLICT)
    try:
        with parallel.slot(config, args.name, rec.get("concurrency_kind", "subagent"), job.timeout), activity.live(args.name, not job.quiet and config["display"]["live_dialogue"]), roles.lifetime(job), supervise.monitor(config, providers, job):
            out, tried = runner.run_task(config, job, [cand], prompt, args.name, quiet=args.quiet, follow_up=True)
            activity.publish(args.name, "Status", out.kind if out else "No eligible candidate")
    finally:
        workspace.unlock(args.name)
    _notes(out, job, note)
    runner.report(out, tried, args.name, job, store.load_state())
    sys.exit(runner.exit_code(out))


def _notes(out, job, note):
    """Where it worked (isolation) and writes outside its writable folders, for the report."""
    if not out:
        return
    if note:
        out.cand.notes.append(note)
    if job.mode == "read" or getattr(job, "read_only", False):
        out.changed = [c for c in out.changed if not approval_writable(c, job)]
        if out.changed:
            out.cand.notes.append("READ-ONLY RUN CHANGED FILES (check them): " + ", ".join(out.changed[:20]))
        elif getattr(out, "tracked", False):
            out.cand.notes.append("read-only: git sees no change outside its writable places "
                                  "(ignored files and places outside the repository aren't seen)")
        else:
            out.cand.notes.append("read-only: changes can't be checked here (not a git repository)")
        return
    stray = workspace.outside_scope(job, out.changed) if out.changed else []
    if stray:
        out.cand.notes.append("WROTE OUTSIDE ITS WRITABLE FOLDERS: " + ", ".join(stray[:20]))


def approval_writable(change_line, job):
    from fm import approval, scratch
    path = change_line.split(" ", 1)[-1]
    top = workspace._git(job.cd, "rev-parse", "--show-toplevel")[1] or job.cd
    absolute = str(Path(top) / path)
    return approval._writable(absolute, job) or scratch.permits(store.load_config(job.cd), job, absolute)


def cmd_patch(args):
    rec = runner.load_sessions().get(args.name)
    if not rec or not rec.get("isolation"):
        die(f"'{args.name}' did not run isolated (no worktree or copy)")
    sys.stdout.write(workspace.patch(rec))


def cmd_show(args):
    """A conversation as text: every turn's request, the agent's steps and its answer."""
    rec = runner.load_sessions().get(args.name)
    path = runner.session_dir(args.name) / "transcript.md"
    if rec and (args.dialogue or not rec.get("provider")):
        activity.stream(args.name, rec.get("root") or args.name)
        return
    if not rec and not path.exists():
        die(f"no conversation named '{args.name}'")
    if rec:
        state = "RUNNING" if runner.is_running(rec) else "idle"
        print(f"<!-- {args.name}: {rec.get('provider')}/{rec.get('account')} · {rec.get('model')} · "
              f"{rec.get('effort')} · {rec.get('turns', 0)} turns · {state} · {rec.get('cd')} -->")
    if path.exists():
        print(path.read_text(encoding="utf-8", errors="replace"))
    if rec and runner.is_running(rec) and rec.get("run_dir"):
        live = Path(rec["run_dir"]) / "progress.log"
        print("\n## Turn in progress\n")
        print((Path(rec["run_dir"]) / "prompt.md").read_text(encoding="utf-8", errors="replace").strip() if (Path(rec["run_dir"]) / "prompt.md").exists() else "")
        if live.exists():
            print("\n```\n" + live.read_text(encoding="utf-8", errors="replace").strip() + "\n```")


def cmd_watch(args):
    import time
    platform = all_providers(store.load_config()).get(args.name)
    if platform is not None and platform.kind == "relay":
        # `foreman watch dot`: this side is a receiver of the relay platform; resident.
        # (`run --name` refuses a relay platform's name, so no conversation is shadowed here.)
        if not platform.enabled:
            die(f"{platform.name} is turned off; turn it on with `foreman config platforms.{platform.name}.enabled true`")
        try:
            sys.exit(platform.watch(args.account, args.models, args.timeout))
        except (RuntimeError, ValueError) as e:
            die(str(e))
        except KeyboardInterrupt:
            sys.exit(130)
    if args.account is not None or args.models is not None or args.timeout is not None:
        die("watch --account, --models and --timeout are for a relay platform's receiver (foreman watch dot)")
    rec = runner.load_sessions().get(args.name)
    if rec and (args.dialogue or args.json or args.after is not None or not rec.get("provider")):
        activity.stream(args.name, rec.get("root") or args.name, after=args.after or 0,
                        recent=None if args.after is not None else args.lines, follow=args.follow, raw=args.json)
        return
    if not rec or not rec.get("run_dir"):
        die(f"no live progress for '{args.name}'")
    running = runner.is_running(rec)
    print(f"{args.name}: {rec.get('provider')}/{rec.get('account')} / {rec.get('model')} / {rec.get('effort')} - "
          f"{'running' if running else 'finished'}", flush=True)
    run_dir, offset = rec["run_dir"], 0
    log = Path(run_dir) / "progress.log"
    if log.exists():
        sys.stdout.write("".join(log.read_text(encoding="utf-8", errors="replace").splitlines(True)[-args.lines:]))
        offset = log.stat().st_size
    try:
        while args.follow and running:
            time.sleep(1)
            rec = runner.load_sessions().get(args.name) or rec
            running = runner.is_running(rec)
            if rec.get("run_dir") != run_dir:
                run_dir, offset = rec["run_dir"], 0
                log = Path(run_dir) / "progress.log"
            if log.exists():
                with open(log, encoding="utf-8", errors="replace") as f:
                    f.seek(offset)
                    sys.stdout.write(f.read())
                    offset = f.tell()
                sys.stdout.flush()
    except KeyboardInterrupt:
        return


def cmd_sessions(args):
    s = runner.load_sessions()
    for name in sorted(s, key=lambda n: s[n]["last"], reverse=True)[:args.limit]:
        r = s[name]
        print(f"{name:<22} {r.get('provider', ''):<14} {r.get('account', ''):<8} {r.get('model', ''):<26} "
              f"turns {r.get('turns', 0):<3} last {r['last'][5:16]}  {'RUNNING  ' if runner.is_running(r) else ''}{r.get('cd', '')}")


# ---------------------------------------------------------------- resolve / status / models

def cmd_resolve(args):
    config, providers = setup()
    spec = req_mod.parse(" ".join(args.text), config, providers)
    p = providers.get(spec["provider"]) if spec["provider"] else None
    if p and not spec["self"]:
        family = spec["family"] or p.settings.get("default_model")
        try:
            spec["model"], spec["runs_at_effort"] = catalog.pick(config, p, family, spec["version"],
                                                                 spec["effort"] or "high", spec["fast"],
                                                                 account=(spec["accounts"] or [None])[0])
        except (LookupError, RuntimeError) as e:
            spec["model_error"] = str(e)[:300]
        spec["accounts_in_order"] = spec["accounts"] or [n for n, _ in accounts.accounts(config, p)]
    print(json.dumps(spec, indent=2, ensure_ascii=False))


def _fmt_quota(rows):
    if not rows:
        return "-"
    return "  ·  ".join(f"{r['label']} {r['left']:.0f}%" +
                       (f" (resets {store.parse_time(r['reset']).astimezone():%m-%d %H:%M})" if r.get("reset") else "")
                       for r in rows)


def _ago(stamp_text):
    t = store.parse_time(stamp_text)
    days = (store.now() - t).total_seconds() / 86400
    return f"{t:%m-%d %H:%M} ({days:.0f}d ago)" if days >= 1 else f"{t:%m-%d %H:%M}"


def account_state(config, state, p, name, rec, snapshot, host):
    """Everything known about one account, from the cache and state (a quota probe only with
    `probe`, and only where the platform has a free one)."""
    cand = routing.Candidate(p, name, p.settings.get("default_model") or "", "high", (0, 0))
    info = {"provider": p.name, "account": name, "email": rec.get("email"), "priority": accounts.priority(config, p, name),
            "share": p.shares(name) if p.kind == "cli" else None}
    key = cand.key
    cached = {field:snapshot.get(f"{field}|{key}", {}) for field in ("plan", "quota", "login")}
    info["checked"] = {field:entry["checked"] for field, entry in cached.items() if entry.get("checked")}
    info["stale"] = [field for field, entry in cached.items() if entry and not status.fresh(entry)]
    info["plan"], info["plan_set_by_you"] = account_plan(config, p, name, rec, snapshot=snapshot)
    info["quota"] = cached["quota"].get("value")
    info["paused"] = routing.paused(state, cand)
    info["self"] = p.kind == "cli" and req_mod.is_self(config, {p.name:p}, p.name, name, host or "unknown")
    if p.kind == "api":
        info["signed_in"] = bool(p.key(name))
        info["blocked"] = (state.get("api_blocked") or {}).get(cand.key)
        bal = apis.balance(state, p.name, name)
        info["balance"] = {"stated": bal[0], "spent": bal[1], "left": bal[2]} if bal else None
        info["spent_total"] = (state.get("api_spent_total") or {}).get(cand.key)
    elif p.kind == "relay":
        info["signed_in"] = p.online(name)            # a receiver serves the account right now
    else:
        info["signed_in"] = cached["login"].get("value")
    info["cooldowns"] = [{"scope": sc, "until": v["until"], "reason": v["reason"], "check_due": due}
                         for sc, v, due in status.cooldowns(cand.key, snapshot)]
    info["events"] = (state.get("events") or {}).get(cand.key, {})
    max_days = p.settings.get("login_max_days") if p.kind == "cli" else None
    login = info["events"].get("login")
    if login and max_days:
        info["login_due"] = store.stamp(store.parse_time(login["at"]) + timedelta(days=max_days))
    why = routing.unavailable(config, state, cand, snapshot=snapshot)
    if "login" in info["stale"] and (why is None or why == "not signed in"):
        why = "login not checked recently"
    info["ready"] = None if why in ("login unknown", "login not checked recently") and not info["self"] else not why and not info["self"]
    info["why_not"] = "this is you (use your own subagent)" if info["self"] else why
    return info


def account_plan(config, p, name, rec, snapshot=None, *, force=False):
    """(subscription, set_by_you): what the platform reports (cached by the TTL rule; "" = it
    doesn't tell), else what the user gave with `foreman account plan`."""
    if p.kind == "api":
        return (rec["plan"], True) if rec.get("plan") else ("API (pay as you go)", False)
    key = f"plan|{p.name}/{name}"
    def read_plan():
        previous, _ = status.get(key, include_stale=True)
        found = p.plan(name)
        if found and previous and found != previous:
            status.expire(f"quota|{p.name}/{name}", f"catalog|{p.name}/{name}", f"windows|{p.name}/{name}")
        return found
    found = (status.measured(key, config, read_plan, force=force) if snapshot is None
             else snapshot.get(key, {}).get("value"))
    if found:
        return found, False
    return rec.get("plan"), bool(rec.get("plan"))


def account_rows(config, providers, selected, quota=False, refresh=False, plans=False, login=False, *, cached=False):
    """Fill missing/expired requested fields for only the selected accounts, sharing one batch deadline."""
    if refresh and cached:
        raise ValueError("--cached and --refresh cannot be combined")
    requested = {key for key, enabled in (("login", login), ("plan", plans), ("quota", quota)) if enabled}
    requested = requested or {"login", "plan", "quota"}
    state, snapshot = store.load_state(), status.snapshot()
    host = req_mod.host_platform()
    jobs, placeholders, pending = [], [], []
    for p in providers.values():
        if not any(pn == p.name for pn, _ in selected):
            continue
        available = p.enabled and (p.kind != "cli" or p.installed())
        if not available:
            placeholders.append({"provider": p.name, "off": True} if not p.enabled else {"provider": p.name, "installed":False})
        for name, rec in accounts.accounts(config, p):
            if (p.name, name) not in selected:
                continue
            jobs.append((p, name, rec))
            if cached or not available or p.kind != "cli":
                continue
            due = {field for field in requested if refresh or
                   not status.fresh(snapshot.get(f"{field}|{p.name}/{name}", {}))}
            if due:
                pending.append((p, name, rec, due))

    def probe(item):
        p, name, rec, due = item
        cand = routing.Candidate(p, name, p.settings.get("default_model") or "", "high", (0, 0))
        try:
            if "login" in due:
                parallel.timeout(30)
                routing.signed_in(config, cand, force=refresh)
            if "plan" in due:
                parallel.timeout(30)
                account_plan(config, p, name, rec, force=refresh)
            if "quota" in due or ("plan" in due and "quota" in requested and status.get("quota|" + cand.key) is None):
                parallel.timeout(30)
                routing.check_quota(config, cand, force=refresh)
            if refresh and not rec.get("email") and "login" in due:
                parallel.timeout(30)
                accounts.remember_identity(config, p, name)
        except TimeoutError:
            return
    if pending:
        parallel.batch(pending, probe, parallel.limits(config)["accounts"], seconds=30)
        snapshot = status.snapshot()
    return host, snapshot, placeholders, [account_state(config, state, p, n, rec, snapshot, host) for p,n,rec in jobs]


def _plan_text(a):
    if not a.get("plan"):
        return "plan ?"
    return f"plan {a['plan']}" + (" (set by you)" if a.get("plan_set_by_you") else
                                  " (last recorded)" if "plan" in a.get("stale", ()) else "")


def _token_range(values):
    return f"{values[0]:,}–{values[1]:,}"


def cmd_status(args):
    from fm import forecast
    config, providers = setup()
    state = store.load_state()
    picked = set(req_mod.select(" ".join(args.who), config, providers))
    host, snapshot, placeholders, rows = account_rows(config, providers, picked, args.quota, args.refresh, args.plan, args.login, cached=args.cached)
    hidden = {row["provider"] for row in placeholders}
    out = placeholders + [r for r in rows if r["provider"] not in hidden]
    measured = [a for a in out if a.get("quota") or a.get("balance")]
    if measured:
        settings = forecast.settings(config)
        windows = store.read_json(store.DATA_DIR / "quota-windows.json", {})
        needed = {(a["provider"], a["account"]) for a in measured if a.get("balance") or any(
            len(series["points"]) > settings["min_samples"]
            for series in windows.get(f"{a['provider']}/{a['account']}", {}).values())}
        usage = {}
        if needed:
            for at, row in runner.usage_since(store.now() - timedelta(days=settings["lookback_days"]), needed):
                usage.setdefault((row["provider"], row["account"]), []).append((at, row))
        for a in measured:
            provider = providers[a["provider"]]
            recent = usage.get((provider.name, a["account"]), [])
            series = windows.get(f"{provider.name}/{a['account']}", {})
            for q in a.get("quota") or []:
                q["token_estimate"] = forecast.subscription(config, provider, q, series.get(q["scope"] + "|" + q["label"]), recent)
            if a.get("balance"):
                a["balance"]["token_estimates"] = forecast.api_balance(config, a["balance"]["left"], recent)
    if args.json:
        print(json.dumps({"host": host, "accounts": out, "paused": state.get("paused", [])}, indent=1,
                         ensure_ascii=False, default=str))
        return
    print(f"host: {host or 'unknown'} · cache TTL {status.ttl(config).total_seconds()/60:g} min · "
          "`--cached` stays offline · `--refresh` forces selected checks")
    current = None
    for a in out:
        if a["provider"] != current:
            current = a["provider"]
            print(f"\n{current}" + ("  (not installed)" if a.get("installed") is False else "")
                  + (f"  (turned off: platforms.{current}.enabled)" if a.get("off") else ""))
        if a.get("installed") is False or a.get("off"):
            continue
        flag = "UNKNOWN" if a["ready"] is None else ("READY" if a["ready"] else f"NO: {a['why_not']}")
        if providers[a["provider"]].kind == "relay":
            login = "online" if a["signed_in"] else "offline"
        else:
            login = {True:"signed in", False:"NOT signed in", None:"login unknown"}[a["signed_in"]]
        if a["why_not"] in ("not signed in", "login unknown"):
            flag = ""
        if "login" in a["stale"]:
            login = "last recorded: " + login
        print(f"  {accounts.shown(a['account']):<8} {a.get('email') or '-':<30} {_plan_text(a):<22} prio {a['priority']:<2} "
              f"{login:<14} {flag}  (login checked {a['checked'].get('login', '-')})")
        if a.get("quota"):
            label = "last recorded quota" if "quota" in a["stale"] else "quota left"
            print(f"     {label}: " + _fmt_quota(a["quota"]))
            for q in a["quota"]:
                estimate = q.get("token_estimate")
                if estimate:
                    print(f"     {q['label']} estimated tokens: {_token_range(estimate['remaining_tokens'])} left / "
                          f"{_token_range(estimate['total_tokens'])} total ({estimate['samples']} observed intervals)")
                elif args.quota:
                    print(f"     {q['label']} token estimate unavailable: insufficient comparable observations")
        for c in a["cooldowns"]:
            print(f"     cooling: {c['scope']} until {c['until'][5:16].replace('T', ' ')} ({c['reason']})"
                  + (" · due for a re-check" if c["check_due"] else ""))
        if a.get("paused"):
            print("     paused by you (foreman resume ...)")
        ev = a["events"]
        if ev.get("rate_limited"):
            r = ev["rate_limited"]
            print(f"     last 429: {_ago(r['at'])}" + (f", waited {r['wait']:.0f}s" if r.get("wait") else ", no short wait offered"))
        if ev.get("auth_failed"):
            print(f"     last sign-in failure: {_ago(ev['auth_failed']['at'])}")
        if ev.get("login"):
            print(f"     signed in via foreman: {_ago(ev['login']['at'])}"
                  + (f" · re-login due ~{a['login_due'][5:16].replace('T', ' ')}" if a.get("login_due") else ""))
        if a.get("balance"):
            b = a["balance"]
            print(f"     balance: ~${b['left']:.2f} left of ${b['stated']:.2f} (spent ~${b['spent']:.2f})")
            for model, estimate in b["token_estimates"].items():
                print(f"     {model} estimated tokens: {_token_range(estimate['remaining_tokens'])} left; "
                      f"{_token_range(estimate['above_reserve_tokens'])} above reserve ({estimate['samples']} past calls)")
        if a.get("blocked"):
            print(f"     API blocked since {a['blocked']['at'][5:16]}: out of quota/credit, until you ask for it again")
        if a.get("share") is False:
            print("     separate folder (share off)")
    for p in providers.values():
        if p.name not in {pn for pn, _ in picked}:
            continue
        for x, y, why in accounts.duplicates(config, p, snapshot):
            print(f"\n! {p.name} {x} and {y} look like the same sign-in: {why}")
    if state.get("paused"):
        print("\npaused: " + ", ".join(state["paused"]))
    newer = state.get("newer_versions") or []
    if newer:
        print("\nnewer versions seen: " + "; ".join(f"{n['provider']} {n['family']}: {n['was']} -> {n['now']}" for n in newer[-5:]))


def cmd_models(args):
    config, providers = setup()
    from fm import models as M
    # A live registry (a relay platform) is listed only when named: `foreman models dot`.
    selected = [p for p in providers.values() if p.name == args.provider or
                (not args.provider and not getattr(p, "live_catalog", False))]
    def listing(p):
        try:
            ids = catalog.catalog(config, p, args.account, fresh=args.refresh)
        except (RuntimeError, OSError, ValueError) as exc:
            return f"{p.name}: unavailable ({str(exc)[:120]})"
        own, other = [], []
        for fam, mid in sorted(M.newest_by_family(ids, p.vendor).items()):
            (own if M.vendor_of(mid, p.vendor) == p.vendor else other).append(f"{fam}={mid}")
        result = f"{p.name}: own: {', '.join(own) or '-'}"
        if other:
            result += f"\n{' ' * len(p.name)}  third-party (say '{p.aliases[0]} <model>'): {', '.join(other)}"
        return result
    for result in parallel.batch(selected, listing, parallel.limits(config)["models"]):
        print(result)


def cmd_refresh(args):
    """Forget cached status: everything, or the model lists (and quota) of the accounts named."""
    if not args.who:
        status.drop()
        print("status cache cleared: model lists, quota and sign-in are checked again on next use "
              "(cooldowns are kept, due for a re-check)")
        return
    config, providers = setup()
    hits = req_mod.select(" ".join(args.who), config, providers)
    for p, a in hits:
        status.account_change(f"{p}/{a}", forget=True, keep_cooldowns=True)
    print("refreshed: " + (", ".join(f"{p}/{accounts.shown(a)}" for p, a in hits) or "nothing matched"))


ORDER_SPLIT = r"\s*(?:>|,|，|;|；|然后|再用|再|接着|其次|之后|^先|(?<![a-z])then(?![a-z]))\s*"
CHAIN_SPLIT = r"\s*(?:>|,|，|;|；|然后|再用|再|接着|其次|之后|^先|(?<![a-z])(?:then|and)(?![a-z]))\s*"
SAME_SPLIT = r"\s*(?:=|\||或者|或|和|与|(?<![a-z])(?:and|or)(?![a-z]))\s*"


def tier_entries(text, tier, config, providers):
    """Plain requests -> tier entries. Order separators (",", ">", "然后") make lower priorities;
    "=" / "|" / "或" between requests keep the same priority (they share the work)."""
    out, prio = [], 0
    for group in [g for g in re.split(ORDER_SPLIT, text) if g.strip()]:
        prio += 1
        for item in [i for i in re.split(SAME_SPLIT, group) if i.strip()]:
            spec = req_mod.parse(item, config, providers)
            if not spec.get("provider"):
                die(f"'{item}' names no platform, API or model foreman knows (see `foreman models`)")
            p = providers[spec["provider"]]
            entry = {"platform": p.name, "model": spec.get("family") or p.settings.get("default_model"),
                     "effort": spec.get("effort") or (config.get("tier_default_effort") or {}).get(tier, "high"),
                     "priority": prio}
            if spec.get("version"):
                entry["version"] = spec["version"]
            named = set(re.findall(r"[a-z0-9-]+", item.lower())) & ({p.name} | set(p.aliases))
            if spec.get("family") and not named and p.kind == "cli" and not spec.get("accounts"):
                entry.pop("platform")             # "sonnet": where it is native (others after it)
            if spec.get("accounts"):
                entry["accounts"] = spec["accounts"]
            if spec.get("self"):
                print(f"note: '{item}' is the host itself; routing skips the host's own account", file=sys.stderr)
            out.append(entry)
    return out


def cmd_tier(args):
    """Show / set / add to / reset the routing of a difficulty tier, from plain requests."""
    config, providers = setup()
    tier = routing.TIER_WORDS.get((args.tier or "").lower()) if args.tier else None
    if args.action == "reset":
        if args.tier and not tier:
            die(f"unknown tier '{args.tier}' (low / medium / high / ultra)")
        def drop(c):
            if tier:
                (c.get("tiers") or {}).pop(tier, None)
            else:
                c.pop("tiers", None)
        store.update_config(drop, _scope(args))
        print(f"{tier or 'all tiers'}: your {_scope(args)} routing removed (the layer below applies)")
        return cmd_tiers(args)
    if args.action == "show":
        return cmd_tiers(args)
    if not tier:
        die("which tier: low / medium / high / ultra (低 / 中 / 高 / 超难)")
    entries = tier_entries(" ".join(args.rest), tier, config, providers)
    if not entries:
        die("give what to use, e.g. `foreman tier set ultra \"astra 超高, agy neon 超高\"`")
    if args.action == "add":
        # Add to what this layer sees (its own value, else the layers below it), not to a project's
        # value when writing the global layer.
        below = {}
        for name, _, data in store.layers():
            below = store._merge(below, data)
            if name == _scope(args):
                break
        current = (below.get("tiers") or {}).get(tier, [])
        start = max([e.get("priority", 1) for e in current] or [0])
        entries = current + [dict(e, priority=e["priority"] + start) for e in entries]
    store.update_config(lambda c: c.setdefault("tiers", {}).__setitem__(tier, entries), _scope(args))
    cmd_tiers(args)


APPROVER_WORDS = ((r"^(auto|自动|自动审批)$", "auto"), (r"^(rules?|规则)$", "rules"),
                  (r"^(host|me|you|我|你|我来|你来|人工|手动|人)$", "host"),
                  (r"^(allow|允许|批准|放行|全部允许)$", "allow"), (r"^(deny|拒绝|禁止|全部拒绝)$", "deny"))
SELF_RE = re.compile(r"^(?:自己的?|你自己的?|own|self|my own|your own)\s*(?:subagent|子代理)?\s*(.*)$", re.I)


def approval_chain(text, config, providers):
    """Plain words -> an approval chain: "auto, 然后自己的 opus" -> ["auto", "self:opus"]. The literal
    forms (model:sol, self:opus, host...) pass as they are; a model that names nothing is refused."""
    chain = []
    for part in [p.strip() for p in re.split(CHAIN_SPLIT, text) if p.strip()]:
        part = re.sub(r"^(?:(?:先|用|让|交给|给|由|问|找|请|by|with|ask)\s*)+", "", part).strip()
        part = re.sub(r"\s*(来审批|来审核|来审|审批|审核|审|review)$", "", part).strip()
        if not part:
            continue
        if part.startswith(("panel:", "review:")):
            kind, group = part.split(":", 1)
            section = "panels" if kind == "panel" else "reviews"
            if group not in config[section]:
                die(f"unknown {kind} group: {group}")
            chain.append(part)
            continue
        literal = re.match(r"^(model|self):\s*(.*)$", part, re.I)
        if literal:
            kind, rest = literal.group(1).lower(), literal.group(2).strip()
            part = rest if kind == "model" else part
            if kind == "self":
                chain.append(f"self:{rest}" if rest else "self")
                continue
        hit = next((name for rx, name in APPROVER_WORDS if re.match(rx, part, re.I)), None)
        if hit:
            chain.append(hit)
            continue
        m = SELF_RE.match(part)
        if m:
            chain.append(f"self:{m.group(1).strip()}" if m.group(1).strip() else "self")
            continue
        spec = req_mod.parse(part, config, providers)
        if not spec.get("provider"):
            die(f"'{part}' is no approver and names no model foreman knows (approvers: auto rules host allow deny "
                f"self[:model] model:<request>)")
        chain.append(f"model:{part}")
    return chain


def cmd_approval(args):
    """Show / set / reset the approval chain, from plain words."""
    if args.action == "reset":
        store.update_config(lambda c: c.pop("approval", None), _scope(args))
        print(f"approval: your {_scope(args)} settings removed; now " + " > ".join(store.load_config()["approval"]["chain"]))
        return
    if args.action == "set":
        config, providers = setup()
        chain = approval_chain(" ".join(args.rest), config, providers)
        if not chain:
            die("give the approvers in order, e.g. `foreman approval set \"auto, 自己的 opus\"`")
        store.update_config(lambda c: c.setdefault("approval", {}).__setitem__("chain", chain), _scope(args))
    a = store.load_config().get("approval") or {}
    print("approval chain: " + " > ".join(a.get("chain") or ["auto"]))
    print("allow rules: " + (", ".join(a.get("allow") or []) or "-") + " · deny rules: " + (", ".join(a.get("deny") or []) or "-")
          + f" · unanswered after {a.get('timeout_seconds', 600)}s: {a.get('on_timeout', 'deny')}")


def consult_chain(text):
    """Plain words -> who answers agents' questions: "agy d neon 高, 然后你来" -> [model:agy d neon 高, host]."""
    if re.fullmatch(r"\s*(none|不问|不要问|别问|no questions)\s*", text, re.I):
        return ["none"]
    config, providers = setup()
    chain = approval_chain(text, config, providers)
    bad = [c for c in chain if c in ("auto", "rules", "allow", "deny") or c.startswith("review:")]
    if bad:
        die(f"{', '.join(bad)} can't answer questions; use model:<request>, host, self[:model] or none")
    return chain


def cmd_consult(args):
    """Show / set / reset who answers agents' questions, from plain words."""
    if args.action == "reset":
        store.update_config(lambda c: c.pop("consult", None), _scope(args))
    elif args.action == "set":
        chain = consult_chain(" ".join(args.rest))
        store.update_config(lambda c: c.setdefault("consult", {}).__setitem__("chain", chain), _scope(args))
    c = store.load_config().get("consult") or {}
    print("questions answered by: " + " > ".join(c.get("chain") or ["host"])
          + f" · marker {c.get('marker', 'QUESTION:')} · at most {c.get('max_rounds', 8)} per run")


def cmd_tiers(args):
    config, providers = setup()
    for tier in routing.TIERS:
        cands = routing.tier_candidates(config, providers, tier)
        groups = routing.order(config, store.load_state(), cands)
        print(f"{tier}: " + "  >  ".join(" = ".join(c.label() for c in g) for g in groups))


def cmd_usage(args):
    """Tokens and cost of foreman's runs: any window (--hours / --days / --since), grouped by any of
    provider / account / model, optionally split into hour / day / week buckets."""
    if args.since:
        cut = store.parse_time(args.since if "T" in args.since or " " in args.since else args.since + "T00:00:00")
        if cut.tzinfo is None:
            cut = cut.astimezone()
    else:
        cut = store.now() - timedelta(hours=args.hours if args.hours is not None else 24 * (args.days or 1))
    by = [b.strip() for b in args.by.split(",") if b.strip()]
    bad = [b for b in by if b not in ("provider", "account", "model", "effort", "conversation")]
    if bad:
        die(f"--by takes provider, account, model, effort, conversation (got {', '.join(bad)})")
    fmt = {"hour": "%m-%d %H:00", "day": "%Y-%m-%d", "week": "%G-W%V", None: None}[args.bucket]
    config, providers = setup()
    picked = set(req_mod.select(" ".join(args.who), config, providers)) if args.who else None
    rows = {}
    for at, u in runner.usage_since(cut, picked):
        key = ((at.strftime(fmt),) if fmt else ()) + tuple(str(u.get(b) or "?") for b in by)
        r = rows.setdefault(key, {"runs": 0, "in": 0, "cached": 0, "out": 0, "usd": 0.0, "billed": 0.0, "secs": 0.0})
        tk = u.get("tokens") or {}
        r["runs"] += 1
        r["in"] += tk.get("input", 0)
        r["cached"] += tk.get("cached_input", 0)
        r["out"] += tk.get("output", 0)
        r["usd"] += u.get("usd") or 0
        r["billed"] += (u.get("usd") or 0) if u.get("billed") else 0
        r["secs"] += u.get("seconds") or 0
    if args.json:
        print(json.dumps([dict(zip(([args.bucket] if fmt else []) + by, k), **v) for k, v in sorted(rows.items())],
                         indent=1, ensure_ascii=False))
        return
    M = lambda n: f"{n / 1e6:,.2f}M"
    cols = ([args.bucket] if fmt else []) + by
    widths = [12 if c == args.bucket else (28 if c in ("model", "conversation") else 14) for c in cols]
    print(f"since {cut:%Y-%m-%d %H:%M} · USD: billed = real API spend, ~ = API-price equivalent of subscription use")
    print("".join(f"{c:<{w}}" for c, w in zip(cols, widths)) + f"{'runs':>6}{'input':>11}{'cache%':>8}{'output':>10}"
          f"{'hours':>7}{'USD':>10}{'billed':>9}")
    order = sorted(rows.items()) if fmt else sorted(rows.items(), key=lambda kv: -(kv[1]["in"] + kv[1]["out"]))
    tot = {"runs": 0, "in": 0, "cached": 0, "out": 0, "usd": 0.0, "billed": 0.0, "secs": 0.0}
    for key, r in order:
        print("".join(f"{str(k)[:w - 1]:<{w}}" for k, w in zip(key, widths)) + f"{r['runs']:>6}{M(r['in']):>11}"
              f"{100 * r['cached'] / max(r['in'], 1):>7.1f}%{M(r['out']):>10}{r['secs'] / 3600:>7.1f}"
              f"{r['usd']:>9.2f}{'~' if r['usd'] > r['billed'] else ' '}{r['billed']:>8.2f}")
        for k in tot:
            tot[k] += r[k]
    print(f"{'TOTAL':<{sum(widths)}}{tot['runs']:>6}{M(tot['in']):>11}{100 * tot['cached'] / max(tot['in'], 1):>7.1f}%"
          f"{M(tot['out']):>10}{tot['secs'] / 3600:>7.1f}{tot['usd']:>9.2f} {tot['billed']:>8.2f}")


def _config_get(obj, path):
    for part in [p for p in path.split(".") if p]:
        if not isinstance(obj, dict) or part not in obj:
            raise KeyError(path)
        obj = obj[part]
    return obj


def _scope(args):
    return "project" if getattr(args, "project", False) else "global"


def cmd_config(args):
    """Every setting: list (value and which layer it comes from), get, set, unset, paths.
    Writes go to the global config, or with --project to the project's .foreman/config.json."""
    if args.paths:
        for name, path, _ in store.layers():
            print(f"{name:<8} {path or '(none here; --project creates ' + str(store.project_target()) + ')'}")
        print(f"data     {store.DATA_DIR}  (keys, balances, sessions, runs, account homes)\n"
              f"cache    {store.CACHE_FILE}")
        return
    if args.unset:
        def drop(c):
            parts = args.unset.split(".")
            obj = c
            for part in parts[:-1]:
                obj = obj.get(part, {})
            obj.pop(parts[-1], None)
        before = store.load_config()
        store.update_config(drop, _scope(args))
        status.config_changed(before, store.load_config())
        print(f"{args.unset}: your {_scope(args)} value removed (the layer below applies)")
        return
    if args.key and args.value is not None:
        try:
            value = json.loads(args.value)
        except ValueError:
            value = args.value                  # a bare word is a string
        def put(c):
            parts = args.key.split(".")
            obj = c
            for part in parts[:-1]:
                obj = obj.setdefault(part, {})
            obj[parts[-1]] = value
        before = store.load_config()
        store.update_config(put, _scope(args))
        status.config_changed(before, store.load_config())
        print(f"{args.key} = {json.dumps(value, ensure_ascii=False)}  ({_scope(args)})")
        return
    config = store.load_config()
    lays = store.layers()
    def source(path):
        src = "default"
        for name, _, data in lays:
            try:
                _config_get(data, path)
                src = name
            except KeyError:
                pass
        return src
    if args.key and args.key != "list":
        try:
            value = _config_get(config, args.key)
        except KeyError:
            die(f"no setting '{args.key}' (foreman config list)")
        print(f"# {args.key}: from {source(args.key)}")
        print(json.dumps(value, indent=1, ensure_ascii=False))
        return
    # list: every leaf (lists shown whole) with its layer
    for key in _flat_keys(config):
        value = _config_get(config, key)
        text = json.dumps(value, ensure_ascii=False)
        print(f"{key:<46} {text if len(text) <= 90 else text[:87] + '...'}   [{source(key)}]")


def _flat_keys(obj, prefix=""):
    """Dotted paths of the leaves; a dict whose keys hold dots (folder names like ".gemini") is
    shown whole at its path."""
    out = []
    for k, v in obj.items():
        path = f"{prefix}{k}"
        if isinstance(v, dict) and v and not any("." in str(x) for x in v):
            out += _flat_keys(v, path + ".")
        else:
            out.append(path)
    return out


# ---------------------------------------------------------------- accounts, keys, balances

def cmd_account(args):
    config, providers = setup()
    if args.action == "list":
        picked = set(req_mod.select(args.provider or "", config, providers))
        _, _, _, rows = account_rows(config, providers, picked, args.quota, args.refresh, args.plan, args.login, cached=args.cached)
        for row in rows:
            login = {True:"yes", False:"no", None:"unknown"}[row["signed_in"]]
            checked = row["checked"].get("login", "-")
            print(f"{row['provider']}/{row['account']}  prio={row['priority']}  {row.get('email') or '-'}  login={login}  checked={checked}  "
                  f"{_plan_text(row)}  quota={_fmt_quota(row['quota'])}")
        return
    if not args.provider:
        die(f"account {args.action}: name the provider, e.g. `foreman account {args.action} agy b`")
    p = provider_or_die(providers, args.provider)
    names = [n for n, _ in accounts.accounts(config, p)]
    if args.action == "order":
        want = [a.strip() for a in ",".join(args.rest).split(",") if a.strip()]
        unknown = [a for a in want if a not in names]
        if not want or unknown:
            die(f"order: give known accounts, first = default, e.g. `foreman account order {p.name} b,main`"
                + (f" (unknown: {', '.join(unknown)})" if unknown else ""))
        final = want + [n for n in names if n not in want]
        def change(c):
            recs = c.setdefault("accounts", {}).setdefault(p.name, {})
            for i, n in enumerate(final, 1):
                recs.setdefault(n, {})["priority"] = i
        store.update_config(change)
        print(f"{p.name} accounts now tried in this order: " + " > ".join(final))
        return
    name = args.rest[0] if args.rest else None
    if not name or (not ACCOUNT_RE.fullmatch(name) and args.action != "remove"):
        die("give an account name: lowercase letters, digits, - and _ (e.g. b, work)")
    if args.action == "add":
        if name in names:
            die(f"{p.name} account {name} already exists")
        store.update_config(lambda c: c.setdefault("accounts", {}).setdefault(p.name, {}).setdefault(
            name, {"priority": len(names) + 1}))
        if p.kind == "api":
            print(f"added {p.name} account {name}; store its key with: foreman key {p.name} {name}  (key on stdin)")
        else:
            print(f"added {p.name} account {name}; sign it in from a terminal: foreman account login {p.name} {name}")
        return
    if args.action == "remove":
        if name not in names:
            hits = accounts.match(config, p, args.rest)
            if len(hits) != 1:
                die(f"'{' '.join(args.rest)}' matches {', '.join(hits) or 'no'} {p.name} account(s): name exactly one")
            name = hits[0]
        if name == MAIN:
            die(f"the default {p.name} account is the platform's own sign-in; it can't be removed (pause it instead)")
        store.update_config(lambda c: c.get("accounts", {}).get(p.name, {}).pop(name, None))
        if p.kind == "api":
            apis.remove_key(p.name, name)
        status.account_change(f"{p.name}/{name}", forget=True)
        print(f"removed {p.name} account {name}" + (f"; its sign-in stays in {p.account_dir(name)}" if p.kind == "cli" else ""))
        return
    if name not in names:
        die(f"no {p.name} account {name} (`foreman account add {p.name} {name}` first)")
    if args.action == "priority":
        if len(args.rest) < 2 or not args.rest[1].isdigit():
            die("priority: `foreman account priority <provider> <name> <n>` (same n = share work)")
        store.update_config(lambda c: c.setdefault("accounts", {}).setdefault(p.name, {}).setdefault(name, {})
                            .__setitem__("priority", int(args.rest[1])))
        print(f"{p.name}/{name} priority {args.rest[1]}")
        return
    if args.action == "share":
        val = (args.rest[1] if len(args.rest) > 1 else "").lower()
        if val not in ("on", "off", "true", "false"):
            die("share: `foreman account share <provider> <name> on|off` (off = a fully separate folder)")
        on = val in ("on", "true")
        store.update_config(lambda c: c.setdefault("accounts", {}).setdefault(p.name, {}).setdefault(name, {})
                            .__setitem__("share", on))
        print(f"{p.name}/{name}: " + ("shares the main setup (never sign-in or conversations)" if on else
                                     "fully separate folder; entries already linked stay until removed by hand"))
        return
    if args.action == "plan":
        text = " ".join(args.rest[1:]).strip()
        def change(c):
            rec = c.setdefault("accounts", {}).setdefault(p.name, {}).setdefault(name, {})
            if text and text not in ("-", "unset", "reset"):
                rec["plan"] = text
            else:
                rec.pop("plan", None)
        store.update_config(change)
        status.remove(f"plan|{p.name}/{name}")
        found = p.plan(name) if p.kind == "cli" else None
        print(f"{p.name}/{name} plan: " + (f"{text} (used when the platform doesn't report one"
                                           + (f"; it reports {found}, which wins)" if found else ")")
                                           if text and text not in ("-", "unset", "reset") else "cleared"))
        return
    if args.action == "label":
        email = args.rest[1] if len(args.rest) > 1 else None
        if not email:
            email = accounts.remember_identity(config, p, name)
            print(f"{p.name}/{name}: {email or 'the platform keeps no email locally; give it: foreman account label ' + p.name + ' ' + name + ' you@example.com'}")
            return
        field = "email" if "@" in email else "label"
        store.update_config(lambda c: c.setdefault("accounts", {}).setdefault(p.name, {}).setdefault(name, {})
                            .__setitem__(field, " ".join(args.rest[1:]) if field == "label" else email))
        print(f"{p.name}/{name} {field}: {' '.join(args.rest[1:]) if field == 'label' else email}")
        return
    if args.action == "login":
        if p.kind == "api":
            die(f"APIs use keys: foreman key {p.name} {name}")
        env = p.env(name) or dict(os.environ)
        cmd = p.login_command(name)
        print(f"{p.name} account {name}: sign in with the account you want for it ({' '.join(cmd)}), then exit. "
              f"Afterwards: foreman account label {p.name} {name}", flush=True)
        status.account_change(f"{p.name}/{name}")
        runner.note_event(routing.Candidate(p, name, "", "", (0, 0)), "login")
        if os.name == "nt":
            import subprocess
            sys.exit(subprocess.call(cmd, env=env))
        os.execvpe(cmd[0], cmd, env)


def cmd_key(args):
    config, providers = setup()
    p = provider_or_die(providers, args.api)
    if p.kind != "api":
        die(f"{p.name} is a CLI platform; sign it in with `foreman account login {p.name} <name>`")
    key = sys.stdin.readline().strip() if not sys.stdin.isatty() else __import__("getpass").getpass(f"{p.name} key: ")
    if not key:
        die("no key given on stdin")
    apis.set_key(p.name, args.account, key)
    store.update_config(lambda c: c.setdefault("accounts", {}).setdefault(p.name, {}).setdefault(args.account, {}))
    if args.base_url:
        store.update_config(lambda c: c["accounts"][p.name][args.account].__setitem__("base_url", args.base_url))
    status.account_change(f"{p.name}/{args.account}", forget=True)
    print(f"key stored for {p.name}/{args.account} (in {store.KEYS_FILE}, mode 600)")


def cmd_balance(args):
    config, providers = setup()
    p = provider_or_die(providers, args.api)
    account = args.account or accounts.accounts(config, p)[0][0]
    apis.set_balance(p.name, account, args.amount)
    print(f"{p.name}/{account}: balance ${args.amount:.2f} from now; each call's estimated cost is subtracted, "
          f"stops below ${float(config.get('budget_reserve_usd', 5)):.0f}")


# ---------------------------------------------------------------- approvals

def cmd_approvals(args):
    from fm import approval
    items = approval.pending(args.name)
    if not items:
        print("no pending approvals")
    for e in items:
        print(f"{e['run']} #{e['id']}  {e['kind']}: {e['subject']}   (asked {e['asked'][11:19]})")
        print(f"  foreman approve {e['run']} {e['id']}  |  foreman deny {e['run']} {e['id']}", file=sys.stderr)


def cmd_decide(args):
    from fm import approval
    done = approval.answer(args.name, args.id, "allow" if args.allow else "deny", " ".join(args.reason or []),
                           always=getattr(args, "always", False))
    print(("allowed" if args.allow else "denied") + f": {args.name} " + (", ".join(f"#{i}" for i in done) or "nothing pending"))


# ---------------------------------------------------------------- pause / clear

def _targets(words):
    """Pause / clear targets: the accounts the words select ("agy c", "alex.smith", "gemini api"), or,
    when they select no account, the words themselves (a model family such as "carbon")."""
    config, providers = setup()
    families = set(req_mod.family_words(providers))
    fams = [f"model:{w.lower()}" for w in words if w.lower() in families]    # "carbon": a model family
    words = [w for w in words if w.lower() not in families]
    if not words:
        return fams
    hits = req_mod.select(" ".join(words), config, providers)
    if hits and len(hits) < sum(len(accounts.accounts(config, p)) for p in providers.values()):
        whole = {p for p, _ in hits if {a for q, a in hits if q == p} == {n for n, _ in accounts.accounts(config, providers[p])}}
        return sorted(whole | {f"{p}/{a}" for p, a in hits if p not in whole}) + fams
    return list(words) + fams


def cmd_pause(args):
    targets = _targets(args.targets)

    def change(st):
        marks = st.setdefault("paused", [])
        for t in targets:
            if args.undo:
                if t in marks:
                    marks.remove(t)
            elif t not in marks:
                marks.append(t)
    st = store.update_state(change)
    print("paused: " + (", ".join(st["paused"]) or "nothing"))


def cmd_clear(args):
    """The user says it can be used again: lift its cooldowns and API block; it gets one try."""
    targets = _targets(args.targets)
    for t in targets:
        status.clear_cooldowns(t)
        store.update_state(lambda st: [st.get("api_blocked", {}).pop(k) for k in list(st.get("api_blocked", {}))
                                       if k == t or k.startswith(t + "/")])
    print("cleared: " + ", ".join(targets))


# ---------------------------------------------------------------- migrate

def cmd_migrate(args):
    """Import the old ~/.claude/foreman setup: extra agy accounts (their sign-ins stay where they
    are), API keys and stated balances. The old setup keeps working; nothing there is changed."""
    old = Path(args.source).expanduser()
    done = []
    acc_file = old / "agy-accounts.json"
    if acc_file.exists():
        names = json.loads(acc_file.read_text(encoding="utf-8")).get("accounts", [])
        def change(c):
            recs = c.setdefault("accounts", {}).setdefault("agy", {})
            for i, n in enumerate(names, 1):
                rec = recs.setdefault(n, {})
                rec["priority"] = i
                if n != MAIN:
                    rec["home"] = str(old / "agent-homes" / f"agy-{n}")
        store.update_config(change)
        done.append(f"agy accounts {', '.join(names)}")
    env_file = old / "api.env"
    names = {"OPENAI_API_KEY": "openai-api", "ANTHROPIC_API_KEY": "anthropic-api", "GEMINI_API_KEY": "gemini-api"}
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() in names and v.strip():
                apis.set_key(names[k.strip()], MAIN, v.strip().strip("'\""))
                done.append(f"{names[k.strip()]} key (as account main)")
    old_state = store.read_json(old / "state.json", {})
    for agent, b in (old_state.get("api_budget") or {}).items():
        store.update_state(lambda st, a=agent, b=b: st.setdefault("balances", {}).__setitem__(
            f"{a}/{MAIN}", {"balance": b["balance"], "spent": b["spent"], "set": b.get("set_at")}))
        done.append(f"{agent} balance")
    venv = old / "venv"
    if venv.exists() and not (store.DATA_DIR / "venv").exists():
        store.DATA_DIR.mkdir(parents=True, exist_ok=True)
        (store.DATA_DIR / "venv").symlink_to(venv)
        done.append("SDK venv (linked)")
    print("migrated: " + ("; ".join(done) or "nothing found"))


# ---------------------------------------------------------------- main

WATCH_RELAY_HELP = """\
foreman watch PLATFORM [--account NAME[,NAME...]] [--models ID,ID,...]   (receiving side, e.g. Dot)
  (`foreman relay connect CREDENTIAL PLATFORM ACCOUNT` saves the credential and runs the same.)
  A resident host can use one background receiver per queue. Turn-based Dot hosts can use the
  supervised rolling policy below; it is not built into this command.
  It speaks JSON lines:
    stdout {"type":"ready",...,"rules":[...]}  online; "rules" is this contract
    stdout {"type":"task","task_id","conversation_id","model","effort","task","previous_agent_id",...}
    stdout {"type":"cancel","task_id","conversation_id"}  the sender withdrew it: stop, push nothing more
    stdin  {"task_id","conversation_id","seq":N,"output":"..."}     an output chunk (seq 1, 2, 3... per task)
    stdin  {"task_id","conversation_id","answer":"...","agent_id"}   finished (or "done":true without text)
    stdin  {"task_id","conversation_id","error":"..."}               could not run it
    stdout {"type":"ack",...} / {"type":"error",...}
  Double async: dispatch each task line to a subagent at once and keep reading; push its output
  as it is produced, then exactly one answer/done or error; many conversations run at once.
  Each receiver defaults to 8 unfinished tasks (platforms.<name>.watch_max_active).
  From any shell: foreman relay output|done|fail TASK_ID --conversation-id ID [--seq N] < text
  Details and a launcher example: docs/relay.md

Rules (also in the ready line):
""" + "".join(f"  - {rule}\n" for rule in relay_client.RULES)


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):      # Windows gives pipes a legacy code page
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="foreman", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    operations.register(sub)
    relay_cli.register(sub)
    cloud.register(sub)

    r = sub.add_parser("run", help="run a task (by tier, or on what --use / -a names)")
    r.add_argument("prompt", nargs="*", help="Task or follow-up text. Use -f for a file.")
    r.add_argument("--tier", help="low | medium (default) | high | ultra")
    r.add_argument("--use", help='a request naming provider/account/model/effort, e.g. "agy c neon 高", "cursor opus"')
    r.add_argument("-a", "--agent", help="provider: codex, claude, agy, grok, cursor, openai-api, ...")
    r.add_argument("-m", "--model", help="family (newest) or exact id")
    r.add_argument("--account", help="account name/email (fuzzy; comma list)")
    r.add_argument("--exact-model", action="store_true", help="Use the named model exactly when resolving candidates.")
    r.add_argument("--model-version", help="pin the named model family to this version")
    r.add_argument("-e", "--effort", help="Requested reasoning effort, e.g. medium, high or xhigh.")
    r.add_argument("--mode", default="write", choices=["read", "write", "full"], help="Execution permissions: read for inspection, write for workspace edits, full for broader provider access.")
    r.add_argument("-C", "--cd", default=os.getcwd(), help="Working directory for the task and its project settings.")
    r.add_argument("-f", "--prompt-file", help="Read the prompt from this text file.")
    r.add_argument("--add-dir", action="append", help="Expose an additional directory to the provider (repeatable).")
    r.add_argument("-i", "--image", action="append", help="Attach an image file on supported providers (repeatable).")
    r.add_argument("--schema", help="Path to a JSON Schema for the response.")
    r.add_argument("--timeout", type=int, default=0, help="Time limit in seconds. Zero selects the configured tier or default timeout.")
    r.add_argument("--quiet", action="store_true", help="Suppress live progress while keeping the final report.")
    r.add_argument("--async", dest="background", action="store_true", help="relay platforms: submit the turn and print its task and conversation IDs at once (follow with foreman relay tail TASK_ID).")
    r.add_argument("--name", help="Set the conversation name for send, show and watch.")
    r.add_argument("--understanding", help="publish the host's understanding and next action before dispatch")
    r.add_argument("--exclude", help="comma list of providers / provider/account / models to skip")
    r.add_argument("--user-asked", action="store_true", help="required for a named API run")
    r.add_argument("--oneshot", action="store_true", help="APIs: one text answer, no tools")
    r.add_argument("--role-input", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--single-turn", action="store_true", help=argparse.SUPPRESS)   # nothing continues it
    r.add_argument("--context-input", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--supervise", action=argparse.BooleanOptionalAction, default=None, help="Enable or disable supervision for this conversation.")
    readable.arguments(r)
    r.add_argument("--approve", help="approval chain for this run, e.g. rules,model:sol,host (default: config "
                                     "approval.chain); approvers: rules auto allow deny host model:<request>")
    r.add_argument("--isolate", choices=["worktree", "copy"], help="run in its own git worktree/branch or a copy")
    r.add_argument("--on-conflict", choices=["allow", "refuse", "wait", "isolate"],
                   help="when its write scope overlaps a running task (default: config conflict.on_conflict = allow)")
    r.add_argument("--context", action="append", help="a file of what you know that the agent can't find "
                                                        "(conversation summary, decisions, findings): goes before the task")
    r.add_argument("--consult", help="who answers the agent's questions, in order, e.g. model:sol,host "
                                     "(default: config consult.chain = host: the run pauses, exit 9); none = no asking")
    r.add_argument("--writes", action="append", help="extra folders/globs the agent may write without asking "
                                                       "(its folder and the temp folders always)")
    r.add_argument("--file", action="append", help="one-shot API: attach a file's text")
    r.add_argument("--out", help="also save the answer to this file")
    r.set_defaults(fn=cmd_run)

    sd = sub.add_parser("send", help="continue a conversation")
    sd.add_argument("name", help="Conversation name from foreman sessions.")
    sd.add_argument("prompt", nargs="*", help="Task or follow-up text. Use -f for a file.")
    sd.add_argument("-f", "--prompt-file", help="Read the prompt from this text file.")
    sd.add_argument("--file", action="append", help="Attach a text file for a one-shot API conversation (repeatable).")
    sd.add_argument("--mode", choices=["read", "write", "full"], help="Execution permissions: read for inspection, write for workspace edits, full for broader provider access.")
    sd.add_argument("--timeout", type=int, default=1800, help="Time limit in seconds.")
    sd.add_argument("--quiet", action="store_true", help="Suppress live progress while keeping the final report.")
    sd.add_argument("--async", dest="background", action="store_true", help="relay platforms: submit the turn and print its task and conversation IDs at once (follow with foreman relay tail TASK_ID).")
    readable.arguments(sd)
    sd.add_argument("--supervise", action=argparse.BooleanOptionalAction, default=None, help="Enable or disable supervision for this conversation.")
    sd.add_argument("--approve", help="approval chain for this turn (default: the conversation's)")
    sd.add_argument("--consult", help="who answers its questions from now on (default: the conversation's)")
    sd.add_argument("--now", action="store_true", help="the conversation is running: interrupt its current turn "
                                                       "and take this message at once (default: at its next point)")
    sd.add_argument("--on-conflict", choices=["allow", "refuse", "wait", "isolate"], help="Choose how to handle an overlapping write scope for this turn.")
    sd.set_defaults(fn=cmd_send)
    pt = sub.add_parser("patch", help="the changes of an isolated run (worktree or copy) as a diff")
    pt.add_argument("name", help="Conversation name from foreman sessions.")
    pt.set_defaults(fn=cmd_patch)
    ap_ = sub.add_parser("approvals", help="permission requests waiting for an answer")
    ap_.add_argument("name", nargs="?", help="Show only this conversation’s pending permissions. Omit for all.")
    ap_.set_defaults(fn=cmd_approvals)
    ok_ = sub.add_parser("approve", help="allow a waiting request: approve <run> <id|all> [--always]")
    ok_.add_argument("name", help="Conversation name from foreman sessions.")
    ok_.add_argument("id", help="Permission ID from foreman approvals, or all for this run.")
    ok_.add_argument("reason", nargs="*", help="Optional explanation for the decision.")
    ok_.add_argument("--always", action="store_true", help="also allow the same request again in this run")
    ok_.set_defaults(fn=cmd_decide, allow=True)
    no_ = sub.add_parser("deny", help="deny a waiting request: deny <run> <id|all> [reason]")
    no_.add_argument("name", help="Conversation name from foreman sessions.")
    no_.add_argument("id", help="Permission ID from foreman approvals, or all for this run.")
    no_.add_argument("reason", nargs="*", help="Optional explanation for the decision.")
    no_.set_defaults(fn=cmd_decide, allow=False)

    sh = sub.add_parser("show", help="read a conversation (every turn: request, steps, answer)")
    sh.add_argument("name", help="Conversation name from foreman sessions.")
    sh.add_argument("--dialogue", action="store_true", help="show the public conversation including child tasks")
    sh.set_defaults(fn=cmd_show)
    w = sub.add_parser("watch", help="live progress of a run; `watch PLATFORM` of a relay platform: its resident receiver",
                       formatter_class=argparse.RawDescriptionHelpFormatter, epilog=WATCH_RELAY_HELP)
    w.add_argument("name", help="Conversation name from foreman sessions.")
    w.add_argument("-f", "--follow", action="store_true", help="Keep printing new progress until the run finishes.")
    w.add_argument("-n", "--lines", type=int, default=20, help="Number of recent lines or events to display (default 20).")
    w.add_argument("--dialogue", action="store_true", help="follow full public messages of this task and its children")
    w.add_argument("--json", action="store_true", help="stream public events with parent, member and cursor")
    w.add_argument("--after", type=int, help="resume after a byte cursor from --json")
    w.add_argument("--account", help="relay receiver: accounts served, comma-separated (default: the default account).")
    w.add_argument("--models", help="relay receiver: comma-separated exact model IDs it can launch "
                                    "(remembered by the relay; required on an account's first watch).")
    w.add_argument("--timeout", type=float, help="relay receiver: fixed runtime limit in seconds, not an idle timeout (default: run until stopped).")
    w.set_defaults(fn=cmd_watch)
    ss = sub.add_parser("sessions", help="recent conversations")
    ss.add_argument("--limit", type=int, default=20, help="Maximum recent conversations to show (default 20).")
    ss.set_defaults(fn=cmd_sessions)

    rs = sub.add_parser("resolve", help="parse a request")
    rs.add_argument("text", nargs="+", help="Provider, account, model or effort words. In the result, accounts lists explicit matches and accounts_in_order lists ordered candidates.")
    rs.set_defaults(fn=cmd_resolve)
    st = sub.add_parser("status", help="providers, accounts, quota, cooldowns, balances")
    st.add_argument("who", nargs="*", help="platform / account folder / account name or email, any of them, fuzzy")
    st.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    st.add_argument("--cached", action="store_true", help="show last-known observations without probing")
    st.add_argument("--quota", action="store_true", help="read quota where the platform has a free probe (cached)")
    st.add_argument("--plan", action="store_true", help="fill missing or expired subscription records")
    st.add_argument("--login", action="store_true", help="check missing or expired login records")
    st.add_argument("--refresh", action="store_true", help="ignore the cache: check everything now")
    st.set_defaults(fn=cmd_status)
    m = sub.add_parser("models", help="model lists: own models and third-party models per platform")
    m.add_argument("provider", nargs="?", help="Limit the list to this platform.")
    m.add_argument("account", nargs="?", help="that account's own list (accounts can differ)")
    m.add_argument("--refresh", action="store_true", help="Fetch a fresh model list.")
    m.set_defaults(fn=cmd_models)
    rf = sub.add_parser("refresh", help="forget cached model lists / quota / sign-in (all, or the accounts named)")
    rf.add_argument("who", nargs="*", help="Select a platform or account by name. Omit to include all.")
    rf.set_defaults(fn=cmd_refresh)
    us = sub.add_parser("usage", help="tokens and cost: any window, grouped and bucketed as you like")
    us.add_argument("who", nargs="*", help="platform / account folder / account name or email, any of them, fuzzy")
    us.add_argument("--hours", type=float, help="last N hours (default 24)")
    us.add_argument("--days", type=float, help="last N days")
    us.add_argument("--since", help="from a date/time, e.g. 2026-12-01 or 2026-12-01T08:00")
    us.add_argument("--by", default="provider,account,model", help="group by: provider, account, model, effort, conversation")
    us.add_argument("--bucket", choices=["hour", "day", "week"], help="split into time buckets")
    us.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    us.set_defaults(fn=cmd_usage)
    cf = sub.add_parser("config", help="list every setting with its layer; get / set / unset one (global or --project)")
    cf.add_argument("key", nargs="?", help="'list' (default), or a dotted path: cache_ttl_minutes, tiers.medium, approval.chain")
    cf.add_argument("value", nargs="?", help="new value (JSON, or a bare string)")
    cf.add_argument("--unset", metavar="KEY", help="remove your value at that layer: the layer below applies")
    cf.add_argument("--project", action="store_true", help="the project's .foreman/config.json instead of the global config")
    cf.add_argument("--paths", action="store_true", help="where each layer, data and cache live")
    cf.set_defaults(fn=cmd_config)
    tr = sub.add_parser("tier", help="show | set | add | reset a tier's routing from plain requests")
    tr.add_argument("action", choices=["show", "set", "add", "reset"], help="Operation to perform from the choices shown.")
    tr.add_argument("tier", nargs="?", help="low / medium / high / ultra (低 / 中 / 高 / 超难)")
    tr.add_argument("rest", nargs="*", help='what to use in order: "astra 超高, agy neon 超高 = agy c carbon"')
    tr.add_argument("--project", action="store_true", help="this project's routing (.foreman/config.json)")
    tr.set_defaults(fn=cmd_tier)
    apv = sub.add_parser("approval", help="show | set | reset the approval chain from plain words")
    apv.add_argument("action", choices=["show", "set", "reset"], help="Operation to perform from the choices shown.")
    apv.add_argument("rest", nargs="*", help='approvers in order: "auto, 自己的 opus", "rules, sol, host"')
    apv.add_argument("--project", action="store_true", help="this project's approvals (.foreman/config.json)")
    apv.set_defaults(fn=cmd_approval)
    cs = sub.add_parser("consult", help="show | set | reset who answers agents' questions (plain words)")
    cs.add_argument("action", choices=["show", "set", "reset"], help="Operation to perform from the choices shown.")
    cs.add_argument("rest", nargs="*", help='in order: "gemini neon 高, 你来", "自己的 opus", "none"')
    cs.add_argument("--project", action="store_true", help="Apply the change to project settings.")
    cs.set_defaults(fn=cmd_consult)
    t = sub.add_parser("tiers", help="the routing table per tier")
    t.set_defaults(fn=cmd_tiers)

    ac = sub.add_parser("account", help="list | add | login | remove | order | priority | label | plan | share")
    ac.add_argument("action", choices=["list", "add", "login", "remove", "order", "priority", "label", "plan", "share"], help="Operation to perform from the choices shown.")
    ac.add_argument("provider", nargs="?", help="Platform to manage, e.g. agy.")
    ac.add_argument("rest", nargs="*", help="Action arguments: add/login/remove NAME, order NAME,NAME, priority NAME N, label NAME [EMAIL], plan NAME PLAN|-, share NAME on|off.")
    ac.add_argument("--quota", action="store_true", help="fetch missing/expired quota in one bounded batch")
    ac.add_argument("--plan", action="store_true", help="fill missing or expired subscription records")
    ac.add_argument("--cached", action="store_true", help="show last-known observations without probing")
    ac.add_argument("--login", action="store_true", help="check missing or expired login records")
    ac.add_argument("--refresh", action="store_true", help="refresh selected account metadata in parallel")
    ac.set_defaults(fn=cmd_account)
    k = sub.add_parser("key", help="store an API key (read from stdin)")
    k.add_argument("api", help="API provider name, e.g. openai-api.")
    k.add_argument("account", nargs="?", default=MAIN, help="Account to store the key for (default main).")
    k.add_argument("--base-url", help="Override the API endpoint for this account.")
    k.set_defaults(fn=cmd_key)
    b = sub.add_parser("balance", help="state an API balance in USD")
    b.add_argument("api", help="API provider name, e.g. openai-api.")
    b.add_argument("amount", type=float, help="Available balance in US dollars.")
    b.add_argument("--account", help="Account whose stated balance is being set.")
    b.set_defaults(fn=cmd_balance)
    pz = sub.add_parser("pause", help="stop using a provider / provider/account / model until resumed")
    pz.add_argument("targets", nargs="+", help="Platform, account or model family to select.")
    pz.set_defaults(fn=cmd_pause, undo=False)
    rz = sub.add_parser("resume", help="allow a paused target again")
    rz.add_argument("targets", nargs="+", help="Platform, account or model family to select.")
    rz.set_defaults(fn=cmd_pause, undo=True)
    cl = sub.add_parser("clear", help="lift cooldowns / API blocks (it gets one try)")
    cl.add_argument("targets", nargs="+", help="Platform, account or model family to select.")
    cl.set_defaults(fn=cmd_clear)
    mg = sub.add_parser("migrate", help="import the old ~/.claude/foreman setup")
    mg.add_argument("--source", default="~/.claude/foreman", help="Earlier Foreman setup directory to import.")
    mg.set_defaults(fn=cmd_migrate)

    args, extra = ap.parse_known_args()
    if extra:
        # Words after a flag ("approval set --project rules, host"): they belong to the free text.
        field = next((f for f in ("prompt", "rest", "who", "targets", "text") if hasattr(args, f)), None)
        if field and not any(x.startswith("-") and x != "-" for x in extra):
            setattr(args, field, (getattr(args, field) or []) + extra)
        else:
            ap.error(f"unrecognized arguments: {' '.join(extra)}")
    if getattr(args, "name", None):
        activity.name(args.name)
    if getattr(args, "cd", None):                   # project settings of the folder the run works in
        store.START[0] = Path(args.cd).expanduser()
    elif args.cmd == "send":
        rec = runner.load_sessions().get(args.name) or {}
        # The project settings of the folder the conversation started from (an isolated run works
        # in a worktree or copy elsewhere).
        if rec.get("home_folder") or rec.get("cd"):
            store.START[0] = Path(rec.get("home_folder") or rec["cd"])
    if args.cmd != "cloud":
        cloud.keep_alive_in_background(store.load_config())
    try:
        args.fn(args)
    except (ValueError, OSError) as exc:
        die(str(exc))


if __name__ == "__main__":
    main()
