"""Free text -> which provider, account(s), model family/version and effort; or "your own subagent".

Rules:
  - A platform's own models need no platform name: "sol" -> codex, "opus" -> claude, "neon" ->
    agy, "grok" -> grok. A model another platform serves needs the platform: "cursor grok",
    "agy opus". A vendor word works like its platform ("gemini opus" = agy opus).
  - "api" means that vendor's API: "openai api", "anthropic api opus 高", "gemini api carbon".
  - Accounts by name or email, fuzzy: "agy c", "agy alex.smith". All matches are usable.
  - Self: when the request names the platform this tool is running inside ("claude opus" while in
    Claude Code, "sol" while in Codex), or says "own subagent / 自己", the caller uses its own
    subagent; foreman never starts its own host. Only the platform counts: "cursor opus" in Claude
    Code is Cursor's Opus, a third-party run.
"""
import os
import re

from . import accounts, models, parallel
from .providers import MAIN

# English effort words only as whole words (an account "highland" or "max2" is not an effort).
XHIGH_RE = re.compile(r"超高|极高|特高|最高|超强|(?<![a-z0-9])(extra[\s_-]*high|x[\s_-]?high|very[\s_-]*high|max(imum)?|ultra)(?![a-z0-9])", re.I)
HIGH_RE = re.compile(r"高|(?<![a-z0-9])high(?![a-z0-9])", re.I)
MEDIUM_RE = re.compile(r"中|低|(?<![a-z0-9])(medium|med|low)(?![a-z0-9])", re.I)   # low is never run: it becomes medium
API_RE = re.compile(r"(?<![a-z])api(?![a-z])|接口", re.I)
FAST_RE = re.compile(r"(?<![a-z])fast(?![a-z])|快速|极速", re.I)
SELF_RE = re.compile(r"自己|本体|own\s*(sub)?agent|yourself|(?<![a-z])self(?![a-z])|subagent|子代理|子\s*agent", re.I)
DEFAULT_ACCOUNT_RE = re.compile(r"默认账号|默认帐号|default\s*account")
# Variables each host CLI sets for the commands it runs. They are inherited down the process tree
# (codex started from Claude Code sees CLAUDECODE too), so the parent-process chain decides first.
HOST_ENV = (("CURSOR_AGENT", "cursor"), ("ANTIGRAVITY_CONVERSATION_ID", "agy"), ("ANTIGRAVITY_LS_ADDRESS", "agy"),
            ("CODEX_THREAD_ID", "codex"), ("CODEX_SANDBOX", "codex"), ("GROK_AGENT", "grok"), ("CLAUDECODE", "claude"))
HOST_COMMAND_RE = (("cursor", re.compile(r"(^|/)cursor-agent\b|cursor-agent/")),
                   ("agy", re.compile(r"(^|/)agy(\s|$)|antigravity", re.I)),
                   ("codex", re.compile(r"(^|/)codex(\s|$)")),
                   ("grok", re.compile(r"(^|/)grok(\s|$)")),
                   ("claude", re.compile(r"(^|/)claude(\s|$)|claude-code|Claude\.app", re.I)))


def _ancestor_host():
    """The nearest ancestor process that is a known agent CLI (POSIX `ps`), or None."""
    if os.name == "nt":
        return None
    import subprocess
    pid = os.getppid()
    for _ in range(25):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return None
        if not out:
            return None
        ppid, _, command = out.partition(" ")
        exe = command.split()[0] if command.split() else ""
        for name, pat in HOST_COMMAND_RE:
            if pat.search(exe) or (name == "cursor" and pat.search(command)):
                return name
        if not ppid.strip().isdigit() or int(ppid) <= 1:
            return None
        pid = int(ppid)
    return None


def host_platform():
    """The platform foreman is running inside: FOREMAN_HOST, else the nearest agent CLI among the
    parent processes, else the host's own variables."""
    if os.environ.get("FOREMAN_HOST"):
        return os.environ["FOREMAN_HOST"]
    return _ancestor_host() or next((p for var, p in HOST_ENV if os.environ.get(var)), None)


def host_email(config, providers, host):
    """The email the host is signed in as (desktop app or CLI alike): the host's own variable
    when it sets one, else its main account's."""
    email = os.environ.get("CLAUDE_CODE_USER_EMAIL") if host == "claude" else None
    if not email and providers is None:
        from .providers import all_providers
        providers = all_providers(config)
    if not email and host in providers:
        p = providers[host]
        email = (config.get("accounts", {}).get(host, {}).get(MAIN, {}) or {}).get("email") or p.identity(MAIN)
    return (email or "").lower() or None


def is_self(config, providers, provider_name, account, host=None):
    """Whether this account of this platform is the host itself: the host platform and either its
    main account or an account signed in as the same email. Self is never run through foreman."""
    host = host if host is not None else host_platform()
    if not host or provider_name != host:
        return False
    if account == MAIN:
        return True
    email = (config.get("accounts", {}).get(provider_name, {}).get(account, {}) or {}).get("email")
    return bool(email) and email.lower() == host_email(config, providers, host)


def native_platform(providers, vendor):
    return next((p.name for p in providers.values() if p.kind == "cli" and p.vendor == vendor), None)


def _config_for(providers):
    return next(iter(providers.values())).config


def _live_named(providers, text):
    """Platforms with a live catalog (a relay platform: its relay) that the text names; only these are asked."""
    return {p.name for p in providers.values() if getattr(p, "live_catalog", False)
            and any(re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", text) for a in p.aliases)}


def _family_vendors(providers, live=()):
    """Discover families from fresh per-account catalogs, refreshing expired observations in parallel.
    A platform with a live catalog (a relay platform) is asked only when it is in `live`."""
    from .catalog import catalog
    from . import status
    config = _config_for(providers)
    out, cached, lists, pending = {}, status.snapshot(), [], []
    for p in providers.values():
        if getattr(p, "live_catalog", False) and p.name not in live:
            continue
        current, expired = [], []
        for name, _ in accounts.accounts(config, p):
            entry = cached.get(f"catalog|{p.name}/{name}")
            if entry and status.fresh(entry):
                current.extend(entry["value"])
            elif entry:
                expired.append(name)
        lists.append((p, current))
        if p.enabled and (p.kind == "api" or p.installed()):
            if expired:
                pending.extend((p, name) for name in expired)
            elif not current:
                pending.append((p, None))
    def fetch(item):
        p, name = item
        try:
            return p, catalog(config, p, name)
        except (RuntimeError, ValueError, OSError):
            return p, []
    if pending:
        lists.extend(parallel.batch(pending, fetch, parallel.limits(config)["models"]))
    for p, ids in lists:
        for mid in ids:
            # An exact id names itself, so a request can pin it ("dot gpt-6.2-astra").
            for fam in models.families_of(mid) | {mid.lower()}:
                out.setdefault(fam, set()).add(models.vendor_of(mid, p.vendor))
    return out


def family_words(providers):
    """Model family words known from the cached catalogs (neon, carbon, sol, opus...)."""
    return [f for f in _family_vendors(providers) if f not in models.VENDOR_WORDS]


def parse(text, config, providers):
    raw, t = text, text.lower()
    live = _live_named(providers, t)
    fam_vendors = _family_vendors(providers, live)
    # Exact catalog ids first: words inside an id ("-high", "-api") belong to the id, not to the request.
    exact = [w for w in re.findall(r"[a-z0-9][a-z0-9._%+@:\[\]-]*", t) if "-" in w and w in fam_vendors]
    for w in exact:
        t = re.sub(rf"(?<![a-z0-9._:\[\]-]){re.escape(w)}(?![a-z0-9._:\[\]-])", " ", t)
    effort = None
    if XHIGH_RE.search(t):
        effort, t = "xhigh", XHIGH_RE.sub(" ", t)
    elif HIGH_RE.search(t):
        effort = "high"
    elif MEDIUM_RE.search(t):
        effort = "medium"
    t = MEDIUM_RE.sub(" ", HIGH_RE.sub(" ", t))
    # "grok4.7" / "sol6.1" / "6.1sol" carry a version; "work2" (an account) does not.
    known = set(fam_vendors) | set(models.VENDOR_WORDS)
    words = []
    for w in re.findall(r"[a-z0-9][a-z0-9._%+@-]*", t):
        m = re.fullmatch(r"([a-z]+)(\d+(?:\.\d+)*)", w) or re.fullmatch(r"(\d+(?:\.\d+)*)([a-z]+)", w)
        words += [x for x in m.groups()] if m and (m.group(1) in known or m.group(2) in known) else [w]
    versions = [w for w in words if re.fullmatch(r"\d+(\.\d+)*", w)]
    wants_api = bool(API_RE.search(t))
    host = host_platform()
    spec = {"input": raw, "provider": None, "api": wants_api, "family": None, "version": versions[0] if versions else None,
            "effort": effort, "fast": bool(FAST_RE.search(t)), "accounts": [], "self": False, "host": host,
            "error": None}

    if SELF_RE.search(raw):
        spec.update(self=True, provider=host)
        return spec

    platform_words = {a: p.name for p in providers.values() if p.kind != "api" for a in p.aliases}
    api_names = {a: p.name for p in providers.values() if p.kind == "api" for a in p.aliases}
    used = set(versions) | set(exact)

    # Words that name only a platform (codex, agy, cursor, dot) choose it outright. Words that are a
    # platform and a vendor at once (claude, grok) and vendor words (gpt, gemini) choose that
    # vendor's own platform, unless a platform-only word is there ("cursor grok": Cursor's grok,
    # "gpt dot": Dot). The first platform-only word chooses; a later one is never a model family and
    # may only name an account of the chosen platform ("codex dot": Codex's account "dot").
    only_words = [w for w in words if w in platform_words and w not in models.VENDOR_WORDS]
    platform_only = [platform_words[w] for w in only_words]
    later_platform_words = set(only_words[1:]) - set(only_words[:1])
    vendors = [models.VENDOR_WORDS[w] for w in words if w in models.VENDOR_WORDS]
    used |= set(only_words)
    fam_words = [w for w in words if w in fam_vendors and w not in used]
    # Every family word counts: "astra mini" asks for the model that is both, never plain astra.
    named = list(dict.fromkeys(w for w in fam_words if w not in models.VENDOR_WORDS))
    lead = named[0] if named else (fam_words[0] if fam_words else None)
    family = exact[0] if exact else (" ".join(named) if named else lead)
    used |= set(fam_words) | {w for w in words if w in models.VENDOR_WORDS}
    family_vendor = None
    if family:
        fv = fam_vendors[exact[0] if exact else lead]
        family_vendor = next(iter(fv)) if len(fv) == 1 else next((v for v in vendors if v in fv), sorted(fv)[0])

    if wants_api:
        named = [api_names[w] for w in words if w in api_names and w != "api"]
        vendor = (vendors or [family_vendor])[0]
        provider = named[0] if named else next((p.name for p in providers.values()
                                                if p.kind == "api" and p.vendor == vendor), None)
    elif platform_only:
        provider = platform_only[0]
    elif vendors:
        provider = native_platform(providers, vendors[0])          # "gemini opus" = agy's opus
    elif family_vendor:
        provider = native_platform(providers, family_vendor)
    else:
        provider = None
    spec["provider"] = provider
    spec["family"] = family

    # Accounts: remaining words that match an account of the provider (or of exactly one provider).
    effort_words = {"low", "medium", "med", "high", "xhigh", "max", "ultra", "fast", "api", "高", "中", "低", "超高", "极高", "最高"}
    rest = [w for w in accounts.patterns(raw) if (w not in used or w in later_platform_words) and w not in effort_words
            and not re.fullmatch(r"\d+(\.\d+)*", w)]                   # any language, any phrasing
    if provider and provider in providers:
        if DEFAULT_ACCOUNT_RE.search(raw):
            spec["accounts"] = [accounts.accounts(config, providers[provider])[0][0]]
        else:
            spec["accounts"] = accounts.match(config, providers[provider], rest)
    elif rest:
        hits = {p.name: accounts.match(config, p, rest) for p in providers.values()
                if not getattr(p, "live_catalog", False) or p.name in live}
        hits = {k: v for k, v in hits.items() if v and v != [MAIN]}
        if len(hits) == 1:
            spec["provider"], spec["accounts"] = next(iter(hits.items()))
    if provider and not wants_api and provider == host:
        # The host's platform: self unless the request names another account of it.
        others = [a for a in spec["accounts"] if not is_self(config, providers, provider, a, host)]
        if others:
            spec["accounts"] = others
        else:
            spec["self"], spec["accounts"] = True, []
    return spec


def select(text, config, providers):
    """Which accounts a few words name, for status / usage / pause / clear: [(provider, account)].
    Three fields, each enough on its own and combinable: the platform (with "api" for its API),
    the account's folder name (the unnamed default one answers to default / main / 默认 / nothing),
    and the platform account itself (email, its local part, a user name or label; fuzzy, globs and
    "X 开头 / 包含 X / X 结尾"). No words at all: every account."""
    low = (text or "").lower()
    # "agy/c": that platform's account, exactly.
    exact = []
    for prov, acct in re.findall(r"([a-z0-9][a-z0-9-]*)/([^\s/,，]+)", low):
        p = providers.get(prov) or next((x for x in providers.values() if prov in x.aliases), None)
        if p:
            names = [n for n, _ in accounts.accounts(config, p)]
            hit = acct if acct in names else (MAIN if acct in accounts.DEFAULT_WORDS else None)
            exact += [(p.name, hit)] if hit else [(p.name, n) for n in accounts.match(config, p, [acct])]
    if exact:
        low = re.sub(r"[a-z0-9][a-z0-9-]*/[^\s/,，]+", " ", low)
        text = low
        if not low.strip():
            return exact
    wants_api = bool(API_RE.search(low))
    words = re.findall(r"[^\s,，]+", low)
    platform_words = {a: p.name for p in providers.values() if p.kind != "api" for a in p.aliases}
    api_names = {a: p.name for p in providers.values() if p.kind == "api" for a in p.aliases if a != "api"}
    chosen, used = set(), set()
    for w in words:
        if wants_api and (w in api_names or w in models.VENDOR_WORDS):
            vendor = models.VENDOR_WORDS.get(w)
            chosen |= {api_names[w]} if w in api_names else {p.name for p in providers.values()
                                                               if p.kind == "api" and p.vendor == vendor}
            used.add(w)
        elif not wants_api and w in platform_words:
            # A later platform word that names an account of a platform already chosen is that
            # account ("codex dot": Codex's account dot); otherwise it adds its platform.
            if not any(accounts.match(config, providers[c], [w]) for c in chosen if c in providers):
                chosen.add(platform_words[w])
                used.add(w)
        elif not wants_api and w in models.VENDOR_WORDS:
            native = native_platform(providers, models.VENDOR_WORDS[w])
            if native:
                chosen.add(native)
                used.add(w)
    if wants_api and not chosen:
        chosen = {p.name for p in providers.values() if p.kind == "api"}
    rest = " ".join(w for w in re.findall(r"[^\s]+", text or "") if w.lower() not in used
                    and not API_RE.fullmatch(w.lower()))
    pats = accounts.patterns(rest) if rest.strip() else []
    out = []
    for p in providers.values():
        if chosen and p.name not in chosen:
            continue
        if not chosen and getattr(p, "live_catalog", False):
            continue                     # a live registry (a relay platform) is asked only when named
        names = accounts.match(config, p, pats) if pats else [n for n, _ in accounts.accounts(config, p)]
        out += [(p.name, n) for n in names]
    return exact + [x for x in out if x not in exact]

