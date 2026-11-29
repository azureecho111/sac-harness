from pathlib import Path
import shlex
import sys
import tempfile
import time
import unittest

from sac_harness.environment import LocalEnvironment


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.env = LocalEnvironment(self.path, allow_host_execution=True, max_output_bytes=100)

    def test_explicit_host_opt_in(self):
        with self.assertRaises(ValueError):
            LocalEnvironment(self.path)

    def test_files_persist_but_shell_state_does_not(self):
        self.env.execute("mkdir child; cd child; export SAC_TEST_VALUE=secret; printf saved > result", timeout_s=2)
        result = self.env.execute('cat child/result; printf "|%s|%s" "$PWD" "${SAC_TEST_VALUE-unset}"', timeout_s=2)
        self.assertEqual(result["output"], f"saved|{self.path.resolve()}|unset")

    def test_output_limit_and_nonzero_exit(self):
        command = f"{shlex.quote(sys.executable)} -c 'print(\"x\" * 1000000); raise SystemExit(7)'"
        result = self.env.execute(command, timeout_s=2)
        self.assertEqual(result["returncode"], 7)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["output"]), 100)

    def test_timeout_kills_child_before_it_writes(self):
        result = self.env.execute("(sleep 0.3; touch leaked) & wait", timeout_s=0.05)
        self.assertTrue(result["timed_out"])
        time.sleep(0.4)
        self.assertFalse((self.path / "leaked").exists())

    def test_workspaces_do_not_share_files(self):
        other = LocalEnvironment(self.path / "other", allow_host_execution=True)
        self.env.execute("printf one > value", timeout_s=2)
        self.assertNotEqual(other.execute("cat value", timeout_s=2)["returncode"], 0)
