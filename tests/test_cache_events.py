"""Freshness, early invalidation and shared metadata checks using controlled clocks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from foreman_fixture import SCRIPTS
from fm import catalog, routing, status, store
from fm.providers import all_providers


class CacheEvents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for field, name in (("DATA_DIR","data"),("CACHE_FILE","cache/status.json"),("STATE_FILE","data/state.json")):
            mock = patch.object(store, field, Path(tmp.name)/name)
            mock.start()
            self.addCleanup(mock.stop)
        self.cfg = store.read_json(store.DEFAULTS_FILE, {})
        self.base = store.now().replace(microsecond=0)
        self.clock = patch.object(store, "now", return_value=self.base)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.cfg["cache_ttl_minutes"] = 180

    def test_hour_is_upper_bound_on_old_and_new_entries_and_reset_plus_grace(self):
        key = "quota|agy/a"
        status.put(key, [1], self.cfg)
        self.assertEqual(status.expiry(self.cfg), self.base + timedelta(hours=1))
        self.assertEqual(status.expiry(self.cfg,[self.base-timedelta(seconds=20)]), self.base+timedelta(seconds=40))
        store.update_json(store.CACHE_FILE,lambda c:c[key].update(expires=store.stamp(self.base+timedelta(hours=3))))
        self.now.return_value += timedelta(hours=1)
        self.assertIsNone(status.get(key))
        self.assertEqual(status.get(key,True),([1],False))

    def test_usage_and_time_are_both_required_and_new_measurement_restarts_counts(self):
        self.cfg["quota_recheck"].update(min_minutes=10,tokens=20000000,turns=3)
        for a in ("a","b"):
            status.put("quota|agy/"+a,[1],self.cfg)
        self.assertFalse(status.quota_activity(self.cfg,"agy/a",21000000))
        self.now.return_value += timedelta(minutes=10)
        self.assertTrue(status.quota_activity(self.cfg,"agy/a",1))
        self.assertEqual(status.get("quota|agy/b"),[1])
        status.put("quota|agy/a",[2],self.cfg)
        self.now.return_value += timedelta(minutes=10)
        self.assertFalse(status.quota_activity(self.cfg,"agy/a",1))
        self.assertFalse(status.quota_activity(self.cfg,"agy/a",1))
        self.assertTrue(status.quota_activity(self.cfg,"agy/a",1))

    def test_same_account_batches_once_and_repeated_failure_is_throttled(self):
        called = []
        barrier = threading.Barrier(4)
        def fetch():
            called.append(1)
            time.sleep(.04)
            return "plan"
        def check(_):
            barrier.wait(timeout=3)
            return status.measured("plan|agy/a",self.cfg,fetch)
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(check,range(4))),["plan"]*4)
        self.assertEqual(len(called),1)
        called.clear()
        for _ in range(2):
            self.assertIsNone(status.measured("plan|agy/b",self.cfg,lambda: called.append(1)))
        self.assertEqual(len(called),1)

    def test_selective_account_and_catalog_events(self):
        p = all_providers(self.cfg)["agy"]
        status.put("catalog|agy/a", ["old"],self.cfg)
        status.put("catalog|agy/ab", ["other"],self.cfg)
        status.put("quota|agy/a", [80], self.cfg)
        with patch.object(p,"catalog",return_value=["gemini-4-neon-high"]) as read:
            for _ in range(2):
                catalog.catalog(self.cfg,p,"a",signal="model-unavailable:old")
        self.assertEqual(read.call_count,1)
        self.assertEqual(status.get("quota|agy/a"),[80])
        status.account_change("agy/a",forget=True)
        self.assertIsNone(status.get("quota|agy/a"))
        self.assertEqual(status.get("catalog|agy/ab"),["other"])

    def test_native_quota_snapshot_and_plan_change_touch_only_related_data(self):
        import foreman
        from fm import run
        from fm.backends import Result
        p = all_providers(self.cfg)["codex"]
        cand = routing.Candidate(p, "main", "sol", "high", (1, 1))
        future = self.base + timedelta(days=2)
        counts = {"input":100,"cached_input":60,"output":5}
        res = Result()
        res.tokens = counts
        res.quota_windows = [{"label":"weekly","scope":"all","left":70,"reset":future}]
        out = run.Outcome("ok", cand, "gpt-6.2-sol", "high", res)
        with patch.object(run, "USAGE_FILE", store.DATA_DIR / "usage.jsonl"), patch.object(p, "quota", side_effect=AssertionError):
            run.record_usage(self.cfg,out,"fixture")
            self.assertEqual(status.get("quota|codex/main")[0]["left"],70)
        status.put("plan|codex/main","old plan",self.cfg)
        status.put("catalog|codex/main",["old model"],self.cfg)
        status.put("catalog|agy/main",["unrelated"],self.cfg)
        with patch.object(p,"plan",return_value="new plan"):
            self.assertEqual(foreman.account_plan(self.cfg,p,"main",{},force=True),("new plan",False))
        self.assertIsNone(status.get("quota|codex/main"))
        self.assertIsNone(status.get("catalog|codex/main"))
        self.assertEqual(status.get("catalog|agy/main"),["unrelated"])

    def test_agy_reset_timestamps_and_unused_buckets_are_both_visible(self):
        p = all_providers(self.cfg)["agy"]
        reset = store.stamp(self.base + timedelta(days=1))
        payload = f"Gemini Models\tWeekly Limit Remaining\t82%\t{reset}\nClaude and GPT\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z"
        with patch("fm.providers.run_quiet", return_value=(0,payload,"")):
            rows = p.quota("main")
        self.assertEqual([(r["label"],r["left"]) for r in rows],[("Gemini weekly",82),("Claude+GPT 5h",100)])
        self.assertIsNotNone(rows[0]["reset"])
        self.assertIsNone(rows[1]["reset"])

    def test_ordinary_status_fills_missing_fields_and_reuses_them(self):
        import foreman
        providers=all_providers(self.cfg)
        p=providers["agy"]
        reset=self.base+timedelta(days=1)
        with patch.object(p,"installed",return_value=True), patch.object(p,"signed_in",return_value=True) as login, \
             patch.object(p,"plan",return_value="Example plan") as plan, \
             patch.object(p,"quota",return_value=[{"label":"weekly","scope":"all","left":90,"reset":reset}]) as quota:
            for _ in range(2):
                _,_,_,rows=foreman.account_rows(self.cfg,providers,{("agy","main")})
                self.assertEqual(rows[0]["plan"],"Example plan")
            self.assertEqual((login.call_count,plan.call_count,quota.call_count),(1,1,1))
            self.now.return_value += timedelta(hours=1)
            foreman.account_rows(self.cfg,providers,{("agy","main")},plans=True)
            self.assertEqual((login.call_count,plan.call_count,quota.call_count),(1,2,1))

    def test_earliest_live_reset_and_maintained_family_scope(self):
        p=all_providers(self.cfg)["agy"]
        cand=routing.Candidate(p,"a","neon","high",(1,1))
        reset=self.base+timedelta(minutes=5)
        rows=[{"label":"5h","scope":"pool:gemini","left":0,"reset":reset}]
        with patch.object(p,"quota",return_value=rows) as read:
            routing.check_quota(self.cfg,cand,signal="quota:neon")
            routing.check_quota(self.cfg,cand,signal="quota:neon")
            self.assertEqual(read.call_count,1)
            entry=status.snapshot()["quota|agy/a"]
            self.assertEqual(store.parse_time(entry["expires"]),reset+status.RESET_GRACE)
            self.now.return_value = reset+status.RESET_GRACE
            rows[0].update(left=90,reset=reset+timedelta(hours=5))
            routing.check_quota(self.cfg,cand)
            self.assertEqual(read.call_count,2)
            self.assertFalse(status.cooldowns("agy/a"))
