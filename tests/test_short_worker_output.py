#!/usr/bin/env python3
"""A worker's last output survives a late read, and both pty handles always close."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

SHORT = "print('tokens used 1,234', flush=True)"
SPAWN = asyncio.create_subprocess_exec
TEE = ringer.RingerRunner._tee_stream


async def spawn_returns_late(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
    """The worker is gone before Ringer gets control back from the spawn."""
    proc = await SPAWN(*args, **kwargs)
    await proc.wait()
    return proc


async def reader_starts_late(self: object, proc: object, *args: object, **kwargs: object) -> None:
    """The worker is gone before the first read."""
    await proc.wait()
    await TEE(self, proc, *args, **kwargs)


LATE = {
    "spawn returns late": mock.patch.object(asyncio, "create_subprocess_exec", spawn_returns_late),
    "reader starts late": mock.patch.object(ringer.RingerRunner, "_tee_stream", reader_starts_late),
}


class PtyHandles:
    """Record every pty Ringer opens and every close of one of its two handles."""

    def __init__(self) -> None:
        self.opened: list[int] = []
        self.closed: list[int] = []
        self.bad: list[int] = []

    def __enter__(self) -> "PtyHandles":
        import pty

        real_open, real_close = pty.openpty, os.close

        def openpty() -> tuple[int, int]:
            pair = real_open()
            self.opened += [os.fstat(fd).st_rdev for fd in pair]
            return pair

        def close(fd: int) -> None:
            # By device, because a closed handle's number is soon used again.
            try:
                device = os.fstat(fd).st_rdev
            except OSError:
                self.bad.append(fd)
            else:
                if device in self.opened:
                    self.closed.append(device)
            real_close(fd)

        self.patches = [mock.patch.object(pty, "openpty", openpty), mock.patch.object(os, "close", close)]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        for patch in self.patches:
            patch.stop()


@unittest.skipUnless(os.name == "posix", "The worker path uses a real POSIX PTY")
class ShortWorkerOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ringer-short-output-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def runner(self, body: str, *, timeout_s: int = 30, binary: str = sys.executable) -> ringer.RingerRunner:
        config = self.root / "config.toml"
        config.write_text(
            f"state_dir = {json.dumps(str(self.root / 'state'))}\n"
            "allow_full_access = false\n"
            f"[eval]\nbackend = \"jsonl\"\njsonl_path = {json.dumps(str(self.root / 'runs.jsonl'))}\n"
            f"[engines.fake]\nbin = {json.dumps(binary)}\n"
            f"args_template = {json.dumps(['-S', '-c', body, '{spec}'])}\n"
            "sandbox_args = []\nfull_access_args = []\n",
            encoding="utf-8",
        )
        task = {"key": "t1", "engine": "fake", "spec": "Print.", "check": "true", "timeout_s": timeout_s}
        manifest = ringer.Manifest.from_obj(
            {"run_name": "short", "workdir": str(self.root / "work"), "tasks": [task]}
        )
        runner = ringer.RingerRunner(
            manifest, ringer.AppConfig.load(config), "test-runner", dashboard_enabled=False
        )
        self.addCleanup(runner.logger.close)
        runner.runtimes[0].taskdir.mkdir(parents=True, exist_ok=True)
        return runner

    def work(self, runner: ringer.RingerRunner) -> ringer.WorkerResult:
        return asyncio.run(runner._run_worker(runner.runtimes[0], "Print.", 1))

    def assert_short_output(self, runner: ringer.RingerRunner, result: ringer.WorkerResult) -> None:
        log = runner.runtimes[0].log_path.read_text(encoding="utf-8")
        self.assertEqual(log.count("\ntokens used 1,234\n"), 1, log)
        self.assertEqual((result.tokens, runner.runtimes[0].tokens), (1234, 1234))

    def assert_closed_once(self, handles: PtyHandles, ptys: int) -> None:
        self.assertEqual(len(handles.opened), 2 * ptys)
        self.assertEqual(sorted(handles.closed), sorted(handles.opened))
        self.assertEqual(handles.bad, [])

    def test_short_output_survives_a_late_first_read(self) -> None:
        for name, late in LATE.items():
            with self.subTest(name), late:
                runner = self.runner(SHORT)
                result = self.work(runner)
                self.assertEqual(result.returncode, 0)
                self.assert_short_output(runner, result)

    def test_reader_ends_when_the_worker_exits(self) -> None:
        # Ringer gives a stuck reader 5 s, so a run that needs them never saw the end.
        for name, late in LATE.items():
            with self.subTest(name), late:
                runner = self.runner(SHORT)
                with mock.patch.object(asyncio, "timeout", lambda _delay: asyncio.timeout_at(None)):
                    result = asyncio.run(
                        asyncio.wait_for(runner._run_worker(runner.runtimes[0], "Print.", 1), 30)
                    )
                self.assert_short_output(runner, result)

    def test_a_full_pty_is_drained_before_ringers_handle_closes(self) -> None:
        # Ringer's drain loop is one event-loop turn from being needed; this test holds it.
        async def reads_a_turn_later(self: object, proc: object, *args: object, **kwargs: object) -> None:
            await proc.wait()
            await asyncio.sleep(0)
            await TEE(self, proc, *args, **kwargs)

        # A macOS pty holds 1,024 bytes; closing over them takes 0.6 s and drops them.
        runner = self.runner("import os; os.write(1, b'x' * 1024); os._exit(0)")
        closes: list[float] = []
        real_close = os.close

        def close(fd: int) -> None:
            started = time.monotonic()
            real_close(fd)
            closes.append(time.monotonic() - started)

        with mock.patch.object(ringer.RingerRunner, "_tee_stream", reads_a_turn_later), \
                mock.patch.object(os, "close", close):
            self.work(runner)
        log = runner.runtimes[0].log_path.read_text(encoding="utf-8")
        self.assertIn("x" * 1024, log)
        self.assertLess(max(closes), 0.3)

    def test_many_runs_leave_no_handle_open(self) -> None:
        for name, late in LATE.items():
            with self.subTest(name), late:
                before = len(os.listdir("/dev/fd"))
                for _ in range(15):
                    runner = self.runner(SHORT)
                    with PtyHandles() as handles:
                        result = self.work(runner)
                    self.assert_closed_once(handles, 1)
                    self.assert_short_output(runner, result)
                    runner.logger.close()
                self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_timeout_keeps_output_and_closes_both_handles(self) -> None:
        stubborn = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        for name, body in {
            "terminate": f"import time; {SHORT}; time.sleep(60)",
            "kill": f"{stubborn}{SHORT}; time.sleep(60)",
        }.items():
            with self.subTest(name), LATE["reader starts late"], PtyHandles() as handles:
                runner = self.runner(body, timeout_s=2)
                result = self.work(runner)
                self.assertTrue(result.timed_out)
                self.assert_short_output(runner, result)
                self.assert_closed_once(handles, 1)

    def test_cancel_and_failed_spawn_close_both_handles(self) -> None:
        async def cancel_during_spawn(*args: object, **kwargs: object) -> None:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        async def cancelled(runner: ringer.RingerRunner) -> None:
            task = asyncio.create_task(runner._run_worker(runner.runtimes[0], "Print.", 1))
            deadline = time.monotonic() + 20
            while not task.done() and time.monotonic() < deadline:
                if runner.runtimes[0].tokens is not None:
                    task.cancel()
                await asyncio.sleep(0.01)
            with self.assertRaises(asyncio.CancelledError):
                await task
            await runner.kill_all_workers()
            self.assertEqual(runner.active_processes, {})

        with self.subTest("worker running"), PtyHandles() as handles:
            asyncio.run(cancelled(self.runner(f"import time; {SHORT}; time.sleep(60)")))
            self.assert_closed_once(handles, 1)
        with self.subTest("spawn fails"), PtyHandles() as handles:
            self.assertTrue(self.work(self.runner(SHORT, binary=str(self.root / "missing"))).error)
            self.assert_closed_once(handles, 1)
        with self.subTest("during spawn"), PtyHandles() as handles:
            with mock.patch.object(asyncio, "create_subprocess_exec", cancel_during_spawn):
                asyncio.run(cancelled(self.runner(SHORT)))
            self.assert_closed_once(handles, 1)


if __name__ == "__main__":
    unittest.main()
