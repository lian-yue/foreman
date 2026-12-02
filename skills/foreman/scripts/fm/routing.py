"""Routing: which provider/account/model runs a task.

A candidate is one account of one provider with a model and effort. Its rank is
(entry priority, account priority): tier entries come from config "tiers" (priority 0 = off),
accounts from config "accounts". Candidates are tried rank by rank; candidates with the same rank
share the work per task: a new task goes to the one given a task least recently, and a
conversation stays where it started. A candidate is skipped while it is paused, signed out, out of
budget or cooling down; when its cooldown is due for a check, platforms with a free quota probe
are checked, the others get the task as their check.
"""
import json
from dataclasses import dataclass, field
from datetime import timedelta

from . import accounts, apis, status, store

TIERS = ("low", "medium", "high", "ultra")
TIER_WORDS = {"low": "low", "simple": "low", "简单": "low", "低": "low",
              "medium": "medium", "general": "medium", "一般": "medium", "中": "medium",
              "high": "high", "complex": "high", "复杂": "high", "高": "high",
              "ultra": "ultra", "hardest": "ultra", "超难": "ultra", "超高": "ultra", "超": "ultra"}


@dataclass
class Candidate:
    provider: object
    account: str
    model: str                 # a family ("neon") or an exact id
    effort: str
    rank: tuple
    exact: bool = False
    version: str = None
    fast: bool = False
    notes: list = field(default_factory=list)

    @property
    def key(self):
        return f"{self.provider.name}/{self.account}"

    def label(self):
        return f"{self.provider.name}/{self.account} {self.model} {self.effort}"


def tier_candidates(config, providers, tier):
    """A tier's entries (members.py: platform optional, native first) as candidates; rank =
    (entry priority, native 0 / other platform 1, account priority)."""
    from . import members
    out = []
    for entry in config["tiers"].get(tier, []):
        if "use" in entry:
            raise ValueError(f"tiers.{tier}: 'use' is now 'platform' (or leave it out to run where the model is native)")
        only = entry.get("accounts")
        for seat in members.seats(config, providers, [entry]):
            p = seat.provider
            if not p.enabled:
                continue
            for name, rec in accounts.accounts(config, p):
                if only and name not in only:
                    continue
                out.append(Candidate(p, name, seat.model, seat.effort,
                                     seat.rank + (accounts.priority(config, p, name),), exact=bool(entry.get("exact")),
                                     version=seat.version))
    return out


def named_candidates(config, provider, spec, effort):
    """A request that names the provider (and maybe accounts): its accounts in their own order."""
    names = spec.get("accounts") or [n for n, _ in accounts.accounts(config, provider)]
    family = spec.get("family") or provider.settings.get("default_model")
    return [Candidate(provider, n, family, effort, (0, accounts.priority(config, provider, n) or 99),
                      version=spec.get("version"), fast=spec.get("fast", False)) for n in names]


def paused(state, cand):
    """Paused by the user: a provider ("grok"), one account ("agy/c"), or a model family on every
    platform ("model:carbon"). Pausing grok the platform leaves Cursor's grok model alone."""
    marks = set(state.get("paused", []))
    keys = {cand.provider.name, cand.key, f"model:{cand.model.lower()}"}
    return bool(marks & keys)


def unavailable(config, state, cand, model_id=None, *, snapshot=None):
    """Why this candidate can't take a task now, or None. Makes no request unless a cooldown is
    due for its check and the platform has a free quota probe."""
    p = cand.provider
    if not p.enabled:
        return f"turned off (platforms.{p.name}.enabled)"
    if paused(state, cand):
        return "paused"
    if not p.installed():
        return f"{p.binary} not installed"
    if p.kind == "api":
        if not p.key(cand.account):
            return "no API key"
        if (state.get("api_blocked") or {}).get(cand.key):
            return "API out of quota/credit (blocked until asked for again)"
        bal = apis.balance(state, p.name, cand.account)
        if bal and bal[2] < float(config.get("budget_reserve_usd", 5)):
            return f"estimated balance ${bal[2]:.2f} below the reserve"
    elif snapshot is not None and snapshot.get("login|" + cand.key, {}).get("value") is None:
        return "login unknown"
    elif not (signed_in(config, cand) if snapshot is None else snapshot["login|" + cand.key]["value"]):
        return "not signed in"
    scopes = p.quota_scopes(model_id) if model_id else ["all"]
    live = [(sc, v, due) for sc, v, due in status.cooldowns(cand.key, snapshot) if sc in scopes]
    if snapshot is None and any(due for _, _, due in live) and getattr(p, "free_probe", False):
        check_quota(config, cand)                  # one probe; it lifts or renews every scope
        live = [(sc, v, due) for sc, v, due in status.cooldowns(cand.key) if sc in scopes]
    for scope, value, due in live:
        if not due:
            return f"cooldown until {value['until'][5:16].replace('T', ' ')} ({value['reason']})"
    for scope, _, _ in live:
        cand.notes.append(f"cooldown due for a check: this task is the check ({scope})")
    return None


def signed_in(config, cand):
    key = f"login|{cand.key}"
    hit = status.get(key)
    if hit is None:
        hit = status.put(key, bool(cand.provider.signed_in(cand.account)), config)
    return hit


def check_quota(config, cand):
    """Read the account's reported quota, cache it by the TTL
    rule, and turn empty buckets into cooldowns / lift cooldowns whose bucket came back."""
    rows = cand.provider.quota(cand.account)
    if not rows:
        if rows is not None:
            status.put(f"quota|{cand.key}", [], config)
        return None
    from . import forecast
    forecast.observe(config, cand, rows)
    resets = [r["reset"] for r in rows if r.get("reset")]
    status.put(f"quota|{cand.key}", [dict(r, reset=store.stamp(r["reset"]) if r.get("reset") else None) for r in rows],
               config, resets)
    empty = {}                                   # scope -> resets of its empty buckets
    for r in rows:
        if r["left"] <= 0:
            empty.setdefault(r["scope"], []).append(r.get("reset"))
    for scope, value, _ in status.cooldowns(cand.key):
        # A model's own limit (family:X) isn't among the probe's buckets: only a task can check it,
        # once per TTL (unavailable() lets one through when it is due).
        if scope not in empty and not scope.startswith("family:"):
            status.remove(status.cooldown_key(cand.key, scope))        # came back (maybe early)
    for scope, resets in empty.items():
        # Every empty bucket of the scope must be back: the latest reset; unknown -> default hours.
        if all(resets):
            until = max(resets) + status.RESET_GRACE
        else:
            until = store.now() + timedelta(hours=float(config.get("quota_cooldown_hours", 24)))
        status.set_cooldown(config, cand.key, scope, until, "quota empty (probe)")
    return rows


def order(config, state, cands):
    """Candidates grouped by rank, each group least-recently-given-a-task first."""
    given = state.get("assigned", {})
    groups = {}
    for c in cands:
        groups.setdefault(c.rank, []).append(c)
    out = []
    for rank in sorted(groups):
        out.append(sorted(groups[rank], key=lambda c: given.get(f"{c.key}:{c.model}", "")))
    return out


def claim(remaining):
    """Take the candidate of a rank given a task least recently, and mark it given now, in one locked
    step: runs started at the same moment get different candidates."""
    with store.locked():
        st = store.read_json(store.STATE_FILE, {})
        given = st.setdefault("assigned", {})
        cand = min(remaining, key=lambda c: given.get(f"{c.key}:{c.model}", ""))
        given[f"{cand.key}:{cand.model}"] = store.stamp(store.now())
        store.write_atomic(store.STATE_FILE, json.dumps(st, indent=1, ensure_ascii=False))
    return cand
