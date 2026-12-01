"""Model lists per provider, through the status cache (TTL rule), and picking a model.

A list is read from the platform at most once per TTL; a model named but not in the cached list
refreshes it once (a new version may have come out). `foreman refresh` drops the cache.
"""
from . import accounts, apis, models, status, store
from .providers import MAIN


def catalog(config, provider, fresh=False):
    key = f"catalog|{provider.name}"
    if not fresh:
        hit = status.get(key)
        if hit is not None:
            return hit
    account = next((n for n, _ in accounts.accounts(config, provider) if provider.signed_in(n)), MAIN) \
        if provider.kind == "api" else MAIN
    if provider.kind == "api":
        res = apis.call(provider, account, {"action": "models"}, timeout=60)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "model listing failed")
        ids = [i for i in res["text"].splitlines() if i]
    else:
        ids = provider.catalog(account)
    _note_newer(provider, ids)
    return status.put(key, ids, config)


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


def pick(config, provider, family, version=None, effort=None, fast=False, exact=False):
    """(model id, effort it runs at). An exact id passes through; a family resolves to its newest
    version (or the asked one). A miss refreshes the list once before failing."""
    if exact:
        return family, effort
    for fresh in (False, True):
        try:
            return models.resolve(catalog(config, provider, fresh=fresh), family, version, effort, fast)
        except LookupError:
            if fresh:
                raise
