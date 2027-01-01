"""Exercise worker-log refusal through the real runner and offline mock engine."""

import asyncio
import contextlib
import dataclasses
import errno
import itertools
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

if os.name != "nt":
    import fcntl


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ringer


TASK_TIMEOUT_S = 5
# The detached-grandchild run always lasts its timeout plus ringer's 5 s grace
# for the output reader, so it uses the shortest timeout a task accepts.
GRANDCHILD_TIMEOUT_S = 1
# A worker that ignores SIGTERM lasts its timeout, ringer's 5 s wait before
# SIGKILL, then the reader's 5 s grace for the pipe the grandchild holds.
IGNORETERM_DRIVER_TIMEOUT_S = 20
# Longer than the 5 s ringer spends draining a pipe the grandchild holds after
# a log failure, so elapsed time still tells that stop apart from a timeout.
GRANDCHILD_FAULT_TIMEOUT_S = 10
# As on base, a pipe a detached grandchild still holds is only closed when the
# interpreter exits, after asyncio's loop has closed; asyncio prints this block.
ASYNCIO_EXIT_NOISE = "Exception ignored in: <function BaseSubprocessTransport.__del__"

WORKER = '''import os, runpy, signal, socket, subprocess, sys, time
from pathlib import Path
root = Path(os.environ["LOG_TEST_ROOT"])
kind = os.environ["LOG_TEST_KIND"]
if kind == "ignoreterm":
    # First, so the worker already ignores the SIGTERM ringer sends at timeout.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (root / "worker.pid").write_text(str(os.getpid()))
with (root / "worker-calls").open("a") as fh:
    fh.write("called\\n")
with (root / "prompts").open("a") as fh:
    fh.write(sys.argv[-1] + "\\n")
try:
    runpy.run_path(os.environ["LOG_TEST_MOCK"], run_name="__main__")
except SystemExit as exc:
    if exc.code:
        raise
if os.environ.get("LOG_TEST_GRANDCHILD"):
    # Like setsid or ssh -f: a new session, outside the worker's process
    # group, that keeps holding the worker's stdout after the worker exits.
    holder = subprocess.Popen([sys.executable, str(root / "holder.py"), str(root), "holder"],
                              start_new_session=True)
    (root / "holder.pid").write_text(str(holder.pid))
if os.environ.get("LOG_TEST_REPORTED_MODEL"):
    print("reported model: " + os.environ["LOG_TEST_REPORTED_MODEL"], flush=True)
if kind == "ignoreterm":
    # Only ringer's SIGKILL ends this worker, or the test's stop file if
    # ringer never sends one.
    sys.argv = [str(root / "holder.py"), str(root), "worker"]
    runpy.run_path(sys.argv[0], run_name="__main__")
    raise SystemExit(0)
if kind in ("writefault", "flushfault", "floodfault"):
    print("trigger log write failure", flush=True)
    if kind == "floodfault":
        sys.stdout.write("x" * 1_000_000)
        sys.stdout.flush()
    time.sleep(120)
if kind in ("regular", "closefault"):
    raise SystemExit(0)
log = Path("worker.log")
log.unlink()
sentinel = root / "sentinel"
if kind == "symlink":
    log.symlink_to(sentinel)
elif kind == "fifo":
    os.mkfifo(log)
elif kind == "directory":
    log.mkdir()
elif kind == "socket":
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(log))
elif kind == "hardlink":
    os.link(sentinel, log)
elif kind == "readonly":
    log.write_text("READ-ONLY LOG\\n")
    log.chmod(0o444)
print("worker output after planting")
'''

# Holds the inherited stdout until the test asks it to stop, then says it is
# exiting, so a test never leaves it running. The deadline backs up a test
# process killed before it could ask. A worker that ignores SIGTERM runs it too.
HOLDER = '''import sys, time
from pathlib import Path
root, name = Path(sys.argv[1]), sys.argv[2]
end = time.monotonic() + 60
while time.monotonic() < end and not (root / "stop").exists():
    time.sleep(0.05)
(root / f"{name}-exiting").touch()
'''


def process_exists(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def stop_helpers(root):
    """Stop the detached grandchild, and a worker ringer failed to kill."""
    (root / "stop").touch()
    for name in ("holder", "worker"):
        if not (root / f"{name}.pid").exists():
            continue
        pid = int((root / f"{name}.pid").read_text())
        deadline = time.monotonic() + 5
        while process_exists(pid) and not (root / f"{name}-exiting").exists():
            if time.monotonic() > deadline:
                raise AssertionError(f"{name} {pid} did not exit")
            time.sleep(0.05)


def run_driver(root):
    kind = os.environ["LOG_TEST_KIND"]
    contexts = []
    original = ringer.build_failure_context

    def capture_context(*args):
        result = original(*args)
        contexts.append(result)
        return result

    procs = []
    original_tee = ringer.RingerRunner._tee_stream

    # Fork: _tee_stream also takes the pty handle and token settings; pass them on.
    async def failing_tee(self, proc, log_fh, capture, *args, **kwargs):
        procs.append(proc)
        if kind == "floodfault":
            # Let the flood fill the stream buffer until asyncio pauses the pipe.
            await asyncio.sleep(0.5)

        class BrokenLog:
            def write(self, data):
                if kind in ("writefault", "floodfault"):
                    raise PermissionError(13, "injected output write failure")
                return log_fh.write(data)

            def flush(self):
                raise OSError(errno.ENOSPC, "injected output flush failure")

        await original_tee(self, proc, BrokenLog(), capture, *args, **kwargs)

    original_fdopen = os.fdopen
    closed_fds = []

    def fdopen(fd, mode, *args, **kwargs):
        fh = original_fdopen(fd, mode, *args, **kwargs)
        if kind != "closefault" or mode != "ab":
            return fh

        class CloseFailure:
            def write(self, data):
                return fh.write(data)

            def flush(self):
                return fh.flush()

            def close(self):
                fh.close()
                closed_fds.append(fd)
                raise OSError(errno.ENOSPC, "injected log close failure")

        return CloseFailure()

    # Fork: workers get a pty, so only its no-pty fallback has the pipe a grandchild can hold.
    if os.environ.get("LOG_TEST_GRANDCHILD"):
        mock.patch("pty.openpty", side_effect=OSError("no pty")).start()

    tee = failing_tee if kind in ("writefault", "flushfault", "floodfault") else original_tee
    with mock.patch.object(ringer.os, "fdopen", fdopen), mock.patch.object(
        ringer.RingerRunner, "_tee_stream", tee
    ), mock.patch.object(
        ringer, "build_failure_context", capture_context
    ):
        started = time.monotonic()
        rc = ringer.main([
            "run", str(root / "manifest.json"), "--config", str(root / "config.toml"),
            "--no-dashboard", "--identity", "worker-log-test",
        ])
        elapsed = time.monotonic() - started
    (root / "result.json").write_text(json.dumps({
        "rc": rc, "contexts": contexts, "elapsed": elapsed,
        "workers_stopped": all(p.returncode is not None for p in procs),
        "close_faults": len(closed_fds),
    }))


def special_file_unsupported(kind):
    """Say why the fixtures' temp filesystem cannot hold a FIFO or Unix socket.

    WSL's drvfs (/mnt/c) refuses both with EOPNOTSUPP, and some sandboxes deny
    Unix sockets. Any other error is a real failure and is raised.
    """
    with tempfile.TemporaryDirectory() as temp:
        probe = Path(temp) / "probe"
        try:
            if kind == "fifo":
                os.mkfifo(probe)
            else:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.bind(str(probe))
        except PermissionError:
            if kind == "socket":
                return "sandbox denies Unix socket fixtures"
            raise
        except OSError as exc:
            if exc.errno in {errno.EOPNOTSUPP, errno.ENOTSUP}:
                return f"the filesystem under {temp} cannot create a {kind}: {exc.strerror}"
            raise
    return None


@unittest.skipIf(os.name == "nt", "POSIX worker-log fixtures: symlink, FIFO, Unix socket, fcntl")
class WorkerLogNoFollowTests(unittest.TestCase):
    def run_case(self, kind, *, worktrees=False, grandchild=False, steering=False,
                 reported_model=None, timeout_s=TASK_TIMEOUT_S, max_attempts=None,
                 driver_timeout_s=12):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as cleanup:
            root = Path(temp)
            cleanup.callback(stop_helpers, root)
            sentinel = root / "sentinel"
            secret = b"OUTSIDE-SECRET-must-never-enter-a-log-or-prompt\n"
            sentinel.write_bytes(secret)
            before = sentinel.stat()
            (root / "worker.py").write_text(WORKER)
            (root / "holder.py").write_text(HOLDER)
            config = '\n'.join([
                f'state_dir = {json.dumps(str(root / "state"))}',
                '[eval]', 'backend = "jsonl"',
                f'jsonl_path = {json.dumps(str(root / "eval.jsonl"))}',
                '[artifact]', 'enabled = true',
                '[engines.mock]', f'bin = {json.dumps(sys.executable)}',
                f'args_template = [{json.dumps(str(root / "worker.py"))}, "{{spec}}"]',
                'sandbox_args = []', 'full_access_args = []',
            ])
            if reported_model:
                config += '\nmodel_default = "expected-model"'
                config += "\nmodel_report_regex = 'reported model: (\\S+)'"
            if steering:
                (root / "steering").mkdir()
                config += f'\n[steering]\ndir = {json.dumps(str(root / "steering"))}'
            (root / "config.toml").write_text(config)
            check = 'echo checked >> "$LOG_TEST_ROOT/checks"; '
            check += 'test -s done.txt' if kind in ("regular", "ignoreterm", "writefault", "flushfault", "floodfault", "closefault") else 'echo "FAIL: planted log"; exit 1'
            manifest = {
                "run_name": "worker-log-test", "workdir": str(root / "work"),
                "max_parallel": 1, "worktrees": worktrees,
                "tasks": [{"key": "task", "engine": "mock", "timeout_s": timeout_s,
                           "spec": "Use the mock worker.\nMOCK_FILE: done.txt\nfinished\nMOCK_END",
                           "check": check, "expect_files": ["done.txt"]}],
            }
            if max_attempts is not None:
                manifest["tasks"][0]["max_attempts"] = max_attempts
            if worktrees:
                repo = root / "repo"
                repo.mkdir()
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                # Build a disposable fixture commit with plumbing; never commit the workspace.
                tree = subprocess.check_output(["git", "-C", str(repo), "mktree"], input=b"").strip()
                commit = subprocess.check_output([
                    "git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit-tree", tree.decode(), "-m", "fixture",
                ]).strip()
                subprocess.run(["git", "-C", str(repo), "update-ref", "HEAD", commit.decode()], check=True)
                manifest["repo"] = str(repo)
            (root / "manifest.json").write_text(json.dumps(manifest))
            env = dict(os.environ, RINGER_NO_SELF_UPDATE="1", RINGER_NO_CATALOG_REFRESH="1",
                       RINGER_HOME=str(root / "rhome"), XDG_CONFIG_HOME=str(root / "xdg"),
                       LOG_TEST_ROOT=str(root), LOG_TEST_KIND=kind,
                       LOG_TEST_MOCK=str(ROOT / "engines/mock_worker.py"), PYTHONDONTWRITEBYTECODE="1")
            if grandchild:
                env["LOG_TEST_GRANDCHILD"] = "1"
            if reported_model:
                env["LOG_TEST_REPORTED_MODEL"] = reported_model
            run = subprocess.run([sys.executable, __file__, "--driver", str(root)],
                                 env=env, capture_output=True, timeout=driver_timeout_s)
            self.assertEqual(run.returncode, 0, run.stderr.decode())
            result = json.loads((root / "result.json").read_text())
            state_path, = (root / "state/runs").glob("*.json")
            state = json.loads(state_path.read_text())
            task, = state["tasks"]
            self.assertEqual(sentinel.read_bytes(), secret)
            self.assertEqual(sentinel.stat().st_mtime_ns, before.st_mtime_ns)
            for data in (state_path.read_bytes(), (root / "prompts").read_bytes(),
                         json.dumps(result).encode(), run.stdout, run.stderr):
                self.assertNotIn(secret.strip(), data)
            self.assertEqual((root / "worker-calls").read_text(), "called\n")
            if kind in ("writefault", "flushfault", "floodfault", "closefault"):
                self.assertFalse((root / "checks").exists())
                self.assertEqual(result["rc"], 1)
                self.assertTrue(result["workers_stopped"])
                # The log failure, not the task timeout, must be what stops the worker.
                self.assertLess(result["elapsed"], timeout_s)
                self.assertEqual(result["close_faults"], int(kind == "closefault"))
                self.assertEqual(result["contexts"], [])
                self.assertEqual((task["verdict"], task["status"], task["attempts"], task["setup_error"]),
                                 ("ERROR", "fail", 1, "worker log refused (unwritable)"))
                stderr = run.stderr.decode().splitlines()
                if grandchild:
                    stderr = list(itertools.takewhile(
                        lambda line: not line.startswith(ASYNCIO_EXIT_NOISE), stderr))
                self.assertEqual(stderr, ["[ringer.py] worker log refused (unwritable): task"])
                self.assertEqual(task["deliverables"], [])
                return
            self.assertEqual((root / "checks").read_text(), "checked\n")
            log = Path(task["log_path"])
            if grandchild:
                # Python 3.12's Process.wait(), started before the worker exits,
                # also waits for the held pipe, so a worker that exits on its own
                # counts as running until its timeout, as on base. One that
                # ignores SIGTERM must end by SIGKILL, before ringer returns.
                exit_rc = -signal.SIGKILL if kind == "ignoreterm" else 0
                self.assertEqual(result["rc"], 1)
                self.assertEqual((task["verdict"], task["status"], task["attempts"], task["setup_error"]),
                                 ("TIMEOUT", "fail", 1, None))
                self.assertTrue(log.read_bytes().endswith(
                    f"[ringer.py] worker timed out after {timeout_s}s\n"
                    f"[ringer.py] attempt 1 exited rc={exit_rc}\n".encode()
                ))
                if kind == "ignoreterm":
                    worker_pid = int((root / "worker.pid").read_text())
                    self.assertFalse(process_exists(worker_pid), f"worker {worker_pid} outlived ringer")
                self.assertEqual(result["contexts"], [])
            elif kind == "regular":
                self.assertEqual(result["rc"], 0)
                self.assertEqual((task["verdict"], task["status"], task["attempts"], task["setup_error"]),
                                 ("PASS", "pass", 1, None))
                self.assertIn(b"mock-worker: wrote 1 file(s): done.txt\n", log.read_bytes())
                self.assertTrue(log.read_bytes().endswith(b"[ringer.py] attempt 1 exited rc=0\n"))
                self.assertEqual(result["contexts"], [])
            else:
                reason = {"symlink": "symlink", "hardlink": "hard-linked",
                          "readonly": "unwritable"}.get(kind, "not a regular file")
                # The identity line is written after the first check, so its
                # refusal ends the task before any retry.
                attempts = 1 if reported_model else 2
                self.assertEqual(result["rc"], 1)
                self.assertEqual((task["verdict"], task["status"], task["attempts"], task["setup_error"]),
                                 ("ERROR", "fail", attempts, f"worker log refused ({reason})"))
                self.assertEqual(run.stderr.decode().splitlines(),
                                 [f"[ringer.py] worker log refused ({reason}): task"])
                prefix = "READ-ONLY LOG\n" if kind == "readonly" else ""
                contexts = [] if reported_model else [prefix + "FAIL: planted log"]
                self.assertEqual(result["contexts"], contexts)
                self.assertEqual(ringer.tail_file_text(log, 4096), prefix)
                self.assertEqual(task["deliverables"], [])
            for wrapper in (root / "state/artifacts/view").rglob("*.html"):
                self.assertNotIn(secret.strip(), wrapper.read_bytes())

    def test_hostile_replacements(self):
        for kind in ("symlink", "fifo", "directory", "socket", "hardlink", "readonly"):
            with self.subTest(kind=kind):
                if kind == "readonly" and os.geteuid() == 0:
                    self.skipTest("root ignores file modes, so a read-only log stays writable")
                if kind in ("fifo", "socket"):
                    reason = special_file_unsupported(kind)
                    if reason:
                        self.skipTest(reason)
                self.run_case(kind)

    def test_output_write_failure_stops_worker_before_verification(self):
        self.run_case("writefault")

    def test_output_write_failure_releases_the_pipe_of_a_worker_that_flooded_it(self):
        # A pipe asyncio paused and nobody drains stays open until exit, when
        # asyncio prints ASYNCIO_EXIT_NOISE into the stderr this case checks.
        self.run_case("floodfault")

    def test_detached_grandchild_holding_the_output_still_lets_the_task_time_out(self):
        self.run_case("regular", grandchild=True, timeout_s=GRANDCHILD_TIMEOUT_S, max_attempts=1)

    def test_worker_that_ignores_sigterm_is_killed_at_timeout_while_a_detached_grandchild_holds_the_output(self):
        self.run_case("ignoreterm", grandchild=True, timeout_s=GRANDCHILD_TIMEOUT_S, max_attempts=1,
                      driver_timeout_s=IGNORETERM_DRIVER_TIMEOUT_S)

    def test_output_write_failure_stops_worker_while_a_detached_grandchild_holds_the_output(self):
        self.run_case("writefault", grandchild=True, timeout_s=GRANDCHILD_FAULT_TIMEOUT_S)

    def test_steering_line_is_not_written_through_a_planted_log(self):
        self.run_case("symlink", steering=True)

    def test_identity_mismatch_from_worker_output_is_not_written_through_a_planted_log(self):
        self.run_case("symlink", reported_model="other-model")

    def runner_with_planted_log(self, root, *, expect_files=("done.txt",), worktrees=False, config_extra=()):
        sentinel = root / "sentinel"
        sentinel.write_bytes(b"outside\n")
        (root / "config.toml").write_text('\n'.join([
            f'state_dir = {json.dumps(str(root / "state"))}',
            '[eval]', 'backend = "jsonl"', f'jsonl_path = {json.dumps(str(root / "eval.jsonl"))}',
            '[artifact]', 'enabled = false', *config_extra,
        ]))
        manifest = {
            "run_name": "planted-log", "workdir": str(root / "work"),
            "tasks": [{"key": "task", "spec": "s", "check": "true", "expect_files": list(expect_files)}],
        }
        if worktrees:
            # A plain folder, so every git worktree command fails and logs why.
            (root / "repo").mkdir()
            manifest.update(worktrees=True, repo=str(root / "repo"))
        runner = ringer.RingerRunner(ringer.Manifest.from_obj(manifest), ringer.AppConfig.load(root / "config.toml"),
                                     "worker-log-test", dashboard_enabled=False)
        runtime, = runner.runtimes
        if not worktrees:
            runtime.taskdir.mkdir(parents=True)
        runtime.log_path.symlink_to(sentinel)
        return runner, runtime, sentinel

    def assert_sentinel_untouched_and_unharvested(self, root, sentinel):
        self.assertEqual(sentinel.read_bytes(), b"outside\n")
        state_files = [path for path in (root / "state").rglob("*") if path.is_file()]
        self.assertFalse([path for path in state_files if b"outside" in path.read_bytes()])

    def test_harvest_skips_a_planted_worker_log_and_copies_a_regular_one(self):
        def plant(kind, log_path, sentinel):
            log_path.unlink()
            if kind == "symlink":
                log_path.symlink_to(sentinel)
            elif kind == "hardlink":
                os.link(sentinel, log_path)
            elif kind == "fifo":
                os.mkfifo(log_path)
            else:
                log_path.write_bytes(b"regular log\n")
                # An execute bit, which no umask gives a freshly written copy.
                log_path.chmod(0o740)
                os.utime(log_path, ns=(1_000_000_000 * 10**9, 1_000_000_000 * 10**9))

        # FIFO was already skipped before the fix (is_file() is false for it).
        for kind in ("symlink", "hardlink", "fifo", "regular"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                runner, runtime, sentinel = self.runner_with_planted_log(root, expect_files=("worker.log",))
                plant(kind, runtime.log_path, sentinel)
                target = ringer.artifact_deliverables_dir(runner.config.state_dir, runner.run_id,
                                                          runtime.task.key) / "worker.log"
                runner._harvest_deliverables_on_pass(runtime)
                if kind == "regular":
                    self.assertEqual(target.read_bytes(), b"regular log\n")
                    self.assertEqual(target.stat().st_mtime_ns, runtime.log_path.stat().st_mtime_ns)
                    self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o740)
                    self.assertEqual([item["name"] for item in runtime.deliverables], ["worker.log"])
                    continue
                self.assertFalse(target.exists())
                self.assertEqual(runtime.deliverables, [])
                self.assert_sentinel_untouched_and_unharvested(root, sentinel)
                # A link is skipped before its target's size could reach the notes.
                with mock.patch.object(ringer, "DELIVERABLE_MAX_BYTES", 1):
                    runner._harvest_deliverables_on_pass(runtime)
                self.assertEqual(runtime.deliverable_notes, [])

    def test_harvest_refuses_a_worker_log_swapped_for_a_link_after_its_lstat(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runner, runtime, sentinel = self.runner_with_planted_log(root, expect_files=("worker.log",))
            runtime.log_path.unlink()
            runtime.log_path.write_bytes(b"regular log\n")
            regular_info = runtime.log_path.lstat()
            runtime.log_path.unlink()
            runtime.log_path.symlink_to(sentinel)
            # The lstat saw a regular file; the worker swaps in a link before the copy.
            with mock.patch.object(ringer.Path, "lstat", return_value=regular_info):
                with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                    runner._harvest_deliverables_on_pass(runtime)
            self.assert_sentinel_untouched_and_unharvested(root, sentinel)

    def test_refused_log_after_a_passed_check_leaves_one_error_row(self):
        # The identity line is refused before the pass-time harvest, the copy
        # failure line inside it and the steering failure line after it.
        cases = (
            ("copy failure", None, True, False),
            ("identity", "other-model", False, False),
            ("steering failure", None, False, True),
        )
        for refused_line, reported_model, copy_fails, steering_fails in cases:
            with self.subTest(refused_line=refused_line), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                config_extra = ()
                if steering_fails:
                    (root / "steering").mkdir()
                    (root / "steering" / "observations").write_text("a file, so the observation cannot be written\n")
                    config_extra = ("[steering]", f'dir = {json.dumps(str(root / "steering"))}')
                runner, runtime, sentinel = self.runner_with_planted_log(root, config_extra=config_extra)
                runtime.task = dataclasses.replace(runtime.task, model="expected-model")
                (runtime.taskdir / "done.txt").write_text("done\n")
                worker = ringer.WorkerResult(0, False, None, reported_model=reported_model)
                copy_fault = OSError(errno.EIO, "copy broke") if copy_fails else None
                with mock.patch.object(runner, "_run_worker", mock.AsyncMock(return_value=worker)), \
                        mock.patch.object(ringer.shutil, "copy2", wraps=ringer.shutil.copy2,
                                          side_effect=copy_fault):
                    asyncio.run(runner._run_task(runtime))
                runner.logger.close()
                rows = [json.loads(line) for line in (root / "eval.jsonl").read_text().splitlines()]
                self.assertEqual([row["verdict"] for row in rows], ["ERROR"])
                self.assertIn("worker_error=worker log refused (symlink)", rows[0]["notes"])
                self.assertEqual((runtime.status, runtime.final_verdict), ("fail", "ERROR"))
                self.assertEqual(sentinel.read_bytes(), b"outside\n")

    def test_model_mismatch_identity_line_reaches_the_worker_log_before_it_is_harvested(self):
        identity_line = "[ringer.py] identity: harness reported other-model but manifest/config expected expected-model\n"
        # Fork: a check that fails without a word is recorded as CRASHED, so this one says FAIL.
        for check, verdict in (("true", "PASS"), ("echo FAIL; false", "FAIL")):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                runner, runtime, _ = self.runner_with_planted_log(root, expect_files=("done.txt", "worker.log"))
                runtime.log_path.unlink()
                runtime.log_path.write_bytes(b"worker output\n")
                runtime.task = dataclasses.replace(runtime.task, model="expected-model", check=check, max_attempts=1)
                (runtime.taskdir / "done.txt").write_text("done\n")
                worker = ringer.WorkerResult(0, False, None, reported_model="other-model")
                with mock.patch.object(runner, "_run_worker", mock.AsyncMock(return_value=worker)):
                    asyncio.run(runner._run_task(runtime))
                runner.logger.close()
                rows = [json.loads(line) for line in (root / "eval.jsonl").read_text().splitlines()]
                self.assertEqual([(row["verdict"], row["reported_model"], row["expected_model"]) for row in rows],
                                 [(verdict, "other-model", "expected-model")])
                self.assertEqual(runtime.log_path.read_text().count(identity_line), 1)
                harvested = ringer.artifact_deliverables_dir(runner.config.state_dir, runner.run_id,
                                                             runtime.task.key) / "worker.log"
                if verdict == "PASS":
                    self.assertEqual(harvested.read_text(), "worker output\n" + identity_line)
                else:
                    self.assertFalse(harvested.exists())

    def test_renderer_shows_a_planted_log_link_not_its_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            outside = root / "outside.log"
            outside.write_bytes(b"x" * 300_007)
            os.utime(outside, (994_000_000, 994_000_000))  # July 2001
            log_path = root / "task" / "worker.log"
            log_path.parent.mkdir()
            log_path.symlink_to(outside)
            wrapper = root / "artifacts" / "view.html"
            ringer.ArtifactRenderer(root / "artifacts" / "index.html").write_wrapper(
                log_path, wrapper, run_name="run", task_key="task")
            html = wrapper.read_text(encoding="utf-8")
            for leaked in ("300,007", "300007", "2001-"):
                self.assertNotIn(leaked, html)

    def test_worktree_add_failure_line_is_not_written_through_a_planted_log(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runner, runtime, sentinel = self.runner_with_planted_log(root, worktrees=True)
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                asyncio.run(runner._prepare_taskdir(runtime))
            self.assert_sentinel_untouched_and_unharvested(root, sentinel)

    def test_worktree_remove_failure_line_is_not_written_through_a_planted_log(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runner, runtime, sentinel = self.runner_with_planted_log(root, worktrees=True)
            runtime.taskdir.mkdir(parents=True)
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                asyncio.run(runner._cleanup_worktree_on_pass(runtime))
            self.assert_sentinel_untouched_and_unharvested(root, sentinel)

    def test_report_snapshot_failure_line_is_not_written_through_a_planted_log(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runner, runtime, sentinel = self.runner_with_planted_log(root, worktrees=True)
            (runtime.taskdir / "report.md").mkdir(parents=True)
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                runner._snapshot_worktree_reports(runtime)
            self.assert_sentinel_untouched_and_unharvested(root, sentinel)

    def test_steering_observation_failure_line_is_not_written_through_a_planted_log(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "steering").mkdir()
            (root / "steering" / "observations").write_text("a file, so the observation cannot be written\n")
            runner, runtime, sentinel = self.runner_with_planted_log(
                root, config_extra=("[steering]", f'dir = {json.dumps(str(root / "steering"))}'))
            verify = ringer.VerifyResult(ok=True, check_returncode=0, check_timed_out=False, raw_output_excerpt="")
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                runner._write_steering_observation(
                    runtime, resolved_model="model", retrying=False, worker=ringer.WorkerResult(0, False, None),
                    verify=verify, verdict="PASS", duration_ms=0)
            self.assert_sentinel_untouched_and_unharvested(root, sentinel)

    def test_setup_error_line_is_not_written_through_a_planted_log(self):
        with tempfile.TemporaryDirectory() as temp:
            runner, runtime, sentinel = self.runner_with_planted_log(Path(temp))
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                asyncio.run(runner._record_prepare_error(runtime, "setup broke"))
            self.assertEqual(sentinel.read_bytes(), b"outside\n")

    def test_deliverable_copy_failure_line_is_not_written_through_a_planted_log(self):
        with tempfile.TemporaryDirectory() as temp:
            runner, runtime, sentinel = self.runner_with_planted_log(Path(temp))
            (runtime.taskdir / "done.txt").write_text("done\n")
            with mock.patch.object(ringer.shutil, "copy2", side_effect=OSError(errno.EIO, "copy broke")):
                with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                    runner._harvest_deliverables_on_pass(runtime)
            self.assertEqual(sentinel.read_bytes(), b"outside\n")

    def test_output_flush_failure_stops_worker_before_verification(self):
        self.run_case("flushfault")

    def test_log_close_failure_prevents_verification(self):
        self.run_case("closefault")

    def test_regular_logs_in_both_modes(self):
        for worktrees in (False, True):
            with self.subTest(worktrees=worktrees):
                self.run_case("regular", worktrees=worktrees)

    def test_helper_flags_and_descriptor_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "worker.log"
            previous_umask = os.umask(0o022)
            try:
                fd = ringer.open_worker_log(path, ringer.WORKER_LOG_APPEND)
                old_style = path.with_name("old-style.log")
                old_style.open("a").close()
            finally:
                os.umask(previous_umask)
            try:
                flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                self.assertTrue(flags & os.O_APPEND)
                self.assertFalse(flags & os.O_NONBLOCK)
                self.assertTrue(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)
                # Same mode as the Path.open("a") the log used to be created with.
                self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode),
                                 stat.S_IMODE(old_style.stat().st_mode))
            finally:
                os.close(fd)
            ringer.append_worker_log(path, "héllo\n")
            self.assertEqual(ringer.read_worker_log_tail(path, 4), b"llo\n")
            self.assertEqual(ringer.read_worker_log_tail(path, 0), b"")
            os.link(path, path.with_name("other"))
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^hard-linked$"):
                ringer.append_worker_log(path, "must not write")
            self.assertEqual(ringer.read_worker_log_tail(path, 100), b"")

    def test_ask_usage_reads_a_regular_answer_log_and_ignores_a_symlinked_one(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            event = json.dumps({"type": "turn.completed",
                                "usage": {"input_tokens": 7, "output_tokens": 3}})
            regular = root / "answer" / "worker.log"
            regular.parent.mkdir()
            regular.write_text(f"[ringer.py] attempt 1 started\n{event}\n")
            usage = ringer.codex_usage_from_log(regular)
            self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (7, 3))
            outside = root / "outside.log"
            outside.write_text(event + "\n")
            planted = root / "planted" / "worker.log"
            planted.parent.mkdir()
            planted.symlink_to(outside)
            self.assertIsNone(ringer.codex_usage_from_log(planted))
            self.assertIsNone(ringer.codex_usage_from_log(root / "missing" / "worker.log"))

    def test_macos_socket_open_error_is_not_a_regular_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "worker.log"
            # macOS reports EOPNOTSUPP for sockets; Linux reports ENXIO.
            with mock.patch.object(
                ringer.os, "open", side_effect=OSError(errno.EOPNOTSUPP, "socket")
            ) as open_log:
                with self.assertRaisesRegex(ringer.WorkerLogRefused, "^not a regular file$"):
                    ringer.open_worker_log(path, ringer.WORKER_LOG_APPEND)
                self.assertEqual(open_log.call_count, 1)
                with self.assertRaisesRegex(ringer.WorkerLogRefused, "^not a regular file$"):
                    ringer.append_worker_log(path, "must not write")
                self.assertEqual(open_log.call_count, 2)
                self.assertEqual(ringer.read_worker_log_tail(path, 100), b"")
                self.assertEqual(open_log.call_count, 3)
            self.assertFalse(path.exists())

    def test_helper_failures_close_descriptors_and_map_reasons(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "worker.log"
            for code, reason in ((errno.ELOOP, "symlink"), (errno.EISDIR, "not a regular file"),
                                 (errno.ENXIO, "not a regular file"), (errno.ENODEV, "not a regular file"),
                                 (errno.EACCES, "unwritable"), (errno.ENOSPC, "unwritable")):
                with self.subTest(errno=code), mock.patch.object(ringer.os, "open", side_effect=OSError(code, "fault")):
                    with self.assertRaisesRegex(ringer.WorkerLogRefused, f"^{reason}$"):
                        ringer.open_worker_log(path, ringer.WORKER_LOG_APPEND)
                    self.assertEqual(ringer.read_worker_log_tail(path, 100), b"")
            with mock.patch.object(ringer.os, "close", wraps=os.close) as close:
                with mock.patch.object(ringer.os, "fstat", return_value=mock.Mock(st_mode=stat.S_IFIFO)):
                    with self.assertRaisesRegex(ringer.WorkerLogRefused, "^not a regular file$"):
                        ringer.open_worker_log(path, ringer.WORKER_LOG_APPEND)
                fd = close.call_args.args[0]
                with self.assertRaises(OSError):
                    os.fstat(fd)
            with mock.patch.object(ringer.os, "close", wraps=os.close) as close:
                with mock.patch.object(ringer.os, "write", side_effect=OSError(errno.ENOSPC, "full")):
                    with self.assertRaisesRegex(ringer.WorkerLogRefused, "^unwritable$"):
                        ringer.append_worker_log(path, "no space")
                fd = close.call_args.args[0]
                with self.assertRaises(OSError):
                    os.fstat(fd)
            self.assertEqual(path.read_bytes(), b"")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--driver":
        run_driver(Path(sys.argv[2]))
    else:
        unittest.main()
