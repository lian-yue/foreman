"""Extract complete, contract-matching JSON objects from a model's public reply."""
import json
import re


OPEN = re.compile(r"[\[{]")
OBJECT_LINE = re.compile(r'^[ \t]*(\{)[ \t]*"', re.M)
FENCE = re.compile(r"^[ \t]{0,3}(?:`{3,}|~{3,})(?:jsonc?|json5)?[ \t]*\r?$", re.M | re.I)


class AmbiguousReply(ValueError):
    """Several complete candidate answers satisfy the contract and disagree."""


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON member")
        obj[key] = value
    return obj


def _nonfinite(value):
    raise ValueError(f"invalid JSON number {value}")


def objects(text):
    """Read each outer object once. Respect quoted braces and skip arrays and nested examples."""
    for region in FENCE.split(text):
        yield from _region_objects(region)


def _region_objects(text):
    start = 0
    while match := OPEN.search(text, start):
        begin = match.start()
        stack = []
        quoted = escaped = False
        trailing = []
        last_token = ""
        for pos in range(begin, len(text)):
            c = text[pos]
            if quoted:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    quoted = False
                    last_token = '"'
                continue
            if c.isspace():
                continue
            if c == '"':
                quoted = True
            elif c in "{[":
                stack.append("}" if c == "{" else "]")
            elif c in "}]":
                if last_token == "," and removable:
                    trailing.append(comma)
                if stack.pop() != c or not stack:
                    start = pos + 1
                    break
            elif c == ",":
                comma = pos
                removable = last_token not in ("", ",", "[", "{")
            last_token = c
        else:
            # A prose opener on an earlier line can be unmatched. Resume at an independent
            # object line, but never take a nested example from a truncated JSON object.
            if text[begin] == "{" and not re.match(r'\s*["}]', text[begin + 1:]):
                next_line = OBJECT_LINE.search(text, begin + 1)
                if next_line:
                    start = next_line.start(1)
                    continue
            return
        if text[begin] != "{" or stack:
            continue
        fragment = text[begin:start]
        if trailing:
            chars = list(fragment)
            for i in trailing:
                chars[i - begin] = " "
            fragment = "".join(chars)
        try:
            obj = json.loads(fragment, object_pairs_hook=_unique_keys, parse_constant=_nonfinite)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            yield obj


def select(text, decode):
    """Return the unique decoded answer. A decoder returns None or raises ValueError for a wrong shape."""
    return select_objects(objects(text), decode)


def select_objects(candidates, decode):
    found = None
    invalid = None
    for obj in candidates:
        try:
            candidate = decode(obj)
        except ValueError as exc:
            invalid = exc
            continue
        if candidate is None:
            continue
        if found is not None and candidate != found:
            raise AmbiguousReply("multiple conflicting JSON answers in the reply")
        found = candidate
    if found is None and invalid is not None:
        raise invalid
    return found
