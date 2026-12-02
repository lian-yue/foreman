"""Agent Client Protocol (ACP) runs: the agent asks before it acts and the approval chain answers.

agy (`agy acp`) and Cursor (`cursor-agent acp`) speak ACP: JSON-RPC 2.0, one message per line on
stdio. foreman is the client: initialize, open (or load) a session, choose the model and mode,
send the prompt, follow session/update notifications (text, tool calls, usage) and answer
session/request_permission through approval.decide. Every message is kept in stdout.log; the
readable steps go to progress.log like any other run.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import subprocess
import threading
import time

from . import activity, approval, inbox, parallel, readable
from .backends import Result, one_line
from .store import now

ACP_COMMAND = {"agy": ["agy", "acp"], "cursor": ["cursor-agent", "acp"]}
# ACP tool kinds -> the approval request kinds.
KINDS = {"execute": "execute", "edit": "edit", "delete": "edit", "move": "edit", "read": "read", "search": "read",
         "fetch": "fetch", "think": "read"}


# The safe answer to each approval request when deciding it failed: refuse.
REFUSALS = {"session/request_permission": {"outcome": {"outcome": "cancelled"}},
            "item/commandExecution/requestApproval": {"decision": "decline"},
            "item/fileChange/requestApproval": {"decision": "decline"},
            "execCommandApproval": {"decision": "denied"}, "applyPatchApproval": {"decision": "denied"},
            "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"}}


RUNNING = []                                       # agent processes of this foreman process


class Client:
    def __init__(self, cmd, cwd, env, run_dir, on_request, workers):
        self.log = open(run_dir / "stdout.log", "w", encoding="utf-8")
        self.eof = threading.Event()
        self.proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=open(run_dir / "stderr.log", "w", encoding="utf-8"), text=True,
                                     encoding="utf-8", errors="replace", bufsize=1,
                                     **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                                        else {"start_new_session": True}))
        self.on_request, self.next_id, self.replies = on_request, 0, {}
        self.cond, self.lock = threading.Condition(), threading.Lock()
        RUNNING.append(self.proc)                  # stopped with foreman (see run.stop_on_signal)
        self.requests = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="foreman-permission")
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _send(self, msg):
        with self.lock:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def _read(self):
        for line in self.proc.stdout:
            self.log.write(line)
            self.log.flush()
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "id" in msg and "method" not in msg:
                with self.cond:
                    self.replies[msg["id"]] = msg
                    self.cond.notify_all()
            elif "method" in msg:
                # A request needs an answer (permission, or something we don't offer); a notification doesn't.
                if "id" in msg:
                    self.requests.submit(self._handle, msg)
                else:
                    self.on_request(msg["method"], msg.get("params") or {})
        with self.cond:
            self.replies["eof"] = True
            self.cond.notify_all()
        self.eof.set()
        self.requests.shutdown(wait=False, cancel_futures=True)

    def _handle(self, msg):
        """Answer one request from the agent. Whatever goes wrong here, the agent gets an answer (a
        refusal for permission requests) instead of waiting forever."""
        method = msg["method"]
        try:
            result = self.on_request(method, msg.get("params") or {})
        except Exception as e:                     # noqa: BLE001 - must always answer
            result = REFUSALS.get(method)
            if result is None:
                self._reply_error(msg, f"foreman failed to answer: {e}")
                return
        if result is None:
            self._reply_error(msg, "not supported")
            return
        try:
            self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        except (OSError, ValueError):
            pass

    def _reply_error(self, msg, text):
        try:
            self._send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": text}})
        except (OSError, ValueError):
            pass

    def call(self, method, params, timeout=None):
        self.next_id += 1
        rid = self.next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.time() + timeout if timeout else None
        with self.cond:
            while rid not in self.replies and "eof" not in self.replies:
                left = deadline - time.time() if deadline else None
                if left is not None and left <= 0:
                    raise TimeoutError(method)
                self.cond.wait(left if left is not None else 5)
        reply = self.replies.get(rid)
        if reply is None:
            raise RuntimeError(f"the agent exited during {method}")
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error'].get('message')}")
        return reply.get("result") or {}

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})


def run(config, job, provider_name, model, prompt, run_dir, env, on_session, kill_tree):
    """One turn over ACP. Returns (Result, timed_out, returncode)."""
    res = Result()
    progress = open(run_dir / "progress.log", "a", encoding="utf-8")
    words = []                                    # the answer: text since the last tool call
    denied = []

    def say(line):
        progress.write(f"[{now():%H:%M:%S}] {line}\n")
        progress.flush()

    def flush():
        if "".join(words).strip():
            readable.record(run_dir, "Agent", "".join(words), relay=False)
            say("say: " + one_line("".join(words), 400))

    prompting = threading.Event()               # updates before the prompt are a replay (session/load)

    def on_request(method, params):
        if method == "session/update":
            if not prompting.is_set():
                return None
            u = params.get("update") or {}
            kind = u.get("sessionUpdate")
            if kind == "agent_message_chunk":
                delta = (u.get("content") or {}).get("text") or ""
                activity.publish(job.run_name, "speech", delta)
                words.append(delta)
                res.saw_work = True
            elif kind == "tool_call":
                flush()
                words.clear()
                title = u.get("title") or u.get("name") or "tool"
                res.commands.append((one_line(title, 200), None))
                say("run: " + one_line(title, 200))
                res.saw_work = True
            return None
        if method == "session/request_permission":
            tc = params.get("toolCall") or {}
            raw = tc.get("rawInput") or tc.get("args") or {}
            raw = raw if isinstance(raw, dict) else {"command": str(raw)}
            req = approval.Request(
                kind=KINDS.get(tc.get("kind"), "other"), title=tc.get("title") or tc.get("name") or "",
                command=raw.get("CommandLine") or raw.get("command") or (tc.get("title") if tc.get("kind") == "execute" else ""),
                paths=[loc.get("path") for loc in tc.get("locations") or [] if loc.get("path")]
                or [v for k, v in raw.items() if k.lower() in ("path", "file_path", "targetfile", "absolutepath") and isinstance(v, str)],
                raw=tc, escalation=raw.get("BypassSandbox") is True)    # agy: run it outside its sandbox
            ok, _, why = approval.decide(config, job, req, job.run_name, say)
            if not ok:
                denied.append(f"{req.kind}: {one_line(req.subject(), 120)} ({why})")
            options = params.get("options") or []
            want = ("allow_once", "allow_always") if ok else ("reject_once", "reject_always")
            pick = next((o for o in options if o.get("kind") in want), None)
            if pick is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
        return None                               # fs/terminal requests: we offer neither

    cmd = list(ACP_COMMAND[provider_name])
    # Commands restricted to the folder, as without approvals. Not for a read-only run: every command
    # there asks and only the read-only list (or an approver) lets one run, so the sandbox would add
    # nothing but cutting the network, which ACP can't open (no --settings for read_url grants).
    if provider_name == "agy" and job.mode != "full" and not approval.read_only(job):
        cmd.append("--sandbox")
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    client = Client(cmd, job.cd, env, run_dir, on_request, parallel.limits(config, job.run_name)["approval"])
    timed_out = False
    try:
        client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}, timeout=120)
        if job.resume and job.resume != "last":
            client.call("session/load", {"sessionId": job.resume, "cwd": job.cd, "mcpServers": []}, timeout=120)
            sid = job.resume
        else:
            sid = client.call("session/new", {"cwd": job.cd, "mcpServers": [],
                                              **({"additionalDirectories": job.add_dir} if job.add_dir else {})},
                              timeout=120)["sessionId"]
        res.session = sid
        on_session(sid)
        client.call("session/set_model", {"sessionId": sid, "modelId": model}, timeout=60)
        if job.mode == "read" and provider_name == "cursor":
            try:
                client.call("session/set_mode", {"sessionId": sid, "modeId": "ask"}, timeout=60)
            except (RuntimeError, TimeoutError):
                pass
        text = ("READ-ONLY TASK: do not create, edit or delete any file.\n\n" if job.mode == "read" else "") + prompt
        if "--sandbox" in cmd:
            # The sandbox has no network and ACP can't open it: say how to get it (the request to run
            # outside the sandbox goes to the approval chain; commands that write nothing pass).
            text += ("\n\nShell commands run in a sandbox without network access. When a command needs "
                     "the network (fetching a standard, an RFC or docs, downloading), request to run it "
                     "outside the sandbox; prefer commands that only read, e.g. curl to stdout.")
        say(f"started over ACP: {provider_name} / {model} / approvals: {' > '.join(approval.chain_of(config, job))}")
        prompting.set()
        stop_watch = threading.Event()

        def watch_now():                          # a message sent with --now: cancel the running turn
            while not stop_watch.wait(1):
                if inbox.waiting(job.run_name, now_only=True):
                    say("you sent a message with --now: cancelling the current turn")
                    try:
                        client.notify("session/cancel", {"sessionId": sid})
                    except OSError:
                        return
                    stop_watch.wait(5)
        threading.Thread(target=watch_now, daemon=True).start()
        try:
            while True:
                result = client.call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
                                     timeout=job.timeout or None)
                stop = result.get("stopReason")
                if stop != "end_turn" and not (stop == "cancelled" and inbox.waiting(job.run_name, now_only=True)):
                    res.errors.append(f"stopReason: {stop}" if stop else "missing ACP stopReason")
                    break
                msgs = inbox.take(job.run_name)
                if not msgs:
                    break
                flush()                           # what came in during that turn: the next turn, same session
                words.clear()
                text = inbox.joined(msgs)
                readable.record(run_dir, "Dispatcher", text)
                say("you: " + one_line(text, 300))
        finally:
            stop_watch.set()
        flush()
        res.final = "".join(words).strip() if stop == "end_turn" else ""
        if not res.final and stop == "end_turn" and denied:
            res.errors.append("no reply after permission was denied: " + "; ".join(denied))
        u = result.get("usage") or {}
        if u:
            cached = u.get("cachedReadTokens", 0) or 0
            res.tokens = {"input": (u.get("inputTokens", 0) or 0) + cached, "cached_input": cached,
                          "output": (u.get("outputTokens", 0) or 0) + (u.get("thoughtTokens", 0) or 0)}
            res.usage = f"in {u.get('inputTokens', 0):,} (cache read {cached:,}), out {u.get('outputTokens', 0):,}, thinking {u.get('thoughtTokens', 0):,}"
        say(f"done ({stop})")
    except TimeoutError:
        timed_out = True
        try:
            client.notify("session/cancel", {"sessionId": res.session})
        except OSError:
            pass
        flush()
        res.final = "".join(words).strip()
    except (RuntimeError, OSError) as e:
        res.errors.append(one_line(e, 500))
    finally:
        try:
            client.proc.stdin.close()
        except OSError:
            pass
        try:
            client.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            kill_tree(client.proc)
        progress.close()
        client.log.close()
    return res, timed_out, client.proc.returncode or 0
