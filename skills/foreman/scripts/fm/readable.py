"""Context shared by workers, reviewers and discussions. Only typed speech events enter history."""
import hashlib
import json
import re
from pathlib import Path

from . import activity, reply_json, store


def arguments(parser):
    parser.add_argument("--concurrency", action="append", metavar="TYPE=N", help="set a limit for this named task and its continuations")
    parser.add_argument("--requirement", action="append", metavar="TOPIC=TEXT",
                        help="confirmed conversation requirement; use the same topic to revise it, TOPIC= to withdraw")
    parser.add_argument("--rules", action="append", help="an applicable rule/standard or a file containing it")
    parser.add_argument("--memory", action="append", help="relevant memory as text or a file")


def inputs(values):
    parts = []
    for value in values or ():
        try:
            path = Path(value).expanduser()
            file = "\n" not in value and path.is_file()
        except (ValueError, OSError):
            file = False
        parts.append(path.read_text(encoding="utf-8") if file else value)
    return parts


def project_rules(cd, settings, task):
    here = Path(cd).resolve()
    root = next((d for d in (here, *here.parents) if (d / ".git").exists()), here)
    directories = [*reversed(here.relative_to(root).parents), here.relative_to(root)]
    seen = set()
    blocks = []

    def include(path):
        path = path.resolve()
        if path in seen or not path.is_relative_to(root) or not path.is_file():
            return ""
        seen.add(path)
        content = path.read_text(encoding="utf-8")
        blocks.append(f"### {path.relative_to(root)}\n{content}")
        return content

    for directory in dict.fromkeys(directories):
        base = root / directory
        for name in settings["rule_files"]:
            content = include(base / name)
            for ref in re.findall(r"\b(AGENTS\.[\w.-]+\.md|TESTING\.md)\b", content):
                # Conditional rules apply to the files/activities named in this task.
                suffix = ref.split(".")[1]
                if ref in task or re.search(r"\." + re.escape(suffix) + r"\b", task):
                    include(base / ref)
    return blocks


def confirmations(values):
    changes = {}
    for value in values or ():
        topic, separator, text = value.partition("=")
        topic = topic.strip()
        if not separator or not topic or "\n" in topic:
            raise ValueError("--requirement expects TOPIC=TEXT (or TOPIC= to withdraw)")
        changes[topic] = text.strip()
    return changes


def requirement_text(items, *, update=False):
    lines = []
    for topic, value in sorted(items.items()):
        if value:
            lines.append(f"- {topic}: {value}")
        else:
            lines.append(f"- {topic}: withdrawn by the owner")
    if not lines:
        return ""
    heading = ("Owner's updates to confirmed requirements (supersede earlier values for these topics)"
               if update else "Current requirements confirmed with the owner (supersede earlier proposals on these topics)")
    return "## " + heading + "\n" + "\n".join(lines)


def ancestry(sessions, name):
    """Names in the registry from the addressed task back to its root."""
    visited = set()
    while name and name not in visited:
        visited.add(name)
        yield name
        name = sessions.get(name, {}).get("parent")


def confirmed_changes(sessions, name):
    """Latest owner change per topic on the addressed branch."""
    changes = {}
    for node in ancestry(sessions, name):
        for topic, (revision, text) in sessions.get(node, {}).get("confirmed_changes", {}).items():
            if topic not in changes or revision > changes[topic][0]:
                changes[topic] = (revision, text)
    return changes


def requirement_delta(before, after):
    return {key: after.get(key, "") for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


def confirm(sessions, name, requested):
    """Record explicit changes in the caller's locked session registry."""
    if not requested:
        return {}
    record = sessions[name]
    baseline = record.get("fixed_context", {}).get("requirements", {})
    inherited = confirmed_changes(sessions, name)
    changes = {k: v for k, v in requested.items() if v != inherited.get(k, (0, baseline.get(k, "")))[1]}
    if changes:
        root = sessions.get(record.get("root"), record)
        revision = root.get("requirement_revision", 0) + 1
        root["requirement_revision"] = revision
        record.setdefault("confirmed_changes", {}).update((k, [revision, v]) for k, v in changes.items())
    return changes


def context_marker(config, fixed):
    """Small identity of the anchored prefix already delivered to a provider conversation."""
    fields = [fixed.get("role"), fixed.get("objective", ""), config["context"]["decision_rules"]]
    fields.extend(fixed.get(key, []) for key in ("rules", "memory"))
    anchor = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()
    return {"anchor": anchor, "directions": fixed.get("directions", []), "requirements": fixed.get("requirements", {}),
            "versions": fixed.get("requirement_versions", {})}


def context_update(previous, current):
    """Increment for an existing provider thread; None requires a full handoff."""
    if previous.get("anchor") != current["anchor"]:
        return None
    old = previous["directions"]
    if current["directions"][:len(old)] != old:
        return None
    items = current["directions"][len(old):]
    changes = requirement_delta(previous["requirements"], current["requirements"])
    # A live member may have seen an intermediate B even if the owner has since restored A.
    for topic, revision in current["versions"].items():
        if revision != previous.get("versions", {}).get(topic):
            changes[topic] = current["requirements"][topic]
    change = requirement_text(changes, update=True)
    directions = "## Later directions from the owner\n" + "\n\n".join(items) if items else ""
    return "\n\n".join(s for s in (directions, change) if s)


def blocks(config, cd, rules, memory, task, requirements=()):
    return {"objective": task, "rules": project_rules(cd, config["context"], task) + inputs(rules),
            "memory": inputs(memory), "requirements": confirmations(requirements)}


def size(text):
    """Conservative input budget for visible text when a provider exposes no tokenizer."""
    return len(text.encode("utf-8"))


def render(config, fixed, history, request, model=None, window=None):
    settings = config["context"]
    limit = int(settings["max_tokens"])
    windows = settings.get("windows", {})
    if model in windows:
        limit = min(limit, int(windows[model]))
    if window is not None:
        limit = min(limit, window)
    count = int(settings["max_messages"])
    trim = float(settings["trim_to"])
    if min(limit, count) <= 0 or not 0 < trim <= 1:
        raise ValueError("context requires positive limits and 0 < trim_to <= 1")
    sections = []
    if fixed.get("role"):
        sections.append(f"## Foreman role: {fixed['role']}\nPerform the role assignment at the end of this message. "
                        "The owner's objective and deliverable format below describe the worker's task. "
                        "Preserve them in your assessment; your own response must follow the role's requested format.")
    if fixed.get("objective"):
        sections.append("## Owner's original request\n" + fixed["objective"])
        sections.append("\n".join(settings["decision_rules"]))
    for key, heading in (("rules", "Applicable rules and decisions"), ("memory", "Relevant memory"), ("directions", "Later directions from the owner")):
        if fixed.get(key):
            sections.append("## " + heading + "\n" + "\n\n".join(fixed[key]))
    prefix = "\n\n".join(sections)
    if request == fixed.get("objective"):
        request = ""
    confirmed = requirement_text(fixed.get("requirements", {}))
    remaining = limit - size("\n\n".join(s for s in (prefix, confirmed, request) if s))
    if remaining < 0:
        raise ValueError("pinned requirements, rules, memory and current request exceed the context token budget")
    recent = history[-count:]
    costs = [size(s + "\n\n") for s in recent]
    budget = int(remaining * trim) if sum(costs) > remaining else remaining
    start = len(recent)
    while start and costs[start - 1] <= budget:
        start -= 1
        budget -= costs[start]
    # Confirmations remain pinned but follow the stable prefix and history, which a provider may cache.
    return "\n\n".join(s for s in [prefix, *recent[start:], confirmed, request] if s)


def evidence(history, query, shown, room):
    """Select one additional passage, favouring the requested terms, breaking ties by recency."""
    terms = {word.casefold() for word in re.findall(r"\w{2,}", query)}
    choices = []
    for n, item in enumerate(history):
        for offset in range(0, len(item), 512):
            fragment = item[offset:offset + 512]
            if (n, offset) not in shown:
                choices.append((sum(t in fragment.casefold() for t in terms), n, offset, fragment))
    if not choices or room <= 0:
        return None
    _, n, offset, item = max(choices)
    shown.add((n, offset))
    if size(item) <= room:
        return item
    lo, hi = 0, len(item)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if size(item[-mid:]) <= room:
            lo = mid
        else:
            hi = mid - 1
    return item[-lo:] if lo else None


def gather(config, fixed, request, history, settings, ask, model=None):
    """Ask with pinned context first and add one relevant passage only when explicitly requested."""
    maximum = min(config["context"]["max_tokens"], int(settings.get("max_tokens", config["context"]["max_tokens"])),
                  config["context"].get("windows", {}).get(model, config["context"]["max_tokens"]))
    try:
        prefix = render(config, fixed, [], request, model)
    except ValueError as exc:
        return None, str(exc)
    if size(prefix) > maximum:
        return None, "pinned context and request exceed the input budget"
    rounds = int(settings["max_context_rounds"])
    if rounds < 1:
        raise ValueError("max_context_rounds must allow an initial answer")
    shown, excerpts = set(), []
    for _ in range(rounds):
        text = ask(list(excerpts))
        if not text:
            return None, None
        try:
            need = reply_json.select(text, lambda obj: obj["need"].strip()
                                     if isinstance(obj.get("need"), str) and obj["need"].strip() else None)
        except reply_json.AmbiguousReply as exc:
            return None, str(exc)
        if not isinstance(need, str) or not need.strip():
            return text, None
        room = maximum - size("\n\n".join([prefix, *excerpts])) - 2
        passage = evidence(history, need, shown, room)
        if not passage:
            break
        excerpts.append(passage)
    return None, "insufficient evidence within the configured limits"


def record(directory, speaker, text, *, relay=True):
    if text and text.strip():
        if relay:
            activity.publish(directory.parent.name, speaker, text)
        with (directory / "messages.jsonl").open("a", encoding="utf-8") as f:
            store.lock_file(f)
            f.write(json.dumps([speaker, text], ensure_ascii=False) + "\n")


def history(job, limit):
    """Completed and live turns, in order. Raw tool output never enters this stream."""
    name = getattr(job, "run_name", None)
    if not name:
        return []
    from collections import deque
    rows = deque(maxlen=limit)
    for path in sorted((store.RUNS_DIR / name).glob("*/messages.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                if not line.endswith("\n"):
                    continue
                speaker, text = json.loads(line)
                rows.append(f"{speaker}:\n{text}")
    return list(rows)
