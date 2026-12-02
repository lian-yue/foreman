"""Requests that the dispatching host can answer while a discussion is running."""
import os
import sys
import time
import uuid

from . import store


def requests():
    return {k: row for k, row in store.read_json(store.DATA_DIR / "questions.json", {}).items()
            if store.pid_alive(row.get("pid"))}


def reply(identifier, text):
    if not text.strip():
        raise ValueError("empty host answer")
    def fill(items):
        if identifier not in items or items[identifier].get("answer") is not None:
            raise ValueError("host request is no longer pending")
        items[identifier]["answer"] = text
    store.update_json(store.DATA_DIR / "questions.json", fill)


def ask(job, instruction, history, timeout):
    key = uuid.uuid4().hex
    file = store.DATA_DIR / "questions.json"
    data = {"pid": os.getpid(), "task": job.run_name, "request": instruction, "history": history, "answer": None}
    store.update_json(file, lambda items: items.update({key: data}))
    print(f"Host input for {job.run_name}: foreman questions {key}, then foreman reply {key} <answer>",
          file=sys.stderr, flush=True)
    try:
        stop = time.monotonic() + timeout
        while time.monotonic() < stop:
            value = requests().get(key, {}).get("answer")
            if value is not None:
                return value
            if getattr(job, "roles", None) and job.roles.stop.wait(0.5):
                return None
        return None
    finally:
        store.update_json(file, lambda items: items.pop(key, None))
