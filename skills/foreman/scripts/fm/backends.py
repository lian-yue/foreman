"""How each CLI is run headless and how its output is read: one command builder and one parser per
backend, plus a live progress reader. Accounts, environment and routing are not decided here: the
runner passes the job (mode, effort, folder, resume id...) and the child environment."""
import json
import threading
import uuid
from pathlib import Path

from .store import locked, now, write_atomic

class Result:
    def __init__(self):
        self.session = None
        self.final = ""
        self.usage = ""
        self.commands = []
        self.files = []
        self.errors = []
        self.saw_work = False      # the agent produced text or used a tool
        self.incomplete = False    # the stream ended without its final event
        self.plain_output = ""     # stdout that wasn't JSON at all
        self.cost = None           # USD, when the agent reports it (Claude Code)
        self.tokens = None         # {input, cached_input, output}, for estimating cost (Codex)


def json_events(text):
    """(dict events, other non-empty lines) from JSONL. A half-written last line counts as other."""
    events, other = [], []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            other.append(line)
            continue
        if isinstance(e, dict):
            events.append(e)
        else:
            other.append(line)
    return events, other


def one_line(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def grok_tool(e):
    args = e.get("rawInput") or {}
    detail = next((args[k] for k in ("command", "target_file", "file_path", "path", "pattern", "query", "url")
                   if args.get(k)), "")
    return one_line(f"{e.get('toolName') or e.get('title') or 'tool'} {detail}".strip())


def cursor_tool(e):
    call = e.get("tool_call") or {}
    key = next((k for k in call if k.endswith("ToolCall")), "tool")
    args = (call.get(key) or {}).get("args") or {} if isinstance(call.get(key), dict) else {}
    detail = next((args[k] for k in ("command", "path", "filePath", "globPattern", "pattern", "query", "url")
                   if args.get(k)), "")
    return one_line(f"{key.removesuffix('ToolCall')} {detail}".strip())


class ProgressLog:
    """Follow an agent's stdout.log while it runs and keep a readable progress.log. Purely
    an observer: any problem here stops the progress, never the run."""

    def __init__(self, run_dir, agent, on_session, header):
        self.path, self.agent, self.on_session = run_dir / "progress.log", agent, on_session
        self.source = run_dir / "stdout.log"
        self.offset, self.partial, self.words, self.session = 0, b"", [], None
        self.last_error = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self._write(header)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def _write(self, line):
        with open(self.path, "a") as f:
            f.write(f"[{now():%H:%M:%S}] {line}\n")

    def _flush_words(self):
        if "".join(self.words).strip():
            self._write("say: " + one_line("".join(self.words), 400))
        self.words = []

    def _loop(self):
        try:
            while True:
                stopping = self.stop_event.wait(1)
                self._read()
                if stopping:
                    self._flush_words()
                    return
        except Exception as e:   # never let observing break the run
            try:
                self._write(f"(live progress stopped: {one_line(e)})")
            except OSError:
                pass

    def _read(self):
        if not self.source.exists():
            return
        with open(self.source, "rb") as f:
            f.seek(self.offset)
            chunk = f.read()
        self.offset += len(chunk)
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()
        for raw in lines:
            try:
                e = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(e, dict):
                self._event(e)

    def _found_session(self, session):
        if session and session != self.session:
            self.session = session
            self.on_session(session)

    def _event(self, e):
        t = e.get("type")
        if t == "error" or (e.get("error") and t in ("end", "turn.failed")):
            self._flush_words()
            err = e.get("error")
            text = one_line(e.get("message") or (err.get("message") if isinstance(err, dict) else err) or e)
            if text != self.last_error:       # codex reports the same failure twice
                self._write("error: " + text)
            self.last_error = text
        elif self.agent == "codex":
            self._codex(e, t)
        elif self.agent == "grok":
            self._grok(e, t)
        elif self.agent == "cursor":
            self._cursor(e, t)
        elif self.agent == "claude":
            self._claude(e, t)
        elif self.agent == "geminicli":
            self._geminicli(e, t)
        elif self.agent == "agy":
            self._gemini(e)

    def _geminicli(self, e, t):
        if t == "init":
            self._found_session(e.get("session_id"))
        elif t == "message" and e.get("role") == "assistant":
            self.words.append(e.get("content") or "")
        elif t == "tool_use":
            self._flush_words()
            if e.get("tool_name") != "update_topic":          # its own bookkeeping, not work
                self._write("run: " + geminicli_tool(e))
        elif t == "tool_result" and e.get("status") not in (None, "success"):
            self._write("  failed or denied")
        elif t == "result":
            self._flush_words()
            self._write(f"done ({e.get('status')})")

    def _gemini(self, e):
        ev = e.get("event")
        s = e.get("step_update") or {}
        if ev == "init":
            self._found_session(e.get("conversation_id"))
        elif ev == "step_update" and s.get("step_type") == "tool":
            if s.get("state") == "ACTIVE":
                self._flush_words()
                self._write("run: " + gemini_tool(s))
            elif s.get("state") == "ERROR":
                self._write("  failed or denied")
        elif ev == "step_update" and s.get("step_type") == "agent_response":
            self.words.append(s.get("text_delta") or "")
            if s.get("state") == "DONE":
                self._flush_words()
        elif ev == "result":
            self._flush_words()
            self._write(f"done ({(e.get('result') or {}).get('status')})")

    def _claude(self, e, t):
        self._found_session(e.get("session_id"))
        if t == "assistant":
            for b in (e.get("message") or {}).get("content") or []:
                if b.get("type") == "text" and b.get("text", "").strip():
                    self._write("say: " + one_line(b["text"], 400))
                elif b.get("type") == "tool_use":
                    self._write("run: " + claude_tool(b))
        elif t == "result":
            self._write(f"done ({e.get('subtype')})")

    def _codex(self, e, t):
        item = e.get("item") or {}
        kind = item.get("type")
        if t == "thread.started":
            self._found_session(e.get("thread_id"))
        elif t == "item.started" and kind == "command_execution":
            self._write("run: " + one_line(item.get("command", "")))
        elif t == "item.completed" and kind == "command_execution" and item.get("exit_code"):
            self._write(f"  exit {item.get('exit_code')}")
        elif t == "item.completed" and kind == "agent_message":
            self._write("say: " + one_line(item.get("text", ""), 400))
        elif t == "item.completed" and kind == "file_change":
            for ch in item.get("changes", []):
                self._write(f"edit: {ch.get('kind', '?')} {ch.get('path', '?')}")
        elif t == "turn.completed":
            self._write("done")

    def _grok(self, e, t):
        if t == "text":
            self.words.append(e.get("data") or "")
        elif t == "tool_call":
            self._flush_words()
            self._write("run: " + grok_tool(e))
        elif t == "end":
            self._flush_words()
            self._write(f"done ({e.get('stopReason')})")

    def _cursor(self, e, t):
        self._found_session(e.get("session_id"))
        if t == "assistant":
            parts = (e.get("message") or {}).get("content") or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            if text.strip():
                self._write("say: " + one_line(text, 400))
        elif t == "tool_call" and e.get("subtype") == "started":
            self._write("run: " + cursor_tool(e))
        elif t == "result":
            self._write(f"done ({e.get('subtype')})")


def codex_cmd(args, model, run_dir, prompt):
    last = run_dir / "final.md"
    sandbox = {"read": "read-only", "write": "workspace-write", "full": "danger-full-access"}[args.mode]
    common = ["--json", "-o", str(last), "--skip-git-repo-check", "-m", model,
              "-c", f"model_reasoning_effort={args.effort}",
              "-c", f"sandbox_mode={sandbox}", "-c", "approval_policy=never"]
    if args.mode == "write":
        common += ["-c", "sandbox_workspace_write.network_access=true"]
    if args.schema:
        common += ["--output-schema", args.schema]
    base_url = getattr(args, "api_base_url", None)
    if base_url:
        # An OpenAI-compatible endpoint (a gateway, xAI...): a model provider of its own whose key
        # the runner puts in FOREMAN_API_KEY.
        provider = {"name": "foreman", "base_url": base_url, "env_key": "FOREMAN_API_KEY",
                    "wire_api": getattr(args, "api_wire", None) or "responses"}
        common += ["-c", "model_provider=foreman", "-c",
                   "model_providers.foreman={" + ", ".join(f"{k}={json.dumps(v)}" for k, v in provider.items()) + "}"]
    if args.resume:
        if args.add_dir:
            roots = ", ".join(json.dumps(str(Path(d).expanduser().resolve())) for d in args.add_dir)
            common += ["-c", f"sandbox_workspace_write.writable_roots=[{roots}]"]
        cmd = ["codex", "exec", "resume"] + common
        for img in args.image or []:
            cmd += [f"--image={img}"]          # -i takes several values and would eat the "-"
        return cmd + (["--last"] if args.resume == "last" else [args.resume]) + ["-"], prompt
    cmd = ["codex", "exec"] + common + ["-C", args.cd]
    for d in args.add_dir or []:
        cmd += ["--add-dir", d]
    for img in args.image or []:
        cmd += [f"--image={img}"]          # -i takes several values and would eat the "-"
    return cmd + ["-"], prompt


def codex_parse(run_dir, res):
    # Codex reports errors it then recovers from ("Reconnecting... 2/5"); only errors after the last
    # completed turn, or a failed turn, mean the run failed.
    pending = []
    for line in (run_dir / "stdout.log").read_text().splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            res.session = ev.get("thread_id")
        elif t == "turn.completed":
            pending = []
            u = ev.get("usage") or {}
            if u:
                tk = res.tokens or {"input": 0, "cached_input": 0, "output": 0}
                tk["input"] += u.get("input_tokens", 0)
                tk["cached_input"] += u.get("cached_input_tokens", 0)
                # Reasoning counted on top of output: overestimating keeps the budget guard safe.
                tk["output"] += u.get("output_tokens", 0) + u.get("reasoning_output_tokens", 0)
                res.tokens = tk
            if u.get("input_tokens") or u.get("output_tokens"):
                res.usage = (f"in {u.get('input_tokens', 0):,} (cached {u.get('cached_input_tokens', 0):,}),"
                             f" out {u.get('output_tokens', 0):,}, reasoning {u.get('reasoning_output_tokens', 0):,}")
        elif t in ("turn.failed", "error"):
            e = ev.get("error") or ev
            msg = (e.get("message") if isinstance(e, dict) else None) or json.dumps(e, ensure_ascii=False)[:500]
            if t == "turn.failed":
                res.errors.append(msg)
            elif not msg.startswith("Reconnecting"):      # retried by codex itself
                pending.append(msg)
        elif t == "item.completed":
            item = ev.get("item", {})
            it = item.get("type")
            if it == "command_execution":
                res.commands.append((item.get("command", ""), item.get("exit_code")))
            elif it == "file_change":
                for ch in item.get("changes", []):
                    res.files.append(f"{ch.get('kind', '?')} {ch.get('path', '?')}")
            elif it == "agent_message":
                res.final = item.get("text", "") or res.final
            elif it == "error" and "is deprecated" not in item.get("message", ""):
                # Config deprecation notices arrive as error items; they are warnings, not a failed run.
                res.errors.append(item.get("message", "")[:500])
    res.errors += pending
    last = run_dir / "final.md"
    if last.exists() and last.read_text().strip():
        res.final = last.read_text().strip()


def grok_cmd(args, model, run_dir, prompt):
    cmd = ["grok", "--prompt-file", str(run_dir / "prompt.md"), "-m", model, "--effort", args.effort,
           "--output-format", "streaming-json", "--no-auto-update", "--permission-mode", "bypassPermissions",
           "--cwd", args.cd]
    if args.resume:
        # A resumed session keeps its own sandbox and folders; passing a different one is refused.
        cmd += ["--continue"] if args.resume == "last" else ["-r", args.resume]
    else:
        # Grok only reports its session id at the end; choosing it up front means a timed-out
        # run can still be continued.
        args.preset_session = str(uuid.uuid4())
        cmd += ["--session-id", args.preset_session]
        cmd += ["--sandbox", {"read": "read-only", "write": "workspace", "full": "off"}[args.mode]]
        for d in args.add_dir or []:
            cmd += ["--add-dir", d]
    if args.schema:
        cmd += ["--json-schema", Path(args.schema).read_text()]
    if args.image:
        raise RuntimeError("grok backend: image attachments aren't supported by this wrapper")
    return cmd, None


def grok_parse(run_dir, res):
    events, other = json_events((run_dir / "stdout.log").read_text(errors="replace"))
    words, end = [], None                  # words: the text since the last tool call = the answer
    for e in events:
        t = e.get("type")
        if t == "text":
            words.append(e.get("data") or "")
            res.saw_work = True
        elif t == "tool_call":
            res.commands.append((grok_tool(e), None))
            res.saw_work = True
            words = []
        elif t == "end":
            end = e
        elif t == "error":
            res.errors.append(one_line(e.get("message") or e.get("error") or e, 500))
    res.final = "".join(words).strip()
    plain = [line for line in other if not line.startswith("{")]
    if plain:
        res.errors.append("\n".join(plain)[-800:])
    if end is None:
        res.incomplete = bool(events)
        return
    res.session = end.get("sessionId")
    if not res.final and end.get("structuredOutput") is not None:
        res.final = json.dumps(end["structuredOutput"], ensure_ascii=False)
    u = end.get("usage") or {}
    if u:
        cr = u.get("cache_read_input_tokens", 0) or 0
        res.tokens = {"input": (u.get("input_tokens", 0) or 0) + cr, "cached_input": cr,
                      "output": (u.get("output_tokens", 0) or 0) + (u.get("reasoning_tokens", 0) or 0)}
        cost = end.get("total_cost_usd")
        res.usage = (f"in {u.get('input_tokens', 0):,} (cache read {u.get('cache_read_input_tokens', 0):,}),"
                     f" out {u.get('output_tokens', 0):,}, reasoning {u.get('reasoning_tokens', 0):,}"
                     + (f", cost ${cost:.4f}" if isinstance(cost, (int, float)) else "")
                     + (f", turns {end.get('num_turns')}" if end.get("num_turns") else ""))
    if end.get("stopReason") not in (None, "end_turn"):
        res.errors.append(f"stopReason: {end.get('stopReason')}")
    if end.get("error"):
        res.errors.append(json.dumps(end["error"], ensure_ascii=False)[:500])


def claude_tool(block):
    inp = block.get("input") or {}
    detail = next((inp[k] for k in ("command", "file_path", "path", "pattern", "url", "query") if inp.get(k)), "")
    return one_line(f"{block.get('name', 'tool')} {detail}".strip())


# write mode: edits inside the working dir; Bash runs in Claude Code's sandbox (no writes
# elsewhere, no network). Use full mode when a task needs the network.
CLAUDE_WRITE_SETTINGS = json.dumps({"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True,
                                                "allowUnsandboxedCommands": False}})


def claude_cmd(args, model, run_dir, prompt):
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--model", model, "--effort", args.effort]
    if args.mode == "read":
        cmd += ["--allowedTools", "Read,Glob,Grep"]
    elif args.mode == "write":
        cmd += ["--permission-mode", "acceptEdits", "--settings", CLAUDE_WRITE_SETTINGS]
    else:
        cmd += ["--dangerously-skip-permissions"]
    for d in args.add_dir or []:
        cmd += ["--add-dir", d]
    if args.resume:
        cmd += ["--continue"] if args.resume == "last" else ["--resume", args.resume]
    else:
        args.preset_session = str(uuid.uuid4())
        cmd += ["--session-id", args.preset_session]
    if args.schema:
        cmd += ["--json-schema", Path(args.schema).read_text()]
    if getattr(args, "budget_cap", None):
        cmd += ["--max-budget-usd", f"{args.budget_cap:.2f}"]
    if args.image:
        raise RuntimeError("claude backend: image attachments aren't supported by this wrapper")
    return cmd, prompt


def claude_parse(run_dir, res):
    out = (run_dir / "stdout.log").read_text(errors="replace").strip()
    events, _ = json_events(out)
    if not events:
        res.final = res.plain_output = out
        return
    said, result = [], None
    for e in events:
        res.session = e.get("session_id") or res.session
        t = e.get("type")
        if t == "assistant":
            for b in (e.get("message") or {}).get("content") or []:
                if b.get("type") == "text":
                    said.append(b.get("text", ""))
                elif b.get("type") == "tool_use":
                    res.commands.append((claude_tool(b), None))
            res.saw_work = True
        elif t == "result":
            result = e
    if result is None:
        res.final = "\n".join(x for x in said if x.strip()).strip()   # partial: stopped before the end
        res.incomplete = True
        return
    res.final = str(result.get("result") or "").strip() or "\n".join(x for x in said if x.strip()).strip()
    if result.get("is_error") or result.get("subtype") != "success":
        res.errors.append(one_line(f"{result.get('subtype')}: {result.get('result') or result.get('errors') or ''}", 500))
    res.cost = result.get("total_cost_usd")
    u = result.get("usage") or {}
    cr, cw = u.get("cache_read_input_tokens", 0) or 0, u.get("cache_creation_input_tokens", 0) or 0
    if u:
        res.tokens = {"input": (u.get("input_tokens", 0) or 0) + cr + cw, "cached_input": cr,
                      "output": u.get("output_tokens", 0) or 0}
    res.usage = (f"in {u.get('input_tokens', 0):,} (cache read {u.get('cache_read_input_tokens', 0):,},"
                 f" write {u.get('cache_creation_input_tokens', 0):,}), out {u.get('output_tokens', 0):,}"
                 + (f", turns {result.get('num_turns')}" if result.get("num_turns") else ""))


def cursor_cmd(args, model, run_dir, prompt):
    cmd = ["cursor-agent", "-p", "--output-format", "stream-json", "--trust", "--workspace", args.cd,
           "--model", model]
    if args.mode == "read":
        cmd += ["--mode", "ask"]
    else:
        cmd += ["--force", "--sandbox", "enabled" if args.mode == "write" else "disabled"]
    for d in args.add_dir or []:
        cmd += ["--add-dir", d]
    if args.resume:
        cmd += ["--continue"] if args.resume == "last" else ["--resume", args.resume]
    if args.schema:
        prompt += "\n\nReturn ONLY a JSON object matching this JSON Schema:\n" + Path(args.schema).read_text()
    if args.image:
        raise RuntimeError("cursor backend: image attachments aren't supported by this wrapper")
    return cmd + ["--", prompt], None


def cursor_parse(run_dir, res):
    out = (run_dir / "stdout.log").read_text(errors="replace").strip()
    events, _ = json_events(out)
    if not events:
        res.final = res.plain_output = out
        return
    said, since_tool, result = [], [], None
    for e in events:
        res.session = e.get("session_id") or e.get("sessionId") or e.get("chatId") or e.get("chat_id") or res.session
        t = e.get("type")
        if t == "assistant":
            parts = (e.get("message") or {}).get("content") or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            said.append(text)
            since_tool.append(text)
            res.saw_work = True
        elif t == "tool_call" and e.get("subtype") == "started":
            res.commands.append((cursor_tool(e), None))
            res.saw_work = True
            since_tool = []
        elif t == "error":
            res.errors.append(one_line(e.get("message") or e.get("error") or e, 500))
        elif t == "result":
            result = e
    if result is None:
        res.final = "\n".join(x for x in said if x.strip()).strip()   # partial: stopped before the end
        res.incomplete = True
        return
    # Cursor's result is every assistant message run together; the answer is what came after the
    # last tool call.
    res.final = "".join(since_tool).strip() or str(result.get("result") or result.get("text") or "").strip()
    if result.get("is_error") or result.get("subtype") not in (None, "success"):
        res.errors.append(json.dumps({k: result.get(k) for k in ("subtype", "error") if result.get(k)}, ensure_ascii=False))
        if res.final:
            res.errors.append(res.final[:800])
    u = result.get("usage") or {}
    if u:
        cr = u.get("cacheReadTokens", 0) or 0
        res.tokens = {"input": (u.get("inputTokens", 0) or 0) + cr + (u.get("cacheWriteTokens", 0) or 0),
                      "cached_input": cr, "output": u.get("outputTokens", 0) or 0}
        res.usage = ", ".join(f"{k} {v:,}" if isinstance(v, int) else f"{k} {v}" for k, v in u.items())


def gemini_tool(step):
    info = step.get("tool_info") or {}
    params = info.get("parameters") or {}
    detail = next((params[k] for k in ("CommandLine", "Path", "AbsolutePath", "TargetFile", "Query", "Url", "Pattern")
                   if params.get(k)), "") or next((v for v in params.values() if isinstance(v, str) and v), "")
    return one_line(f"{step.get('tool_name') or info.get('name') or 'tool'} {detail}".strip())


# read mode: agy has no read-only sandbox, so its file-edit tools are denied and the brief says so.
# A shell command can still write inside the folder; check the diff when it matters.
GEMINI_READ_SETTINGS = json.dumps({"permissions": {"deny": ["write_file(*)"]}})
GEMINI_READ_NOTE = "READ-ONLY TASK: do not create, edit or delete any file, by tool or by shell command.\n\n"


def gemini_cmd(args, model, run_dir, prompt):
    """Gemini through the Antigravity CLI. Headless runs can't answer a permission prompt (the run
    ends with no answer), so every mode must leave nothing to ask: the default permission mode
    plus --sandbox runs commands and edits inside the folder on its own."""
    if args.mode == "read":
        prompt = GEMINI_READ_NOTE + prompt
    cmd = ["agy", "-p", prompt, "--output-format", "stream-json", "--model", model]
    if args.mode == "read":
        cmd += ["--sandbox", "--settings", GEMINI_READ_SETTINGS]
    elif args.mode == "write":
        cmd += ["--sandbox"]
    else:
        cmd += ["--dangerously-skip-permissions"]
    for d in args.add_dir or []:
        cmd += ["--add-dir", d]
    if args.resume:
        cmd += ["--continue"] if args.resume == "last" else ["--conversation", args.resume]
    if args.schema:
        cmd += ["--json-schema", args.schema]
    if args.image:
        raise RuntimeError("agy backend: image attachments aren't supported by this wrapper")
    return cmd, None


def gemini_parse(run_dir, res):
    out = (run_dir / "stdout.log").read_text(errors="replace").strip()
    events, _ = json_events(out)
    if not events:
        res.final = res.plain_output = out
        return
    said, seen_tools, result = {}, set(), None
    for e in events:
        ev = e.get("event")
        s = e.get("step_update") or {}
        if ev == "init":
            res.session = e.get("conversation_id") or res.session
        elif ev == "step_update" and s.get("step_type") == "tool":
            if s.get("step_index") not in seen_tools:
                seen_tools.add(s.get("step_index"))
                res.commands.append((gemini_tool(s), None))
            res.saw_work = True
        elif ev == "step_update" and s.get("step_type") == "agent_response" and s.get("text_delta"):
            said.setdefault(s.get("step_index"), []).append(s["text_delta"])
            res.saw_work = True
        elif ev == "error":
            res.errors.append(one_line(e.get("message") or e.get("error") or e, 500))
        elif ev == "result":
            result = e.get("result") or {}
    spoken = "\n\n".join(t for t in ("".join(v).strip() for v in said.values()) if t)
    if result is None:
        res.final = spoken   # partial: stopped before the end
        res.incomplete = True
        return
    res.session = result.get("conversation_id") or res.session
    res.final = str(result.get("response") or "").strip()
    if not res.final and result.get("structured_output") is not None:
        res.final = json.dumps(result["structured_output"], ensure_ascii=False)
    if result.get("status") != "SUCCESS" or result.get("error"):
        res.errors.append(one_line(f"{result.get('status')}: {result.get('error') or ''}", 500))
    if not res.final:
        # A tool that needed a permission prompt: agy denies it and ends the turn with no answer.
        stderr = (run_dir / "stderr.log").read_text(errors="replace") if (run_dir / "stderr.log").exists() else ""
        denied = next((line for line in stderr.splitlines() if "auto-denied" in line), None)
        res.errors.append(one_line(denied, 400) if denied else "the agent ended its turn with no answer")
        res.final = spoken
    u = result.get("usage") or {}
    if u:
        cr = u.get("cache_read_tokens", 0) or 0
        res.tokens = {"input": (u.get("input_tokens", 0) or 0) + cr, "cached_input": cr,
                      "output": (u.get("output_tokens", 0) or 0) + (u.get("thinking_tokens", 0) or 0)}
        res.usage = (f"in {u.get('input_tokens', 0):,} (cache read {u.get('cache_read_tokens', 0):,}),"
                     f" out {u.get('output_tokens', 0):,}, thinking {u.get('thinking_tokens', 0):,}"
                     + (f", turns {result.get('num_turns')}" if result.get("num_turns") else ""))


def geminicli_tool(e):
    args = e.get("parameters") or {}
    detail = next((args[k] for k in ("command", "file_path", "path", "dir_path", "pattern", "query", "url")
                   if args.get(k)), "")
    return one_line(f"{e.get('tool_name') or 'tool'} {detail}".strip())


def gemini_api_alias(home, model, effort):
    """A Gemini CLI model alias that pins the thinking level (the CLI has no effort flag). Added to
    the agent home's settings (both the plain and the sandbox copy) and never removed, so parallel
    runs with other efforts don't disturb each other."""
    name = f"fm-{model}-{effort}"
    with locked():
        for settings in (home / ".gemini" / "settings.json", home / ".cache" / ".gemini" / "settings.json"):
            try:
                data = json.loads(settings.read_text())
            except (OSError, json.JSONDecodeError):
                data = {}
            aliases = data.setdefault("modelConfigs", {}).setdefault("customAliases", {})
            want = {"modelConfig": {"model": model, "generateContentConfig": {
                "thinkingConfig": {"thinkingLevel": effort.upper()}}}}
            if aliases.get(name) != want:
                aliases[name] = want
                write_atomic(settings, json.dumps(data, indent=1))
    return name


def geminicli_cmd(args, model, run_dir, prompt):
    """gemini-api agent runs: the Gemini CLI on the user's AI Studio key, in a HOME of its own.
    read = plan mode, write = yolo inside the CLI's sandbox (writes outside -C are refused),
    full = yolo with no sandbox."""
    home = Path(args.child_env["HOME"])
    if args.schema:
        prompt += "\n\nReturn ONLY a JSON object matching this JSON Schema:\n" + Path(args.schema).read_text()
    if args.image:
        raise RuntimeError("gemini CLI backend: image attachments aren't supported by this wrapper")
    cmd = ["gemini", "-p", prompt, "-m", gemini_api_alias(home, model, args.effort),
           "--output-format", "stream-json", "--skip-trust"]
    cmd += {"read": ["--approval-mode", "plan", "--sandbox"], "write": ["--approval-mode", "yolo", "--sandbox"],
            "full": ["--approval-mode", "yolo"]}[args.mode]
    for d in args.add_dir or []:
        cmd += ["--include-directories", str(Path(d).expanduser().resolve())]
    if args.resume:
        cmd += ["--resume", "latest" if args.resume == "last" else args.resume]
    else:
        args.preset_session = str(uuid.uuid4())
        cmd += ["--session-id", args.preset_session]
    return cmd, None


def geminicli_parse(run_dir, res):
    out = (run_dir / "stdout.log").read_text(errors="replace").strip()
    events, _ = json_events(out)
    if not events:
        res.final = res.plain_output = out
        return
    since_tool, said, result = [], [], None
    for e in events:
        t = e.get("type")
        if t == "init":
            res.session = e.get("session_id") or res.session
        elif t == "message" and e.get("role") == "assistant":
            since_tool.append(e.get("content") or "")
            said.append(e.get("content") or "")
            res.saw_work = True
        elif t == "tool_use":
            if e.get("tool_name") != "update_topic":
                res.commands.append((geminicli_tool(e), None))
            since_tool = []
            res.saw_work = True
        elif t == "error":
            res.errors.append(one_line(e.get("message") or e, 500))
        elif t == "result":
            result = e
    answer = "".join(since_tool).strip() or "".join(said).strip()
    if result is None:
        res.final = answer               # partial: stopped before the end
        res.incomplete = True
        return
    res.final = answer
    if result.get("status") != "success":
        err = result.get("error")
        res.errors.append(one_line((err.get("message") if isinstance(err, dict) else err) or result.get("status"), 500))
    st = result.get("stats") or {}
    if st:
        out_tokens = max(st.get("total_tokens", 0) - st.get("input_tokens", 0), st.get("output_tokens", 0))
        res.tokens = {"input": st.get("input_tokens", 0), "cached_input": st.get("cached", 0), "output": out_tokens}
        res.usage = (f"in {st.get('input_tokens', 0):,} (cached {st.get('cached', 0):,}), out {out_tokens:,} "
                     f"(thinking included), tool calls {st.get('tool_calls', 0)}")


BACKENDS = {
    "geminicli": (geminicli_cmd, geminicli_parse),
    "agy": (gemini_cmd, gemini_parse),
    "claude": (claude_cmd, claude_parse),
    "codex": (codex_cmd, codex_parse),
    "grok": (grok_cmd, grok_parse),
    "cursor": (cursor_cmd, cursor_parse),
}
