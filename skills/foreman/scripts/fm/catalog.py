"""Model lists per provider, through the status cache (TTL rule), and picking a model.

A list is read from the platform at most once per TTL; a model named but not in the cached list
refreshes it once (a new version may have come out). `foreman refresh` drops the cache.
"""
import re

from . import accounts, apis, models, providers, status, store


def catalog(config, provider, fresh=False):
    key = f"catalog|{provider.name}"
    if not fresh:
        hit = status.get(key)
        if hit is not None:
            return hit
    # The first account that answers (main may be signed out while others work).
    ids, errors = None, []
    for account, _ in accounts.accounts(config, provider):
        try:
            if provider.kind == "api":
                if not provider.key(account):
                    continue
                res = apis.call(provider, account, {"action": "models"}, timeout=60)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "model listing failed")
                ids = [i for i in res["text"].splitlines() if i]
            else:
                ids = provider.catalog(account)
            break
        except (RuntimeError, ValueError, OSError) as e:
            errors.append(f"{account}: {str(e)[:200]}")
    if ids is None:
        raise RuntimeError("; ".join(errors) or f"no {provider.name} account to list models with")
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


def agy_on_key(config, api, env, model, effort):
    """A Gemini API model as agy names it when agy runs on the key (effort in the id, stepping down
    where the model has no such effort): the API's gemini-4-neon at high -> gemini-4-neon-high."""
    key = f"catalog|{api.name}:agy"
    ids = status.get(key)
    if ids is None:
        code, out, err = providers.run_quiet(["agy", "models"], env=env, timeout=90)
        ids = [m.group(1) for m in re.finditer(r"^(\S+)\t", out, re.M)]
        if code or not ids:
            raise RuntimeError(f"agy on the {api.name} key lists no models: {(out + err).strip()[:200]}")
        ids = status.put(key, ids, config)
    family = sorted(models.families_of(model))[0]
    return models.resolve(ids, family, models.version_of(model), effort)


def pick(config, provider, family, version=None, effort=None, fast=False, exact=False):
    """(model id, effort it runs at). An exact id passes through; a family resolves to its newest
    version (or the asked one). A miss refreshes the list once before failing."""
    if exact:
        return family, effort
    if provider.name == "claude" and version:
        # Claude Code takes full ids: "opus 4.8" -> claude-opus-4-8 (its aliases are always the newest).
        return f"claude-{family.lower()}-{version.replace('.', '-')}", effort
    for fresh in (False, True):
        try:
            return models.resolve(catalog(config, provider, fresh=fresh), family, version, effort, fast)
        except LookupError:
            if fresh:
                raise
