"""The status cache: model lists, quota, sign-in state and cooldowns, one TTL rule for all.

Every entry is stored with the time it must be checked again:
    expires = min(checked + TTL, earliest known reset + 1 minute)
Until then foreman uses the entry as it is and makes no request at all. After it, the next use
checks for real (a cheap probe where the platform has one, otherwise the task itself is allowed
to try) and stores the new result the same way. So a cooldown whose reset is days away is still
looked at once per TTL: quotas do come back early.

The cache only holds what can be found again; losing it means checking again, nothing more.
"""
import hashlib
import json
import time
from contextlib import contextmanager
from datetime import timedelta

from . import store

RESET_GRACE = timedelta(minutes=1)
MAX_TTL = timedelta(hours=1)


def ttl(config):
    return timedelta(minutes=min(MAX_TTL.total_seconds() / 60, float(config.get("cache_ttl_minutes", 60))))


def fresh(entry):
    """Respect the current maximum even for entries written under an older, longer TTL."""
    checked = store.parse_time(entry.get("checked"))
    expires = store.parse_time(entry.get("expires"))
    return bool(checked and expires and store.now() < min(checked + MAX_TTL, expires))


def expiry(config, resets=(), *, checked=None):
    """When an entry checked now must be checked again: TTL, or a reset (+1 min) that comes sooner."""
    at = checked or store.now()
    soon = [r + RESET_GRACE for r in resets if r and r + RESET_GRACE > at]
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
    valid = fresh(entry)
    if include_stale:
        return entry["value"], valid
    return entry["value"] if valid else None


def entries(prefix):
    """[(key, (value, fresh?))] of every entry whose key starts with prefix."""
    out = []
    for key, entry in _load().items():
        if key.startswith(prefix):
            out.append((key, (entry["value"], fresh(entry))))
    return out


def put(key, value, config, resets=(), *, checked=None):
    measured = checked or store.now()
    entry = {"value": value, "checked": store.stamp(measured), "expires": store.stamp(expiry(config, resets, checked=measured))}
    def change(cache):
        previous = cache.get(key, {}).get("checked")
        if checked is None or not previous or store.parse_time(previous) <= measured:
            cache[key] = entry
    store.update_json(store.CACHE_FILE, change)
    return value


def remove(key):
    """Forget one entry outright."""
    store.update_json(store.CACHE_FILE, lambda c: c.pop(key, None))


def expire(*keys):
    """Keep the last observation for offline display, but recheck these keys on their next use."""
    def change(cache):
        now = store.stamp(store.now())
        for key in keys:
            if key in cache:
                cache[key]["expires"] = now
    store.update_json(store.CACHE_FILE, change)


def account_change(target, *, forget=False, keep_cooldowns=False):
    """Invalidate identity-dependent observations for one exact provider/account."""
    keys = {field + "|" + target for field in ("login", "plan", "quota", "catalog", "windows")}
    keys.add("catalog|" + target + ":agy")
    def change(cache):
        for k in list(cache):
            if k in keys or k.startswith(("catalog-miss|" + target + "|", "cooldown|" + target + "|")):
                if k.startswith("cooldown|") and keep_cooldowns:
                    cache[k]["expires"] = store.stamp(store.now())
                elif forget or k.startswith(("catalog-miss|", "cooldown|")):
                    del cache[k]
                else:
                    cache[k]["expires"] = store.stamp(store.now())
    store.update_json(store.CACHE_FILE, change)


def config_changed(before, after):
    """A changed account home or endpoint identifies different metadata; cosmetic changes do not."""
    cached = snapshot()
    targets = {key.split("|", 1)[1] for key in cached if key.split("|", 1)[0] in
               ("login", "plan", "quota", "windows", "catalog") and "/" in key and not key.endswith(":agy")}
    for target in targets:
        provider, account = target.split("/", 1)
        def identity(config):
            rec = config.get("accounts", {}).get(provider, {}).get(account, {})
            api = config.get("apis", {}).get(provider, {})
            return rec.get("home"), rec.get("base_url") or api.get("base_url"), api.get("kind"), api.get("vendor")
        if identity(before) != identity(after):
            account_change(target, forget=True)
            continue
        first = before.get("accounts", {}).get(provider, {}).get(account, {})
        second = after.get("accounts", {}).get(provider, {}).get(account, {})
        if first.get("plan") != second.get("plan"):
            expire("plan|" + target, "quota|" + target, "catalog|" + target, "windows|" + target)
    if ttl(after) < ttl(before):
        def shorten(entries):
            for entry in entries.values():
                if entry.get("checked") and entry.get("expires"):
                    end = min(store.parse_time(entry["expires"]), store.parse_time(entry["checked"]) + ttl(after))
                    entry["expires"] = store.stamp(end)
        store.update_json(store.CACHE_FILE, shorten)


def quota_activity(config, target, tokens):
    """Accumulate actual work, invalidating only when both elapsed time and usage justify a probe."""
    limits = config["quota_recheck"]
    if any(type(limits[k]) not in (int, float) or limits[k] <= 0 for k in ("min_minutes", "tokens", "turns")):
        raise ValueError("quota_recheck activity thresholds must be positive")
    key = "quota|" + target
    with store.locked():
        cache = _load()
        entry = cache.get(key)
        if not entry or not fresh(entry):
            return True
        entry["turns_since_probe"] = entry.get("turns_since_probe", 0) + 1
        entry["tokens_since_probe"] = entry.get("tokens_since_probe", 0) + tokens
        old_enough = store.now() >= store.parse_time(entry["checked"]) + timedelta(minutes=limits["min_minutes"])
        busy = entry["turns_since_probe"] >= limits["turns"] or entry["tokens_since_probe"] >= limits["tokens"]
        if old_enough and busy:
            entry["expires"] = store.stamp(store.now())
        store.write_atomic(store.CACHE_FILE, json.dumps(cache, ensure_ascii=False))
        return old_enough and busy


@contextmanager
def probe(key, *, force=False, signal=None, retry_seconds=30):
    """Share one metadata request per key, with a brief backoff after failure or the same signal."""
    from . import parallel
    root = store.CACHE_FILE.parent / "probes"
    root.mkdir(parents=True, exist_ok=True)
    path = root / hashlib.sha256(key.encode()).hexdigest()
    with path.open("a+b") as lock:
        waited = False
        end = time.monotonic() + parallel.timeout(30)
        while not store.lock_file(lock, blocking=False):
            if time.monotonic() >= end:
                yield False
                return
            waited = True
            time.sleep(0.05)
        cached = get(key)
        lock.seek(0)
        try:
            previous = json.loads(lock.read() or b"{}")
        except ValueError:
            previous = {}
        recent = (store.now().timestamp() - previous.get("at", 0)) < retry_seconds
        if waited or (not force and not signal and cached is not None) or (
                not force and recent and (signal == previous.get("signal") if signal else not previous.get("success"))):
            yield False
            return
        if signal or force:
            expire(key)
        lock.seek(0)
        lock.truncate()
        attempt = {"at":store.now().timestamp(), "signal":signal, "success":False}
        lock.write(json.dumps(attempt).encode())
        lock.flush()
        yield True
        if get(key) is not None:
            attempt["success"] = True
            lock.seek(0)
            lock.truncate()
            lock.write(json.dumps(attempt).encode())


def measured(key, config, fetch, *, force=False):
    """Read through one metadata key; an unavailable measurement stays unknown."""
    if not force:
        hit = get(key)
        if hit is not None:
            return hit
    with probe(key, force=force) as owner:
        if owner:
            value = fetch()
            if value is not None:
                return put(key, value, config)
            return None
        return get(key)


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


def set_cooldown(config, target_key, scope, until, reason, *, observed=False):
    """Out of quota: unusable until `until` (the reset + 1 min, or the default hours), but
    checked again by the TTL rule in case it comes back sooner."""
    key = cooldown_key(target_key, scope)
    value = {"until": store.stamp(until), "reason": reason, "set": store.stamp(store.now()), "observed": observed}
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
        due = not fresh(entry)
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
