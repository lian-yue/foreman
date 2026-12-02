"""Approvals: one chain decides every permission request an agent raises (run this command, edit
this file, fetch this URL), whatever platform it runs on.

The chain is a list of approvers tried in order (config "approval.chain", or --approve per run); each
says allow, deny, or passes the request on:
  rules          the rule lists (config "approval.allow" / "approval.deny"); reads pass; edits inside
                 the writable folders (the run's folder, --writes / --add-dir, the temp folders) pass;
                 anything else is passed on, not refused
  auto           the clear cases by the rules; the rest passes on, or, when auto is last, is
                 allowed within the platform's own sandbox for the run's mode. A request to leave
                 the sandbox (Codex escalations, agy BypassSandbox) is allowed by auto only for a
                 command on the read-only list (network reads: curl an RFC, fetch docs)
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
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import audit, store

@dataclass
class Request:
    """One permission request, in one shape for every platform."""
    kind: str                   # execute | edit | read | fetch | other
    title: str                  # what it wants, one line
    command: str = ""           # for execute
    paths: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)
    escalation: bool = False    # allowing it runs it outside the platform's sandbox (Codex, agy)

    def subject(self):
        return self.command if self.kind == "execute" else (", ".join(self.paths) or self.title)


def chain_of(config, job):
    chain = getattr(job, "approve", None) or (config.get("approval") or {}).get("chain") or ["auto"]
    return [c.strip() for c in (chain.split(",") if isinstance(chain, str) else chain) if c.strip()]


def intercepts(config, job):
    """Whether the run needs its permission requests: any chain but a bare "auto", or a read-only
    run that may still write some places (only the approvals can tell those apart)."""
    return chain_of(config, job) != ["auto"] or getattr(job, "read_only", False)


def _match(pattern, req, path=None):
    kind, _, glob = pattern.partition(":")
    if not glob:
        kind, glob = "any", pattern
    want = {"cmd": "execute", "exec": "execute"}.get(kind, kind)       # cmd:<glob> is about commands
    if want != "any" and want != req.kind:
        return False
    subjects = [req.command] if req.kind == "execute" else (req.paths or [req.title])
    if path is not None:
        subjects = [path]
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


def _roots(job, temp):
    """The run's own writable places (temp=False: --writes, else its whole folder unless read-only,
    plus --add-dir) or the temp folders (temp=True), resolved; globs keep their pattern part."""
    import tempfile
    base = Path(job.cd)
    if temp:
        given = [tempfile.gettempdir(), "/tmp", os.environ.get("TMPDIR") or tempfile.gettempdir()]
    else:
        given = [str(base / w) if not os.path.isabs(w) else w for w in getattr(job, "writes", None) or []]
        if not given and not read_only(job):
            given = [str(base)]
        given += [str(base / d) if not os.path.isabs(d) else d for d in getattr(job, "add_dir", None) or []]
    out = []
    for g in given:
        cut = min([g.index(c) for c in "*?[" if c in g] or [len(g)])
        resolved = str(Path(g[:cut]).resolve()) if cut else g
        out.append(resolved.rstrip("/") + ("/" + g[cut:].lstrip("/") if cut < len(g) else ""))
    return out


def writable_roots(job):
    """Where a run may write without asking anyone: the folders/globs it was given (--writes,
    relative to its folder: a subfolder, or patterns like **/.cache/**), else its whole folder
    (never for a read-only run), plus --add-dir folders and the temp folders."""
    return _roots(job, False) + _roots(job, True)


def _under(p, root):
    if any(ch in root for ch in "*?["):
        return glob_match(p, root)
    return p == root or p.startswith(root.rstrip("/") + "/")


def _writable(path, job):
    """Whether a path is in the run's writable places. The temp folders don't count for the run's
    own folder in a read-only run: a project that lives in a temp folder stays read-only there."""
    p = (Path(path) if os.path.isabs(path) else Path(job.cd) / path).resolve().as_posix()
    if any(_under(p, r.replace(os.sep, "/")) for r in _roots(job, False)):
        return True
    if read_only(job) and _under(p, Path(job.cd).resolve().as_posix()):
        return False
    return any(_under(p, r.replace(os.sep, "/")) for r in _roots(job, True))


def by_rules(config, job, req):
    """Deny rules first (config approval.deny; the defaults deny git push, sudo, rm -rf / ...); reads pass; edits inside the writable roots pass; allow rules; anything else
    is passed on to the next approver (an agent that needs more says so, and the chain answers)."""
    rules = (config.get("approval") or {})
    for pat in rules.get("deny", []):
        if _match(pat, req):
            return "deny", f"rule deny {pat}"
    if req.kind in ("read", "fetch"):
        # Fetching a page (standards, docs, RFCs) writes nothing here: read-only limits writing,
        # not the network. The deny rules above still apply.
        return "allow", "reading" if req.kind == "read" else "fetching (reading the web)"
    allowed = list(rules.get("allow", [])) + list(getattr(job, "allow_rules", None) or [])
    if req.kind == "edit" and req.paths:
        for path in req.paths:
            if not _writable(path, job) and not any(_match(pat, req, path) for pat in allowed):
                return None, None
        return "allow", "all edit paths covered by the writable folders or allow rules"
    for pat in allowed:
        if _match(pat, req):
            return "allow", f"rule allow {pat}"
    return None, None


def correction_key(job, req):
    return audit.fingerprint(["approval", job.cd, job.mode, read_only(job), getattr(job, "writes", None),
                              getattr(job, "add_dir", None), req.kind, req.subject(), req.paths, req.escalation, req.raw])


def judged(config, job, req, approver):
    """Consult a named reviewer, scored group or discussion, within this request's authority."""
    from . import panel, readable, roles, status
    from .providers import all_providers
    from . import request as selector
    providers = all_providers(config)
    key = correction_key(job, req)
    fixed = roles.fixed_context(job)
    revision = None
    if getattr(job, "run_name", None):
        rec = store.read_json(store.SESSIONS_FILE, {}).get(job.run_name, {})
        revision = rec.get("last_instruction")
    task = getattr(job, "task_summary", "")
    # A cached decision applies only to this task, scope, rule set, chain and request.
    cachekey = "approval|" + audit.fingerprint([key, job.run_name, revision, task, fixed, approver, config["approval"],
                                                config["reviews"], config["panels"], config["context"], chain_of(config, job)])
    minutes = config["approval"].get("cache_minutes", config["cache_ttl_minutes"])
    hit = status.get(cachekey) if minutes else None
    if type(hit) is bool:
        return ("allow" if hit else "deny"), "cached review"
    prompt = (f"Does this task authorize this exact {req.kind} request in {job.cd}? Mode {job.mode}. "
              f"Outside sandbox: {req.escalation}. Writable scope: {getattr(job, 'writes', None)}. "
              "Apply the rules, consider side effects and limit permission to the requested operation.\n"
              f"Task: {one(task, 1600)}\nRequest: {req.subject()}\nPaths: {req.paths}")
    kind, group = approver.split(":", 1)
    if kind == "model":
        settings = config["reviews"]["approval"]
        spec = selector.parse(group, config, providers)
        reply = panel.one_vote(config, job, "approval", group, prompt, settings,
                               readable.history(job, config["context"]["max_messages"]), model=spec.get("family"))
        score = (reply or {}).get("score")
        decision = None if score is None else True if score >= settings["yes"] else False if score <= settings["no"] else None
        result = {"decision": decision, "votes": [reply] if reply else [], "unavailable": [] if reply else [group]}
    elif kind == "review":
        result = panel.review(config, providers, job, group, prompt)
    else:
        discussion = panel.discuss(config, providers, job, group, prompt + '\nPropose just {"allow":true} or {"allow":false}.',
                                   proposal_schema="permission", validate=permission_decision)
        try:
            decision = permission_decision(discussion["draft"]) if discussion["status"] in panel.ACCEPTED else None
        except ValueError:
            decision = None
        result = {"decision": decision,
                  "votes": discussion["rounds"][-1]["votes"] if discussion["rounds"] else [],
                  "unavailable": discussion["unavailable"]}
    current = store.read_json(store.SESSIONS_FILE, {}).get(job.run_name, {})
    if current.get("last_instruction") != revision or roles.fixed_context(job) != fixed:
        result = dict(result, decision=None)
    decision = result["decision"]
    expires = None
    if minutes and decision is not None:
        cache = dict(config, cache_ttl_minutes=minutes)
        status.put(cachekey, decision, cache)
        expires = store.stamp(status.expiry(cache))
    audit.record(job, "approval", req.subject(), result, source=approver, key=key, expires=expires)
    return (None, None) if decision is None else ("allow" if decision else "deny", "reviewed permission request")


def permission_decision(text):
    from . import reply_json
    decision = reply_json.select(text, lambda obj: obj["allow"] if type(obj.get("allow")) is bool else None)
    if decision is None:
        raise ValueError("permission proposal needs a boolean allow decision")
    return decision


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
        roles = getattr(job, "roles", None)
        if roles and roles.stop.is_set():
            store.write_atomic(q / f"{rid}.json", json.dumps(dict(entry, decision="deny", reason="task ended")))
            return "deny", "task ended"
        cur = store.read_json(q / f"{rid}.json", entry)
        if cur.get("decision") in ("allow", "deny"):
            if cur.get("always") and cur["decision"] == "allow":
                job.always = (getattr(job, "always", None) or set()) | {(req.kind, req.subject(), req.escalation)}
            return cur["decision"], f"host: {cur.get('reason') or cur['decision']}"
        time.sleep(1)
    out = settings.get("on_timeout", "deny")
    store.write_atomic(q / f"{rid}.json", json.dumps(dict(entry, decision=out, reason="timed out"), indent=1))
    return out, "host: no answer in time"


def read_only_command(config, cmd):
    """A command on the read-only list (config approval.read_only_commands) with none of the write
    markers (approval.write_markers: redirection, -delete, rm, sed -i...)."""
    import re
    a = config.get("approval") or {}
    c = " " + " ".join((cmd or "").split()) + " "
    # Output thrown away or merged is no write: `2>/dev/null`, `>/dev/null`, `2>&1`, `curl -o /dev/null`.
    c = re.sub(r"(?:\d?>>?|&>)\s*(?:/dev/null|&\d)(?=\s)|\s(?:-o|--output)\s+/dev/null(?=\s)", " ", c)
    if any(m in c for m in a.get("write_markers", [])):
        return False
    return any(fnmatch.fnmatch(c.strip(), pat) for pat in a.get("read_only_commands", []))


def unconfined_read(config, command):
    """Recognise simple inspection commands when the backend cannot enforce filesystem isolation."""
    import re
    import shlex
    from urllib.parse import urlsplit

    if not read_only_command(config, command):
        return False
    # Remove only literal discard redirections. Interpret no pipelines, expansions or compound shell.
    text = re.sub(r"(?<!\S)(?:[12]?>/dev/null|2>&1)(?=\s|$)", " ", command)
    if any(c in text for c in ";()&|<>\n\r$" + chr(96) + "\\"):
        return False
    try:
        argv = shlex.split(text)
    except ValueError:
        return False
    if not argv:
        return False
    program, args = argv[0], argv[1:]
    plain = {"pwd", "ls", "cat", "head", "tail", "wc", "stat", "du", "df", "which", "echo"}
    if program in plain:
        return all(not a.startswith("--") or a == "--" for a in args)
    if program in ("grep", "rg"):
        return all(not a.startswith("-") or re.fullmatch(r"-[invrHhFle]+", a) or a == "--" for a in args)
    if program == "git":
        return args in (["rev-parse", "--show-toplevel"], ["--version"])
    if program != "curl":
        return False
    urls = 0
    i = 0
    while i < len(args):
        arg = args[i]
        if re.fullmatch(r"-[fsSIL]+", arg) or arg in ("--fail", "--silent", "--show-error", "--head", "--location"):
            pass
        elif arg in ("-o", "--output", "-w", "--write-out"):
            i += 1
            if i >= len(args) or args[i] != ("/dev/null" if arg in ("-o", "--output") else "%{http_code}"):
                return False
        elif urlsplit(arg).scheme in ("https", "http") and urlsplit(arg).hostname:
            urls += 1
        else:
            return False
        i += 1
    return urls > 0


def decide(config, job, req, run_name, echo):
    roles = getattr(job, "roles", None)
    if roles:
        with roles.lock:
            roles.pending += 1
    try:
        result = _decide(config, job, req, run_name, echo)
    finally:
        if roles:
            with roles.lock:
                roles.pending -= 1
    ok, who, why = result
    if why != "reviewed permission request":
        audit.record(job, "approval", req.subject(), {"decision": ok}, source=who + ": " + why,
                     key=correction_key(job, req))
    return result


def _decide(config, job, req, run_name, echo):
    """(allow?, who decided, why) for one request, walking the chain.
    A read-only run never gets an edit outside its writable places; its commands pass only when on
    the read-only list or allowed by an approver that judges them (a final "auto" allows nothing
    there unless the platform runs a real read-only sandbox). "--always" answers repeat exactly."""
    from . import scratch
    if getattr(job, "role_input", False) and req.kind not in ("read", "fetch"):
        return False, "read-only", "review roles can only inspect evidence"
    if any(_match(p, req) for p in config.get("approval", {}).get("deny", ())):
        return False, "rules", "configured deny"
    key = (req.kind, req.subject(), req.escalation)
    ro = read_only(job)
    if ro and req.kind == "other" and req.escalation:
        return False, "read-only", "unscoped additional permissions"
    if ro and req.kind == "execute" and (req.escalation or not getattr(job, "readonly_sandbox", False)):
        if unconfined_read(config, req.command):
            return True, "read-only command", "bounded inspection command"
        return False, "read-only", "this command requires an enforcing read-only sandbox"
    if ro and req.kind == "edit" and not (req.paths and all(_writable(p, job) for p in req.paths)):
        if req.paths and scratch.permits_all(config, job, [p for p in req.paths if not _writable(p, job)], allow_review=True):
            return True, "scratch", "classified writable scratch directory"
        echo(f"DENIED (read-only run): {req.kind}: {one(req.subject(), 160)}")
        return False, "read-only", "read-only run"
    correction = config.get("audit_overrides", {}).get(correction_key(job, req))
    if type(correction) is bool:
        return correction, "rules", "configured audit correction"
    if key in (getattr(job, "always", None) or set()):
        return True, "always", "approved before with --always"
    if ro and req.kind == "execute" and read_only_command(config, req.command):
        echo(f"allowed (read-only command): {one(req.command, 160)}")
        return True, "read-only command", "on the read-only command list"
    chain = chain_of(config, job)
    for i, approver in enumerate(chain):
        if approver == "auto":
            # The clear cases itself (rules); the rest passes on, or is allowed when nobody follows
            # and the platform's sandbox still holds: never a request to leave the sandbox, never
            # a command or tool in a read-only run without a real read-only sandbox.
            decision, why = by_rules(config, job, req)
            holds = not req.escalation and not (ro and req.kind not in ("read", "fetch")
                                                 and not getattr(job, "readonly_sandbox", False))
            # Leaving the sandbox only for the network (curl an RFC, dig a host): a command on the
            # read-only list writes nothing, so it is as safe outside the sandbox as in it.
            netread = req.escalation and req.kind == "execute" and unconfined_read(config, req.command)
            if not decision and i == len(chain) - 1 and netread:
                decision, why = "allow", "auto (writes nothing; outside the sandbox for the network)"
            elif not decision and i == len(chain) - 1 and holds:
                decision, why = "allow", "auto (within the sandbox)"
        elif approver == "allow":
            decision, why = "allow", approver
        elif approver == "deny":
            decision, why = "deny", "deny"
        elif approver == "rules":
            decision, why = by_rules(config, job, req)
        elif approver.startswith(("model:", "review:", "panel:")):
            decision, why = judged(config, job, req, approver)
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
