"""Providers: the CLI platforms (codex, claude, agy, grok, cursor) and the APIs, and per provider
how an account is kept apart, signed in, identified, how its models are listed and its quota read.

An account of a CLI platform is one sign-in. "main" is the CLI's own default sign-in, used as it is
(its own folders, never touched). Every other account gets a folder under the data dir, pointed to
by the platform's config-dir variable (CODEX_HOME, CLAUDE_CONFIG_DIR, GROK_HOME) or, without one, a
HOME of its own. With "share_main_setup" (config, default true; per account: "share") that folder
links back to a whitelist of the main setup per platform (settings, MCP servers, skills, plugins,
rules); everything else is the account's own: sign-in, conversations, memories, history, logs and
every id (installation, device, agent, project ids, telemetry), so accounts never look like one
another's sessions. Set false, the platform's folder is fully its own.
An account of an API is one key (and optionally its own base URL).
"""
import base64
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import store

REAL_HOME = Path(os.path.expanduser("~"))
MAIN = "main"
ACCOUNT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}")
AUTH_RE = re.compile(r"not logged in|not signed in|authentication required|unauthori[sz]ed|run '?\S*\s*login"
                     r"|please (log|sign) ?in|api key not valid|invalid api key|permission_denied|401\b", re.I)


def run_quiet(cmd, timeout=60, env=None, stdin=subprocess.DEVNULL):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, stdin=stdin)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def _link(src, dst):
    if dst.exists() or dst.is_symlink():
        return
    try:
        dst.symlink_to(src, target_is_directory=src.is_dir())
    except OSError:
        if os.name != "nt":
            raise
        # Windows without symlink rights: the account still works, its commands just don't see
        # the real profile's dotfiles.


def home_env(home):
    """Environment pointing a process's home at `home`: HOME, the XDG folders (Linux CLIs keep config
    and file credentials there) and, on Windows, USERPROFILE / APPDATA / LOCALAPPDATA."""
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
               XDG_DATA_HOME=str(home / ".local" / "share"), XDG_STATE_HOME=str(home / ".local" / "state"))
    if os.name == "nt":
        env.update(USERPROFILE=str(home), APPDATA=str(home / "AppData" / "Roaming"),
                   LOCALAPPDATA=str(home / "AppData" / "Local"))
        for d in ("Roaming", "Local"):
            (home / "AppData" / d).mkdir(parents=True, exist_ok=True)
    return env


# Shared folders that hold every app's data: mirrored entry by entry, minus the platform's own.
APP_DATA_DIRS = (".config", ".cache", ".local/share", ".local/state", "Library/Application Support", "Library/Caches")


def mirror_except(real, dest, own_words):
    """`dest` as a real folder linking every entry of `real` except those whose name contains one of
    `own_words` (the platform's own app data: kept apart). A whole-folder link from before is
    replaced by this per-entry mirror; links to entries now kept apart are removed."""
    if dest.is_symlink():
        dest.unlink()
    dest.mkdir(parents=True, exist_ok=True)
    own = lambda n: any(w in n.lower() for w in own_words)
    for target in list(dest.iterdir()):
        if target.is_symlink() and own(target.name) and _points_to(target, real / target.name):
            target.unlink()
    if real.is_dir():
        for entry in real.iterdir():
            if not own(entry.name):
                _link(entry, dest / entry.name)


def _points_to(link, path):
    """Whether a symlink points to `path` (Windows reports \\?\-prefixed targets)."""
    target = os.readlink(link)
    return target.removeprefix("\\\\?\\") == str(path)


def share_tree(real, dest, shared, nested=None):
    """Make `dest` show the entries of `real` named in `shared` (glob patterns) through links, and the
    folders in `nested` ({name: (shared, nested)}) mirrored the same way one level down. A whitelist:
    anything else (sign-in, conversations, memories, ids such as installation/device/agent ids,
    telemetry) stays the account's own. Missing entries are added; links this function made to an
    entry no longer shared are removed; real files the account has of its own are never touched."""
    dest.mkdir(parents=True, exist_ok=True)
    nested = nested or {}
    for target in list(dest.iterdir()):
        if target.is_symlink() and _points_to(target, real / target.name) and target.name not in nested \
                and not any(fnmatch.fnmatch(target.name, pat) for pat in shared):
            target.unlink()
    if not real.is_dir():
        return
    for entry in real.iterdir():
        target = dest / entry.name
        if entry.name in nested:
            if not target.is_symlink():
                share_tree(entry, target, *nested[entry.name])
        elif any(fnmatch.fnmatch(entry.name, pat) for pat in shared):
            _link(entry, target)


def isolated_home(home, nested, own_words=()):
    """A HOME for one extra account of a platform with no config-dir variable. Everything in the real
    HOME is linked in for the agent's own commands (git config, toolchains...), except Library and
    the platform's folders, which `nested` mirrors by whitelist. macOS keychain lookups follow HOME,
    so the account gets a keychain of its own (empty password, never auto-locked, unlocked before
    each use); Preferences are linked one by one except the keychain search list, so the real search
    list is never touched and no "keychain not found" dialog comes up."""
    home.mkdir(parents=True, exist_ok=True)
    tops = {d.split("/")[0] for d in APP_DATA_DIRS}
    for entry in REAL_HOME.iterdir():
        if entry.name == "Library" or (own_words and entry.name in tops):
            continue
        if entry.name in nested:
            if not (home / entry.name).is_symlink():
                share_tree(entry, home / entry.name, *nested[entry.name])
        else:
            _link(entry, home / entry.name)
    if own_words:
        mirror_except(REAL_HOME / ".local", home / ".local", ("share", "state"))
        for rel in APP_DATA_DIRS:
            if not rel.startswith("Library/"):
                mirror_except(REAL_HOME / rel, home / rel, own_words)
    lib, real_lib = home / "Library", REAL_HOME / "Library"
    if sys.platform == "darwin" and real_lib.is_dir():
        lib.mkdir(exist_ok=True)
        for entry in real_lib.iterdir():
            if entry.name in ("Application Support", "Caches") and own_words:
                mirror_except(entry, lib / entry.name, own_words)
            elif entry.name not in ("Keychains", "Preferences"):
                _link(entry, lib / entry.name)
        prefs = lib / "Preferences"
        if prefs.is_symlink():
            prefs.unlink()
        prefs.mkdir(exist_ok=True)
        for entry in (real_lib / "Preferences").iterdir():
            if entry.name != "com.apple.security.plist":
                _link(entry, prefs / entry.name)
    if sys.platform == "darwin" and shutil.which("security"):
        kc = lib / "Keychains" / "login.keychain-db"
        env = dict(os.environ, HOME=str(home))
        if not kc.exists():
            kc.parent.mkdir(exist_ok=True)
            run_quiet(["security", "create-keychain", "-p", "", str(kc)], env=env)
            run_quiet(["security", "set-keychain-settings", str(kc)], env=env)
        run_quiet(["security", "unlock-keychain", "-p", "", str(kc)], env=env)


def _jwt_email(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email")
    except (IndexError, ValueError, AttributeError):
        return None


class Provider:
    """A CLI platform. Subclasses fill in what differs."""
    kind = "cli"
    APP_WORDS = ()              # names of its app-data folders (Application Support, ~/.config...) kept apart
    free_probe = False          # quota() asks the service live without spending tokens (re-checks cooldowns)
    name = vendor = binary = backend = ""
    aliases = ()
    login_hint = ""

    def __init__(self, config):
        self.config = config
        self.settings = config["platforms"].get(self.name, {})

    # ---- accounts
    def shares(self, account):
        """Whether this account links back to the main setup ("share" per account, else
        "share_main_setup"). Sign-in and conversations are never shared either way."""
        rec = self.config.get("accounts", {}).get(self.name, {}).get(account, {}) or {}
        return bool(rec.get("share", self.config.get("share_main_setup", True)))

    def mirror(self, account, real, dest, shared):
        """The account's config folder: links to the main one's `shared` entries when it shares,
        else a folder of its own with nothing linked."""
        share_tree(real, dest, shared if self.shares(account) else ())

    def own_home(self, account, nested):
        """A HOME of the account's own for a platform with no config-dir variable; `nested`
        says how its platform folders mirror the main ones (all private when not sharing)."""
        if not self.shares(account):
            off = lambda spec: ((), {k: off(v) for k, v in (spec[1] or {}).items()} or None)
            nested = {name: off(spec) for name, spec in nested.items()}
        isolated_home(self.account_dir(account), nested, self.APP_WORDS)

    def account_dir(self, account):
        """The folder an extra account signs in to: its configured "home", else one under the
        data dir. None for main, which uses the platform's own defaults."""
        if account == MAIN:
            return None
        home = self.config.get("accounts", {}).get(self.name, {}).get(account, {}).get("home")
        return Path(home).expanduser() if home else store.HOMES_DIR / self.name / account

    def env(self, account):
        """The environment for this account's processes (None: inherit, the main account)."""
        return None

    def login_command(self, account):
        return [self.binary, "login"]

    def identity(self, account):
        """The signed-in email, read locally; None when the platform doesn't keep it locally."""
        return None

    def signed_in(self, account):
        code, out, err = run_quiet(self.login_check_command(), timeout=40, env=self.env(account))
        return code == 0 and not AUTH_RE.search(out + err)

    def login_check_command(self):
        return [self.binary, "--version"]

    # ---- models and quota
    def catalog(self, account):
        """Model ids straight from the platform. Raises RuntimeError with the reason."""
        raise NotImplementedError

    def quota(self, account):
        """[{label, left (percent), reset (datetime|None), scope}] without spending model tokens,
        or None when the platform has no such probe (then a task itself is the check)."""
        return None

    def quota_scopes(self, model_id):
        """Which cooldown scopes stop this model: 'all', and its family (a per-model limit, e.g.
        Cursor's "usage limit for Opus", stops only that family)."""
        from .models import families_of
        return ["all"] + [f"family:{f}" for f in families_of(model_id)]

    def installed(self):
        return bool(shutil.which(self.binary))


class Codex(Provider):
    name, vendor, binary, backend, aliases = "codex", "openai", "codex", "codex", ("codex",)

    # Shared with the main setup: settings and extensions only. Everything else is the account's
    # own: sign-in, sessions and their indexes, memories, history, logs, ids, caches, app state.
    SHARED = ("config.toml", "AGENTS.md", "skills", "plugins", "rules", "prompts", "models_cache.json")

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.mirror(account, self._home(MAIN), d, self.SHARED)
        return dict(os.environ, CODEX_HOME=str(d))

    def _home(self, account):
        return self.account_dir(account) or Path(os.environ.get("CODEX_HOME") or REAL_HOME / ".codex")

    def identity(self, account):
        auth = store.read_json(self._home(account) / "auth.json", {})
        return _jwt_email(((auth.get("tokens") or {}).get("id_token")) or "")

    def login_check_command(self):
        return ["codex", "login", "status"]

    def catalog(self, account):
        code, out, err = run_quiet(["codex", "debug", "models"], env=self.env(account))
        if code:
            raise RuntimeError(err.strip() or "codex debug models failed")
        data = json.loads(out)
        models = data.get("models", data) if isinstance(data, dict) else data
        return [m["slug"] for m in models if isinstance(m, dict) and m.get("visibility") != "hide"]

    def quota(self, account):
        """The rate-limit windows Codex recorded with its latest response (local session logs)."""
        sessions = self._home(account) / "sessions"
        files = sorted(sessions.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime) if sessions.is_dir() else []
        for f in reversed(files[-5:]):
            limits = None
            for line in f.read_text(errors="replace").splitlines():
                if '"rate_limits"' in line:
                    try:
                        rl = json.loads(line)["payload"].get("rate_limits") or {}
                    except (ValueError, KeyError, AttributeError):
                        continue
                    if rl.get("limit_id") in (None, "codex") and (rl.get("primary") or rl.get("secondary")):
                        limits = rl
            if limits:
                out = []
                for slot in ("primary", "secondary"):
                    w = limits.get(slot)
                    if w:
                        mins = w.get("window_minutes") or 0
                        label = "weekly" if mins >= 7 * 1440 else ("5h" if mins == 300 else f"{mins}min")
                        reset = datetime.fromtimestamp(w["resets_at"]).astimezone() if w.get("resets_at") else None
                        out.append({"label": label, "left": round(100 - float(w.get("used_percent", 0)), 1),
                                    "reset": reset, "scope": "all"})
                return out
        return None


class Claude(Provider):
    name, vendor, binary, backend, aliases = "claude", "anthropic", "claude", "claude", ("claude", "claude-code")

    SHARED = ("CLAUDE.md", "settings.json", "skills", "plugins", "agents", "commands", "hooks", "output-styles",
              "keybindings.json")

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.mirror(account, Path(os.environ.get("CLAUDE_CONFIG_DIR") or REAL_HOME / ".claude"), d, self.SHARED)
        return dict(os.environ, CLAUDE_CONFIG_DIR=str(d))

    def login_command(self, account):
        return ["claude", "auth", "login"]

    def identity(self, account):
        d = self.account_dir(account)
        f = d / ".claude.json" if d else REAL_HOME / ".claude.json"
        return ((store.read_json(f, {}) or {}).get("oauthAccount") or {}).get("emailAddress")

    def signed_in(self, account):
        """The CLI's own sign-in (.claude.json can name an account the CLI isn't signed in to,
        e.g. when only the desktop app is)."""
        code, out, _ = run_quiet(["claude", "auth", "status", "--json"], timeout=30, env=self.env(account))
        try:
            return code == 0 and bool(json.loads(out).get("loggedIn"))
        except ValueError:
            return False

    def catalog(self, account):
        # Claude Code takes the family aliases and resolves them to the newest model itself.
        return ["opus", "sonnet", "haiku", "fable"]


class Grok(Provider):
    name, vendor, binary, backend, aliases = "grok", "xai", "grok", "grok", ("grok",)
    SHARED = ("config.toml", "AGENTS.md", "skills", "hooks", "installed-plugins", "trusted_folders.toml",
              "sandbox.toml", "models_cache.json", "docs")

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.mirror(account, Path(os.environ.get("GROK_HOME") or REAL_HOME / ".grok"), d, self.SHARED)
        return dict(os.environ, GROK_HOME=str(d), GROK_LEADER_SOCKET=str(d / "leader.sock"))

    def identity(self, account):
        d = self.account_dir(account) or Path(os.environ.get("GROK_HOME") or REAL_HOME / ".grok")
        auth = store.read_json(d / "auth.json", {})
        return next((v.get("email") for v in auth.values() if isinstance(v, dict) and v.get("email")), None)

    def login_check_command(self):
        return ["grok", "models"]

    def catalog(self, account):
        code, out, err = run_quiet(["grok", "models"], env=self.env(account))
        if code:
            raise RuntimeError(err.strip() or out.strip() or "grok models failed")
        return [m.group(1) for m in re.finditer(r"^\s*[*-]\s+(\S+)", out, re.M)]


class Cursor(Provider):
    name, vendor, binary, backend, aliases = "cursor", "cursor", "cursor-agent", "cursor", ("cursor", "cursor-agent")
    APP_WORDS = ("cursor",)

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.own_home(account, {".cursor": (("mcp.json", "skills-cursor", "plugins", "rules", "commands", "agents"), None)})
        # Cursor's keychain items have fixed names; the file store keeps each account's own.
        return dict(home_env(d), AGENT_CLI_CREDENTIAL_STORE="file")

    def login_command(self, account):
        return ["cursor-agent", "login"]

    def login_check_command(self):
        return ["cursor-agent", "status"]

    def identity(self, account):
        d = self.account_dir(account) or REAL_HOME
        return ((store.read_json(d / ".cursor" / "cli-config.json", {}) or {}).get("authInfo") or {}).get("email")

    def catalog(self, account):
        code, out, err = run_quiet(["cursor-agent", "models"], timeout=150, env=self.env(account))
        text = out + err
        if code or AUTH_RE.search(text):
            raise RuntimeError(text.strip() or "cursor-agent models failed")
        ids = []
        for line in out.splitlines():
            m = re.match(r"^\s*(?:[*-]\s+)?([A-Za-z0-9][\w.\-]*(?:\[[^\]]*\])?)", line)
            if m and re.search(r"\d", m.group(1)) and not line.lower().startswith(("available", "current")):
                ids.append(m.group(1))
        return ids


class Agy(Provider):
    name, vendor, binary, backend, aliases = "agy", "google", "agy", "agy", ("agy", "antigravity")
    APP_WORDS = ("antigravity", "gemini")
    free_probe = True
    # ~/.gemini: settings, MCP servers, skills and plugins only; the Gemini CLI's and the app's
    # sign-ins, agy's token, conversations, project ids and installation ids stay the account's own.
    GEMINI_SHARED = ("settings.json", "trustedFolders.json", "GEMINI.md", "skills", "extensions")
    CONFIG_SHARED = ("mcp_config.json", "plugins")
    CLI_SHARED = ("settings.json", "skills", "plugins")

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.own_home(account, {".gemini": (self.GEMINI_SHARED, {"antigravity-cli": (self.CLI_SHARED, None),
                                                               "config": (self.CONFIG_SHARED, None)})})
        return home_env(d)

    def login_command(self, account):
        return ["agy"]

    def identity(self, account):
        """agy keeps the email nowhere but its CLI log ("authenticated successfully as ...")."""
        logs = (self.account_dir(account) or REAL_HOME) / ".gemini" / "antigravity-cli" / "log"
        files = sorted(logs.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True) if logs.is_dir() else []
        for f in files[:5]:
            found = re.findall(r"(?:authenticated successfully as|applyAuthResult: email=)\s*([^\s,]+@[^\s,]+)",
                               f.read_text(errors="replace"))
            if found:
                return found[-1]
        return None

    def signed_in(self, account):
        """A saved sign-in, checked locally (a probe that fails on a network blip must not mark the
        account signed out): the token file, or the keychain item (attributes only, no secret)."""
        home = self.account_dir(account) or REAL_HOME
        if (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_file():
            return True
        if sys.platform != "darwin":
            return self.quota(account) is not None
        cmd = ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity"]
        kc = home / "Library" / "Keychains" / "login.keychain-db"
        if account != MAIN:
            cmd.append(str(kc))
        code, _, _ = run_quiet(cmd, timeout=10, env=self.env(account))
        return code == 0

    def catalog(self, account):
        code, out, err = run_quiet(["agy", "models"], env=self.env(account))
        ids = [m.group(1) for m in re.finditer(r"^(\S+)\t", out, re.M)]
        if code or not ids or AUTH_RE.search(out + err):
            raise RuntimeError((out + err).strip() or "agy models failed")
        return ids

    def quota(self, account):
        """`agy -p /usage`: one line per bucket (pool, window, percent left, reset)."""
        code, out, _ = run_quiet(["agy", "-p", "/usage"], timeout=40, env=self.env(account))
        rows = []
        for line in out.splitlines() if not code else []:
            cols = line.split("\t")
            m = re.fullmatch(r"(\d+(?:\.\d+)?)%", cols[2].strip()) if len(cols) >= 4 else None
            if not m:
                continue
            pool = cols[0].strip().lower()
            reset = None
            try:
                reset = datetime.fromisoformat(cols[3].strip().replace("Z", "+00:00")).astimezone()
                if reset.year < 2000:
                    reset = None                     # an unused bucket reports the epoch
            except ValueError:
                pass
            scope = "pool:gemini" if pool.startswith("gemini") else ("pool:claude" if pool.startswith("claude") else f"family:{pool.split()[0]}")
            window = cols[1].lower()
            window = "weekly" if "week" in window else ("5h" if "five" in window or "5" in window else cols[1].strip())
            name = "Gemini" if pool.startswith("gemini") else ("Claude+GPT" if pool.startswith("claude") else cols[0].strip())
            rows.append({"label": f"{name} {window}",
                         "left": float(m.group(1)), "reset": reset, "scope": scope})
        return rows or None

    def quota_scopes(self, model_id):
        """agy meters Gemini models in one pool and Claude/GPT models in another; a family can
        also have a quota of its own."""
        from .models import families_of
        pool = "pool:gemini" if model_id.startswith("gemini") else "pool:claude"
        return ["all", pool] + [f"family:{f}" for f in families_of(model_id)]


PLATFORMS = (Codex, Claude, Agy, Grok, Cursor)


# ---------------------------------------------------------------- APIs

class Api:
    """An API (one per entry in config "apis"): OpenAI-compatible, Anthropic or Gemini.
    Accounts are keys, kept in the data dir's keys.json (mode 600), never in config."""
    kind = "api"

    def __init__(self, config, name):
        self.config, self.name = config, name
        self.settings = config["apis"][name]
        self.vendor = self.settings["vendor"]
        self.api_kind = self.settings["kind"]
        self.aliases = (name, name.removesuffix("-api"))
        # Agent runs use the vendor's CLI on the key; one-shot calls go straight to the API.
        self.backend = {"openai": "codex", "anthropic": "claude", "gemini": "geminicli"}[self.api_kind]

    def key(self, account):
        return (store.read_json(store.KEYS_FILE, {}).get(self.name) or {}).get(account)

    def base_url(self, account):
        acc = self.config.get("accounts", {}).get(self.name, {}).get(account, {})
        return acc.get("base_url") or self.settings.get("base_url")

    def installed(self):
        return True

    def signed_in(self, account):
        return bool(self.key(account))

    def identity(self, account):
        return None

    def quota(self, account):
        return None

    def quota_scopes(self, model_id):
        return ["all"]


def all_providers(config):
    out = {}
    for cls in PLATFORMS:
        if config["platforms"].get(cls.name, {}).get("enabled", True):
            out[cls.name] = cls(config)
    for name in config.get("apis", {}):
        out[name] = Api(config, name)
    return out
