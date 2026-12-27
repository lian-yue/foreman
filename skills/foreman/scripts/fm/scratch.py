"""Classify scratch directories for read-only file edits, using local evidence and bounded reviews."""
import os
import tempfile
from pathlib import Path

from . import audit, status, store

TAG = b"Signature: 8a477f597d28d172789f06886806bc55"


def candidates(directory, job):
    """Consider directory ancestors, without crossing the project, home, or system temp root."""
    path = Path(job.cd, directory).resolve()
    project = Path(job.cd).resolve()
    root = next((d for d in (project, *project.parents) if (d / ".git").exists()), project)
    home = Path.home().resolve()
    protected = (home / ".ssh", home / ".config", home / ".aws", home / ".gnupg", home / ".codex", home / ".claude")
    if ".git" in path.parts or any(path.is_relative_to(d) for d in protected):
        return []
    result = []
    for directory in (path, *path.parents):
        if directory in (root, project, home, Path(tempfile.gettempdir()).resolve()) or directory == directory.parent:
            break
        if (directory / ".git").exists() or root.is_relative_to(directory) or home.is_relative_to(directory):
            break
        result.append(directory)
    return result


def matches(directory, patterns, cd):
    """Whether a folder is one of the places or lies in one, wherever it is."""
    from .approval import glob_match
    for pattern in places(patterns, cd):
        name = directory.as_posix()
        if glob_match(name, pattern) or (pattern.endswith("/**") and glob_match(name, pattern[:-3])):
            return True
    return False


def places(patterns, cd):
    """Configured places as absolute patterns, `**/x` as given; one with an unset variable names nothing."""
    out = []
    for raw in patterns:
        pattern = os.path.expandvars(os.path.expanduser(raw))
        if "$" in pattern:
            continue
        if not os.path.isabs(pattern) and not pattern.startswith("**/"):
            pattern = str(Path(cd) / pattern)
        out.append(pattern.replace(os.sep, "/"))
    return out


def caches(config):
    """Every configured scratch or cache place."""
    return [*config["scratch"]["places"], *config["sandbox"]["caches"]]


def in_cache(config, directory, cd):
    """Whether a folder is a configured cache as seen from the run's folder. A project that itself
    lives inside a cache folder (a copy under .cache/) is still a project: only what lies below the
    folder both share counts."""
    cd = Path(cd).resolve()
    shared = Path(os.path.commonpath([cd, directory]))
    below = Path("/", directory.relative_to(shared))
    for pattern in places(caches(config), cd):
        if pattern.startswith("**/"):
            if matches(below, [pattern], cd):
                return True
        elif matches(directory, [pattern], cd) and not (shared == cd and matches(cd, [pattern], cd)):
            return True
    return False


def summary(directory):
    """Read bounded directory metadata and documentation. Never follow links or read arbitrary files."""
    rows = []
    def visit(path, depth):
        from itertools import islice
        with os.scandir(path) as it:
            entries = list(islice(it, 50))
        for item in sorted(entries, key=lambda e: e.name):
            if item.is_symlink() or item.name.startswith(".") and item.name not in (".gitignore",):
                continue
            child = Path(item.path)
            if item.is_dir(follow_symlinks=False):
                rows.append(("entry", str(child.relative_to(directory)) + "/", ""))
                if depth and len(rows) < 50:
                    visit(child, depth - 1)
            elif item.is_file(follow_symlinks=False):
                rows.append(("entry", f"{child.relative_to(directory)} ({item.stat(follow_symlinks=False).st_size} bytes)", ""))
                if path == directory and (item.name.startswith("README") or item.name in ("AGENTS.md", "CLAUDE.md", ".gitignore")):
                    with child.open("rb") as f:
                        rows.append(("document", audit.public(f.read(2048).decode("utf-8", "replace")), item.name))
            if len(rows) >= 100:
                break
    visit(directory, 1)
    parts, entries, documents = [], [], []
    room = 6000
    for kind, value, name in rows:
        if room <= 0:
            break
        part = value[:room]
        parts.append(part)
        if kind == "document":
            documents.append({"name": audit.public(name), "characters_shown": len(part)})
        else:
            entries.append(audit.public(part))
        room -= len(part) + 1
    material = "\n".join(parts)
    return material, {"entries": entries, "documents": documents, "characters": len(material),
                      "digest": audit.fingerprint(material)}


def policy_key(config, job):
    from . import roles
    fixed = roles.fixed_context(job)
    return audit.fingerprint([job.cd, config["scratch"], config["reviews"]["scratch"], config["context"],
                              fixed.get("rules", []), fixed.get("requirements", {}), fixed.get("directions", [])])


def evidence_stamp(directory, documents):
    """Watch the directory identity and its purpose markers, ignoring routine cache-file churn."""
    try:
        root = directory.stat()
        marks = {}
        for name in sorted(set(documents) | {"AGENTS.md", "CLAUDE.md", "README.md", "README", ".gitignore", "CACHEDIR.TAG", ".git"}):
            if Path(name).name != name:
                return None
            try:
                entry = (directory / name).lstat()
            except FileNotFoundError:
                continue
            marks[name] = [entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns]
        return [root.st_dev, root.st_ino, marks]
    except OSError:
        return None


def known(config, job, dirs):
    settings = config["scratch"]
    if not dirs or any(matches(d, settings["not"], job.cd) for d in dirs):
        return False
    for d in dirs:
        override = config.get("audit_overrides", {}).get(audit.fingerprint(["scratch", str(d)]))
        if type(override) is bool:
            return override
    for d in dirs:
        if in_cache(config, d, job.cd):
            return True
        tag = d / "CACHEDIR.TAG"
        if tag.is_file() and not tag.is_symlink():
            with tag.open("rb") as f:
                if f.read(len(TAG)) == TAG:
                    return True
    policy = policy_key(config, job)
    for d in dirs:
        cached = status.get("scratch|" + audit.fingerprint([policy, str(d)]))
        if isinstance(cached, dict):
            stamp = evidence_stamp(d, cached["documents"])
            if stamp is not None and stamp == cached["stamp"]:
                return cached["decision"]
    return None


def classify(config, job, directories):
    """Batch unresolved directories under the project or home; use actual bounded directory evidence."""
    from . import panel, parallel, readable, roles
    from .providers import all_providers
    settings = config["scratch"]
    budget = min(config["context"]["max_tokens"], config["reviews"]["scratch"].get("max_tokens", config["context"]["max_tokens"]))
    room = budget - readable.size(readable.render(config, roles.fixed_context(job), [], "")) - 512
    providers = all_providers(config)
    ids, questions, batches = {}, {}, []
    def decide_batch(group):
        ids, questions = group
        policy = policy_key(config, job)
        batch = panel.review_batch(config, providers, job, "scratch", questions)
        for key, result in batch.items():
            directory, evidence_summary, docs, stamp = ids[key]
            expires = None
            if result["decision"] is not None and stamp is not None and stamp == evidence_stamp(directory, docs):
                cache = dict(config, cache_ttl_minutes=settings.get("cache_minutes", config["cache_ttl_minutes"]))
                status.put("scratch|" + audit.fingerprint([policy, str(directory)]),
                           {"decision": result["decision"], "documents": docs, "stamp": stamp}, cache)
                expires = store.stamp(status.expiry(cache))
            audit.record(job, "scratch", str(directory), result, source="directory structure and documentation",
                         key=audit.fingerprint(["scratch", str(directory)]), expires=expires, evidence=evidence_summary)

    for d in dict.fromkeys(directories):
        if not d.is_dir() or not (d.is_relative_to(Path(job.cd).resolve()) or d.is_relative_to(Path.home().resolve())):
            continue
        try:
            material, evidence_summary = summary(d)
        except OSError:
            continue
        evidence = f"Is {d} exclusively disposable cache or temporary storage? Directory evidence:\n" + material
        if questions and (len(questions) >= settings["max_batch"] or
                          sum(readable.size(v) for v in questions.values()) + readable.size(evidence) > room):
            batches.append((ids, questions))
            ids, questions = {}, {}
        if readable.size(evidence) <= room:
            key = str(len(ids) + 1)
            docs = [doc["name"] for doc in evidence_summary["documents"]]
            ids[key], questions[key] = (d, evidence_summary, docs, evidence_stamp(d, docs)), evidence
    if questions:
        batches.append((ids, questions))
    parallel.batch(batches, decide_batch, parallel.limits(config, job.run_name)["scratch"])


def permits_all(config, job, paths, allow_review=False):
    from . import roles
    if not paths or not config.get("scratch"):
        return False
    groups = [candidates(Path(job.cd, path).resolve(), job) for path in paths]
    decisions = [known(config, job, ds) for ds in groups]
    if False in decisions:
        return False
    if None in decisions and allow_review and config["scratch"]["review"] and roles.may_consult(job):
        classify(config, job, (d for ds, decision in zip(groups, decisions) if decision is None for d in ds))
        decisions = [known(config, job, ds) for ds in groups]
    return all(v is True for v in decisions)


def shell_roots(config, job):
    """Concrete directories eligible for a read-only command's native sandbox at session start."""
    roots = []
    for raw in caches(config):
        path = os.path.expanduser(os.path.expandvars(raw)).removesuffix("/**")
        if path.startswith("**/"):
            path = path[3:]
        if "$" in path or any(c in path for c in "*?["):
            continue
        d = Path(job.cd, path).resolve()
        if not d.is_dir():
            continue
        # Only mount an exact, recognised directory below the protected boundaries.
        dirs = candidates(d, job)
        if not dirs or dirs[0] != d or known(config, job, dirs) is not True:
            continue
        if d not in roots:
            roots.append(d)
    return roots


def codex_profile(config, job, roots):
    """Thread-local overlay on the native read-only profile. Never add the working tree itself."""
    filesystem = {str(d): "write" for d in roots}
    for root in roots:
        for pattern in config["scratch"]["not"]:
            expanded = os.path.expanduser(os.path.expandvars(pattern))
            if expanded.startswith("**/"):
                # The native profile supports glob exclusions only as deny. Limit them to the
                # scratch root; the rest of the project keeps the inherited read access.
                filesystem[str(root / expanded)] = "deny"
            else:
                excluded = Path(job.cd, expanded).absolute()
                if excluded.is_relative_to(root):
                    filesystem[str(excluded)] = "deny" if "*" in str(excluded) else "read"
    return {"extends": ":read-only", "filesystem": filesystem, "network": {"enabled": True}}


def permits(config, job, path):
    return permits_all(config, job, [path])
