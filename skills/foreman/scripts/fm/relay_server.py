"""The Foreman relay: a resident HTTP server that carries tasks from any number of senders to any
number of receivers (e.g. Dot chats running `foreman watch dot`), and their output back. It is a
personal service: the relay, its senders and its receivers belong to one owner.

Transport is plain HTTP on one port; all protection is in the message (fm/relay_crypto.py): each
request is an Oblivious HTTP request (RFC 9458) to POST /.well-known/ohttp-gateway (RFC 9540)
carrying a Binary HTTP request (RFC 9292) signed with the relay's shared Ed25519 key (RFC 9421).
GET on the same path returns the public key configuration (application/ohttp-keys).

One credential (fm/relay_client.py: address, server key configuration, signing seed) lets its
holder send tasks and receive them. Each client puts a random client ID in its signed body; the
relay uses it for routing only (a follow-up prefers the receiver of the previous turn, a receiver
pushes only for tasks it claimed). `foreman relay rotate` replaces both keys.

A receiver declares the platform and accounts it serves when its watch starts. Many receivers may
serve one platform/account; each task is claimed by exactly one (one SQLite transaction).

Anti-replay: a signature is accepted while |server time - created| <= 15 minutes; nonces are
remembered in memory for 30 minutes, at most 100,000 of them. When the store is full of live
nonces, new requests are refused (503) rather than forgetting a live nonce. Nothing about nonces is
written to disk.

Tasks, outputs and conversations live in SQLite (<data>/relay/relay.sqlite3). A receiver's
long-poll keeps the leases of the tasks it holds; a task whose lease ended is shown as "stalled"
and is never handed to another receiver (it may already have run).
"""
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import relay_crypto as C

GATEWAY = "/.well-known/ohttp-gateway"
# One line per request with metadata only (operation, status, time, IDs); never task text, answers or
# keys. `foreman relay serve` sends it to stderr, so systemd keeps it in the journal.
LOG = logging.getLogger("foreman.relay")
KEYS_TYPE = "application/ohttp-keys"
BUNDLE = "/foreman.tgz"                # the Foreman bundle deploy installed, for the python3-only line
SIGNATURE_WINDOW = 15 * 60          # |server time - created| allowed, seconds
NONCE_TTL = 30 * 60                 # how long a nonce is remembered
NONCE_CAP = 100_000
MAX_TEXT = 2_000_000                # task, answer, error or one output chunk, in characters
MAX_BODY = 6 * MAX_TEXT + 64 * 1024 # JSON escaping takes at most 6 bytes per character
MAX_ACTIVE = 1024                   # queued + claimed tasks across all senders
MAX_CHUNKS = 100_000                # output chunks per task
TAIL_BYTES = 4_000_000              # output text one tail reply carries at most
WATCH_WINDOW = 25                   # longest receiver long-poll, seconds
TAIL_WINDOW = 25                    # longest sender long-poll, seconds
MAX_POLLS = 192                     # long-polls held at once (each holds a thread)
MAX_THREADS = MAX_POLLS + 32
MAX_HELD = 64                       # claimed tasks one watcher may hold at once
MAX_MODELS = 64
RETENTION = 7 * 24 * 60 * 60        # finished tasks and their output, for late status/tail reads
STALL_LIMIT = 24 * 60 * 60          # a stalled task expires this long after its lease ended
CONVERSATION_RETENTION = 30 * 24 * 60 * 60
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODES = ("read", "write", "full")
TERMINAL = ("done", "failed", "cancelled", "expired")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}\Z")                  # platforms and accounts
TASK_ID = re.compile(r"[a-f0-9]{32}\Z")
HANDLE = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")                   # request, conversation, watcher IDs
NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,127}\Z")
AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}\Z")


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def text(value, name, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
        raise Problem(400, f"{name} must be nonempty text of at most {MAX_TEXT} characters")
    return value


def pattern(value, regex, name):
    if not isinstance(value, str) or not regex.fullmatch(value.strip()):
        raise Problem(400, f"invalid {name}")
    return value.strip()


def name_of(value, what):
    """A platform or account name: case-insensitive on input, lowercase inside."""
    return pattern(value.lower() if isinstance(value, str) else value, NAME, what)


def fields(args, allowed, required=()):
    if not isinstance(args, dict) or not set(args) <= set(allowed) or not set(required) <= set(args):
        raise Problem(400, "invalid request fields")
    return args


def number(value, low, high, name, integer=False):
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)) or not low <= value <= high:
        raise Problem(400, f"{name} must be {low}-{high}")
    return value


def model_ids(values):
    """1..MAX_MODELS distinct model IDs, order kept."""
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_MODELS:
        raise ValueError(f"give 1-{MAX_MODELS} model IDs")
    out = []
    for value in values:
        value = value.strip() if isinstance(value, str) else value
        if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
            raise ValueError(f"invalid model ID {value!r}")
        if value not in out:
            out.append(value)
    return out


# ---------------------------------------------------------------- private files

def private_dir(path):
    """An owner-only directory that is not a symlink (each missing level is created private)."""
    path = Path(path)
    if not path.exists():
        private_dir(path.parent) if not path.parent.exists() else None
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError(f"{path} must be a private directory (0700, owned by you, no symlink)")
    return path


def read_private(path, maximum=64 * 1024):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
            raise ValueError(f"{path} must be an owner-only regular file")
        value = stream.read(maximum + 1)
    if len(value) > maximum:
        raise ValueError(f"{path} exceeds its size limit")
    return value


def write_private(path, data, replace=False):
    """Write an owner-only file atomically. Without `replace`, FileExistsError when it exists
    (another process won the race: its file is complete, never half-written)."""
    path = Path(path)
    private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


class Keys:
    """The relay's two secrets in <directory>/keys.json (owner-only): the gateway's HPKE key and
    the shared Ed25519 signing seed. Created on first use; `rotate` replaces both."""

    def __init__(self, directory):
        self.path = Path(directory) / "keys.json"

    @staticmethod
    def _fresh():
        key_id, private = C.ServerKey.generate()
        return wire({"hpke_key_id": key_id, "hpke_private": C.b64url(private),
                     "signing_seed": C.b64url(C.new_private_key())})

    def load(self):
        """-> (ServerKey, signing seed)."""
        try:
            write_private(self.path, self._fresh())
        except FileExistsError:
            pass
        try:
            stored = json.loads(read_private(self.path))
            return (C.ServerKey(int(stored["hpke_key_id"]), C.unb64url(stored["hpke_private"])),
                    C.unb64url(stored["signing_seed"]))
        except (ValueError, KeyError, TypeError, C.CryptoError):
            raise ValueError(f"the relay keys {self.path} are unreadable") from None

    def rotate(self):
        write_private(self.path, self._fresh(), replace=True)
        return self.load()


# ---------------------------------------------------------------- in-memory guards

class NonceCache:
    """(client, nonce) pairs seen within NONCE_TTL. Insertion order is expiry order, so expired
    entries are dropped from the front. When full of live entries, admit() refuses instead of
    evicting a nonce that could still be replayed."""

    def __init__(self, cap=NONCE_CAP, ttl=NONCE_TTL):
        self.cap, self.ttl = cap, ttl
        self.seen = OrderedDict()
        self.lock = threading.Lock()

    def admit(self, client, nonce, now):
        key = (client, nonce)
        with self.lock:
            while self.seen:
                first, expires = next(iter(self.seen.items()))
                if expires > now:
                    break
                del self.seen[first]
            if key in self.seen:
                raise Problem(401, "replayed request (nonce already used)")
            if len(self.seen) >= self.cap:
                raise Problem(503, "the relay is busy (too many recent requests); retry later")
            self.seen[key] = now + self.ttl


class RateLimit:
    """Requests per client ID and per source address per minute, a sliding window kept in memory."""

    def __init__(self, per_minute):
        self.per_minute = per_minute
        self.hits = {}
        self.lock = threading.Lock()

    def admit(self, who, now, factor=1):
        with self.lock:
            recent = [t for t in self.hits.get(who, ()) if t > now - 60]
            if len(recent) >= self.per_minute * factor:
                self.hits[who] = recent
                raise Problem(429, "too many requests; slow down")
            recent.append(now)
            self.hits[who] = recent
            if len(self.hits) > 4096:
                for k in [k for k, v in self.hits.items() if not v or v[-1] <= now - 60]:
                    del self.hits[k]


# ---------------------------------------------------------------- the store

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, sender TEXT NOT NULL, request_id TEXT NOT NULL, request_hash TEXT NOT NULL,
  platform TEXT NOT NULL, account TEXT NOT NULL, conversation TEXT NOT NULL, model TEXT NOT NULL,
  effort TEXT NOT NULL, mode TEXT NOT NULL, task TEXT NOT NULL, status TEXT NOT NULL,
  created INTEGER NOT NULL, queue_deadline INTEGER NOT NULL, claimed INTEGER, lease_until INTEGER,
  receiver TEXT, watcher TEXT, finished INTEGER, answer TEXT, error TEXT, agent_id TEXT,
  last_seq INTEGER NOT NULL DEFAULT 0, updated INTEGER NOT NULL, cancel_seen INTEGER NOT NULL DEFAULT 0,
  UNIQUE(sender, request_id)
);
CREATE INDEX IF NOT EXISTS tasks_queued ON tasks(platform, account, status, created);
CREATE INDEX IF NOT EXISTS tasks_by_conversation ON tasks(conversation, status);
CREATE INDEX IF NOT EXISTS tasks_by_receiver ON tasks(receiver, status);
CREATE TABLE IF NOT EXISTS outputs (
  task_id TEXT NOT NULL, seq INTEGER NOT NULL, text TEXT NOT NULL, created INTEGER NOT NULL,
  PRIMARY KEY(task_id, seq)
);
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, sender TEXT NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
  agent_id TEXT, receiver TEXT, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS registry (
  platform TEXT NOT NULL, account TEXT NOT NULL, models TEXT NOT NULL, updated INTEGER NOT NULL,
  PRIMARY KEY(platform, account)
);
"""


class Store:
    """The SQLite file. Each call opens its own connection, one per server thread."""

    def __init__(self, database):
        self.file = Path(database)
        private_dir(self.file.parent)
        try:
            os.close(os.open(self.file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            info = self.file.lstat()
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o077):
                raise ValueError(f"{self.file} must be an owner-only regular file (no symlink)") from None
        with self.connection() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.file, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")


# ---------------------------------------------------------------- the relay

class Relay:
    """Authentication, the task queue and the operations over them."""

    def __init__(self, store, key, signing_public, *, lease=300, grace=90, rate_per_minute=1200, clock=time.time):
        self.store, self.key, self.signing_public = store, key, signing_public
        self.keyid = C.key_id(signing_public)
        self.keys_media = C.keys_media([key.config()])
        self.lease, self.grace, self.clock = lease, grace, clock
        self.nonces = NonceCache()
        self.rate = RateLimit(rate_per_minute)
        self.changed = threading.Condition()
        self.generation = 0
        self.lock = threading.Lock()         # guards `watchers`; never held across database work
        self.watchers = {}                   # watcher_id -> {client, platform, accounts, models, polling, seen, left}
        self.polls = threading.BoundedSemaphore(MAX_POLLS)
        self.operations = {
            "/v1/submit": self.submit, "/v1/status": self.status,
            "/v1/tail": self.tail, "/v1/cancel": self.cancel,
            "/v1/registry": self.registry,
            "/v1/watch": self.watch, "/v1/task": self.read_task,
            "/v1/bind": self.bind, "/v1/output": self.output,
            "/v1/finish": self.finish, "/v1/leave": self.leave,
        }

    def now(self):
        return int(self.clock())

    # ---- the message layer

    def handle_encapsulated(self, message, source="", connected=lambda: True):
        """An encapsulated request -> encapsulated response. Raises C.CryptoError when the message
        does not open (no response can be encrypted then)."""
        inner, state = self.key.decapsulate(message)
        status, body = self.handle(*C.decode_request(inner), source=source, connected=connected)
        reply = C.encode_response(status, [("content-type", "application/json"), ("cache-control", "no-store")],
                                  wire(body))
        return C.encapsulate_response(state, reply)

    def handle(self, method, scheme, authority, path, header, content, source="", connected=lambda: True):
        """One decrypted request, signed with the relay's shared key. The client ID inside the
        signed body says which sender or receiver it is: it routes follow-ups and binds pushes to
        the receiver that claimed a task. It is not a security boundary: whoever holds the
        credential may do everything."""
        meta = {}
        started = time.monotonic()
        status, body = self._dispatch(method, path, header, content, source, connected, meta)
        task = meta.get("task_id")
        if isinstance(body, dict) and not task:
            task = body.get("task_id") or (body.get("task") or {}).get("task_id")
        LOG.info("%s %s %d %dms client=%s task=%s%s", source or "-", path, status,
                 (time.monotonic() - started) * 1000, (meta.get("client") or "-")[:8], task or "-",
                 f" error={body['error']!r}" if status != 200 and isinstance(body, dict) and body.get("error") else "")
        return status, body

    def _dispatch(self, method, path, header, content, source, connected, meta):
        try:
            if method != "POST" or path not in self.operations:
                raise Problem(404, "unknown operation")
            operation = self.operations[path]
            try:
                signed = C.verify(header, method, path, content)
            except C.CryptoError as e:
                raise Problem(401, f"authentication failed: {e}") from None
            now = self.clock()
            if abs(now - signed["created"]) > SIGNATURE_WINDOW:
                raise Problem(401, "the signature is outside the 15-minute window (check the clocks)")
            pattern(signed["nonce"], NONCE, "signature nonce")
            if not hmac.compare_digest(signed["keyid"].encode(), self.keyid.encode()):
                raise Problem(401, "unknown key (the relay's keys may have been rotated: get the new "
                                   "credential with `foreman relay credential`)")
            try:
                signed["verify"](self.signing_public)
            except C.CryptoError as e:
                raise Problem(401, f"authentication failed: {e}") from None
            self.nonces.admit(signed["keyid"], signed["nonce"], now)
            if not any(n == "content-type" and v.split(";")[0].strip().lower() == "application/json"
                       for n, v in header):
                raise Problem(415, "Content-Type must be application/json")
            try:
                args = json.loads(content.decode("utf-8"), parse_constant=_reject_constant) if content else {}
            except (UnicodeError, ValueError, RecursionError):
                raise Problem(400, "the body is not JSON") from None
            if not isinstance(args, dict):
                raise Problem(400, "the body must be a JSON object")
            client = pattern(args.pop("client_id", None), HANDLE, "client_id")
            meta["client"] = client
            if isinstance(args.get("task_id"), str):
                meta["task_id"] = args["task_id"][:64]
            self.rate.admit("client:" + client, now)
            if source:
                self.rate.admit("ip:" + source, now, factor=4)
            if path == "/v1/watch":
                return 200, operation(args, client, connected)
            return 200, operation(args, client)
        except Problem as e:
            return e.code, {"error": str(e)}
        except sqlite3.Error:
            return 503, {"error": "the relay store is temporarily unavailable"}

    # ---- housekeeping

    def _notify(self):
        with self.changed:
            self.generation += 1
            self.changed.notify_all()

    def _wait(self, seen, seconds):
        with self.changed:
            if self.generation == seen:
                self.changed.wait(seconds)

    def expire(self, db, now):
        db.execute("UPDATE tasks SET status='expired', finished=?, updated=?, task='', error=? "
                   "WHERE status='queued' AND queue_deadline<=?",
                   (now, now, "no receiver claimed the task before its queue time ended; it was not run", now))
        db.execute("UPDATE tasks SET status='expired', finished=?, updated=?, task='', error=? "
                   "WHERE status='claimed' AND lease_until<=?",
                   (now, now, "its receiver stopped reporting long ago; the task was not run again", now - STALL_LIMIT))
        old = now - RETENTION
        db.execute("DELETE FROM outputs WHERE task_id IN (SELECT id FROM tasks WHERE finished IS NOT NULL AND finished<=?)",
                   (old,))
        db.execute("DELETE FROM tasks WHERE finished IS NOT NULL AND finished<=?", (old,))
        db.execute("DELETE FROM conversations WHERE updated<=? AND id NOT IN "
                   "(SELECT conversation FROM tasks WHERE status IN ('queued','claimed'))", (now - CONVERSATION_RETENTION,))

    def _present(self, w, now):
        return not w["left"] and (w["polling"] > 0 or now - w["seen"] <= self.grace)

    def _serving(self, now):
        """{(platform, account): {receiver clients}} of present watchers; forgets absent ones."""
        out = {}
        with self.lock:
            for key in [k for k, w in self.watchers.items() if w["polling"] <= 0 and not self._present(w, now)]:
                del self.watchers[key]
            for w in self.watchers.values():
                if self._present(w, now):
                    for account in w["accounts"]:
                        out.setdefault((w["platform"], account), set()).add(w["client"])
        return out

    # ---- views

    def view(self, row, now):
        status = row["status"]
        if status == "claimed" and row["lease_until"] is not None and row["lease_until"] <= now:
            status = "stalled"
        out = {"task_id": row["id"], "status": status, "platform": row["platform"], "account": row["account"],
               "conversation_id": row["conversation"], "model": row["model"], "effort": row["effort"],
               "mode": row["mode"], "created": row["created"], "claimed": row["claimed"],
               "finished": row["finished"], "updated": row["updated"], "last_seq": row["last_seq"]}
        for key in ("answer", "error", "agent_id"):
            if row[key] is not None:
                out[key] = row[key]
        return out

    def _row(self, db, task_id):
        row = db.execute("SELECT * FROM tasks WHERE id=?", (pattern(task_id, TASK_ID, "task ID"),)).fetchone()
        if row is None:
            raise Problem(404, "unknown task")
        return row

    # ---- sender operations

    def submit(self, args, client):
        keys = ("request_id", "platform", "account", "conversation_id", "model", "effort", "mode", "task",
                "queue_seconds")
        fields(args, keys, keys)
        request = pattern(args["request_id"], HANDLE, "request ID")
        platform, account = name_of(args["platform"], "platform"), name_of(args["account"], "account")
        conversation = pattern(args["conversation_id"], HANDLE, "conversation ID")
        model = pattern(args["model"], MODEL_ID, "model ID")
        if args["effort"] not in EFFORTS or args["mode"] not in MODES:
            raise Problem(400, "invalid effort or mode")
        task = text(args["task"], "task")
        wait = number(args["queue_seconds"], 1, 7 * 86400, "queue_seconds")
        identity = hashlib.sha256(wire([platform, account, conversation, model, args["effort"], args["mode"],
                                        task])).hexdigest()
        now = self.now()
        with self.store.transaction() as db:
            self.expire(db, now)
            old = db.execute("SELECT * FROM tasks WHERE sender=? AND request_id=?", (client, request)).fetchone()
            if old:
                # A retried submission returns the task it created; it never queues it twice.
                if not hmac.compare_digest(old["request_hash"], identity):
                    raise Problem(409, "request ID already used for a different task")
                return self.view(old, now)
            known = db.execute("SELECT models FROM registry WHERE platform=? AND account=?",
                               (platform, account)).fetchone()
            if known is None:
                raise Problem(409, f"no receiver has served {platform}/{account} yet; on the receiving side run: "
                                   f"foreman watch {platform} --account {account} --models ID,...")
            if model not in json.loads(known["models"]):
                raise Problem(409, f"no receiver of {platform}/{account} registered model {model} "
                                   f"(registered: {', '.join(json.loads(known['models']))})")
            owner = db.execute("SELECT * FROM conversations WHERE id=?", (conversation,)).fetchone()
            if owner and (owner["platform"], owner["account"]) != (platform, account):
                raise Problem(409, f"the conversation belongs to {owner['platform']}/{owner['account']}")
            if db.execute("SELECT 1 FROM tasks WHERE conversation=? AND status IN ('queued','claimed')",
                          (conversation,)).fetchone():
                raise Problem(409, "the conversation already has an unfinished task; turns run one at a time")
            if db.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','claimed')").fetchone()[0] >= MAX_ACTIVE:
                raise Problem(429, "the relay queue is full")
            task_id = secrets.token_hex(16)
            db.execute("INSERT INTO tasks(id,sender,request_id,request_hash,platform,account,conversation,model,"
                       "effort,mode,task,status,created,queue_deadline,updated) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)",
                       (task_id, client, request, identity, platform, account, conversation, model, args["effort"],
                        args["mode"], task, now, now + int(wait), now))
            if owner is None:
                db.execute("INSERT INTO conversations(id,sender,platform,account,updated) VALUES(?,?,?,?,?)",
                           (conversation, client, platform, account, now))
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        self._notify()
        out = self.view(row, now)
        out["online"] = (platform, account) in self._serving(self.clock())
        return out

    def status(self, args, client):
        fields(args, ("task_id", "conversation_id"))
        if ("task_id" in args) == ("conversation_id" in args):
            raise Problem(400, "give task_id or conversation_id")
        now = self.now()
        with self.store.transaction() as db:
            self.expire(db, now)
            if "task_id" in args:
                row = self._row(db, args["task_id"])
            else:
                row = db.execute("SELECT * FROM tasks WHERE conversation=? ORDER BY created DESC, rowid DESC LIMIT 1",
                                 (pattern(args["conversation_id"], HANDLE, "conversation ID"),)).fetchone()
                if row is None:
                    raise Problem(404, "unknown conversation")
        out = self.view(row, now)
        out["online"] = (row["platform"], row["account"]) in self._serving(self.clock())
        return out

    def tail(self, args, client):
        """Outputs after `after`, waiting up to `wait_seconds` for one (or for the task to end)."""
        fields(args, ("task_id", "after", "wait_seconds"), ("task_id",))
        after = number(args.get("after", 0), 0, MAX_CHUNKS, "after", integer=True)
        window = number(args.get("wait_seconds", 0), 0, TAIL_WINDOW, "wait_seconds")
        waiting = window > 0 and self.polls.acquire(blocking=False)
        end = time.monotonic() + window
        try:
            while True:
                with self.changed:
                    seen = self.generation
                now = self.now()
                with self.store.transaction() as db:
                    self.expire(db, now)
                    row = self._row(db, args["task_id"])
                    outputs, size = [], 0
                    for out in db.execute("SELECT seq, text, created FROM outputs WHERE task_id=? AND seq>? "
                                          "ORDER BY seq", (row["id"], after)):
                        if outputs and size + len(out["text"]) > TAIL_BYTES:
                            break
                        outputs.append(dict(out))
                        size += len(out["text"])
                remaining = end - time.monotonic()
                if outputs or row["status"] in TERMINAL or not waiting or remaining <= 0:
                    result = self.view(row, now)
                    result["outputs"] = outputs
                    result["complete"] = row["status"] in TERMINAL and (not outputs or outputs[-1]["seq"] >= row["last_seq"])
                    return result
                self._wait(seen, min(remaining, 1.0))
        finally:
            if waiting:
                self.polls.release()

    def cancel(self, args, client):
        fields(args, ("task_id",), ("task_id",))
        now = self.now()
        with self.store.transaction() as db:
            self.expire(db, now)
            row = self._row(db, args["task_id"])
            if row["status"] in ("queued", "claimed"):
                # A queued task never reaches a receiver; a claimed one is announced to its receiver.
                db.execute("UPDATE tasks SET status='cancelled', finished=?, updated=?, error=?, cancel_seen=? "
                           "WHERE id=?", (now, now, "cancelled by its sender", 1 if row["status"] == "queued" else 0,
                                          row["id"]))
                row = db.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
        self._notify()
        return self.view(row, now)

    def registry(self, args, client):
        fields(args, ("platform",))
        platform = name_of(args["platform"], "platform") if "platform" in args else None
        now = self.now()
        serving = self._serving(self.clock())
        with self.store.transaction() as db:
            self.expire(db, now)
            stored = db.execute("SELECT * FROM registry" + (" WHERE platform=?" if platform else ""),
                                (platform,) if platform else ()).fetchall()
            active = {(r[0], r[1]): r[2] for r in db.execute(
                "SELECT platform, account, count(*) FROM tasks WHERE status IN ('queued','claimed') "
                "GROUP BY platform, account")}
        return {"accounts": [{"platform": r["platform"], "account": r["account"], "models": json.loads(r["models"]),
                              "online": (r["platform"], r["account"]) in serving,
                              "receivers": len(serving.get((r["platform"], r["account"]), ())),
                              "unfinished": active.get((r["platform"], r["account"]), 0)}
                             for r in sorted(stored, key=lambda r: (r["platform"], r["account"]))]}

    # ---- receiver operations

    def _touch(self, watcher_id, client, platform=None, accounts=None, models=None, polling=0):
        with self.lock:
            w = self.watchers.get(watcher_id)
            if w is None:
                if accounts is None:
                    return
                w = self.watchers[watcher_id] = {"client": client, "platform": platform, "accounts": accounts,
                                                 "models": models, "polling": 0, "seen": 0, "left": False}
            if w["client"] != client:
                raise Problem(409, "that watcher ID belongs to another key")
            if accounts is not None:
                w.update(platform=platform, accounts=accounts, models=models, left=False)
            w["polling"] += polling
            w["seen"] = self.clock()

    def _left(self, watcher_id):
        with self.lock:
            return self.watchers.get(watcher_id, {}).get("left", False)

    def _claim_payload(self, db, row):
        previous = db.execute("SELECT agent_id FROM conversations WHERE id=?", (row["conversation"],)).fetchone()
        return {"task_id": row["id"], "platform": row["platform"], "account": row["account"],
                "conversation_id": row["conversation"], "model": row["model"], "effort": row["effort"],
                "mode": row["mode"], "task": row["task"], "previous_agent_id": previous[0] if previous else None,
                "next_seq": row["last_seq"] + 1}

    def watch(self, args, client, connected=lambda: True):
        """A receiver's long-poll: claims one task for it, or reports cancellations of tasks its key
        holds, or times out. Every poll renews the leases of the tasks the key holds."""
        fields(args, ("watcher_id", "platform", "accounts", "models", "max_active", "timeout_seconds"),
               ("watcher_id", "platform", "accounts"))
        watcher = pattern(args["watcher_id"], HANDLE, "watcher ID")
        platform = name_of(args["platform"], "platform")
        accounts = args["accounts"]
        if not isinstance(accounts, list) or not 1 <= len(accounts) <= 64:
            raise Problem(400, "accounts must list 1-64 names")
        accounts = list(dict.fromkeys(name_of(a, "account") for a in accounts))
        limit = number(args.get("max_active", 1), 1, MAX_HELD, "max_active", integer=True)
        window = number(args.get("timeout_seconds", WATCH_WINDOW), 0, WATCH_WINDOW, "timeout_seconds")
        now = self.now()
        offered = {}
        with self.store.transaction() as db:
            if "models" in args:
                try:
                    models = model_ids(args["models"])
                except ValueError as e:
                    raise Problem(400, str(e)) from None
                for account in accounts:
                    db.execute("INSERT INTO registry VALUES(?,?,?,?) ON CONFLICT(platform, account) DO UPDATE SET "
                               "models=excluded.models, updated=excluded.updated",
                               (platform, account, json.dumps(models), now))
                    offered[account] = models
            else:
                for account in accounts:
                    stored = db.execute("SELECT models FROM registry WHERE platform=? AND account=?",
                                        (platform, account)).fetchone()
                    if not stored:
                        raise Problem(400, f"the first watch of {platform}/{account} must list its model IDs")
                    offered[account] = json.loads(stored[0])
        if not self.polls.acquire(blocking=False):
            raise Problem(429, "too many long-polls are waiting at once")
        self._touch(watcher, client, platform, accounts, offered, polling=1)
        end = time.monotonic() + window
        try:
            while True:
                with self.changed:
                    seen = self.generation
                serving = self._serving(self.clock())
                claimed, cancelled = None, []
                with self.store.transaction() as db:
                    now = self.now()
                    self.expire(db, now)
                    db.execute("UPDATE tasks SET lease_until=? WHERE receiver=? AND status='claimed'",
                               (now + self.lease, client))
                    for row in db.execute("SELECT id, conversation, error FROM tasks WHERE receiver=? AND platform=? "
                                          "AND status='cancelled' AND cancel_seen=0", (client, platform)).fetchall():
                        cancelled.append({"task_id": row["id"], "conversation_id": row["conversation"],
                                          "status": "cancelled", "reason": row["error"]})
                        db.execute("UPDATE tasks SET cancel_seen=1 WHERE id=?", (row["id"],))
                    holding = db.execute("SELECT count(*) FROM tasks WHERE watcher=? AND status='claimed'",
                                         (watcher,)).fetchone()[0]
                    if not cancelled and holding < limit and not self._left(watcher) and connected():
                        claimed = self._claim(db, now, client, watcher, platform, offered, serving)
                if claimed or cancelled:
                    if claimed:
                        self._notify()           # the sender's tail sees the claim at once
                    return {"status": "events", "task": claimed, "cancelled": cancelled}
                remaining = end - time.monotonic()
                if remaining <= 0 or self._left(watcher) or not connected():
                    return {"status": "timeout", "task": None, "cancelled": []}
                self._wait(seen, min(remaining, 1.0))
        finally:
            self.polls.release()
            self._touch(watcher, client, polling=-1)

    def _claim(self, db, now, client, watcher, platform, offered, serving):
        """Claim the oldest queued task this watcher can run. A follow-up turn waits for the receiver
        that ran its conversation's previous turn while that receiver is present."""
        for account, models in offered.items():
            marks = ",".join("?" * len(models))
            rows = db.execute(f"SELECT t.*, c.receiver AS preferred FROM tasks t LEFT JOIN conversations c "
                              f"ON c.id=t.conversation WHERE t.platform=? AND t.account=? AND t.status='queued' "
                              f"AND t.model IN ({marks}) ORDER BY t.created, t.rowid LIMIT 64",
                              (platform, account, *models)).fetchall()
            for row in rows:
                preferred = row["preferred"]
                if preferred and preferred != client and preferred in serving.get((platform, account), ()):
                    continue
                db.execute("UPDATE tasks SET status='claimed', claimed=?, lease_until=?, receiver=?, watcher=?, "
                           "updated=? WHERE id=? AND status='queued'",
                           (now, now + self.lease, client, watcher, now, row["id"]))
                return self._claim_payload(db, db.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone())
        return None

    def _held(self, db, args, client, conversation_required=True):
        row = self._row(db, args.get("task_id"))
        if row["receiver"] != client:
            # Routing, not security: a push for a task another receiver claimed is a mix-up.
            raise Problem(409, f"task {row['id']} was not claimed by this receiver; nothing was recorded")
        if conversation_required:
            conversation = args.get("conversation_id")
            if not isinstance(conversation, str):
                raise Problem(400, "every push must carry its task's conversation_id")
            # Cross-check against output written onto another conversation's task: refused, and the
            # task stays claimed so the right output can still be sent.
            if not hmac.compare_digest(row["conversation"].encode(), conversation.strip().encode()):
                raise Problem(400, f"conversation_id {conversation[:128]} does not match task {row['id']} "
                                   f"(conversation {row['conversation']}); nothing was recorded")
        return row

    def _set_agent(self, db, row, agent):
        """The agent of a task is set once (bind, output or finish); an agent never serves two
        conversations of one receiver."""
        if agent is None:
            return row["agent_id"]
        agent = pattern(agent, AGENT_ID, "agent ID")
        if row["agent_id"] and row["agent_id"] != agent:
            raise Problem(400, f"task {row['id']} belongs to agent {row['agent_id']}; nothing was recorded")
        other = db.execute("SELECT 1 FROM conversations WHERE id<>? AND receiver=? AND agent_id=? UNION ALL "
                           "SELECT 1 FROM tasks WHERE conversation<>? AND receiver=? AND agent_id=? "
                           "AND status='claimed' LIMIT 1",
                           (row["conversation"], row["receiver"], agent, row["conversation"], row["receiver"],
                            agent)).fetchone()
        if other:
            raise Problem(400, "this agent already belongs to another conversation; nothing was recorded")
        db.execute("UPDATE tasks SET agent_id=? WHERE id=?", (agent, row["id"]))
        return agent

    def _active(self, row):
        if row["status"] != "claimed":
            raise Problem(409, f"task {row['id']} already ended ({row['status']}); nothing was recorded")

    def read_task(self, args, client):
        fields(args, ("task_id",), ("task_id",))
        with self.store.transaction() as db:
            row = self._held(db, args, client, conversation_required=False)
            self._active(row)
            return self._claim_payload(db, row)

    def bind(self, args, client):
        """Verify the exact dispatched text and bind the task's agent before dispatch."""
        keys = ("task_id", "conversation_id", "task", "agent_id")
        fields(args, keys, keys)
        with self.store.transaction() as db:
            row = self._held(db, args, client)
            self._active(row)
            if row["task"] != args["task"]:
                raise Problem(400, "the dispatch text does not match this task; nothing was bound")
            agent = self._set_agent(db, row, args["agent_id"])
        return {"task_id": row["id"], "conversation_id": row["conversation"], "agent_id": agent, "status": "bound"}

    def output(self, args, client):
        """One output chunk. Chunks are numbered 1, 2, 3...; the same chunk again is accepted once,
        a different text under a used number or a gap is refused."""
        fields(args, ("task_id", "conversation_id", "seq", "text", "agent_id"), ("task_id", "conversation_id", "seq", "text"))
        seq = number(args["seq"], 1, MAX_CHUNKS, "seq", integer=True)
        chunk = args["text"]
        if not isinstance(chunk, str) or not chunk or len(chunk) > MAX_TEXT:
            raise Problem(400, f"text must be nonempty text of at most {MAX_TEXT} characters")
        now = self.now()
        with self.store.transaction() as db:
            row = self._held(db, args, client)
            stored = db.execute("SELECT text FROM outputs WHERE task_id=? AND seq=?", (row["id"], seq)).fetchone()
            if stored is not None:
                if stored[0] != chunk:
                    raise Problem(409, f"chunk {seq} of task {row['id']} was already recorded with other text")
                return {"task_id": row["id"], "seq": seq, "status": "recorded", "duplicate": True}
            self._active(row)
            if seq != row["last_seq"] + 1:
                raise Problem(409, f"the next chunk of task {row['id']} is {row['last_seq'] + 1}, not {seq}")
            self._set_agent(db, row, args.get("agent_id"))
            db.execute("INSERT INTO outputs VALUES(?,?,?,?)", (row["id"], seq, chunk, now))
            db.execute("UPDATE tasks SET last_seq=?, updated=?, lease_until=? WHERE id=?",
                       (seq, now, now + self.lease, row["id"]))
        self._notify()
        return {"task_id": row["id"], "seq": seq, "status": "recorded"}

    def finish(self, args, client):
        """The final word of a task: done (optionally with a final answer) or failed (with the reason)."""
        fields(args, ("task_id", "conversation_id", "status", "answer", "error", "agent_id"),
               ("task_id", "conversation_id", "status"))
        status = args["status"]
        if status not in ("done", "failed"):
            raise Problem(400, "status must be done or failed")
        if status == "done":
            if "error" in args:
                raise Problem(400, "a done task carries no error")
            value, column = text(args.get("answer"), "answer", required=False), "answer"
        else:
            if "answer" in args:
                raise Problem(400, "a failed task carries no answer")
            value, column = text(args.get("error"), "error"), "error"
        now = self.now()
        with self.store.transaction() as db:
            row = self._held(db, args, client)
            if row["status"] in TERMINAL:
                if row["status"] == status and row[column] == value and \
                        (args.get("agent_id") is None or args.get("agent_id") == row["agent_id"]):
                    return self.view(row, now)                  # the same finish again
                raise Problem(409, f"task {row['id']} already ended ({row['status']})")
            agent = self._set_agent(db, row, args.get("agent_id"))
            # Column name chosen above from the status, never from the request.
            db.execute(f"UPDATE tasks SET status=?, finished=?, updated=?, {column}=?, task='' WHERE id=?",
                       (status, now, now, value, row["id"]))
            # The conversation's next turn prefers this receiver and names this agent.
            db.execute("UPDATE conversations SET receiver=?, agent_id=coalesce(?, agent_id), updated=? WHERE id=?",
                       (client, agent, now, row["conversation"]))
            row = db.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
        self._notify()
        return self.view(row, now)

    def leave(self, args, client):
        fields(args, ("watcher_id",), ("watcher_id",))
        watcher = pattern(args["watcher_id"], HANDLE, "watcher ID")
        with self.lock:
            w = self.watchers.get(watcher)
            if w is not None and w["client"] == client:
                w["left"] = True
        self._notify()
        return {"status": "left"}


def _reject_constant(_constant):
    raise ValueError("non-finite JSON value")


# ---------------------------------------------------------------- HTTP

def _connected(sock):
    """Whether the client still holds its connection (its request was read whole, so readable
    means closed). A long-poll never claims a task for a client that has gone away."""
    import select
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return not readable or sock.recv(1, socket.MSG_PEEK) != b""
    except (OSError, ValueError):
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "foreman-relay"
    sys_version = ""

    def log_message(self, *_args):
        return          # never log request details

    def respond(self, status, body=b"", content_type="text/plain; charset=utf-8", extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == GATEWAY:
            return self.respond(200, self.server.relay.keys_media, KEYS_TYPE)
        if path == BUNDLE and self.server.bundle:
            # Foreman's own code for the python3-only setup line, which pins its SHA-256: a copy
            # changed on the way is refused there.
            try:
                with open(self.server.bundle, "rb") as f:
                    return self.respond(200, f.read(32 * 1024 * 1024), "application/gzip")
            except OSError:
                pass
        self.respond(404, b"not found\n")

    def do_POST(self):
        if self.path.split("?")[0] != GATEWAY:
            return self.respond(404, b"not found\n")
        lengths = self.headers.get_all("Content-Length", failobj=[])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].strip().isdigit():
            return self.respond(411, b"one Content-Length and no Transfer-Encoding required\n")
        size = int(lengths[0].strip())
        if not 0 < size <= MAX_BODY:
            return self.respond(413, b"request too large\n")
        if self.headers.get_content_type() != C.REQUEST_TYPE:
            return self.respond(415, f"Content-Type must be {C.REQUEST_TYPE}\n".encode())
        message = self.rfile.read(size)
        if len(message) != size:
            return self.respond(400, b"truncated request\n")
        try:
            reply = self.server.relay.handle_encapsulated(message, self.client_address[0],
                                                          lambda: _connected(self.connection))
        except C.CryptoError:
            # RFC 9458 section 5.2: a request that does not decrypt gets a 400 without detail.
            LOG.info("%s %s 400 request did not decrypt", self.client_address[0], GATEWAY)
            return self.respond(400, b"")
        self.respond(200, reply, C.RESPONSE_TYPE)

    def handle_expect_100(self):
        self.respond(417, b"Expect is not supported\n")
        return False


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128         # listen backlog: senders and receivers reconnect in bursts
    allow_reuse_address = True       # TIME_WAIT only; never another live listener's port

    def __init__(self, relay, host, port, bundle=None):
        self.relay, self.bundle = relay, bundle
        self.slots = threading.BoundedSemaphore(MAX_THREADS)
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), Handler)

    def process_request(self, request_socket, address):
        if not self.slots.acquire(blocking=False):
            LOG.warning("%s connection closed: all %d request threads busy", address[0], MAX_THREADS)
            self.shutdown_request(request_socket)
            return
        request_socket.settimeout(60)
        try:
            super().process_request(request_socket, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request_socket, address):
        try:
            super().process_request_thread(request_socket, address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        return            # the default prints locals, which may hold task text


def serve(relay, host, port, bundle=None):
    server = Server(relay, host, port, bundle)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
