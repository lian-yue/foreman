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
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import models, parallel, store

REAL_HOME = Path(os.path.expanduser("~"))
MAIN = "main"
ACCOUNT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}")
AUTH_RE = re.compile(r"not logged in|not signed in|authentication required|unauthori[sz]ed|run '?\S*\s*login"
                     r"|please (log|sign) ?in|api key not valid|invalid api key|permission_denied|401\b", re.I)


def full_path(cmd, env=None):
    """The command with its program's full path: Windows starts npm's `claude.cmd` only that way."""
    return [shutil.which(cmd[0], path=(env or os.environ).get("PATH")) or cmd[0], *cmd[1:]]


def run_quiet(cmd, timeout=60, env=None, stdin=subprocess.DEVNULL):
    try:
        r = subprocess.run(full_path(cmd, env), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=parallel.timeout(timeout), env=env, stdin=stdin)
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


# An account's own keychain. Not "login.keychain-db": macOS refuses `security unlock-keychain -p` for
# that name whatever the password, so after a restart every read of it would ask the user.
KEYCHAIN = Path("Library", "Keychains", "foreman.keychain-db")


def isolated_home(home, nested, own_words=()):
    """A HOME for one extra account of a platform with no config-dir variable. Everything in the real
    HOME is linked in for the agent's own commands (git config, toolchains...), except Library and
    the platform's folders, which `nested` mirrors by whitelist. macOS keychain lookups follow HOME,
    so the account gets a keychain of its own (empty password, never auto-locked, unlocked before
    each use) as the default one of that HOME; Preferences are linked one by one except the keychain
    search list, so the real search list is never touched and no "keychain not found" dialog comes up."""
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
        kc = home / KEYCHAIN
        env = dict(os.environ, HOME=str(home))
        if not kc.exists():
            kc.parent.mkdir(exist_ok=True)
            run_quiet(["security", "create-keychain", "-p", "", str(kc)], env=env)
            run_quiet(["security", "set-keychain-settings", str(kc)], env=env)
        if not (lib / "Preferences" / "com.apple.security.plist").exists():
            run_quiet(["security", "list-keychains", "-s", str(kc)], env=env)
            run_quiet(["security", "default-keychain", "-s", str(kc)], env=env)
        run_quiet(["security", "unlock-keychain", "-p", "", str(kc)], env=env)


def _jwt_claims(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, AttributeError):
        return {}


def _jwt_email(token):
    return _jwt_claims(token).get("email")


def rpc_result(cmd, env, messages, want_id, timeout=30, after=None):
    """Start a JSON-RPC-over-stdio agent server, send `messages`, and return the result of the
    response with id `want_id` (None on error or timeout). `after(result)` may return more
    messages to send before the server is stopped (e.g. closing a session). Nothing is billed:
    used only for account/session metadata."""
    timeout = parallel.timeout(timeout)
    import tempfile
    import threading
    try:
        proc = subprocess.Popen(full_path(cmd, env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", env=env, cwd=tempfile.gettempdir())
    except OSError:
        return None
    found = []

    def read():
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == want_id and "method" not in msg:
                found.append(msg.get("result"))
                return
    reader = threading.Thread(target=read, daemon=True)
    try:
        reader.start()
        for msg in messages:
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        reader.join(timeout)                      # a hung server is stopped below either way
        if found and after:
            for msg in after(found[0]) or []:
                proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            time.sleep(0.5)
    except OSError:
        pass
    finally:
        proc.kill()
        proc.wait()
    return found[0] if found else None


def _codex_metadata(env, method, timeout=20):
    hello = {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "foreman", "version": "1"}}}
    return rpc_result(["codex", "app-server"], env,
                      [hello, {"method": "initialized"}, {"id": 2, "method": method, "params": {}}], 2, timeout)


def _window(label, scope, used, reset):
    if type(used) not in (float, int) or not 0 <= used <= 100:
        return None
    try:
        if isinstance(reset, str):
            reset = datetime.fromisoformat(reset.replace("Z", "+00:00"))
            if reset.tzinfo is None:
                return None
        elif isinstance(reset, datetime):
            if reset.tzinfo is None:
                return None
        elif reset is not None:
            reset = datetime.fromtimestamp(reset).astimezone()
    except (ValueError, TypeError, OSError, OverflowError):
        return None
    if reset is not None:
        reset = reset.astimezone()
    if reset is not None and reset <= store.now():
        return None
    return {"label": label, "scope": scope, "left": 100 - used, "reset": reset}


class Provider:
    """A CLI platform. Subclasses fill in what differs."""
    kind = "cli"
    free_probe = False          # quota() asks the service live without spending tokens (re-checks cooldowns)
    name = vendor = binary = backend = ""
    aliases = ()
    login_hint = ""

    def __init__(self, config):
        self.config = config
        self.settings = config["platforms"].get(self.name, {})
        self.enabled = bool(self.settings.get("enabled", True))

    # ---- accounts
    def shares(self, account):
        """Whether this account links back to the main setup ("share" per account, else
        "share_main_setup"). Sign-in and conversations are never shared either way."""
        rec = self.config.get("accounts", {}).get(self.name, {}).get(account, {}) or {}
        return bool(rec.get("share", self.config.get("share_main_setup", True)))

    def share_spec(self, account):
        """config platforms.<p>.share ({folder: [glob]}; "." = the config folder itself) as the
        nested whitelist share_tree takes; nothing when the account doesn't share."""
        tree = {}
        for rel, pats in (self.settings.get("share") or {}).items():
            node = tree
            parts = [] if rel in (".", "") else rel.split("/")
            for part in parts:
                node = node.setdefault("sub", {}).setdefault(part, {})
            node["pats"] = list(pats) if self.shares(account) else []
        def build(node):
            return (tuple(node.get("pats", ())), {k: build(v) for k, v in node.get("sub", {}).items()} or None)
        return build(tree)

    def mirror(self, account, real, dest):
        """The account's config folder: links to the main one's shared entries (config "share")."""
        shared, nested = self.share_spec(account)
        share_tree(real, dest, shared, nested)

    def own_home(self, account):
        """A HOME of the account's own for a platform with no config-dir variable: its platform
        folders mirror the main ones by the config "share" whitelist; its app-data folders
        (config "app_data_names") are kept apart."""
        _, nested = self.share_spec(account)
        isolated_home(self.account_dir(account), nested or {}, tuple(self.settings.get("app_data_names") or ()))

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

    def plan(self, account):
        """The account's subscription ("free", "plus", "pro", "max 5x"...) as the platform reports
        it, without spending tokens; None when the platform doesn't tell."""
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
    free_probe = True
    name, vendor, binary, backend, aliases = "codex", "openai", "codex", "codex", ("codex",)

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.mirror(account, self._home(MAIN), d)
        return dict(os.environ, CODEX_HOME=str(d))

    def _home(self, account):
        return self.account_dir(account) or Path(os.environ.get("CODEX_HOME") or REAL_HOME / ".codex")

    def identity(self, account):
        auth = store.read_json(self._home(account) / "auth.json", {})
        return _jwt_email(((auth.get("tokens") or {}).get("id_token")) or "")

    def plan(self, account):
        """Live from `codex app-server` (account/read: no model call); else the plan in the saved
        sign-in token, which is only as new as the token."""
        live = (_codex_metadata(self.env(account), "account/read") or {}).get("account")
        if live:
            return live.get("planType")
        auth = store.read_json(self._home(account) / "auth.json", {})
        claims = _jwt_claims(((auth.get("tokens") or {}).get("id_token")) or "")
        return (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type")

    def login_check_command(self):
        return ["codex", "login", "status"]

    def catalog(self, account):
        code, out, err = run_quiet(["codex", "debug", "models"], env=self.env(account))
        if code:
            raise RuntimeError(err.strip() or "codex debug models failed")
        data = json.loads(out)
        models = data.get("models", data) if isinstance(data, dict) else data
        visible = [m for m in models if isinstance(m, dict) and m.get("visibility") != "hide"]
        from . import status
        windows = {m["slug"]:m["context_window"] for m in visible if type(m.get("context_window")) is int and m["context_window"] > 0}
        if windows:
            status.put(f"windows|{self.name}/{account}", windows, self.config)
        return [m["slug"] for m in visible]

    def quota(self, account):
        """Prefer the account's live limits. On older servers use dated local observations."""
        live = _codex_metadata(self.env(account), "account/rateLimits/read")
        if isinstance(live, dict) and ("rateLimits" in live or "rateLimitsByLimitId" in live):
            limits = (live.get("rateLimitsByLimitId") or {}).get("codex") or live.get("rateLimits") or {}
            return self.quota_windows(limits)
        sessions = self._home(account) / "sessions"
        files = sorted(sessions.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime) if sessions.is_dir() else []
        for f in reversed(files[-5:]):
            limits = None
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                if '"rate_limits"' in line:
                    try:
                        event = json.loads(line)
                        rl = event["payload"].get("rate_limits") or {}
                    except (ValueError, KeyError, AttributeError):
                        continue
                    if rl.get("limit_id") in (None, "codex") and (rl.get("primary") or rl.get("secondary")):
                        limits = rl, event.get("timestamp")
            if limits:
                snapshot, stamp = limits
                try:
                    at = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None
                except ValueError:
                    continue
                if at is not None and at.tzinfo is not None:
                    return [dict(r, observed_at=store.stamp(at)) for r in self.quota_windows(snapshot)]
        return None

    @staticmethod
    def quota_windows(limits):
        rows = []
        for slot in ("primary", "secondary"):
            w = limits.get(slot)
            if not isinstance(w, dict):
                continue
            minutes = w.get("windowDurationMins", w.get("window_minutes"))
            label = {300:"5h", 10080:"weekly"}.get(minutes, f"{minutes}min" if minutes else slot)
            row = _window(label, "all", w.get("usedPercent", w.get("used_percent")), w.get("resetsAt", w.get("resets_at")))
            if row is not None:
                rows.append(row)
        return rows


class Claude(Provider):
    free_probe = True
    name, vendor, binary, backend, aliases = "claude", "anthropic", "claude", "claude", ("claude", "claude-code")

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.mirror(account, Path(os.environ.get("CLAUDE_CONFIG_DIR") or REAL_HOME / ".claude"), d)
        return dict(os.environ, CLAUDE_CONFIG_DIR=str(d))

    def login_command(self, account):
        return ["claude", "auth", "login"]

    def identity(self, account):
        d = self.account_dir(account)
        f = d / ".claude.json" if d else REAL_HOME / ".claude.json"
        return ((store.read_json(f, {}) or {}).get("oauthAccount") or {}).get("emailAddress")

    def plan(self, account):
        """From the profile Claude Code keeps in .claude.json: its rate-limit tier
        ("default_claude_max_5x" -> "max 5x"), else the organization type ("claude_pro" -> "pro")."""
        d = self.account_dir(account)
        f = d / ".claude.json" if d else REAL_HOME / ".claude.json"
        acct = (store.read_json(f, {}) or {}).get("oauthAccount") or {}
        tier = acct.get("userRateLimitTier") or acct.get("organizationRateLimitTier") or ""
        tier = re.sub(r"^(default_)?claude_", "", tier) if "claude_" in tier else ""
        kind = re.sub(r"^claude_", "", acct.get("organizationType") or "")
        return (tier or kind).replace("_", " ") or None

    def quota(self, account):
        """Query Claude's structured /usage control without a prompt or a transcript scan."""
        import tempfile
        request = {"type":"control_request", "request_id":"quota", "request":{"subtype":"get_usage", "skip_behaviors":True}}
        try:
            env = self.env(account)
            proc = subprocess.run(full_path(["claude", "-p", "--verbose", "--no-session-persistence", "--input-format",
                                             "stream-json", "--output-format", "stream-json"], env),
                                  input=json.dumps(request) + "\n", cwd=tempfile.gettempdir(), env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=parallel.timeout(20))
        except (OSError, subprocess.TimeoutExpired):
            return None
        for line in proc.stdout.splitlines():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            reply = msg.get("response") if isinstance(msg, dict) else None
            if not isinstance(reply, dict) or reply.get("request_id") != "quota" or reply.get("subtype") != "success":
                continue
            usage = reply.get("response") or {}
            limits = usage.get("rate_limits")
            if not isinstance(limits, dict):
                return [] if usage.get("rate_limits_available") is False else None
            rows = []
            for key, label, scope in (("five_hour","5h","all"), ("seven_day","weekly","all"),
                                      ("seven_day_opus","Opus weekly","family:opus"),
                                      ("seven_day_sonnet","Sonnet weekly","family:sonnet")):
                w = limits.get(key)
                if isinstance(w, dict):
                    row = _window(label, scope, w.get("utilization"), w.get("resets_at"))
                    if row:
                        rows.append(row)
            for w in limits.get("model_scoped") or []:
                if isinstance(w, dict) and isinstance(w.get("display_name"), str):
                    family = w["display_name"].strip().lower()
                    row = _window(w["display_name"] + " weekly", "family:" + family, w.get("utilization"), w.get("resets_at"))
                    if row and not any(r["scope"] == row["scope"] for r in rows):
                        rows.append(row)
            return rows
        return None

    def signed_in(self, account):
        """The CLI's own sign-in (.claude.json can name an account the CLI isn't signed in to,
        e.g. when only the desktop app is)."""
        code, out, _ = run_quiet(["claude", "auth", "status", "--json"], timeout=30, env=self.env(account))
        try:
            signed = json.loads(out).get("loggedIn")
            return signed if type(signed) is bool and (code == 0 or not signed) else None
        except (AttributeError, ValueError):
            return None

    def catalog(self, account):
        # Claude Code takes the family aliases and resolves them to the newest model itself.
        return ["opus", "sonnet", "haiku", "fable"]


class Grok(Provider):
    name, vendor, binary, backend, aliases = "grok", "xai", "grok", "grok", ("grok",)

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.mirror(account, Path(os.environ.get("GROK_HOME") or REAL_HOME / ".grok"), d)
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

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.own_home(account)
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
    name, vendor, binary, backend, aliases = "agy", "google", "agy", "agy", ("agy", "antigravity", "gemini-cli")
    free_probe = True

    def env(self, account):
        d = self.account_dir(account)
        if d is None:
            return None
        self.own_home(account)
        return home_env(d)

    def login_command(self, account):
        return ["agy"]

    def plan(self, account):
        """The tier agy's ACP server reports with a new session ("Google AI Pro"); the session is
        closed again at once and no prompt is sent."""
        import tempfile
        rpc = lambda i, m, p: {"jsonrpc": "2.0", "id": i, "method": m, "params": p}
        result = rpc_result(["agy", "acp"], self.env(account),
                            [rpc(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}}),
                             rpc(2, "session/new", {"cwd": tempfile.gettempdir(), "mcpServers": []})], 2, timeout=40,
                            after=lambda r: [rpc(3, "session/close", {"sessionId": r.get("sessionId")})]
                            if r and r.get("sessionId") else [])
        tier = (((result or {}).get("_meta") or {}).get("antigravity") or {}).get("tier") or {}
        return tier.get("name") or tier.get("id")

    def identity(self, account):
        """agy keeps the email nowhere but its CLI log ("authenticated successfully as ...")."""
        logs = (self.account_dir(account) or REAL_HOME) / ".gemini" / "antigravity-cli" / "log"
        files = sorted(logs.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True) if logs.is_dir() else []
        for f in files[:5]:
            found = re.findall(r"(?:authenticated successfully as|applyAuthResult: email=)\s*([^\s,]+@[^\s,]+)",
                               f.read_text(encoding="utf-8", errors="replace"))
            if found:
                return found[-1]
        return None

    def saved_login(self, account):
        """Read local credential presence, without preparing a home or contacting the provider."""
        home = self.account_dir(account) or REAL_HOME
        if (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_file():
            return True
        if sys.platform != "darwin":
            return None
        cmd = ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity"]
        if self.account_dir(account) is not None:
            cmd.append(str(home / KEYCHAIN))
        code, _, _ = run_quiet(cmd, timeout=3)
        return True if code == 0 else False if code == 44 else None

    def signed_in(self, account):
        saved = self.saved_login(account)
        if saved is not None:
            return saved
        return True if self.quota(account) else None

    def catalog(self, account):
        code, out, err = run_quiet(["agy", "models"], env=self.env(account))
        ids = [m.group(1) for m in re.finditer(r"^(\S+)\t", out, re.M)]
        if code or not ids or AUTH_RE.search(out + err):
            raise RuntimeError((out + err).strip() or "agy models failed")
        return ids

    def quota(self, account):
        """`agy -p /usage`: one line per bucket (pool, window, percent left, reset)."""
        code, out, _ = run_quiet(["agy", "-p", "/usage"], timeout=30, env=self.env(account))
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
            window = "weekly" if "week" in window else ("5h" if re.search(r"\b(5|five)[ _-]*(h(?:ours?)?)\b", window) else cols[1].strip())
            name = "Gemini" if pool.startswith("gemini") else ("Claude+GPT" if pool.startswith("claude") else cols[0].strip())
            row = _window(f"{name} {window}", scope, 100 - float(m.group(1)), reset)
            if row:
                rows.append(row)
        return rows or None

    def quota_scopes(self, model_id):
        """agy meters Gemini models in one pool and Claude/GPT models in another; a family can
        also have a quota of its own."""
        from .models import families_of
        pool = "pool:gemini" if model_id.startswith("gemini") else "pool:claude"
        return ["all", pool] + [f"family:{f}" for f in families_of(model_id)]


class RelayPlatform(Provider):
    """A platform whose tasks go through the Foreman relay (fm/relay_client.py) to receivers that
    serve it (`foreman watch <name>`), e.g. ChatGPT Dot. Defined by configuration alone:
    platforms.<name> with "kind": "relay" (and optionally "vendor", "aliases", "relay", the saved
    relay to use). Accounts and model IDs are what its receivers registered with the relay."""
    kind = "relay"
    live_catalog = True          # the relay's registry is the live truth: never served from the TTL cache
    binary = ""

    def __init__(self, config, name):
        self.name = self.backend = name
        super().__init__(config)
        self.vendor = self.settings.get("vendor") or ""
        self.aliases = tuple(dict.fromkeys((name, *(a.lower() for a in self.settings.get("aliases") or ()))))
        self.relay = self.settings.get("relay")
        self._seen = None        # (monotonic time, {account: row}, relay error), read at most once a second

    def _registry(self):
        if self._seen is None or time.monotonic() - self._seen[0] > 1:
            from . import relay_client
            try:
                rows, problem = {r["account"]: r for r in relay_client.registry(self.name, self.relay)}, None
            except (relay_client.RelayError, RuntimeError) as e:
                rows, problem = {}, str(e)
            self._seen = (time.monotonic(), rows, problem)
        return self._seen[1], self._seen[2]

    def registered_accounts(self):
        return list(self._registry()[0])

    def online(self, account):
        return bool(self._registry()[0].get(account, {}).get("online"))

    def offline_reason(self, account):
        """Why no task can be queued for this account (None: it can; it runs when a receiver is
        online, and waits in the relay until then)."""
        rows, problem = self._registry()
        if problem:
            return problem
        if account not in rows:
            return (f"no receiver has served {self.name}/{account} yet; on the receiving side run: "
                    f"foreman relay connect CREDENTIAL {self.name} {account}")
        return None

    def catalog(self, account):
        why = self.offline_reason(account)
        if why:
            raise RuntimeError(why)
        return list(self._registry()[0][account]["models"])

    def signed_in(self, account):
        return self.online(account)

    def installed(self):
        return True              # the relay client is part of Foreman

    def watch(self, accounts, models, timeout):
        from . import relay_client
        return relay_client.watch(self.name, accounts, models, timeout, self.relay,
                                  int(self.settings.get("watch_max_active", 8)))

    def new_conversation(self):
        return uuid.uuid4().hex

    def run_turn(self, account, conversation, model, effort, mode, task, timeout, say, background=False):
        """One turn through the relay: (kind, answer, error, view), see relay_client.run_turn."""
        from . import relay_client
        return relay_client.run_turn(self.name, account, conversation, model, effort, mode, task, timeout, say,
                                     background, self.relay)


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
        self.enabled = bool(self.settings.get("enabled", True))
        # Agent runs use the vendor's CLI on the key; one-shot calls go straight to the API.
        self.backend = {"openai": "codex", "anthropic": "claude", "gemini": "agy"}[self.api_kind]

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
    """Every platform (turned-off ones too, so a request naming one gets a clear answer) and API."""
    out = {}
    for cls in PLATFORMS:
        out[cls.name] = cls(config)
    for name, settings in (config.get("platforms") or {}).items():
        if isinstance(settings, dict) and settings.get("kind") == "relay" and name not in out:
            out[name] = RelayPlatform(config, name)
    for name in config.get("apis", {}):
        out[name] = Api(config, name)
    # "<vendor word>-api" (claude-api, gpt-api, grok-api) names that vendor's API, as "claude api"
    # does in a request: the first API of the vendor, unless an API is configured under that name.
    for word, vendor in models.VENDOR_WORDS.items():
        alias = f"{word}-api"
        api = next((p for p in out.values() if p.kind == "api" and p.vendor == vendor), None)
        if api and alias not in out and alias not in api.aliases:
            api.aliases += (alias,)
    # Extra names for a platform (config "aliases": {"claude": ["anthropic-cli"]}); the vendor words
    # (gpt, openai, anthropic, gemini...) already name each vendor's own platform.
    for name, words in (config.get("aliases") or {}).items():
        if name in out:
            out[name].aliases = tuple(dict.fromkeys(tuple(out[name].aliases) + tuple(w.lower() for w in words)))
    return out
