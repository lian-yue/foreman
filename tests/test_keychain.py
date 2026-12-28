"""The macOS keychain of an account that has a HOME of its own."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import foreman_fixture  # noqa: F401  (isolates the data root)
from fm import providers


@unittest.skipUnless(sys.platform == "darwin", "needs the macOS keychain")
class AccountKeychain(unittest.TestCase):
    def test_locked_keychain_opens_without_asking(self):
        """After a restart the keychain is locked: preparing the HOME again opens it, and a program
        that searches the default keychain, as agy does, finds its login there."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home, real = Path(temp.name).resolve() / "account", Path(temp.name).resolve() / "real"
        (real / "Library" / "Preferences").mkdir(parents=True)
        user_list = subprocess.run(["security", "list-keychains"], capture_output=True, text=True).stdout

        def security(*args):
            return subprocess.run(["security", *args], env=providers.home_env(home), capture_output=True,
                                  text=True, timeout=10)

        with mock.patch.object(providers, "REAL_HOME", real):
            providers.isolated_home(home, {})
            keychain = str(home / providers.KEYCHAIN)
            self.addCleanup(lambda: security("delete-keychain", keychain))
            self.assertEqual(security("add-generic-password", "-s", "gemini", "-a", "antigravity", "-w", "login").returncode, 0)
            security("lock-keychain", keychain)
            providers.isolated_home(home, {})
        opened = security("unlock-keychain", "-p", "", keychain)
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual(security("find-generic-password", "-s", "gemini", "-a", "antigravity", "-w").stdout.strip(), "login")
        self.assertEqual(subprocess.run(["security", "list-keychains"], capture_output=True, text=True).stdout, user_list)


if __name__ == "__main__":
    unittest.main()
