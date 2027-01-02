#!/usr/bin/env python3
"""The pilot decision is heard only in the state folder, never in the working folder."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

APPROVE = '{"decision": "approve"}'
# Logs each start, then runs the lines a test gives it in the pilot's own task folder.
WORKER = """import os, sys, time
spec = sys.argv[1]
if 'PILOT' in spec:
    with open({log!r}, 'a') as fh: fh.write(repr(spec) + '\\n')
    revised = 'PERSON' in spec
"""


class PilotDecisionPathTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        home = mock.patch.dict(os.environ, {"RINGER_HOME": str(self.root / "ringer-home")})
        home.start()
        self.addCleanup(home.stop)
        self.work = self.root / "work"
        self.state = self.root / "state"
        self.held = self.root / "held-ran"
        self.pilot_log = self.root / "pilot.log"

    def runner(self, *worker: str, key: str = "pilot", check: str = "true", **manifest: object) -> ringer.RingerRunner:
        code = WORKER.format(log=str(self.pilot_log)) + "".join(f"    {line}\n" for line in worker)
        (self.root / "config.toml").write_text("\n".join([
            f"state_dir = {json.dumps(str(self.state))}",
            "[eval]", 'backend = "jsonl"', f"jsonl_path = {json.dumps(str(self.root / 'eval.jsonl'))}",
            "[artifact]", "enabled = false",
            "[engines.script]", f"bin = {json.dumps(sys.executable)}",
            f'args_template = ["-c", {json.dumps(code)}, "{{spec}}"]',
            "sandbox_args = []", "full_access_args = []",
        ]), encoding="utf-8")
        task = {"engine": "script", "max_attempts": 1}
        runner = ringer.RingerRunner(
            ringer.Manifest.from_obj({
                "run_name": "pilot-path", "workdir": str(self.work), "pilot": key, "pilot_wait_s": 20,
                "tasks": [
                    {**task, "key": key, "spec": "PILOT", "check": check},
                    {**task, "key": "held", "spec": "HELD", "check": f"touch {shlex.quote(str(self.held))}"},
                ],
                **manifest,
            }),
            ringer.AppConfig.load(self.root / "config.toml"), "pilot-path-test", dashboard_enabled=False)
        self.addCleanup(runner.logger.close)
        self.decision = self.state / "pilot-decisions" / f"{runner.run_id}.json"
        return runner

    def drive(self, runner: ringer.RingerRunner, person=None) -> int:
        """Run for real, with person(run) acting while the run is under way."""
        async def go() -> int:
            run = asyncio.create_task(runner.run())
            try:
                if person is not None:
                    await person(run)
                return await asyncio.wait_for(run, 40)
            finally:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return asyncio.run(go())

    def pilot(self, runner: ringer.RingerRunner) -> dict[str, object]:
        with contextlib.suppress(OSError):
            return json.loads(runner.state_writer.path.read_text(encoding="utf-8")).get("pilot") or {}
        return {}

    async def until(self, met) -> None:
        deadline = time.monotonic() + 15
        while not met():
            self.assertLess(time.monotonic(), deadline, "the run never got there")
            await asyncio.sleep(0.02)

    async def awaiting(self, runner: ringer.RingerRunner, revisions: int = 0) -> None:
        def met() -> bool:
            pilot = self.pilot(runner)
            return pilot.get("status") == "awaiting" and pilot.get("revisions") == revisions

        await self.until(met)

    def decide(self, runner: ringer.RingerRunner, decision: str, note: str | None = None) -> None:
        ringer.record_pilot_decision(self.state, runner.run_id, decision, note=note)
        # No await since the write, so the gate has not had a turn to remove it.
        self.assertTrue(self.decision.is_file(), "the decision was not written to the state folder")

    def assert_never_released(self, runner: ringer.RingerRunner, code: int, status: str) -> None:
        self.assertEqual(code, 1, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(self.pilot(runner)["status"], status)
        self.assertFalse(self.held.exists())
        self.assertFalse((self.work / "held").exists())

    def assert_no_decision_left(self) -> None:
        folder = self.decision.parent
        self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])

    def test_a_decision_the_pilot_worker_writes_does_not_release_the_pause(self) -> None:
        runner = self.runner(
            "os.makedirs('../control', exist_ok=True)",
            f"open('../control/pilot.decision', 'w').write({APPROVE!r})", pilot_wait_s=1)
        self.assert_never_released(runner, self.drive(runner), "timeout")
        # Still there: Ringer neither reads nor removes it.
        self.assertEqual((self.work / "control" / "pilot.decision").read_text(), APPROVE)

    def test_a_pilot_task_named_control_does_not_release_its_own_pause(self) -> None:
        runner = self.runner(f"open('pilot.decision', 'w').write({APPROVE!r})", key="control", pilot_wait_s=1)
        self.assert_never_released(runner, self.drive(runner), "timeout")
        self.assertEqual((self.work / "control" / "pilot.decision").read_text(), APPROVE)

    def test_a_decision_written_in_the_working_folder_during_the_pause_is_not_heard(self) -> None:
        runner = self.runner(pilot_wait_s=2)
        names = ("control/pilot.decision", "pilot.decision", "pilot/pilot.decision",
                 f"control/{runner.run_id}.json", f"pilot-decisions/{runner.run_id}.json")

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            for name in names:
                path = self.work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(APPROVE)

        self.assert_never_released(runner, self.drive(runner, person), "timeout")
        self.assertEqual([(self.work / name).read_text() for name in names], [APPROVE] * len(names))

    def test_the_run_state_names_the_decision_file_in_the_state_folder(self) -> None:
        runner = self.runner()
        named: list[object] = []

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            named.append(self.pilot(runner)["decision_file"])
            ringer.record_pilot_decision(self.state, runner.run_id, "reject")

        self.drive(runner, person)
        self.assertEqual(named, [str(self.decision)])

    def test_approve_releases_the_held_lanes_and_leaves_nothing_behind(self) -> None:
        runner = self.runner()

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.assertFalse(self.held.exists())
            self.decide(runner, "approve")

        self.assertEqual(self.drive(runner, person), 0, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(self.pilot(runner)["status"], "approved")
        self.assertTrue(self.held.exists())
        self.assert_no_decision_left()

    def test_reject_ends_the_run_and_leaves_nothing_behind(self) -> None:
        runner = self.runner()

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.decide(runner, "reject")

        self.assert_never_released(runner, self.drive(runner, person), "rejected")
        self.assert_no_decision_left()

    def test_ringer_makes_no_control_folder_in_the_working_folder(self) -> None:
        runner = self.runner()

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            ringer.record_pilot_decision(self.state, runner.run_id, "approve")

        self.assertEqual(self.drive(runner, person), 0, self.out.getvalue() + self.err.getvalue())
        self.assertFalse((self.work / "control").exists())

    def test_revise_reruns_the_pilot_once_with_the_note_and_waits_again(self) -> None:
        runner = self.runner()

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.decide(runner, "revise", "PERSON: fix the title")
            await self.awaiting(runner, revisions=1)
            # Long enough for a decision left from the first pause to be read again.
            await asyncio.sleep(1.2)
            self.assertEqual(self.pilot(runner)["revisions"], 1)
            self.assertFalse(self.held.exists())
            self.decide(runner, "approve")

        self.assertEqual(self.drive(runner, person), 0, self.out.getvalue() + self.err.getvalue())
        first, second = self.pilot_log.read_text().splitlines()
        self.assertNotIn("PERSON", first)
        self.assertIn("PERSON: fix the title", second)
        self.assertTrue(self.held.exists())
        self.assert_no_decision_left()

    def test_a_stale_decision_is_removed_before_the_pause_opens(self) -> None:
        runner = self.runner(pilot_wait_s=1)
        self.decision.parent.mkdir(parents=True)
        self.decision.write_text(APPROVE)
        self.assert_never_released(runner, self.drive(runner), "timeout")
        self.assert_no_decision_left()

    def test_the_decision_file_is_gone_after_a_timeout(self) -> None:
        runner = self.runner(pilot_wait_s=2)

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.decision.parent.mkdir(parents=True, exist_ok=True)
            self.decision.write_text('{"decision": "maybe"}')

        self.assert_never_released(runner, self.drive(runner, person), "timeout")
        self.assert_no_decision_left()

    def test_the_decision_file_is_gone_after_the_revision_limit(self) -> None:
        runner = self.runner(pilot_max_revisions=0)

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.decide(runner, "revise", "PERSON: again")

        self.assert_never_released(runner, self.drive(runner, person), "revision-limit")
        self.assert_no_decision_left()

    def test_the_decision_file_is_gone_after_the_pilot_fails_in_a_revision(self) -> None:
        runner = self.runner(
            "if revised: open('revised', 'w').close()",
            "while revised and not os.path.exists('go'): time.sleep(0.02)", check="test ! -e revised")

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.decide(runner, "revise", "PERSON: again")
            await self.until((self.work / "pilot" / "revised").exists)
            # The state still says awaiting, so a second click lands during the rerun.
            self.decide(runner, "approve")
            (self.work / "pilot" / "go").touch()

        code = self.drive(runner, person)
        self.assertIn("failed during revision", self.out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(self.held.exists())
        self.assert_no_decision_left()

    def test_the_decision_file_is_gone_after_a_cancel(self) -> None:
        runner = self.runner()

        async def person(run: asyncio.Task[int]) -> None:
            await self.awaiting(runner)
            self.decision.parent.mkdir(parents=True, exist_ok=True)
            self.decision.write_text('{"decision": "maybe"}')
            run.cancel()

        with self.assertRaises(asyncio.CancelledError):
            self.drive(runner, person)
        self.assertFalse(self.held.exists())
        self.assert_no_decision_left()

    def test_a_decision_file_that_cannot_be_read_is_reported_once(self) -> None:
        runner = self.runner(pilot_wait_s=3)

        async def person(_run: object) -> None:
            await self.awaiting(runner)
            self.decision.mkdir(parents=True)

        self.assert_never_released(runner, self.drive(runner, person), "timeout")
        self.assertEqual(self.err.getvalue().count("pilot decision file was not read: "), 1, self.err.getvalue())
        self.assertIn(str(self.decision), self.err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
