"""Supervise a live named run using only new agent speech. Corrections use its normal inbox."""
import json
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import audit, inbox, panel, store


def follow(config, providers, job, stop, attached=False):
    from .run import is_running, load_sessions
    # One observer per conversation, including separately attached supervisors.
    store.private_dir(store.DATA_DIR)
    folder = store.DATA_DIR / "supervisors"
    folder.mkdir(exist_ok=True)
    with (folder / (audit.fingerprint(job.run_name) + ".lock")).open("a+") as lock:
        if not store.lock_file(lock, blocking=False):
            if attached:
                raise ValueError("this conversation already has a supervisor")
            return
        settings = config["supervise"]
        last, path, offset, pending = time.monotonic(), None, 0, []
        while not stop.wait(0.5):
            rec = load_sessions().get(job.run_name, {})
            if not is_running(rec):
                if attached:
                    return
                continue
            if not rec.get("run_dir"):
                continue
            current = Path(rec["run_dir"]) / "messages.jsonl"
            if path != current:
                path, offset, pending = current, 0, []
            if not path.is_file():
                continue
            with path.open(encoding="utf-8") as f:
                f.seek(offset)
                while True:
                    line = f.readline()
                    if not line.endswith("\n"):
                        break
                    speaker, message = json.loads(line)
                    if speaker == "Agent":
                        pending.append(message)
                    offset = f.tell()
            pending = pending[-config["context"]["max_messages"]:]
            if not pending or time.monotonic() - last < settings["min_interval_seconds"]:
                continue
            if job.roles.pending:
                continue
            question = ("Is the agent's current work on task and consistent with the applicable rules? "
                        "Give a concrete corrective instruction if not.\nTask: " + rec.get("objective", "") +
                        "\nLatest progress:\n" + pending[-1])
            history = ["Earlier progress: " + t for t in pending[:-1]]
            verdict = panel.review(config, providers, job, "supervise", question, settings, history, stop)
            last, pending = time.monotonic(), []
            if stop.is_set() or not is_running(load_sessions().get(job.run_name, {})):
                return
            audit.record(job, "supervise", rec.get("objective", ""), verdict, source="review")
            if verdict["decision"] is False:
                votes = [v for v in verdict["votes"] if "score" in v]
                score = sum(v["score"] for v in votes) / len(votes)
                action = settings["on_severe"] if score <= settings["severe"] else settings["on_drift"]
                correction = "\n".join(v["reason"] for v in votes if v["score"] < 0)
                if action == "host":
                    correction = "Pause and ask the dispatcher to decide:\n" + correction
                inbox.put(job.run_name, correction, now=action in ("host", "now"), source="Supervisor")
                print("Supervisor: " + correction, file=sys.stderr, flush=True)


@contextmanager
def monitor(config, providers, job):
    if getattr(job, "role_input", False) or not getattr(job, "supervise", config["supervise"]["enabled"]):
        yield
        return
    stop = threading.Event()
    def work():
        try:
            follow(config, providers, job, stop)
        except (ValueError, OSError, KeyError) as exc:
            print(f"foreman: supervision stopped: {exc}", file=sys.stderr, flush=True)
    thread = threading.Thread(target=work, name="foreman-supervisor", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
