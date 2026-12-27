"""Account-specific measured estimates, real quota window shapes and the public status entry."""
import argparse
import json
import os
from datetime import timedelta
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import foreman_fixture
from foreman_fixture import SCRIPTS
from fm import forecast, routing, status, store
from fm.providers import all_providers


class Estimates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for name, path in (("DATA_DIR", "data"), ("CACHE_FILE", "cache/status.json")):
            fixture = patch.object(store, name, self.home / path)
            fixture.start()
            self.addCleanup(fixture.stop)
        self.config = store.read_json(store.DEFAULTS_FILE, {})
        self.providers = all_providers(self.config)
        self.now = store.now().replace(microsecond=0)

    def test_window_samples_and_account_ledger_through_status(self):
        provider = self.providers["agy"]
        cand = routing.Candidate(provider, "main", "neon", "medium", (1, 1))
        start = self.now - timedelta(hours=3)
        reset = self.now + timedelta(hours=2)
        usage = []
        for hour, left in enumerate((100,90,80)):
            at = start + timedelta(hours=hour)
            window = {"label":"Gemini 5h","scope":"pool:gemini","left":left,"reset":reset}
            with patch.object(store, "now", return_value=at), patch.object(provider, "quota", return_value=[window]):
                routing.check_quota(self.config, cand)
            if hour:
                for acct, model, count in (("main","gemini-4-neon",1000 if hour == 1 else 1200),
                                           ("other","gemini-4-neon",500000), ("main","claude-sonnet",300000)):
                    usage.append({"at":store.stamp(at - timedelta(minutes=10)), "provider":"agy", "account":acct,
                                  "model":model,"kind":"ok","tokens":{"input":count-100,"cached_input":500,"output":100}})
        (store.DATA_DIR / "usage.jsonl").write_text("".join(json.dumps(r)+"\n" for r in usage))
        configdir = self.home / "config"
        configdir.mkdir()
        (configdir / "config.json").write_text(json.dumps({"accounts":{"agy":{"main":{"email":"fixture@example.org"}}}}))
        foreman_fixture.program(self.home, "agy", "raise SystemExit(1)\n")
        status.put("login|agy/main", True, self.config)
        status.put("plan|agy/main", "Example subscription", self.config)
        status.put("quota|agy/main", [dict(window, reset=store.stamp(reset))], self.config)
        env = dict(os.environ, PATH=str(self.home)+os.pathsep+os.defpath, FOREMAN_HOME=str(self.home), FOREMAN_HOST="test")
        r = subprocess.run([sys.executable,"-B",str(SCRIPTS/"foreman.py"),"status","agy/main","--json"],cwd=self.home,
                           env=env, capture_output=True,text=True, encoding="utf-8",check=True)
        account, = json.loads(r.stdout)["accounts"]
        q, = account["quota"]
        self.assertEqual(q["token_estimate"]["total_tokens"], [9090,13334])
        self.assertEqual(q["token_estimate"]["remaining_tokens"], [7272,10667])
        self.assertEqual(q["token_estimate"]["samples"], 2)
        # New reset, replenishment or new subscription must not inherit the older conversion.
        forecast.observe(self.config, cand, [dict(window, reset=reset+timedelta(hours=5), left=99)])
        series = store.read_json(store.DATA_DIR/"quota-windows.json", {})[cand.key]["pool:gemini|Gemini 5h"]
        self.assertEqual(len(series["points"]), 1)
        self.assertIsNone(forecast.subscription(self.config, provider, q, series, []))

    def test_insufficient_or_unmetered_intervals_are_unknown(self):
        times = [self.now - timedelta(hours=i) for i in (2,1,0)]
        reset = store.stamp(self.now + timedelta(hours=3))
        w = {"reset":reset, "left":80, "scope":"all"}
        series = {"reset":reset,"left":80,"points":[[store.stamp(t),p] for t,p in zip(times,(100,90,80))]}
        rows = [(times[1],{"model":"example","tokens":{"input":1000,"output":0}}),
                (times[2],{"model":"example","tokens":None})]
        self.assertIsNone(forecast.subscription(self.config,self.providers["codex"],w,series,rows))
        self.assertIsNone(forecast.subscription(self.config,self.providers["codex"],w,series,[]))

    def test_api_balance_uses_actual_mix_and_configured_model_price(self):
        self.config.update(prices={"example":[10,1,20]}, budget_reserve_usd=5)
        rows = [(self.now, {"model":"example","billed":True,"tokens":{"input":1000,"cached_input":0,"output":0}}),
                (self.now, {"model":"example","billed":True,"tokens":{"input":1000,"cached_input":1000,"output":0}})]
        self.assertEqual(forecast.api_balance(self.config,10,rows)["example"],
                         {"remaining_tokens":[1000000,10000000],"above_reserve_tokens":[500000,5000000],"samples":2})
        self.assertEqual(forecast.api_balance(self.config,10,rows[:1]), {})
        self.config["prices"] = {}
        self.assertEqual(forecast.api_balance(self.config,10,rows), {})
        import foreman
        provider = self.providers["openai-api"]
        self.assertEqual(foreman.account_plan(self.config,provider,"main",{"plan":"Monthly credits"}), ("Monthly credits",True))
        self.assertEqual(provider.quota("main"), None)

    def test_claude_control_and_codex_limits_preserve_reported_windows(self):
        reset = self.now + timedelta(hours=2)
        limit = {"utilization":25,"resets_at":store.stamp(reset)}
        usage = {"rate_limits":{"five_hour": limit,"seven_day":None,"seven_day_opus":dict(limit,utilization=70),
                                "model_scoped":[dict(limit,display_name="Fable") ]}}
        reply = {"type":"control_response","response":{"subtype":"success","request_id":"quota","response":usage}}
        with patch("fm.providers.subprocess.run", return_value=argparse.Namespace(stdout=json.dumps(reply))) as cmd:
            rows = self.providers["claude"].quota("main")
        request = json.loads(cmd.call_args.kwargs["input"])
        self.assertEqual(request["request"], {"subtype":"get_usage","skip_behaviors":True})
        self.assertEqual([(r["scope"],r["left"]) for r in rows],[("all",75),("family:opus",30),("family:fable",75)])
        live = {"rateLimits":{"primary":{"windowDurationMins":10080,"usedPercent":35,"resetsAt":reset.timestamp()}}}
        with patch("fm.providers._codex_metadata", return_value=live):
            rows = self.providers["codex"].quota("main")
        self.assertEqual([(r["label"],r["left"]) for r in rows],[("weekly",65)])
