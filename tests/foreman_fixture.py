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
