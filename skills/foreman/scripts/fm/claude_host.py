"""Claude Code runs whose permission prompts the approval chain answers.

Claude Code in print mode with `--permission-prompts host --permission-prompt-tool stdio` and
stream-json in both directions: foreman sends an initialize control request and the prompt, the CLI
asks `can_use_tool` for anything its permission mode would prompt for, and foreman answers allow
or deny from approval.decide. Output is the usual stream-json, kept in stdout.log and parsed by the
claude backend like any other run.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from . import approval, inbox, parallel, readable, scratch
from .acp import RUNNING
from .store import now

TOOL_KINDS = {"Bash": "execute", "BashOutput": "read", "KillShell": "execute", "Edit": "edit", "MultiEdit": "edit",
              "Write": "edit", "NotebookEdit": "edit", "Read": "read", "Glob": "read", "Grep": "read", "LS": "read",
              "WebFetch": "fetch", "WebSearch": "fetch", "TodoWrite": "read", "Task": "other"}
# Flags of the plain run that decide permissions by themselves: the host decides instead.
PERMISSION_FLAGS = {"--permission-mode": 1, "--settings": 1, "--allowedTools": 1, "--dangerously-skip-permissions": 0}
# Claude Code's sandbox stays on (outside full mode), but sandboxed Bash still asks the host.
HOST_SANDBOX = json.dumps({"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": False,
                                       "allowUnsandboxedCommands": False,
                                       "network": {"allowedDomains": ["*"]}}})   # every host


def host_command(cmd, job, roots):
    out, skip = [], 0
    for i, arg in enumerate(cmd):
        if skip:
            skip -= 1
            continue
        if arg in PERMISSION_FLAGS:
            skip = PERMISSION_FLAGS[arg]
            continue
        out.append(arg)
    # An explicit permission mode: shared settings (defaultMode, allow rules) must not skip the host.
    out += ["--permission-mode", "default"]
    if job.mode != "full":
        settings = json.loads(HOST_SANDBOX)
        if approval.read_only(job):
            # Claude adds its working directory by default. Deny writes there at the shell
            # boundary; individual file-edit requests still use Foreman's scratch classifier.
            deny = [job.cd, *[str(Path(job.cd, p).resolve()) for p in job.add_dir or ()]]
            deny += [str(root / glob) for root in roots for glob in getattr(job, "scratch_exclusions", ())]
            settings["sandbox"]["filesystem"] = {"denyWrite": deny, "allowWrite": [str(p) for p in roots]}
        out += ["--settings", json.dumps(settings)]
    return out + ["--input-format", "stream-json", "--permission-prompts", "host", "--permission-prompt-tool", "stdio"]


def run(config, job, cmd, prompt, run_dir, env, kill_tree):
    """Return the exit code, timeout flag and whether any submitted turn lacks a result."""
    log = open(run_dir / "stdout.log", "w", encoding="utf-8")
    progress = open(run_dir / "progress.log", "a", encoding="utf-8")
    roots = scratch.shell_roots(config, job) if approval.read_only(job) else []
    job.scratch_exclusions = config.get("scratch", {}).get("not", [])
    proc = subprocess.Popen(host_command(cmd, job, roots), cwd=job.cd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=open(run_dir / "stderr.log", "w", encoding="utf-8"), text=True,
                            encoding="utf-8", errors="replace", bufsize=1,
                            **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                               else {"start_new_session": True}))
    RUNNING.append(proc)
    lock = threading.RLock()
    turns = {"sent": 0, "done": 0}

    def send(obj):
        with lock:
            if obj.get("type") == "user":
                turns["sent"] += 1
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

    def say(line):
        progress.write(f"[{now():%H:%M:%S}] {line}\n")
        progress.flush()

    def answer(msg):
        try:
            verdict = judge(msg)
        except Exception as e:                     # noqa: BLE001 - must always answer: refuse
            verdict = {"behavior": "deny", "message": f"foreman failed to decide: {e}"}
        try:
            send({"type": "control_response", "response": {"subtype": "success", "request_id": msg["request_id"],
                                                           "response": verdict}})
        except (OSError, ValueError):
            pass

    def judge(msg):
        req = msg.get("request") or {}
        name, inp = req.get("tool_name") or "", req.get("input") or {}
        r = approval.Request(kind=TOOL_KINDS.get(name, "other"), title=f"{name} {req.get('description') or ''}".strip(),
                             command=inp.get("command") or "",
                             paths=[v for k, v in inp.items() if k in ("file_path", "notebook_path", "path") and isinstance(v, str)],
                             raw=req)
        ok, _, why = approval.decide(config, job, r, job.run_name, say)
        return {"behavior": "allow", "updatedInput": inp} if ok else {"behavior": "deny", "message": f"denied: {why}"}

    send({"type": "control_request", "request_id": "foreman-init", "request": {"subtype": "initialize", "hooks": None}})
    send({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}})
    deadline = time.time() + job.timeout if job.timeout else None
    timed_out = False

    def watchdog():
        nonlocal timed_out
        while proc.poll() is None:
            if deadline and time.time() > deadline:
                timed_out = True
                kill_tree(proc)
                return
            time.sleep(1)
    threading.Thread(target=watchdog, daemon=True).start()

    def relay():
        """Messages sent while it runs: into Claude's input (it takes them after the current turn);
        --now interrupts the turn first."""
        while proc.poll() is None:
            with lock:
                if proc.stdin.closed:
                    return
                for msg in inbox.take(job.run_name):
                    readable.record(run_dir, msg.get("source", "Dispatcher"), msg["text"])
                    if msg.get("now"):
                        send({"type": "control_request", "request_id": f"foreman-int-{time.time()}",
                              "request": {"subtype": "interrupt"}})
                    say("you: " + msg["text"][:300] + (" (now: interrupting)" if msg.get("now") else ""))
                    send({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": msg["text"]}]}})
            time.sleep(1)
    threading.Thread(target=relay, daemon=True).start()
    requests = ThreadPoolExecutor(max_workers=parallel.limits(config, job.run_name)["approval"], thread_name_prefix="foreman-permission")
    for line in proc.stdout:
        log.write(line)
        log.flush()
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") == "control_request" and (msg.get("request") or {}).get("subtype") == "can_use_tool":
            requests.submit(answer, msg)
        elif msg.get("type") == "result":
            turns["done"] += 1
            time.sleep(1.5)                       # a message may be on its way in
            with lock:
                if turns["done"] >= turns["sent"] and not inbox.waiting(job.run_name):
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
    requests.shutdown(wait=False, cancel_futures=True)
    log.close()
    progress.close()
    return proc.returncode or 0, timed_out, turns["done"] < turns["sent"]
