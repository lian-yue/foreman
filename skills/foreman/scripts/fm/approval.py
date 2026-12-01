"""Approvals: one chain decides every permission request an agent raises (run this command, edit
this file, fetch this URL), whatever platform it runs on.

The chain is a list of approvers tried in order (config "approval.chain", or --approve per run); each
says allow, deny, or passes the request on:
  rules          the rule lists (config "approval.allow" / "approval.deny"); reads pass; edits inside
                 the writable folders (the run's folder, --writes / --add-dir, the temp folders) pass;
                 anything else is passed on, not refused
  auto           the clear cases by the rules; the rest passes on, or, when auto is last, is
                 allowed within the platform's own sandbox for the run's mode
  allow / deny   always
  model:<words>  ask a model (any platform, account or model a request can name: "model:sol",
                 "model:grok", "model:anthropic api opus 中") for allow / deny / unsure
  host           queue it for the host agent (or the user): `foreman approvals`, then
                 `foreman approve <name> <id>` / `foreman deny ...`. Unanswered within
                 approval.timeout_seconds -> on_timeout.
  self[:<model>] the same queue, for the host to review with its own subagent (on that model:
                 "self:opus", "self:sonnet")
Nothing decided at the end of the chain is denied. A chain that is just ["auto"] intercepts
nothing: the platform's sandbox alone governs the run, as without approvals.
"""
import fnmatch
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import store

@dataclass
class Request:
    """One permission request, in one shape for every platform."""
    kind: str                   # execute | edit | read | fetch | other
    title: str                  # what it wants, one line
    command: str = ""           # for execute
    paths: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    def subject(self):
        return self.command if self.kind == "execute" else (", ".join(self.paths) or self.title)


def chain_of(config, job):
    chain = getattr(job, "approve", None) or (config.get("approval") or {}).get("chain") or ["auto"]
    return [c.strip() for c in (chain.split(",") if isinstance(chain, str) else chain) if c.strip()]


def intercepts(config, job):
    """Whether the run needs its permission requests: any chain but a bare "auto", or a read-only
    run that may still write some places (only the approvals can tell those apart)."""
    return chain_of(config, job) != ["auto"] or getattr(job, "read_only", False)


def _match(pattern, req, scope):
    kind, _, glob = pattern.partition(":")
    if not glob:
        kind, glob = "any", pattern
    want = {"cmd": "execute", "exec": "execute"}.get(kind, kind)       # cmd:<glob> is about commands
    if want != "any" and want != req.kind:
        return False
    subjects = [req.command] if req.kind == "execute" else (req.paths or [req.title])
    return any(fnmatch.fnmatch(s, glob) for s in subjects if s)


def glob_match(path, pattern):
    """Path globs: `**` any number of folders (none included), `*` / `?` within one name."""
    import re
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.fullmatch(out, path) is not None


def read_only(job):
    """A read-only run: nothing may be written except what --writes names and the temp folders."""
    return job.mode == "read" or getattr(job, "read_only", False)


def writable_roots(job):
    """Where a run may write without asking anyone: the folders/globs it was given (--writes,
    relative to its folder: a subfolder, or patterns like **/.cache/**), else its whole folder
    (never for a read-only run), plus --add-dir folders and the temp folders."""
    import tempfile
    base = Path(job.cd)
    given = [str(base / w) if not os.path.isabs(w) else w for w in getattr(job, "writes", None) or []]
    if not given and not read_only(job):
        given = [str(base)]
    given += [str(base / d) if not os.path.isabs(d) else d for d in getattr(job, "add_dir", None) or []]
    given += [tempfile.gettempdir(), "/tmp", os.environ.get("TMPDIR") or tempfile.gettempdir()]
    out = []
    for g in given:
        cut = min([g.index(c) for c in "*?[" if c in g] or [len(g)])
        resolved = str(Path(g[:cut]).resolve()) if cut else g
        out.append(resolved.rstrip("/") + ("/" + g[cut:].lstrip("/") if cut < len(g) else ""))
    return out


def _writable(path, job):
    p = (Path(path) if os.path.isabs(path) else Path(job.cd) / path).resolve().as_posix()
    for root in (r.replace(os.sep, "/") for r in writable_roots(job)):
        if any(ch in root for ch in "*?["):
            if glob_match(p, root):
                return True
        elif p == root or p.startswith(root.rstrip("/") + "/"):
            return True
    return False


def by_rules(config, job, req):
    """Deny rules first (config approval.deny; the defaults deny git push, sudo, rm -rf / ...); reads pass; edits inside the writable roots pass; allow rules; anything else
    is passed on to the next approver (an agent that needs more says so, and the chain answers)."""
    rules = (config.get("approval") or {})
    for pat in rules.get("deny", []):
        if _match(pat, req, job):
            return "deny", f"rule deny {pat}"
    if req.kind == "read":
        return "allow", "reading"
    if req.kind == "edit" and req.paths and all(_writable(p, job) for p in req.paths):
        return "allow", "inside the writable folders"
    for pat in list(rules.get("allow", [])) + list(getattr(job, "allow_rules", None) or []):
        if _match(pat, req, job):
            return "allow", f"rule allow {pat}"
    return None, None


def by_model(config, job, req, words):
    """Ask a model through foreman itself (read-only, one answer) for allow / deny / unsure."""
    brief = (f"You review one permission request from a coding agent working in {job.cd}"
             f"{' (write scope: ' + ', '.join(job.writes) + ')' if getattr(job, 'writes', None) else ''}, "
             f"mode {job.mode}. Its task: {one(getattr(job, 'task_summary', ''), 600)}\n\n"
             f"Request: {req.kind}: {req.subject()}\n\n"
             "Allow what the task plainly needs and is safe; deny anything destructive, outside the folder "
             "or scope, publishing, credential access or network use the task doesn't need. Answer ONLY a "
             'JSON object: {"decision": "allow" | "deny" | "unsure", "reason": "<one line>"}')
    cmd = [sys.executable, str(Path(__file__).resolve().parent.parent / "foreman.py"), "run", "--use", words,
           "--mode", "read", "--quiet", "--timeout", "180", "-C", job.cd, "--approve", "auto",
           "--consult", "none"]
    if "api" in words.lower().split():
        cmd += ["--oneshot", "--user-asked"]
    try:
        r = subprocess.run(cmd + [brief], capture_output=True, text=True, timeout=240)
        text = r.stdout.strip()
        obj = json.loads(text[text.index("{"):text.rindex("}") + 1])
        decision = str(obj.get("decision", "")).lower()
        if decision in ("allow", "deny"):
            return decision, f"{words}: {one(obj.get('reason', ''), 160)}"
    except (ValueError, subprocess.TimeoutExpired, OSError):
        pass
    return None, None


def by_host(config, job, req, run_name, echo, hint=""):
    """Queue it; wait for `foreman approve` / `foreman deny` (by the host agent, its own subagent, or
    the user)."""
    q = store.DATA_DIR / "approvals" / run_name
    q.mkdir(parents=True, exist_ok=True)
    n = len(list(q.glob("*.json")))
    while True:                                   # claim the next number atomically: requests can arrive together
        n += 1
        entry = {"id": str(n), "run": run_name, "kind": req.kind, "subject": req.subject(), "title": req.title,
                 "asked": store.stamp(store.now()), "decision": None, "hint": hint}
        try:
            fd = os.open(q / f"{n}.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(entry, indent=1, ensure_ascii=False))
        break
    rid = str(n)
    echo(f"APPROVAL NEEDED #{rid}: {req.kind}: {one(req.subject(), 200)}{' (' + hint + ')' if hint else ''}"
         f"  ->  foreman approve {run_name} {rid}  |  foreman deny {run_name} {rid}")
    settings = config.get("approval") or {}
    deadline = time.time() + float(settings.get("timeout_seconds", 600))
    while time.time() < deadline:
        cur = store.read_json(q / f"{rid}.json", entry)
        if cur.get("decision") in ("allow", "deny"):
            if cur.get("always") and cur["decision"] == "allow":
                job.always = (getattr(job, "always", None) or set()) | {(req.kind, req.subject())}
            return cur["decision"], f"host: {cur.get('reason') or cur['decision']}"
        time.sleep(1)
    out = settings.get("on_timeout", "deny")
    store.write_atomic(q / f"{rid}.json", json.dumps(dict(entry, decision=out, reason="timed out"), indent=1))
    return out, "host: no answer in time"


def read_only_command(config, cmd):
    """A command on the read-only list (config approval.read_only_commands) with none of the write
    markers (approval.write_markers: redirection, -delete, rm, sed -i...)."""
    a = config.get("approval") or {}
    c = " " + " ".join((cmd or "").split()) + " "
    if any(m in c for m in a.get("write_markers", [])):
        return False
    return any(fnmatch.fnmatch(c.strip(), pat) for pat in a.get("read_only_commands", []))


def decide(config, job, req, run_name, echo):
    """(allow?, who decided, why) for one request, walking the chain.
    A read-only run never gets an edit outside its writable places; its commands pass only when on
    the read-only list or allowed by an approver that judges them (a final "auto" allows nothing
    there unless the platform runs a real read-only sandbox). "--always" answers repeat exactly."""
    key = (req.kind, req.subject())
    if key in (getattr(job, "always", None) or set()):
        echo(f"allowed (always): {req.kind}: {one(req.subject(), 160)}")
        return True, "always", "approved before with --always"
    ro = read_only(job)
    if ro and req.kind == "edit" and not (req.paths and all(_writable(p, job) for p in req.paths)):
        echo(f"DENIED (read-only run): {req.kind}: {one(req.subject(), 160)}")
        return False, "read-only", "read-only run"
    if ro and req.kind == "execute" and read_only_command(config, req.command):
        echo(f"allowed (read-only command): {one(req.command, 160)}")
        return True, "read-only command", "on the read-only command list"
    chain = chain_of(config, job)
    for i, approver in enumerate(chain):
        if approver == "auto":
            # The clear cases itself (rules); the rest passes on, or is allowed when nobody follows
            # (the platform's sandbox still holds) - never a command or tool in a read-only run
            # without a real read-only sandbox.
            decision, why = by_rules(config, job, req)
            if not decision and i == len(chain) - 1 and not (ro and req.kind != "read"
                                                             and not getattr(job, "readonly_sandbox", False)):
                decision, why = "allow", "auto (within the sandbox)"
        elif approver == "allow":
            decision, why = "allow", approver
        elif approver == "deny":
            decision, why = "deny", "deny"
        elif approver == "rules":
            decision, why = by_rules(config, job, req)
        elif approver.startswith("model:"):
            decision, why = by_model(config, job, req, approver[len("model:"):].strip())
        elif approver == "host" or approver == "self" or approver.startswith("self:"):
            model = approver.partition(":")[2].strip()
            hint = ("review it with your own subagent" + (f" on {model}" if model else "")) if approver != "host" else ""
            decision, why = by_host(config, job, req, run_name, echo, hint)
        else:
            decision, why = None, None
        if decision:
            echo(f"{'allowed' if decision == 'allow' else 'DENIED'} ({approver}): {req.kind}: {one(req.subject(), 160)}"
                 + (f" - {why}" if why and why != approver else ""))
            return decision == "allow", approver, why
    echo(f"DENIED (end of chain): {req.kind}: {one(req.subject(), 160)}")
    return False, "end of chain", "no approver allowed it"


def pending(run_name=None):
    root = store.DATA_DIR / "approvals"
    out = []
    for f in sorted(root.glob(f"{run_name or '*'}/*.json")) if root.is_dir() else []:
        try:
            e = json.loads(f.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            continue                              # being written this instant
        if e.get("id") and e.get("decision") is None:
            out.append(e)
    return out


def answer(run_name, rid, decision, reason="", always=False):
    q = store.DATA_DIR / "approvals" / run_name
    ids = [e["id"] for e in pending(run_name)] if rid == "all" else [rid]
    done = []
    for i in ids:
        f = q / f"{i}.json"
        e = store.read_json(f, None)
        if not e or e.get("decision") is not None:
            continue
        e.update(decision=decision, reason=reason, always=always, answered=store.stamp(store.now()))
        store.write_atomic(f, json.dumps(e, indent=1, ensure_ascii=False))
        done.append(i)
    return done


def one(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"
