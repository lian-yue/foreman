"""The status cache: model lists, quota, sign-in state and cooldowns, one TTL rule for all.

Every entry is stored with the time it must be checked again:
    expires = min(checked + TTL, earliest known reset + 1 minute)
Until then foreman uses the entry as it is and makes no request at all. After it, the next use
checks for real (a cheap probe where the platform has one, otherwise the task itself is allowed
to try) and stores the new result the same way. So a cooldown whose reset is days away is still
looked at once per TTL: quotas do come back early.

The cache only holds what can be found again; losing it means checking again, nothing more.
"""
import json
from datetime import timedelta

from . import store

RESET_GRACE = timedelta(minutes=1)


def ttl(config):
    return timedelta(minutes=float(config.get("cache_ttl_minutes", 60)))


def expiry(config, resets=()):
    """When an entry checked now must be checked again: TTL, or a reset (+1 min) that comes sooner."""
    at = store.now()
    soon = [r + RESET_GRACE for r in resets if r and r > at]
    return min([at + ttl(config)] + soon)


def _load():
    return store.read_json(store.CACHE_FILE, {})


def snapshot():
    """One local view for an entire account listing, including stale measurements."""
    return _load()


def get(key, include_stale=False):
    """The cached value, or None once it has expired (with include_stale: (value, fresh?))."""
    entry = _load().get(key)
    if not entry:
        return (None, False) if include_stale else None
    fresh = store.parse_time(entry["expires"]) > store.now()
    if include_stale:
        return entry["value"], fresh
    return entry["value"] if fresh else None


def entries(prefix):
    """[(key, (value, fresh?))] of every entry whose key starts with prefix."""
    out = []
    for key, entry in _load().items():
        if key.startswith(prefix):
            out.append((key, (entry["value"], store.parse_time(entry["expires"]) > store.now())))
    return out


def put(key, value, config, resets=()):
    entry = {"value": value, "checked": store.stamp(store.now()), "expires": store.stamp(expiry(config, resets))}
    store.update_json(store.CACHE_FILE, lambda c: c.__setitem__(key, entry))
    return value


def remove(key):
    """Forget one entry outright."""
    store.update_json(store.CACHE_FILE, lambda c: c.pop(key, None))


def drop(prefix=""):
    """Forget entries whose key starts with prefix (all with ""): `foreman refresh`. Cooldowns are
    not forgotten but made due for their check, so an account known to be out of quota is checked
    (where a free probe exists) rather than blindly given a task."""
    def change(c):
        for k in [k for k in c if k.startswith(prefix)]:
            if k.startswith("cooldown|"):
                c[k]["expires"] = store.stamp(store.now())
            else:
                c.pop(k)
    store.update_json(store.CACHE_FILE, change)


# ---------------------------------------------------------------- cooldowns

def cooldown_key(target_key, scope="all"):
    """A cooldown stops one account of one provider, for everything (scope 'all'), one shared
    pool ('pool:gemini') or one model family ('family:argon')."""
    return f"cooldown|{target_key}|{scope}"


def set_cooldown(config, target_key, scope, until, reason):
    """Out of quota: unusable until `until` (the reset + 1 min, or the default hours), but
    checked again by the TTL rule in case it comes back sooner."""
    key = cooldown_key(target_key, scope)
    value = {"until": store.stamp(until), "reason": reason, "set": store.stamp(store.now())}
    entry = {"value": value, "checked": store.stamp(store.now()), "expires": store.stamp(expiry(config, [until - RESET_GRACE]))}
    store.update_json(store.CACHE_FILE, lambda c: c.__setitem__(key, entry))


def cooldowns(target_key, snapshot=None):
    """[(scope, value, due_for_check)] for one account of a provider, live ones only."""
    out = []
    for key, entry in (_load() if snapshot is None else snapshot).items():
        if not key.startswith(f"cooldown|{target_key}|"):
            continue
        value = entry["value"]
        if store.parse_time(value["until"]) <= store.now():
            continue                                  # reset has passed: usable again
        due = store.parse_time(entry["expires"]) <= store.now()
        out.append((key.split("|", 2)[2], value, due))
    return out


def clear_cooldowns(target):
    """Lift cooldowns of one account ("agy/c") or of every account of a provider ("agy")."""
    def change(c):
        for k in list(c):
            if k.startswith("cooldown|"):
                key = k.split("|")[1]
                if key == target or key.split("/")[0] == target:
                    c.pop(k)
    store.update_json(store.CACHE_FILE, change)


def dump():
    return json.dumps(_load(), indent=1, ensure_ascii=False)
