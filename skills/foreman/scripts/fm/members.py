"""Member entries: one way to name "who" everywhere (tiers, panels, juries, supervision).

An entry is {"model": ..., "platform"?: ..., "version"?: ..., "effort"?: ..., "priority"?: ...}; only
the model is required. Without a platform it runs where the model is native (sonnet/opus -> claude,
sol/astra -> codex, neon/carbon/hydrogen -> agy); other platforms that also serve the model are
used after every native entry of the same priority and before the next priority (their third-party
quota is usually small), balanced among themselves. With a platform, only that platform. The
version is normally left out: the newest in each account's model list.
"""
from dataclasses import dataclass

from . import models


@dataclass
class Seat:
    """One place a member entry can run: a platform with a model family."""
    provider: object
    model: str
    effort: str
    version: str = None
    priority: int = 1
    native: bool = True

    @property
    def rank(self):
        return (self.priority, 0 if self.native else 1)

    def words(self):
        """The request words naming it (for a nested `foreman run --use`)."""
        parts = [self.provider.aliases[0] if self.provider.kind == "api" else self.provider.name, self.model]
        if self.provider.kind == "api":
            parts.insert(1, "api")
        if self.version:
            parts.append(self.version)
        parts.append(self.effort)
        return " ".join(parts)

    def label(self):
        return f"{self.provider.name} {self.model}{' ' + self.version if self.version else ''} {self.effort}"


def lookup(providers, name):
    name = (name or "").lower()
    return providers.get(name) or next((p for p in providers.values() if name in p.aliases), None)


def _serving(providers):
    """{family: {provider name}} from the cached model lists (stale is fine for this)."""
    from .catalog import cached_ids
    out = {}
    for p in providers.values():
        if p.kind != "cli" or not p.enabled:
            continue
        for mid in cached_ids(p):
            for fam in models.families_of(mid):
                out.setdefault(fam, set()).add(p.name)
    return out


def expand(config, providers, entry, effort_default="high"):
    """Every seat an entry can run on, native first. Unknown platform or model -> []."""
    from .request import _family_vendors, native_platform
    model = str(entry["model"]).lower()
    effort = entry.get("effort") or effort_default
    prio = int(entry.get("priority", 1))
    version = entry.get("version")
    if entry.get("platform"):
        p = lookup(providers, entry["platform"])
        return [Seat(p, model, effort, version, prio, True)] if p else []
    vendors = _family_vendors(providers).get(model) or set()
    natives = [n for n in (native_platform(providers, v) for v in sorted(vendors)) if n]
    others = sorted(_serving(providers).get(model, set()) - set(natives))
    return ([Seat(providers[n], model, effort, version, prio, True) for n in natives]
            + [Seat(providers[n], model, effort, version, prio, False) for n in others])


def seats(config, providers, entries, effort_default="high"):
    """Seats of a member list in trying order: by rank (priority, native first), list order within."""
    out = []
    for i, e in enumerate(entries or []):
        if int(e.get("priority", 1)) <= 0:
            continue
        for s in expand(config, providers, e, effort_default):
            out.append((s.rank, i, s))
    return [s for _, _, s in sorted(out, key=lambda x: (x[0], x[1]))]


def diverse(seats_in_order, want, min_platforms=1, min_models=1, usable=lambda s: True, taken=()):
    """Pick up to `want` usable seats in order, preferring new platforms (companies) and new models
    until min_platforms / min_models are met; then fill in list order. Fewer when fewer are usable."""
    picked = list(taken)
    pool = list(seats_in_order)
    while len(picked) < want + len(taken) and pool:
        vendors = {s.provider.vendor for s in picked}
        models_used = {s.model for s in picked}

        def gain(s):
            return (int(len(vendors) < min_platforms and s.provider.vendor not in vendors)
                    + int(len(models_used) < min_models and s.model not in models_used))

        seat = max(pool, key=gain)
        pool.remove(seat)
        if not any((p.provider.name, p.model, p.version) == (seat.provider.name, seat.model, seat.version) for p in picked) and usable(seat):
            picked.append(seat)
    return picked[len(taken):]
