"""Read-only model conversations owned by a task and role, using Foreman's normal run/send path."""
import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import activity, readable, store

CLI = str(Path(__file__).resolve().parents[1] / "foreman.py")


def invoke(args, message, timeout, cancel=None, live=False, parent=None, offer_native=True):
    """Send large prompts via stdin and reap the whole child tree on interruption or timeout."""
    from .run import kill_tree
    import os
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    env = None
    if parent:
        if offer_native:
            from . import native
            result = native.offer(parent, args, message, timeout, cancel)
            if result is not None:
                return result
        env = dict(os.environ, FOREMAN_PARENT_RUN=activity.name(parent), FOREMAN_ROOT_RUN=activity.link(parent)["root"])
    proc = subprocess.Popen([sys.executable, CLI, *args], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=None if live else subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **group)
    end = time.monotonic() + timeout if timeout else None
    try:
        while not (cancel and cancel.is_set()):
            left = end - time.monotonic() if end else 1
            if left <= 0:
                return 1, "", "role timed out"
            try:
                out, err = proc.communicate(message, timeout=min(1, left))
                return proc.returncode, out.strip(), (err or "").strip()
            except subprocess.TimeoutExpired:
                message = None
        return 1, "", "role cancelled"
    finally:
        if proc.poll() is None:
            kill_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream:
                stream.close()


def fixed_context(job, sessions=None):
    fixed = getattr(job, "fixed_context", {})
    if getattr(job, "run_name", None):
        # A live send may have added a rule since this run started.
        if sessions is None:
            sessions = store.read_json(store.SESSIONS_FILE, {})
        rec = sessions.get(job.run_name, {})
        root = sessions.get(activity.link(job.run_name)["root"], {})
        combined = dict(fixed)
        for key in ("rules", "directions", "memory"):
            combined[key] = list(dict.fromkeys([*fixed.get(key, []), *rec.get("fixed_context", {}).get(key, []),
                                                *root.get("fixed_context", {}).get(key, [])]))
        # An envelope is a snapshot. Apply newer explicit owner changes along this branch,
        # including when a native-dispatch ticket was created before a correction arrived.
        changes = readable.confirmed_changes(sessions, job.run_name)
        combined["requirements"] = {**fixed.get("requirements", {}), **{k: v for k, (_, v) in changes.items()}}
        combined["requirement_versions"] = {**fixed.get("requirement_versions", {}), **{k: r for k, (r, _) in changes.items()}}
        return combined
    return fixed


def may_consult(job):
    """Whether this run may ask a model about its own requests. A reviewer may; the member it asks
    may not ask another in turn."""
    if not getattr(job, "role_input", False):
        return True
    parent = activity.link(job.run_name)["parent"]
    return not store.read_json(store.SESSIONS_FILE, {}).get(parent, {}).get("role_input")


def role_context(job, role):
    return dict(fixed_context(job), role=role)


class Conversations:
    """Reuse a provider conversation only for this task, role and member, up to its idle expiry."""

    def __init__(self):
        self.lock = threading.Lock()
        self.entries = {}
        self.pending = 0
        self.stop = threading.Event()

    def ask(self, config, job, role, words, request, history=(), timeout=180, cancel=None, reuse=True, seat=None, schema=None, kind=None):
        from .run import unique_name
        key = getattr(job, "role_scope", None), role, words, schema
        with self.lock:
            slot = self.entries.setdefault(key, {"lock": threading.Lock()}) if reuse else {"lock": threading.Lock()}
        with slot["lock"]:
            if self.stop.is_set():
                return None
            fixed = role_context(job, role)
            prior = slot.get("history", [])
            history = list(history)
            marker = readable.context_marker(config, fixed)
            update = readable.context_update(slot.get("context", {}), marker)
            fresh = (slot.get("name") and update is not None
                     and history[:len(prior)] == prior
                     and time.monotonic() - slot["at"] < float(config["sessions"]["idle_minutes"]) * 60)
            delta = readable.render(config, {}, history[len(prior):], request) if fresh else ""
            if fresh and slot["size"] + readable.size(delta) + readable.size(update) <= config["context"]["max_tokens"]:
                name = slot["name"]
                args = ["send", name, "--quiet", "--timeout", str(timeout)]
                message = delta
                used = slot["size"] + readable.size(delta) + readable.size(update)
            else:
                name = unique_name(role)
                args = ["run", "--role-input", "--name", name, "--mode", "read", "-C", job.cd, "--quiet", "--timeout", str(timeout)]
                if schema:
                    args += ["--schema", str(Path(CLI).parents[1] / "schemas" / (schema + ".json"))]
                if seat is None:
                    args += ["--use", words]
                else:
                    args += ["--agent", seat.provider.name, "--model", seat.model, "--effort", seat.effort]
                    if seat.version:
                        args += ["--model-version", seat.version]
                if "api" in words.lower().split():
                    args += ["--oneshot", "--user-asked"]
                if not reuse:
                    args.append("--single-turn")     # nothing continues it: keep no provider conversation
                message = json.dumps({"context": fixed, "request": request, "history": history, "concurrency_kind":kind}, ensure_ascii=False)
                used = readable.size(readable.render(config, fixed, history, request))
            activity.publish(job.run_name, "Member", f"{role}: {words} ({name})")
            rc, out, error = invoke(args, message, timeout + 15, cancel or self.stop, parent=job.run_name)
            if rc or not out:
                slot.pop("name", None)
                if rc in (2, 6, 7, 8, 9):
                    raise ValueError(f"{role} on {words} stopped (exit {rc}): {(error or out)[:400]}")
                return None
            completed = store.read_json(store.SESSIONS_FILE, {}).get(name, {})
            if completed.get("session") or completed.get("mode") == "oneshot":
                slot.update(name=name, history=history, context=marker,
                            size=used + readable.size(out), at=time.monotonic())
            else:
                slot.pop("name", None)
            return out


@contextmanager
def lifetime(job):
    job.roles = Conversations()
    try:
        yield job.roles
    finally:
        job.roles.stop.set()


def ask(config, job, role, words, request, history=None, timeout=180, cancel=None, reuse=True, seat=None, schema=None, kind=None):
    if history is None:
        history = readable.history(job, config["context"]["max_messages"])
    return job.roles.ask(config, job, role, words, request, history, timeout, cancel, reuse, seat, schema, kind)
