"""Model lists per account, through the status cache (TTL rule), and picking a model.

Accounts of one platform can see different models (one plan has no fable, another stops at 5.1),
so each account's list is cached on its own: read from the platform at most once per TTL (default
1 h), so a new version shows up within the TTL. A model named but missing from an account's cached
list refreshes that list once. A family without a version is always that account's newest.
`foreman refresh [who]` forgets the lists (all, or the accounts named).
"""
import re

from . import accounts, apis, models, providers, status, store


def _read(provider, account):
    if provider.kind == "api":
        if not provider.key(account):
            raise RuntimeError(f"no key for {provider.name}/{account}")
        res = apis.call(provider, account, {"action": "models"}, timeout=60)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "model listing failed")
        return [i for i in res["text"].splitlines() if i]
    return provider.catalog(account)


def _catalog(config, provider, account=None, fresh=False, signal=None):
    """An account's model ids (account None: the first account that answers, for listings)."""
    names = [account] if account else [n for n, _ in accounts.accounts(config, provider)]
    errors = []
    for name in names:
        if getattr(provider, "live_catalog", False):
            try:
                return name, provider.catalog(name), False
            except RuntimeError as e:
                errors.append(f"{name}: {str(e)[:300]}")
                continue
        key = f"catalog|{provider.name}/{name}"
        if not fresh and not signal:
            hit = status.get(key)
            if hit is not None:
                return name, hit, True
        with status.probe(key, force=fresh, signal=signal) as owner:
            if not owner:
                ids = status.get(key)
                if ids is not None:
                    return name, ids, False
                errors.append(f"{name}: catalog temporarily unavailable")
                continue
            if signal and signal.startswith("model-unavailable:"):
                status.expire("windows|" + provider.name + "/" + name, key + ":agy")
            try:
                ids = _read(provider, name)
            except (RuntimeError, ValueError, OSError) as e:
                errors.append(f"{name}: {str(e)[:200]}")
                continue
            _note_newer(provider, name, ids)
            return name, status.put(key, ids, config), False
    raise RuntimeError("; ".join(errors) or f"no {provider.name} account to list models with")


def catalog(config, provider, account=None, fresh=False, *, signal=None):
    return _catalog(config, provider, account, fresh, signal)[1]


def cached_ids(provider):
    """Every model id in a still-valid catalog for this provider."""
    out = set()
    for key, (ids, valid) in status.entries(f"catalog|{provider.name}/"):
        if valid and not key.endswith(":agy"):
            out.update(ids or [])
    return sorted(out)


def _note_newer(provider, account, ids):
    """Remember the newest id of each family; report families whose newest changed."""
    newest = models.newest_by_family(ids, provider.vendor)
    def change(st):
        seen = st.setdefault("newest", {}).setdefault(f"{provider.name}/{account}", {})
        changed = {f: (seen.get(f), mid) for f, mid in newest.items() if seen.get(f) and seen.get(f) != mid}
        seen.update(newest)
        if changed:
            st.setdefault("newer_versions", []).extend(
                {"provider": provider.name, "account": account, "family": f, "was": a, "now": b, "at": store.stamp(store.now())}
                for f, (a, b) in changed.items())
    store.update_state(change)


def agy_on_key(config, api, env, model, effort, account="main"):
    """A Gemini API model as agy names it when agy runs on the key (effort in the id, stepping down
    where the model has no such effort): the API's gemini-4-neon at high -> gemini-4-neon-high."""
    key = f"catalog|{api.name}/{account}:agy"
    ids = status.get(key)
    if ids is None:
        code, out, err = providers.run_quiet(["agy", "models"], env=env, timeout=90)
        ids = [m.group(1) for m in re.finditer(r"^(\S+)\t", out, re.M)]
        if code or not ids:
            raise RuntimeError(f"agy on the {api.name} key lists no models: {(out + err).strip()[:200]}")
        ids = status.put(key, ids, config)
    family = sorted(models.families_of(model))[0]
    return models.resolve(ids, family, models.version_of(model), effort)


def pick(config, provider, family, version=None, effort=None, fast=False, exact=False, account=None):
    """(model id, effort it runs at) on this account. An exact id passes through; a family resolves
    to the newest version the account has (or the asked one). A miss refreshes the list once."""
    if exact:
        return family, effort
    if provider.name == "claude" and version:
        # Claude Code takes full ids: "opus 4.8" -> claude-opus-4-8 (its aliases are always the newest).
        return f"claude-{family.lower()}-{version.replace('.', '-')}", effort
    name, ids, cached = _catalog(config, provider, account)
    try:
        return models.resolve(ids, family, version, effort, fast)
    except LookupError:
        miss = f"catalog-miss|{provider.name}/{name}|{family}|{version}|{effort}|{fast}"
        if not cached:
            status.put(miss, True, config)
            raise
        if status.get(miss):
            raise
    ids = catalog(config, provider, name, fresh=True)
    try:
        return models.resolve(ids, family, version, effort, fast)
    except LookupError:
        status.put(miss, True, config)
        raise
