"""Command-line composition of Foreman's independently callable capabilities."""
import argparse
from datetime import timedelta
import json
import sys
from pathlib import Path

from . import activity, audit, hostbridge, native, panel, parallel, readable, roles, store, supervise, workflow
from .providers import all_providers


def register(sub):
    settings = sub.add_parser("concurrency", help="show or change limits for the current host agent or a named task")
    settings.add_argument("values", nargs="*", metavar="TYPE=N", help="Activity limits, e.g. subagent=4 review=2. Omit to show effective limits.")
    settings.add_argument("--agent", help="scope to this named Foreman task")
    settings.set_defaults(fn=concurrency_command)
    for name, description in (("discuss", "reach agreement on a proposal"), ("plan", "plan a task without executing it"),
                              ("review", "score a decision against the applicable rules"),
                              ("do", "execute settled milestones directly and compare independent proposals for material choices before execution and review")):
        cmd = sub.add_parser(name, help=description, description=description.capitalize() + ".")
        cmd.add_argument("prompt", nargs="*", help="Task or follow-up text. Use -f for a file.")
        cmd.add_argument("--name", help="name this conversation for show, watch and native dispatch")
        cmd.add_argument("--understanding", help="the host's public interpretation, constraints and next action")
        cmd.add_argument("-f", "--prompt-file", help="Read the prompt from this text file.")
        cmd.add_argument("-C", "--cd", default=".", help="Working directory for the task and its project settings.")
        cmd.add_argument("--context", action="append", help="additional context file")
        cmd.add_argument("--native", action="store_true", help="host is ready to dispatch native subagents from live events")
        readable.arguments(cmd)
        if name in ("discuss", "plan"):
            cmd.add_argument("--draft", help="proposal to review")
        if name in ("discuss", "review"):
            cmd.add_argument("--purpose", default="plan" if name == "discuss" else "work", help="Configured group name. See foreman config panels for discuss (default plan), or foreman config reviews for review (default work).")
        if name == "do":
            cmd.add_argument("--tier", choices=("low", "medium", "high", "ultra"), help="Routing tier for the default executor (default from workflow.tier).")
            cmd.add_argument("--mode", choices=("read", "write"), default="write", help="Outer permission limit for every stage (default write).")
        cmd.set_defaults(fn=capability)
    cmd = sub.add_parser("audit", help="view decisions or correct an exact decision in configuration")
    cmd.add_argument("action", nargs="?", choices=("list", "fix"), default="list", help="Operation to perform from the choices shown.")
    cmd.add_argument("identifier", nargs="?", help="Audit record ID for fix.")
    cmd.add_argument("decision", nargs="?", choices=("yes", "no"), help="Correct the identified decision to yes or no.")
    cmd.add_argument("--kind", help="Filter by recorded decision kind, e.g. discussion, stage, work or scratch.")
    cmd.add_argument("--since", help="audit lookback, e.g. 12h or 7d")
    cmd.add_argument("--uncertain", action="store_true", help="Show decisions that have no definite verdict.")
    cmd.add_argument("--project", action="store_true", help="Apply the change to project settings.")
    cmd.set_defaults(fn=audit_command)
    cmd = sub.add_parser("questions", help="inspect a pending chair, reviewer or workflow question")
    work = sub.add_parser("work", help="claim and execute one offered native subagent task")
    work.add_argument("id", help="Ticket ID from a native dispatch event.")
    work.set_defaults(fn=lambda a: sys.exit(native.work(a.id)))
    cmd.add_argument("id", nargs="?", help="Host question ID from foreman questions.")
    cmd.set_defaults(fn=questions)
    cmd = sub.add_parser("reply", help="answer one pending host question")
    cmd.add_argument("id", help="Host question ID from foreman questions.")
    cmd.add_argument("text", nargs="+", help="Answer to deliver to the waiting host question.")
    cmd.set_defaults(fn=lambda a: hostbridge.reply(a.id, " ".join(a.text)))
    cmd = sub.add_parser("supervise", help="attach supervision to a running conversation")
    cmd.add_argument("name", help="Conversation name from foreman sessions.")
    cmd.set_defaults(fn=attach)


def concurrency_command(args):
    config = store.load_config()
    parallel.set_limits(config, args.values, args.agent)
    print(json.dumps(parallel.limits(config, args.agent), ensure_ascii=False))


def questions(args):
    items = hostbridge.requests()
    if args.id and args.id not in items:
        raise ValueError("no such pending host question")
    print(json.dumps(items[args.id] if args.id else items, ensure_ascii=False, indent=2))
    for identifier in ([args.id] if args.id else items):
        if items[identifier].get("answer") is None:
            print(f'Answer with: foreman reply {identifier} "<answer>"', file=sys.stderr)
    if not items:
        print("No pending host questions. For tool permissions, see foreman approvals.", file=sys.stderr)


def audit_command(args):
    if args.action == "fix":
        if not args.identifier or not args.decision:
            raise ValueError("audit fix needs an id and yes or no")
        audit.correct(args.identifier, args.decision == "yes", "project" if args.project else "global")
        return
    since = None
    if args.since:
        if args.since[-1:] not in ("h", "d"):
            raise ValueError("--since needs hours (12h) or days (7d)")
        hours = float(args.since[:-1]) * (24 if args.since.endswith("d") else 1)
        since = store.now() - timedelta(hours=hours)
    for event in audit.records():
        if since and store.parse_time(event["at"]) < since:
            continue
        if (not args.kind or event["kind"] == args.kind) and (not args.uncertain or event["decision"] is None):
            print(json.dumps(event, ensure_ascii=False))


def attach(args):
    from .run import is_running, load_sessions
    rec = load_sessions().get(args.name)
    if not rec or not is_running(rec):
        raise ValueError("the named conversation is not running")
    if rec.get("role_input"):
        raise ValueError("review roles do not start nested supervisors")
    config = store.load_config(rec.get("home_folder") or rec["cd"])
    job = argparse.Namespace(run_name=args.name, cd=rec["cd"], fixed_context=rec.get("fixed_context", {}))
    with roles.lifetime(job):
        supervise.follow(config, all_providers(config), job, job.roles.stop, attached=True)


def capability(args):
    from .run import read_prompt, unique_name
    task = read_prompt(args.prompt, args.prompt_file)
    if not task:
        raise ValueError("supply a task or pipe it to stdin")
    config = store.load_config(args.cd)
    providers = all_providers(config)
    if args.cmd == "review" and args.purpose not in config["reviews"]:
        raise ValueError(f"unknown review group: {args.purpose}")
    if args.cmd == "discuss" and args.purpose not in config["panels"]:
        raise ValueError(f"unknown discussion group: {args.purpose}")
    cd = str(Path(args.cd).expanduser().resolve(strict=True))
    extra = [Path(f).expanduser().read_text(encoding="utf-8") for f in args.context or ()]
    task = "\n\n".join([*extra, task])
    job = argparse.Namespace(cd=cd, run_name=args.name or unique_name(args.cmd), task_summary=task,
                             fixed_context=readable.blocks(config, cd, args.rules, args.memory, task, args.requirement),
                             timeout=config["default_timeout_seconds"])
    def report(stage, message):
        activity.publish(job.run_name, stage, message)
    native_wait = config["display"]["native_claim_seconds"] if args.native and config["display"]["native_subagents"] == "auto" else 0
    def register_task(sessions):
        if job.run_name in sessions:
            raise ValueError(f"conversation {job.run_name} already exists; choose another name")
        sessions[job.run_name] = {"kind":args.cmd, "cd":cd, "objective":task, "fixed_context":job.fixed_context,
                                  "last":store.stamp(store.now()), "turns":0, "native_claim_seconds":native_wait, "host_scope":parallel.host()}
    parallel.overrides(config, args.concurrency)
    store.update_json(store.SESSIONS_FILE, register_task)
    parallel.set_limits(config, args.concurrency, job.run_name)
    with activity.live(job.run_name, config["display"]["live_dialogue"]), roles.lifetime(job):
        report("Task", task)
        if args.understanding:
            report("Understanding and next action", args.understanding)
        print(f"foreman watch {job.run_name} --dialogue -f", file=sys.stderr, flush=True)
        if args.cmd == "review":
            verdict = panel.review(config, providers, job, args.purpose, task)
            audit.record(job, args.purpose, task, verdict, source="review")
            result = verdict
            ok = verdict["decision"] is True
        elif args.cmd == "do":
            result = workflow.execute(config, providers, job, task, args.tier or config["workflow"]["tier"], args.mode, report)
            ok = True
        elif args.cmd == "plan":
            result = workflow.plan(config, providers, job, task, args.draft)
            ok = result["status"] in panel.ACCEPTED
            if ok:
                workflow.roadmap(result["draft"], config["workflow"]["max_stages"])
        else:
            result = panel.discuss(config, providers, job, args.purpose, task, args.draft)
            ok = result["status"] in panel.ACCEPTED
        report("Outcome", result.get("status") or ("complete" if ok else "unresolved"))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not ok:
        raise SystemExit(1)
