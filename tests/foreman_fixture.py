"""An isolated Foreman data root before any fm module resolves its process-wide paths."""
import os
from pathlib import Path
import sys
import tempfile

ROOT = tempfile.TemporaryDirectory(prefix="foreman-tests-")
os.environ["FOREMAN_HOME"] = ROOT.name
os.environ["FOREMAN_HOST"] = "claude"
os.environ["CLAUDE_CODE_USER_EMAIL"] = "me@example.com"
SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "foreman" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def program(folder, name, source):
    """A stand-in agent CLI: Python source that can be started as `name` from PATH."""
    if os.name == "nt":                            # no shebang there: a .cmd file starts it
        (folder / f"{name}.py").write_text(source, encoding="utf-8")
        (folder / f"{name}.cmd").write_text(f'@"{sys.executable}" "%~dp0{name}.py" %*\n')
    else:
        (folder / name).write_text("#!" + sys.executable + "\n" + source)
        (folder / name).chmod(0o755)


def environment(folder, **values):
    """A clean environment whose PATH starts with the stand-ins; what Windows needs to start anything stays."""
    kept = {k: os.environ[k] for k in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "USERPROFILE") if os.name == "nt" and k in os.environ}
    return dict(kept, PATH=str(folder) + os.pathsep + os.defpath, **values)
