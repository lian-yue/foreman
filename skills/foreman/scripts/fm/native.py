"""Launch a Foreman child inside a host-native subagent when a host has explicitly offered one."""
import json
import os
import sys
import threading
import time
import uuid

from . import activity, store


def ticket_path(identifier):
    if len(identifier) != 32 or not all(c in "0123456789abcdef" for c in identifier):
        raise ValueError("invalid dispatch id")
    return store.DATA_DIR / "dispatch" / (identifier + ".json")


def offer(parent, args, message, timeout, cancel):
    """None means the local caller still owns execution. A claimed write is never retried locally."""
    root = activity.link(parent)["root"]
    rec = store.read_json(store.SESSIONS_FILE, {}).get(root, {})
    wait = rec.get("native_claim_seconds", 0)
    if not wait:
        return None
    identifier = uuid.uuid4().hex
    path = ticket_path(identifier)
    child = args[args.index("--name") + 1] if "--name" in args else args[1]
    if args[0] not in ("run", "send"):
        raise ValueError("unsupported native dispatch command")
    item = {"parent":parent, "root":root, "member":activity.name(child), "owner":os.getpid(),
            "state":"pending", "args":args, "input":message, "timeout":timeout}
    with store.locked():
        store.write_atomic(path, json.dumps(item, ensure_ascii=False), 0o600)
    try:
        activity.publish(parent, "dispatch", f"Run foreman work {identifier} in the native subagent for {child}.",
                         ticket=identifier, child=child)
        start = time.monotonic()
        while not (cancel and cancel.is_set()):
            current = store.read_json(path, {})
            if current.get("state") == "done":
                return tuple(current["result"])
            if current.get("state") == "running" and not store.pid_alive(current.get("worker")):
                return 1, "", f"native subagent for {child} exited before reporting its result"
            if current.get("state") == "pending" and time.monotonic() - start >= wait:
                with store.locked():
                    local = store.read_json(path, {}).get("state") == "pending"
                    if local:
                        path.unlink()
                if local:
                    from .run import note_session
                    note_session(root, native_claim_seconds=0)
                    activity.publish(parent, "Dispatch", "Native launcher did not claim the task; continuing locally.")
                    return None
            if timeout and time.monotonic() - start >= timeout + wait:
                return 1, "", f"native subagent for {child} timed out"
            time.sleep(0.1)
        return 1, "", "dispatch cancelled"
    finally:
        with store.locked():
            path.unlink(missing_ok=True)


def work(identifier):
    from .roles import invoke
    path = ticket_path(identifier)
    with store.locked():
        item = store.read_json(path, {})
        if item.get("state") != "pending" or not store.pid_alive(item.get("owner")):
            raise ValueError("dispatch is no longer available")
        item.update(state="running", worker=os.getpid())
        store.write_atomic(path, json.dumps(item, ensure_ascii=False), 0o600)
    stop = threading.Event()
    def cancelled():
        while not stop.wait(0.2):
            if not path.exists() or not store.pid_alive(item["owner"]):
                stop.set()
    watchdog = threading.Thread(target=cancelled, daemon=True)
    # The subagent receives its own live public conversation while the parent sees the complete tree.
    log = activity.path(item["root"])
    reader = threading.Thread(target=activity.stream, args=(item["member"], item["root"]),
                              kwargs={"after": log.stat().st_size if log.exists() else 0, "stop":stop, "file":sys.stderr},
                              daemon=True)
    watchdog.start()
    reader.start()
    try:
        result = invoke(item["args"], item["input"], item["timeout"], stop,
                        parent=item["parent"], live=True, offer_native=False)
    finally:
        stop.set()
        watchdog.join()
        reader.join()
    with store.locked():
        if path.exists():
            store.write_atomic(path, json.dumps({"state":"done", "result":result}, ensure_ascii=False), 0o600)
    print(result[1] or result[2])
    return result[0]
