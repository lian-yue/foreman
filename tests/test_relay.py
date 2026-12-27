"""The relay end to end on a loopback port with an isolated FOREMAN_HOME: authentication and replay,
rotation, claims by several receivers, the double-async flow (chunks, done, cancel), multi-turn
routing, and a platform defined only in config. No Dot, OpenAI account or provider CLI is used."""
import json
import queue
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

import foreman_fixture  # before fm.store resolves its paths

from fm import catalog, relay_client as R, relay_crypto as C, relay_server as S, request, store  # noqa: E402
from fm.providers import all_providers  # noqa: E402

CLI = [sys.executable, "-B", str(foreman_fixture.SCRIPTS / "foreman.py")]
OTHERS_OFF = {p: {"enabled": False} for p in ("codex", "claude", "agy", "grok", "cursor")}
ASTRA = ["gpt-6.2-astra", "gpt-6.3-astra", "gpt-6.3-astra-mini"]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RelayBase(unittest.TestCase):
    platforms = {}

    def setUp(self):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        saved = store.CONFIG_FILE.read_text() if store.CONFIG_FILE.exists() else None
        config = {"platforms": {**OTHERS_OFF, **self.platforms}, "relay": {"port": self.port, "bind": "127.0.0.1"},
                  "supervise": {"enabled": False}, "display": {"live_dialogue": False}}
        store.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        store.CONFIG_FILE.write_text(json.dumps(config))
        self.addCleanup(lambda: store.CONFIG_FILE.write_text(saved) if saved is not None else store.CONFIG_FILE.unlink())
        relays = R.relays_file()
        self.addCleanup(lambda: relays.unlink() if relays.exists() else None)
        self.folder = tempfile.mkdtemp(dir=foreman_fixture.ROOT.name)
        self.keys = S.Keys(Path(self.folder) / "server")
        self.now = None
        self.start()
        R.save(self.credential(), "test")

    def start(self):
        key, self.seed = self.keys.load()
        self.server_key = key
        self.relay = S.Relay(S.Store(Path(self.folder) / "relay.sqlite3"), key, C.public_raw(self.seed), lease=60,
                             grace=30, clock=lambda: self.now or time.time())
        server = S.Server(self.relay, "127.0.0.1", self.port)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.stop_server = stop
        self.addCleanup(stop)

    def credential(self):
        return R.encode_credential(self.seed, self.server_key.config(), self.url)

    def peer(self, client_id=None):
        seed, config, url = R.decode_credential(self.credential())
        return R.Client(url, config, seed, client_id or secrets.token_urlsafe(16), timeout=40)

    def register(self, peer, platform="dot", accounts=("main",), models=ASTRA, watcher=None, timeout=0):
        return peer.call("/v1/watch", {"watcher_id": watcher or uuid.uuid4().hex, "platform": platform,
                                       "accounts": list(accounts), "models": list(models), "timeout_seconds": timeout,
                                       "max_active": 8})

    def submit(self, peer, conversation=None, task="task", platform="dot", account="main"):
        return R.submit(peer, platform, account, conversation or uuid.uuid4().hex, "gpt-6.3-astra", "high", "read",
                        task, 600)

    def cli(self, *args, input=None, code=0):
        p = subprocess.run(CLI + list(args), input=input, capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=self.folder)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p


class RequestLog(RelayBase):
    def test_each_request_logs_metadata_never_text(self):
        sender, receiver = self.peer(), self.peer()
        self.register(receiver)
        with self.assertLogs("foreman.relay", level="INFO") as logs:
            submitted = self.submit(sender, task="secret-task-text-417")
            claimed = self.register(receiver)
            with self.assertRaises(R.RelayError):
                sender.call("/v1/status", {"task_id": "0" * 32})
        lines = "\n".join(logs.output)
        self.assertIn(f"/v1/submit 200", lines)
        self.assertIn(f"task={submitted['task_id']}", lines)
        self.assertRegex(lines, r"/v1/watch 200 \d+ms client=\S{8} task=" + claimed["task"]["task_id"])
        self.assertRegex(lines, r"/v1/status 404 \d+ms .* error=")
        self.assertNotIn("secret-task-text-417", lines)


class Authentication(RelayBase):
    def test_replay_and_the_15_minute_window(self):
        peer = self.peer()
        self.register(peer)
        nonce = "n" * 22
        sent = []

        def fixed(*_args):
            sent.append(1)
            return nonce
        real = R.secrets.token_urlsafe
        R.secrets.token_urlsafe = fixed
        try:
            peer.call("/v1/registry", {})
            with self.assertRaises(R.Refused) as e:
                peer.call("/v1/registry", {})
        finally:
            R.secrets.token_urlsafe = real
        self.assertEqual(e.exception.status, 401)
        self.assertIn("replayed", str(e.exception))
        self.now = time.time() + 15 * 60 + 5            # the server clock is 15 min ahead of the signer
        with self.assertRaises(R.Refused) as e:
            peer.call("/v1/registry", {})
        self.assertIn("15-minute", str(e.exception))
        self.now = time.time() + 14 * 60
        peer.call("/v1/registry", {})

    def test_nonce_store_never_forgets_a_live_nonce(self):
        cache = S.NonceCache(cap=3, ttl=1800)
        for i in range(3):
            cache.admit("k", f"n{i}", 1000)
        with self.assertRaises(S.Problem) as e:
            cache.admit("k", "n3", 1000 + 1799)          # full of live nonces: refused, nothing evicted
        self.assertEqual(e.exception.code, 503)
        with self.assertRaises(S.Problem):
            cache.admit("k", "n0", 1000 + 1799)          # still remembered
        cache.admit("k", "n3", 1000 + 1800)              # the old ones expired after 30 minutes
        self.assertEqual(S.NONCE_CAP, 100_000)
        self.assertEqual(S.NONCE_TTL, 30 * 60)
        self.assertEqual(S.SIGNATURE_WINDOW, 15 * 60)

    def test_wrong_key_and_unsigned_requests_are_refused(self):
        seed, config, url = R.decode_credential(self.credential())
        stranger = R.Client(url, config, C.new_private_key(), "c" * 20)
        with self.assertRaises(R.Refused) as e:
            stranger.call("/v1/registry", {})
        self.assertEqual(e.exception.status, 401)
        status, _ = self.relay.handle("POST", "http", "x", "/v1/registry", [("content-type", "application/json")], b"{}")
        self.assertEqual(status, 401)

    def test_keys_survive_reloads_and_rotation_invalidates_the_old_credential(self):
        old = self.credential()
        self.assertEqual(self.keys.load()[1], self.seed)              # a redeploy/restart reloads the same keys
        self.assertEqual(R.decode_credential(" \n".join([old[:50], old[50:]])), R.decode_credential(old))
        self.keys.rotate()
        self.stop_server()
        self.start()
        self.assertNotEqual(self.credential(), old)
        with self.assertRaises(R.RelayError) as e:
            R.client("test").call("/v1/registry", {})
        self.assertIn("rotated", str(e.exception))
        R.save(self.credential(), "test")                              # the new credential replaces the copy
        self.assertEqual(R.client("test").call("/v1/registry", {})["accounts"], [])


class Claims(RelayBase):
    def test_two_receivers_each_task_claimed_exactly_once(self):
        sender, a, b = self.peer(), self.peer(), self.peer()
        self.register(a)
        self.register(b)
        submitted = {self.submit(sender)["task_id"] for _ in range(12)}
        claimed, lock = [], threading.Lock()

        def receive(peer):
            watcher = uuid.uuid4().hex
            while True:
                reply = self.register(peer, watcher=watcher, timeout=1)
                if not reply["task"]:
                    return
                with lock:
                    claimed.append((peer.client_id, reply["task"]["task_id"]))
        threads = [threading.Thread(target=receive, args=(p,)) for p in (a, b)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        ids = [t for _, t in claimed]
        self.assertEqual(sorted(ids), sorted(submitted))
        self.assertEqual(len(ids), len(set(ids)))
        # A receiver pushes only for its own claims (routing, not security).
        own = {c: t for c, t in claimed}
        other = next(t for c, t in claimed if c != a.client_id) if len(own) > 1 else None
        if other:
            with self.assertRaises(R.Refused):
                a.call("/v1/output", {"task_id": other, "conversation_id": "x" * 32, "seq": 1, "text": "x"})

    def test_chunks_seq_idempotent_gap_and_conversation_check(self):
        sender, receiver = self.peer(), self.peer()
        self.register(receiver)
        view = self.submit(sender)
        task = self.register(receiver)["task"]
        base = {"task_id": task["task_id"], "conversation_id": task["conversation_id"]}
        R.push(receiver, {**base, "seq": 1, "output": "one "})
        self.assertTrue(R.push(receiver, {**base, "seq": 1, "output": "one "})["duplicate"])
        for bad, status in (({**base, "seq": 1, "output": "other"}, 409), ({**base, "seq": 3, "output": "gap"}, 409),
                            ({**base, "conversation_id": "z" * 32, "seq": 2, "output": "x"}, 400)):
            with self.assertRaises(R.Refused) as e:
                R.push(receiver, bad)
            self.assertEqual(e.exception.status, status)
        with self.assertRaises(R.RelayError):
            R.push(receiver, {"task_id": task["task_id"], "seq": 2, "output": "x"})     # no conversation_id
        R.push(receiver, {**base, "seq": 2, "output": "two"})
        with self.assertRaises(R.Refused):
            receiver.call("/v1/bind", {**base, "task": task["task"] + " ", "agent_id": "agent-1"})
        receiver.call("/v1/bind", {**base, "task": task["task"], "agent_id": "agent-1"})
        with self.assertRaises(R.Refused):
            R.push(receiver, {**base, "answer": "final", "agent_id": "agent-2"})        # not the bound agent
        R.push(receiver, {**base, "answer": "final", "agent_id": "agent-1"})
        R.push(receiver, {**base, "answer": "final", "agent_id": "agent-1"})            # the same finish again
        tail = sender.call("/v1/tail", {"task_id": view["task_id"], "after": 0})
        self.assertEqual([o["text"] for o in tail["outputs"]], ["one ", "two"])
        self.assertEqual((tail["status"], tail["answer"], tail["complete"]), ("done", "final", True))
        self.assertEqual(sender.call("/v1/tail", {"task_id": view["task_id"], "after": 1})["outputs"][0]["seq"], 2)

    def test_multi_turn_prefers_the_previous_receiver_and_names_its_agent(self):
        sender, a, b = self.peer(), self.peer(), self.peer()
        wa, wb = uuid.uuid4().hex, uuid.uuid4().hex
        self.register(a, watcher=wa)
        conversation = uuid.uuid4().hex
        self.submit(sender, conversation)
        first = self.register(a, watcher=wa)["task"]
        self.assertIsNone(first["previous_agent_id"])
        R.push(a, {"task_id": first["task_id"], "conversation_id": conversation, "answer": "1", "agent_id": "sub-a"})
        self.submit(sender, conversation)
        with self.assertRaises(R.Refused):                    # one unfinished turn per conversation
            self.submit(sender, conversation)
        self.register(b, watcher=wb)                          # b polls first, but the turn waits for a
        self.assertIsNone(self.register(b, watcher=wb)["task"])
        turn = self.register(a, watcher=wa)["task"]
        self.assertEqual((turn["conversation_id"], turn["previous_agent_id"]), (conversation, "sub-a"))
        R.push(a, {"task_id": turn["task_id"], "conversation_id": conversation, "done": True})
        # a leaves: the next turn goes to any receiver of the account, with the previous agent named.
        a.call("/v1/leave", {"watcher_id": wa})
        self.submit(sender, conversation)
        third = self.register(b, watcher=wb)["task"]
        self.assertEqual(third["previous_agent_id"], "sub-a")

    def test_queued_task_waits_for_a_receiver_and_a_stalled_one_is_never_rerun(self):
        sender, receiver = self.peer(), self.peer()
        self.register(receiver)
        view = self.submit(sender)
        self.assertEqual(view["status"], "queued")
        task = self.register(receiver)["task"]
        self.now = time.time() + 120                          # lease (60 s) ended without a poll
        self.assertEqual(sender.call("/v1/status", {"task_id": task["task_id"]})["status"], "stalled")
        self.assertIsNone(self.register(self.peer())["task"])  # never handed to another receiver
        R.push(receiver, {"task_id": task["task_id"], "conversation_id": task["conversation_id"],
                          "seq": 1, "output": "still here"})
        self.assertEqual(sender.call("/v1/status", {"task_id": task["task_id"]})["status"], "claimed")


class Resident:
    """A running `foreman watch <platform>` or `relay connect`: stdout lines on a queue, pushes on stdin."""

    def __init__(self, test, *args):
        self.proc = subprocess.Popen(CLI + list(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8", cwd=test.folder)
        self.lines = queue.Queue()
        threading.Thread(target=lambda: [self.lines.put(json.loads(line)) for line in self.proc.stdout],
                         daemon=True).start()
        test.addCleanup(self.close)
        self.test = test
        self.ready = self.next("ready")

    def next(self, kind, timeout=30):
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            self.test.fail(f"no {kind} line; stderr: {self.proc.stderr.read() if self.proc.poll() is not None else ''}")
        self.test.assertEqual(line["type"], kind, line)
        return line

    def send(self, **line):
        self.proc.stdin.write(json.dumps(line, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def close(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            stream.close()


class DoubleAsync(RelayBase):
    platforms = {"dot": {"kind": "relay", "vendor": "openai", "default_model": "astra"},
                 "kimi": {"kind": "relay", "default_model": "k2"}}

    def test_streaming_turns_many_conversations_and_cancel(self):
        watcher = Resident(self, "relay", "connect", "test", "dot", "work", "--models", ",".join(ASTRA))
        self.assertEqual((watcher.ready["platform"], watcher.ready["accounts"]), ("dot", ["work"]))
        self.assertTrue(any("seq" in rule for rule in watcher.ready["rules"]))
        results = {}

        def turn(conversation, text):
            seen = []
            results[conversation] = (R.run_turn("dot", "work", conversation, "gpt-6.3-astra", "high", "read", text,
                                                60, seen.append), seen)
        conversations = [uuid.uuid4().hex for _ in range(3)]
        threads = [threading.Thread(target=turn, args=(c, f"任务 {i}")) for i, c in enumerate(conversations)]
        started = time.monotonic()
        [t.start() for t in threads]
        tasks = [watcher.next("task") for _ in conversations]          # all three in flight at once
        latency = time.monotonic() - started
        for task in tasks:
            base = {"task_id": task["task_id"], "conversation_id": task["conversation_id"]}
            watcher.send(**base, seq=1, output="第一段 ")
            self.assertEqual(watcher.next("ack")["seq"], 1)
            watcher.send(**base, seq=2, output="第二段")
            watcher.next("ack")
        for task in tasks:
            watcher.send(task_id=task["task_id"], conversation_id=task["conversation_id"], answer="完成：" + task["task"],
                         agent_id="sub-" + task["conversation_id"][:8])
            self.assertEqual(watcher.next("ack")["status"], "done")
        [t.join(30) for t in threads]
        for i, c in enumerate(conversations):
            (kind, answer, error, _view), seen = results[c]
            self.assertEqual((kind, answer, error), ("ok", f"完成：任务 {i}", None))
            self.assertIn("第一段 ", seen)
            self.assertIn("第二段", seen)
        self.assertLess(latency, 5)

        # A wrong conversation_id is refused and the task stays open; a cancel reaches the receiver.
        peer = R.client("test")
        view = R.submit(peer, "dot", "work", uuid.uuid4().hex, "gpt-6.3-astra", "high", "read", "long job", 600)
        task = watcher.next("task")
        watcher.send(task_id=task["task_id"], conversation_id=conversations[0], seq=1, output="mixed up")
        self.assertIn("does not match", watcher.next("error")["error"])
        self.cli("relay", "output", task["task_id"], "--conversation-id", task["conversation_id"], "--seq", "1",
                 input="from a shell")
        self.cli("relay", "cancel", view["task_id"])
        self.assertEqual(watcher.next("cancel")["task_id"], view["task_id"])
        watcher.send(task_id=task["task_id"], conversation_id=task["conversation_id"], seq=2, output="late")
        self.assertIn("cancelled", watcher.next("error")["error"])
        lines = [json.loads(x) for x in self.cli("relay", "tail", view["task_id"]).stdout.splitlines()]
        self.assertEqual([x.get("text") for x in lines if x["type"] == "output"], ["from a shell"])
        self.assertEqual(lines[-1]["status"], "cancelled")

    def test_cli_run_async_send_and_a_config_only_platform(self):
        config = store.load_config()
        self.assertEqual(all_providers(config)["kimi"].kind, "relay")       # no code names kimi
        self.register(self.peer(), platform="kimi", accounts=["main"], models=["k2-0905"])
        receiver = self.peer()
        self.register(receiver)
        self.assertEqual(request.parse("dot astra 高", config, all_providers(config))["provider"], "dot")
        self.assertEqual(request.parse("codex dot sol", config, all_providers(config))["provider"], "codex")
        self.assertEqual(catalog.pick(config, all_providers(config)["dot"], "astra", None, "high", account="main"),
                         ("gpt-6.3-astra", "high"))
        out = json.loads(self.cli("run", "--use", "kimi", "--async", "--quiet", "hello").stdout)
        self.assertEqual(self.cli("relay", "status", out["task_id"]).stdout and
                         json.loads(self.cli("relay", "status", out["task_id"]).stdout)["platform"], "kimi")
        first = json.loads(self.cli("run", "--use", "dot astra", "--async", "--quiet", "--name", "conv1", "turn one").stdout)
        task = self.register(receiver)["task"]
        self.assertEqual(task["task_id"], first["task_id"])
        R.push(receiver, {"task_id": task["task_id"], "conversation_id": task["conversation_id"], "answer": "a1",
                          "agent_id": "sub-1"})
        second = json.loads(self.cli("send", "conv1", "--async", "--quiet", "turn two").stdout)
        self.assertEqual(second["conversation_id"], first["conversation_id"])
        follow = self.register(receiver)["task"]
        self.assertEqual((follow["conversation_id"], follow["previous_agent_id"]), (first["conversation_id"], "sub-1"))


if __name__ == "__main__":
    unittest.main()


class DeployUrl(unittest.TestCase):
    def test_public_url_is_normalized_once(self):
        from fm import relay_cli
        self.assertEqual(relay_cli.parse_public_url(" HTTP://Relay.Example.com:8080/ "),
                         ("http://relay.example.com:8080", 8080))
        self.assertEqual(relay_cli.parse_public_url("http://relay.example.com"), ("http://relay.example.com", 80))
        self.assertEqual(relay_cli.parse_public_url("http://relay.example.com:80"), ("http://relay.example.com", 80))
        self.assertEqual(relay_cli.parse_public_url("http://[2001:db8::1]:8080"), ("http://[2001:db8::1]:8080", 8080))

    def test_public_url_refuses_what_the_relay_cannot_serve(self):
        from fm import relay_cli
        for bad in ("https://relay.example.com", "relay.example.com:8080", "http://relay.example.com/x",
                    "http://u:p@relay.example.com", "http://relay.example.com:99999", "http://:8080"):
            with self.assertRaises(R.RelayError, msg=bad):
                relay_cli.parse_public_url(bad)
