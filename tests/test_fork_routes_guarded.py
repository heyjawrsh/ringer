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
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from html.parser import HTMLParser
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from tests import test_hud_origin as shared  # noqa: E402

HOST = ("Host", "127.0.0.1:8700")
KINDS = ("symlink", "hardlink", "fifo", "socket")
SECRET = b"text that stays outside\n"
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


class Tags(HTMLParser):
    """Every tag and attribute a browser would see."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.seen.append((tag, dict(attrs)))

    handle_startendtag = handle_starttag


class ProjectPageEscapingTests(unittest.TestCase):
    def test_worker_text_reaches_ringers_pages_only_escaped(self) -> None:
        hostile = "</title></style></pre><script>alert(1)</script><img src=x onerror=alert(1)>\"'><a href='javascript:1'>"

        def poison(value: object, key: str = "") -> object:
            if isinstance(value, dict):
                return {k: poison(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [poison(v, key) for v in value]
            return hostile if isinstance(value, str) and key not in ("status", "state", "path", "taskdir", "log_path") else value

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            work = root / "work" / "task"
            work.mkdir(parents=True)
            (work / "worker.log").write_text(hostile)
            (work / "report.md").write_text(hostile)
            stored = root / "artifacts" / "deliverables" / "run" / "task" / "out.md"
            stored.parent.mkdir(parents=True)
            stored.write_text(hostile)
            tasks = [poison({
                "key": "t", "status": status, "verdict": "x", "engine": "e", "model": "m", "spec": "s", "check": "c",
                "verified": "v", "activity": "a", "log_tail": ["l"], "check_output_tail": "tail", "setup_error": "e",
                "questions": "q", "deliverable_notes": ["n"], "elapsed_s": 1, "attempts": 1, "tokens": 1,
                "taskdir": str(work), "log_path": str(work / "worker.log"),
                "deliverables": [{"name": "n", "path": str(stored), "bytes": 1}],
            }) for status in ("pass", "fail", "running", "retrying", "queued")]
            state = {"run_id": "run", "run_name": hostile, "identity": hostile, "elapsed_s": 1,
                     "max_parallel": 1, "tasks": tasks, "totals": {}}
            renderer = ringer.ArtifactRenderer(root / "artifacts" / "index.html")
            pages = [
                renderer.render_final_report_html(state, page_path=root / "artifacts" / "versions" / "p" / "r" / "x.html"),
                ringer.render_status_html(state, renderer, page_path=root / "artifacts" / "live" / "p" / "r.html"),
                *(path.read_text() for path in (root / "artifacts" / "view").rglob("*.html")),
            ]
            self.assertGreaterEqual(len(pages), 4)
            for page in pages:
                # The page also forbids scripts itself, before anything a worker wrote.
                self.assertLess(page.index(ringer.CSP_META_TAG), page.index("<title>"))
                self.assertIn("&lt;script&gt;", page)
                tags = Tags()
                tags.feed(page)
                for tag, attrs in tags.seen:
                    self.assertNotIn(tag, ("script", "iframe", "object", "embed", "base", "form"))
                    self.assertFalse([name for name in attrs if name.startswith("on")], (tag, attrs))
                    self.assertFalse(str(attrs.get("href") or "").strip().lower().startswith("javascript:"))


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
class HostileWorkerCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        home = mock.patch.dict(os.environ, {"RINGER_HOME": str(self.root / "ringer-home")})
        home.start()
        self.addCleanup(home.stop)
        # Opening a planted FIFO waits forever where a guard is missing: fail instead.
        def too_long(*_args: object) -> None:
            raise AssertionError("a planted file held the host up")

        previous = signal.signal(signal.SIGALRM, too_long)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        self.addCleanup(signal.alarm, 0)
        signal.alarm(60)
        self.sentinel = self.root / "sentinel"
        self.sentinel.write_bytes(SECRET)

    def runner(self, worker: str = "pass", *, timeout_s: int = 20, model: str = "", make_taskdir: bool = True,
               artifact: bool = False, **extra: object):
        config = [
            f'state_dir = {json.dumps(str(self.root / "state"))}',
            '[eval]', 'backend = "jsonl"', f'jsonl_path = {json.dumps(str(self.root / "eval.jsonl"))}',
            '[artifact]', f'enabled = {str(artifact).lower()}',
            '[engines.script]', f"bin = {json.dumps(sys.executable)}",
            f'args_template = ["-c", {json.dumps(worker)}, "{{spec}}"]',
            'sandbox_args = []', 'full_access_args = []',
        ]
        if model:
            config += [f'model_default = "{model}"', "model_report_regex = 'model: (\\S+)'"]
        (self.root / "config.toml").write_text("\n".join(config), encoding="utf-8")
        task = {"key": "task", "engine": "script", "spec": "s", "timeout_s": timeout_s,
                "max_attempts": extra.pop("max_attempts", 1), "check": extra.pop("check", "true")}
        if "expect_files" in extra:
            task["expect_files"] = extra.pop("expect_files")
        manifest = {"run_name": "fork-logs", "workdir": str(self.root / "work"), "tasks": [task], **extra}
        runner = ringer.RingerRunner(
            ringer.Manifest.from_obj(manifest), ringer.AppConfig.load(self.root / "config.toml"),
            "fork-logs-test", dashboard_enabled=False)
        self.addCleanup(runner.logger.close)
        runtime, = runner.runtimes
        if make_taskdir:
            runtime.taskdir.mkdir(parents=True, exist_ok=True)
        return runner, runtime

    def rows(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in (self.root / "eval.jsonl").read_text().splitlines()]

    def run_task(self, runner: ringer.RingerRunner, runtime: ringer.TaskRuntime) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            asyncio.run(asyncio.wait_for(runner._run_task(runtime), 40))

    def plant(self, kind: str, path: Path) -> None:
        """Put something other than a plain file of the worker's own at path."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(path):
            path.unlink()
        if kind == "symlink":
            path.symlink_to(self.sentinel)
        elif kind == "hardlink":
            os.link(self.sentinel, path)
        elif kind == "fifo":
            os.mkfifo(path)
        else:
            # A relative bind: the full path is too long for a socket address.
            subprocess.run([sys.executable, "-c", "import socket, sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])",
                            path.name], cwd=path.parent, check=True)

    def assert_outside_untouched(self) -> None:
        self.assertEqual(self.sentinel.read_bytes(), SECRET)

    def assert_secret_nowhere(self, *folders: Path) -> None:
        for folder in folders:
            for path in folder.rglob("*"):
                if path.is_file() and not path.is_symlink() and not path.samefile(self.sentinel):
                    self.assertNotIn(SECRET.strip(), path.read_bytes(), path)

    def hostile_run(self, plant: str, *, worktrees: bool = False, **extra: object) -> tuple[int, str]:
        """Run a worker that plants, through the real run, and check nothing outside was touched.

        plant is the worker's Python, with work, outside and put(kind, path) at hand.
        """
        for name in ("work", "state", "repo", "outside"):
            shutil.rmtree(self.root / name, ignore_errors=True)
        outside = self.root / "outside"
        outside.mkdir()
        for name in ("secret", "integration.log", "worker.log", "task.worker.log", "report.md", "pilot.decision"):
            (outside / name).write_bytes(SECRET)
        before = {path.name: path.read_bytes() for path in outside.iterdir()}
        worker = (
            "import os, socket, sys\n"
            f"work, outside = {str(self.root / 'work')!r}, {str(outside)!r}\n"
            "def put(kind, path):\n"
            "    path = os.path.abspath(path)\n"
            "    os.makedirs(os.path.dirname(path), exist_ok=True)\n"
            "    if os.path.lexists(path): os.unlink(path)\n"
            "    os.chdir(os.path.dirname(path)); name = os.path.basename(path)\n"
            "    if kind == 'symlink': os.symlink(outside + '/secret', name)\n"
            "    elif kind == 'hardlink': os.link(outside + '/secret', name)\n"
            "    elif kind == 'fifo': os.mkfifo(name)\n"
            "    else: socket.socket(socket.AF_UNIX).bind(name)\n"
            "def swap(folder):\n"
            "    os.rename(folder, folder + '.moved'); os.symlink(outside, folder)\n"
            "open('done.txt', 'w').write('done\\n'); print('tokens used 5', flush=True)\n"
        ) + plant
        if worktrees:
            repo = self.root / "repo"
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo)]
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "x"], check=True)
            extra.update(worktrees=True, repo=str(repo))
        runner, _ = self.runner(worker, make_taskdir=False, **extra)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = asyncio.run(runner.run())
        self.assertIn(code, (0, 1))
        self.assertEqual({path.name: path.read_bytes() for path in outside.iterdir()}, before)
        for folder in (self.root / "work", self.root / "state"):
            for path in folder.rglob("*"):
                if path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1:
                    self.assertNotIn(SECRET.strip(), path.read_bytes(), path)
        self.assertNotIn(SECRET.decode().strip(), out.getvalue() + err.getvalue())
        self.last = runner
        return code, out.getvalue() + err.getvalue()


class ForkLogTests(HostileWorkerCase):
    def test_runs_that_plant_host_files_end_and_touch_nothing_outside(self) -> None:
        for kind in KINDS:
            with self.subTest(planted=kind):
                code, said = self.hostile_run(
                    f"[put({kind!r}, p) for p in (work + '/RUN_REPORT.md', work + '/logs/integration.log',"
                    " work + '/task/QUESTIONS.md')]",
                    questions_file="QUESTIONS.md", expect_files=["done.txt"], integration_check="echo integrated")
                self.assertEqual(code, 0, said)
                self.assertIn("QUESTIONS.md was not read: refused", (self.root / "work" / "RUN_REPORT.md").read_text())
                self.assertIn("integrated", (self.root / "work" / "logs" / "integration.log").read_text())

    def test_an_integration_command_that_plants_its_own_log_ends_the_run(self) -> None:
        log = "logs/integration.log"
        commands = {
            "symlink": f"ln -s ../../outside/secret {log}", "hardlink": f"ln ../outside/secret {log}",
            "fifo": f"mkfifo {log}", "socket": f"cd logs && {sys.executable} -c "
            "\"import socket; socket.socket(socket.AF_UNIX).bind('integration.log')\"",
        }
        for kind, command in commands.items():
            with self.subTest(planted=kind):
                code, said = self.hostile_run("", integration_check=f"mkdir -p logs; {command} && echo planted")
                self.assertEqual(code, 0, said)
                self.assertIn("\nplanted\n", (self.root / "work" / log).read_text())

    def test_a_logs_folder_swapped_for_a_link_fails_the_run_and_deletes_nothing(self) -> None:
        for worktrees in (False, True):
            with self.subTest(worktrees=worktrees):
                code, said = self.hostile_run(
                    "os.makedirs(work + '/logs', exist_ok=True); swap(work + '/logs')",
                    worktrees=worktrees, integration_check="echo integrated")
                self.assertEqual(code, 1, said)
                self.assertIn("log refused (", said)

    def test_a_control_folder_swapped_for_a_link_approves_nothing(self) -> None:
        runner, _ = self.runner(pilot="task", pilot_wait_s=1)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "pilot.decision").write_text('{"decision": "approve"}')
        (self.root / "work" / "control").symlink_to(outside)
        said = io.StringIO()
        with contextlib.redirect_stderr(said), contextlib.redirect_stdout(said):
            self.assertEqual(asyncio.run(runner.run()), 1)
        self.assertIn("Pilot review timed out", said.getvalue())
        # Not even looked at, so there is nothing to refuse.
        self.assertNotIn("pilot decision file was not read", said.getvalue())
        self.assertEqual((outside / "pilot.decision").read_text(), '{"decision": "approve"}')

    def test_run_report_and_foundation_patch_replace_what_was_planted(self) -> None:
        runner, runtime = self.runner()
        report = self.root / "work" / "RUN_REPORT.md"
        for kind in KINDS:
            with self.subTest(planted=kind):
                self.plant(kind, report)
                runner._write_run_report()
                self.assertTrue(report.read_text().startswith("# Run report"))
                self.assert_outside_untouched()
        patch = self.root / "work" / "foundation.patch"
        subprocess.run(["git", "init", "-q", str(runtime.taskdir)], check=True)
        (runtime.taskdir / "new.txt").write_text("new\n")
        for kind in KINDS:
            with self.subTest(planted=kind):
                self.plant(kind, patch)
                self.assertEqual(asyncio.run(runner._export_foundation_patch(runtime)), (True, None))
                self.assertIn(b"new.txt", patch.read_bytes())
                self.assert_outside_untouched()

    def test_links_planted_by_an_earlier_run_are_not_followed_when_the_next_one_starts(self) -> None:
        work = self.root / "work"
        for name in ("foundation.patch", "logs/integration.log"):
            self.plant("symlink", work / name)
        runner, runtime = self.runner(integration_check="echo ran")
        runtime.status = "pass"
        self.assertEqual(
            [runner.foundation_patch_path, runner.integration_log_path],
            [work / "foundation.patch", work / "logs" / "integration.log"])
        ringer.replace_worker_file(runner.foundation_patch_path, b"patch", runner.workdir_root)
        asyncio.run(runner._run_integration_check())
        self.assert_outside_untouched()

    def test_a_refused_run_report_or_patch_is_reported_and_does_not_crash_the_run(self) -> None:
        runner, runtime = self.runner("print('hi')", questions_file="QUESTIONS.md")
        (self.root / "work" / "RUN_REPORT.md").mkdir()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(asyncio.run(runner.run()), 0)
        self.assertIn("run report was not written (unwritable)", stderr.getvalue())
        state, = (self.root / "state" / "runs").glob("*.json")
        self.assertEqual(json.loads(state.read_text())["tasks"][0]["status"], "pass")
        subprocess.run(["git", "init", "-q", str(runtime.taskdir)], check=True)
        (self.root / "work" / "foundation.patch").mkdir()
        exported, error = asyncio.run(runner._export_foundation_patch(runtime))
        self.assertFalse(exported)
        self.assertIn("foundation patch was not written", error)

    def test_a_host_file_is_not_written_through_a_folder_swapped_for_a_link(self) -> None:
        runner, _ = self.runner()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "integration.log").write_bytes(SECRET)
        (self.root / "work" / "logs").symlink_to(outside)
        with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
            runner._write_integration_log(runner.integration_log_path, "c", b"o", returncode=0)
        self.assertEqual((outside / "integration.log").read_bytes(), SECRET)

    def test_planted_questions_are_not_read_and_the_run_report_says_so(self) -> None:
        runner, runtime = self.runner(questions_file="QUESTIONS.md")
        for kind in KINDS:
            with self.subTest(planted=kind):
                self.plant(kind, runtime.taskdir / "QUESTIONS.md")
                runner._harvest_questions(runtime)
                runner._write_run_report()
                report = (self.root / "work" / "RUN_REPORT.md").read_text()
                self.assertIn("QUESTIONS.md was not read: refused", report)
                self.assert_secret_nowhere(self.root / "work", self.root / "state")
                self.assert_outside_untouched()
        (runtime.taskdir / "QUESTIONS.md").unlink()
        (runtime.taskdir / "QUESTIONS.md").write_text("which one?\n")
        runner._harvest_questions(runtime)
        self.assertEqual(runtime.questions, "which one?\n")

    def test_a_planted_pilot_decision_is_not_read_or_written_through(self) -> None:
        self.sentinel.write_text('{"decision": "approve"}')
        runner, _ = self.runner(pilot_wait_s=1)
        with mock.patch.object(ringer.time, "monotonic", side_effect=iter(range(1, 10**6, 100))):
            for kind in KINDS:
                with self.subTest(planted=kind):
                    self.plant(kind, self.root / "work" / "control" / "pilot.decision")
                    said = io.StringIO()
                    with contextlib.redirect_stderr(said):
                        self.assertEqual(asyncio.run(runner._wait_for_pilot_decision()), ("timeout", None))
                    self.assertEqual(said.getvalue(), "")
        decision = self.root / "swapped"
        decision.symlink_to(self.root / "work")
        run = self.root / "state" / "runs" / "r.json"
        run.parent.mkdir(parents=True)
        run.write_text(json.dumps({"pilot": {"status": "awaiting", "decision_file": str(decision / "pilot.decision")}}))
        with self.assertRaisesRegex(ringer.PilotDecisionError, "folder is a link"):
            ringer.record_pilot_decision(self.root / "state", "r", "approve")
        self.assertFalse((self.root / "work" / "pilot.decision").exists())

    def test_rerun_replaces_a_planted_repair_manifest(self) -> None:
        manifest = self.root / "work" / "ringer.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"run_name": "r", "workdir": str(self.root / "work"), "tasks": [
            {"key": "task", "spec": "s", "check": "true"}]}))
        runner, _ = self.runner()
        state = {"run_id": "x", "run_name": "r", "tasks": [{"key": "task", "status": "fail"}]}
        target = manifest.with_name("ringer-repair.json")
        for kind in KINDS:
            with self.subTest(planted=kind):
                self.plant(kind, target)
                with mock.patch.object(ringer, "load_rerun_state", return_value=(state, "x")), \
                        contextlib.redirect_stdout(io.StringIO()):
                    ringer.rerun_manifest(manifest, config=runner.config, run_id=None, output_path=None, with_context=False)
                self.assertIn('"x-rerun-source-run-id": "x"', target.read_text())
                self.assert_outside_untouched()

    def test_questions_failure_line_is_not_written_through_a_planted_log(self) -> None:
        runner, runtime = self.runner(questions_file="QUESTIONS.md")
        (runtime.taskdir / "QUESTIONS.md").mkdir()
        runtime.log_path.symlink_to(self.sentinel)
        with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
            runner._harvest_questions(runtime)
        self.assertEqual(self.sentinel.read_bytes(), SECRET)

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
                self.assertEqual(self.sentinel.read_bytes(), SECRET)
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

    def test_an_integration_log_planted_again_after_the_delete_is_refused(self) -> None:
        runner, _ = self.runner()
        for kind in KINDS:
            with self.subTest(planted=kind):
                self.plant(kind, runner.integration_log_path)
                with mock.patch.object(ringer.os, "unlink"):
                    with self.assertRaises(ringer.WorkerLogRefused):
                        runner._write_integration_log(runner.integration_log_path, "c", b"output", returncode=0)
                self.assert_outside_untouched()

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
        self.assertEqual(self.sentinel.read_bytes(), SECRET)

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

    def test_planted_git_files_are_not_followed(self) -> None:
        workdir = self.root / "work"
        workdir.mkdir()
        outside_git = self.root / "outside-git"
        outside_git.write_text(f"gitdir: {self.root}/main/.git/worktrees/x\n")
        for link in (Path.symlink_to, Path.hardlink_to):
            with self.subTest(git=link.__name__):
                link(workdir / ".git", outside_git)
                ringer.project_root_for.cache_clear()
                self.assertEqual(ringer.project_root_for(str(workdir)), str(workdir))
                (workdir / ".git").unlink()
        (workdir / ".git").write_text("gitdir: fake\n")
        secret = self.root / "secret-commondir"
        secret.write_text("../../elsewhere/.git\n")
        commondir = workdir / "fake" / "commondir"
        for kind in KINDS:
            with self.subTest(commondir=kind):
                self.plant(kind, commondir)
                if kind in ("symlink", "hardlink"):
                    commondir.unlink()
                    (commondir.symlink_to if kind == "symlink" else lambda target: os.link(target, commondir))(secret)
                ringer.project_root_for.cache_clear()
                # A FIFO here used to hang every /api/runs answer.
                found: list[str | None] = []
                reader = threading.Thread(target=lambda: found.append(ringer.project_root_for(str(workdir))), daemon=True)
                reader.start()
                reader.join(5)
                self.assertEqual(found, [str(workdir)])

    def test_a_worker_log_is_neither_written_nor_read_through_a_linked_folder(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "worker.log").write_bytes(SECRET)
        log = self.root / "task" / "worker.log"
        log.parent.symlink_to(outside)
        with self.assertRaisesRegex(ringer.WorkerLogRefused, "^symlink$"):
            ringer.append_worker_log(log, "more\n")
        self.assertEqual(ringer.tail_file_text(log, 100), "")
        self.assertEqual((outside / "worker.log").read_bytes(), SECRET)


if __name__ == "__main__":
    unittest.main(verbosity=2)
