#!/usr/bin/env python3
"""The fork's own routes, logs and artifact pages go through the shared guards."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from tests import test_hud_origin as shared  # noqa: E402

HOST = ("Host", "127.0.0.1:8700")
FORK_ROUTES = (
    ("GET", "/api/pilot/decision"),
    ("POST", "/api/pilot/decision"),
    ("POST", "/api/server/stop"),
)
# Open on purpose: the page and its code carry no data, /healthz only names the
# service, /api/session takes a one-time launch code and /k/ an artifact key.
OPEN_ROUTES = {"/", "/healthz", "/ringside-session.js", "/api/session", "/k/"}


class RouteGuardTests(shared.InMemoryServersCase):
    def setUp(self) -> None:
        super().setUp()
        self.hud = self.servers[0][0]

    def test_fork_routes_need_the_token(self) -> None:
        wrong = [
            [],
            [(ringer.RINGSIDE_TOKEN_HEADER, "wrong")],
            [(ringer.RINGSIDE_TOKEN_HEADER, self.hud.access.artifact_key)],
            # The instance token is in a record other accounts can often read.
            [("X-Ringside-Instance", self.hud.instance_token)],
        ]
        with mock.patch.object(self.hud, "stop") as stop, \
                mock.patch.object(ringer, "record_pilot_decision") as record:
            for method, path in FORK_ROUTES:
                for headers in wrong:
                    with self.subTest(method=method, path=path, headers=headers):
                        status, body = self.request(self.hud, method, path, [HOST, *headers])
                        self.assertEqual(status, 401)
                        self.assertEqual(body, ringer.RINGSIDE_SIGNED_OUT.encode())
            stop.assert_not_called()
            record.assert_not_called()

    def test_fork_routes_refuse_foreign_hosts_and_origins_even_with_the_token(self) -> None:
        token = self.token(self.hud)
        foreign = (
            [("Host", "rebound.example:8700"), token],
            [HOST, token, ("Origin", "https://evil.example")],
            [HOST, token, ("Sec-Fetch-Site", "cross-site")],
        )
        for method, path in FORK_ROUTES:
            for headers in foreign:
                with self.subTest(method=method, path=path, headers=headers):
                    self.assertEqual(self.request(self.hud, method, path, headers), (403, b"forbidden"))

    def test_stop_needs_the_token_and_the_instance(self) -> None:
        token = self.token(self.hud)
        stopped = threading.Event()
        with mock.patch.object(self.hud, "stop", stopped.set):
            self.assertEqual(self.request(self.hud, "POST", "/api/server/stop", [HOST, token])[0], 409)
            self.assertFalse(stopped.wait(0.2))
            instance = ("X-Ringside-Instance", self.hud.instance_token)
            self.assertEqual(self.request(self.hud, "POST", "/api/server/stop", [HOST, token, instance])[0], 200)
            self.assertTrue(stopped.wait(2))

    def test_every_route_named_in_either_server_needs_the_token_unless_listed_open(self) -> None:
        for server, _ in self.servers:
            source = inspect.getsource(type(server).start)
            routes = set(re.findall(r'path (?:==|!=) "(/[^"]*)"', source))
            routes |= set(re.findall(r'hud_target\.path (?:==|!=) "(/[^"]*)"', source))
            routes |= set(re.findall(r'path\.startswith\("(/[^"]*)"\)', source))
            guarded = routes - OPEN_ROUTES
            self.assertGreaterEqual(len(guarded), 2 if isinstance(server, ringer.Dashboard) else 10, routes)
            for path in sorted(guarded):
                with self.subTest(server=type(server).__name__, path=path):
                    statuses = {m: self.request(server, m, path, [HOST])[0] for m in ("GET", "POST")}
                    self.assertEqual(statuses["GET"], 401)
                    # 501: no POST route there at all.
                    self.assertIn(statuses["POST"], (401, 501))


class ProjectArtifactTests(shared.InMemoryServersCase):
    """The fork files pages under a project folder; worker files stay sandboxed."""

    def headers(self, relative: str) -> bytes:
        path = self.root / "artifacts" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("<p>page</p>", encoding="utf-8")
        head, _ = self.exchange(
            self.servers[0][0], "GET", f"/artifacts/{relative}", [HOST, self.token(self.servers[0][0])])
        self.assertIn(b" 200 ", head.splitlines()[0])
        self.assertIn(b"Referrer-Policy: no-referrer", head)
        self.assertIn(b"X-Content-Type-Options: nosniff", head)
        return head

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root / "artifacts").as_posix()

    def test_only_the_project_layouts_ringer_writes_are_served_without_the_sandbox(self) -> None:
        project = self.root / "some repo"
        csp = b"Content-Security-Policy: " + ringer.WORKER_ARTIFACT_CSP.encode()
        for path in (
            ringer.artifact_live_path(self.root, "my run", project),
            ringer.artifact_version_path(self.root, "my run", "run-1", project),
        ):
            with self.subTest(generated=path):
                self.assertNotIn(b"Content-Security-Policy", self.headers(self.relative(path)))
        slug = ringer.project_artifact_slug(project)
        for relative in (
            self.relative(ringer.artifact_deliverables_dir(self.root, "run-1", "task") / "report.html"),
            f"deliverables/{slug}/report.html",
            "live/not-a-slug/page.html",
            f"live/{slug}/nested/page.html",
            f"live/{slug}/page.svg",
            "versions/not-a-slug/run/page.html",
            f"versions/{slug}/run/nested/page.html",
        ):
            with self.subTest(worker=relative):
                self.assertIn(csp, self.headers(relative))


class ProbeTests(unittest.TestCase):
    def test_a_foreign_server_that_answers_200_without_runs_is_not_an_older_ringside(self) -> None:
        bodies = {"/api/runs": b'{"server": {"service": "other"}}'}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = bodies.get(self.path)
                self.send_response(404 if body is None else 200)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        self.assertFalse(ringer.hud_is_alive(port))
        bodies["/api/runs"] = b'{"runs": []}'
        self.assertTrue(ringer.hud_is_alive(port))


@unittest.skipIf(os.name == "nt", "POSIX links and pty")
class ForkLogTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        home = mock.patch.dict(os.environ, {"RINGER_HOME": str(self.root / "ringer-home")})
        home.start()
        self.addCleanup(home.stop)
        self.sentinel = self.root / "sentinel"
        self.sentinel.write_bytes(b"outside\n")

    def runner(self, worker: str = "pass", *, timeout_s: int = 20, model: str = "", **extra: object):
        config = [
            f'state_dir = {json.dumps(str(self.root / "state"))}',
            '[eval]', 'backend = "jsonl"', f'jsonl_path = {json.dumps(str(self.root / "eval.jsonl"))}',
            '[artifact]', 'enabled = false',
            '[engines.script]', f"bin = {json.dumps(sys.executable)}",
            f'args_template = ["-c", {json.dumps(worker)}, "{{spec}}"]',
            'sandbox_args = []', 'full_access_args = []',
        ]
        if model:
            config += [f'model_default = "{model}"', "model_report_regex = 'model: (\\S+)'"]
        (self.root / "config.toml").write_text("\n".join(config), encoding="utf-8")
        task = {"key": "task", "engine": "script", "spec": "s", "timeout_s": timeout_s,
                "max_attempts": 1, "check": extra.pop("check", "true")}
        manifest = {"run_name": "fork-logs", "workdir": str(self.root / "work"), "tasks": [task], **extra}
        runner = ringer.RingerRunner(
            ringer.Manifest.from_obj(manifest), ringer.AppConfig.load(self.root / "config.toml"),
            "fork-logs-test", dashboard_enabled=False)
        self.addCleanup(runner.logger.close)
        runtime, = runner.runtimes
        runtime.taskdir.mkdir(parents=True, exist_ok=True)
        return runner, runtime

    def rows(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in (self.root / "eval.jsonl").read_text().splitlines()]

    def run_task(self, runner: ringer.RingerRunner, runtime: ringer.TaskRuntime) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            asyncio.run(asyncio.wait_for(runner._run_task(runtime), 40))

    def test_questions_failure_line_is_not_written_through_a_planted_log(self) -> None:
        runner, runtime = self.runner(questions_file="QUESTIONS.md")
        questions = runtime.taskdir / "QUESTIONS.md"
        questions.write_text("?\n")
        runtime.log_path.symlink_to(self.sentinel)
        with mock.patch.object(Path, "read_text", side_effect=OSError("unreadable")):
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                runner._harvest_questions(runtime)
        self.assertEqual(self.sentinel.read_bytes(), b"outside\n")

    def test_integration_log_replaces_a_planted_link_and_never_touches_its_target(self) -> None:
        for when in ("before", "during"):
            with self.subTest(planted=when):
                log = self.root / "work" / "logs" / "integration.log"
                plant = f"mkdir -p {log.parent}; ln -sf {self.sentinel} {log}"
                runner, runtime = self.runner(integration_check=f"{plant}; echo ran" if when == "during" else "echo ran")
                runtime.status = "pass"
                if when == "before":
                    log.parent.mkdir(parents=True)
                    log.symlink_to(self.sentinel)
                result = asyncio.run(runner._run_integration_check())
                self.assertEqual(result.status, "pass")
                self.assertEqual(self.sentinel.read_bytes(), b"outside\n")
                self.assertFalse(log.is_symlink())
                self.assertIn("ran\n", log.read_text())

    def test_integration_check_fails_when_its_log_is_refused(self) -> None:
        log = self.root / "work" / "logs" / "integration.log"
        runner, runtime = self.runner(integration_check="echo ran")
        runtime.status = "pass"
        log.mkdir(parents=True)
        result = asyncio.run(runner._run_integration_check())
        self.assertEqual(result.status, "fail")
        self.assertIn("integration log refused", result.output_excerpt)

    def test_integration_log_is_opened_without_following_a_link(self) -> None:
        # A link planted between the unlink and the open.
        runner, _ = self.runner()
        log = self.root / "work" / "integration.log"
        log.symlink_to(self.sentinel)
        with mock.patch.object(Path, "unlink"):
            with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
                runner._write_integration_log(log, "c", b"output", returncode=0)
        self.assertEqual(self.sentinel.read_bytes(), b"outside\n")

    def test_a_refused_log_while_a_gate_worktree_is_removed_fails_the_task(self) -> None:
        runner, runtime = self.runner()
        runtime.status, runtime.final_verdict = "pass", "PASS"
        with mock.patch.object(runner, "_cleanup_worktree_on_pass", side_effect=ringer.WorkerLogRefused("symlink")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(asyncio.run(runner._cleanup_gate_worktree(runtime)))
        self.assertEqual((runtime.status, runtime.final_verdict, runtime.setup_error),
                         ("fail", "ERROR", "worker log refused (symlink)"))

    def test_a_refused_log_counts_once_for_the_failure_breaker(self) -> None:
        runner, runtime = self.runner("import os; os.unlink('worker.log'); os.symlink(%r, 'worker.log')"
                                      % str(self.sentinel), failure_breaker=5)
        mismatch = ringer.AttemptModels(reported="a", resolved="b")
        with mock.patch.object(runner, "_attempt_models", return_value=mismatch):
            self.run_task(runner, runtime)
        self.assertEqual((runtime.final_verdict, runtime.setup_error), ("ERROR", "worker log refused (symlink)"))
        self.assertEqual(runner.consecutive_failed_attempts, 1)
        self.assertEqual([row["verdict"] for row in self.rows()], ["ERROR"])
        self.assertEqual([record["verdict"] for record in runtime.attempt_records], ["ERROR"])
        self.assertEqual(self.sentinel.read_bytes(), b"outside\n")

    def test_a_log_write_failure_stops_a_worker_on_a_pty_and_closes_both_handles(self) -> None:
        import pty

        tee = ringer.RingerRunner._tee_stream
        opened: list[int] = []
        procs: list[asyncio.subprocess.Process] = []
        real_open = pty.openpty

        def openpty() -> tuple[int, int]:
            pair = real_open()
            opened.extend((fd, os.fstat(fd).st_rdev) for fd in pair)
            return pair

        async def failing(self: object, proc: asyncio.subprocess.Process, log_fh: object, *args: object, **kwargs: object):
            procs.append(proc)

            class Broken:
                def write(self, _data: bytes) -> None:
                    raise PermissionError(13, "injected")

            await tee(self, proc, Broken(), *args, **kwargs)

        for flood in ("", "x" * 1_000_000):
            with self.subTest(flood=bool(flood)):
                opened.clear()
                procs.clear()
                runner, runtime = self.runner(
                    f"import time; print('x' * {len(flood) or 1}, flush=True); time.sleep(120)", check="touch checked")
                started = time.monotonic()
                with mock.patch.object(pty, "openpty", openpty), \
                        mock.patch.object(ringer.RingerRunner, "_tee_stream", failing):
                    self.run_task(runner, runtime)
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual((runtime.final_verdict, runtime.setup_error),
                                 ("ERROR", "worker log refused (unwritable)"))
                self.assertFalse((runtime.taskdir / "checked").exists())
                self.assertIsNotNone(procs[0].returncode, "the worker is still running")
                self.assertEqual(len(opened), 2)
                for fd, device in opened:
                    with contextlib.suppress(OSError):
                        self.assertNotEqual(os.fstat(fd).st_rdev, device, "a pty handle stayed open")

    def test_a_detached_grandchild_holding_the_pty_does_not_hold_up_the_task(self) -> None:
        pid_file = self.root / "holder.pid"
        runner, runtime = self.runner(
            "import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
            f" start_new_session=True); open({str(pid_file)!r}, 'w').write(str(p.pid)); print('tokens used 12')")
        started = time.monotonic()
        try:
            self.run_task(runner, runtime)
        finally:
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
        # Done with the worker, after at most the reader's 5 s grace; not at the 20 s timeout.
        self.assertLess(time.monotonic() - started, 12)
        self.assertEqual((runtime.final_verdict, runtime.tokens), ("PASS", 12))
        log = runtime.log_path.read_text()
        self.assertIn("\ntokens used 12\n", log)
        self.assertTrue(log.endswith("[ringer.py] attempt 1 exited rc=0\n"))

    def test_the_identity_line_is_written_for_an_honest_failure(self) -> None:
        runner, runtime = self.runner("print('model: other')", model="expected", check="echo 'FAIL: no'; exit 1")
        self.run_task(runner, runtime)
        row, = self.rows()
        self.assertEqual((row["verdict"], row["reported_model"], row["expected_model"]), ("FAIL", "other", "expected"))
        self.assertEqual(runtime.log_path.read_text().count("identity: harness reported other"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
