"""API accounts: keys, balances, spending, and the one-shot call helper.

Keys live in the data dir's keys.json (mode 600): {api: {account: key}}. They never go into config,
logs or reports. Most APIs have no balance endpoint, so a balance is what the user states
("openai api 有 50 刀", "openai api 账户 a 有 30 刀"); every call's estimated cost (tokens x price) is
subtracted, and the API stops when the estimate falls below the reserve.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from . import models, store

HELPER = Path(__file__).resolve().parent.parent / "api_call.py"
LONG_CONTEXT = 272_000   # OpenAI bills the whole request at 2x input / 1.5x output above this


def set_key(api, account, key):
    def change(k):
        k.setdefault(api, {})[account] = key
    store.update_json(store.KEYS_FILE, change, mode=0o600)


def remove_key(api, account):
    store.update_json(store.KEYS_FILE, lambda k: (k.get(api) or {}).pop(account, None), mode=0o600)


def balance(state, api, account):
    """(stated balance, spent since, estimated left) or None when no balance was stated."""
    b = (state.get("balances") or {}).get(f"{api}/{account}")
    if not b:
        return None
    return b["balance"], b["spent"], b["balance"] - b["spent"]


def set_balance(api, account, amount):
    def change(st):
        st.setdefault("balances", {})[f"{api}/{account}"] = {"balance": float(amount), "spent": 0.0,
                                                              "set": store.stamp(store.now())}
        (st.get("api_blocked") or {}).pop(f"{api}/{account}", None)   # a new balance = asked for it again
    store.update_state(change)


def record_spend(api, account, cost):
    def change(st):
        b = (st.get("balances") or {}).get(f"{api}/{account}")
        if b:
            b["spent"] = round(b["spent"] + cost, 6)
        totals = st.setdefault("api_spent_total", {})
        totals[f"{api}/{account}"] = round(totals.get(f"{api}/{account}", 0.0) + cost, 6)
    return store.update_state(change)


def estimate_cost(config, model, tokens, *, allow_fallback=True):
    """USD from token counts {input, cached_input, output}; a newer version of a priced family
    costs what its family does until prices are updated; unknown models cost the fallback."""
    if not tokens:
        return None
    prices = config.get("prices", {})
    fams = models.families_of(model)
    price = prices.get(model) or next((v for k, v in prices.items() if models.families_of(k) & fams), None) \
        or (config.get("fallback_price") if allow_fallback else None)
    if not price:
        return None
    inp, cached, out = price
    fresh = max(0, tokens["input"] - tokens["cached_input"])
    mult_in, mult_out = (2.0, 1.5) if model.startswith("gpt-") and tokens["input"] > LONG_CONTEXT else (1.0, 1.0)
    return (fresh * inp * mult_in + tokens["cached_input"] * cached * mult_in + tokens["output"] * out * mult_out) / 1e6


def venv_python():
    v = store.DATA_DIR / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(v) if v.exists() else None


def call(api, account, payload, timeout=None):
    """Run the API helper (models list or one call). Raises RuntimeError on setup problems."""
    key = api.key(account)
    if not key:
        raise RuntimeError(f"no API key for {api.name} account {account}: `foreman key {api.name} {account}`")
    # The Gemini helper uses only the standard library; the OpenAI/Anthropic ones need the SDKs.
    python = venv_python() or (sys.executable if api.api_kind == "gemini" else None)
    if not python:
        raise RuntimeError(f"SDK venv missing: python3 -m venv {store.DATA_DIR / 'venv'} && "
                           f"{store.DATA_DIR / 'venv/bin/pip'} install anthropic openai")
    payload = dict(payload, provider=api.api_kind, api_key=key, base_url=api.base_url(account))
    r = subprocess.run([python, str(HELPER)], input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, env={k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")})
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        raise RuntimeError((r.stderr or r.stdout).strip()[-800:] or "api helper failed")


def agent_env(api, account, home):
    """Environment for an agent run of an API (the vendor's CLI on the key) in its own folder, with
    none of the parent's provider settings or logins."""
    key = api.key(account)
    if not key:
        raise RuntimeError(f"no API key for {api.name} account {account}: `foreman key {api.name} {account}`")
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith(("ANTHROPIC_", "CLAUDE", "OPENAI_", "CODEX_", "GEMINI_", "GOOGLE_")) or k == "CLAUDECODE")}
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    base = api.base_url(account)
    if api.api_kind == "gemini":
        # agy on the key: a HOME of its own (nothing of the user's agy sign-in), agy's settings
        # switched to the Gemini API provider; GEMINI_API_KEY carries the key.
        from .providers import home_env, isolated_home
        isolated_home(home, {".gemini": ((), {"antigravity-cli": ((), None)})}, ("antigravity", "gemini"))
        settings = home / ".gemini" / "antigravity-cli" / "settings.json"
        data = store.read_json(settings, {})
        if data.get("modelProvider") != "gemini":
            data["modelProvider"] = "gemini"
            store.write_atomic(settings, json.dumps(data, indent=1))
        env = {k: v for k, v in home_env(home).items()
               if not (k.startswith(("ANTHROPIC_", "OPENAI_", "CODEX_", "GOOGLE_")) or k == "CLAUDECODE")}
        env["GEMINI_API_KEY"] = key
        if base:
            env["GOOGLE_GEMINI_BASE_URL"] = base
    elif api.api_kind == "anthropic":
        env.update(CLAUDE_CONFIG_DIR=str(home), ANTHROPIC_API_KEY=key)
        if base:
            env["ANTHROPIC_BASE_URL"] = base
    else:
        # Codex: the key as a custom provider's env key, so any base URL works the same way.
        env.update(CODEX_HOME=str(home), FOREMAN_API_KEY=key)
    return env
