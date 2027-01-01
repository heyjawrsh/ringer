#!/usr/bin/env python3
"""The HUD leak check stops only leaked HUDs, and never passes blind."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import hud_leak  # noqa: E402


def start_fake_hud() -> subprocess.Popen[bytes]:
    """A sleeper whose command line looks like `<checkout>/ringer.py hud`; it binds nothing."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", hud_leak.HUD_SCRIPT, "hud", "--no-open"]
    )


@unittest.skipUnless(hud_leak.SUPPORTED, "Windows has no ps; the HUD leak check does not run here")
class HudLeakCheckTests(unittest.TestCase):
    def start(self) -> subprocess.Popen[bytes]:
        process = start_fake_hud()
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_hud_started_after_snapshot_is_stopped_and_fails(self) -> None:
        earlier = self.start()
        before = hud_leak.checkout_hud_pids()
        self.assertIn(earlier.pid, before)
        leaked = self.start()
        self.assertIn(leaked.pid, hud_leak.checkout_hud_pids())

        with self.assertRaisesRegex(AssertionError, str(leaked.pid)):
            hud_leak.stop_leaked_huds(before)

        self.assertIsNotNone(leaked.wait(timeout=5))
        self.assertIsNone(earlier.poll(), "a HUD that predates the snapshot must keep running")

    def test_no_new_hud_passes(self) -> None:
        before = hud_leak.checkout_hud_pids()
        hud_leak.stop_leaked_huds(before)

    def test_other_checkout_hud_is_ignored(self) -> None:
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "/elsewhere/ringer.py", "hud"]
        )
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertNotIn(other.pid, hud_leak.checkout_hud_pids())

    def test_missing_ps_is_an_error(self) -> None:
        with mock.patch.object(hud_leak.subprocess, "run", side_effect=FileNotFoundError("ps")):
            with self.assertRaisesRegex(RuntimeError, "needs `ps`"):
                hud_leak.checkout_hud_pids()

    def test_failing_ps_is_an_error(self) -> None:
        failed = subprocess.CompletedProcess(["ps"], 1, stdout="", stderr="ps: bad option")
        with mock.patch.object(hud_leak.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "exit 1"):
                hud_leak.checkout_hud_pids()

    def test_empty_ps_listing_is_an_error(self) -> None:
        empty = subprocess.CompletedProcess(["ps"], 0, stdout="\n", stderr="")
        with mock.patch.object(hud_leak.subprocess, "run", return_value=empty):
            with self.assertRaisesRegex(RuntimeError, "listed no processes"):
                hud_leak.checkout_hud_pids()


if __name__ == "__main__":
    unittest.main(verbosity=2)
