"""Messages sent to a conversation while it runs (`foreman send <name>` on a running task).

Each message is a file in data/inbox/<name>/ until the running foreman takes it: Codex gets it in
the current turn (turn/steer); agy and Claude Code get it as soon as the current turn ends, or at
once with --now (the turn is interrupted); plain runs continue the conversation with it after the
turn. Taking renames the file first, so two takers never deliver one message twice.
"""
import itertools
import json
import os
import time

from . import store

COUNT = itertools.count()                          # the clock alone can repeat (Windows ticks every 15 ms)


def _dir(name):
    return store.DATA_DIR / "inbox" / name


def put(name, text, now=False, source="Dispatcher"):
    d = _dir(name)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{time.time_ns():020d}-{next(COUNT):06d}-{os.getpid()}.json"
    store.write_atomic(path, json.dumps({"text": text, "source": source, "now": bool(now), "at": store.stamp(store.now())},
                                        ensure_ascii=False))
    return path


def waiting(name, now_only=False):
    """Messages not taken yet (oldest first), without taking them."""
    d = _dir(name)
    out = []
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            msg = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not now_only or msg.get("now"):
            out.append(msg)
    return out


def take(name):
    """Take every waiting message (oldest first); each is delivered once."""
    d = _dir(name)
    out = []
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        taken = f.with_suffix(".taken")
        try:
            os.replace(f, taken)
        except OSError:
            continue                              # another taker got it
        try:
            out.append(json.loads(taken.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        taken.unlink(missing_ok=True)
    return out


def joined(msgs):
    return "\n\n".join(m["text"] for m in msgs if m.get("text"))
