"""Cloud machines, against a local stand-in for the Cloud Agents API."""
import argparse
import copy
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import foreman_fixture  # noqa: F401  (isolates the data root)
from fm import apis, cloud, store


class Service(BaseHTTPRequestHandler):
    """Agents run what the prompt's code block says; `state` steers and records it."""
    state = {}

    def reply(self, data, status=200, kind="application/json", length=None):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        if status == HTTPStatus.NO_CONTENT:
            return self.end_headers()
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes 0-{len(body) - 1}/*")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = self.state
        if self.path.startswith("/file"):
            s["file_auth"] = self.headers.get("Authorization")
            if s.get("broken_chunk"):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"7\r\nshort")
                return
            return self.reply(s.get("file", b"picture"), status=s.get("file_status", HTTPStatus.OK),
                              kind="image/png", length=s.get("length"))
        assert self.headers["Authorization"] == "Bearer secret"
        if self.path == "/environments":
            return self.reply({"items": [{"name": n} for n in s["environments"]]})
        if self.path.endswith("/artifacts"):
            size = s.get("size", 7)
            return self.reply({"items": [{"path": p} if size is None else {"path": p, "sizeBytes": size}
                                         for p in s["artifacts"]]})
        if "/artifacts/download" in self.path:
            return self.reply({"url": f"http://127.0.0.1:{self.server.server_port}/file"})
        if self.path.endswith("/stream"):
            last = self.headers.get("Last-Event-ID")
            s.setdefault("cursors", []).append(last)
            if "desktop" in s:
                return self.reply(b'event: result\ndata: {"status":"FINISHED"}\n\n', kind="text/event-stream")
            if s.get("partial") and last is None:
                return self.reply(b'id: 0\nevent: status\ndata: {}\n\nid: 1\nevent: interaction_update\ndata: {',
                                  kind="text/event-stream")
            script = s["prompts"][-1].split("```")[1].split("\n", 1)[1].rstrip("\n")
            value = {"stdout": s.get("out", "out\n"), "stderr": "err\n"}
            if not s.get("no_code"):
                value["exitCode"] = s.get("code", 3)
            done = {"type": "tool-call-completed", "toolCall": {"type": "shell", "args": {"command": s.get("ran", script)},
                    "result": {"value": value}}}
            events = [("1", "interaction_update", done), ("2", "result", {"status": "FINISHED", "text": "done"})]
            if last == "1" or s.get("no_shell"):
                events = events[1:]
            if s.get("cut") and not last:
                events = [("0", "status", {"status": "RUNNING"})]          # the connection ends early once
            if s.get("bad_end"):
                return self.reply(f"event: interaction_update\ndata: {json.dumps(done)}\n\nevent: result\ndata: {{\n\n".encode(),
                                  kind="text/event-stream")
            return self.reply("".join(f"id: {i}\nevent: {n}\ndata: {json.dumps(d)}\n\n" for i, n, d in events).encode(),
                              kind="text/event-stream")
        return self.reply({"id": "x"})

    def do_POST(self):
        s, body = self.state, json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/environments":
            s["environments"].append(body["name"])
            return self.reply(body, 201)
        if self.path == "/agents":
            s["created"].append(body)
            s["prompts"].append(body["prompt"]["text"])
            return self.reply({"agent": {"id": body["agentId"]}, "run": {"id": "r"}}, 201)
        if s.get("gone") and s["gone"] in self.path:
            return self.reply({"error": {"code": "agent_not_found"}}, 404)
        if s.get("busy"):
            return self.reply({"code": "agent_busy"}, 409)
        s["prompts"].append(body["prompt"]["text"])
        if s.get("drop_reply"):
            self.close_connection = True
            return
        if "desktop" in s:
            s["artifacts"] = ["artifacts/" + s["prompts"][-1].split("`")[1]]
        return self.reply({"run": {"id": s.get("run_id", "r")}}, 201)

    def log_message(self, *args):
        pass


class Cloud(unittest.TestCase):
    def setUp(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Service.state = self.state = {"environments": [], "created": [], "prompts": [], "artifacts": ["artifacts/a/b.png"]}
        self.config = copy.deepcopy(store.load_config())
        self.config["cloud"]["api"] = f"http://127.0.0.1:{server.server_port}"
        apis.set_key(cloud.KEYS, "main", "secret")
        cloud.FILE.unlink(missing_ok=True)
        self.addCleanup(lambda: cloud.FILE.unlink(missing_ok=True))

    def idle(self, *names, hours=30):
        for name in names:
            cloud.note(name, used=store.stamp(store.now() - timedelta(hours=hours)))

    def cli(self, *args):
        parser = argparse.ArgumentParser()
        cloud.register(parser.add_subparsers())
        parsed = parser.parse_args(["cloud", *args])
        out, err = io.StringIO(), io.StringIO()
        with patch.object(store, "load_config", return_value=self.config), redirect_stdout(out), redirect_stderr(err), \
                self.assertRaises(SystemExit) as result:
            parsed.fn(parsed)
        return result.exception.code, out.getvalue(), err.getvalue()

    def test_partial_event_resumes_at_last_complete_id(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        self.state["partial"] = True
        self.assertEqual(self.cli("run", "u", "ls"), (3, "out\n", "err\n"))
        self.assertEqual(self.state["cursors"], [None, "0"])
        self.assertEqual(len(self.state["prompts"]), 1)

    def test_run_before_submit(self):
        code, _, err = self.cli("run", "u", "ls")
        self.assertEqual(code, 125)
        self.assertIn("not submitted", err)
        self.assertEqual(self.state["prompts"], [])

    def test_run_unknown_outcomes(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        for fault in ({"drop_reply": True}, {"run_id": None}, {"no_shell": True}, {"no_code": True},
                      {"code": None}, {"code": False}, {"ran": "other"}):
            with self.subTest(fault=fault), patch.dict(self.state, fault):
                self.state["prompts"] = []
                code, out, err = self.cli("run", "u", "ls")
                self.assertEqual(len(self.state["prompts"]), 1)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertIn("outcome unknown", err)
                self.assertIn("do not retry", err)
                self.assertIn("agent=bc-mine", err)
                if "drop_reply" in fault or "run_id" in fault:
                    self.assertNotIn("cursors", self.state)
                else:
                    self.assertIn("run=r", err)
                self.assertNotIn("other", err)

    def test_interrupted_wait_after_reopening_keeps_the_new_run_ids(self):
        cloud.add(self.config, "u", "ubuntu", "bc-old", "main")
        self.state["gone"] = "bc-old"
        with patch.object(cloud, "time") as clock:
            clock.monotonic.side_effect = KeyboardInterrupt
            code, out, err = self.cli("run", "u", "ls")
        self.assertEqual((code, out), (125, ""))
        self.assertEqual(len(self.state["prompts"]), 1)
        self.assertIn("outcome unknown", err)
        self.assertIn("agent=" + self.state["created"][0]["agentId"], err)
        self.assertIn("run=r", err)

    def test_confirmed_exit_survives_later_failures_and_code_collision(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        for fault, expected in (({"code": 125}, 125), ({"bad_end": True}, 3), ({"code": 0}, 0)):
            with self.subTest(fault=fault), patch.dict(self.state, fault):
                self.state["prompts"] = []
                with patch.object(cloud, "note", wraps=cloud.note, side_effect=OSError("disk full") if expected == 0 else None):
                    code, out, err = self.cli("run", "u", "ls")
                self.assertEqual(len(self.state["prompts"]), 1)
                self.assertEqual((code, out), (expected, "out\n"))
                self.assertIn("err\n", err)
                self.assertIn(f"exitCode={expected}", err)
                self.assertIn("agent=bc-mine", err)
                self.assertIn("run=r", err)
                self.assertNotIn("not submitted", err)

    def test_any_number_of_machines_and_the_first_is_a_platforms_default(self):
        for name in ("build", "spare"):
            cloud.add(self.config, name, "ubuntu", None, "main")
        cloud.add(self.config, "pc", "windows", "bc-mine", "main")
        self.assertEqual(self.state["environments"], ["foreman-ubuntu"])
        self.assertEqual(len(self.state["created"]), 2)
        self.assertEqual([cloud.find(n)[0] for n in ("ubuntu", "spare", "windows")], ["build", "spare", "pc"])
        for wrong in (lambda: cloud.find("macos"), lambda: cloud.add(self.config, "pc", "macos", None, "main")):
            with self.assertRaises(cloud.CloudError):
                wrong()

    def test_a_command_returns_its_own_output_and_code(self):
        cloud.add(self.config, "pc", "windows", "bc-mine", "main")
        self.idle("pc")
        self.state["cut"] = True
        with patch.object(cloud.time, "sleep"):
            self.assertEqual(cloud.execute(self.config, "windows", "dir", 30), ("out\n", "err\n", 3))
        self.assertRegex(self.state["prompts"][-1], r"```powershell\nif .*\ndir\n```")
        self.assertEqual(cloud.due(self.config), [])
        self.state["ran"] = "dir; format c:"
        with self.assertRaisesRegex(cloud.CloudError, "something else"):
            cloud.execute(self.config, "pc", "dir", 30)

    def test_a_command_returns_only_once_the_machine_takes_the_next(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        seen, events = [], cloud.Api.events
        def spy(api, *args):
            for event in events(api, *args):
                seen.append(event[0])
                yield event
        with patch.object(cloud.Api, "events", spy):
            cloud.execute(self.config, "u", "ls", 30)
        self.assertEqual(seen[-1], "result")

    def test_a_cleared_disk_is_noticed(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        def told(out):
            self.state["out"] = out
            with patch("builtins.print") as said:
                self.assertEqual(cloud.execute(self.config, "u", "ls", 30)[0], "out\n")
            return any("was cleared" in c[0][0] for c in said.call_args_list)
        self.assertFalse(told(cloud.UNMARKED + "\nout\n"))         # its first use: no mark yet
        self.assertFalse(told("out\n"))
        self.assertTrue(told(cloud.UNMARKED + "\nout\n"))
        self.assertFalse(told("out\n"))

    @unittest.skipIf(cloud.os.name == "nt", "needs bash")
    def test_the_check_marks_the_disk_and_keeps_the_scripts_result(self):
        with tempfile.TemporaryDirectory() as home:
            def bash(script):
                done = subprocess.run(["bash", "-c", cloud.checked("macos", script)], env={"HOME": home, "PATH": "/usr/bin:/bin"},
                                      stdout=subprocess.PIPE, text=True, encoding="utf-8")
                return done.stdout, done.returncode
            self.assertEqual(bash("echo hi; exit 4"), (cloud.UNMARKED + "\nhi\n", 4))
            self.assertEqual(bash("echo hi; exit 4"), ("hi\n", 4))
            (Path(home) / cloud.MARK).unlink()
            self.assertEqual(bash("true"), (cloud.UNMARKED + "\n", 0))

    def test_files_are_fetched_without_the_key_and_only_into_the_folder(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        with tempfile.TemporaryDirectory() as out, patch("builtins.print"):
            self.assertEqual(cloud.fetch(self.config, "u", ["a/b.png", "none"], out), ["artifacts/none"])
            self.assertEqual((Path(out) / "a/b.png").read_bytes(), b"picture")
            self.assertIsNone(self.state["file_auth"])
            self.state["artifacts"] = ["artifacts/../../escape"]
            with self.assertRaises(cloud.CloudError):
                cloud.fetch(self.config, "u", [], out)

    def test_incomplete_downloads_never_publish_or_replace(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        self.state["artifacts"] = ["artifacts/file"]
        for fault in ({"file": b"short"}, {"size": None, "length": 8}, {"size": 0}, {"broken_chunk": True},
                      {"size": None, "file_status": HTTPStatus.PARTIAL_CONTENT},
                      {"size": None, "file_status": HTTPStatus.NO_CONTENT}):
            for existing in (False, True):
                with self.subTest(fault=fault, existing=existing), patch.dict(self.state, fault), \
                        tempfile.TemporaryDirectory() as out:
                    target = Path(out) / "file"
                    if existing:
                        target.write_bytes(b"old")
                    code, printed, _ = self.cli("get", "u", "-o", out)
                    if existing:
                        self.assertEqual(target.read_bytes(), b"old")
                    self.assertEqual(list(Path(out).iterdir()), [target] if existing else [])
                    self.assertEqual((code, printed), (1, ""))

    def test_download_publish_failure_and_success_including_empty_file(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        self.state["artifacts"] = ["artifacts/file"]
        with tempfile.TemporaryDirectory() as out:
            target = Path(out) / "file"
            target.write_bytes(b"old")
            with patch.object(cloud.os, "replace", side_effect=OSError("cannot replace")):
                self.assertEqual(self.cli("get", "u", "-o", out)[:2], (1, ""))
            self.assertEqual(target.read_bytes(), b"old")
            self.assertEqual(list(Path(out).iterdir()), [target])
            for body in (b"", b"picture"):
                self.state.update(file=body, size=len(body))
                self.assertEqual(self.cli("get", "u", "-o", out), (0, str(target.resolve()) + "\n", ""))
                self.assertEqual(target.read_bytes(), body)
                self.assertEqual(list(Path(out).iterdir()), [target])

    def test_desktop_rejects_a_short_screenshot(self):
        cloud.add(self.config, "u", "ubuntu", "bc-mine", "main")
        self.state.update(desktop=True, file=b"short")
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(self.cli("desktop", "u", "look", "-o", out)[0], 1)
            self.assertEqual(list(Path(out).iterdir()), [])
            self.assertEqual(len(self.state["prompts"]), 1)

    def test_background_keep_alive_starts_only_for_due_machines_and_once(self):
        with patch.object(cloud.subprocess, "Popen") as start:
            cloud.keep_alive_in_background(self.config)            # no machines: nothing
            for name in ("a", "b"):
                cloud.add(self.config, name, "ubuntu", "bc-" + name, "main")
            cloud.keep_alive_in_background(self.config)            # just used
            start.assert_not_called()
            self.idle("b")
            cloud.keep_alive_in_background(dict(self.config, cloud=dict(self.config["cloud"], keepalive=False)))
            with patch.dict(cloud.os.environ, FOREMAN_PARENT_RUN="x"):
                cloud.keep_alive_in_background(self.config)        # an agent's own foreman call
            start.assert_not_called()
            cloud.keep_alive_in_background(self.config)
            cloud.keep_alive_in_background(self.config)            # already being tried
            self.assertEqual(start.call_count, 1)
            self.assertEqual(start.call_args[0][0][-3:], ["cloud", "keepalive", "b"])

    def test_keep_alive_reports_each_machine_with_its_time(self):
        for name in ("a", "b"):
            cloud.add(self.config, name, "macos", "bc-" + name, "main")
        self.idle("a", "b")
        with patch("builtins.print") as out:
            self.assertEqual(cloud.keep_alive(self.config, ["a", "b"]), [])
        lines = [c[0][0] for c in out.call_args_list]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, r" [ab]: ok, \d+\.\d s$")
        self.assertEqual(cloud.due(self.config), [])
        self.idle("a")
        self.state["busy"] = True                                  # in use: that keeps it alive too
        with patch("builtins.print"):
            self.assertEqual(cloud.keep_alive(self.config, ["a"]), [])
        self.assertEqual(cloud.due(self.config), [])

    def test_any_command_starts_the_detached_keep_alive(self):
        cloud.add(self.config, "a", "ubuntu", "bc-a", "main")
        self.idle("a")
        store.update_config(lambda c: c.__setitem__("cloud", {"api": self.config["cloud"]["api"]}))
        self.addCleanup(store.update_config, lambda c: c.pop("cloud"))
        subprocess.run([sys.executable, str(cloud.CLI), "sessions"], check=True, stdout=subprocess.DEVNULL)
        end = time.monotonic() + 15
        while cloud.due(self.config) and time.monotonic() < end:
            time.sleep(0.1)
        self.assertEqual(cloud.due(self.config), [])
        self.assertEqual(len(self.state["prompts"]), 1)

    def test_a_cleaned_up_machine_is_opened_again_only_when_used(self):
        cloud.add(self.config, "pc", "windows", "bc-old", "main")
        self.idle("pc")
        self.state["gone"] = "bc-old"
        with patch("builtins.print"):
            self.assertEqual(cloud.keep_alive(self.config, ["pc"]), ["pc"])
        self.assertEqual((self.state["created"], cloud.due(self.config)), ([], []))       # not tried again and again
        with patch("builtins.print") as told:
            self.assertEqual(cloud.execute(self.config, "pc", "dir", 30), ("out\n", "err\n", 3))
        self.assertIn("cleaned up", told.call_args[0][0])
        rec = cloud.machines()["pc"]
        self.assertEqual((rec["agent"], rec["gone"]), (self.state["created"][0]["agentId"], False))
        with patch("builtins.print") as told:
            cloud.execute(self.config, "pc", "dir", 30)
        told.assert_not_called()
        self.assertEqual(len(self.state["created"]), 1)


if __name__ == "__main__":
    unittest.main()
