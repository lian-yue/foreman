"""Accounts of every provider: their order, who they are signed in as, and finding them by name.

config.json "accounts": {provider: {name: {"priority": n, "email": ..., "home": ..., "base_url": ...}}}.
A CLI platform always has "main" (its default sign-in). Lower priority is used first; the first
account is the default. Equal priorities share work (balanced per task).

The email is read from the platform when it keeps it locally (codex, claude, cursor) and stored as
the account's label; for platforms that don't (agy), the user gives it once. A request can name an
account by its name, its email or part of either ("agy c", "agy alex.smith"); every account it
matches may be used.
"""
import difflib
import fnmatch
import re

from . import status, store
from .providers import MAIN


def accounts(config, provider):
    """[(name, record)] in the order they are tried: priority, then the order they were added."""
    recs = dict(config.get("accounts", {}).get(provider.name, {}))
    if provider.kind != "api" and MAIN not in recs:
        recs = {MAIN: {}, **recs}
    if provider.kind == "relay":
        for name in provider.registered_accounts():   # accounts the relay's receivers registered
            recs.setdefault(name, {})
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


def shown(name):
    """How an account is shown: the unnamed default one as "default"."""
    return "default" if name == MAIN else name


def label(name, rec):
    return f"{shown(name)} ({rec['email']})" if rec.get("email") else shown(name)


# The default account is the platform's own unnamed setup (its default folders); stored as "main".
DEFAULT_WORDS = ("main", "default", "primary", "默认", "缺省", "主", "主要", "主账号", "默认账号", "默认目录", "主要的")
def patterns(text):
    """The words of free text that may name an account, in any language and any phrasing: runs of
    letters/digits/email characters (globs like hi* or *abcd* kept), and runs of other scripts
    (中文, 日本語...) as their own words. Words that name nothing ("大概", "那个", "like") simply
    match nothing, so no phrasing has to be known in advance."""
    return [w.lower() for w in re.findall(r"[A-Za-z0-9._%+@*?\[\]-]+|[^\sA-Za-z0-9._%+@*?\[\],，;；。、:：!！?？()（）\"'“”‘’-]+", text or "")]


def _names_of(name, rec):
    """What an account can be called by, fuzzily: its folder name, email, the email's local part and
    its label (a user name or any name the user gave it). The default folder also answers to
    DEFAULT_WORDS, but only exactly."""
    email = (rec.get("email") or "").lower()
    names = [name.lower(), email, email.split("@")[0], (rec.get("label") or "").lower()]
    return [n for n in names if n]


def word_matches(word, name, rec):
    """Whether one word names this account: exactly, by glob, as part of a name or email (2+
    characters: start, middle or end alike), a name written inside a longer non-Latin word, or
    close to one (3+ characters, a typo or two)."""
    if name == MAIN and (word in DEFAULT_WORDS or (not word.isascii() and any(
            len(d) >= 2 and not d.isascii() and d in word for d in DEFAULT_WORDS))):
        return True                                      # the default folder: by these words ("那个默认的")
    names = _names_of(name, rec)
    if any(ch in word for ch in "*?["):
        return any(fnmatch.fnmatch(n, word) for n in names)
    if word in names:
        return True
    if len(word) >= 2 and any(word in n for n in names):
        return True
    if not word.isascii() and any(len(n) >= 2 and n in word for n in names):
        return True
    return len(word) >= 3 and any(difflib.SequenceMatcher(None, word, n).ratio() >= 0.8
                                  for n in names if abs(len(n) - len(word)) <= 2)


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


def duplicates(config, provider, snapshot=None):
    """Accounts that look like the same sign-in: same email, or (agy, no email) every quota bucket
    resetting at the same minute. [(a, b, why)]"""
    out, seen = [], {}
    for name, rec in accounts(config, provider):
        email = (rec.get("email") or "").lower()
        key = f"quota|{provider.name}/{name}"
        quota = status.get(key) if snapshot is None else snapshot.get(key, {}).get("value")
        marks = tuple(sorted((q["label"], q["reset"][:16]) for q in quota or [] if q.get("reset")))
        for other, (o_email, o_marks) in seen.items():
            if email and email == o_email:
                out.append((other, name, f"both signed in as {email}"))
            elif marks and marks == o_marks:
                out.append((other, name, "every quota bucket resets at the same minute"))
        seen[name] = (email, marks)
    return out
