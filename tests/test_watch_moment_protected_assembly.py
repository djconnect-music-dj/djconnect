"""Run real aiohttp router evidence outside modules that install HTTP shims."""
from pathlib import Path
import subprocess
import sys
import unittest


class WatchMomentRealRouterIsolationTests(unittest.TestCase):
    def test_real_router_contract_in_clean_interpreter(self):
        root = Path(__file__).resolve().parents[1]
        run = subprocess.run(
            [sys.executable, "-m", "unittest", "-q",
             "tests.watch_moment_protected_assembly_cases"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Ran 11 tests", run.stderr)
