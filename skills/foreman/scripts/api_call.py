#!/usr/bin/env python3
"""One-shot model call through a provider's official SDK, for foreman.py.

Runs in foreman's SDK venv (the Gemini path needs only the standard library). Reads a JSON request
on stdin and writes one JSON result to stdout:
  request: {provider: openai|anthropic|gemini, action: "call"|"models", model, effort, prompt, schema,
            api_key, base_url, max_tokens, rate_wait_max}
  result:  {ok, text, model, usage, tokens, stop_reason, error_type, error, quota}
  tokens:  {input, cached_input, output} for cost accounting (output includes reasoning)
A 429 with a short retry wait (<= rate_wait_max s) is waited out and retried up to 3 times; one with
no wait, a long wait, or quota/billing wording is reported as quota (error_type "quota").
"""
import json
import re
import sys
import time

POLL_SECONDS = 5
POLL_MAX_FAILURES = 12

QUOTA_RE = re.compile(
    r"insufficient[_ ]quota|quota|credit balance|out of credits|billing|usage limit|spend(ing)? limit|exceeded your current",
    re.I)
# Models that accept the server-side refusal fallback.
FALLBACK_MODELS = ("claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")


class Progress:
    """Steps for `foreman watch`, appended to the run's progress.log in its format. Never lets a
    problem with the log break the call."""

    def __init__(self, path):
        self.path, self.words, self.last_flush = path, [], time.time()

    def write(self, line):
        if not self.path:
            return
        try:
            with open(self.path, "a") as f:
                f.write(time.strftime("[%H:%M:%S] ") + line + "\n")
        except OSError:
            pass

    def text(self, delta):
        self.words.append(delta)
        if time.time() - self.last_flush >= 3:          # one "say:" line every few seconds while it writes
            self.flush()

    def flush(self):
        said = " ".join("".join(self.words).split())
        if said:
            self.write("say: " + (said if len(said) <= 400 else said[:400] + "…"))
        self.words, self.last_flush = [], time.time()


def rate_wait(req, headers=None, text=""):
    """Seconds a 429 asks to wait, when short enough to wait here; None otherwise."""
    wait = None
    if headers is not None:
        for h in ("retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
            v = headers.get(h)
            m = re.match(r"(\d+(?:\.\d+)?)(ms|s)?$", v or "")
            if m:
                wait = float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
                break
    if wait is None:
        m = re.search(r"retry[ _-]?(?:after|in)\D{0,12}(\d+(?:\.\d+)?)\s*(ms|s)?", text, re.I)
        if m:
            wait = float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
    return wait if wait is not None and wait <= float(req.get("rate_wait_max") or 60) else None


def result(**kw):
    out = {"ok": False, "text": "", "model": None, "usage": None, "tokens": None, "stop_reason": None,
           "error_type": None, "error": None, "quota": False}
    out.update(kw)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)


def anthropic_call(req):
    import anthropic
    client = anthropic.Anthropic(api_key=req["api_key"],
                                 base_url=req.get("base_url") or "https://api.anthropic.com")
    if req["action"] == "models":
        return result(ok=True, text="\n".join(m.id for m in client.models.list()))
    output_config = {"effort": req["effort"]}
    if req.get("schema"):
        output_config["format"] = {"type": "json_schema", "schema": req["schema"]}
    params = dict(model=req["model"], max_tokens=req.get("max_tokens") or 64000,
                  output_config=output_config,
                  messages=[{"role": "user", "content": req["prompt"]}])
    if req["model"] in FALLBACK_MODELS:
        params.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    progress = Progress(req.get("progress_file"))
    for attempt in range(4):
        try:
            return _anthropic_stream(client, params, progress)
        except anthropic.RateLimitError as e:
            wait = None if QUOTA_RE.search(str(e)) else rate_wait(req, e.response.headers, str(e))
            if wait is None or attempt == 3:
                return result(error_type="quota", error=str(e), quota=True)
            progress.write(f"rate limited, retrying in {wait:.0f}s")
            time.sleep(wait + 1)


def _anthropic_stream(client, params, progress):
    import anthropic
    try:
        with client.beta.messages.stream(**params) as stream:
            for event in stream:
                kind = getattr(event, "type", "")
                if kind == "content_block_start":
                    block = getattr(getattr(event, "content_block", None), "type", "")
                    progress.flush()
                    progress.write({"thinking": "thinking…", "redacted_thinking": "thinking…",
                                    "text": "writing the answer"}.get(block, f"block: {block}"))
                elif kind == "content_block_delta" and getattr(event.delta, "type", "") == "text_delta":
                    progress.text(event.delta.text)
                elif kind == "content_block_stop":
                    progress.flush()
            msg = stream.get_final_message()
    except anthropic.AuthenticationError as e:
        return result(error_type="auth", error=str(e))
    except anthropic.RateLimitError:
        raise
    except anthropic.APIStatusError as e:
        return result(error_type=e.type, error=str(e),
                      quota=e.type == "billing_error" or bool(QUOTA_RE.search(str(e))))
    except anthropic.APIConnectionError as e:
        return result(error_type="connection", error=str(e))
    usage = msg.usage
    cached = getattr(usage, "cache_read_input_tokens", 0) or 0
    created = getattr(usage, "cache_creation_input_tokens", 0) or 0
    inputs = usage.input_tokens + cached + created
    usage_text = f"in {inputs:,} (cache read {cached:,}, write {created:,}), out {usage.output_tokens:,}"
    tokens = {"input": inputs, "cached_input": cached, "output": usage.output_tokens}
    if msg.stop_reason == "refusal":
        details = getattr(msg, "stop_details", None)
        return result(model=msg.model, usage=usage_text, tokens=tokens, stop_reason="refusal", error_type="refusal",
                      error=f"declined ({getattr(details, 'category', None) or 'no category'})")
    text = "".join(b.text for b in msg.content if b.type == "text")
    if msg.stop_reason not in ("end_turn", "stop_sequence"):
        return result(model=msg.model, usage=usage_text, tokens=tokens, stop_reason=msg.stop_reason,
                      error_type="truncated" if msg.stop_reason == "max_tokens" else "incomplete",
                      error=f"no complete text answer (stop_reason: {msg.stop_reason})")
    return result(ok=True, text=text, model=msg.model, usage=usage_text, tokens=tokens, stop_reason=msg.stop_reason)


def openai_call(req):
    import openai
    client = openai.OpenAI(api_key=req["api_key"], base_url=req.get("base_url") or None)
    if req["action"] == "models":
        return result(ok=True, text="\n".join(m.id for m in client.models.list()))
    params = dict(model=req["model"], input=req["prompt"], reasoning={"effort": req["effort"]})
    if req.get("schema"):
        params["text"] = {"format": {"type": "json_schema", "name": "result",
                                     "schema": req["schema"], "strict": True}}
    progress = Progress(req.get("progress_file"))
    for attempt in range(4):
        try:
            return _openai_response(client, req, params, progress)
        except openai.RateLimitError as e:
            code = getattr(e, "code", None)
            quota = code == "insufficient_quota" or bool(QUOTA_RE.search(str(e)))
            wait = None if quota else rate_wait(req, e.response.headers, str(e))
            if wait is None or attempt == 3:
                return result(error_type="quota", error=str(e), quota=True)
            progress.write(f"rate limited, retrying in {wait:.0f}s")
            time.sleep(wait + 1)


def _openai_chat(client, req, progress):
    """OpenAI-compatible endpoints without the Responses API: one chat completion."""
    progress.write("calling (chat completions)")
    kw = dict(model=req["model"], messages=[{"role": "user", "content": req["prompt"]}])
    if req.get("schema"):
        kw["response_format"] = {"type": "json_schema", "json_schema": {"name": "result", "schema": req["schema"]}}
    resp = client.chat.completions.create(**kw)
    u = resp.usage
    cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0 if u else 0
    tokens = {"input": u.prompt_tokens, "cached_input": cached, "output": u.completion_tokens} if u else None
    choice = resp.choices[0] if resp.choices else None
    reason = choice.finish_reason if choice else None
    usage = f"in {u.prompt_tokens:,} (cached {cached:,}), out {u.completion_tokens:,}" if u else None
    if reason != "stop":
        return result(model=resp.model, tokens=tokens, usage=usage, stop_reason=reason,
                      error_type="truncated" if reason == "length" else "incomplete",
                      error=f"no complete text answer (finish_reason: {reason})")
    return result(ok=True, text=choice.message.content or "", model=resp.model, tokens=tokens,
                  usage=usage, stop_reason=reason)


def _openai_response(client, req, params, progress):
    import openai
    official = not req.get("base_url") or "api.openai.com" in req["base_url"]
    try:
        # Long reasoning outlives one held HTTP connection, so run in the
        # background and poll. A dropped poll is retried; the response keeps
        # running on the server. foreman's --timeout still bounds this process.
        try:
            resp = client.responses.create(**params, background=True) if official else client.responses.create(**params)
        except (openai.NotFoundError, openai.BadRequestError) as e:
            if official:
                raise
            progress.write(f"no Responses API here ({getattr(e, 'status_code', '')}); using chat completions")
            return _openai_chat(client, req, progress)
        failures, started, last_status, last_note = 0, time.time(), None, 0
        while resp.status in ("queued", "in_progress"):
            # Background responses don't stream, so progress is the status and how long it has run.
            waited = time.time() - started
            if resp.status != last_status or waited - last_note >= 30:
                progress.write(f"{resp.status.replace('_', ' ')} ({waited:.0f}s)")
                last_status, last_note = resp.status, waited
            time.sleep(POLL_SECONDS)
            try:
                resp = client.responses.retrieve(resp.id)
                failures = 0
            except openai.APIConnectionError:
                failures += 1
                if failures >= POLL_MAX_FAILURES:
                    raise
    except openai.AuthenticationError as e:
        return result(error_type="auth", error=str(e))
    except openai.RateLimitError:
        raise
    except openai.APIStatusError as e:
        return result(error_type=getattr(e, "code", None) or str(e.status_code), error=str(e),
                      quota=bool(QUOTA_RE.search(str(e))))
    except openai.APIConnectionError as e:
        return result(error_type="connection", error=str(e))
    u = resp.usage
    usage_text = tokens = None
    if u:
        cached = getattr(getattr(u, "input_tokens_details", None), "cached_tokens", 0) or 0
        tokens = {"input": u.input_tokens, "cached_input": cached, "output": u.output_tokens}
        details = getattr(u, "output_tokens_details", None)
        usage_text = (f"in {u.input_tokens:,}, out {u.output_tokens:,}"
                      + (f", reasoning {details.reasoning_tokens:,}" if details else ""))
    if resp.status not in (None, "completed"):
        return result(text=resp.output_text or "", model=resp.model, usage=usage_text, tokens=tokens,
                      stop_reason=resp.status, error_type=resp.status,
                      error=str(getattr(resp, "incomplete_details", "") or resp.status))
    return result(ok=True, text=resp.output_text, model=resp.model, usage=usage_text, tokens=tokens,
                  stop_reason="completed")


GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_LEVELS = ("medium", "high", "xhigh")


def _gemini_http(req, path, body=None, stream=False):
    """One Gemini API request; the key goes in a header, never in the URL."""
    import urllib.request
    url = (req.get("base_url") or GEMINI_BASE).rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"x-goog-api-key": req["api_key"], "content-type": "application/json"}
    return urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=600)


def _gemini_error(e):
    """(status, message, retry seconds or None) from an HTTPError body."""
    try:
        err = json.loads(e.read().decode()).get("error", {})
    except (ValueError, OSError):
        return getattr(e, "code", 0), str(e), None
    retry = None
    for d in err.get("details") or []:
        if str(d.get("@type", "")).endswith("RetryInfo") and str(d.get("retryDelay", "")).endswith("s"):
            try:
                retry = float(d["retryDelay"][:-1])
            except ValueError:
                pass
    return err.get("code") or getattr(e, "code", 0), err.get("message") or str(e), retry


def gemini_call(req):
    import urllib.error
    if req["action"] == "models":
        try:
            with _gemini_http(req, "/models?pageSize=1000") as r:
                models = json.load(r).get("models", [])
        except urllib.error.HTTPError as e:
            code, msg, _ = _gemini_error(e)
            return result(error_type="auth" if code in (401, 403) else str(code), error=msg)
        except OSError as e:
            return result(error_type="connection", error=str(e))
        return result(ok=True, text="\n".join(m["name"].removeprefix("models/") for m in models
                                               if "generateContent" in m.get("supportedGenerationMethods", [])))
    progress = Progress(req.get("progress_file"))
    level = req["effort"] if req["effort"] in GEMINI_LEVELS else "high"
    config = {"thinkingConfig": {"thinkingLevel": level, "includeThoughts": True}}
    if req.get("max_tokens"):
        config["maxOutputTokens"] = req["max_tokens"]
    if req.get("schema"):
        config.update(responseMimeType="application/json", responseJsonSchema=req["schema"])
    body = {"contents": [{"role": "user", "parts": [{"text": req["prompt"]}]}], "generationConfig": config}
    attempts = 0
    while True:
        attempts += 1
        texts, usage, finish, model, thinking_shown = [], {}, None, req["model"], False
        try:
            with _gemini_http(req, f"/models/{req['model']}:streamGenerateContent?alt=sse", body) as r:
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    chunk = json.loads(line[5:])
                    usage = chunk.get("usageMetadata") or usage
                    model = chunk.get("modelVersion") or model
                    for cand in chunk.get("candidates") or []:
                        finish = cand.get("finishReason") or finish
                        for part in (cand.get("content") or {}).get("parts") or []:
                            if part.get("thought"):
                                if not thinking_shown:
                                    progress.write("thinking…")
                                    thinking_shown = True
                            elif part.get("text"):
                                if not texts:
                                    progress.flush()
                                    progress.write("writing the answer")
                                texts.append(part["text"])
                                progress.text(part["text"])
            progress.flush()
            break
        except urllib.error.HTTPError as e:
            code, msg, retry = _gemini_error(e)
            if code == 400 and "thinking level" in msg.lower() and level != "medium":
                lower = GEMINI_LEVELS[GEMINI_LEVELS.index(level) - 1]
                progress.write(f"{req['model']} has no {level}; retrying at {lower}")
                level = lower
                config["thinkingConfig"]["thinkingLevel"] = level
                continue
            wait_max = float(req.get("rate_wait_max") or 60)
            if code == 429 and retry is not None and retry <= wait_max and attempts <= 3:
                progress.write(f"rate limited, retrying in {retry:.0f}s")
                time.sleep(retry + 1)
                continue
            if code in (401, 403):
                return result(error_type="auth", error=msg)
            # A 429 with a short retry delay is a per-minute rate limit (retried above); without one,
            # or with a long one, the plan's quota is used up.
            exhausted = code == 429 and (retry is None or retry > wait_max or attempts > 3)
            return result(error_type="quota" if exhausted else str(code), error=msg, quota=exhausted)
        except OSError as e:
            return result(error_type="connection", error=str(e))
    cached = usage.get("cachedContentTokenCount", 0) or 0
    out = (usage.get("candidatesTokenCount", 0) or 0) + (usage.get("thoughtsTokenCount", 0) or 0)
    tokens = {"input": usage.get("promptTokenCount", 0) or 0, "cached_input": cached, "output": out}
    usage_text = (f"in {tokens['input']:,} (cached {cached:,}), out {usage.get('candidatesTokenCount', 0) or 0:,}, "
                  f"thinking {usage.get('thoughtsTokenCount', 0) or 0:,}, level {level}")
    text = "".join(texts)
    if finish in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"):
        return result(text=text, model=model, usage=usage_text, tokens=tokens, stop_reason=finish,
                      error_type="refusal", error=f"blocked ({finish})")
    if finish == "MAX_TOKENS":
        return result(text=text, model=model, usage=usage_text, tokens=tokens, stop_reason=finish,
                      error_type="truncated", error="answer cut off at max output tokens")
    if finish != "STOP":
        return result(model=model, usage=usage_text, tokens=tokens, stop_reason=finish,
                      error_type="incomplete", error=f"no complete Gemini response (finishReason: {finish})")
    return result(ok=True, text=text, model=model, usage=usage_text, tokens=tokens, stop_reason=finish)


PROVIDERS = {"anthropic": anthropic_call, "openai": openai_call, "gemini": gemini_call}

if __name__ == "__main__":
    req = json.load(sys.stdin)
    PROVIDERS[req["provider"]](req)
