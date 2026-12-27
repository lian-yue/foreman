"""Foreman's own macOS sandbox for Codex runs: it limits file writes and lets Chrome start.

Codex's own seatbelt profile denies the Mach services every Chrome start needs (application
registration, the rendezvous port of its child processes), and has no setting that opens them. A
sandbox can only be narrowed from inside, so the whole Codex process runs under this profile
instead, with Codex's own sandbox off. The writable places are the ones Codex's sandbox had, plus
the cache folders (config `sandbox.caches`, `scratch.places`).

Everything Codex starts inherits the profile. Asking launchd, LaunchServices or another application
to run something for it would leave the sandbox, so those requests are denied.
"""
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from . import approval, scratch

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
CHROME = "Google Chrome.app/Contents/MacOS/Google Chrome"
NOTE = ("\n\nGoogle Chrome can be started here, headless, with a profile folder of its own (--user-data-dir). "
        "Start it only through {launcher} (also wherever a test takes the path of a browser): it adds "
        "--no-sandbox, without which Chrome crashes here, because this run is already sandboxed and "
        "macOS does not nest sandboxes.")
# Codex settings that decide what later runs may do; its state beside them stays writable.
CODEX_SETTINGS = ("config.toml", "AGENTS.md", "rules", "skills", "plugins", "hooks.json")
# Codex keeps these read-only inside a writable folder.
PROTECTED = (".git", ".codex", ".agents")


def applies(config, job):
    """A Codex run on macOS that no approver has to be asked about. With an approval chain Codex's own
    sandbox stays on, since leaving it is what the chain decides. A reviewer never may leave it."""
    return (sys.platform == "darwin" and os.path.exists(SANDBOX_EXEC) and config["sandbox"]["chrome"]
            and job.mode != "full"
            and (getattr(job, "role_input", False) or approval.chain_of(config, job) == ["auto"]))


def _rule(path):
    """A path filter: a folder with everything below it, or a glob."""
    if any(c in path for c in "*?["):
        pattern = approval.glob_regex(path)
        if '"' in pattern:
            raise RuntimeError(f"a sandbox path pattern can't contain a quote: {path}")
        return f'(regex #"^{pattern}$")'
    return f"(subpath {json.dumps(str(Path(path).resolve()), ensure_ascii=False)})"


def _with_folders(patterns, cd):
    """Patterns as absolute ones, `**/x` below the run's folder; `<folder>/**` includes the folder itself."""
    out = []
    for path in patterns:
        path = f"{cd}/{path}" if path.startswith("**/") else path
        out += [path, path[:-3]] if path.endswith("/**") else [path]
    return out


def _system_temp():
    dirs = ["/tmp", "/var/tmp", tempfile.gettempdir()]
    for name in ("DARWIN_USER_TEMP_DIR", "DARWIN_USER_CACHE_DIR"):
        out = subprocess.run(["/usr/bin/getconf", name], stdout=subprocess.PIPE, text=True, check=False).stdout.strip()
        if out:
            dirs.append(out)
    return dirs


def profile(config, job, run_dir):
    """The profile text. The last matching rule wins, so the order below is the precedence."""
    cd = str(Path(job.cd).resolve())
    env = getattr(job, "child_env", None) or os.environ
    codex_home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    caches = scratch.places(scratch.caches(config), cd)
    shared = [p for p in caches if not p.startswith("**/")]
    own = _with_folders(approval.own_roots(job), cd)
    rules = ["(version 1)", "(allow default)",
             "(deny job-creation)", "(deny lsopen)", "(deny appleevent-send)",
             "(deny file-write*)"]

    def add(verb, paths):
        paths = list(dict.fromkeys(_rule(p) for p in paths))
        if paths:
            rules.append(f"({verb} file-write* {' '.join(paths)})")

    add("allow", ["/dev", *_system_temp(), *_with_folders(shared, cd)])
    if approval.read_only(job):
        add("deny", [cd])                    # a project inside a temp folder stays read-only
    add("allow", [str(codex_home), str(run_dir)])
    add("deny", [str(codex_home / name) for name in CODEX_SETTINGS])
    add("allow", own)
    add("deny", [f"{root}/{name}" for root in own if not any(c in root for c in "*?[") for name in PROTECTED])
    add("allow", _with_folders([p for p in caches if p not in shared], cd))
    if approval.read_only(job):
        add("deny", _with_folders(scratch.places(config["scratch"]["not"], cd), cd))
    return "\n".join(rules) + "\n"


def prepare(config, job, run_dir):
    """Write the run's profile and note on the job that Codex runs under it."""
    job.seatbelt = job.chrome = None
    if applies(config, job):
        job.seatbelt = Path(run_dir) / "sandbox.sb"
        job.seatbelt.write_text(profile(config, job, run_dir), encoding="utf-8")
        chrome = next((c for c in (Path("/Applications", CHROME), Path.home() / "Applications" / CHROME) if c.exists()), None)
        if chrome:
            job.chrome = Path(run_dir).resolve() / "chrome"
            job.chrome.write_text(f'#!/bin/sh\nexec {shlex.quote(str(chrome))} --no-sandbox "$@"\n', encoding="utf-8")
            job.chrome.chmod(0o755)


def wrap(job, cmd):
    active = getattr(job, "seatbelt", None)
    return [SANDBOX_EXEC, "-f", str(active), *cmd] if active else cmd


def brief(job, prompt):
    """What the agent has to know, since Codex itself reports an open sandbox."""
    if not getattr(job, "seatbelt", None):
        return prompt
    return (approval.READ_NOTE if job.mode == "read" else "") + prompt + (NOTE.format(launcher=job.chrome) if job.chrome else "")
