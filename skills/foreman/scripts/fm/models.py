"""Model ids: whose model it is (vendor), which family, which version, and picking one.

Nothing here lists models by name: every platform's catalog comes from the platform itself
(platforms.py), and these rules read the ids. An id is split on '-': numbers are its version
("gpt-6.2-sol" -> 6.2, "claude-opus-5-5" -> 5.5), a known prefix says the vendor (gpt/o -> openai,
claude -> anthropic, gemini -> google, grok -> xai), effort words at the end are a baked-in effort
(agy and Cursor ids), and the remaining words name the family ("sol", "opus", "neon", "grok").
An id with no known prefix belongs to the platform that serves it (Cursor's own models).
"""
import re

EFFORT_WORDS = ("low", "medium", "high", "xhigh", "max", "minimal", "none")
LEVELS = ("medium", "high", "xhigh", "max")      # efforts foreman runs at, lowest first
VARIANT_WORDS = ("thinking", "fast", "build", "preview", "latest", "exp", "experimental")
VENDOR_PREFIX = {"gpt": "openai", "o": "openai", "codex": "openai", "chatgpt": "openai",
                 "claude": "anthropic", "gemini": "google", "gemma": "google", "grok": "xai"}
# Words that name a vendor rather than a family; a request may use them ("gpt", "gemini").
VENDOR_WORDS = {"openai": "openai", "gpt": "openai", "chatgpt": "openai",
                "anthropic": "anthropic", "claude": "anthropic",
                "google": "google", "gemini": "google",
                "xai": "xai", "grok": "xai"}
VERSION_RE = re.compile(r"\d+(?:\.\d+)*")
# Words a request uses as selectors, never as a model's family ("gpt-5-search-api" is a search model,
# not the family "api"; "api" in a request picks the vendor's API).
SELECTOR_WORDS = ("api",)


def parts(model_id):
    return model_id.split("[", 1)[0].lower().split("-")


def vendor_of(model_id, platform_vendor):
    first = parts(model_id)[0]
    if re.fullmatch(r"o\d+", first):
        return "openai"
    return VENDOR_PREFIX.get(first, platform_vendor)


def version_of(model_id):
    """The first run of numeric parts: 'gpt-6.2-sol' -> '6.2', 'claude-opus-5-5' -> '5.5'."""
    nums = []
    for p in parts(model_id):
        if VERSION_RE.fullmatch(p):
            nums.append(p)
        elif nums:
            break
    return ".".join(nums) or None


def baked_effort(model_id):
    last = parts(model_id)[-1]
    return last if last in EFFORT_WORDS else None


def families_of(model_id):
    """The words naming the model's family: 'gpt-6.2-sol' -> {'sol'}, 'grok-4.7' -> {'grok'},
    'claude-fable-5-1-thinking-high' -> {'fable'}, 'gpt-oss-120b-medium' -> {'oss'}."""
    out = set()
    words = [p for p in parts(model_id) if not VERSION_RE.fullmatch(p) and p not in SELECTOR_WORDS
             and p not in EFFORT_WORDS and p not in VARIANT_WORDS and not re.fullmatch(r"\d+[a-z]", p)]
    for i, w in enumerate(words):
        if i == 0 and w in VENDOR_PREFIX and len(words) > 1:
            continue                       # "gpt" in gpt-6.2-sol is the vendor, "sol" the family
        out.add(w)
    return out or {parts(model_id)[0]}


def version_key(v):
    nums = [int(x) for x in (v or "0").split(".") if x.isdigit()]
    return tuple(nums + [0] * (4 - len(nums)))


def resolve(ids, family, version=None, effort=None, fast=False):
    """The id in `ids` for a family (newest unless a version is given). Ids with a baked-in
    effort must match `effort`, stepping down to the highest one below it the model has.
    A plain id (no words beyond family, version, effort, 'thinking' and an asked 'fast') wins over
    variants ('-mini', '-preview', '-build') whatever their versions; a variant only when the family
    has no plain id. On Cursor the thinking variant wins; '-fast' only when asked.
    Returns (id, effort_it_runs_at) or raises LookupError with what is available."""
    family = family.lower()
    exact = next((i for i in ids if i.lower() == family), None)
    if exact:
        return exact, baked_effort(exact) or effort
    # "astra mini" / "astra-mini": every word must name the model; none counts as an extra.
    asked = [w for w in re.split(r"[\s-]+", family) if w]
    cands = []
    for mid in ids:
        p = parts(mid)
        if not all(w in families_of(mid) or w in p for w in asked):
            continue
        if ("fast" in p) != bool(fast):
            continue
        ver = version_of(mid)
        if version and not (ver == version or (ver or "").startswith(version + ".")):
            continue
        extras = len([w for w in p if w not in (*asked, "thinking", "fast") and not VERSION_RE.fullmatch(w)
                      and w not in EFFORT_WORDS and w not in VENDOR_PREFIX])
        cands.append((mid, ver, baked_effort(mid), "thinking" in p, extras))
    if not cands:
        raise LookupError(f"no model '{family}{' ' + version if version else ''}{' fast' if fast else ''}'; "
                          f"available: {', '.join(sorted(ids))}")
    if version and any(c[1] == version for c in cands):
        cands = [c for c in cands if c[1] == version]          # "fable 5" means 5, not 5.1
    have = [e for e in LEVELS if any(c[2] == e for c in cands)]
    if have:
        # Effort baked into the id (agy, Cursor): the asked one, else the highest the model has
        # below it (carbon stops at high), else its lowest above. Never 'low'.
        want = effort if effort in LEVELS else "high"
        below = [e for e in have if LEVELS.index(e) <= LEVELS.index(want)]
        pick = below[-1] if below else have[0]
        cands = [c for c in cands if c[2] == pick]
    cands.sort(key=lambda c: (c[4] > 0, tuple(-x for x in version_key(c[1])), not c[3], c[4]))
    best = cands[0]
    return best[0], best[2] or effort


def newest_by_family(ids, platform_vendor):
    """{family: newest id} for a catalog, for listings ('which versions are newest')."""
    out = {}
    for mid in ids:
        if "fast" in parts(mid):
            continue
        for fam in families_of(mid):
            cur = out.get(fam)
            if cur is None or version_key(version_of(mid)) > version_key(version_of(cur)):
                out[fam] = mid
    return out
