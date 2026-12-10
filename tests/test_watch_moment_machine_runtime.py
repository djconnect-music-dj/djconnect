"""Keep real aiohttp Watch machine tests independent of suite-wide HTTP shims."""
from pathlib import Path
import subprocess
import sys
import unittest


class WatchMachineRuntimeIsolationTests(unittest.TestCase):
    def test_https_transport_and_closed_assembly_in_clean_interpreter(self):
        run = subprocess.run(
            [
                sys.executable, "-B", "-m", "unittest", "-q",
                "tests.watch_moment_machine_assembly_cases",
                "tests.watch_moment_machine_https_cases",
            ],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=45, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Ran 23 tests", run.stderr)
