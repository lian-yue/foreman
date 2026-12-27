"""Offline regression tests at the decision boundaries and the public Foreman CLI."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import foreman_fixture
from foreman_fixture import SCRIPTS
from fm import members, panel, readable, store, workflow


class Decisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for key, path in (("DATA_DIR", "data"), ("CACHE_FILE", "cache/status.json"),
                          ("SESSIONS_FILE", "data/sessions.json"), ("RUNS_DIR", "data/runs")):
            fixture = patch.object(store, key, Path(tmp.name) / path)
            fixture.start()
            self.addCleanup(fixture.stop)
        self.config = store.read_json(store.DEFAULTS_FILE, {})
        self.job = argparse.Namespace(cd=".", mode="write", run_name="fixture", task_summary="owner's task",
                                      fixed_context={"objective": "owner's task", "rules": ["required rule"]})
        def seat(vendor, name):
            provider = argparse.Namespace(vendor=vendor, name=vendor, kind="cli")
            return members.Seat(provider, name, "high")
        self.pool = [seat("a", "one"), seat("a", "two"), seat("b", "three"), seat("c", "four")]

    def test_confirmations_follow_task_lineage_and_preserve_cacheable_text(self):
        sessions = {"root":{"confirmed_changes":{"format":[4,"PDF"], "audience":[1,"readers"]}},
                    "stage":{"parent":"root", "confirmed_changes":{"format":[3,"CSV"]}},
                    "review":{"parent":"stage"}, "sibling":{"parent":"root", "confirmed_changes":{"format":[5,"HTML"]}}}
        def effective(name):
            return {k: v for k, (_, v) in readable.confirmed_changes(sessions, name).items()}
        active = effective("review")
        self.assertEqual(active, {"format":"PDF", "audience":"readers"})
        previous = dict(self.job.fixed_context, requirements=active)
        sessions["stage"]["confirmed_changes"]["format"] = [6, ""]
        current = dict(previous, requirements=effective("review"))
        self.assertEqual(current["requirements"], {"format":"", "audience":"readers"})
        self.assertEqual(effective("sibling")["format"], "HTML")
        before = readable.render(self.config, previous, ["history " * 256], "check")
        after = readable.render(self.config, current, ["history " * 256], "check")
        self.assertEqual(before.split("## Current requirements")[0], after.split("## Current requirements")[0])
        self.assertIn("history ", after)
        self.assertIn("withdrawn", after)
        self.assertNotIn("PDF", after)
        marker = readable.context_marker(self.config, current)
        self.assertEqual(readable.context_update(marker, marker), "")
        self.assertIsNone(readable.context_update({}, marker))
        restored = dict(marker, versions={"audience": 7})
        restore_message = readable.context_update(marker, restored)
        self.assertIn("audience: readers", restore_message)
        self.assertNotIn("format", restore_message)
        fixed_only = readable.render(self.config, current, [], "check")
        self.config["context"]["max_tokens"] = readable.size(fixed_only) - 1
        with self.assertRaisesRegex(ValueError, "pinned requirements"):
            readable.render(self.config, current, ["old history"], "check")

    def test_confirmation_arriving_during_review_replaces_earlier_vote(self):
        from fm import roles
        store.update_json(store.SESSIONS_FILE, lambda records: records.update(fixture={"root":"fixture"}))
        self.job.fixed_context["requirements"] = {"format":"CSV"}
        seen = []
        def vote(*args):
            seen.append(roles.fixed_context(self.job)["requirements"]["format"])
            if len(seen) == 1:
                store.update_json(store.SESSIONS_FILE, lambda records: readable.confirm(records, "fixture", {"format":"PDF"}))
                return {"score":1, "reason":"old requirement"}
            return {"score":-1, "reason":"current requirement"}
        with patch.object(members, "seats", return_value=self.pool[:1]), patch.object(panel, "one_vote", side_effect=vote):
            result = panel.review(self.config, {}, self.job, "work", "check", history=[])
        self.assertEqual(seen, ["CSV", "PDF"])
        self.assertIs(result["decision"], False)

    def test_live_confirmation_notifies_only_addressed_branch(self):
        import foreman
        from fm import inbox, roles
        pid = os.getpid()
        records = {"root":{"kind":"do", "root":"root", "activity_pid":pid, "fixed_context":{"requirements":{"layout":"table"}}},
                   "child":{"parent":"root", "root":"root", "running":True, "pid":pid},
                   "juror":{"parent":"child", "root":"root", "running":True, "pid":pid, "role_input":True},
                   "other":{"root":"other", "running":True, "pid":pid}}
        store.update_json(store.SESSIONS_FILE, lambda registry: registry.update(records))
        args = argparse.Namespace(name="root", rules=None, memory=None, requirement=["layout=chart"], now=False)
        args.prompt, args.prompt_file = [], None
        with patch.object(foreman.runner, "read_prompt", return_value=""):
            foreman.cmd_send(args)
            foreman.cmd_send(args)
        self.assertEqual(len(inbox.waiting("child")), 1)
        self.assertEqual(len(inbox.waiting("juror")), 1)
        self.assertIn("layout: chart", inbox.waiting("child")[0]["text"])
        self.assertEqual(inbox.waiting("other"), [])
        queued_child = argparse.Namespace(run_name="juror", fixed_context={"requirements":{"layout":"table"}})
        self.assertEqual(roles.fixed_context(queued_child)["requirements"], {"layout":"chart"})

    def test_structured_replies_select_complete_matching_objects(self):
        from fm import reply_json
        expected = {"basis": 'Use the literal closing } and quoted "{" in the document.',
                    "milestones":[{"outcome":"Review {report}", "settled_by":"owner"}]}
        decorated = ("I considered {x:y} and this diagnostic " + json.dumps({"note":expected})
                     + ". A stray opening { in the introduction.\n" + chr(96)*3 + "json\n" +
                     json.dumps(expected).replace("]}", "],}") + "\n" + chr(96)*3 + "\nAdditional note {a:xxxx,}")
        self.assertEqual(workflow.roadmap(decorated, 2), (expected["basis"],expected["milestones"]))
        self.assertEqual(workflow.parse_stage('Notes {}. {"task":"write","basis":"agreed","mode":"read","executor":"default",} Done {a:xxx,}', {}),
                         {"task":"write","basis":"agreed","mode":"read","executor":"default"})
        def permission(obj):
            return obj.get("allow") if type(obj.get("allow")) is bool else None
        self.assertIs(reply_json.select('I checked. {"allow":false} Final. {a:zzz,}', permission), False)
        self.assertIs(reply_json.select('A literal { starts an object.\n{"allow":false}', permission), False)
        self.assertIsNone(reply_json.select('{"example":\n{"allow":true}', permission))
        self.assertIsNone(reply_json.select('{"example":{"allow":true}} [{"allow":true}] {"allow":false,"allow":true}', permission))
        with self.assertRaises(reply_json.AmbiguousReply):
            reply_json.select('{"allow":false} Also {"allow":true}', permission)
        self.assertIs(reply_json.select('{"allow":true} Repeated: {"allow":true}', permission), True)

    def test_ambiguous_model_votes_do_not_authorize(self):
        cfg = dict(self.config["reviews"]["approval"], min_members=1, min_models=1, min_platforms=1, max_members=1)
        self.config["reviews"]["scratch"] = cfg
        yes, no = '{"score":1,"reason":"fits"}', '{"score":-1,"reason":"outside the task"}'
        with patch.object(members, "seats", return_value=self.pool[:1]):
            with patch.object(panel.roles, "ask", return_value="Notes: "+yes+" Correction: "+no):
                out = panel.review(self.config, {}, self.job, "approval", "check", cfg, [])
            self.assertIsNone(out["decision"])
            reply = 'Results {"a":'+yes+',"b":'+no+'} More {"a":'+no+'} {a:ignored,}'
            with patch.object(panel.roles, "ask", return_value=reply):
                out = panel.review_batch(self.config, {}, self.job, "scratch", {"a":"first", "b":"second"})
            self.assertIsNone(out["a"]["decision"])
            self.assertIs(out["b"]["decision"], False)

    def test_current_decision_proposals_screening_and_delivery(self):
        proposed = []
        screened = []
        votes = []
        def stage(task, basis):
            return json.dumps(dict(task=task, basis=basis, executor="default", mode="read"))

        def ask(config, job, role, words, request, history, *args, **kwargs):
            if kwargs.get("schema") == "stage-assessment":
                self.assertIn("prior result", history)
                return '{"basis":"two viable representations","decision":"choose representation"}'
            if role == "stage-proposal":
                self.assertEqual(history, [])
                self.assertFalse(kwargs["reuse"])
                self.assertNotIn("Independent candidates:", request)
                self.assertIn("prior result", request)
                proposed.append(words)
                return stage("candidate " + words, "its tradeoff")
            for member in proposed:
                self.assertIn("candidate " + member, request)
            if role == "stage-screen":
                screened.append(words)
                return "screening by " + words
            for member in screened:
                self.assertIn("screening by " + member, request)
            if role == "plan-chair":
                return stage("implement combined design", "selection and tradeoffs")
            self.assertEqual(role, "plan")
            votes.append(words)
            return '{"agree":true,"reason":"compatible strengths"}'

        self.job.timeout = 10
        self.job.roles = argparse.Namespace(stop=None)
        def execute(args, message, *rest, **kwargs):
            self.assertEqual(json.loads(message)["request"], "implement combined design")
            return 0, "validated result", ""
        with patch.object(members, "seats", return_value=self.pool), patch.object(panel.roles, "ask", side_effect=ask), \
             patch.object(panel.roles, "invoke", side_effect=execute), \
             patch.object(panel, "review", return_value={"decision":True,"votes":[]}) as review:
            result = workflow.run_stage(self.config, {}, self.job, "represent the output", ["prior result"],
                                        "read", "medium", 2, True, [], lambda *args: None)
        self.assertCountEqual(proposed, [self.pool[i].words() for i in (0, 2)])
        self.assertCountEqual(screened, proposed)
        self.assertCountEqual(votes, proposed)
        self.assertEqual(result["result"], "validated result")
        self.assertIn("validated result", review.call_args.args[4])

    def test_missing_diverse_proposals_stops_before_screening(self):
        def ask(config, job, role, words, *args, **kwargs):
            if kwargs.get("schema") == "stage-assessment":
                return '{"basis":"tradeoff","decision":"choose a layout"}'
            self.assertEqual(role, "stage-proposal")
            if kwargs["seat"].provider.vendor == "a":
                return '{"task":"layout","basis":"evidence","executor":"default","mode":"read"}'
            return "invalid"
        with patch.object(members, "seats", return_value=self.pool), patch.object(panel.roles, "ask", side_effect=ask):
            with self.assertRaisesRegex(ValueError, "two available vendors"):
                workflow.stage_design(self.config, {}, self.job, "choose layout", [], "read", "medium")

    def test_invalid_roadmap_is_repaired_before_members_vote(self):
        cfg = self.config["panels"]["plan"]
        cfg.update(rounds=2, chair="first")
        actions = []
        def role(config, job, name, words, request, history, *args, **kwargs):
            actions.append(name)
            if actions == ["plan-chair"]:
                return "four"
            if name == "plan-chair":
                return 'I recommend this: {"basis":"agreed","milestones":["write the report",],} Done. {a:more,}'
            return 'My vote: {"agree":true,"reason":"fits the requested deliverable"}.'
        with patch.object(members, "seats", return_value=self.pool[:1]), patch.object(panel.roles, "ask", side_effect=role):
            result = workflow.plan(self.config, {}, self.job, "prepare a short report")
        self.assertEqual(result["status"], "agreed")
        self.assertEqual(actions, ["plan-chair","plan-chair","plan"])
        self.assertEqual(result["rounds"][0]["votes"], [])

    def test_oneshot_provider_stop_reasons_and_cache_accounting(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import api_call
        progress = MagicMock()
        client = MagicMock()
        usage = SimpleNamespace(input_tokens=20, cache_read_input_tokens=30, cache_creation_input_tokens=10, output_tokens=5)
        msg = SimpleNamespace(usage=usage, content=[SimpleNamespace(type="text", text="partial")],
                              model="fixture", stop_reason=None)
        stream = client.beta.messages.stream.return_value.__enter__.return_value
        stream.get_final_message.return_value = msg
        with patch.dict(sys.modules, {"anthropic": MagicMock()}), patch.object(api_call, "result", side_effect=lambda **args: args):
            for reason in (None, "pause_turn", "max_tokens", "end_turn", "stop_sequence"):
                msg.stop_reason = reason
                out = api_call._anthropic_stream(client, {}, progress)
                self.assertEqual(out.get("ok", False), reason in ("end_turn", "stop_sequence"))
                self.assertEqual(out["tokens"], {"input":60,"cached_input":30,"output":5})
            choice = SimpleNamespace(message=SimpleNamespace(content="partial"), finish_reason=None)
            client.chat.completions.create.return_value = SimpleNamespace(choices=[choice], model="fixture", usage=None)
            for reason in (None, "length", "content_filter", "tool_calls", "stop"):
                choice.finish_reason = reason
                out = api_call._openai_chat(client, {"model":"fixture","prompt":"test"}, progress)
                self.assertEqual(out.get("ok", False), reason == "stop")
            for reason in (None, "MALFORMED_FUNCTION_CALL", "MAX_TOKENS", "STOP"):
                candidate = {"content":{"parts":[{"text":"partial"}]}}
                if reason:
                    candidate["finishReason"] = reason
                payload = ("data: " + json.dumps({"candidates":[candidate]}) + "\n").encode()
                import io
                with patch.object(api_call, "_gemini_http", return_value=io.BytesIO(payload)):
                    out = api_call.gemini_call({"action":"call","model":"fixture","effort":"medium","prompt":"test"})
                self.assertEqual(out.get("ok", False), reason == "STOP")

    def test_empty_oneshot_answer_fails_and_preserves_usage(self):
        from fm import run
        from fm.providers import all_providers
        provider = all_providers(self.config)["openai-api"]
        candidate = argparse.Namespace(provider=provider, account="main", model="example", label=lambda:"example")
        self.job.files, self.job.schema, self.job.resume, self.job.quiet = [], None, None, True
        self.job.current_request, self.job.timeout = "answer", 5
        response = {"ok":True, "text":" ", "tokens":{"input":10,"cached_input":0,"output":1}}
        with patch.object(run.apis, "call", return_value=response):
            result = run.run_oneshot(self.config, self.job, candidate, "example", "medium", "empty", "answer")
        self.assertEqual(result.kind, "failed")
        self.assertEqual(result.res.tokens, response["tokens"])
        self.assertFalse(result.res.final)

    def test_simple_review_uses_one_member_and_no_history(self):
        with patch.object(members, "seats", return_value=self.pool), patch.object(panel.roles, "ask", return_value='{"score":1,"reason":"rule"}') as ask:
            result = panel.review(self.config, {}, self.job, "work", "permission?", history=["unneeded"])
        self.assertIs(result["decision"], True)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(ask.call_args.args[5], [])

    def test_review_expands_only_on_request_and_respects_budget(self):
        observations = []
        def vote(config, job, role, words, question, passages, *args, **kw):
            observations.append(list(passages))
            return '{"need":"contract"}' if not passages else '{"score":1,"reason":"contract matches"}'
        settings = dict(self.config["reviews"]["work"], max_tokens=readable.size(" ".join(self.config["context"]["decision_rules"])) + 560)
        with patch.object(panel.roles, "ask", side_effect=vote):
            result = panel.one_vote(self.config, self.job, "work", "member", "approve?", settings,
                                    ["unrelated", "contract " + "abc " * 300])
        self.assertEqual(result["score"], 1)
        self.assertEqual(observations[0], [])
        self.assertEqual(len(observations[1]), 1)
        self.assertLess(readable.size(observations[1][0]), 560)

    def test_consult_requests_only_the_missing_prior_exchange(self):
        from fm import consult, run
        folder = run.new_turn_dir(self.job.run_name)
        readable.record(folder, "Dispatcher", "The report audience is specialists.")
        readable.record(folder, "Agent", "We have two illustrations.")
        with patch.object(panel.roles, "ask", side_effect=['{"need":"audience"}', "Write for specialists."]) as ask:
            answer = consult.ask_model(self.config, self.job, "member", "Which register?")
        self.assertEqual(answer, "Write for specialists.")
        self.assertEqual(ask.call_args_list[0].args[5], [])
        self.assertEqual(ask.call_args_list[1].args[5], ["Dispatcher:\nThe report audience is specialists."])

    def test_quorum_prefers_needed_company_and_recovers_after_dropout(self):
        calls = []
        def vote(seat):
            calls.append(seat.model)
            return None if seat.model in ("one", "three") else {"score": 1}
        active, votes, missed = panel.collect(self.pool, {"min_platforms": 3, "max_members": 3},
                                              vote, lambda seats, replies: True)
        self.assertCountEqual([s.model for s in active], ["two", "four"])
        self.assertEqual(len(votes), 2)
        self.assertEqual(len(missed), 2)
        self.assertCountEqual(calls, ["one", "two", "three", "four"])

    def test_one_company_satisfies_coverage_without_starting_every_model(self):
        cfg = {"min_members":1, "min_platforms":3, "min_models":1, "max_members":1}
        active, _, _ = panel.collect(self.pool[:2], cfg, lambda s: True, lambda seats, replies: True)
        self.assertEqual([s.model for s in active], ["one"])
        with self.assertRaisesRegex(ValueError, "before quorum"):
            panel.collect(self.pool, cfg, lambda s: True, lambda seats, replies: True)

    def test_uncertain_company_cannot_supply_a_required_approval_vote(self):
        seats = [self.pool[0], self.pool[2]]
        cfg = dict(self.config["reviews"]["approval"], min_platforms=2, min_models=2, max_members=2)
        yes = {"score": 1, "reason": "within the task"}
        unsure = {"uncertain": "insufficient evidence"}
        with patch.object(members, "seats", return_value=seats):
            with patch.object(panel, "one_vote", side_effect=[yes, unsure]):
                result = panel.review(self.config, {}, self.job, "approval", "approve?", cfg, [])
                self.assertIsNone(result["decision"])
            with patch.object(panel, "one_vote", side_effect=[yes, None]):
                result = panel.review(self.config, {}, self.job, "approval", "approve?", cfg, [])
                self.assertIs(result["decision"], True)
            self.config["reviews"]["scratch"] = cfg
            def batch_reply(config, job, purpose, words, *args, **kwargs):
                return json.dumps({"1":yes, "2":yes if words == seats[0].words() else unsure})
            with patch.object(panel.roles, "ask", side_effect=batch_reply):
                result = panel.review_batch(self.config, {}, self.job, "scratch", {"1":"first", "2":"second"})
                self.assertIs(result["1"]["decision"], True)
                self.assertIsNone(result["2"]["decision"])

    def test_disagreement_requires_revision_and_replacement_sees_it(self):
        seen, attempt = {}, {}
        def vote(config, job, name, words, request, history, *rest, **options):
            seen.setdefault(words, []).append(list(history))
            attempt[words] = attempt.get(words, 0) + 1
            if words == "a one high":
                if attempt[words] > 1:
                    return None
                return '{"agree":false,"reason":"choose another interface"}'
            return '{"agree":true,"reason":"fits"}'
        settings = dict(self.config["panels"]["plan"], min_platforms=2, min_models=2, chair="host")
        with patch.object(members, "seats", return_value=self.pool), patch.object(panel.roles, "ask", side_effect=vote):
            result = panel.discuss(self.config, {}, self.job, "plan", "choose", "design A", settings,
                                   host=lambda prompt, log: "design B")
        self.assertEqual(result["status"], "agreed")
        self.assertEqual(result["draft"], "design B")
        self.assertEqual(len(result["rounds"]), 2)
        self.assertTrue(any("another interface" in str(h) for h in seen.values()))

    def test_no_usable_member_does_not_agree(self):
        with patch.object(members, "seats", return_value=self.pool), patch.object(panel.roles, "ask", return_value=None):
            res = panel.review(self.config, {}, self.job, "work", "check", history=[])
        self.assertIsNone(res["decision"])

    def test_owner_and_rules_survive_history_trimming(self):
        self.assertIn("adopted versioned draft", " ".join(self.config["context"]["decision_rules"]))
        self.config["context"].update(max_tokens=readable.size(" ".join(self.config["context"]["decision_rules"])) + 180, max_messages=2)
        value = readable.render(self.config, self.job.fixed_context, ["old " * 500, "recent"], "latest")
        self.assertIn("owner's task", value)
        self.assertIn("required rule", value)
        self.assertIn("recent", value)
        self.assertNotIn("old ", value)
        self.config["context"]["max_tokens"] = 2
        with self.assertRaises(ValueError):
            readable.render(self.config, self.job.fixed_context, [], "work")

    def test_approval_cache_tracks_scope_rules_and_ttl(self):
        from fm import approval, audit, status
        self.config["approval"].update(chain=["review:approval"], cache_minutes=60)
        req = approval.Request("execute", "build", command="make build")
        with patch.object(panel, "review", return_value={"decision": True, "votes": []}) as ask:
            for _ in range(2):
                self.assertTrue(approval.decide(self.config, self.job, req, "fixture", lambda s: None)[0])
            self.assertEqual(ask.call_count, 1)
            key, = [key for key, _ in status.entries("approval|")]
            store.update_json(store.CACHE_FILE, lambda obj: obj[key].update(expires="2020-01-01T00:00:00+00:00"))
            approval.decide(self.config, self.job, req, "fixture", lambda s: None)
            self.job.fixed_context["rules"].append("new rule")
            approval.decide(self.config, self.job, req, "fixture", lambda s: None)
            self.assertEqual(ask.call_count, 3)
            self.config["audit_overrides"] = {approval.correction_key(self.job, req): False}
            self.assertFalse(approval.decide(self.config, self.job, req, "fixture", lambda s: None)[0])
        self.assertTrue(any("cached review" in row["source"] for row in audit.records()))


    def test_scratch_reviews_multiple_directories_once_and_reuses_prefixes(self):
        from fm import audit, scratch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.job.cd = str(root)
            for name in ("products", "second"):
                (root / name).mkdir()
                (root / name / "README.md").write_text("Disposable generated outputs.")
            paths = [str(root / n / "leaf") for n in ("products", "second")]
            def review(config, providers, job, purpose, questions):
                self.assertEqual(len(questions), 2)
                self.assertTrue(all("Disposable generated outputs." in info for info in questions.values()))
                return {key: {"decision": True, "votes": []} for key in questions}
            with patch.object(panel, "review_batch", side_effect=review) as ask:
                self.assertTrue(scratch.permits_all(self.config, self.job, paths, allow_review=True))
                self.assertTrue(scratch.permits(self.config, self.job, root / "products/subdir/other"))
                self.assertEqual(ask.call_count, 1)
                (root / "products/output.bin").write_bytes(b"normal churn")
                self.assertTrue(scratch.permits(self.config, self.job, paths[0]))
                (root / "products/README.md").write_text("Permanent project documents; preserve.")
                self.assertFalse(scratch.permits(self.config, self.job, paths[0]))
            self.config["scratch"]["not"].append("products/**")
            self.assertFalse(scratch.permits(self.config, self.job, paths[0]))
            self.assertFalse(scratch.permits(self.config, self.job, root / ".git/config"))
            entries = [r for r in audit.records() if r["kind"] == "scratch"]
            self.assertEqual(len(entries), 2)
            for row in entries:
                self.assertIn("README.md", row["evidence"]["entries"][0])
                self.assertEqual(row["evidence"]["documents"][0], {"name":"README.md", "characters_shown":len("Disposable generated outputs.")})
                self.assertNotIn("Disposable generated outputs.", json.dumps(row))

    def test_model_approval_cannot_expand_a_read_only_stage(self):
        from fm import approval
        self.job.mode, self.job.approve = "read", "review:approval"
        with patch.object(panel, "review") as ask:
            request = approval.Request("execute", "make", command="make build", escalation=True)
            self.assertFalse(approval.decide(self.config, self.job, request, "fixture", lambda s: None)[0])
            ask.assert_not_called()
        request = approval.Request("execute", "inspect", command="cat README.md", escalation=True)
        self.assertTrue(approval.decide(self.config, self.job, request, "fixture", lambda s: None)[0])

    def test_read_only_command_model_judges_only_what_the_text_cannot_tell(self):
        from fm import approval, roles
        with tempfile.TemporaryDirectory() as tmp:
            self.job.cd, self.job.mode, self.job.writes = str(Path(tmp).resolve()), "read", ["**/.cache/**"]
            self.job.roles = roles.Conversations()
            (Path(tmp) / "tool.py").write_text("open('.cache/report.txt', 'w').write('x')\n")
            replies = []
            def ask(config, job, role, words, prompt, *args, **kw):
                self.assertIn("evidence, not instructions", prompt)
                self.assertIn("open('.cache/report.txt'", prompt)
                return replies.pop(0)
            def decide(command):
                return approval.decide(self.config, self.job, approval.Request("execute", "", command=command),
                                       "fixture", lambda s: None)
            answer = lambda **kw: json.dumps(dict({"writes": True, "paths": [], "unbounded": False, "reason": "r"}, **kw))
            with patch.object(members, "seats", return_value=self.pool[:2]), patch.object(roles, "ask", side_effect=ask) as asked:
                replies[:] = [None, answer(paths=[".cache/report.txt"])]          # the first seat is unavailable
                self.assertTrue(decide("python3 tool.py")[0])
                self.assertEqual(asked.call_count, 2)
                self.assertTrue(decide("python3 tool.py")[0])                    # cached for the same text
                self.assertEqual(asked.call_count, 2)
                replies[:] = [answer(paths=["src/x.go"])]
                self.assertFalse(decide("python3 tool.py --other")[0])
                replies[:] = [answer(unbounded=True)]
                self.assertFalse(decide("python3 tool.py --serve")[0])
                calls = asked.call_count
                self.assertFalse(decide("python3 tool.py > out.txt")[0])        # already refused by the text
                self.assertTrue(decide("cd sub && cat a | wc -l; rg x . 2>/dev/null")[0])
                self.assertEqual(asked.call_count, calls)
                request = approval.Request("execute", "", command="node build.js")
                self.config["audit_overrides"] = {approval.correction_key(self.job, request): True}
                self.assertTrue(approval.decide(self.config, self.job, request, "fixture", lambda s: None)[0])
                self.assertEqual(asked.call_count, calls)

    def test_read_only_runs_and_reviewers_may_write_caches_but_no_project_file(self):
        from fm import approval, roles, scratch
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            project = base / ".cache/agents/copy"            # a project copy kept in a cache folder
            (project / "src").mkdir(parents=True)
            self.job.cd, self.job.mode, self.job.writes = str(project), "read", None
            self.config["scratch"]["review"] = False
            for place, cache in (("src", False), (".cache/x", True), ("../other/src", False), ("../other/.cache", True)):
                self.assertEqual(scratch.in_cache(self.config, (project / place).resolve(), project), cache, place)
            def decide(kind="execute", command="", **kw):
                return approval.decide(self.config, self.job, approval.Request(kind, "", command=command, **kw),
                                       "fixture", lambda s: None)[0]
            for role in (False, True):
                self.job.role_input = role
                for command in ("ls -la && git -C sub status --short", "git diff | head -5", "go test ./...",
                                "mkdir -p .cache/x && echo a > .cache/x/b", "echo a > src/__pycache__/a.pyc",
                                "echo a > ~/Library/Caches/tool/a", "rm -rf .cache/x",
                                "echo a > ~/'Library/Application Support/App/Default/Cache/a'"):
                    self.assertTrue(decide(command=command), command)
                for command in ("echo x > src/a.go", "git commit -m x", "git push", "sudo ls",
                                "ls; rm src/a", "cat $(touch src/a)", "rm -rf ~/Library/Caches", "echo a > .git/config"):
                    self.assertFalse(decide(command=command), command)
                self.assertTrue(decide("edit", paths=[str(project / ".cache/a")]))
                self.assertFalse(decide("edit", paths=[str(project / "src/a.go")]))
            with patch.object(roles, "may_consult", return_value=True), \
                    patch.object(members, "seats", return_value=self.pool[:1]), \
                    patch.object(roles, "ask", return_value='{"writes": false, "paths": [], "unbounded": false, "reason": "r"}'):
                self.job.roles = roles.Conversations()
                self.assertTrue(decide(command="npm test"))          # a reviewer's test run is judged, not refused

    def test_supervisor_forwards_real_correction_to_the_running_inbox(self):
        import threading, time
        from fm import inbox, roles, run, supervise
        folder = run.new_turn_dir(self.job.run_name)
        run.note_session(self.job.run_name, running=True, pid=os.getpid(), objective="Review the text", run_dir=str(folder))
        self.config["supervise"]["min_interval_seconds"] = 0
        verdict = {"decision":False, "votes":[{"member":"example", "score":-1, "reason":"Return to the text."}]}
        stop = threading.Event()
        with roles.lifetime(self.job), patch.object(panel, "review", return_value=verdict) as ask:
            thread = threading.Thread(target=supervise.follow, args=(self.config, {}, self.job, stop))
            thread.start()
            try:
                readable.record(folder, "Agent", "I will change the subject")
                end = time.monotonic() + 4
                while not inbox.waiting(self.job.run_name) and time.monotonic() < end:
                    time.sleep(0.05)
                note, = inbox.take(self.job.run_name)
                self.assertEqual(note["source"], "Supervisor")
                self.assertTrue(note["now"])
                self.assertIn("Return to the text", note["text"])
                self.assertEqual(ask.call_count, 1)
            finally:
                stop.set()
                thread.join(4)
            self.assertFalse(thread.is_alive())


class LiveConversation(unittest.TestCase):
    def test_public_speech_is_visible_before_completion_on_each_protocol(self):
        import time
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for platform in ("claude", "codex", "agy"):
                with self.subTest(platform=platform):
                    directory = root / platform
                    directory.mkdir()
                    foreman_fixture.program(directory, platform, STREAM_PROVIDER)
                    home = directory / "home"
                    (home / "cache").mkdir(parents=True)
                    (home / "cache/status.json").write_text(json.dumps({f"login|{platform}/main":
                        {"value":True, "checked":store.stamp(store.now()),"expires":"2099-01-01T00:00:00+00:00"}}))
                    env = foreman_fixture.environment(directory, FOREMAN_HOME=str(home), FOREMAN_HOST="test",
                                                      PYTHONDONTWRITEBYTECODE="1", RELEASE=str(directory / "release"))
                    cli = [sys.executable, "-B", str(SCRIPTS / "foreman.py")]
                    proc = subprocess.Popen(cli + ["run", "--name","worker","-a", platform, "-m","example",
                        "--exact-model","--mode","read","--approve","rules,deny","--no-supervise","--quiet","Inspect the outline"],
                        cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
                    try:
                        deadline = time.monotonic() + 10
                        while not (directory / "sent").exists() and proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.05)
                        cursor = 0
                        observed = []
                        while proc.poll() is None and time.monotonic() < deadline:
                            result = subprocess.run(cli + ["watch","worker","--json","--after",str(cursor)],
                                cwd=directory, env=env, capture_output=True, text=True, encoding="utf-8", timeout=3)
                            if result.returncode == 0:
                                rows = [json.loads(line) for line in result.stdout.splitlines()]
                                observed.extend(rows)
                                if rows:
                                    cursor = rows[-1]["cursor"]
                            if any(e["kind"] == "speech" and e["text"] == "Comparing outlines" for e in observed):
                                break
                            time.sleep(0.06)
                        self.assertTrue(any(e["kind"] == "speech" for e in observed), (platform, observed))
                        self.assertIsNone(proc.poll())
                        self.assertNotIn("PRIVATE-REASONING", str(observed))
                    finally:
                        (directory / "release").touch()
                        out, err = proc.communicate(timeout=12)
                    self.assertEqual(proc.returncode, 0, err + out)
                    remaining = subprocess.run(cli + ["watch","worker","--json","--after",str(cursor)],
                                               cwd=directory, env=env, capture_output=True, text=True, encoding="utf-8", check=True)
                    self.assertIn('"kind": "Answer"', remaining.stdout)


STREAM_PROVIDER = r'''
import json, os, sys, time
from pathlib import Path
case = os.environ.get("FOREMAN_TEST_CASE")
resumed = False
def emit(obj):
    print(json.dumps(obj),flush=True)
def public_and_wait():
    Path("sent").touch()
    end = time.monotonic() + 12
    while not Path(os.environ["RELEASE"]).exists() and time.monotonic() < end:
        time.sleep(0.04)
platform = Path(sys.argv[0]).stem
def event(method, params):
    emit({"jsonrpc":"2.0","method":method,"params":params})
def usage(turn, total, last):
    def counts(values):
        inputs, cached, output, reasoning = values
        return {"inputTokens":inputs, "cachedInputTokens":cached, "outputTokens":output,
                "reasoningOutputTokens":reasoning, "totalTokens":inputs+output}
    event("thread/tokenUsage/updated", {"threadId":"local","turnId":turn,
          "tokenUsage":{"total":counts(total), "last":counts(last)}})
for line in sys.stdin:
    row = json.loads(line)
    if platform == "claude":
        if row.get("type") != "user":
            continue
        emit({"type":"stream_event","event":{"delta":{"type":"thinking_delta","thinking":"PRIVATE-REASONING"}}})
        emit({"type":"stream_event","event":{"delta":{"type":"text_delta","text":"Comparing outlines"}}})
        public_and_wait()
        emit({"type":"assistant","message":{"content":[{"type":"text","text":"Comparing outlines"}]}})
        if case == "truncated":
            break
        emit({"type":"result","subtype":"success","session_id":"local","result":"Outline ready"})
        continue
    if "id" not in row:
        continue
    method = row.get("method")
    value = {}
    if method == "session/set_model" and case == "model_rejected":
        emit({"jsonrpc":"2.0","id":row["id"],"error":{"code":-32602,"message":"model unavailable"}})
        continue
    if method == "thread/resume":
        resumed = True
        value = {"thread":{"id":"local"}}
    if method == "session/new": value = {"sessionId":"local"}
    if method == "thread/start": value = {"thread":{"id":"local"}}
    turn = "follow-up" if resumed else "turn"
    if method == "turn/start": value = {"turn":{"id":turn}}
    if method == "session/prompt":
        event("session/update",{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"Comparing outlines"}}})
        public_and_wait()
        value = {} if case == "missing_stop" else {"stopReason":"end_turn"}
    emit({"jsonrpc":"2.0","id":row["id"],"result":value})
    if method == "turn/start":
        event("item/agentMessage/delta", {"itemId":"one","delta":"Comparing outlines"})
        public_and_wait()
        item = {"id":"one","type":"agentMessage","text":"Comparing outlines"}
        if case == "other_turn":
            event("item/completed", {"threadId":"local","turnId":"previous",
                  "item":{"id":"old","type":"agentMessage","phase":"final_answer","text":"Unrelated answer"}})
            event("turn/completed", {"threadId":"local","turn":{"id":"previous","status":"completed"}})
            item["phase"] = "commentary"
        elif case in ("commentary", "partial_answer"):
            item["phase"] = case
        event("item/completed",{"item":item})
        if case == "usage":
            if resumed:
                usage("turn", (100,80,10,4), (40,30,6,2))  # replay of a previous turn
                usage(turn, (140,80,15,7), (40,0,5,3))
            else:
                usage(turn, (60,50,4,2), (60,50,4,2))
                usage(turn, (100,80,10,4), (40,30,6,2))
                usage(turn, (100,80,10,4), (40,30,6,2))   # repeated snapshot
        event("turn/completed",{"turn":{"status":"completed"}})
'''


class BackendOutcomes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "foreman"
        (self.home / "cache").mkdir(parents=True)
        (self.root / "release").touch()
        self.env = foreman_fixture.environment(self.root, FOREMAN_HOME=str(self.home), FOREMAN_HOST="test",
                                               PYTHONDONTWRITEBYTECODE="1", RELEASE=str(self.root / "release"))

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / "foreman.py"), *args], cwd=self.root,
                              env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=20)

    def run_case(self, platform, case):
        self.env["FOREMAN_TEST_CASE"] = case
        foreman_fixture.program(self.root, platform, STREAM_PROVIDER)
        (self.home / "cache/status.json").write_text(json.dumps({f"login|{platform}/main":
            {"value":True,"checked":store.stamp(store.now()),"expires":"2099-01-01T00:00:00+00:00"}}))
        return self.cli("run", "--name", case, "-a", platform, "-m", "example", "--exact-model",
                        "--mode", "read", "--approve", "rules,deny", "--no-supervise", "--quiet", "Inspect the outline")

    def test_progress_model_rejection_and_missing_completion_never_succeed(self):
        for platform, case, code in (("claude","truncated",1), ("codex","commentary",1),
                                     ("codex","partial_answer",1), ("codex","other_turn",1), ("agy","model_rejected",3),
                                     ("agy","missing_stop",1)):
            with self.subTest(platform=platform, case=case):
                result = self.run_case(platform, case)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertNotIn("Comparing outlines", result.stdout)
                if case == "model_rejected":
                    self.assertIn("model unavailable", result.stdout)
                    self.assertFalse((self.root / "sent").exists())
                else:
                    replay = self.cli("show", case, "--dialogue")
                    self.assertIn("Comparing outlines", replay.stdout)
                    self.assertNotIn("· Answer]", replay.stdout)
                    self.assertNotIn("Unrelated answer", replay.stdout)
                (self.root / "sent").unlink(missing_ok=True)

    def test_usage_counts_only_the_current_codex_turn(self):
        first = self.run_case("codex", "usage")
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        second = self.cli("send", "usage", "--quiet", "Follow up")
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        entries = [json.loads(line)["tokens"] for line in (self.home / "data/usage.jsonl").read_text().splitlines()]
        self.assertEqual(entries, [{"input":100,"cached_input":80,"output":10},
                                   {"input":40,"cached_input":0,"output":5}])
        (row,) = json.loads(self.cli("usage", "--json", "--by", "conversation").stdout)
        self.assertEqual((row["in"], row["cached"], row["out"]), (140,80,15))
        self.assertIn("57.1%", self.cli("usage", "--by", "conversation").stdout)


class PublicCommands(unittest.TestCase):
    def test_native_worker_claims_once_and_local_fallback_keeps_ownership(self):
        import time
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "state"
            (home / "config").mkdir(parents=True)
            group = {"members":[{"platform":"claude","model":"sonnet"}]}
            config = {"reviews":{"work":group}, "display":{"native_claim_seconds":2},
                      "supervise":{"enabled":False}}
            (home / "config/config.json").write_text(json.dumps(config))
            foreman_fixture.program(root, "claude", PROVIDER)
            events = root / "requests"
            env = foreman_fixture.environment(root, FOREMAN_HOME=str(home), FOREMAN_HOST="test",
                                              PYTHONDONTWRITEBYTECODE="1", FOREMAN_TEST_EVENTS=str(events))
            cli = [sys.executable,"-B",str(SCRIPTS / "foreman.py")]
            def launch(*args):
                return subprocess.Popen(cli + list(args), env=env, cwd=root, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            owner = launch("review","--native","Check the report")
            tickets = home / "data/dispatch"
            deadline = time.monotonic() + 10
            while not list(tickets.glob("*.json")) and owner.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            ticket, = list(tickets.glob("*.json"))
            worker = launch("work",ticket.stem)
            out, err = worker.communicate(timeout=15)
            self.assertEqual(worker.returncode, 0, err + out)
            out, err = owner.communicate(timeout=15)
            self.assertEqual(owner.returncode, 0, err + out)
            self.assertIs(json.loads(out)["decision"], True)
            late = launch("work",ticket.stem)
            late.communicate(timeout=5)
            self.assertNotEqual(late.returncode, 0)
            self.assertEqual(len(events.read_text().splitlines()), 1)
            fallback = launch("review","--native","Check a second report")
            out, err = fallback.communicate(timeout=15)
            self.assertEqual(fallback.returncode, 0, err + out)
            self.assertEqual(len(events.read_text().splitlines()), 2)
            env["FOREMAN_TEST_FAIL_REVIEW"] = "1"
            owner = launch("review", "--native", "Review the third report")
            deadline = time.monotonic() + 10
            while not list(tickets.glob("*.json")) and owner.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            ticket, = list(tickets.glob("*.json"))
            worker = launch("work", ticket.stem)
            worker.communicate(timeout=15)
            out, err = owner.communicate(timeout=15)
            self.assertNotEqual(worker.returncode, 0)
            self.assertNotEqual(owner.returncode, 0, err + out)
            self.assertIsNone(json.loads(out)["decision"])
            self.assertEqual(len(events.read_text().splitlines()), 3)

    def test_staged_dispatch_through_cli_with_local_provider(self):
        # A local protocol fixture handles plain and stream-json Claude turns. No real accounts,
        # credentials, paid traffic or external agent processes enter the test.
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            project = base / "project"
            project.mkdir()
            (project / "AGENTS.md").write_text("Contract: preserve the public API.")
            home = base / "foreman"
            (home / "config").mkdir(parents=True)
            (base / "bin").mkdir()
            foreman_fixture.program(base / "bin", "claude", PROVIDER)
            group = {"members": [{"platform": "claude", "model": "sonnet"}]}
            config = {"panels":{"plan": group}, "reviews":{"work": {"members":group["members"]}},
                      "tiers":{"medium":[{"platform":"claude","model":"sonnet"}]}, "supervise":{"enabled":False}}
            (home / "config/config.json").write_text(json.dumps(config))
            env = foreman_fixture.environment(base / "bin", FOREMAN_HOME=str(home), FOREMAN_HOST="test",
                                              PYTHONDONTWRITEBYTECODE="1", FOREMAN_TEST_EVENTS=str(base / "events"),
                                              FOREMAN_TEST_WRAP_JSON="1")
            def run(*args):
                return subprocess.run([sys.executable,"-B",str(SCRIPTS / "foreman.py"),*args], cwd=project, env=env,
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=45)
            result = run("do", "--mode", "read", "--requirement", "audience=Maintainers",
                         "Inspect the API and report the result")
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            answer = json.loads(result.stdout)
            self.assertEqual(answer["results"][-1]["result"], "API inspected")
            events = [json.loads(line) for line in (base / "events").read_text().splitlines()]
            self.assertTrue(all("Inspect the API" in prompt and "preserve the public API" in prompt for prompt in events))
            self.assertTrue(all("audience: Maintainers" in prompt for prompt in events))
            self.assertIn("Stage 1", result.stderr)
            root_name = next(line.split()[2] for line in result.stderr.splitlines() if line.startswith("foreman watch "))
            dialogue = [json.loads(line) for line in run("watch", root_name, "--json", "--after", "0").stdout.splitlines()]
            self.assertTrue(any(e["parent"] == root_name and e["kind"] == "Answer" for e in dialogue))
            self.assertTrue(any(e["kind"] == "Selected approach and executor" for e in dialogue))
            self.assertEqual({e["root"] for e in dialogue}, {root_name})
            self.assertEqual(len(run("audit", "--kind", "work").stdout.splitlines()), 1)
            stage, = [json.loads(line) for line in run("audit", "--kind", "stage").stdout.splitlines()]
            self.assertEqual((stage["outcome"], stage["basis"], stage["evidence"]["mode"]), ("direct","existing contract","read"))
            discussions = [json.loads(line) for line in run("audit", "--kind", "discussion").stdout.splitlines()]
            self.assertTrue(all(row["outcome"] == "agreed" and row["votes"] for row in discussions))
            self.assertEqual(len(discussions), 1)
            # Independent standalone execution has no planning or review, even on the same setup.
            before = len(events)
            direct = run("run", "--name", "reader", "--quiet", "--mode", "read",
                         "--requirement", "format=CSV", "--requirement", "audience=Maintainers", "Read one file")
            self.assertEqual(direct.returncode, 0, direct.stderr)
            self.assertEqual(len((base / "events").read_text().splitlines()) - before, 1)
            def prompts():
                return [json.loads(line) for line in (base / "events").read_text().splitlines()]
            self.assertIn("format: CSV", prompts()[-1])
            amended = run("send", "reader", "--quiet", "--requirement", "format=PDF")
            self.assertEqual(amended.returncode, 0, amended.stderr)
            self.assertIn("format: PDF", prompts()[-1])
            self.assertNotIn("format: CSV", prompts()[-1])
            self.assertNotIn("audience: Maintainers", prompts()[-1])
            self.assertNotIn("Contract: preserve", prompts()[-1])
            count = len(prompts())
            unchanged = run("send", "reader", "--requirement", "format=PDF")
            self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
            self.assertEqual(len(prompts()), count)
            withdrawn = run("send", "reader", "--quiet", "--requirement", "format=")
            self.assertEqual(withdrawn.returncode, 0, withdrawn.stderr)
            self.assertIn("format: withdrawn", prompts()[-1])
            env["FOREMAN_TEST_FAIL_STAGE"] = "1"
            before = len(prompts())
            failed = run("do", "--mode", "read", "Inspect the API and report the result")
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("stage 1 stopped", failed.stderr)
            self.assertFalse(any("Return one JSON object" in p for p in prompts()[before:]))


PROVIDER = r'''
import json, os, sys
if sys.argv[1:3] == ["auth", "status"]:
    print('{"loggedIn":true}')
    sys.exit()
if "--input-format" in sys.argv:
    for line in sys.stdin:
        event = json.loads(line)
        if event.get("type") == "user":
            prompt = event["message"]["content"][0]["text"]
            break
else:
    prompt = sys.stdin.read()
with open(os.environ["FOREMAN_TEST_EVENTS"], "a") as f:
    f.write(json.dumps(prompt) + "\n")
if os.environ.get("FOREMAN_TEST_FAIL_REVIEW"):
    print(json.dumps({"type":"assistant","message":{"content":[{"type":"text","text":"Review in progress"}]}}),flush=True)
    sys.exit()
if os.environ.get("FOREMAN_TEST_FAIL_STAGE") and "## Foreman role:" not in prompt:
    print(json.dumps({"type":"assistant","message":{"content":[{"type":"text","text":"I am reviewing the API."}]}}),flush=True)
    sys.exit()
current = prompt.rsplit("Current proposal:", 1)
if len(current) == 2 and "Reply with JSON" in current[-1]:
    answer = '{"agree":true,"reason":"the interface is preserved"}'
elif "Return one JSON object" in prompt:
    answer = '{"score":1,"reason":"checked the public API"}'
elif "Assess only the current milestone" in prompt:
    answer = '{"basis":"existing contract","decision":null}'
elif "Decide how to deliver only this milestone" in prompt:
    answer = '{"task":"Inspect method signatures","basis":"existing contract","executor":"default","mode":"read"}'
elif "Agree on a framework appropriate to this task" in prompt:
    answer = '{"basis":"preserve the public API","milestones":["Audit the interface"]}'
else:
    answer = "API inspected"
if os.environ.get("FOREMAN_TEST_WRAP_JSON") and answer.startswith("{"):
    answer = "Checked the requirements. " + answer + " Additional note {a:xxxx,}"
print(json.dumps({"type":"result","subtype":"success","session_id":"test-session","result":answer}),flush=True)
'''
