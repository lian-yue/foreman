"""A private, append-only record of decisions; corrections apply to the same object and scope."""
import hashlib
import json
import re
import uuid

from . import store


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def public(text):
    text = re.sub(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[redacted]@", str(text))
    text = re.sub(r"(?i)(authorization:\s*\S+\s+|(?:token|password|secret|api[_-]?key)[\s=:]+)\S+", r"\1[redacted]", str(text))
    return re.sub(r"\b(?:sk-|gh[pousr]_|xox[bpa]-)[\w-]+", "[redacted]", text)


def record(job, kind, subject, result, *, source, key=None, expires=None, evidence=None, outcome=None, basis=None):
    item = {"id": uuid.uuid4().hex, "at": store.stamp(store.now()), "task": getattr(job, "run_name", None),
            "kind": kind, "subject": public(subject)[:500], "source": source, "key": key,
            "expires": expires, "decision": result["decision"],
            "votes": [{k: public(v)[:500] if isinstance(v, str) else v for k, v in vote.items()}
                      for vote in result.get("votes", [])], "unavailable": result.get("unavailable", [])}
    scores = [v["score"] for v in result.get("votes", []) if "score" in v]
    if scores:
        item["mean_score"] = sum(scores) / len(scores)
    if evidence is not None:
        item["evidence"] = evidence
    if outcome is not None:
        item["outcome"] = outcome
    if basis:
        item["basis"] = public(basis)[:2000]
    with store.locked():
        with (store.DATA_DIR / "audit.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    return item


def records():
    path = store.DATA_DIR / "audit.jsonl"
    if path.is_file():
        with path.open(encoding="utf-8") as f:
            for line in f:
                if line.endswith("\n"):
                    yield json.loads(line)


def correct(identifier, decision, scope):
    entry = next((e for e in records() if e["id"] == identifier), None)
    if not entry or not entry["key"]:
        raise ValueError("no correctable audit entry with that id")
    def apply(config):
        config.setdefault("audit_overrides", {})[entry["key"]] = decision
    store.update_config(apply, scope)
