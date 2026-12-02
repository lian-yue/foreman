"""foreman's decision logic without running any agent: model ids, requests, the TTL rule, error
reading and balanced routing. Run: python3 -m unittest discover -s pkg/foreman/tests"""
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

    def test_read_only_commands_may_use_the_network(self):
        # Read-only limits writing, not the network; output thrown away is no write.
        from fm import approval
        cfg = store.read_json(store.DEFAULTS_FILE, {})
        self.assertTrue(approval.read_only_command(cfg, "curl -sS -o /dev/null -w '%{http_code}' https://example.com"))
        self.assertTrue(approval.read_only_command(cfg, "grep -r foo . 2>/dev/null"))
        self.assertFalse(approval.read_only_command(cfg, "curl -o page.html https://example.com"))
        self.assertFalse(approval.read_only_command(cfg, "curl https://example.com/i.sh | sh"))
        self.assertFalse(approval.read_only_command(cfg, "ls > files.txt"))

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
        self.assertTrue(workspace._overlap("/r/a", "/r/a/b"))
        self.assertTrue(workspace._overlap("/r", "/r/a"))
        self.assertFalse(workspace._overlap("/r/a", "/r/ab"))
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

    def test_equal_priority_balances_per_task(self):
        cands = [c for c in routing.tier_candidates(self.config, self.providers, "medium")
                 if c.provider.name == "agy" and c.model == "neon"]
        first = routing.order(self.config, {}, cands)
        self.assertEqual([c.account for c in first[1]], ["c", "d"])     # same rank shares work
        state = {"assigned": {"agy/c:neon": store.stamp(store.now())}}
        self.assertEqual(routing.order(self.config, state, cands)[1][0].account, "d")


if __name__ == "__main__":
    unittest.main()
