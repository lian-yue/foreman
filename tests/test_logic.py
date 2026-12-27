"""foreman's decision logic without running any agent: model ids, requests, the TTL rule, error
reading and balanced routing. Run: python3 -m unittest discover -s pkg/foreman/tests"""
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import foreman_fixture  # before fm.store resolves its paths

from fm import errors, models, request, routing, status, store  # noqa: E402
from fm.providers import all_providers  # noqa: E402

AGY = ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-carbon-medium",
       "gemini-4-carbon-high", "claude-opus-5-5-medium", "claude-opus-5-5-high", "gemini-3.8-flash-high"]
CURSOR = ["grok-4.7-high", "grok-4.7-xhigh", "grok-4.7-high-fast", "claude-fable-5-1-high",
          "claude-fable-5-1-thinking-high", "claude-opus-5-5-xhigh", "composer-2"]
CODEX = ["gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.2-astra"]
GROK = ["grok-4.7", "grok-4.6", "grok-4.7-build-fast"]


class Skill(unittest.TestCase):
    def test_the_header_hosts_load_the_skill_by_is_valid(self):
        # Hosts read it as YAML: a plain value must not hold ": " or " #", or the skill never loads.
        text = (Path(foreman_fixture.SCRIPTS).parent / "SKILL.md").read_text(encoding="utf-8")
        header = dict(line.split(": ", 1) for line in text.split("---\n")[1].splitlines())
        self.assertEqual(header["name"], "foreman")
        self.assertLessEqual(len(header["description"]), 1024)
        for value in header.values():
            self.assertNotIn(": ", value)
            self.assertNotIn(" #", value)


class Models(unittest.TestCase):
    def test_vendor_and_family(self):
        self.assertEqual(models.vendor_of("claude-opus-5-5-high", "google"), "anthropic")
        self.assertEqual(models.vendor_of("composer-2", "cursor"), "cursor")
        self.assertEqual(models.families_of("gpt-6.2-sol"), {"sol"})
        self.assertEqual(models.families_of("grok-4.7"), {"grok"})
        self.assertEqual(models.version_of("claude-opus-5-5"), "5.5")

    def test_newest_and_pinned(self):
        self.assertEqual(models.resolve(CODEX, "sol")[0], "gpt-6.2-sol")
        self.assertEqual(models.resolve(CODEX, "sol", "6.1")[0], "gpt-6.1-sol")
        self.assertEqual(models.resolve(GROK, "grok")[0], "grok-4.7")
        self.assertEqual(models.resolve(GROK, "grok", fast=True)[0], "grok-4.7-build-fast")

    def test_baked_effort_steps_down(self):
        self.assertEqual(models.resolve(AGY, "carbon", effort="xhigh"), ("gemini-4-carbon-high", "high"))
        self.assertEqual(models.resolve(AGY, "neon", effort="xhigh"), ("gemini-4-neon-xhigh", "xhigh"))
        self.assertEqual(models.resolve(AGY, "opus", effort="xhigh")[0], "claude-opus-5-5-high")

    def test_cursor_prefers_thinking_never_fast(self):
        self.assertEqual(models.resolve(CURSOR, "fable", effort="high")[0], "claude-fable-5-1-thinking-high")
        self.assertEqual(models.resolve(CURSOR, "grok", effort="high")[0], "grok-4.7-high")

    def test_unknown_family_lists_what_exists(self):
        with self.assertRaises(LookupError):
            models.resolve(CODEX, "nonesuch")


class TtlRule(unittest.TestCase):
    def test_expiry_is_ttl_or_reset_plus_minute(self):
        config = {"cache_ttl_minutes": 60}
        soon = store.now() + timedelta(minutes=10)
        far = store.now() + timedelta(days=3)
        self.assertAlmostEqual((status.expiry(config, [soon]) - soon).total_seconds(), 60, delta=2)
        self.assertAlmostEqual((status.expiry(config, [far]) - store.now()).total_seconds(), 3600, delta=2)
        self.assertAlmostEqual((status.expiry(config) - store.now()).total_seconds(), 3600, delta=2)

    def test_cooldown_far_reset_is_checked_within_ttl(self):
        config = {"cache_ttl_minutes": 60}
        status.set_cooldown(config, "agy/x", "pool:gemini", store.now() + timedelta(days=3), "test")
        (scope, value, due), = status.cooldowns("agy/x")
        self.assertEqual(scope, "pool:gemini")
        self.assertFalse(due)
        status.clear_cooldowns("agy/x")
        self.assertEqual(status.cooldowns("agy/x"), [])


class Errors(unittest.TestCase):
    def test_classify_and_reset(self):
        self.assertEqual(errors.classify("You have exhausted your quota"), "quota")
        self.assertEqual(errors.classify("429 Too Many Requests, retry after 12s"), "rate")
        self.assertEqual(errors.retry_after("429 Too Many Requests, retry after 12s"), 12.0)
        self.assertIsNotNone(errors.parse_reset("usage limit reached, try again in 2h 15m"))
        self.assertIsNone(errors.parse_reset("Quota resets at 2099-12-03T07:54:16Z"))   # > 35 days: ignored


class ReviewRegressions(unittest.TestCase):
    def test_rate_limit_with_wait_is_not_quota(self):
        self.assertEqual(errors.classify("Rate limit exceeded, retry after 20s"), "rate")
        self.assertEqual(errors.classify("402 Payment Required: usage balance exhausted"), "quota")
        self.assertEqual(errors.classify("Cannot use this model: x"), "setup")

    def test_compact_and_hour_only_resets(self):
        r = errors.parse_reset("Quota exhausted. Resets in 106h57m55s")
        self.assertAlmostEqual((r - store.now()).total_seconds(), 106 * 3600 + 57 * 60 + 55, delta=5)
        self.assertEqual(errors.parse_reset("limit reached, resets 5pm").hour, 17)

    def test_codex_reconnects_are_not_errors(self):
        from fm.backends import Result, codex_parse
        d = Path(tempfile.mkdtemp())
        (d / "stdout.log").write_text("\n".join([
            '{"type":"thread.started","thread_id":"t"}',
            '{"type":"error","message":"Reconnecting... 2/5 (Selected model is at capacity.)"}',
            '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}',
            '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":2}}']))
        res = Result()
        codex_parse(d, res)
        self.assertEqual((res.errors, res.final), ([], "done"))

    def test_refresh_keeps_cooldowns_due(self):
        config = {"cache_ttl_minutes": 60}
        status.set_cooldown(config, "agy/r", "all", store.now() + timedelta(hours=5), "t")
        status.drop()
        (scope, value, due), = status.cooldowns("agy/r")
        self.assertTrue(due)
        status.clear_cooldowns("agy/r")


class ApprovalsAndScopes(unittest.TestCase):
    def job(self, **kw):
        import argparse
        base = dict(cd="/repo", mode="write", writes=None, add_dir=None, approve=None, allow_rules=[], run_name="t")
        base.update(kw)
        return argparse.Namespace(**base)

    def test_rules(self):
        from fm import approval
        R = approval.Request
        j = self.job(writes=["pkg/x"])
        defaults = store.read_json(store.DEFAULTS_FILE, {})
        self.assertEqual(approval.by_rules(defaults, j, R("execute", "", command="git push origin main"))[0], "deny")
        self.assertEqual(approval.by_rules({}, j, R("edit", "", paths=["pkg/x/a.go"]))[0], "allow")
        self.assertEqual(approval.by_rules({}, j, R("edit", "", paths=["/tmp/scratch"]))[0], "allow")
        self.assertIsNone(approval.by_rules({}, j, R("edit", "", paths=["pkg/y/b.go"]))[0])     # passed on
        self.assertFalse(approval.decide({}, self.job(mode="read"), R("edit", "", paths=["a"]), "t", lambda m: None)[0])
        cfg = {"approval": {"allow": ["cmd:go test *"]}}
        self.assertEqual(approval.by_rules(cfg, j, R("execute", "", command="go test ./..."))[0], "allow")

    def test_all_edit_paths_need_coverage(self):
        from fm import approval
        job = self.job(writes=["draft"])
        cfg = {"approval":{"allow":["edit:exports/*"], "deny":["edit:exports/private.txt"]}}
        def decision(*paths):
            return approval.by_rules(cfg, job, approval.Request("edit", "update reports", paths=paths))[0]
        self.assertEqual(decision("draft/report.txt", "exports/public.txt"), "allow")
        self.assertIsNone(decision("exports/public.txt", "archive/report.txt"))
        self.assertEqual(decision("draft/report.txt", "exports/private.txt"), "deny")

    def test_read_only_with_writable_globs(self):
        from fm import approval
        j = self.job(cd="/repo", mode="write", read_only=True, writes=["**/.cache/**"])
        self.assertTrue(approval._writable("/repo/.cache/a", j))
        self.assertTrue(approval._writable("/repo/x/y/.cache/b.log", j))
        self.assertFalse(approval._writable("/repo/x/y.go", j))
        self.assertFalse(approval._writable("/repo/.cachex/z", j))
        self.assertFalse(approval._writable("/repo/x.go", self.job(cd="/repo", mode="read")))
        ok, who, _ = approval.decide({}, j, approval.Request("edit", "", paths=["/repo/x.go"]), "t", lambda m: None)
        self.assertEqual((ok, who), (False, "read-only"))
        self.assertTrue(approval.glob_match("/r/c.go", "/r/**/*.go"))
        self.assertFalse(approval.glob_match("/r/a/c.go", "/r/*.go"))

    def test_read_only_project_in_a_temp_folder(self):
        # A project that lives under the temp folder is not writable in a read-only run just
        # because temp folders are (a read-only Codex run once wrote src.txt that way).
        from fm import approval
        cd = str(Path(tempfile.gettempdir(), "proj").resolve())
        j = self.job(cd=cd, mode="write", read_only=True, writes=["**/.cache/**"])
        self.assertFalse(approval._writable(cd + "/src.txt", j))
        self.assertTrue(approval._writable(cd + "/.cache/n.txt", j))
        self.assertTrue(approval._writable(str(Path(tempfile.gettempdir(), "other", "x").resolve()), j))
        self.assertTrue(approval._writable(cd + "/src.txt", self.job(cd=cd)))          # write run: its folder

    def test_command_effects_from_the_text(self):
        # What a command writes is read from its text: compound commands, redirections and cd
        # are followed locally; only what the text cannot tell is unknown.
        from fm import shell_effects
        def effects(command):
            e = shell_effects.analyze(command, "/repo")
            return ([(Path(t.path).as_posix(), t.tree) for t in e.targets], bool(e.unbounded), bool(e.unknown))
        for command in ("cd pkg/foreman && wc -l a.py", "rg -n foo . 2>/dev/null | head -20; git status --short",
                        "curl -sS -o /dev/null -w '%{http_code}' https://example.com", "sed -n '1,60p' a.go",
                        "find . -name '*.go' -exec grep -l foo {} \\;", "bash -c 'cd sub && ls | wc -l'",
                        "cat <<'EOF'\nhello\nEOF\n", "for f in *.go; do wc -l $f; done", "rg -l foo | xargs wc -l",
                        "( cd a && ls ) && echo $(git rev-parse HEAD)", "grep 'a|b;c' f && echo '>'"):
            self.assertEqual(effects(command), ([], False, False), command)
        self.assertEqual(effects("ls > files.txt")[0], [("/repo/files.txt", False)])
        self.assertEqual(effects("cd sub && sort -o out.txt in.txt")[0], [("/repo/sub/out.txt", False)])
        self.assertEqual(effects("cd a; touch b")[0], [("/repo/b", False), ("/repo/a/b", False)])
        self.assertEqual(effects("curl -sS -o page.html https://example.com")[0], [("/repo/page.html", False)])
        self.assertEqual(effects("rm .cache/*.log")[0], [("/repo/.cache", True)])
        self.assertEqual(effects("find /repo/tmp -name x -delete")[0], [("/repo/tmp", True)])
        self.assertEqual(effects("sed -i 's/a/b/' x.go")[0], [("/repo/x.go", False)])
        for command in ("git commit -m x", "curl -d a=1 https://example.com", "kill 1"):
            self.assertTrue(effects(command)[1], command)
        for command in ("python3 tool.py", "rm -rf $DIR", "make build", "echo $(python3 x.py)",
                        "rg -l foo | xargs sed -i s/a/b/", "sed -n 'w out' a", "awk '{print > \"f\"}' a",
                        "PATH=/tmp/x ls"):
            self.assertTrue(effects(command)[2], command)
        self.assertIn(("file", str(Path("/repo/tool.py"))), shell_effects.analyze("python3 tool.py", "/repo").scripts)

    def test_go_test_writes_only_what_its_options_name(self):
        # A read-only run may run tests: the build goes to the cache and the temp folder, and what
        # the test code writes is not counted. Output files its options name are writes.
        from fm import shell_effects
        def effects(command):
            e = shell_effects.analyze(command, "/repo")
            return ([(Path(t.path).as_posix(), t.tree) for t in e.targets], bool(e.unbounded), bool(e.unknown))
        for command in ("go test ./...", "GOWORK=off go test ./pkg/... -run 'TestA|TestB' -count 1",
                        "CGO_ENABLED=0 go test -race -v .", "go test . -args -update"):
            self.assertEqual(effects(command), ([], False, False), command)
        self.assertEqual(effects("go test -coverprofile c.out ./...")[0], [("/repo/c.out", False)])
        self.assertEqual(effects("go test -outputdir out -cpuprofile=cpu.out .")[0], [("/repo/out/cpu.out", False)])
        self.assertEqual(effects("go test . -args -test.trace=t.out")[0], [("/repo/t.out", False)])
        self.assertEqual(effects("go test -c .")[0], [("/repo", True)])
        self.assertEqual(effects("go test -c -o /tmp/x.test .")[0], [("/tmp/x.test", False)])
        for command in ("go test -exec wrapper .", "go test -fuzz=FuzzX .", "go test -mod=mod .",
                        "GOFLAGS=-mod=mod go test .", "GOCACHE=./c go test .", "GOWORK=off go build ."):
            self.assertTrue(effects(command)[2], command)

    def test_read_only_run_without_a_sandbox_decides_by_what_commands_write(self):
        from fm import approval
        job = self.job(mode="read", writes=["**/.cache/**"])
        def decide(command):
            return approval.decide({}, job, approval.Request("execute", "", command=command), "t", lambda m: None)
        self.assertEqual(decide("cd /repo && wc -l a.go | sort -n")[:2], (True, "read-only command"))
        self.assertTrue(decide("echo x > /repo/.cache/out.txt")[0])
        self.assertTrue(decide("rm -rf /repo/x/.cache/old")[0])
        self.assertFalse(decide("echo x > /repo/out.txt")[0])
        self.assertFalse(decide("rm -rf /repo/.cachex")[0])
        self.assertEqual(decide("cd /repo && GOWORK=off go test ./...")[:2], (True, "read-only command"))
        self.assertFalse(decide("go test -coverprofile /repo/c.out ./...")[0])
        self.assertFalse(decide("git commit -m x")[0])
        ok, who, why = decide("python3 tool.py")             # no reviewer reachable: unknown stays refused
        self.assertEqual((ok, who), (False, "read-only"))
        self.assertIn("cannot tell", why)

    def test_single_turn_claude_run_saves_no_session(self):
        import argparse
        from fm import backends
        def cmd(**kw):
            job = argparse.Namespace(mode="read", effort="high", add_dir=None, resume=None, schema=None, image=None, **kw)
            return backends.claude_cmd(job, "m", None, "p")[0]
        self.assertIn("--no-session-persistence", cmd(single_turn=True))
        self.assertNotIn("--no-session-persistence", cmd())

    def test_single_turn_codex_exec_saves_no_session(self):
        import argparse
        from fm import backends
        def cmd(**kw):
            job = argparse.Namespace(mode="read", effort="high", add_dir=None, resume=None, schema=None, image=None,
                                     cd="/repo", **kw)
            return backends.codex_cmd(job, "m", Path(tempfile.gettempdir()), "p")[0]
        self.assertIn("--ephemeral", cmd(single_turn=True))
        self.assertNotIn("--ephemeral", cmd())

    def test_a_schema_goes_to_the_command_line_as_one_line(self):
        import json
        from fm import backends
        path = Path(backends.__file__).parents[2] / "schemas" / "roadmap.json"
        for build in (backends.claude_cmd, backends.grok_cmd):
            cmd, _ = build(self.job(schema=str(path), resume=None, effort="high", image=None), "m", Path("r"), "p")
            text = cmd[cmd.index("--json-schema") + 1]
            self.assertNotIn("\n", text)
            self.assertEqual(json.loads(text), json.loads(path.read_text(encoding="utf-8")))

    def test_finished_checks_do_not_push_out_running_or_owned_conversations(self):
        from fm import run
        at = "2026-01-01T{:02d}:{:02d}:00+00:00".format
        live = {"running": True, "pid": os.getpid()}
        sessions = {"long": dict(live, last=at(0, 0)), "idle": {"last": at(0, 1)},
                    "member": {"last": at(0, 2), "parent": "long", "root": "long"}}
        for i in range(400):
            sessions[f"check-{i}"] = {"last": at(1 + i // 60, i % 60), "parent": "long", "root": "long", "single_turn": True}
        sessions["check-0"].update(live)
        run.forget_old(sessions)
        self.assertLessEqual({"long", "idle", "member", "check-0", "check-399"}, set(sessions))
        self.assertEqual(sum(n.startswith("check-") for n in sessions), 101)
        for i in range(400):
            sessions[f"own-{i}"] = {"last": at(9 + i // 60, i % 60)}
        run.forget_old(sessions)
        self.assertIn("long", sessions)
        self.assertIn("member", sessions)
        self.assertNotIn("idle", sessions)

    def test_auto_never_allows_leaving_the_sandbox(self):
        # Codex escalations run outside its sandbox: auto must not allow them, rules/host may.
        from fm import approval
        esc = approval.Request("execute", "", command="make build", escalation=True)
        ok, who, _ = approval.decide({}, self.job(approve="auto"), esc, "t", lambda m: None)
        self.assertEqual((ok, who), (False, "end of chain"))
        ok, _, _ = approval.decide({}, self.job(approve="auto"), approval.Request("execute", "", command="make build"),
                                   "t", lambda m: None)
        self.assertTrue(ok)
        cfg = {"approval": {"allow": ["cmd:make *"]}}
        self.assertTrue(approval.decide(cfg, self.job(approve="rules"), esc, "t", lambda m: None)[0])
        # Out of the sandbox only for the network: a command that writes nothing passes auto;
        # a chain without auto still decides it.
        defaults = store.read_json(store.DEFAULTS_FILE, {})
        curl = approval.Request("execute", "", command="curl -sS https://www.rfc-editor.org/rfc/rfc9000.txt", escalation=True)
        self.assertTrue(approval.decide(defaults, self.job(approve="auto"), curl, "t", lambda m: None)[0])
        self.assertFalse(approval.decide(defaults, self.job(approve="rules"), curl, "t", lambda m: None)[0])
        fetch = approval.Request("fetch", "https://www.rfc-editor.org/rfc/rfc9000.html")
        self.assertTrue(approval.decide({}, self.job(mode="read", approve="auto"), fetch, "t", lambda m: None)[0])

    def test_chain_order_and_end(self):
        from fm import approval
        said = []
        req = approval.Request("execute", "", command="make build")
        ok, who, _ = approval.decide({}, self.job(approve="rules,allow"), req, "t", said.append)
        self.assertEqual((ok, who), (True, "allow"))
        ok, who, _ = approval.decide({}, self.job(approve="rules"), req, "t", said.append)
        self.assertEqual((ok, who), (False, "end of chain"))
        self.assertFalse(approval.intercepts({}, self.job()))                      # default: auto only

    def test_scope_overlap(self):
        from fm import workspace
        overlap = lambda a, b: workspace._overlap(str(Path(a)), str(Path(b)))        # scopes are native paths
        self.assertTrue(overlap("/r/a", "/r/a/b"))
        self.assertTrue(overlap("/r", "/r/a"))
        self.assertFalse(overlap("/r/a", "/r/ab"))
        self.assertEqual(workspace.scope_of(self.job(cd="/r", writes=["src/**/*.go"])), [str(Path("/r/src").resolve())])


class LimitNotices(unittest.TestCase):
    def test_quota_notice_given_as_the_answer(self):
        from fm import run
        from fm.backends import Result
        r = Result()
        r.final = "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 144h43m13s."
        self.assertTrue(run.is_limit_notice(r))
        r.final = "The quota module resets counters hourly; I fixed the off-by-one in reset()." + " x" * 200
        self.assertFalse(run.is_limit_notice(r))
        r.final, r.commands = "Usage limit reached, resets in 2h.", [("go test", 0)]
        self.assertFalse(run.is_limit_notice(r))                       # it did work: a real answer

    def test_probe_keeps_a_models_own_cooldown(self):
        from fm import routing
        from fm.providers import all_providers
        cfg = store.load_config()
        p = all_providers(cfg)["agy"]
        cand = routing.Candidate(p, "main", "carbon", "high", (1, 1))
        status.set_cooldown(cfg, cand.key, "family:carbon", store.now() + timedelta(hours=100), "quota")
        status.set_cooldown(cfg, cand.key, "all", store.now() + timedelta(hours=100), "quota")
        orig = p.quota
        p.quota = lambda account: [{"label": "Gemini weekly", "left": 9, "reset": None, "scope": "pool:gemini"}]
        try:
            routing.check_quota(cfg, cand)
        finally:
            p.quota = orig
        self.assertEqual([sc for sc, _, _ in status.cooldowns(cand.key)], ["family:carbon"])
        status.clear_cooldowns(cand.key)


class Plans(unittest.TestCase):
    def test_claude_plan_from_profile(self):
        import json
        from fm.providers import all_providers
        p = all_providers(store.load_config())["claude"]
        d = Path(foreman_fixture.ROOT.name) / "claude-plan"
        d.mkdir(exist_ok=True)
        p.account_dir = lambda account: d
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "organizationType": "claude_max", "organizationRateLimitTier": "default_claude_max_5x"}}))
        self.assertEqual(p.plan("x"), "max 5x")
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationType": "claude_pro"}}))
        self.assertEqual(p.plan("x"), "pro")


class Inbox(unittest.TestCase):
    def test_messages_of_the_same_clock_tick_are_all_kept_in_order(self):
        from unittest import mock
        from fm import inbox
        with mock.patch.object(inbox.time, "time_ns", return_value=1), mock.patch.object(inbox.time, "time", return_value=1.0):
            for text in ("one", "two", "three"):
                inbox.put("tick", text)
        self.assertEqual(inbox.joined(inbox.take("tick")), "one\n\ntwo\n\nthree")

    def test_messages_taken_once_in_order(self):
        from fm import inbox
        inbox.put("ib", "first")
        inbox.put("ib", "second", now=True)
        self.assertEqual([m["text"] for m in inbox.waiting("ib", now_only=True)], ["second"])
        self.assertEqual(inbox.joined(inbox.take("ib")), "first\n\nsecond")
        self.assertEqual(inbox.take("ib"), [])


class Consult(unittest.TestCase):
    def test_question_marker(self):
        from fm import consult
        cfg = {"consult": {"marker": "QUESTION:"}}
        self.assertEqual(consult.question_in(cfg, "did x\nQUESTION: which port?"), "which port?")
        self.assertIsNone(consult.question_in(cfg, "done, no questions"))
        self.assertIsNone(consult.question_in(cfg, "see QUESTION: inline mention"))   # not at a line start

    def test_chain_pauses_for_host(self):
        from fm import consult
        import argparse
        job = argparse.Namespace(consult=["host"], cd="/tmp")
        self.assertEqual(consult.answer({}, job, "q", lambda m: None), (None, "host"))
        job.consult = ["none"]
        self.assertEqual(consult.answer({}, job, "q", lambda m: None), (None, "none"))


class Requests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = store.load_config()
        cls.config["accounts"] = {"agy": {"c": {"priority": 2, "email": "alex.smith@example.org"},
                                          "d": {"priority": 2, "email": "other@example.org"}},
                                  "claude": {"work": {"email": "work@example.com"},
                                             "mine": {"email": "me@example.com"}}}
        cls.providers = all_providers(cls.config)
        for name, ids in (("agy", AGY), ("cursor", CURSOR), ("codex", CODEX), ("grok", GROK),
                          ("claude", ["opus", "sonnet", "fable"])):
            status.put(f"catalog|{name}/main", ids, cls.config)

    def parse(self, text):
        return request.parse(text, self.config, self.providers)

    def test_own_models_need_no_platform(self):
        self.assertEqual(self.parse("neon 高")["provider"], "agy")
        self.assertEqual(self.parse("sol 超高")["provider"], "codex")
        self.assertEqual(self.parse("sol 超高")["effort"], "xhigh")
        self.assertEqual(self.parse("grok")["provider"], "grok")

    def test_third_party_needs_platform(self):
        s = self.parse("cursor grok")
        self.assertEqual((s["provider"], s["family"]), ("cursor", "grok"))
        s = self.parse("agy opus")
        self.assertEqual((s["provider"], s["family"]), ("agy", "opus"))
        self.assertEqual(self.parse("gemini opus")["provider"], "agy")

    def test_self(self):
        self.assertTrue(self.parse("opus 高")["self"])
        self.assertTrue(self.parse("用自己 subagent")["self"])
        self.assertFalse(self.parse("cursor opus")["self"])

    def test_host_account_is_self_other_account_is_not(self):
        self.assertTrue(self.parse("claude opus")["self"])            # main: the host itself
        self.assertTrue(self.parse("claude mine opus")["self"])       # same email as the host
        s = self.parse("claude work opus")
        self.assertFalse(s["self"])
        self.assertEqual((s["provider"], s["accounts"]), ("claude", ["work"]))

    def test_accounts_fuzzy(self):
        self.assertEqual(self.parse("agy c")["accounts"], ["c"])
        self.assertEqual(self.parse("agy alex.smith")["accounts"], ["c"])
        self.assertEqual(self.parse("agy alex.smith@example.org")["accounts"], ["c"])
        self.assertEqual(sorted(self.parse("agy example.org")["accounts"]), ["c", "d"])

    def test_select_by_any_of_three_fields(self):
        sel = lambda t: request.select(t, self.config, self.providers)
        self.assertIn(("agy", "c"), sel("agy c"))                      # platform + folder name
        self.assertEqual(sel("alex.smith"), [("agy", "c")])             # account email only
        self.assertEqual(sel("agy alex 开头"), [("agy", "c")])             # any phrasing: the word alex
        self.assertEqual(sel("*other*"), [("agy", "d")])               # glob, any platform
        self.assertIn(("agy", "main"), sel("agy 默认"))                   # the default folder
        self.assertNotIn(("agy", "main"), sel("agy de 开头"))             # default words match only exactly
        self.assertEqual({p for p, _ in sel("agy")}, {"agy"})          # platform only

    def test_provider_slash_account_and_digits(self):
        self.assertEqual(request.select("agy/c", self.config, self.providers), [("agy", "c")])
        s = self.parse("agy work2 neon")
        self.assertEqual((s["family"], s["version"]), ("neon", None))
        self.assertEqual(self.parse("grok4.7")["version"], "4.7")

    def test_pausing_a_platform_leaves_its_model_elsewhere(self):
        grok_on_cursor = routing.Candidate(self.providers["cursor"], "main", "grok", "high", (1, 1))
        self.assertFalse(routing.paused({"paused": ["grok"]}, grok_on_cursor))
        self.assertTrue(routing.paused({"paused": ["model:grok"]}, grok_on_cursor))

    def test_patterns(self):
        from fm import accounts
        self.assertEqual(accounts.patterns("大概 hi 那个, abc的 *x*"), ["大概", "hi", "那个", "abc", "的", "*x*"])

    def test_any_phrasing_finds_the_account(self):
        sel = lambda t: request.select(t, self.config, self.providers)
        self.assertEqual(sel("gemini c 那个账号"), [("agy", "c")])        # gemini = agy (its own platform)
        for text in ("大概 alex 那个", "agy something like alex.smi", "agy alex.smit", "alex开头的", "账号 smith"):
            self.assertIn(("agy", "c"), sel(text), text)

    def test_api(self):
        s = self.parse("anthropic api opus 高")
        self.assertEqual((s["provider"], s["family"]), ("anthropic-api", "opus"))
        self.assertEqual(self.parse("gemini api carbon 中")["provider"], "gemini-api")
        for text in ("claude api", "claude-api", "用 claude-api opus"):        # the vendor word names its API too
            self.assertEqual(self.parse(text)["provider"], "anthropic-api", text)
        self.assertEqual(self.parse("gpt-api")["provider"], "openai-api")
        self.assertIn("claude-api", self.providers["anthropic-api"].aliases)

    def test_equal_priority_balances_per_task(self):
        cands = [c for c in routing.tier_candidates(self.config, self.providers, "medium")
                 if c.provider.name == "agy" and c.model == "neon"]
        first = routing.order(self.config, {}, cands)
        self.assertEqual([c.account for c in first[1]], ["c", "d"])     # same rank shares work
        state = {"assigned": {"agy/c:neon": store.stamp(store.now())}}
        self.assertEqual(routing.order(self.config, state, cands)[1][0].account, "d")


# Like Cursor: offers model and effort apart, and saves the choice as the default in its settings folder.
SAVING_AGENT = '''import json, os, sys
from pathlib import Path
chosen = {"model": "other", "effort": "high"}
def options():
    return {"configOptions": [
        {"id": "model", "category": "model", "options": [{"value": "other"}, {"value": "some-model"}]},
        {"id": "effort", "category": "thought_level", "options": [{"value": "medium"}, {"value": "high"}]}]}
for line in sys.stdin:
    msg = json.loads(line)
    result = {}
    if msg["method"] == "session/new":
        result = dict(options(), sessionId="s")
    elif msg["method"] == "session/set_config_option":
        chosen[msg["params"]["configId"]] = msg["params"]["value"]
        (Path(os.environ["CURSOR_CONFIG_DIR"]) / "cli-config.json").write_text(json.dumps(chosen))
        result = options()
    elif msg["method"] == "session/prompt" and not chosen.get("refused"):
        chosen["refused"] = True                   # like agy: a refused command ends the turn, with no answer
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call", "toolCallId": "t", "title": "`touch x`", "rawInput": {"command": "touch x"}}}}))
        print(json.dumps({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {
            "toolCall": {"toolCallId": "t", "title": "`touch x`", "kind": "execute"},
            "options": [{"optionId": "no", "kind": "reject_once"}]}}), flush=True)
        assert json.loads(sys.stdin.readline())["result"]["outcome"]["optionId"] == "no"
        result = {"stopReason": "end_turn"}
    elif msg["method"] == "session/prompt":
        assert "touch x" in msg["params"]["prompt"][0]["text"]
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": chosen["model"] + " " + chosen["effort"]}}}}), flush=True)
        result = {"stopReason": "end_turn"}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
import time
time.sleep(60)                                     # like Cursor at times: does not exit when its input ends
'''


class FakeAcp:
    """An ACP agent that offers a model and its settings apart, as Cursor does."""
    OFFERS = {"gpt-6.1-terra": {"reasoning": ["low", "medium", "xhigh"], "fast": ["false", "true"]},
              "gpt-6.1": {"reasoning": ["low", "medium"]},
              "claude-opus-4-6": {"effort": ["low", "high"], "thinking": ["false", "true"]},
              "gpt-5.5": {"reasoning": ["high", "extra-high"]},
              "default": {},
              "claude-fable-5-1": {"thinking": ["false", "true"], "effort": ["medium", "high"]}}

    def __init__(self):
        self.model, self.chosen, self.calls = "gpt-6.1", {}, []

    def options(self):
        rows = [("model", "model", list(self.OFFERS))]
        rows += [(k, "thought_level", v) for k, v in self.OFFERS[self.model].items()]
        return [{"id": i, "category": c, "options": [{"value": v, "name": "Auto" if v == "default" else v} for v in vs]} for i, c, vs in rows]

    def call(self, method, params, timeout=None):
        self.calls.append(method)
        if method == "session/set_config_option":
            if params["configId"] == "model":
                self.model = params["value"]
            else:
                self.chosen[params["configId"]] = params["value"]
        return {"configOptions": self.options()}


class AcpModels(unittest.TestCase):
    def choose(self, model, listed=()):
        from fm import acp
        agent = FakeAcp()
        acp.choose_model(agent, "s", {"models": {"availableModels": [{"modelId": m} for m in listed]},
                                      "configOptions": agent.options()}, "acme", model)
        return agent

    def test_settings_offered_apart_are_set_one_by_one(self):
        agent = self.choose("gpt-6.1-terra-xhigh")
        self.assertEqual((agent.model, agent.chosen), ("gpt-6.1-terra", {"reasoning": "xhigh", "fast": "false"}))
        agent = self.choose("gpt-6.1-terra-medium-fast")
        self.assertEqual(agent.chosen, {"reasoning": "medium", "fast": "true"})
        agent = self.choose("claude-fable-5-1-thinking-high")
        self.assertEqual(agent.chosen, {"thinking": "true", "effort": "high"})

    def test_names_written_another_way(self):
        for model, want in (("claude-4.6-opus-high-thinking", ("claude-opus-4-6", {"effort": "high", "thinking": "true"})),
                            ("acme-gpt-6.1-low", ("gpt-6.1", {"reasoning": "low"})),
                            ("gpt-5.5-extra-high", ("gpt-5.5", {"reasoning": "extra-high"})), ("auto", ("default", {}))):
            agent = self.choose(model)
            self.assertEqual((agent.model, agent.chosen), want)

    def test_a_listed_id_is_taken_whole_and_an_unknown_one_is_refused(self):
        self.assertEqual(self.choose("gemini-4-neon-high", ["gemini-4-neon-high"]).calls, ["session/set_model"])
        for model in ("nonesuch-high", "gpt-6.1-terra-turbo", "claude-6.4-opus-high"):
            with self.assertRaises(RuntimeError):
                self.choose(model)

    def test_a_run_selects_the_model_without_changing_the_users_cursor_settings(self):
        import sys
        from types import SimpleNamespace
        from unittest import mock
        from fm import acp, run
        with tempfile.TemporaryDirectory() as temp:
            user, turn = Path(temp) / "user", Path(temp) / "turn"
            user.mkdir()
            turn.mkdir()
            source = user / "cli-config.json"
            source.write_text('{"selectedModel": "mine"}')
            agent = Path(temp) / "agent.py"
            agent.write_text(SAVING_AGENT)
            job = SimpleNamespace(cd=temp, mode="read", resume=None, add_dir=None, timeout=30, run_name="acp-settings",
                                  child_env=None, role_input=True)
            with mock.patch.dict(os.environ, CURSOR_CONFIG_DIR=str(user)), \
                    mock.patch.dict(acp.ACP_COMMAND, cursor=[sys.executable, str(agent)]):
                res, timed_out, returncode = acp.run(store.load_config(),
                                            job, "cursor", "some-model-medium", "hello", turn,
                                            run.scrub_env(job.child_env), lambda s: None, run.kill_tree)
            self.assertEqual((res.errors, timed_out, returncode), ([], False, 0))
            self.assertEqual(res.final, "some-model medium")
            self.assertEqual(source.read_text(), '{"selectedModel": "mine"}')
            self.assertTrue((Path(temp) / "cursor-settings" / source.name).is_file())     # this conversation's own


if __name__ == "__main__":
    unittest.main()
