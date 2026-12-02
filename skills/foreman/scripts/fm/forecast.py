"""Token-equivalent ranges derived from measured Foreman traffic on one account."""
import math
from datetime import timedelta

from . import apis, status, store


def settings(config):
    values = config["quota_estimates"]
    for key in ("min_samples", "lookback_days"):
        if type(values.get(key)) is not int or values[key] <= 0:
            raise ValueError(f"quota_estimates.{key} must be a positive integer")
    drop = values.get("min_percent_drop")
    if type(drop) not in (float, int) or not 1 < drop <= 100:
        raise ValueError("quota_estimates.min_percent_drop must be greater than 1 and at most 100")
    return values


def observe(config, cand, rows):
    """Keep independent observation series for current reset periods, plans and quota pools."""
    minimum_drop = settings(config)["min_percent_drop"]
    key = cand.key
    now = store.now()
    observed = store.stamp(now)
    account = config.get("accounts", {}).get(cand.provider.name, {}).get(cand.account, {})
    cached_plan, _ = status.get("plan|" + key, include_stale=True)
    identity = [account.get("email"), cached_plan or account.get("plan")]
    def change(data):
        windows = data.setdefault(key, {})
        for name in list(windows):
            if store.parse_time(windows[name]["reset"]) <= now:
                del windows[name]
        for row in rows:
            reset = row.get("reset")
            if not reset or reset <= now:
                continue
            at = row.get("observed_at") or observed
            left = row["left"]
            name = row["scope"] + "|" + row["label"]
            previous = windows.get(name)
            if previous and store.parse_time(at) <= store.parse_time(previous["at"]):
                continue
            reset_text = store.stamp(reset)
            if (not previous or previous["reset"] != reset_text or previous["identity"] != identity
                    or left > previous["left"]):
                previous = windows[name] = {"reset": reset_text, "identity": identity, "points": []}
            points = previous["points"]
            if not points or points[-1][1] - left >= minimum_drop:
                points.append([at, left])
            previous.update(at=at, left=left)
    store.update_json(store.DATA_DIR / "quota-windows.json", change)


def token_count(row):
    tokens = row.get("tokens") or {}
    values = [tokens.get(k) for k in ("input", "output")]
    if not all(type(v) is int and v >= 0 for v in values):
        return None
    return sum(values)  # input already includes cached tokens


def interval(low, high):
    return [max(0, math.floor(low)), max(0, math.ceil(high))]


def subscription(config, provider, window, series, usage):
    """Range of observed tokens per 100% and per remaining share; percentage rounding costs up to one point."""
    if (not series or series["reset"] != window.get("reset") or series["left"] != window["left"]
            or store.parse_time(series["reset"]) <= store.now()):
        return None
    rates = []
    points = series["points"]
    since = store.now() - timedelta(days=config["quota_estimates"]["lookback_days"])
    for (begin, first), (end, last) in zip(points, points[1:]):
        start, stop = store.parse_time(begin), store.parse_time(end)
        if start < since:
            continue
        counts = []
        for at, row in usage:
            if not start < at <= stop:
                continue
            model = row.get("model")
            if window["scope"] != "all" and not model:
                counts.append(None)
            elif window["scope"] == "all" or window["scope"] in provider.quota_scopes(model):
                counts.append(token_count(row))
        drop = first - last
        if not counts or None in counts or sum(counts) <= 0 or drop <= 1:
            continue
        tokens = sum(counts)
        rates.append((100 * tokens / (drop + 1), 100 * tokens / (drop - 1)))
    if len(rates) < config["quota_estimates"]["min_samples"]:
        return None
    low, high = min(r[0] for r in rates), max(r[1] for r in rates)
    fraction = window["left"] / 100
    return {"total_tokens": interval(low, high), "remaining_tokens": interval(low * fraction, high * fraction),
            "samples": len(rates), "basis": "observed Foreman input + output per quota percentage point"}


def api_balance(config, left, usage):
    """Project this account's stated balance at each model's observed input/cache/output mix."""
    rates = {}
    for _, row in usage:
        model, tokens = row.get("model"), row.get("tokens")
        count = token_count(row)
        if not model or not count or not row.get("billed"):
            continue
        cached = tokens.get("cached_input")
        if type(cached) is not int or not 0 <= cached <= tokens["input"]:
            continue
        cost = apis.estimate_cost(config, model, tokens, allow_fallback=False)
        if cost and math.isfinite(cost) and cost > 0:
            rates.setdefault(model, []).append(count / cost)
    balance = max(left, 0)
    usable = max(0, balance - config["budget_reserve_usd"])
    result = {}
    for model, values in rates.items():
        if len(values) >= config["quota_estimates"]["min_samples"]:
            low, high = min(values), max(values)
            result[model] = {"remaining_tokens": interval(balance * low, balance * high),
                             "above_reserve_tokens": interval(usable * low, usable * high), "samples": len(values)}
    return result
