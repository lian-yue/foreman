#!/usr/bin/env python3
"""Install the foreman skill into the skills folders of the agents on this machine.

    python3 install.py                 # every agent found: link the skill in
    python3 install.py --agents claude,codex --copy
    python3 install.py --dry-run

Skill folders: Claude Code ~/.claude/skills, Codex ~/.codex/skills, Grok ~/.grok/skills, and the
cross-tool ~/.agents/skills (read by Antigravity and other Agent Skills hosts). An existing
skill of the same name is never replaced unless --force is given.
"""
import argparse
import os
import shutil
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent / "skills" / "foreman"
HOME = Path.home()
TARGETS = {
    "claude": (HOME / ".claude", HOME / ".claude" / "skills"),
    "codex": (Path(os.environ.get("CODEX_HOME") or HOME / ".codex"), Path(os.environ.get("CODEX_HOME") or HOME / ".codex") / "skills"),
    "grok": (Path(os.environ.get("GROK_HOME") or HOME / ".grok"), Path(os.environ.get("GROK_HOME") or HOME / ".grok") / "skills"),
    "agents": (HOME, HOME / ".agents" / "skills"),
}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agents", help=f"comma list of {', '.join(TARGETS)} (default: those found)")
    ap.add_argument("--name", default="foreman", help="skill folder name (default foreman)")
    ap.add_argument("--copy", action="store_true", help="copy instead of linking (Windows without symlink rights)")
    ap.add_argument("--force", action="store_true", help="replace an existing skill of the same name")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    wanted = [a.strip() for a in args.agents.split(",")] if args.agents else \
        [a for a, (marker, _) in TARGETS.items() if marker.exists()]
    unknown = [a for a in wanted if a not in TARGETS]
    if unknown:
        sys.exit(f"unknown agent(s): {', '.join(unknown)}")
    for agent in wanted:
        dest = TARGETS[agent][1] / args.name
        if dest.exists() or dest.is_symlink():
            if not args.force:
                print(f"{agent}: {dest} exists, left as it is (--force replaces it)")
                continue
            if not args.dry_run:
                shutil.rmtree(dest) if dest.is_dir() and not dest.is_symlink() else dest.unlink()
        how = "copy" if args.copy else "link"
        print(f"{agent}: {how} {SKILL} -> {dest}")
        if args.dry_run:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if args.copy:
            shutil.copytree(SKILL, dest, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            dest.symlink_to(SKILL, target_is_directory=True)


if __name__ == "__main__":
    main()
