"""Where foreman keeps things, and safe read-modify-write of its JSON files.

Settings come in layers, each overriding the one before:
  defaults.json (shipped)  <  global ~/.config/foreman/config.json  <  project .foreman/config.json
  (found from the run's folder upward: a repository or folder of its own)  <  the run's flags.
Dicts merge key by key; any other value (lists included) replaces the one below.

Three places, by how they may be lost:
  config  ~/.config/foreman/config.json      the user's global settings (tiers, accounts, APIs)
  data    ~/.local/share/foreman/            state that can't be rebuilt: API keys, balances,
                                              pauses, sessions, run logs, extra-account homes
  cache   ~/Library/Caches/foreman/v1/       the TTL status cache (model lists, quota, cooldowns):
                                              losing it only means checking again
FOREMAN_HOME puts all three under one folder (tests, or a second independent setup).
"""
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULTS_FILE = PKG_DIR / "defaults.json"


def _dirs():
    root = os.environ.get("FOREMAN_HOME")
    if root:
        root = Path(root).expanduser()
        return root / "config", root / "data", root / "cache"
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "foreman"
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "foreman"
    if os.environ.get("XDG_CACHE_HOME"):
        cache = Path(os.environ["XDG_CACHE_HOME"]) / "foreman" / "v1"
    elif sys.platform == "darwin":
        cache = home / "Library" / "Caches" / "foreman" / "v1"
    else:
        cache = home / ".cache" / "foreman" / "v1"
    return config, data, cache


CONFIG_DIR, DATA_DIR, CACHE_DIR = _dirs()
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = DATA_DIR / "state.json"
KEYS_FILE = DATA_DIR / "keys.json"
SESSIONS_FILE = DATA_DIR / "sessions.json"
RUNS_DIR = DATA_DIR / "runs"
HOMES_DIR = DATA_DIR / "homes"
CACHE_FILE = CACHE_DIR / "status.json"


def now():
    return datetime.now().astimezone()


def stamp(dt):
    return dt.isoformat(timespec="seconds")


def parse_time(text):
    return datetime.fromisoformat(text) if text else None


def private_dir(path):
    """Create a folder only the user can read (conversations, sign-ins and keys live under it)."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)


def write_atomic(path, text, mode=None):
    if path.parent == DATA_DIR or path.parent == CONFIG_DIR:
        private_dir(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        raise SystemExit(f"foreman: {path} is not valid JSON ({e}); fix or remove it")


def pid_alive(pid):
    """Whether a process exists (os.kill(pid, 0) on POSIX; on Windows signal 0 is CTRL_C_EVENT, so
    ask the OS for a handle instead)."""
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259                                               # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def lock_file(f, blocking=True):
    """An exclusive lock on an open file, held until it is closed (POSIX flock / Windows locking).
    Returns False when not blocking and someone else holds it."""
    try:
        if os.name == "nt":
            import msvcrt
            import time
            f.seek(0)
            while True:                            # LK_LOCK gives up after ~10 s: keep waiting
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking:
                        raise
                    time.sleep(0.2)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return True
    except (BlockingIOError, PermissionError, OSError):
        if blocking:
            raise
        return False


@contextmanager
def locked():
    """One lock for every read-modify-write of foreman's files, across parallel runs."""
    private_dir(DATA_DIR)
    with open(DATA_DIR / ".lock", "a+") as f:
        lock_file(f)
        yield


def update_json(path, change, default=None, mode=None):
    """Re-read under the lock, apply change(obj), save, return obj. Never save a copy read
    before a long run: another run may have changed the file since."""
    with locked():
        obj = read_json(path, {} if default is None else default)
        change(obj)
        write_atomic(path, json.dumps(obj, indent=1, ensure_ascii=False), mode)
        return obj


# ---------------------------------------------------------------- config

PROJECT_FILE = Path(".foreman") / "config.json"
START = [Path.cwd()]                       # the folder whose project settings apply (the run's -C)


def project_config_file(start=None):
    """The nearest .foreman/config.json from `start` upward, or None."""
    here = Path(start or START[0]).resolve()
    for d in [here, *here.parents]:
        if (d / PROJECT_FILE).is_file():
            return d / PROJECT_FILE
    return None


def project_target(start=None):
    """Where a new project setting goes: the existing project file, else the repository root (or
    the folder) of `start`."""
    found = project_config_file(start)
    if found:
        return found
    here = Path(start or START[0]).resolve()
    root = next((d for d in [here, *here.parents] if (d / ".git").exists()), here)
    return root / PROJECT_FILE


def layers(start=None):
    """[(name, path, settings)] from the lowest layer up."""
    proj = project_config_file(start)
    return [("default", DEFAULTS_FILE, read_json(DEFAULTS_FILE, {})),
            ("global", CONFIG_FILE, read_json(CONFIG_FILE, {})),
            ("project", proj, read_json(proj, {}) if proj else {})]


def _merge(base, over):
    """Dicts merge key by key; any other value (lists included) replaces the default."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(start=None):
    out = {}
    for _, _, data in layers(start):
        out = _merge(out, data)
    return out


def update_config(change, scope="global"):
    """Change the user's global config.json, or (scope "project") the project's .foreman/config.json.
    Only what the user set is written; defaults stay in defaults.json. A project file left empty is
    removed (with its folder when that is empty too)."""
    path = CONFIG_FILE if scope == "global" else project_target()
    obj = update_json(path, change)
    if scope == "project" and not obj:
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
        except OSError:
            pass
    return obj


def load_state():
    return read_json(STATE_FILE, {})


def update_state(change):
    return update_json(STATE_FILE, change)
