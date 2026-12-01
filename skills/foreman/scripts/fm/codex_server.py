"""Codex runs whose approvals the approval chain answers, over `codex app-server` (JSON-RPC 2.0 on
stdio, the protocol the Codex apps use).

initialize -> thread/start (or thread/resume) with the run's sandbox and approval policy
"untrusted" (Codex asks before anything it doesn't trust) -> turn/start; answer
item/commandExecution/requestApproval, item/fileChange/requestApproval and
item/permissions/requestApproval (and their v1 forms) through approval.decide; follow item and
turn notifications until turn/completed.
"""
import json
import shutil
import threading
import time
from pathlib import Path

from . import approval, consult, inbox
from .acp import Client
from .backends import Result, one_line
from .store import now

SANDBOX = {"read": "read-only", "write": "workspace-write", "full": "danger-full-access"}


def server_command(job):
    cmd = ["codex", "app-server"]
    base_url = getattr(job, "api_base_url", None)
    if base_url:                                  # an OpenAI-compatible endpoint, the key in FOREMAN_API_KEY
        provider = {"name": "foreman", "base_url": base_url, "env_key": "FOREMAN_API_KEY", "wire_api": "responses"}
        cmd += ["-c", "model_provider=foreman", "-c",
                "model_providers.foreman={" + ", ".join(f"{k}={json.dumps(v)}" for k, v in provider.items()) + "}"]
    return cmd


def run(config, job, model, prompt, run_dir, env, on_session, kill_tree):
    """One turn. Returns (Result, timed_out, returncode)."""
    res = Result()
    progress = open(run_dir / "progress.log", "a", encoding="utf-8")
    done = threading.Event()
    files = {}                                    # itemId -> paths of a pending file change
    state = {"answer": "", "status": None, "error": None}

    def say(line):
        progress.write(f"[{now():%H:%M:%S}] {line}\n")
        progress.flush()

    def ask(req):
        ok, _, _ = approval.decide(config, job, req, job.run_name, say)
        return ok

    def on_message(method, p):
        if method == "item/started":
            item = p.get("item") or {}
            if item.get("type") == "commandExecution":
                say("run: " + one_line(item.get("command") or "", 200))
            elif item.get("type") == "fileChange":
                files[item.get("id")] = [c.get("path") for c in item.get("changes") or [] if c.get("path")]
            return None
        if method == "item/completed":
            item = p.get("item") or {}
            kind = item.get("type")
            if kind == "agentMessage":
                state["answer"] = item.get("text") or state["answer"]
                say("say: " + one_line(item.get("text") or "", 400))
                res.saw_work = True
            elif kind == "commandExecution":
                res.commands.append((item.get("command") or "", item.get("exitCode")))
                res.saw_work = True
            elif kind == "fileChange":
                for c in item.get("changes") or []:
                    res.files.append(f"{c.get('kind', '?')} {c.get('path', '?')}")
            return None
        if method == "thread/tokenUsage/updated":
            total = (p.get("tokenUsage") or {}).get("total") or {}
            if total:
                cached = total.get("cachedInputTokens", 0) or 0
                res.tokens = {"input": total.get("inputTokens", 0) or 0, "cached_input": cached,
                              "output": (total.get("outputTokens", 0) or 0) + (total.get("reasoningOutputTokens", 0) or 0)}
                res.usage = (f"in {total.get('inputTokens', 0):,} (cached {cached:,}), out {total.get('outputTokens', 0):,}, "
                             f"reasoning {total.get('reasoningOutputTokens', 0):,}")
            return None
        if method == "error":
            err = p.get("error") or p
            if not p.get("willRetry"):
                res.errors.append(one_line((err.get("message") if isinstance(err, dict) else err) or p, 500))
            return None
        if method == "turn/completed":
            turn = p.get("turn") or {}
            state["status"], state["error"] = turn.get("status"), turn.get("error")
            done.set()
            return None
        # Requests: approvals.
        if method in ("item/commandExecution/requestApproval", "execCommandApproval"):
            cmd = p.get("command")
            cmd = " ".join(cmd) if isinstance(cmd, list) else (cmd or "")
            ok = ask(approval.Request("execute", p.get("reason") or cmd, command=cmd, raw=p))
            if method == "execCommandApproval":
                return {"decision": "approved" if ok else "denied"}
            return {"decision": "accept" if ok else "decline"}
        if method in ("item/fileChange/requestApproval", "applyPatchApproval"):
            paths = files.get(p.get("itemId")) or list((p.get("fileChanges") or {}).keys()) or \
                ([p["grantRoot"]] if p.get("grantRoot") else [])
            ok = ask(approval.Request("edit", p.get("reason") or "file change", paths=paths, raw=p))
            if method == "applyPatchApproval":
                return {"decision": "approved" if ok else "denied"}
            return {"decision": "accept" if ok else "decline"}
        if method == "item/permissions/requestApproval":
            ok = ask(approval.Request("other", f"more permissions: {one_line(json.dumps(p.get('permissions')), 200)} "
                                               f"{p.get('reason') or ''}", raw=p))
            return {"permissions": p.get("permissions") if ok else {}, "scope": "turn"}
        if method == "item/tool/requestUserInput":
            return {"answers": consult.native_answers(config, job, p.get("questions") or [], say)}
        return None

    cmd = server_command(job)
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    client = Client(cmd, job.cd, env, run_dir, on_message)
    timed_out = False
    try:
        client.call("initialize", {"clientInfo": {"name": "foreman", "version": "1"}}, timeout=120)
        client.notify("initialized", {})
        # Read-only (also read-only with a few writable places): Codex's real read-only sandbox; its
        # requests to write those places come to the chain as escalations.
        sandbox = "read-only" if approval.read_only(job) else SANDBOX[job.mode]
        job.readonly_sandbox = sandbox == "read-only"
        settings = {"cwd": job.cd, "model": model, "approvalPolicy": "untrusted", "sandbox": sandbox}
        if sandbox == "workspace-write":
            settings["config"] = {"sandbox_workspace_write": {
                "network_access": True,
                "writable_roots": [str(Path(job.cd, d).resolve()) for d in job.add_dir or []]}}
        if job.resume and job.resume != "last":
            started = client.call("thread/resume", dict(settings, threadId=job.resume), timeout=120)
        else:
            started = client.call("thread/start", settings, timeout=120)
        tid = (started.get("thread") or {}).get("id") or started.get("threadId") or job.resume
        res.session = tid
        on_session(tid)
        say(f"started over codex app-server: {model} / {job.effort} / {job.mode} / approvals: "
            f"{' > '.join(approval.chain_of(config, job))}")
        text, deadline = prompt, (time.time() + job.timeout if job.timeout else None)
        while text is not None:                   # one turn per message: the prompt, then anything sent "now"
            done.clear()
            state.update(status=None, error=None)
            turn = {"threadId": tid, "input": [{"type": "text", "text": text}], "effort": job.effort, "model": model}
            if job.schema:
                turn["outputSchema"] = json.loads(open(job.schema, encoding="utf-8").read())
            started_turn = client.call("turn/start", turn, timeout=120)
            turn_id = (started_turn.get("turn") or {}).get("id") or started_turn.get("turnId")
            text, carry = None, []
            while not done.wait(1):
                if client.eof.is_set():
                    res.errors.append("codex app-server exited before the turn completed")
                    break
                for msg in inbox.take(job.run_name):
                    say("you: " + one_line(msg["text"], 300) + (" (now: interrupting)" if msg.get("now") else ""))
                    if msg.get("now"):
                        carry.append(msg)
                        client.call("turn/interrupt", {"threadId": tid, "turnId": turn_id}, timeout=20)
                    else:                         # next step: into the running turn
                        client.call("turn/steer", {"threadId": tid, "expectedTurnId": turn_id,
                                                   "input": [{"type": "text", "text": msg["text"]}]}, timeout=20)
                if deadline and time.time() > deadline:
                    timed_out = True
                    try:
                        client.call("turn/interrupt", {"threadId": tid, "turnId": turn_id}, timeout=20)
                    except (RuntimeError, TimeoutError, OSError):
                        pass
                    break
            carry += inbox.take(job.run_name) if not timed_out and not client.eof.is_set() else []
            if carry:
                text = inbox.joined(carry)        # a new turn for what came in after or interrupted this one
        res.final = state["answer"].strip()
        if state["status"] not in (None, "completed"):
            err = state["error"] or {}
            res.errors.append(one_line(f"turn {state['status']}: {err.get('message') if isinstance(err, dict) else err or ''}", 500))
        say(f"done ({state['status']})")
    except TimeoutError:
        timed_out = True
    except (RuntimeError, OSError) as e:
        res.errors.append(one_line(e, 500))
    finally:
        try:
            client.proc.stdin.close()
        except OSError:
            pass
        try:
            client.proc.wait(timeout=10)
        except Exception:
            kill_tree(client.proc)
        progress.close()
        client.log.close()
    return res, timed_out, client.proc.returncode or 0
