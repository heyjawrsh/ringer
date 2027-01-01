#!/usr/bin/env python3
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from ringer import PersistentHudServer, WORKER_LOG_TAIL_BYTES  # noqa: E402


class PersistentHudServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_env = os.environ.copy()
        self.addCleanup(self.restore_env)
        self.root = Path(self.tmp.name)
        os.environ["HOME"] = str(self.root / "home")
        os.environ["RINGER_HOME"] = str(self.root / "ringer-home")
        self.state_dir = self.root / "state"
        self.ringer_home = Path(os.environ["RINGER_HOME"])
        self.runs_dir = self.state_dir / "runs"
        self.artifacts_dir = self.state_dir / "artifacts"
        self.workdir = self.root / "work"
        self.runs_dir.mkdir(parents=True)
        self.artifacts_dir.mkdir(parents=True)
        self.workdir.mkdir(parents=True)
        self.ringside_stub = self.root / "ringside.html"
        self.ringside_stub.write_text("<!doctype html><main>stub ringside page</main>\n", encoding="utf-8")
        patcher = mock.patch.object(ringer, "RINGSIDE_HTML_PATH", self.ringside_stub)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seed_state()

    def restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self.old_env)

    def write_run(self, run_id: str, data: dict[str, object], mtime: float) -> None:
        path = self.runs_dir / f"{run_id}.json"
        path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.utime(path, (mtime, mtime))

    def seed_state(self) -> None:
        taskdir = self.workdir / "alpha"
        taskdir.mkdir(parents=True)
        self.log_tail = "T" * WORKER_LOG_TAIL_BYTES
        log_path = taskdir / "worker.log"
        log_path.write_bytes(b"old-prefix\n" + self.log_tail.encode("utf-8"))
        self.log_path = log_path

        live_run = {
            "run_id": "live-run",
            "run_name": "Live Run",
            "state": "live",
            "started_at": "2026-07-05T12:00:00+00:00",
            "tasks": [
                {
                    "key": "alpha",
                    "status": "running",
                    "taskdir": str(taskdir),
                    "log_path": str(log_path),
                }
            ],
        }
        finished_run = {
            "run_id": "finished-run",
            "run_name": "Finished Run",
            "state": "finished",
            "finished": True,
            "started_at": "2026-07-05T11:00:00+00:00",
            "tasks": [],
        }
        self.write_run("finished-run", finished_run, 1000.0)
        self.write_run("live-run", live_run, 2000.0)

        active = {
            "live-run": {
                "pid": os.getpid(),
                "identity": "test-agent",
                "run_name": "Live Run",
                "workdir": str(self.workdir),
                "started_at": "2026-07-05T12:00:00+00:00",
            }
        }
        self.ringer_home.mkdir(parents=True)
        (self.ringer_home / "active-runs.json").write_text(
            json.dumps(active, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        library = {
            "artifacts": {
                "Live Run": {
                    "current_run_id": "live-run",
                    "live_path": str(self.artifacts_dir / "live.html"),
                    "state": "live",
                    "versions": [],
                }
            }
        }
        (self.artifacts_dir / "library.json").write_text(
            json.dumps(library, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        (self.artifacts_dir / "live.html").write_text("<h1>Live artifact</h1>\n", encoding="utf-8")

    def start_server(self) -> tuple[PersistentHudServer, int]:
        server = PersistentHudServer(self.state_dir, preferred_port=0, open_viewer=False)
        port = server.start()
        self.addCleanup(server.stop)
        return server, port

    def test_hud_serves_runs_library_artifacts_logs_and_ringside_page(self) -> None:
        server, port = self.start_server()
        auth = {ringer.RINGSIDE_TOKEN_HEADER: server.access.token}
        base = f"http://127.0.0.1:{port}"

        with urlopen(Request(f"{base}/", headers=auth), timeout=5) as response:
            self.assertEqual(200, response.status)
            self.assertEqual("text/html; charset=utf-8", response.headers["Content-Type"])
            self.assertIn("stub ringside page", response.read().decode("utf-8"))

        with urlopen(Request(f"{base}/api/runs", headers=auth), timeout=5) as response:
            self.assertEqual(200, response.status)
            self.assertEqual("application/json; charset=utf-8", response.headers["Content-Type"])
            self.assertEqual("no-store", response.headers["Cache-Control"])
            runs_body = json.loads(response.read().decode("utf-8"))
        self.assertEqual(["live-run", "finished-run"], [item["run_id"] for item in runs_body["runs"]])
        self.assertEqual(os.getpid(), runs_body["active"]["live-run"]["pid"])

        with urlopen(Request(f"{base}/api/library", headers=auth), timeout=5) as response:
            self.assertEqual(200, response.status)
            self.assertEqual("no-store", response.headers["Cache-Control"])
            library_body = json.loads(response.read().decode("utf-8"))
        self.assertEqual("live", library_body["artifacts"]["Live Run"]["state"])

        with urlopen(Request(f"{base}/artifacts/live.html", headers=auth), timeout=5) as response:
            self.assertEqual(200, response.status)
            self.assertEqual("text/html; charset=utf-8", response.headers["Content-Type"])
            self.assertEqual("no-store", response.headers["Cache-Control"])
            self.assertIn(b"Live artifact", response.read())

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/artifacts/%2e%2e/runs/live-run.json", headers=auth)
        escape_response = conn.getresponse()
        self.assertEqual(404, escape_response.status)
        escape_response.read()

        with urlopen(Request(f"{base}/logs/live-run/alpha", headers=auth), timeout=5) as response:
            self.assertEqual(200, response.status)
            self.assertEqual("text/plain; charset=utf-8", response.headers["Content-Type"])
            self.assertEqual("no-store", response.headers["Cache-Control"])
            log_body = response.read().decode("utf-8")
        self.assertEqual(self.log_tail, log_body)
        self.assertNotIn("old-prefix", log_body)

        conn.request("GET", "/logs/live-run/unknown", headers=auth)
        unknown_task = conn.getresponse()
        self.assertEqual(404, unknown_task.status)
        unknown_task.read()

        conn.request("GET", "/logs/unknown-run/alpha", headers=auth)
        unknown_run = conn.getresponse()
        self.assertEqual(404, unknown_run.status)
        unknown_run.read()

    def test_open_folder_reads_the_run_from_the_query_string(self) -> None:
        """The run id has to survive the URL.

        The handler matched this route with startswith() and then parsed the
        query out of a path that had already been stripped of it, so `run`
        arrived empty on every request and the endpoint opened the shared
        deliverables root instead of the run that was asked for.
        """
        run_id = "demo-run-20260101T000000Z-p1"
        run_dir = self.artifacts_dir / "deliverables" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "result.txt").write_text("hello\n", encoding="utf-8")

        opened: list[str] = []

        class FakePopen:
            def __init__(self, args, **kwargs):
                opened.append(str(args[-1]))

        server, port = self.start_server()
        origin = f"http://127.0.0.1:{port}"
        request = Request(
            f"{origin}/api/open-folder?artifact=demo&run={run_id}",
            headers={ringer.RINGSIDE_TOKEN_HEADER: server.access.token, "Origin": origin},
            method="POST",
        )
        with mock.patch.object(ringer.subprocess, "Popen", FakePopen), \
                mock.patch.object(ringer.sys, "platform", "darwin"):
            with urlopen(request, timeout=5) as response:
                self.assertEqual(204, response.status)

        self.assertEqual(
            [str(run_dir.resolve())],
            opened,
            "The endpoint must open the run named in the query. Opening the "
            "shared deliverables root instead means the query never reached "
            "the handler.",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
