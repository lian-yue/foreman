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


def catalog(config, provider, account=None, fresh=False):
    """An account's model ids (account None: the first account that answers, for listings)."""
    names = [account] if account else [n for n, _ in accounts.accounts(config, provider)]
    errors = []
    for name in names:
        key = f"catalog|{provider.name}/{name}"
        if not fresh:
            hit = status.get(key)
            if hit is not None:
                return hit
        try:
            ids = _read(provider, name)
        except (RuntimeError, ValueError, OSError) as e:
            errors.append(f"{name}: {str(e)[:200]}")
            continue
        _note_newer(provider, ids)
        return status.put(key, ids, config)
    raise RuntimeError("; ".join(errors) or f"no {provider.name} account to list models with")


def cached_ids(provider):
    """Every model id any account of this provider has listed (stale too): for reading requests."""
    out = set()
    for key, (ids, _) in status.entries(f"catalog|{provider.name}/"):
        out.update(ids or [])
    return sorted(out)


def _note_newer(provider, ids):
    """Remember the newest id of each family; report families whose newest changed."""
    newest = models.newest_by_family(ids, provider.vendor)
    def change(st):
        seen = st.setdefault("newest", {}).setdefault(provider.name, {})
        changed = {f: (seen.get(f), mid) for f, mid in newest.items() if seen.get(f) and seen.get(f) != mid}
        seen.update(newest)
        if changed:
            st.setdefault("newer_versions", []).extend(
                {"provider": provider.name, "family": f, "was": a, "now": b, "at": store.stamp(store.now())}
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
    for fresh in (False, True):
        try:
            return models.resolve(catalog(config, provider, account, fresh=fresh), family, version, effort, fast)
        except LookupError:
            if fresh:
                raise
