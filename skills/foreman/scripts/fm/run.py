"""Running a task: try candidates in routing order until one takes it, then one clean report.

Per candidate: resolve the model, check it is usable, run it (a CLI agent, or a one-shot API
call), and read the outcome. Out of quota -> cooldown (reset + 1 min when known) and the next
candidate; rate limited (429 with a short wait) -> wait and retry the same one; signed out -> the
next candidate. Every turn of a named conversation is kept as a readable transcript (what was
asked, what the agent said and did, its answer), so a conversation can be read like a subagent's.
"""
import json
import os
from contextlib import contextmanager
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

from . import acp, activity, apis, approval, catalog, claude_host, codex_server, consult, errors, inbox, models, readable, roles, routing, seatbelt, status, store
from .backends import BACKENDS, ProgressLog, Result, one_line
from .gitdiff import changed_paths, git_snapshot
from .providers import AUTH_RE
from .request import host_platform, is_self

EXIT_OK, EXIT_FAILED, EXIT_NONE, EXIT_QUOTA, EXIT_AUTH, EXIT_NOT_ASKED, EXIT_SELF = 0, 1, 3, 4, 5, 6, 7
EXIT_QUESTION = 9            # paused: the agent asked the dispatcher something; answer with `foreman send`


class Outcome:
    def __init__(self, kind, cand=None, model=None, effort=None, res=None, run_dir=None, elapsed=0.0,
                 detail="", cost=None, changed=(), stderr=""):
        self.kind = kind            # ok | failed | timeout | quota | rate | auth | setup
        self.cand, self.model, self.effort, self.res = cand, model, effort, res or Result()
        self.run_dir, self.elapsed, self.detail, self.cost = run_dir, elapsed, detail, cost
        self.changed, self.stderr = list(changed), stderr
        self.tracked = False         # whether file changes could be seen (a git repository)
        self.question, self.ask_who = None, None   # a question the agent asked the dispatcher (paused)


# ---------------------------------------------------------------- sessions and transcripts

def load_sessions():
    return store.read_json(store.SESSIONS_FILE, {})


def note_session(name, **fields):
    def change(s):
        rec = s.setdefault(name, {"created": store.stamp(store.now()), "turns": 0})
        rec.update({k: v for k, v in fields.items() if v is not None})
        rec["last"] = store.stamp(store.now())
        forget_old(s)
    store.update_json(store.SESSIONS_FILE, change)


def forget_old(sessions, keep=300, keep_finished_checks=100):
    """Keep the registry small: the most recent conversations, and fewer of the finished single-turn
    checks other runs started (supervision, reviews), which nobody continues. They are counted
    apart: a long run makes hundreds of them, and must not push out itself or its owner's other
    conversations. What still runs, or belongs to a running discussion, always stays."""
    if len(sessions) <= keep_finished_checks:
        return
    def active(rec):
        return bool(rec) and (is_running(rec) or store.pid_alive(rec.get("activity_pid")))
    checks, conversations = [], []
    for name, rec in sessions.items():
        (checks if rec.get("parent") and rec.get("single_turn") else conversations).append(name)
    for names, count in ((checks, keep_finished_checks), (conversations, keep)):
        for name in sorted(names, key=lambda n: sessions[n]["last"])[:-count]:
            rec = sessions[name]
            if active(rec) or (names is conversations and rec.get("parent") and active(sessions.get(rec.get("root")))):
                continue
            sessions.pop(name)


def unique_name(prefix):
    taken = load_sessions()
    while True:
        name = f"{prefix}-{os.urandom(3).hex()}"
        if name not in taken:
            return name


def session_dir(name):
    return store.RUNS_DIR / activity.name(name)


def new_turn_dir(name):
    """runs/<conversation>/<turn time>: one folder per turn, never shared by parallel runs."""
    base = session_dir(name)
    base.mkdir(parents=True, exist_ok=True)
    while True:
        d = base / f"{store.now():%Y%m%d-%H%M%S-%f}"
        try:
            d.mkdir()
            return d
        except FileExistsError:
            time.sleep(0.001)


def append_transcript(name, out, prompt, mode):
    """Add one turn to runs/<name>/transcript.md: the request, the agent's steps, its answer."""
    c, res = out.cand, out.res
    steps = ""
    progress = out.run_dir / "progress.log" if out.run_dir else None
    if progress and progress.exists():
        steps = progress.read_text(encoding="utf-8", errors="replace").strip()
    turn = load_sessions().get(name, {}).get("turns", 0)
    lines = [f"\n## Turn {turn} · {store.now():%Y-%m-%d %H:%M} · {c.provider.name}/{c.account} · "
             f"{out.model} · {out.effort} · {mode} · {out.kind} ({out.elapsed:.0f}s)\n",
             "### Request\n", prompt.strip(), ""]
    if steps:
        lines += ["### Steps\n", "```", steps, "```", ""]
    if out.changed:
        lines += ["### Files changed\n"] + [f"- {x}" for x in out.changed[:100]] + [""]
    lines += ["### Answer\n", (res.final or "(no answer)").strip(), ""]
    path = session_dir(name) / "transcript.md"
    if out.run_dir and res.final:
        readable.record(out.run_dir, "Answer", res.final)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        if f.tell() == 0:
            f.write(f"# {name}\n")
        f.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------- live output

class LiveEcho:
    """Copy a run's progress.log to stderr as it grows, so the caller's terminal (or an agent
    host's command panel) shows the steps live: tools run, what the agent says, errors."""

    def __init__(self, run_dir, enabled):
        self.path, self.enabled, self.offset = run_dir / "progress.log", enabled, 0
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def __enter__(self):
        if self.enabled:
            self.thread.start()
        return self

    def __exit__(self, *exc):
        if self.enabled:
            self.stop_event.set()
            self.thread.join(timeout=5)

    def _loop(self):
        while True:
            stopping = self.stop_event.wait(1)
            try:
                if self.path.exists():
                    with open(self.path, encoding="utf-8", errors="replace") as f:
                        f.seek(self.offset)
                        chunk = f.read()
                        self.offset = f.tell()
                    if chunk:
                        sys.stderr.write(chunk)
                        sys.stderr.flush()
            except OSError:
                pass
            if stopping:
                return


# Variables a host agent CLI sets for its commands: an agent foreman starts is not inside that host.
HOST_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_", "CLAUDE_PID", "CODEX_THREAD_ID", "CODEX_SANDBOX", "CURSOR_AGENT",
                "CURSOR_CONVERSATION_ID", "CURSOR_REQUEST_ID", "GROK_AGENT", "GROK_SANDBOX", "GROK_SESSION_ID",
                "ANTIGRAVITY_", "AI_AGENT", "FOREMAN_PARENT_RUN", "FOREMAN_ROOT_RUN")


def scrub_env(env):
    base = dict(env if env is not None else os.environ)
    return {k: v for k, v in base.items() if not k.startswith(HOST_MARKERS)}


@contextmanager
def stop_on_signal():
    """If foreman is stopped (host timeout, task stopped) while an interactive runner works, stop
    the agents it started too, then exit."""
    def stop(signum, frame):
        for proc in list(acp.RUNNING):
            kill_tree(proc)
        raise SystemExit(128 + signum)
    handlers = {}
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            handlers[getattr(signal, name)] = signal.signal(getattr(signal, name), stop)
    try:
        yield
    finally:
        for sig, old in handlers.items():
            signal.signal(sig, old)


# ---------------------------------------------------------------- process control

def _descendants(pid):
    code, out, _ = _quiet(["ps", "-A", "-o", "pid=,ppid="])
    children = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, stack = [], [pid]
    while stack:
        for c in children.get(stack.pop(), []):
            found.append(c)
            stack.append(c)
    return found


def _quiet(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def _alive(pid):
    return store.pid_alive(pid)


def kill_tree(proc):
    """Stop the agent and every command it started (they may leave its process group)."""
    if os.name == "nt":
        _quiet(["taskkill", "/T", "/F", "/PID", str(proc.pid)])
        return
    pids = _descendants(proc.pid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)               # its own session: the whole group, double forks too
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for pid in pids + [proc.pid]:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        pids = [p for p in pids if _alive(p)]
        if proc.poll() is not None and not pids:
            return


def is_running(rec):
    return bool(rec.get("running") and rec.get("pid") and _alive(rec["pid"]))


# ---------------------------------------------------------------- one candidate

def run_cli(config, job, cand, model, effort, name, prompt):
    """An agent run on a CLI (a platform account, or an API key on its vendor's CLI)."""
    p = cand.provider
    job.effort, job.child_env, job.api_base_url = effort, None, None
    try:
        if p.kind == "api":
            job.child_env = apis.agent_env(p, cand.account, store.HOMES_DIR / p.name / cand.account)
            if p.api_kind == "openai":
                job.api_base_url = p.base_url(cand.account) or "https://api.openai.com/v1"
            bal = apis.balance(store.load_state(), p.name, cand.account)
            job.budget_cap = max(0.01, bal[2] - float(config.get("budget_reserve_usd", 5))) if bal else None
        else:
            job.child_env = p.env(cand.account)
        if p.kind == "api" and p.backend == "agy":
            model, effort = catalog.agy_on_key(config, p, job.child_env, model, effort, cand.account)
            job.effort = effort
        run_dir = new_turn_dir(name)
        readable.record(run_dir, "Dispatcher", job.current_request)
        (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
        job.run_name, job.task_summary = name, job.current_request
        # Approvals: over ACP where the platform speaks it; elsewhere its own sandbox governs the run.
        # agy has no read-only sandbox: a read-only run goes over ACP so every edit request is refused.
        via_acp = p.backend in acp.ACP_COMMAND and (approval.intercepts(config, job)
                                                    or (job.mode == "read" and p.backend == "agy"))
        via_host = p.backend == "claude" and (approval.intercepts(config, job) or
                                             (job.mode == "read" and config.get("scratch")))
        # Codex read-only runs go over the app-server too: only there can a read-only sandbox have the network.
        via_codex = p.backend == "codex" and (approval.intercepts(config, job) or job.mode == "read")
        if getattr(job, "read_only", False) and not (via_acp or via_host or via_codex):
            job.mode = "read"                      # can't check edits one by one here: fully read-only
            cand.notes.append(f"{p.backend} can't allow only some folders: it ran fully read-only")
        elif approval.intercepts(config, job) and not (via_acp or via_host or via_codex):
            cand.notes.append(f"{p.backend} has no approval interface foreman can answer: it ran under its own "
                              f"sandbox for mode {job.mode}")
        job.seatbelt = None                        # a fallback may have moved here from Codex
        if p.backend == "codex":
            seatbelt.prepare(config, job, run_dir)
        if via_acp:
            build, parse, cmd, stdin_text = None, None, list(acp.ACP_COMMAND[p.backend]), None
        elif via_codex:
            build, parse, stdin_text = None, None, None
            cmd = codex_server.server_command(job)
        else:
            build, parse = BACKENDS[p.backend]
            cmd, stdin_text = build(job, model, run_dir, prompt)
        cmd[0] = shutil.which(cmd[0]) or cmd[0]     # Windows: npm .cmd shims need the full path
        if not Path(job.cd).is_dir():
            raise RuntimeError(f"folder {job.cd} does not exist")
    except (RuntimeError, OSError) as e:
        return Outcome("setup", cand, model, effort, detail=str(e))
    (run_dir / "command.json").write_text(json.dumps({"cmd": [c if len(c) < 400 else c[:400] + "…" for c in cmd],
                                                       "cwd": job.cd}, indent=2, ensure_ascii=False), encoding="utf-8")
    known = getattr(job, "preset_session", None) or (job.resume if job.resume not in (None, "last") else None)
    note_session(name, provider=p.name, account=cand.account, model=model, effort=effort, mode=job.mode, cd=job.cd,
                 run_dir=str(run_dir), pid=os.getpid(), running=True, session=known)
    if via_acp or via_codex:
        echo = LiveEcho(run_dir, not (job.quiet or getattr(job, "live_dialogue", False))).__enter__()
        before, start = git_snapshot(job.cd), time.time()
        with stop_on_signal():
            if via_acp:
                res, timed_out, returncode = acp.run(config, job, p.backend, model, prompt, run_dir,
                                                     scrub_env(job.child_env), lambda s: note_session(name, session=s),
                                                     kill_tree)
            else:
                res, timed_out, returncode = codex_server.run(config, job, model, prompt, run_dir,
                                                              scrub_env(job.child_env),
                                                              lambda s: note_session(name, session=s), kill_tree)
        echo.__exit__()
        return _outcome(config, cand, model, effort, name, run_dir, res, timed_out, returncode, before, start, known)
    progress = ProgressLog(run_dir, p.backend, lambda s: note_session(name, session=s),
                           f"started {cand.label()} -> {model} / {effort} / {job.mode}")
    progress.start()
    echo = LiveEcho(run_dir, not (job.quiet or getattr(job, "live_dialogue", False))).__enter__()
    before, start, timed_out = git_snapshot(job.cd), time.time(), False
    if via_host:
        with stop_on_signal():
            returncode, timed_out, missing_result = claude_host.run(config, job, cmd, prompt, run_dir,
                                                                  scrub_env(job.child_env), kill_tree)
        progress.stop()
        echo.__exit__()
        res = Result()
        parse(run_dir, res)
        res.incomplete |= missing_result
        return _outcome(config, cand, model, effort, name, run_dir, res, timed_out, returncode, before, start, known)
    popen_extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with open(run_dir / "stdout.log", "w", encoding="utf-8") as out, open(run_dir / "stderr.log", "w", encoding="utf-8") as err:
        try:
            proc = subprocess.Popen(cmd, cwd=job.cd, stdin=subprocess.PIPE if stdin_text else subprocess.DEVNULL,
                                    stdout=out, stderr=err, text=True, encoding="utf-8", errors="replace", env=scrub_env(job.child_env), **popen_extra)
        except OSError as e:                     # e.g. a prompt over the OS argument limit
            progress.stop()
            echo.__exit__()
            note_session(name, running=False)
            return Outcome("setup", cand, model, effort, run_dir=run_dir, detail=f"could not start {cmd[0]}: {e}")

        def stop(signum, frame):                  # foreman stopped (host timeout, task stopped): stop the agent too
            kill_tree(proc)
            raise SystemExit(128 + signum)
        handlers = {}
        for sig in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, sig):
                handlers[getattr(signal, sig)] = signal.signal(getattr(signal, sig), stop)
        interrupted = False
        try:
            if stdin_text:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            deadline = time.time() + job.timeout if job.timeout else None
            while True:                            # wait, watching the timeout and messages sent with --now
                try:
                    proc.wait(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    if deadline and time.time() > deadline:
                        kill_tree(proc)
                        timed_out = True
                        break
                    if inbox.waiting(name, now_only=True):
                        progress._write("you sent a message with --now: stopping this turn; it continues with it")
                        kill_tree(proc)
                        interrupted = True
                        break
        except KeyboardInterrupt:
            kill_tree(proc)
            raise
        finally:
            for sig, old in handlers.items():
                signal.signal(sig, old)
    progress.stop()
    echo.__exit__()
    res = Result()
    parse(run_dir, res)
    if interrupted:                               # stopped for a --now message: not a failure
        res.errors, res.incomplete = [], False
        res.final = (res.final + "\n\n" if res.final else "") + "(stopped here for your message)"
        return _outcome(config, cand, model, effort, name, run_dir, res, False, 0, before, start, known)
    return _outcome(config, cand, model, effort, name, run_dir, res, timed_out, proc.returncode, before, start, known)


def _outcome(config, cand, model, effort, name, run_dir, res, timed_out, returncode, before, start, known):
    """Read a finished turn: success, or which kind of failure (quota, rate, sign-in...)."""
    p = cand.provider
    elapsed = time.time() - start
    after = git_snapshot(_cd_of(name))
    if res.saw_work and not res.session:
        res.session = known
    stderr_text = (run_dir / "stderr.log").read_text(encoding="utf-8", errors="replace") if (run_dir / "stderr.log").exists() else ""
    if is_limit_notice(res):
        res.errors.append(res.final.strip())      # agy prints "⚠ Individual quota reached ..." as its answer, exit 0
    if res.plain_output and (returncode != 0 or res.incomplete):
        res.errors.append(res.plain_output[-800:])
    if res.incomplete and not timed_out:
        res.errors.append("the agent's output stream ended before its final event")
        res.final = ""                           # partial speech is already in the live conversation
    if not res.final and not res.errors and returncode == 0 and not timed_out:
        res.errors.append("the agent ended without a final answer")
    ok = returncode == 0 and not timed_out and not res.errors and bool(res.final)
    changed = changed_paths(before, after) if before is not None and after is not None else []
    if res.files and not changed:
        changed = sorted(set(res.files))
    kind = "ok" if ok else ("timeout" if timed_out else "failed")
    detail = ""
    if not ok and not timed_out:
        # The agent's own error events, else the last lines of stderr: never whole stderr, which can
        # hold file contents (patch failures) full of words like "quota" or "401".
        blob = "\n".join(res.errors) or "\n".join(stderr_text.strip().splitlines()[-8:])
        kind = errors.classify(blob) or ("auth" if AUTH_RE.search(blob) else "failed")
        detail = one_line(blob.strip(), 600)
    cost = res.cost if res.cost is not None else (apis.estimate_cost(config, model, res.tokens)
                                                  if p.kind == "api" and res.tokens else None)
    note_session(name, running=False, session=res.session)
    out = Outcome(kind, cand, model, effort, res, run_dir, elapsed, detail, cost, changed, stderr_text)
    out.tracked = before is not None and after is not None
    return out


def is_limit_notice(res):
    """An "answer" that is only the platform's quota / rate-limit notice: short, no work done, and
    it says when the limit resets. A real answer that merely talks about quotas does more."""
    text = (res.final or "").strip()
    return (bool(text) and len(text) < 300 and not res.commands and not res.files
            and errors.classify(text) in ("quota", "rate") and bool(errors.RESET_HINT_RE.search(text)))


def _cd_of(name):
    return load_sessions().get(name, {}).get("cd") or os.getcwd()


def run_oneshot(config, job, cand, model, effort, name, prompt):
    """A one-shot API call: no tools, no file edits; attached files go into the prompt; a
    follow-up carries the conversation's earlier exchanges as text."""
    p = cand.provider
    for f in job.files or []:
        path = Path(f).expanduser()
        prompt += f"\n\n--- file: {path} ---\n{path.read_text(encoding='utf-8', errors='replace')}"
    history = load_sessions().get(name, {}).get("history", []) if job.resume else []
    earlier = []
    for item in history:
        earlier.extend(("Earlier request:\n" + item["q"], "Earlier answer:\n" + item["a"]))
    full = readable.render(config, roles.fixed_context(job), [*getattr(job, "role_history", []), *earlier],
                           prompt, cand.model, getattr(job, "context_window", None))
    run_dir = new_turn_dir(name)
    job.run_name, job.task_summary = name, job.current_request
    readable.record(run_dir, "Dispatcher", job.current_request)
    (run_dir / "prompt.md").write_text(full, encoding="utf-8")
    progress = run_dir / "progress.log"
    with open(progress, "a", encoding="utf-8") as f:
        f.write(f"[{store.now():%H:%M:%S}] started {cand.label()} -> {model} / {effort} / API call (no tools)\n")
    note_session(name, provider=p.name, account=cand.account, model=model, effort=effort, mode="oneshot",
                 cd=job.cd, run_dir=str(run_dir), pid=os.getpid(), running=True)
    payload = {"action": "call", "model": model, "effort": effort, "prompt": full,
               "schema": json.loads(Path(job.schema).read_text(encoding="utf-8")) if job.schema else None,
               "progress_file": str(progress), "rate_wait_max": config.get("rate_limit_wait_max_seconds", 60)}
    start = time.time()
    with LiveEcho(run_dir, not (job.quiet or getattr(job, "live_dialogue", False))):
        try:
            r = apis.call(p, cand.account, payload, timeout=job.timeout or None)
        except subprocess.TimeoutExpired:
            r = {"ok": False, "error_type": "timeout", "error": f"no answer within {job.timeout}s"}
        except RuntimeError as e:
            r = {"ok": False, "error_type": "setup", "error": str(e)}
    elapsed = time.time() - start
    if r.get("ok") and not (isinstance(r.get("text"), str) and r["text"].strip()):
        r = dict(r, ok=False, text="", error_type="empty_response", error="the API returned no final answer")
    with open(progress, "a", encoding="utf-8") as f:
        f.write(f"[{store.now():%H:%M:%S}] " + ("done" if r.get("ok") else f"error: {one_line(r.get('error'), 300)}") + "\n")
    (run_dir / "result.json").write_text(json.dumps(r, indent=2, ensure_ascii=False), encoding="utf-8")
    res = Result()
    res.final, res.usage, res.tokens = r.get("text", ""), r.get("usage", ""), r.get("tokens")
    if not r.get("ok"):
        res.errors.append(str(r.get("error")))
    kind = "ok" if r.get("ok") else ("quota" if r.get("quota") else ("rate" if r.get("error_type") == "rate"
                                     else ("auth" if r.get("error_type") == "auth" else
                                           ("timeout" if r.get("error_type") == "timeout" else
                                            ("setup" if r.get("error_type") == "setup" else "failed")))))
    cost = apis.estimate_cost(config, r.get("model") or model, r.get("tokens")) if r.get("tokens") else None
    note_session(name, running=False, history=history + [{"q": prompt, "a": res.final}] if r.get("ok") else None)
    return Outcome(kind, cand, r.get("model") or model, effort, res, run_dir, elapsed,
                   one_line(r.get("error") or "", 600), cost)


def run_relay(config, job, cand, model, effort, name, prompt):
    """A turn sent through the relay to a receiver of a relay platform. The conversation ID is the
    session: a follow-up carries it and the receiver continues that conversation. The receiver's
    output streams into the run's progress as it arrives; with --async the turn is only submitted
    and the run returns the task and conversation IDs at once."""
    p = cand.provider
    run_dir = new_turn_dir(name)
    job.run_name, job.task_summary = name, job.current_request
    readable.record(run_dir, "Dispatcher", job.current_request)
    (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    conversation = job.resume or p.new_conversation()
    background = bool(getattr(job, "background", False))
    note_session(name, provider=p.name, account=cand.account, model=model, effort=effort, mode=job.mode, cd=job.cd,
                 run_dir=str(run_dir), pid=os.getpid(), running=not background, session=conversation)
    progress = run_dir / "progress.log"

    def say(line):
        with open(progress, "a", encoding="utf-8") as f:
            f.write(f"[{store.now():%H:%M:%S}] {line}\n")

    say(f"started {cand.label()} -> {model} / {effort} / {job.mode}")
    start = time.time()
    with LiveEcho(run_dir, not (job.quiet or getattr(job, "live_dialogue", False))), stop_on_signal():
        try:
            kind, answer, error, view = p.run_turn(cand.account, conversation, model, effort, job.mode, prompt,
                                                   job.timeout or int(config.get("default_timeout_seconds", 1800)),
                                                   say, background)
        finally:
            note_session(name, running=False)
    if error:
        say("error: " + one_line(error, 300))
    res = Result()
    res.session, res.final = conversation, answer or ""
    if kind == "submitted":
        res.final = json.dumps({"task_id": view["task_id"], "conversation_id": conversation, "name": name,
                                "status": view["status"], "online": view.get("online"),
                                "tail": f"foreman relay tail {view['task_id']}",
                                "status_command": f"foreman relay status {view['task_id']}"}, ensure_ascii=False)
    if error:
        res.errors.append(error)
    return Outcome(kind, cand, model, effort, res, run_dir, time.time() - start, one_line(error or "", 600))


def attempt(config, job, cand, model, effort, name, prompt):
    """Run one candidate; a rate limit with a short wait is waited out and retried (twice at most)."""
    job.current_request = prompt
    windows = status.get(f"windows|{cand.key}") or {}
    job.context_window = windows.get(model)
    native = not (cand.provider.kind == "api" and job.oneshot)
    if native:
        fixed = roles.fixed_context(job)
        marker = readable.context_marker(config, fixed)
        full = readable.render(config, fixed, getattr(job, "role_history", []),
                                 prompt, cand.model, job.context_window)
        previous = (load_sessions().get(name) or {}).get("delivered_context", {})
        resumed = bool(job.resume and previous.get("conversation") == [cand.key, model, job.resume])
        change = readable.context_update(previous, marker) if resumed else None
        if change is not None:
            prompt = readable.render(config, {}, [], "\n\n".join(s for s in (change, prompt) if s),
                                     cand.model, job.context_window)
        else:
            prompt = full
    for _ in range(3):
        if cand.provider.kind == "relay":
            out = run_relay(config, job, cand, model, effort, name, prompt)
        elif cand.provider.kind == "api" and job.oneshot:
            out = run_oneshot(config, job, cand, model, effort, name, prompt)
        else:
            out = run_cli(config, job, cand, model, effort, name, prompt)
        if out.kind != "rate":
            break
        wait = errors.retry_after(out.detail)
        note_event(cand, "rate_limited", wait=wait)
        if wait is None or wait > float(config.get("rate_limit_wait_max_seconds", 60)):
            out.kind = "quota"                 # no short wait offered: treat as out of quota
            break
        time.sleep(wait + 1)
    if out.kind == "setup" and errors.MODEL_RE.search(out.detail):
        # The provider contradicted its own catalog. Correct only this account, even on resume.
        try:
            catalog.catalog(config, cand.provider, cand.account, signal="model-unavailable:" + model)
        except (RuntimeError, ValueError, OSError):
            pass  # The original rejection is returned; a failed probe leaves the old entry stale.
    if out.kind == "ok" and cand.provider.kind == "cli" and status.get("login|" + cand.key) is not True:
        status.put("login|" + cand.key, True, config)
    if out.kind == "auth":
        status.put("login|" + cand.key, False, config)
        status.expire("plan|" + cand.key, "quota|" + cand.key, "catalog|" + cand.key, "windows|" + cand.key)
        note_event(cand, "auth_failed", detail=out.detail[:200])
    if native and out.kind == "ok" and out.res.session:
        note_session(name, delivered_context=dict(marker, conversation=[cand.key, model, out.res.session]))
    return out


def after_quota(config, out):
    """Start the cooldown for a candidate that ran out: the probe's empty buckets when the platform
    has a free probe, else the reset time in the error (+1 min), else the default hours."""
    c = out.cand
    reset = errors.parse_reset(out.detail + "\n" + "\n".join(out.stderr.strip().splitlines()[-8:]))
    if c.provider.kind == "api" and not (reset and reset > store.now()):
        store.update_state(lambda st: st.setdefault("api_blocked", {}).__setitem__(
            c.key, {"at": store.stamp(store.now()), "reason": out.detail[:200]}))
        return f"{c.key} blocked until the user asks for it again (or states a new balance)"
    reported = out.res.quota_windows
    probed = getattr(c.provider, "free_probe", False) and (
        routing.observe_quota(config, c, reported) if reported else routing.check_quota(
            config, c, signal="quota:" + (out.model or c.model))) is not None
    if not getattr(c.provider, "free_probe", False):
        status.expire("quota|" + c.key)
    scopes = c.provider.quota_scopes(out.model) if out.model else ["all"]
    cds = [(scope, value, due) for scope, value, due in status.cooldowns(c.key) if scope in scopes and not due]
    if probed and cds:
        return "; ".join(f"{c.key} {s} cooling down until {v['until'][5:16].replace('T', ' ')}" for s, v, _ in cds)
    if reset and reset > store.now():
        until, how = reset + status.RESET_GRACE, "reset time + 1 min"
    else:
        until, how = store.now() + timedelta(hours=float(config.get("quota_cooldown_hours", 24))), "no reset time given"
    # A limit that names the model's family ("usage limit for Opus") stops only that family; so does
    # one the free probe shows no empty bucket for (agy's per-model "Individual quota reached").
    families = sorted(models.families_of(out.model or ""))
    named = [f for f in families if f in out.detail.lower()] or (families if probed else [])
    scope = f"family:{named[0]}" if named else "all"
    status.set_cooldown(config, c.key, scope, until, f"quota; {how}")
    return f"{c.key} {scope} cooling down until {until:%m-%d %H:%M} ({how}); checked again within the TTL"


def note_event(cand, kind, **fields):
    """Remember the latest event of a kind per account (rate_limited, auth_failed, login) for status."""
    def change(st):
        st.setdefault("events", {}).setdefault(cand.key, {})[kind] = dict(fields, at=store.stamp(store.now()))
    store.update_state(change)


# ---------------------------------------------------------------- usage log

USAGE_FILE = store.DATA_DIR / "usage.jsonl"


def usage_since(since, accounts=None):
    """Yield complete ledger entries for the requested time and accounts, preserving native counters."""
    if not USAGE_FILE.is_file():
        return
    with USAGE_FILE.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                continue
            try:
                row = json.loads(line)
                at = store.parse_time(row["at"])
                if at >= since and (accounts is None or (row["provider"], row["account"]) in accounts):
                    yield at, row
            except (TypeError, KeyError, ValueError):
                continue


def record_usage(config, out, name):
    """One line per attempt in data/usage.jsonl: when, who, which model, tokens, cost (API cost is
    the real spend; for subscription platforms it is the API-price equivalent, for comparison)."""
    tk = out.res.tokens
    if not tk and out.kind not in ("ok", "failed", "timeout"):
        return
    cost = out.cost if out.cost is not None else (apis.estimate_cost(config, out.model or "", tk) if tk else None)
    line = {"at": store.stamp(store.now()), "provider": out.cand.provider.name, "account": out.cand.account,
            "model": out.model, "effort": out.effort, "kind": out.kind, "seconds": round(out.elapsed, 1),
            "conversation": name, "tokens": tk, "usd": round(cost, 6) if cost else None,
            "billed": out.cand.provider.kind == "api"}
    USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(USAGE_FILE, "a", encoding="utf-8") as f:
        store.lock_file(f)
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    if out.kind == "ok" and getattr(out.cand.provider, "free_probe", False):
        if out.res.quota_windows:
            routing.observe_quota(config, out.cand, out.res.quota_windows, notification=True)
            return
        if out.res.quota_notice:
            condition, window = out.res.quota_notice
            if condition != "allowed" or any(scope in out.cand.provider.quota_scopes(out.model)
                                             for scope, _, _ in status.cooldowns(out.cand.key)):
                routing.check_quota(config, out.cand, signal=f"{condition}:{window}")
                return
        if status.quota_activity(config, out.cand.key, (tk or {}).get("input", 0) + (tk or {}).get("output", 0)):
            routing.check_quota(config, out.cand)


# ---------------------------------------------------------------- the task

def run_task(config, job, cands, prompt, name, quiet=False, follow_up=False):
    """Try candidates rank by rank (balanced within a rank) until one takes the task."""
    state = store.load_state()
    tried, host = [], host_platform()
    for group in routing.order(config, state, cands):
        remaining = list(group)
        while remaining:
            cand = remaining[0] if follow_up else routing.claim(remaining)
            remaining.remove(cand)
            if not getattr(job, "allow_host_account", False) and cand.provider.kind == "cli" and is_self(config, None, cand.provider.name, cand.account, host):
                tried.append(f"{cand.label()}: this is you (the host and its account); use your own subagent for it")
                continue
            try:
                model, effort = catalog.pick(config, cand.provider, cand.model, cand.version, cand.effort,
                                             cand.fast, cand.exact, account=cand.account)
            except (LookupError, RuntimeError) as e:
                tried.append(f"{cand.label()}: {one_line(e, 160)}")
                continue
            why = None if follow_up else routing.unavailable(config, state, cand, model)
            if why:
                tried.append(f"{cand.label()}: {why}")
                continue
            out = attempt(config, job, cand, model, effort, name, prompt)
            if out.cost:
                apis.record_spend(cand.provider.name, cand.account, out.cost)
            record_usage(config, out, name)
            if out.kind in ("quota", "auth", "setup") and not follow_up:
                if out.kind == "quota":
                    note = after_quota(config, out)
                else:
                    note = out.detail
                tried.append(f"{cand.label()}: {out.kind} -> {one_line(note, 200)}")
                state = store.load_state()
                continue
            if out.kind == "quota":
                after_quota(config, out)
            mode_label = "oneshot" if job.oneshot and cand.provider.kind == "api" else job.mode
            note_session(name, turns=load_sessions().get(name, {}).get("turns", 0) + 1)
            if out.kind != "submitted":
                append_transcript(name, out, prompt, mode_label)
            # Next turns of the same conversation: messages sent while it ran (not taken by the agent
            # itself), else the answer to a question the agent ended with (consult chain; a question
            # for the dispatcher pauses the run instead).
            rounds, max_rounds = 0, int((config.get("consult") or {}).get("max_rounds", 8))
            say = (lambda m: None) if job.quiet else (lambda m: print(f"[{store.now():%H:%M:%S}] {m}", file=sys.stderr, flush=True))
            # A single-turn run keeps no conversation: a message sent while it ran (a confirmed
            # requirement change) asks the same request again, fresh, under the updated context.
            single, request = getattr(job, "single_turn", False), prompt
            while out.kind in ("ok", "failed") and (out.res.session or mode_label == "oneshot" or single):
                msgs = inbox.take(name)
                if single:
                    if not msgs:
                        break
                    prompt, job.resume = request, None
                else:
                    if msgs:
                        prompt = inbox.joined(msgs)
                    else:
                        if out.kind != "ok":
                            break
                        question = consult.question_in(config, out.res.final)
                        if not question or rounds >= max_rounds:
                            break
                        answer, who = consult.answer(config, job, question, say)
                        if answer is None:
                            if who != "none":
                                out.question, out.ask_who = question, who
                            break
                        rounds += 1
                        prompt = f"Answer to your question (from {who}):\n\n{answer}"
                    job.resume = "history" if mode_label == "oneshot" else out.res.session
                out = attempt(config, job, cand, out.model, out.effort, name, prompt)
                if out.cost:
                    apis.record_spend(cand.provider.name, cand.account, out.cost)
                record_usage(config, out, name)
                if out.kind == "quota":
                    after_quota(config, out)
                note_session(name, turns=load_sessions().get(name, {}).get("turns", 0) + 1)
                append_transcript(name, out, prompt, mode_label)
            return out, tried
    return None, tried


def exit_code(out):
    if out is None:
        return EXIT_NONE
    if out.question:
        return EXIT_QUESTION
    return {"ok": EXIT_OK, "submitted": EXIT_OK, "quota": EXIT_QUOTA, "auth": EXIT_AUTH}.get(out.kind, EXIT_FAILED)


def report(out, tried, name, job, state):
    """The one report a caller reads, like a subagent's reply."""
    if out is None:
        print("## foreman: no candidate could take this task")
        for t in tried:
            print(f"- {t}")
        print("\nUse your own subagent for it (or free one of the above).")
        return
    c, res = out.cand, out.res
    if out.kind == "submitted":
        print(res.final)                 # the task runs on; follow it with `foreman relay tail`
        return
    if job.quiet:
        if out.kind != "ok":
            print(f"foreman: {out.kind}: {out.detail or 'the turn did not complete'}", file=sys.stderr)
        print(res.final)
        return
    status_word = {"ok": "ok", "timeout": "timed out", "quota": "QUOTA EXHAUSTED", "auth": "not signed in"}.get(out.kind, out.kind)
    print(f"## {c.provider.name} report ({status_word}, {out.elapsed:.0f}s)")
    if tried:
        print("- skipped: " + " | ".join(tried))
    print(f"- ran on: {c.provider.name} / account {'default' if c.account == 'main' else c.account} / model {out.model} / effort {out.effort}"
          + (" / API call" if job.oneshot and c.provider.kind == "api" else
             f" / mode {'read-only + ' + ', '.join(job.writes or []) if getattr(job, 'read_only', False) else job.mode}"))
    print(f"- name: {name}  (continue: foreman send {name} · conversation: foreman show {name})")
    print(f"- folder: {job.cd}")
    if out.res.usage:
        print(f"- usage: {out.res.usage}" + (f", cost ~${out.cost:.4f}" if out.cost else ""))
    if c.provider.kind == "api":
        bal = apis.balance(store.load_state(), c.provider.name, c.account)
        if bal:
            print(f"- balance: ~${bal[2]:.2f} left of ${bal[0]:.2f} stated (spent ~${bal[1]:.2f})")
    for n in c.notes:
        print(f"- note: {n}")
    if out.changed:
        print(f"\n### Files changed ({len(out.changed)})")
        for x in out.changed[:50]:
            print(f"- {x}")
    if res.commands:
        print(f"\n### Commands run ({len(res.commands)})")
        for cmd, code in res.commands[-15:]:
            print(f"- [{'-' if code is None else code}] {cmd.replace(chr(10), ' ')[:160]}")
    errs = list(dict.fromkeys(res.errors))
    if errs and out.kind != "ok":
        print("\n### Errors")
        for e in errs[-5:]:
            print(f"- {e}")
    print("\n### Answer" + (" (partial: timed out)" if out.kind == "timeout" else ""))
    print(res.final or "(no answer)")
    if out.question:
        print(f"\n### QUESTION for you (the run is paused)\n{out.question}\n\n"
              f"{consult.hint(out.ask_who or 'host')}; reply with: foreman send {name} \"<your answer>\"")


def read_prompt(prompt_words, prompt_file):
    parts = []
    if prompt_file:
        parts.append(Path(prompt_file).read_text(encoding="utf-8"))
    words = [w for w in (prompt_words or []) if w != "-"]
    if words:
        parts.append(" ".join(words))
    if ("-" in (prompt_words or []) or not parts) and not sys.stdin.isatty():
        if os.name == "nt":
            got = []                               # no select() on pipes: read in a thread, 30 s at most
            reader = threading.Thread(target=lambda: got.append(sys.stdin.read()), daemon=True)
            reader.start()
            reader.join(30)
            parts += got
        else:
            import select
            ready, _, _ = select.select([sys.stdin], [], [], 30)   # a caller's stdin may never close
            if ready:
                parts.append(sys.stdin.read())
    return "\n\n".join(p.strip() for p in parts if p and p.strip())
