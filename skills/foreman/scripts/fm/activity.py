"""The public conversation of a task and its children, readable live or after completion."""
import json
import os
import sys
import threading
from contextlib import contextmanager
from collections import deque
from functools import lru_cache

from . import store


def name(value):
    if not isinstance(value, str) or not value or value in (".", "..") or any(c in "/\\:\0\r\n" for c in value):
        raise ValueError("a conversation name must be a single file name")
    return value


@lru_cache(maxsize=256)
def link(job_name):
    parent = os.environ.get("FOREMAN_PARENT_RUN")
    root = os.environ.get("FOREMAN_ROOT_RUN") if parent else None
    if not parent:
        rec = store.read_json(store.SESSIONS_FILE, {}).get(job_name, {})
        parent, root = rec.get("parent"), rec.get("root")
    return {"parent": name(parent) if parent else "", "root": name(root or job_name)}


def path(root):
    return store.RUNS_DIR / name(root) / "activity.jsonl"


@lru_cache(maxsize=256)
def prepare(file):
    store.private_dir(store.DATA_DIR)
    file.parent.mkdir(parents=True, exist_ok=True)


def publish(member, kind, text, **detail):
    if not text:
        return
    name(member)
    tree = link(member)
    row = dict(tree, member=member, kind=kind, text=text, at=store.stamp(store.now()), **detail)
    file = path(tree["root"])
    prepare(file)
    with file.open("ab") as f:
        store.lock_file(f)
        f.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))


def read(file, offset=0):
    """The offset is advanced only past complete UTF-8 JSON lines, including under concurrent writes."""
    if not file.exists():
        return
    with file.open("rb") as f:
        f.seek(offset)
        while True:
            raw = f.readline()
            if not raw.endswith(b"\n"):
                return
            yield f.tell(), json.loads(raw)


def display(row, file, raw=False):
    if raw:
        print(json.dumps(row, ensure_ascii=False), file=file, flush=True)
    else:
        print(f"[{row['member']} · {row['kind']}] {row['text']}", file=file, flush=True)


def stream(member, root, *, after=0, recent=None, follow=False, raw=False, file=None, stop=None):
    from .run import is_running, load_sessions
    file = file or sys.stdout
    log = path(root)
    speaker = None
    def emit(cursor, row):
        nonlocal speaker
        if member != root and row["member"] != member:
            return
        if raw:
            display(dict(row, cursor=cursor), file, True)
            return
        if row["kind"] == "speech":
            if speaker != row["member"]:
                if speaker:
                    file.write("\n")
                file.write("[" + row["member"] + " · Agent] ")
            speaker = row["member"]
            file.write(row["text"])
            file.flush()
            return
        if speaker:
            file.write("\n")
            speaker = None
        display(row, file)
    offset = after
    if recent is not None:
        tail = deque(maxlen=recent)
        for offset, row in read(log, offset):
            if member == root or row["member"] == member:
                tail.append((offset, row))
        for item in tail:
            emit(*item)
    while True:
        # Check completion first, then drain, so the final event is always delivered.
        if stop:
            ended = stop.is_set()
        else:
            rec = load_sessions().get(member, {}) if follow else {}
            ended = not (is_running(rec) or store.pid_alive(rec.get("activity_pid")))
        for offset, row in read(log, offset):
            emit(offset, row)
        if ended:
            if speaker:
                print(file=file, flush=True)
            return
        if stop:
            stop.wait(0.15)
        else:
            import time
            time.sleep(0.15)


@contextmanager
def live(member, enabled):
    from .run import note_session
    tree = link(member)
    note_session(member, **tree, activity_pid=os.getpid())
    if not enabled or tree["parent"]:
        try:
            yield
        finally:
            note_session(member, activity_pid=0)
        return
    stop = threading.Event()
    thread = threading.Thread(target=stream, args=(member, member), kwargs={"stop":stop, "file":sys.stderr,
                              "after":path(member).stat().st_size if path(member).exists() else 0},
                              name="foreman-public-dialogue", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        note_session(member, activity_pid=0)
