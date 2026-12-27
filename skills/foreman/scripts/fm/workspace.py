"""Where a writing run works, and what to do when parallel runs may touch the same files.

Keeping parallel work apart is the planner's job (brief each run with what it touches). foreman
records each writing run's scope (the --writes folders, else its whole folder) in the data dir's
locks.json while it runs, and when a new run's scope overlaps a live one it follows the conflict
policy (--on-conflict, config "conflict.on_conflict"):
  allow    (default) run anyway and say who else writes there: overlapping scopes are normal when
           the plan already keeps the tasks apart (two runs may both be allowed the whole folder)
  refuse   stop with exit 8 and say which run holds what
  wait     wait until the other run ends (bounded by the run's timeout)
  isolate  run apart (below) instead
Isolation (--isolate, or chosen by `isolate`):
  worktree a git worktree on a new branch foreman/<name>, made from the current commit (changes not
           committed in the original checkout are not in it); the report names the branch to merge
  copy     a copy of the folder (uncommitted changes included); the report gives a patch to apply
A conversation keeps its isolated folder: `send` continues there.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import store

LOCKS_FILE = store.DATA_DIR / "locks.json"
EXIT_CONFLICT = 8


def _alive(pid):
    return store.pid_alive(pid)


def _git(cwd, *args):
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def scope_of(job):
    """Absolute folders the run may write: each --writes path, a glob cut back to the folder before
    its first wildcard ("src/a*" -> src, "**/.cache/**" -> the run's folder); no --writes: the
    run's folder, or nothing for a read-only run."""
    base = Path(job.cd)
    given = getattr(job, "writes", None) or ([] if getattr(job, "read_only", False) else ["."])
    roots = []
    for w in given:
        text = str(Path(w) if os.path.isabs(w) else base / w)
        first = min([text.index(c) for c in "*?[" if c in text] or [len(text)])
        if first < len(text):
            text = text[:text.rfind(os.sep, 0, first) + 1] or os.sep
        roots.append(str(Path(text).resolve()))
    return roots


def _overlap(a, b):
    a, b = a.rstrip(os.sep), b.rstrip(os.sep)
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def conflicts(name, scope):
    """Live runs (other than `name`) whose write scope overlaps `scope`."""
    out = []
    for other, rec in (store.read_json(LOCKS_FILE, {}) or {}).items():
        if other == name or not _alive(rec.get("pid", 0)):
            continue
        hit = [(a, b) for a in scope for b in rec.get("scope", []) if _overlap(a, b)]
        if hit:
            out.append((other, rec, hit))
    return out


def lock(name, scope, pid=None):
    def change(locks):
        for k in [k for k, v in locks.items() if not _alive(v.get("pid", 0))]:
            locks.pop(k)                         # runs that died without unlocking
        locks[name] = {"pid": pid or os.getpid(), "scope": scope, "since": store.stamp(store.now())}
    store.update_json(LOCKS_FILE, change)


def unlock(name):
    store.update_json(LOCKS_FILE, lambda locks: locks.pop(name, None))


def isolate(job, name, how):
    """Move the run into its own worktree or copy; returns a note for the report. job.cd changes."""
    src = Path(job.cd)
    code, top, _ = _git(src, "rev-parse", "--show-toplevel")
    if how == "worktree" and code:
        how = "copy"                             # not a git repo: a copy instead
    if how == "worktree":
        top = Path(top)
        rel = src.resolve().relative_to(top.resolve())
        dest = store.DATA_DIR / "worktrees" / top.name / name
        branch = f"foreman/{name}"
        base = _git(top, "rev-parse", "HEAD")[1]
        if not dest.exists():
            code, _, err = _git(top, "worktree", "add", "-b", branch, str(dest), "HEAD")
            if code:
                raise RuntimeError(f"git worktree add failed: {err[-300:]}")
        job.cd = str(dest / rel)
        job.isolation = {"how": "worktree", "path": str(dest), "branch": branch, "repo": str(top), "base": base}
        return (f"worked in its own worktree {dest} on branch {branch} (from the current commit; uncommitted "
                f"changes of the original checkout are not in it). Its changes are left uncommitted there: "
                f"`foreman patch {name} | git -C {top} apply`, or commit them in the worktree and merge {branch}; "
                f"clean up with `git -C {top} worktree remove {dest}` and `git -C {top} branch -D {branch}`")
    dest = store.DATA_DIR / "copies" / name
    baseline = store.DATA_DIR / "copies" / f"{name}.baseline.git"
    if not dest.exists():
        shutil.copytree(src, dest, symlinks=True, ignore=shutil.ignore_patterns(*(job.copy_ignore or [])))
        # A snapshot of the copy as made, in a git dir of its own: the patch is the run's changes only.
        git = ["git", f"--git-dir={baseline}", f"--work-tree={dest}"]
        for args in (["init", "-q"], ["add", "-A", "-f"],
                     ["-c", "user.name=foreman", "-c", "user.email=foreman@localhost", "commit", "-q",
                      "--allow-empty", "-m", "baseline"]):
            subprocess.run(git + args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    job.cd = str(dest)
    job.isolation = {"how": "copy", "path": str(dest), "from": str(src), "baseline": str(baseline)}
    return f"worked in a copy {dest} of {src}; its changes: foreman patch {name}"


def patch(rec):
    """The changes an isolated run made, as a unified diff with paths relative to the folder it was
    isolated from (`git apply` there): a worktree against the commit it started from (its commits
    included), a copy against the snapshot taken when it was made."""
    iso = rec.get("isolation") or {}
    if iso.get("how") == "worktree":
        _git(iso["path"], "add", "-A", "--intent-to-add")
        return _git(iso["path"], "diff", iso.get("base") or "HEAD")[1] + "\n"
    if iso.get("how") == "copy":
        git = ["git", f"--git-dir={iso['baseline']}", f"--work-tree={iso['path']}"]
        subprocess.run(git + ["add", "-A", "-f"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        r = subprocess.run(git + ["diff", "--cached", "HEAD"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        return r.stdout
    return ""


def acquire(config, job, name, on_conflict, isolate_how, timeout, echo):
    """Decide where the run works and lock its scope. Returns (note or None, error or None)."""
    if job.mode == "read" and not getattr(job, "writes", None):
        return None, None                         # reads only: nothing to keep apart
    note = None
    if isolate_how:
        note = isolate(job, name, isolate_how)
        return note, None                         # a folder of its own: nothing to lock against
    scope = scope_of(job)
    if not scope:
        return None, None
    policy = on_conflict or (config.get("conflict") or {}).get("on_conflict", "allow")
    deadline = time.time() + (timeout or 3600)
    while True:
        found = conflicts(name, scope)
        if not found:
            lock(name, scope)
            return note, None
        desc = "; ".join(f"{other} (pid {rec['pid']}) writes {', '.join(rec['scope'])}" for other, rec, _ in found)
        if policy == "allow":
            lock(name, scope)
            return f"other runs may write here too: {desc}", None
        if policy == "isolate":
            return isolate(job, name, (config.get("conflict") or {}).get("isolate", "worktree")), None
        if policy == "wait" and time.time() < deadline:
            echo(f"waiting: overlapping writes with {desc}")
            time.sleep(10)
            continue
        return None, (f"write scope {', '.join(scope)} overlaps a running task: {desc}. Plan non-overlapping "
                      f"--writes, or use --on-conflict wait|isolate / --isolate worktree|copy")


def outside_scope(job, changed):
    """Changed files (git status lines) outside the run's writable roots: worth flagging."""
    from . import approval
    out = []
    for line in changed:
        path = line.split(" ", 1)[-1]
        top = _git(job.cd, "rev-parse", "--show-toplevel")[1] or job.cd
        if not approval._writable(str(Path(top) / path), job):
            out.append(path)
    return out
