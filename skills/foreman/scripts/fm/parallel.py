"""Per-agent concurrency limits and bounded batches shared by the CLI and desktop entry points."""
import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar

from . import store

deadline = ContextVar("foreman_batch_deadline", default=None)


def timeout(seconds):
    end = deadline.get()
    if end is None:
        return seconds
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("account batch deadline reached")
    return min(seconds, left)


def host():
    for key in ("FOREMAN_AGENT_SCOPE", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                "CURSOR_CONVERSATION_ID", "GROK_SESSION_ID"):
        if os.environ.get(key):
            return key + "/" + os.environ[key]
    return None


def scopes(name=None):
    records = store.read_json(store.SESSIONS_FILE, {}) if name else {}
    record = records.get(name, {})
    root = os.environ.get("FOREMAN_ROOT_RUN") or record.get("root")
    owner = records.get(root, {}).get("host_scope") or record.get("host_scope") or host()
    result = [owner] if owner else []
    if root and root != name:
        result.append("task/" + root)
    if name:
        result.append("task/" + name)
    return result


def overrides(config, values):
    result = {}
    for value in values or ():
        kind, sep, number = value.partition("=")
        if not sep or kind not in config["concurrency"] or not number.isdecimal() or int(number) < 1:
            raise ValueError("expected TYPE=positive_integer; types: " + ", ".join(config["concurrency"]))
        result[kind] = int(number)
    return result


def set_limits(config, values, name=None):
    updates = overrides(config, values)
    if not updates:
        return
    scope = "task/" + name if name else host()
    if not scope:
        raise ValueError("name a task with --agent or use FOREMAN_AGENT_SCOPE for this CLI conversation")
    store.update_json(store.DATA_DIR / "agent-concurrency.json", lambda obj: obj.setdefault(scope, {}).update(updates))


def limits(config, name=None):
    result = dict(config["concurrency"])
    saved = store.read_json(store.DATA_DIR / "agent-concurrency.json", {})
    for scope in scopes(name):
        result.update(saved.get(scope, {}))
    if any(type(n) is not int or n < 1 for n in result.values()):
        raise ValueError("concurrency limits must be positive integers")
    return result


def batch(items, fn, workers, *, seconds=None):
    items = list(items)
    if not items:
        return []
    end = None if seconds is None else time.monotonic() + seconds
    def invoke(item):
        token = deadline.set(end)
        try:
            return fn(item)
        finally:
            deadline.reset(token)
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(invoke, items))


@contextmanager
def slot(config, name, kind, wait_seconds):
    """Coordinate independent Foreman processes belonging to the same dispatching agent."""
    ids = scopes(name)
    owner = next((i for i in ids if not i.startswith("task/")), None) or os.environ.get("FOREMAN_ROOT_RUN") or "cli"
    directory = store.DATA_DIR / "slots" / hashlib.sha256(owner.encode()).hexdigest() / kind
    directory.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + wait_seconds if wait_seconds else None
    while True:
        for i in range(limits(config, name)[kind]):
            handle = (directory / str(i)).open("a+")
            if store.lock_file(handle, blocking=False):
                try:
                    yield
                finally:
                    handle.close()
                return
            handle.close()
        if end is not None and time.monotonic() >= end:
            raise ValueError(f"timed out waiting for a {kind} slot")
        time.sleep(0.1)


def role_kind(role, default="review"):
    key = role.removesuffix("-chair")
    return key if key in ("plan", "approval", "consult", "scratch", "supervise") else default
