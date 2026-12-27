"""Foreman's own macOS sandbox for Codex runs."""
import argparse
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import foreman_fixture  # noqa: F401  (isolates the data root)
from fm import backends, seatbelt, store


def make_job(cd, mode="read", **more):
    return argparse.Namespace(**dict(dict(cd=str(cd), mode=mode, writes=None, add_dir=None, approve=None, child_env=None,
                                          effort="low", schema=None, resume=None, image=None), **more))


@unittest.skipUnless(sys.platform == "darwin" and os.path.exists(seatbelt.SANDBOX_EXEC), "needs macOS sandbox-exec")
class Seatbelt(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(store.load_config())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.cd, self.run_dir, self.home = root / "project", root / "run", root / "codex"
        for d in (self.cd / "src", self.cd / ".git", self.cd / ".cache", self.run_dir, self.home):
            d.mkdir(parents=True)
        self.env = dict(os.environ, CODEX_HOME=str(self.home))

    def writes(self, job, path):
        """Whether the kernel lets a command of this run create the file."""
        job.child_env = self.env
        seatbelt.prepare(self.config, job, self.run_dir)
        self.assertIsNotNone(job.seatbelt)
        done = subprocess.run(seatbelt.wrap(job, ["/bin/sh", "-c", 'mkdir -p "$(dirname "$1")" && : > "$1"', "sh", str(path)]),
                              stderr=subprocess.PIPE, text=True)
        self.assertNotIn("sandbox-exec:", done.stderr)
        return done.returncode == 0

    def test_read_only_writes_caches_but_no_project_file(self):
        job = make_job(self.cd)
        self.assertFalse(self.writes(job, self.cd / "src" / "a"))
        self.assertFalse(self.writes(job, self.cd / ".git" / "a"))
        self.assertFalse(self.writes(job, self.cd / ".cache" / ".git" / "a"))
        self.assertTrue(self.writes(job, self.cd / ".cache" / "a"))
        self.assertTrue(self.writes(job, self.cd / "src" / ".cache" / "deep" / "a"))
        self.assertFalse(self.writes(job, self.home / "config.toml"))
        self.assertTrue(self.writes(job, self.home / "sessions" / "a"))

    def test_read_only_with_writes_opens_only_those(self):
        job = make_job(self.cd, "write", read_only=True, writes=["out/**"])
        self.assertTrue(self.writes(job, self.cd / "out" / "a" / "b"))
        self.assertFalse(self.writes(job, self.cd / "src" / "a"))

    def test_write_mode_keeps_git_and_the_rest_of_the_home_folder_closed(self):
        job = make_job(self.cd, "write")
        self.assertTrue(self.writes(job, self.cd / "src" / "a"))
        self.assertFalse(self.writes(job, self.cd / ".git" / "a"))
        self.assertFalse(self.writes(job, Path.home() / ".foreman-seatbelt-test"))

    def test_another_application_cannot_be_asked_to_act(self):
        job = make_job(self.cd)
        seatbelt.prepare(self.config, job, self.run_dir)
        for cmd in (["/usr/bin/open", "-g", str(self.cd)], ["/bin/launchctl", "submit", "-l", "foreman.test", "--", "/usr/bin/true"]):
            done = subprocess.run(seatbelt.wrap(job, cmd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertNotEqual(done.returncode, 0, cmd)

    def test_codex_command_runs_under_it_with_its_own_sandbox_off(self):
        job = make_job(self.cd, "write")
        seatbelt.prepare(self.config, job, self.run_dir)
        cmd, prompt = backends.codex_cmd(job, "m", self.run_dir, "p")
        self.assertEqual(cmd[:4], [seatbelt.SANDBOX_EXEC, "-f", str(job.seatbelt), "codex"])
        self.assertIn("sandbox_mode=danger-full-access", cmd)
        if job.chrome:
            self.assertIn(str(job.chrome), prompt)
            self.assertIn("--no-sandbox", job.chrome.read_text())

    def test_where_codex_keeps_its_own_sandbox(self):
        off = copy.deepcopy(self.config)
        off["sandbox"]["chrome"] = False
        for config, job in ((off, make_job(self.cd)), (self.config, make_job(self.cd, "full")),
                            (self.config, make_job(self.cd, approve="rules,host"))):
            self.assertFalse(seatbelt.applies(config, job))
        self.assertTrue(seatbelt.applies(self.config, make_job(self.cd, role_input=True, approve="rules,deny")))


if __name__ == "__main__":
    unittest.main()
