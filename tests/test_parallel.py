"""Regression tests for bounded batches, conversation-local limits and independent milestones."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from foreman_fixture import SCRIPTS
from fm import parallel, roles, store, workflow


class ParallelWork(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for key, path in (("DATA_DIR","data"),("SESSIONS_FILE","data/sessions.json"),("CACHE_FILE","cache/status.json")):
            scoped = patch.object(store,key,self.home/path)
            scoped.start()
            self.addCleanup(scoped.stop)
        env = patch.dict(os.environ, {"FOREMAN_AGENT_SCOPE":"owner"})
        env.start()
        self.addCleanup(env.stop)
        self.config = store.read_json(store.DEFAULTS_FILE, {})

    def test_real_slots_default_eight_and_agent_can_run_sixteen(self):
        self.assertEqual(set(parallel.limits(self.config).values()), {8})
        parallel.set_limits(self.config, ["subagent=16"])
        barrier = threading.Barrier(16)
        def work(i):
            with parallel.slot(self.config, str(i), "subagent", 4):
                return barrier.wait(timeout=3)
        with ThreadPoolExecutor(max_workers=16) as pool:
            self.assertEqual(sorted(pool.map(work, range(16))), list(range(16)))
        self.assertEqual(parallel.limits(self.config)["approval"],8)
        with patch.dict(os.environ, {"FOREMAN_AGENT_SCOPE":"another"}):
            self.assertEqual(parallel.limits(self.config)["subagent"],8)
        self.assertEqual(store.read_json(store.DEFAULTS_FILE,{})["concurrency"]["subagent"],8)

    def test_named_override_inherits_across_child_processes(self):
        store.update_json(store.SESSIONS_FILE,lambda r:r.update(parent={"root":"parent","host_scope":parallel.host()},
                                                               child={"root":"parent","parent":"parent"}))
        parallel.set_limits(self.config,["approval=16"],"parent")
        self.assertEqual(parallel.limits(self.config,"child")["approval"],16)
        self.assertEqual(parallel.limits(self.config,"other")["approval"],8)

    def test_independent_work_finishes_before_dependent_stage(self):
        barrier = threading.Barrier(2)
        completed = []
        events = []
        job = argparse.Namespace(cd=str(self.home),run_name="project",fixed_context={})
        plan = {"basis":"two independent reads then summarize","milestones":[{"parallel":[
                {"outcome":"first","writes":[],"settled_by":"owner"},{"outcome":"second","writes":[],"settled_by":"owner"}]},
                {"outcome":"join","settled_by":"owner"}]}
        def run_stage(config,providers,child,item,history,mode,tier,number,final,writes,announce):
            self.assertTrue(any("Understanding" in event for event in events))
            if item["outcome"]=="join":
                self.assertCountEqual(completed,["first","second"])
                self.assertIn("result second",history)
            else:
                self.assertEqual(mode,"read")
                barrier.wait(timeout=3)
            completed.append(item["outcome"])
            history.append("result "+item["outcome"])
            return {"result":item["outcome"]}
        with patch.object(workflow,"plan",return_value={"status":"agreed","draft":json.dumps(plan)}),patch.object(workflow,"run_stage",side_effect=run_stage):
            answer=workflow.execute(self.config,{},job,"work","medium","write",lambda event,_:events.append(event))
        self.assertEqual([r["result"] for r in answer["results"]],["first","second","join"])

    def test_explicit_cached_listing_only_reads_stale_snapshot(self):
        import foreman
        from fm.providers import all_providers
        providers=all_providers(self.config)
        p=providers["agy"]
        snap={"login|agy/main":{"value":True,"checked":"2020-01-01T00:00:00+00:00","expires":"2020-01-02T00:00:00+00:00"}}
        with patch.object(p,"installed",return_value=True), patch.object(p,"quota",side_effect=AssertionError), \
             patch.object(p,"plan",side_effect=AssertionError), patch.object(p,"saved_login",side_effect=AssertionError), \
             patch.object(foreman.status,"snapshot",return_value=snap) as load:
            _,_,_,rows=foreman.account_rows(self.config,providers,{("agy","main")}, cached=True)
        self.assertTrue(rows[0]["signed_in"])
        self.assertIn("login",rows[0]["stale"])
        self.assertEqual(load.call_count,1)
