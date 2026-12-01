"""Reading a failed run's error text: out of quota, rate limited (429), signed out, and when the
quota comes back ("try again at 8:39 PM", "resets in 2h 15m", a timestamp)."""
import re
from datetime import datetime, timedelta

from .store import now

# Words that mean "this provider ran out of quota/credits", checked only on failed runs.
QUOTA_RE = re.compile(
    r"usage[ _-]?limit|quota|insufficient[ _-]?(credits?|balance|funds)|out of (credits|requests)"
    r"|credit balance|balance (is )?exhausted|payment required|\b402\b|upgrade (your|to a) plan|billing"
    r"|spend(ing)? limit|resource[ _]exhausted|额度|限额|余额不足",
    re.I)
# A per-minute rate limit: retry after a short wait. A 429 that says quota is a quota.
RATE_RE = re.compile(r"\b429\b|rate[ _-]?limit|too many requests|requests per minute|overloaded|capacity"
                     r"|limit (has been )?(reached|exceeded)", re.I)
RETRY_AFTER_RE = re.compile(r"retry[ _-]?(?:after|delay|in)\D{0,12}(\d+(?:\.\d+)?)\s*(ms|s|sec|seconds?)?", re.I)


def retry_after(text):
    """Seconds a rate-limit message asks to wait, or None."""
    m = RETRY_AFTER_RE.search(text or "")
    if not m:
        return None
    n = float(m.group(1))
    return n / 1000 if (m.group(2) or "").lower() == "ms" else n


# The run never started because this account can't use the model: try the next candidate.
MODEL_RE = re.compile(r"cannot use this model|model\b.{0,40}\b(not found|not available|unavailable|not supported|"
                      r"does not exist|is not enabled)|unknown model|invalid model|no such model", re.I)


def classify(text):
    """'quota' | 'rate' | 'setup' (model not usable here) | None for a failed run's error text.
    A rate limit that offers a wait is a rate limit even when it also says "limit exceeded"."""
    text = text or ""
    if RATE_RE.search(text) and retry_after(text) is not None:
        return "rate"
    if QUOTA_RE.search(text):
        return "quota"
    if RATE_RE.search(text):
        return "rate"
    if MODEL_RE.search(text or ""):
        return "setup"
    return None


_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1, "天": 86400, "小时": 3600, "时": 3600, "分钟": 60, "分": 60, "秒": 1}
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
RESET_HINT_RE = re.compile(r"reset|try again|retry|available again|come back|until|恢复|重置|重试|再试", re.I)


def _local(dt):
    """Aware local time (a naive time is taken as local)."""
    return dt.astimezone()


def _reset_in(seg, base):
    """One reset time out of a short piece of text, or None."""
    m = re.search(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?\s*(Z|UTC|[+-]\d{2}:?\d{2})?", seg)
    if m:
        zone = {"Z": "+00:00", "UTC": "+00:00", None: ""}.get(m.group(3), m.group(3))
        if zone and ":" not in zone:
            zone = zone[:3] + ":" + zone[3:]
        return _local(datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}{zone}"))
    m = re.search(r"(?<!\d)(1[6-9]\d{8})(\d{3})?(?!\d)", seg)            # unix time, seconds or milliseconds
    if m:
        return datetime.fromtimestamp(int(m.group(1))).astimezone()
    m = re.search(r"((?:\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])[\s,]*(?:and\s+)?)+)", seg, re.I)
    if m and re.search(r"\bin\b|after|within|wait", seg[:m.start()], re.I):
        total = sum(float(n) * _UNIT_SECONDS[u[0].lower()] for n, u in
                    re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", m.group(1), re.I))
        return base + timedelta(seconds=total)
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*(小时|分钟|天|时|分|秒)", seg)
    if parts:
        return base + timedelta(seconds=sum(float(n) * _UNIT_SECONDS[u] for n, u in parts))
    m = re.search(r"(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?\s*([ap]\.?m\.?)?", seg, re.I) or \
        re.search(r"(?<![\d:])(\d{1,2})()\s*([ap]\.?m\.?)(?![a-z])", seg, re.I)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            return None
        day = re.search(r"\b(" + "|".join(_MONTHS) + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", seg, re.I)
        if day:
            year = int(day.group(3) or base.year)
            when = _local(datetime(year, _MONTHS.index(day.group(1).lower()) + 1, int(day.group(2)), hour, minute))
            return when if when > base or day.group(3) else when.replace(year=year + 1)
        when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return when if when > base else when + timedelta(days=1)
    return None


def parse_reset(text, base=None):
    """When an out-of-quota message says the quota comes back ("try again at 8:39 PM", "resets in
    2h 15m", an ISO or unix timestamp), as a local datetime. None when it doesn't say."""
    base = base or now()
    for m in RESET_HINT_RE.finditer(text or ""):
        try:
            # The line around the hint: the time usually follows it ("try again at 8:39 PM") but
            # can come first ("3小时后重试").
            start = max(text.rfind("\n", 0, m.start()) + 1, m.start() - 40)
            when = _reset_in(text[start:m.start() + 120].split("\n")[0], base)
        except (ValueError, OverflowError, OSError):
            when = None
        if when and base < when < base + timedelta(days=35):
            return when
    return None


