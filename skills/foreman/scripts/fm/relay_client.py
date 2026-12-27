"""Foreman's side of the relay (fm/relay_server.py): the credential, the encrypted client, the
receiver's resident watcher (`foreman watch <platform>`), the one-shot push commands and the
sender's turn (run.run_relay).

The credential is one base64url string: version byte 1, the 32-byte Ed25519 signing seed, the
server's OHTTP key configuration (2-byte length + bytes) and the relay URL (UTF-8). Whoever holds
it may send and receive tasks. `foreman relay connect CREDENTIAL [--name NAME]` stores it in
<config>/relay/relays.json (owner-only) with a random client ID; later commands name the relay by
that name (default: the URL's host), or use the last one connected.
"""
import json
import re
import secrets
import signal
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import relay_crypto as C
from . import relay_server as S
from . import store
from .providers import ACCOUNT_RE, MAIN

# Outbound HTTP of the Foreman app: one Chrome UA here (library defaults are often blocked).
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/143.0.0.0 Safari/537.36")
CREDENTIAL_VERSION = 1
POLL_SECONDS = 1.0


class RelayError(RuntimeError):
    pass


class Refused(RelayError):
    """The relay answered and refused; `status` is its HTTP status."""
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class Unreachable(RelayError):
    """No answer. `sent` says whether the request may have reached the relay (result unknown)."""
    def __init__(self, message, sent):
        super().__init__(message)
        self.sent = sent


# ---------------------------------------------------------------- settings and credential

def settings():
    """`relay` settings from the shipped defaults and the personal config only: a project's
    .foreman/config.json cannot point Foreman at another relay or port."""
    merged = {}
    for layer, _, data in store.layers():
        if layer != "project":
            merged = store._merge(merged, data)
    s = dict(merged.get("relay") or {})
    for key, low, high in (("port", 1, 65535), ("lease_seconds", 30, 86400), ("watch_grace_seconds", 1, 3600),
                           ("rate_per_minute", 10, 100000)):
        if isinstance(s.get(key), bool) or not isinstance(s.get(key), int) or not low <= s[key] <= high:
            raise RelayError(f"relay.{key} must be {low}-{high}")
    return s


def encode_credential(seed, key_config, url):
    body = bytes([CREDENTIAL_VERSION]) + seed + struct.pack(">H", len(key_config)) + key_config + url.encode("utf-8")
    return C.b64url(body)


def decode_credential(text):
    """-> (seed, key config bytes, url). Whitespace and line breaks from copying are ignored."""
    try:
        raw = C.unb64url(re.sub(r"\s+", "", text or ""))
        if len(raw) < 36 or raw[0] != CREDENTIAL_VERSION:
            raise ValueError
        seed = raw[1:33]
        (size,) = struct.unpack(">H", raw[33:35])
        config, url = raw[35:35 + size], raw[35 + size:].decode("utf-8")
        C.parse_keys(struct.pack(">H", len(config)) + config)
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "http" or not parsed.hostname or len(config) != size:
            raise ValueError
    except (ValueError, C.CryptoError, struct.error, UnicodeError):
        raise RelayError("that is not a Foreman relay credential (get one with `foreman relay credential` "
                         "on the relay host, or from `foreman relay deploy`)") from None
    return seed, config, url


def relays_file():
    return store.CONFIG_DIR / "relay" / "relays.json"


def _saved():
    try:
        data = json.loads(S.read_private(relays_file(), 1 << 20))
    except FileNotFoundError:
        return {"default": None, "relays": {}}
    except ValueError as e:
        raise RelayError(str(e)) from None
    return {"default": data.get("default"), "relays": data.get("relays") or {}}


NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def save(credential, name=None):
    """Store a credential (new, or replacing the copy under the same name); returns the name. The
    client ID of a name is kept, so a replaced credential continues the same conversations."""
    _seed, _config, url = decode_credential(credential)
    name = name or urllib.parse.urlsplit(url).hostname
    if not NAME_RE.fullmatch(name):
        raise RelayError("a relay name is letters, digits, . _ - (at most 64)")
    data = _saved()
    entry = data["relays"].get(name) or {"client_id": secrets.token_urlsafe(24)}
    entry["credential"] = re.sub(r"\s+", "", credential)
    data["relays"][name] = entry
    data["default"] = name
    S.write_private(relays_file(), S.wire(data), replace=True)
    return name


def client(name=None, timeout=60):
    """The Client for a saved relay: by name (or a URL host matching a saved one), else the default."""
    data = _saved()
    relays = data["relays"]
    if not relays:
        raise RelayError("not connected to a relay; run `foreman relay connect CREDENTIAL` "
                         "(the credential comes from `foreman relay deploy HOST`)")
    if name and name not in relays:
        hits = [n for n, e in relays.items() if urllib.parse.urlsplit(decode_credential(e["credential"])[2]).hostname == name]
        if len(hits) != 1:
            raise RelayError(f"no saved relay named '{name}' (saved: {', '.join(sorted(relays))})")
        name = hits[0]
    entry = relays[name or data["default"] or sorted(relays)[0]]
    seed, config, url = decode_credential(entry["credential"])
    return Client(url, config, seed, entry["client_id"], timeout)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    """One relay endpoint: every call is a signed Binary HTTP request inside an OHTTP envelope;
    the reply is opened with the same HPKE context. Never through a proxy (only ciphertext
    crosses the network, a proxy adds nothing)."""

    def __init__(self, url, key_config, seed, client_id, timeout=60):
        C.require()
        parsed = urllib.parse.urlsplit(url)
        self.url = f"http://{parsed.netloc}{S.GATEWAY}"
        self.authority = parsed.netloc
        (self.key,) = [k for k in C.parse_keys(struct.pack(">H", len(key_config)) + key_config)]
        self.seed, self.client_id, self.timeout = seed, client_id, timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(self, path, body=None, timeout=None):
        content = S.wire({**(body or {}), "client_id": self.client_id})
        header = [("content-type", "application/json")] + \
            C.sign(self.seed, "POST", path, content, int(time.time()), secrets.token_urlsafe(16))
        message, state = C.encapsulate_request(self.key, C.encode_request("POST", "http", self.authority, path,
                                                                          header, content))
        request = urllib.request.Request(self.url, data=message, method="POST",
                                         headers={"Content-Type": C.REQUEST_TYPE, "User-Agent": USER_AGENT})
        try:
            with self.opener.open(request, timeout=timeout or self.timeout) as response:
                kind = response.headers.get_content_type()
                raw = response.read(S.MAX_BODY + 1024)
        except urllib.error.HTTPError as e:
            if e.code == 400:
                raise RelayError(f"the relay at {self.authority} could not open the request: its keys were "
                                 "rotated; connect the new credential") from None
            raise Unreachable(f"the relay at {self.authority} answered HTTP {e.code}", sent=True) from None
        except urllib.error.URLError as e:
            refused = isinstance(e.reason, ConnectionRefusedError)
            raise Unreachable(f"no relay answers at {self.authority}", sent=not refused) from None
        except OSError:
            raise Unreachable(f"the relay at {self.authority} did not answer in time", sent=True) from None
        if kind != C.RESPONSE_TYPE:
            raise RelayError(f"{self.authority} did not answer as a Foreman relay")
        try:
            status, _fields, payload = C.decode_response(C.decapsulate_response(state, raw))
            reply = json.loads(payload.decode("utf-8"))
        except (C.CryptoError, UnicodeError, ValueError):
            raise RelayError(f"the reply from {self.authority} did not verify") from None
        if not isinstance(reply, dict):
            raise RelayError("unexpected reply from the relay")
        if status != 200:
            raise Refused(str(reply.get("error") or f"refused (status {status})"), status)
        return reply


def fetch_keys(url, timeout=10):
    """The public key configuration a relay serves (GET), for deploy's health check."""
    parsed = urllib.parse.urlsplit(url)
    request = urllib.request.Request(f"http://{parsed.netloc}{S.GATEWAY}", headers={"User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        return response.read(65536)


# ---------------------------------------------------------------- the receiver

# The receiving side's contract, printed in the watcher's "ready" line and in `foreman watch
# --help`, so whoever runs the watcher sees it without reading the docs.
RULES = (
    "Stream stdout (the pipe, or `tail -n +1 -f` its file); act on each line the moment it appears.",
    "Each task line is one unit: take task_id, conversation_id, model, effort, task and previous_agent_id "
    "from that same line only; never combine fields of different lines; never dispatch a task_id twice.",
    "Dispatch each task to a subagent at once (exact model and effort; if impossible, fail it) and keep "
    "reading for more tasks; many tasks and conversations run at the same time.",
    "One subagent per conversation_id; send later turns (previous_agent_id set) to that same subagent.",
    "The task line already carries the exact text: dispatch from it at once and check locally that the text "
    "given to the subagent equals that line's task field. Do not read the task again from the relay before "
    "dispatching (`foreman relay task` is only for recovering a line you lost).",
    'Push output as it is produced: {"task_id","conversation_id","seq":N,"output":"..."} with seq 1, 2, 3... '
    "per task (the same seq again is accepted once, so a retry never duplicates).",
    'End every task exactly once: {"task_id","conversation_id","answer":"..."} (or {"done":true}) when it '
    'finished, {"task_id","conversation_id","error":"..."} when it could not run; add "agent_id" (the subagent).',
    "Every push carries both IDs from that task's own line; a wrong conversation_id is refused and nothing is "
    "recorded. Never push one task's output to another task.",
    "Check running subagents every few minutes and push their progress as output.",
    'A {"type":"cancel"} line means the sender withdrew that task: stop its subagent, push nothing more.',
    "Pushes also work from any shell: `foreman relay output|done|fail TASK_ID --conversation-id ID ...`.",
    "Keep the watcher and its stdin open; never restart it per task.",
    "Turn-based Dot host policy (external supervisor): run receivers in native subagents; start one successor every "
    "5 minutes for the same queue, with no fixed receiver cap. Each receiver defaults to 8 unfinished tasks "
    "(platforms.<name>.watch_max_active); dispatch asynchronously. Stop new claims 300 s after process startup. "
    "Exit at or after 315 s from startup only if currently idle; if busy, drain outstanding work and exit as soon "
    "as idle, without restarting the timer. CLI --timeout is a fixed runtime limit, not this policy.",
    "After Foreman is updated, restart completely: stop the watcher and its tail -f, start a new watcher with "
    "fresh files and a new tail -f on its new output.",
)


def accounts_of(value):
    """`--account a,b` -> ['a', 'b'] (default account when empty)."""
    names = []
    for word in re.split(r"[,\s]+", value or ""):
        word = word.strip().lower()
        if not word:
            continue
        word = MAIN if word in ("default", "默认") else word
        if not ACCOUNT_RE.fullmatch(word):
            raise RelayError(f"invalid account name '{word}' (lowercase letters, digits, - and _)")
        names.append(word)
    return list(dict.fromkeys(names)) or [MAIN]


def push(peer, message):
    """One push from the watcher's stdin or a CLI command. -> the relay's reply."""
    if not isinstance(message, dict):
        raise RelayError("a push is a JSON object")
    kinds = [k for k in ("output", "answer", "error", "done") if k in message]
    if len(kinds) != 1:
        raise RelayError('a push has exactly one of "output" (with "seq"), "answer", "error" or "done"')
    base = {"task_id": message.get("task_id"), "conversation_id": message.get("conversation_id")}
    if message.get("agent_id") is not None:
        base["agent_id"] = message["agent_id"]
    if not isinstance(base["conversation_id"], str) or not base["conversation_id"]:
        raise RelayError("give the task's conversation_id with every push (from the same task line)")
    kind = kinds[0]
    if kind == "output":
        return peer.call("/v1/output", {**base, "seq": message.get("seq"), "text": message["output"]})
    if kind == "error":
        return peer.call("/v1/finish", {**base, "status": "failed", "error": message["error"]})
    if kind == "answer":
        return peer.call("/v1/finish", {**base, "status": "done", "answer": message["answer"]})
    if message["done"] is not True:
        raise RelayError('"done" must be true')
    return peer.call("/v1/finish", {**base, "status": "done"})


class Watcher:
    """One resident `foreman watch <platform>`: the main thread long-polls and prints task and
    cancel lines; a reader thread takes push lines from stdin. Lines are written whole."""

    def __init__(self, peer, platform, accounts, models, max_active):
        self.peer, self.platform, self.accounts, self.models = peer, platform, accounts, models
        self.max_active = max_active
        self.id = uuid.uuid4().hex
        self.lock = threading.Lock()

    def emit(self, line):
        with self.lock:
            sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def run(self, end):
        first, lost = True, 0
        try:
            while True:
                left = None if end is None else max(0.0, end - time.monotonic())
                window = 0 if first else S.WATCH_WINDOW if left is None else min(S.WATCH_WINDOW, left)
                arguments = {"watcher_id": self.id, "platform": self.platform, "accounts": self.accounts,
                             "timeout_seconds": window, "max_active": self.max_active}
                if self.models is not None:
                    arguments["models"] = self.models
                try:
                    result = self.peer.call("/v1/watch", arguments, timeout=window + 30)
                    lost = 0
                except Unreachable:
                    # A claim whose reply was lost stays with this client and is never handed to
                    # another receiver; the relay shows it as stalled, the sender may cancel it.
                    lost += 1
                    if first or lost > 20:
                        raise
                    time.sleep(min(30, 2 ** lost))
                    continue
                if first:
                    first = False
                    self.emit({"type": "ready", "platform": self.platform, "accounts": self.accounts,
                               "watcher": self.id, "rules": list(RULES)})
                    threading.Thread(target=self.read_pushes, daemon=True).start()
                for cancelled in result.get("cancelled") or []:
                    self.emit({"type": "cancel", **cancelled})
                if result.get("task"):
                    self.emit({"type": "task", **result["task"]})
                if end is not None and time.monotonic() >= end:
                    return
        finally:
            try:
                self.peer.call("/v1/leave", {"watcher_id": self.id}, timeout=5)
            except RelayError:
                pass                     # nothing to tell: the relay forgets an absent watcher

    def read_pushes(self):
        for line in sys.stdin:
            if not line.strip():
                continue
            message = None
            try:
                message = json.loads(line)
                reply = push(self.peer, message)
                ack = {"type": "ack", "task_id": message.get("task_id"), "status": reply.get("status")}
                if "seq" in reply:
                    ack["seq"] = reply["seq"]
                self.emit(ack)
            except (ValueError, RelayError) as e:
                task = message.get("task_id") if isinstance(message, dict) else None
                self.emit({"type": "error", "task_id": task, "error": str(e)})


def watch(platform, accounts, models, timeout, relay=None, max_active=8):
    """`foreman watch <platform>`: resident until Ctrl-C, SIGTERM or --timeout. Tasks this watcher
    printed and nobody finished stay claimed by this client (pushes from any shell still work);
    they are never handed to another receiver."""
    try:
        models = S.model_ids(models.split(",")) if models is not None else None
    except ValueError as e:
        raise RelayError(str(e)) from None
    if timeout is not None and not 0 <= timeout <= 7 * 86400:
        raise RelayError("--timeout must be 0-604800 seconds")
    watcher = Watcher(client(relay, timeout=S.WATCH_WINDOW + 30), platform, accounts_of(accounts), models,
                      max_active)
    previous = signal.signal(signal.SIGTERM, _terminate) if hasattr(signal, "SIGTERM") else None
    try:
        watcher.run(None if timeout is None else time.monotonic() + timeout)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    return 0


def _terminate(signum, frame):
    raise SystemExit(128 + signum)


# ---------------------------------------------------------------- the sender

def submit(peer, platform, account, conversation, model, effort, mode, task, queue_seconds):
    """Queue one turn; retried with the same request ID while the result is unknown, so it is
    queued at most once. -> the task view."""
    arguments = {"request_id": uuid.uuid4().hex, "platform": platform, "account": account,
                 "conversation_id": conversation, "model": model, "effort": effort, "mode": mode, "task": task,
                 "queue_seconds": queue_seconds}
    for attempt in range(5):
        try:
            return peer.call("/v1/submit", arguments)
        except Unreachable as e:
            if not e.sent or attempt == 4:
                raise
            time.sleep(1 + attempt)


def run_turn(platform, account, conversation, model, effort, mode, task, timeout, say, background=False, relay=None):
    """One turn for a sender. -> (kind, answer, error, view); never raises a RelayError.
    kind: ok | failed | timeout | setup | submitted. Only "setup" means the task was certainly not
    queued. In the background the task is only submitted; otherwise its output streams to `say`
    as it arrives until it ends."""
    if len(task) > S.MAX_TEXT:
        return "setup", None, f"the task is {len(task)} characters; the relay takes at most {S.MAX_TEXT}", None
    try:
        peer = client(relay)
        view = submit(peer, platform, account, conversation, model, effort, mode, task, max(1, int(timeout)))
    except Refused as e:
        return "setup", None, str(e), None
    except Unreachable as e:
        if not e.sent:
            return "setup", None, str(e), None
        return "failed", None, f"{e}; the task may have been queued", None
    except (RelayError, RuntimeError) as e:
        return "setup", None, str(e), None
    task_id = view["task_id"]
    if background:
        return "submitted", None, None, view
    if not view.get("online"):
        say(f"task {task_id} queued; no receiver of {platform}/{account} is online yet")
    deadline = time.monotonic() + timeout
    after, chunks, shown, lost_since = 0, [], None, None
    try:
        while True:
            if view["status"] != shown:
                shown = view["status"]
                say(f"task {task_id} {shown} ({platform}/{account}, {model}, {effort})")
            if view.get("complete"):
                break
            if time.monotonic() >= deadline:
                _cancel(peer, task_id)
                return "timeout", "".join(chunks), f"no end within {timeout:g}s; task {task_id} was cancelled", view
            wait = max(0.0, min(S.TAIL_WINDOW, deadline - time.monotonic()))
            try:
                view = peer.call("/v1/tail", {"task_id": task_id, "after": after, "wait_seconds": wait},
                                 timeout=wait + 30)
                lost_since = None
            except Unreachable:
                lost_since = lost_since or time.monotonic()
                if time.monotonic() - lost_since > 300:
                    return "failed", "".join(chunks), (f"the relay stopped answering while task {task_id} was "
                                                       f"{shown}; `foreman relay tail {task_id}` resumes"), view
                time.sleep(POLL_SECONDS)
                continue
            except RelayError as e:
                return "failed", "".join(chunks), f"task {task_id}: {e}", view
            for out in view.get("outputs") or []:
                chunks.append(out["text"])
                say(out["text"].rstrip("\n"))
                after = out["seq"]
    except BaseException:
        _cancel(peer, task_id)           # interrupted: the task is withdrawn, not left running
        raise
    if view["status"] == "done":
        return "ok", view.get("answer") if view.get("answer") is not None else "".join(chunks), None, view
    return "failed", "".join(chunks), f"task {task_id} {view['status']}: {view.get('error') or 'no answer'}", view


def _cancel(peer, task_id):
    try:
        peer.call("/v1/cancel", {"task_id": task_id}, timeout=10)
    except RelayError:
        pass


def registry(platform, relay=None):
    """[{platform, account, models, online, receivers, unfinished}] for one platform."""
    return client(relay, timeout=10).call("/v1/registry", {"platform": platform})["accounts"]
