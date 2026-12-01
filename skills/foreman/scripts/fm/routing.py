"""Routing: which provider/account/model runs a task.

A candidate is one account of one provider with a model and effort. Its rank is
(entry priority, account priority): tier entries come from config "tiers" (priority 0 = off),
accounts from config "accounts". Candidates are tried rank by rank; candidates with the same rank
share the work per task: a new task goes to the one given a task least recently, and a
conversation stays where it started. A candidate is skipped while it is paused, signed out, out of
budget or cooling down; when its cooldown is due for a check, platforms with a free quota probe
are checked, the others get the task as their check.
"""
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
    out = []
    for entry in config["tiers"].get(tier, []):
        prio = int(entry.get("priority", 1))
        p = providers.get(entry["use"])
        if prio <= 0 or p is None:
            continue
        only = entry.get("accounts")
        for name, rec in accounts.accounts(config, p):
            if only and name not in only:
                continue
            out.append(Candidate(p, name, entry["model"], entry.get("effort", "high"),
                                 (prio, accounts.priority(config, p, name)), exact=bool(entry.get("exact"))))
    return out


def named_candidates(config, provider, spec, effort):
    """A request that names the provider (and maybe accounts): its accounts in their own order."""
    names = spec.get("accounts") or [n for n, _ in accounts.accounts(config, provider)]
    family = spec.get("family") or provider.settings.get("default_model")
    return [Candidate(provider, n, family, effort, (0, accounts.priority(config, provider, n) or 99),
                      version=spec.get("version"), fast=spec.get("fast", False)) for n in names]


def paused(state, cand):
    """Paused by the user: the provider, one account, a model family, or a provider's family."""
    marks = set(state.get("paused", []))
    keys = {cand.provider.name, cand.key, cand.model, f"{cand.provider.name}:{cand.model}", f"{cand.key}:{cand.model}"}
    return bool(marks & keys)


def unavailable(config, state, cand, model_id=None):
    """Why this candidate can't take a task now, or None. Makes no request unless a cooldown is
    due for its check and the platform has a free quota probe."""
    p = cand.provider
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
    elif not signed_in(config, cand):
        return "not signed in"
    scopes = p.quota_scopes(model_id) if model_id else ["all"]
    for scope, value, due in status.cooldowns(cand.key):
        if scope not in scopes:
            continue
        if not due:
            return f"cooldown until {value['until'][5:16].replace('T', ' ')} ({value['reason']})"
        if p.quota(cand.account) is not None:
            check_quota(config, cand)
            return unavailable(config, state, cand, model_id) if any(
                s == scope for s, _, d in status.cooldowns(cand.key) if not d) else None
        cand.notes.append(f"cooldown due for a check: this task is the check ({scope})")
    return None


def signed_in(config, cand):
    key = f"login|{cand.key}"
    hit = status.get(key)
    if hit is None:
        hit = status.put(key, bool(cand.provider.signed_in(cand.account)), config)
    return hit


def check_quota(config, cand):
    """Probe the quota (free on agy and Codex), cache it by the TTL rule, and turn empty buckets
    into cooldowns / lift cooldowns whose bucket came back."""
    rows = cand.provider.quota(cand.account)
    if rows is None:
        return None
    resets = [r["reset"] for r in rows if r.get("reset")]
    status.put(f"quota|{cand.key}", [dict(r, reset=store.stamp(r["reset"]) if r.get("reset") else None) for r in rows],
               config, resets)
    empty = {}                                   # scope -> resets of its empty buckets
    for r in rows:
        if r["left"] <= 0:
            empty.setdefault(r["scope"], []).append(r.get("reset"))
    for scope, value, _ in status.cooldowns(cand.key):
        if scope not in empty:
            status.drop(status.cooldown_key(cand.key, scope))          # came back (maybe early)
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


def note_assigned(cand):
    store.update_state(lambda st: st.setdefault("assigned", {}).__setitem__(f"{cand.key}:{cand.model}",
                                                                            store.stamp(store.now())))
