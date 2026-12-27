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

from . import activity, approval, consult, inbox, parallel, readable, scratch, seatbelt
from .acp import Client
from .backends import Result, codex_final_text, one_line
from .store import now

SANDBOX = {"read": "read-only", "write": "workspace-write", "full": "danger-full-access"}


class TurnUsage:
    """Count only this turn's updates. The thread total on resume also contains older turns."""

    fields = ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")

    def __init__(self):
        self.previous = None
        self.counts = dict.fromkeys(self.fields, 0)

    def observe(self, total, last):
        current = {k: total[k] for k in self.fields}
        if self.previous is None or any(current[k] < self.previous[k] for k in self.fields):
            increment = last
        else:
            increment = {k: current[k] - self.previous[k] for k in self.fields}
        for k in self.fields:
            self.counts[k] += increment[k]
        self.previous = current


def server_command(job):
    cmd = ["codex", "app-server"]
    base_url = getattr(job, "api_base_url", None)
    if base_url:                                  # an OpenAI-compatible endpoint, the key in FOREMAN_API_KEY
        provider = {"name": "foreman", "base_url": base_url, "env_key": "FOREMAN_API_KEY", "wire_api": "responses"}
        cmd += ["-c", "model_provider=foreman", "-c",
                "model_providers.foreman={" + ", ".join(f"{k}={json.dumps(v)}" for k, v in provider.items()) + "}"]
    return seatbelt.wrap(job, cmd)


def run(config, job, model, prompt, run_dir, env, on_session, kill_tree):
    """One turn. Returns (Result, timed_out, returncode)."""
    res = Result()
    progress = open(run_dir / "progress.log", "a", encoding="utf-8")
    done = threading.Event()
    files = {}                                    # itemId -> paths of a pending file change
    state = {"answer": "", "status": None, "error": None}
    usage_by_turn = {}
    requested_turns = []
    turn_lock = threading.Lock()
    active_turn = None
    early_events = None

    def say(line):
        progress.write(f"[{now():%H:%M:%S}] {line}\n")
        progress.flush()

    def ask(req):
        ok, _, _ = approval.decide(config, job, req, job.run_name, say)
        return ok

    streamed = set()
    def turn_event(method, p):
        event_turn = p.get("turnId") or (p.get("turn") or {}).get("id")
        if event_turn and event_turn != active_turn:
            return
        if method == "item/agentMessage/delta" and p.get("delta"):
            streamed.add(p.get("itemId"))
            activity.publish(job.run_name, "speech", p["delta"])
            return None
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
                state["answer"] = codex_final_text(item) or state["answer"]
                readable.record(run_dir, "Agent", item.get("text"), relay=item.get("id") not in streamed)
                streamed.discard(item.get("id"))
                say("say: " + one_line(item.get("text") or "", 400))
                res.saw_work = True
            elif kind == "commandExecution":
                res.commands.append((item.get("command") or "", item.get("exitCode")))
                res.saw_work = True
            elif kind == "fileChange":
                for c in item.get("changes") or []:
                    res.files.append(f"{c.get('kind', '?')} {c.get('path', '?')}")
            return None
        if method == "error" and not p.get("willRetry"):
            err = p.get("error") or p
            res.errors.append(one_line((err.get("message") if isinstance(err, dict) else err) or p, 500))
        if method == "turn/completed":
            turn = p.get("turn") or {}
            state["status"], state["error"] = turn.get("status"), turn.get("error")
            done.set()

    def on_message(method, p):
        if method == "account/rateLimits/updated":
            from .providers import Codex
            limits = p.get("rateLimits") or {}
            if isinstance(limits, dict) and limits.get("limitId") in (None, "codex"):
                rows = Codex.quota_windows(limits)
                if rows:
                    res.quota_windows = rows
            return None
        if method in ("item/agentMessage/delta", "item/started", "item/completed", "error", "turn/completed"):
            if p.get("threadId") and p["threadId"] != res.session:
                return None
            with turn_lock:
                if early_events is not None:
                    early_events.append((method, p))
                elif active_turn is not None:
                    turn_event(method, p)
            return None
        if method == "thread/tokenUsage/updated":
            usage = p.get("tokenUsage") or {}
            total, last = usage.get("total"), usage.get("last")
            if p.get("threadId") and p.get("turnId") and all(
                    isinstance(row, dict) and all(type(row.get(k)) is int and row[k] >= 0 for k in TurnUsage.fields)
                    for row in (total, last)):
                key = (p["threadId"], p["turnId"])
                if key not in usage_by_turn:
                    usage_by_turn[key] = TurnUsage()
                usage_by_turn[key].observe(total, last)
            return None
        # Requests: approvals.
        if method in ("item/commandExecution/requestApproval", "execCommandApproval"):
            cmd = p.get("command")
            cmd = " ".join(cmd) if isinstance(cmd, list) else (cmd or "")
            ok = ask(approval.Request("execute", p.get("reason") or cmd, command=cmd, raw=p, escalation=True))
            if method == "execCommandApproval":
                return {"decision": "approved" if ok else "denied"}
            return {"decision": "accept" if ok else "decline"}
        if method in ("item/fileChange/requestApproval", "applyPatchApproval"):
            paths = files.get(p.get("itemId")) or list((p.get("fileChanges") or {}).keys()) or \
                ([p["grantRoot"]] if p.get("grantRoot") else [])
            ok = ask(approval.Request("edit", p.get("reason") or "file change", paths=paths, raw=p, escalation=True))
            if method == "applyPatchApproval":
                return {"decision": "approved" if ok else "denied"}
            return {"decision": "accept" if ok else "decline"}
        if method == "item/permissions/requestApproval":
            ok = ask(approval.Request("other", f"more permissions: {one_line(json.dumps(p.get('permissions')), 200)} "
                                               f"{p.get('reason') or ''}", raw=p, escalation=True))
            return {"permissions": p.get("permissions") if ok else {}, "scope": "turn"}
        if method == "item/tool/requestUserInput":
            return {"answers": consult.native_answers(config, job, p.get("questions") or [], say)}
        return None

    cmd = server_command(job)
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    client = Client(cmd, job.cd, env, run_dir, on_message, parallel.limits(config, job.run_name)["approval"])
    timed_out = False
    try:
        own_sandbox = bool(getattr(job, "seatbelt", None))
        prompt = seatbelt.brief(job, prompt)
        roots = scratch.shell_roots(config, job) if approval.read_only(job) and not own_sandbox else []
        initialize = {"clientInfo": {"name": "foreman", "version": "1"}}
        if roots:
            initialize["capabilities"] = {"experimentalApi": True}
        client.call("initialize", initialize, timeout=120)
        client.notify("initialized", {})
        # Read-only (also read-only with a few writable places): Codex's real read-only sandbox; its
        # requests to write those places come to the chain as escalations.
        sandbox = "read-only" if approval.read_only(job) else SANDBOX[job.mode]
        job.readonly_sandbox = sandbox == "read-only"
        # on-request: every command runs inside Codex's sandbox without asking; a request comes only
        # when the agent wants to leave it, and an allowed request runs outside it (an escalation).
        # ("untrusted" asks for most commands, but an accepted one also runs outside the sandbox,
        # and the user's own Codex rules let commands like `git commit` skip asking: read-only
        # runs could write.)
        settings = {"cwd": job.cd, "model": model, "approvalPolicy": "on-request", "sandbox": sandbox}
        if own_sandbox:
            # Foreman's sandbox around the whole process sets the limits: nothing to ask, nothing to leave.
            settings.update(approvalPolicy="never", sandbox=SANDBOX["full"])
        if roots:
            settings.pop("sandbox")
            settings.update(permissions="foreman-scratch", config={"permissions": {
                "foreman-scratch": scratch.codex_profile(config, job, roots)}})
        if sandbox == "workspace-write" and not own_sandbox:
            settings["config"] = {"sandbox_workspace_write": {
                "network_access": True,
                "writable_roots": [str(Path(job.cd, d).resolve()) for d in job.add_dir or []]}}
        if job.resume and job.resume != "last":
            started = client.call("thread/resume", dict(settings, threadId=job.resume), timeout=120)
        else:
            # Nothing resumes a single-turn run: its thread is not saved (saved ones show up in
            # Codex's session lists).
            started = client.call("thread/start", dict(settings, ephemeral=True) if getattr(job, "single_turn", False)
                                  else settings, timeout=120)
        tid = (started.get("thread") or {}).get("id") or started.get("threadId") or job.resume
        res.session = tid
        on_session(tid)
        say(f"started over codex app-server: {model} / {job.effort} / {job.mode} / approvals: "
            f"{' > '.join(approval.chain_of(config, job))}")
        text, deadline = prompt, (time.time() + job.timeout if job.timeout else None)
        images = [{"type": "localImage", "path": str(Path(i).expanduser().resolve())} for i in job.image or []]
        while text is not None:                   # one turn per message: the prompt, then anything sent "now"
            with turn_lock:
                active_turn, early_events = None, []
                done.clear()
                state.update(answer="", status=None, error=None)
            turn = {"threadId": tid, "input": [{"type": "text", "text": text}] + images, "effort": job.effort, "model": model}
            images = []                           # attached to the first turn only
            if sandbox == "read-only" and not roots and not own_sandbox:
                # Read-only limits writing, not the network (the thread's read-only sandbox has none;
                # only a turn's sandboxPolicy can turn it on).
                turn["sandboxPolicy"] = {"type": "readOnly", "networkAccess": True}
            if job.schema:
                turn["outputSchema"] = json.loads(open(job.schema, encoding="utf-8").read())
            started_turn = client.call("turn/start", turn, timeout=120)
            turn_id = (started_turn.get("turn") or {}).get("id") or started_turn.get("turnId")
            if not turn_id:
                raise RuntimeError("Codex turn/start returned no turn id")
            requested_turns.append((tid, turn_id))
            # Notifications can arrive before the RPC caller receives its turn id.
            with turn_lock:
                active_turn = turn_id
                for method, payload in early_events:
                    turn_event(method, payload)
                early_events = None
            text, carry = None, []
            while not done.wait(1):
                if client.eof.is_set():
                    res.errors.append("codex app-server exited before the turn completed")
                    break
                for msg in inbox.take(job.run_name):
                    readable.record(run_dir, msg.get("source", "Dispatcher"), msg["text"])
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
            if timed_out or (client.eof.is_set() and not done.is_set()):
                break
            if state["status"] != "completed" and not (state["status"] == "interrupted" and carry):
                err = state["error"] or {}
                res.errors.append(one_line(f"turn {state['status']}: {err.get('message') if isinstance(err, dict) else err or ''}", 500))
                break
            carry += inbox.take(job.run_name)
            if carry:
                text = inbox.joined(carry)        # a new turn for what came in after or interrupted this one
        if state["status"] == "completed":
            res.final = state["answer"].strip()
        say(f"done ({state['status']})")
    except TimeoutError:
        timed_out = True
    except (RuntimeError, OSError) as e:
        res.errors.append(one_line(e, 500))
    finally:
        returncode = client.close(kill_tree)
        progress.close()
    observed = [usage_by_turn[key].counts for key in requested_turns if key in usage_by_turn]
    if observed:
        counts = {k: sum(row[k] for row in observed) for k in TurnUsage.fields}
        res.tokens = {"input": counts["inputTokens"], "cached_input": counts["cachedInputTokens"],
                      "output": counts["outputTokens"]}
        res.usage = (f"in {counts['inputTokens']:,} (cached {counts['cachedInputTokens']:,}), "
                     f"out {counts['outputTokens']:,}, reasoning {counts['reasoningOutputTokens']:,}")
    return res, timed_out, returncode
