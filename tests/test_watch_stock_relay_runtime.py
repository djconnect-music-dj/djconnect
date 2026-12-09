"""Isolate the real aiohttp Watch runtime from repository test HTTP shims."""
from pathlib import Path
import subprocess
import sys
import unittest


class StockWatchRuntimeIsolationTests(unittest.TestCase):
    def test_stock_signed_router_in_clean_interpreter(self):
        run = subprocess.run(
            [sys.executable, "-m", "unittest", "-q", "tests.watch_stock_relay_runtime_cases"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=45, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Ran 14 tests", run.stderr)
