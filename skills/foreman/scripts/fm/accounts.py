"""Accounts of every provider: their order, who they are signed in as, and finding them by name.

config.json "accounts": {provider: {name: {"priority": n, "email": ..., "home": ..., "base_url": ...}}}.
A CLI platform always has "main" (its default sign-in). Lower priority is used first; the first
account is the default. Equal priorities share work (balanced per task).

The email is read from the platform when it keeps it locally (codex, claude, cursor) and stored as
the account's label; for platforms that don't (agy), the user gives it once. A request can name an
account by its name, its email or part of either ("agy c", "agy alex.smith"); every account it
matches may be used.
"""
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


def match(config, provider, words):
    """The accounts a request names: a word equal to an account name or email, the email's local
    part, or (3+ characters) contained in either. Several matches are all usable."""
    found = []
    for name, rec in accounts(config, provider):
        email = (rec.get("email") or "").lower()
        local = email.split("@")[0]
        for w in words:
            w = w.lower()
            if w in (name, email, local) or (len(w) >= 3 and (w in email or (len(name) >= 3 and w in name))):
                found.append(name)
                break
    return found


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
