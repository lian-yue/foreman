"""Which files a run changed: git status (with content hashes) before and after."""
import hashlib
from pathlib import Path

from .providers import run_quiet


def git_snapshot(cwd):
    code, top, _ = run_quiet(["git", "-C", cwd, "rev-parse", "--show-toplevel"])
    if code:
        return None
    root = Path(top.strip())
    code, out, _ = run_quiet(["git", "-C", str(root), "status", "--porcelain", "-uall"])
    if code:
        return None
    snap = {}
    for line in out.splitlines():
        if len(line) <= 3:
            continue
        path = line[3:].split(" -> ")[-1]
        f = root / path
        try:
            digest = hashlib.sha1(f.read_bytes()).hexdigest() if f.is_file() else None
        except OSError:
            digest = None
        snap[path] = (line[:2], digest)
    return snap


def changed_paths(before, after):
    out = []
    for path in sorted(set(before) | set(after)):
        if before.get(path) == after.get(path):
            continue
        status = after[path][0].strip() if path in after else "clean"
        out.append(f"{status or '??'} {path}")
    return out


