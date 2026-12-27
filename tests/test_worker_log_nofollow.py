"""Exercise worker-log refusal through the real runner and offline mock engine."""

import contextlib
import errno
import itertools
import json
import os
from pathlib import Path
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
# As on base, a pipe a detached grandchild still holds is only closed when the
# interpreter exits, after asyncio's loop has closed; asyncio prints this block.
ASYNCIO_EXIT_NOISE = "Exception ignored in: <function BaseSubprocessTransport.__del__"

WORKER = '''import os, runpy, socket, subprocess, sys, time
from pathlib import Path
root = Path(os.environ["LOG_TEST_ROOT"])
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
    holder = subprocess.Popen([sys.executable, str(root / "holder.py"), str(root)],
                              start_new_session=True)
    (root / "holder.pid").write_text(str(holder.pid))
kind = os.environ["LOG_TEST_KIND"]
if kind in ("writefault", "flushfault"):
    print("trigger log write failure", flush=True)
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
# process killed before it could ask.
HOLDER = '''import sys, time
from pathlib import Path
root = Path(sys.argv[1])
end = time.monotonic() + 60
while time.monotonic() < end and not (root / "stop-holder").exists():
    time.sleep(0.05)
(root / "holder-exiting").touch()
'''


def stop_holder(root):
    if not (root / "holder.pid").exists():
        return
    (root / "stop-holder").touch()
    deadline = time.monotonic() + 5
    while not (root / "holder-exiting").exists():
        if time.monotonic() > deadline:
            pid = (root / "holder.pid").read_text()
            raise AssertionError(f"detached grandchild {pid} did not exit")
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

    async def failing_tee(self, proc, log_fh, capture):
        procs.append(proc)

        class BrokenLog:
            def write(self, data):
                if kind == "writefault":
                    raise PermissionError(13, "injected output write failure")
                return log_fh.write(data)

            def flush(self):
                raise OSError(errno.ENOSPC, "injected output flush failure")

        await original_tee(self, proc, BrokenLog(), capture)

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

    tee = failing_tee if kind in ("writefault", "flushfault") else original_tee
    with mock.patch.object(ringer.os, "fdopen", fdopen), mock.patch.object(
        ringer.RingerRunner, "_tee_stream", tee
    ), mock.patch.object(
        ringer, "build_failure_context", capture_context
    ):
        rc = ringer.main([
            "run", str(root / "manifest.json"), "--config", str(root / "config.toml"),
            "--no-dashboard", "--identity", "worker-log-test",
        ])
    (root / "result.json").write_text(json.dumps({
        "rc": rc, "contexts": contexts,
        "workers_stopped": all(p.returncode is not None for p in procs),
        "close_faults": len(closed_fds),
    }))


@unittest.skipIf(os.name == "nt", "POSIX worker-log fixtures: symlink, FIFO, Unix socket, fcntl")
class WorkerLogNoFollowTests(unittest.TestCase):
    def run_case(self, kind, *, worktrees=False, grandchild=False,
                 timeout_s=TASK_TIMEOUT_S, max_attempts=None):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as cleanup:
            root = Path(temp)
            cleanup.callback(stop_holder, root)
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
            (root / "config.toml").write_text(config)
            check = 'echo checked >> "$LOG_TEST_ROOT/checks"; '
            check += 'test -s done.txt' if kind in ("regular", "writefault", "flushfault", "closefault") else 'echo "FAIL: planted log"; exit 1'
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
            run = subprocess.run([sys.executable, __file__, "--driver", str(root)],
                                 env=env, capture_output=True, timeout=12)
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
            if kind in ("writefault", "flushfault", "closefault"):
                self.assertFalse((root / "checks").exists())
                self.assertEqual(result["rc"], 1)
                self.assertTrue(result["workers_stopped"])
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
            if kind == "regular" and grandchild:
                # Python 3.12's Process.wait() also waits for the held pipe, so
                # the worker counts as running until its timeout, as on base.
                self.assertEqual(result["rc"], 1)
                self.assertEqual((task["verdict"], task["status"], task["attempts"], task["setup_error"]),
                                 ("TIMEOUT", "fail", 1, None))
                self.assertTrue(log.read_bytes().endswith(
                    f"[ringer.py] worker timed out after {timeout_s}s\n"
                    "[ringer.py] attempt 1 exited rc=0\n".encode()
                ))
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
                self.assertEqual(result["rc"], 1)
                self.assertEqual((task["verdict"], task["status"], task["attempts"], task["setup_error"]),
                                 ("ERROR", "fail", 2, f"worker log refused ({reason})"))
                self.assertEqual(run.stderr.decode().splitlines(),
                                 [f"[ringer.py] worker log refused ({reason}): task"])
                prefix = "READ-ONLY LOG\n" if kind == "readonly" else ""
                self.assertEqual(result["contexts"], [prefix + "FAIL: planted log"])
                self.assertEqual(ringer.tail_file_text(log, 4096), prefix)
                self.assertEqual(task["deliverables"], [])
            for wrapper in (root / "state/artifacts/view").rglob("*.html"):
                self.assertNotIn(secret.strip(), wrapper.read_bytes())

    def test_hostile_replacements(self):
        for kind in ("symlink", "fifo", "directory", "socket", "hardlink", "readonly"):
            with self.subTest(kind=kind):
                if kind == "readonly" and os.geteuid() == 0:
                    self.skipTest("root ignores file modes, so a read-only log stays writable")
                if kind == "socket":
                    with tempfile.TemporaryDirectory() as temp, socket.socket(socket.AF_UNIX) as sock:
                        try:
                            sock.bind(str(Path(temp) / "probe"))
                        except PermissionError:
                            self.skipTest("sandbox denies Unix socket fixtures")
                self.run_case(kind)

    def test_output_write_failure_stops_worker_before_verification(self):
        self.run_case("writefault")

    def test_detached_grandchild_holding_the_output_still_lets_the_task_time_out(self):
        self.run_case("regular", grandchild=True, timeout_s=GRANDCHILD_TIMEOUT_S, max_attempts=1)

    def test_output_write_failure_stops_worker_while_a_detached_grandchild_holds_the_output(self):
        self.run_case("writefault", grandchild=True)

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
                fd = ringer.open_worker_log(path)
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
                    ringer.open_worker_log(path)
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
                        ringer.open_worker_log(path)
                    self.assertEqual(ringer.read_worker_log_tail(path, 100), b"")
            with mock.patch.object(ringer.os, "close", wraps=os.close) as close:
                with mock.patch.object(ringer.os, "fstat", return_value=mock.Mock(st_mode=stat.S_IFIFO)):
                    with self.assertRaisesRegex(ringer.WorkerLogRefused, "^not a regular file$"):
                        ringer.open_worker_log(path)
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
