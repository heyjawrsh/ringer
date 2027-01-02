#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

# Reconcile reads two files, so a run can change before, between or after them.
BEFORE_FIRST_READ, AFTER_FIRST_READ, BEFORE_SECOND_READ, AFTER_SECOND_READ = range(4)
RECONCILERS = 4
STARTERS = 4
ROUNDS = 15


def write_library(state_dir: Path, run_id: str, state: str) -> None:
    ringer.update_artifact_library_live(
        state_dir, run_name=run_id, run_id=run_id, identity="agent", state=state
    )


def register(run_id: str, pid: int) -> None:
    ringer.register_active_run(run_id, "agent", run_id, Path("/tmp/work"), pid=pid)


def _reconcile_worker(state_dir: str, index: int, pid: int, barrier: Any) -> None:
    barrier.wait(timeout=30)
    for _ in range(ROUNDS):
        ringer.reconcile_artifact_library_dead_runs(Path(state_dir))


def _start_worker(state_dir: str, index: int, pid: int, barrier: Any) -> None:
    barrier.wait(timeout=30)
    for number in range(ROUNDS):
        run_id = f"started-{index}-{number}"
        register(run_id, pid)
        write_library(Path(state_dir), run_id, "live")


class ArtifactLibraryReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.old_env = os.environ.copy()
        self.addCleanup(self.restore_env)
        self.new_home()

    def new_home(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.environ["RINGER_HOME"] = str(Path(tmp.name) / "ringer-home")
        self.state_dir = Path(tmp.name) / "state"

    def restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self.old_env)

    def entries(self) -> dict[str, dict[str, Any]]:
        library = ringer.read_artifact_library(self.state_dir)
        self.assertEqual(0, library["unreadable"])
        return library["artifacts"]

    def states(self) -> dict[str, str]:
        return {name: entry["state"] for name, entry in self.entries().items()}

    def seed_dead_pid(self, run_id: str) -> None:
        """Leave a crashed run in the active list, which a normal write would prune."""
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        path = ringer.active_runs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        runs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        runs[run_id] = {"pid": process.pid}
        path.write_text(json.dumps(runs), encoding="utf-8")

    def library_is_unlocked(self) -> bool:
        path = ringer.artifact_library_path(self.state_dir)
        with ringer.exclusive_file_lock(path, blocking=False) as acquired:
            return acquired

    def reconcile_with(self, moment: int, change: Callable[[], None]) -> None:
        """Reconcile once, making the change at one exact moment around its reads."""
        moments = iter(range(100))
        changing = False

        def reach() -> None:
            nonlocal changing
            if not changing and next(moments) == moment:
                changing = True
                change()
                changing = False

        def watched(read: Callable[..., Any]) -> Callable[..., Any]:
            def wrapper(*args: Any) -> Any:
                reach()
                result = read(*args)
                reach()
                return result

            return wrapper

        with (
            mock.patch.object(ringer, "read_active_runs", watched(ringer.read_active_runs)),
            mock.patch.object(
                ringer, "read_artifact_library", watched(ringer.read_artifact_library)
            ),
        ):
            ringer.reconcile_artifact_library_dead_runs(self.state_dir)
        self.assertEqual(4, next(moments), "reconcile must read each file exactly once")

    def test_run_started_during_reconcile_is_not_marked_died(self) -> None:
        for moment in range(4):
            with self.subTest(moment=moment):
                self.new_home()
                write_library(self.state_dir, "dead", "live")
                write_library(self.state_dir, "crashed", "live")
                register("running", os.getpid())
                write_library(self.state_dir, "running", "live")
                self.seed_dead_pid("crashed")
                before = self.entries()
                waiting: list[bool] = []

                def start_run() -> None:
                    register("started", os.getpid())
                    # A real run waits here while reconcile holds the lock.
                    waiting.append(not self.library_is_unlocked())
                    if not waiting[0]:
                        write_library(self.state_dir, "started", "live")

                self.reconcile_with(moment, start_run)
                if waiting[0]:
                    write_library(self.state_dir, "started", "live")

                self.assertEqual(
                    {"dead": "died", "crashed": "died", "running": "live", "started": "live"},
                    self.states(),
                )
                after = self.entries()
                self.assertEqual(before["running"], after["running"])
                self.assertEqual(
                    {**before["dead"], "state": "died", "updated_at": after["dead"]["updated_at"]},
                    after["dead"],
                )

    def test_run_started_during_reconcile_survives_without_file_locks(self) -> None:
        # exclusive_file_lock carries on unlocked where flock is unavailable, so
        # there only the order of the two reads protects a new run.
        @contextlib.contextmanager
        def no_lock(path: Path, *, blocking: bool = True) -> Iterator[bool]:
            yield True

        def start_run() -> None:
            register("started", os.getpid())
            write_library(self.state_dir, "started", "live")

        with mock.patch.object(ringer, "exclusive_file_lock", no_lock):
            self.reconcile_with(AFTER_FIRST_READ, start_run)

        self.assertEqual({"started": "live"}, self.states())

    def test_run_finished_during_reconcile_keeps_its_result(self) -> None:
        for moment in range(4):
            with self.subTest(moment=moment):
                self.new_home()
                write_library(self.state_dir, "dead", "live")
                register("finishing", os.getpid())
                write_library(self.state_dir, "finishing", "live")
                waiting: list[bool] = []

                def finish_run() -> None:
                    # A run records its result before it leaves the active list,
                    # so while it waits for the lock it is still registered.
                    waiting.append(not self.library_is_unlocked())
                    if not waiting[0]:
                        write_library(self.state_dir, "finishing", "pass")
                        ringer.unregister_active_run("finishing")

                self.reconcile_with(moment, finish_run)
                if waiting[0]:
                    self.assertEqual("live", self.states()["finishing"])
                    write_library(self.state_dir, "finishing", "pass")
                    ringer.unregister_active_run("finishing")
                ringer.reconcile_artifact_library_dead_runs(self.state_dir)

                self.assertEqual({"dead": "died", "finishing": "pass"}, self.states())

    def test_run_killed_between_the_reads_is_marked_died(self) -> None:
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        register("killed", process.pid)
        write_library(self.state_dir, "killed", "live")

        def kill_run() -> None:
            process.kill()
            process.wait()

        self.reconcile_with(AFTER_FIRST_READ, kill_run)

        self.assertEqual({"killed": "died"}, self.states())

    def test_reconcile_does_not_wait_for_the_active_runs_lock(self) -> None:
        write_library(self.state_dir, "crashed", "live")
        self.seed_dead_pid("crashed")
        reconcile = threading.Thread(
            target=ringer.reconcile_artifact_library_dead_runs, args=(self.state_dir,)
        )
        with ringer.exclusive_file_lock(ringer.active_runs_path()):
            reconcile.start()
            reconcile.join(10)
            waited = reconcile.is_alive()
        reconcile.join(10)

        self.assertFalse(waited)
        self.assertEqual({"crashed": "died"}, self.states())

    def test_concurrent_reconciles_and_starts_keep_every_entry(self) -> None:
        expected = {}
        for index in range(20):
            write_library(self.state_dir, f"dead-{index}", "live")
            expected[f"dead-{index}"] = "died"
        self.seed_dead_pid("dead-0")
        for index in range(STARTERS):
            for number in range(ROUNDS):
                expected[f"started-{index}-{number}"] = "live"

        context = multiprocessing.get_context("spawn")
        barrier = context.Barrier(RECONCILERS + STARTERS)
        targets = [_reconcile_worker] * RECONCILERS + [_start_worker] * STARTERS
        processes = [
            context.Process(
                target=target, args=(str(self.state_dir), index % STARTERS, os.getpid(), barrier)
            )
            for index, target in enumerate(targets)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(60)
            if process.is_alive():
                process.kill()
                process.join()

        self.assertEqual([0] * len(processes), [process.exitcode for process in processes])
        self.assertEqual(expected, self.states())


if __name__ == "__main__":
    unittest.main()
