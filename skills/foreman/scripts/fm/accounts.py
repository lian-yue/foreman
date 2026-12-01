"""Accounts of every provider: their order, who they are signed in as, and finding them by name.

config.json "accounts": {provider: {name: {"priority": n, "email": ..., "home": ..., "base_url": ...}}}.
A CLI platform always has "main" (its default sign-in). Lower priority is used first; the first
account is the default. Equal priorities share work (balanced per task).

The email is read from the platform when it keeps it locally (codex, claude, cursor) and stored as
the account's label; for platforms that don't (agy), the user gives it once. A request can name an
account by its name, its email or part of either ("agy c", "agy alex.smith"); every account it
matches may be used.
"""
import fnmatch
import re

from . import status, store
from .providers import MAIN


def accounts(config, provider):
    """[(name, record)] in the order they are tried: priority, then the order they were added."""
    recs = dict(config.get("accounts", {}).get(provider.name, {}))
    if provider.kind == "cli" and MAIN not in recs:
        recs = {MAIN: {}, **recs}
    if provider.kind == "api":
        keys = store.read_json(store.KEYS_FILE, {}).get(provider.name) or {}
        for name in keys:
            recs.setdefault(name, {})
    named = list(recs.items())
    return sorted(named, key=lambda kv: (kv[1].get("priority", named.index(kv) + 1), named.index(kv)))


def priority(config, provider, name):
    for i, (n, rec) in enumerate(accounts(config, provider)):
        if n == name:
            return rec.get("priority", i + 1)
    return None


def label(name, rec):
    return f"{name} ({rec['email']})" if rec.get("email") else name


DEFAULT_WORDS = ("main", "default", "默认", "主", "主账号", "默认账号")
_PHRASES = ((re.compile(r"(\S+?)\s*(?:开头|打头|起头)"), "{}*"), (re.compile(r"(\S+?)\s*(?:结尾|结束)"), "*{}"),
            (re.compile(r"(?:包含|含有)\s*(\S+)"), "*{}*"), (re.compile(r"\bstarts?\s+with\s+(\S+)", re.I), "{}*"),
            (re.compile(r"\bends?\s+with\s+(\S+)", re.I), "*{}"), (re.compile(r"\bcontains?\s+(\S+)", re.I), "*{}*"))


def patterns(text):
    """Account words from free text: plain words, globs (hi*, *abcd*, *dfg) and phrases anywhere in
    it ("hi 开头", "包含 abcd", "dfg 结尾", "starts with hi") turned into globs."""
    out = []
    for rx, fmt in _PHRASES:
        for m in rx.finditer(text):
            out.append(fmt.format(m.group(1).strip().lower()))
        text = rx.sub(" ", text)
    return out + [w.lower() for w in re.split(r"[\s,，;；]+", text) if w]


def _names_of(name, rec):
    """What an account can be called by, fuzzily: its folder name, email, the email's local part and
    its label (a user name or any name the user gave it). The default folder also answers to
    DEFAULT_WORDS, but only exactly."""
    email = (rec.get("email") or "").lower()
    names = [name.lower(), email, email.split("@")[0], (rec.get("label") or "").lower()]
    return [n for n in names if n]


def word_matches(word, name, rec):
    if name == MAIN and word in DEFAULT_WORDS:          # the default folder: by these words exactly
        return True
    names = _names_of(name, rec)
    if any(ch in word for ch in "*?["):
        return any(fnmatch.fnmatch(n, word) for n in names)
    if word in names:
        return True
    return len(word) >= 3 and any(word in n for n in names)          # part of a name or email


def match(config, provider, words):
    """The accounts of one provider that any of `words` names (see word_matches). All matches count."""
    return [name for name, rec in accounts(config, provider) if any(word_matches(w.lower(), name, rec) for w in words)]


def remember_identity(config, provider, name):
    """Read the account's email from the platform and store it as the label. Returns the email."""
    email = provider.identity(name)
    if email:
        def change(c):
            c.setdefault("accounts", {}).setdefault(provider.name, {}).setdefault(name, {})["email"] = email
        store.update_config(change)
    return email


def duplicates(config, provider):
    """Accounts that look like the same sign-in: same email, or (agy, no email) every quota bucket
    resetting at the same minute. [(a, b, why)]"""
    out, seen = [], {}
    for name, rec in accounts(config, provider):
        email = (rec.get("email") or "").lower()
        quota = status.get(f"quota|{provider.name}/{name}")
        marks = tuple(sorted((q["label"], q["reset"][:16]) for q in quota or [] if q.get("reset")))
        for other, (o_email, o_marks) in seen.items():
            if email and email == o_email:
                out.append((other, name, f"both signed in as {email}"))
            elif marks and marks == o_marks:
                out.append((other, name, "every quota bucket resets at the same minute"))
        seen[name] = (email, marks)
    return out
