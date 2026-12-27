"""Agent Client Protocol (ACP) runs: the agent asks before it acts and the approval chain answers.

agy (`agy acp`) and Cursor (`cursor-agent acp`) speak ACP: JSON-RPC 2.0, one message per line on
stdio. foreman is the client: initialize, open (or load) a session, choose the model and mode,
send the prompt, follow session/update notifications (text, tool calls, usage) and answer
session/request_permission through approval.decide. Every message is kept in stdout.log; the
readable steps go to progress.log like any other run.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import threading
import time

from pathlib import Path

from . import activity, approval, inbox, models, parallel, readable, store
from .backends import Result, one_line
from .store import now

ACP_COMMAND = {"agy": ["agy", "acp"], "cursor": ["cursor-agent", "acp"]}
# Agents that write a run's model choice into the user's settings: (variable naming the folder, its
# default under the home, the settings file).
SETTINGS_HOME = {"cursor": ("CURSOR_CONFIG_DIR", ".cursor", "cli-config.json")}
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

    def close(self, kill_tree):
        """End the agent after its last turn; returns its exit code. One that does not leave by itself
        is stopped, and that says nothing about the turn: 0."""
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            return self.proc.wait(timeout=10) or 0
        except subprocess.TimeoutExpired:
            kill_tree(self.proc)
            return 0
        finally:
            self.reader.join(timeout=1)
            self.log.close()


def own_settings(home, env, folder):
    """The environment for an agent on the user's own sign-in, with a settings folder for this
    conversation alone, refreshed from the user's. These agents save the model chosen in a session as
    the default there, and sessions sharing a folder break each other's writes. Sessions live there too."""
    variable, default, name = home
    source = Path(env.get(variable) or Path.home() / default) / name
    store.private_dir(folder)
    if source.is_file():
        store.write_atomic(folder / name, source.read_text(encoding="utf-8"))
    return dict(env, **{variable: str(folder)})


def _words(text):
    """The words of a model id or a setting's value, whatever their order; one effort has two spellings."""
    return Counter(re.findall(r"[a-z0-9]+", text.lower().replace("extra-high", "xhigh")))


def _version(text):
    return re.findall(r"(?<![a-z0-9])\d+(?![a-z0-9])", text.lower())


def choose_model(client, sid, session, platform, model):
    """Select a catalog id. An agent that lists the id takes it whole. One that offers the model and
    its settings apart (session config options) gets the offered model that shares the most words with
    the id, whatever their order ("claude-4.6-opus-high" is "claude-opus-4-6"), then each remaining
    word as a setting: an option's value ("medium", "extra-high") or its name ("fast")."""
    offered = [m.get("modelId") for m in (session.get("models") or {}).get("availableModels") or []]
    options = session.get("configOptions") or []
    values = lambda option: [v.get("value") for v in option.get("options") or []]
    picker = next((o for o in options if o.get("category") == "model"), None)
    if picker is None or (model in offered and model not in values(picker)):
        client.call("session/set_model", {"sessionId": sid, "modelId": model}, timeout=60)
        return
    asked, version = _words(model), _version(model)
    base = next((v["value"] for v in picker["options"] if (v.get("name") or "").lower() == model.lower()), None)
    if base:                                      # named by its label ("auto")
        rest = Counter()
    else:
        fits = [v for v in values(picker) if not _words(v) - asked and _version(v) == version[:len(_version(v))]]
        if not fits:
            raise RuntimeError(f"the agent does not offer model {model}")
        base = max(fits, key=lambda v: sum(_words(v).values()))
        rest = asked - _words(base) - _words(platform)       # Cursor names some models "cursor-..."

    def choose(option, value):
        return client.call("session/set_config_option", {"sessionId": sid, "configId": option, "value": value},
                           timeout=60).get("configOptions") or []
    settings = [o for o in choose(picker["id"], base) if o.get("category") not in ("model", "mode")]
    wanted = {o["id"]: "false" for o in settings if o["id"] in models.VARIANT_WORDS and "false" in values(o)}
    choices = [(_words(v), o["id"], v) for o in settings for v in values(o)]
    choices += [(_words(o["id"]), o["id"], "true") for o in settings if "true" in values(o)]
    for words, option, value in sorted(choices, key=lambda c: -sum(c[0].values())):
        if not words - rest:
            wanted[option] = value
            rest -= words
    if not any(v in models.LEVELS for o in settings for v in values(o)):
        rest -= Counter(models.EFFORT_WORDS)       # a model without an effort setting has just the one
    if rest:
        raise RuntimeError(f"the agent offers {base} without '{' '.join(rest)}'")
    for option, value in wanted.items():
        choose(option, value)


def run(config, job, provider_name, model, prompt, run_dir, env, on_session, kill_tree):
    """One turn over ACP. Returns (Result, timed_out, returncode)."""
    res = Result()
    progress = open(run_dir / "progress.log", "a", encoding="utf-8")
    words = []                                    # the answer: text since the last tool call
    denied = []
    calls = {}                                    # tool call id -> its input, as first announced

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
                calls[u.get("toolCallId")] = u.get("rawInput")
                flush()
                words.clear()
                title = u.get("title") or u.get("name") or "tool"
                res.commands.append((one_line(title, 200), None))
                say("run: " + one_line(title, 200))
                res.saw_work = True
            return None
        if method == "session/request_permission":
            tc = params.get("toolCall") or {}
            # Cursor's request carries only a title; the input came with the tool call.
            raw = tc.get("rawInput") or tc.get("args") or calls.get(tc.get("toolCallId")) or {}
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
    settings = None
    if provider_name in SETTINGS_HOME and job.child_env is None:       # an extra account has a home of its own
        settings = run_dir.parent / f"{provider_name}-settings"
        env = own_settings(SETTINGS_HOME[provider_name], env, settings)
    client = Client(cmd, job.cd, env, run_dir, on_request, parallel.limits(config, job.run_name)["approval"])
    timed_out = False
    try:
        client.call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
            "_meta": {"parameterizedModelPicker": True}}}, timeout=120)     # Cursor: model settings apart
        if job.resume and job.resume != "last":
            session = client.call("session/load", {"sessionId": job.resume, "cwd": job.cd, "mcpServers": []}, timeout=120)
            sid = job.resume
        else:
            session = client.call("session/new", {"cwd": job.cd, "mcpServers": [],
                                                  **({"additionalDirectories": job.add_dir} if job.add_dir else {})},
                                  timeout=120)
            sid = session["sessionId"]
        res.session = sid
        on_session(sid)
        choose_model(client, sid, session, provider_name, model)
        if job.mode == "read" and provider_name == "cursor":
            try:
                client.call("session/set_mode", {"sessionId": sid, "modeId": "ask"}, timeout=60)
            except (RuntimeError, TimeoutError):
                pass
        text = (approval.READ_NOTE if job.mode == "read" else "") + prompt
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
        resumed = False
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
                    if stop == "end_turn" and denied and not resumed and not "".join(words).strip():
                        # agy ends its turn at a refusal: tell it what was refused and let it go on, once.
                        resumed = True
                        text = ("Refused: " + "; ".join(denied) + "\nDo not retry it. Go on with the rest of the "
                                "task without it, then give the answer that was asked for.")
                        say("the turn ended at a refusal: asked it to go on")
                        continue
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
        returncode = client.close(kill_tree)
        progress.close()
        if settings and getattr(job, "single_turn", False):       # nothing resumes it
            shutil.rmtree(settings, ignore_errors=True)
    return res, timed_out, returncode
