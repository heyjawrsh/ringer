#!/usr/bin/env python3
"""Per-start token auth on both local servers, and how the CLI signs a browser in."""

import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from tests.test_hud_origin import InMemoryServersCase, isolate_home  # noqa: E402
from tests.test_hud_single_tab import config as hud_config  # noqa: E402

POSIX = hasattr(os, "getuid")
PORT = 8799


class TokenRouteTests(InMemoryServersCase):
    def host(self, server):
        return ("Host", f"127.0.0.1:{server.port}")

    def session(self, server, code):
        body = json.dumps({"code": code}).encode()
        return self.request(server, "POST", "/api/session", [self.host(server)], body)

    def test_data_routes_refuse_a_missing_or_wrong_token(self):
        for server, data in self.servers:
            paths = [data, "/artifacts/page.html", "/logs/run/task"]
            if isinstance(server, ringer.PersistentHudServer):
                paths += ["/api/library", "/api/models", "/api/viewer-ping", "/api/viewer-status"]
            for path in paths:
                for extra in ([], [(ringer.RINGSIDE_TOKEN_HEADER, "wrong")]):
                    with self.subTest(server=type(server).__name__, path=path, extra=extra):
                        status, body = self.request(server, "GET", path, [self.host(server)] + extra)
                        self.assertEqual(status, 401)
                        self.assertEqual(body, ringer.RINGSIDE_SIGNED_OUT.encode())
        hud = self.servers[0][0]
        for path in ("/api/launch", "/api/open-folder?run=run"):
            with self.subTest(path=path):
                headers = [self.host(hud), ("Origin", f"http://127.0.0.1:{hud.port}")]
                self.assertEqual(self.request(hud, "POST", path, headers)[0], 401)

    def test_page_assets_and_health_check_need_no_token(self):
        for server, _ in self.servers:
            for path in ("/", "/ringside-session.js"):
                with self.subTest(server=type(server).__name__, path=path):
                    self.assertEqual(self.request(server, "GET", path, [self.host(server)])[0], 200)
        hud = self.servers[0][0]
        status, body = self.request(hud, "GET", "/healthz", [self.host(hud)])
        self.assertEqual((status, json.loads(body)), (200, {"service": "ringside"}))

    def test_a_valid_token_does_not_bypass_the_host_check(self):
        for server, data in self.servers:
            headers = [("Host", f"evil.example:{server.port}"), self.token(server)]
            self.assert_refused(server, "GET", data, headers)

    def test_launch_code_signs_in_exactly_once(self):
        hud = self.servers[0][0]
        status, body = self.request(hud, "POST", "/api/launch", [self.host(hud), self.token(hud)])
        self.assertEqual(status, 200)
        code = json.loads(body)["code"]
        dashboard = self.servers[1][0]
        for server, launch in ((hud, code), (dashboard, dashboard.access.mint_launch_code())):
            with self.subTest(server=type(server).__name__):
                status, body = self.session(server, launch)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {
                    "token": server.access.token, "artifact_key": server.access.artifact_key})
                self.assertEqual(self.session(server, launch)[0], 403)

    def test_session_refuses_a_cross_site_origin_without_spending_the_code(self):
        for server, _ in self.servers:
            code = server.access.mint_launch_code()
            body = json.dumps({"code": code}).encode()
            for extra in (("Origin", "http://evil.example"), ("Sec-Fetch-Site", "cross-site")):
                with self.subTest(server=type(server).__name__, extra=extra):
                    status, response = self.request(server, "POST", "/api/session", [self.host(server), extra], body)
                    self.assertEqual((status, response), (403, b"forbidden"))
            # The same code still signs a same-origin tab in, so the refusals above were the Origin check.
            own = [self.host(server), ("Origin", f"http://127.0.0.1:{server.port}")]
            self.assertEqual(self.request(server, "POST", "/api/session", own, body)[0], 200)

    def test_launch_code_expires(self):
        hud = self.servers[0][0]
        with mock.patch.object(ringer.time, "monotonic", return_value=1000.0):
            code = hud.access.mint_launch_code()
        with mock.patch.object(ringer.time, "monotonic", return_value=1000.0 + ringer.LAUNCH_CODE_SECONDS):
            self.assertEqual(self.session(hud, code)[0], 403)

    def test_session_refuses_malformed_bodies(self):
        hud = self.servers[0][0]
        for body, status in ((b"", 400), (b"x" * (ringer.SESSION_BODY_LIMIT + 1), 400),
                             (b"not json", 403), (b"[1]", 403), (b'{"code": 7}', 403)):
            with self.subTest(body=body[:20]):
                self.assertEqual(self.request(hud, "POST", "/api/session", [self.host(hud)], body)[0], status)

    def test_keyed_path_serves_only_artifacts_with_the_right_key(self):
        for server, data in self.servers:
            key = server.access.artifact_key
            with self.subTest(server=type(server).__name__):
                status, body = self.request(server, "GET", f"/k/{key}/artifacts/page.html", [self.host(server)])
                self.assertEqual((status, body), (200, b"private-artifact"))
                self.assert_refused(server, "GET", "/k/wrong/artifacts/page.html", [self.host(server)], 401)
                self.assert_refused(server, "GET", f"/k/{server.access.token}/artifacts/page.html",
                                    [self.host(server)], 401)
                for path in (data, "/artifacts/../runs/run.json", "/logs/run/task"):
                    self.assert_refused(server, "GET", f"/k/{key}{path}", [self.host(server)], 404)

    def test_native_origins_get_a_preflight_that_allows_the_token_header(self):
        for server, data in self.servers:
            for origin in sorted(ringer.HUD_NATIVE_ORIGINS):
                with self.subTest(server=type(server).__name__, origin=origin):
                    head, _ = self.exchange(server, "OPTIONS", data, [self.host(server), ("Origin", origin)])
                    lines = head.decode().split("\r\n")
                    self.assertIn("204", lines[0])
                    self.assertIn(f"Access-Control-Allow-Origin: {origin}", lines)
                    self.assertIn(f"Access-Control-Allow-Headers: {ringer.RINGSIDE_TOKEN_HEADER}", lines)
                    self.assertIn("Access-Control-Allow-Methods: GET, POST", lines)

    def test_an_app_without_the_token_command_is_told_to_update(self):
        hud = self.servers[0][0]
        native = [self.host(hud), ("Origin", "tauri://localhost")]
        status, body = self.request(hud, "GET", "/api/models", native)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["error"], ringer.RINGSIDE_OLD_APP_MESSAGE)
        self.assertEqual(self.request(hud, "GET", "/api/runs", native)[0], 401)
        self.assertEqual(self.request(hud, "GET", "/api/models", native + [
            (ringer.RINGSIDE_TOKEN_HEADER, "stale")])[0], 401)

    def test_open_folder_opens_only_a_real_run_folder(self):
        hud = self.servers[0][0]
        (self.deliverables / "file-run").write_text("not a folder")
        (self.deliverables / "real").mkdir()
        if POSIX:
            (self.deliverables / "linked").symlink_to(self.deliverables / "real", target_is_directory=True)
        own = [self.host(hud), ("Origin", f"http://127.0.0.1:{hud.port}"), self.token(hud)]
        with mock.patch.object(ringer.sys, "platform", "darwin"), mock.patch.object(ringer.subprocess, "Popen") as popen:
            for query in ("", "?run=", "?run=missing", "?run=file-run", "?run=linked", "?run=.."):
                with self.subTest(query=query):
                    self.assertEqual(self.request(hud, "POST", "/api/open-folder" + query, own)[0], 404)
            popen.assert_not_called()


@unittest.skipUnless(POSIX, "owner and mode checks are POSIX-only")
class TokenFileTests(InMemoryServersCase):
    def setUp(self):
        super().setUp()
        self.hud = self.servers[0][0]
        self.path = ringer.hud_token_path(self.hud.port)

    def test_start_writes_a_private_token_file_that_stop_removes(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(ringer.read_hud_token(self.hud.port), self.hud.access.token)
        self.hud.stop()
        self.assertFalse(self.path.exists())

    def test_stop_never_removes_another_huds_token_file(self):
        ringer.write_private_file(self.path, "another-hud")
        self.hud.stop()
        self.assertEqual(ringer.read_hud_token(self.hud.port), "another-hud")

    def test_token_is_read_only_from_a_regular_file_this_account_owns(self):
        port = self.hud.port
        with mock.patch.object(ringer.os, "getuid", return_value=os.getuid() + 1):
            self.assertIsNone(ringer.read_hud_token(port))
        target = self.root / "elsewhere"
        self.path.rename(target)
        self.path.symlink_to(target)
        self.assertIsNone(ringer.read_hud_token(port))
        self.path.unlink()
        self.path.mkdir()
        self.assertIsNone(ringer.read_hud_token(port))


class TokenFileFallbackTests(unittest.TestCase):
    """The token read for an os.open that cannot refuse links, forced on so it runs on every OS."""

    def setUp(self):
        patcher = mock.patch.object(ringer, "NOFOLLOW_OPENS", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        home = mock.patch.dict(os.environ, {"RINGER_HOME": str(self.root)})
        home.start()
        self.addCleanup(home.stop)
        self.path = ringer.hud_token_path(PORT)
        ringer.write_private_file(self.path, "the-token")

    def test_reads_the_token_from_a_regular_file(self):
        self.assertEqual(ringer.read_hud_token(PORT), "the-token")

    def test_refuses_a_file_swapped_in_between_the_check_and_the_open(self):
        real_open = os.open
        fired = []

        def open_swapping(path, flags, *args, **kwargs):
            if not fired and os.fspath(path) == os.fspath(self.path):
                fired.append(True)
                swapped = self.root / "swapped"
                swapped.write_text("swapped-token", encoding="utf-8")
                os.replace(swapped, self.path)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ringer.os, "open", side_effect=open_swapping):
            self.assertIsNone(ringer.read_hud_token(PORT))
        self.assertEqual(fired, [True])
        self.assertEqual(ringer.read_hud_token(PORT), "swapped-token")

    def test_refuses_a_link_a_directory_and_a_fifo(self):
        target = self.root / "elsewhere"
        self.path.rename(target)
        with self.subTest("link"):
            try:
                self.path.symlink_to(target)
            except OSError as error:  # Windows without Developer Mode or an admin shell
                self.skipTest(f"this account cannot create symlinks: {error}")
            self.assertIsNone(ringer.read_hud_token(PORT))
            self.path.unlink()
        self.path.mkdir()
        self.assertIsNone(ringer.read_hud_token(PORT))
        self.path.rmdir()
        if hasattr(os, "mkfifo"):  # opening a FIFO with no writer would block the read
            os.mkfifo(self.path)
            result = []
            reader = threading.Thread(target=lambda: result.append(ringer.read_hud_token(PORT)), daemon=True)
            reader.start()
            reader.join(timeout=3)
            if reader.is_alive():
                os.close(os.open(self.path, os.O_WRONLY | os.O_NONBLOCK))
            self.assertEqual(result, [None])


class StubHandler(BaseHTTPRequestHandler):
    routes: dict = {}

    def do_GET(self):  # noqa: N802
        status, body = self.routes.get(self.path, (404, b""))
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class CliSignInTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name)
        isolate_home(self, self.state_dir)

    def stub(self, routes):
        handler = type("Routes", (StubHandler,), {"routes": routes})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def start_hud(self):
        server = ringer.PersistentHudServer(self.state_dir, preferred_port=0, open_viewer=False)
        with contextlib.redirect_stdout(io.StringIO()):
            port = server.start()
        self.addCleanup(server.stop)
        return server, port

    def test_hud_is_alive_knows_new_and_older_huds_and_nothing_else(self):
        _server, port = self.start_hud()
        self.assertTrue(ringer.hud_is_alive(port))
        older = self.stub({"/api/runs": (200, b'{"runs": []}')})
        self.assertTrue(ringer.hud_is_alive(older))
        self.assertFalse(ringer.hud_is_alive(self.stub({})))
        self.assertFalse(ringer.hud_is_alive(self.stub({"/healthz": (200, b'{"service": "other"}')})))
        self.assertFalse(ringer.hud_is_alive(self.stub({"/healthz": (500, b""), "/api/runs": (200, b"")})))

    def test_cli_mints_a_launch_code_that_signs_in_once(self):
        server, port = self.start_hud()
        code = ringer.mint_launch_code(port)
        self.assertTrue(server.access.redeem_launch_code(code))
        self.assertFalse(server.access.redeem_launch_code(code))
        self.assertIsNone(ringer.mint_launch_code(self.stub({})))

    def test_terminal_link_carries_a_code_only_on_a_terminal(self):
        url = "http://127.0.0.1:8700"
        for tty, code, expected in ((True, "abc", f"{url}/#launch=abc"), (True, None, url), (False, "abc", url)):
            with self.subTest(tty=tty, code=code):
                stdout = mock.Mock(isatty=mock.Mock(return_value=tty))
                with mock.patch.object(ringer.sys, "stdout", stdout):
                    self.assertEqual(ringer.terminal_link(url, lambda: code), expected)

    def test_open_ringside_signs_in_through_a_private_page_or_falls_back_to_the_url(self):
        with mock.patch.object(ringer, "open_in_browser") as opener:
            ringer.open_ringside(8799)
            opener.assert_called_once_with("http://127.0.0.1:8799")
            opener.reset_mock()
            with mock.patch.object(ringer, "mint_launch_code", return_value="abc"):
                ringer.open_ringside(8799)
        page = ringer.launch_page_path(8799)
        opener.assert_called_once_with(str(page))
        self.assertIn('content="0;url=http://127.0.0.1:8799/#launch=abc"', page.read_text())
        if POSIX:
            self.assertEqual(page.stat().st_mode & 0o777, 0o600)


class DashboardReopenTests(unittest.TestCase):
    def start_dashboard(self, config_path):
        with tempfile.TemporaryDirectory() as temp:
            isolate_home(self, Path(temp))
            state = Path(temp) / "runs" / "run.json"
            dashboard = ringer.Dashboard(state, preferred_port=0, force_browser=True,
                                         open_viewer=False, config_path=config_path)

            def transport(address, handler):
                return mock.Mock(server_address=(address[0], 8787), RequestHandlerClass=handler)

            output = io.StringIO()
            with mock.patch.object(ringer, "ReusableThreadingHTTPServer", side_effect=transport), \
                    contextlib.redirect_stdout(output):
                dashboard.start()
            dashboard.stop()
        return output.getvalue()

    def test_a_browser_run_says_how_to_reopen_it_after_its_tab_closes(self):
        for config_path, command in ((None, "./ringer.py hud"),
                                     (Path("my config.toml"), "./ringer.py --config 'my config.toml' hud")):
            with self.subTest(config_path=config_path):
                self.assertIn(f"Open this run in Ringside: {command}\n", self.start_dashboard(config_path))

    def test_a_run_hands_its_config_to_the_dashboard(self):
        from tests.test_model_log import ModelLogTests

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = ringer.dataclass_replace(ModelLogTests.config(None, root), path=root / "run.toml")
            manifest = ringer.Manifest.from_obj({
                "run_name": "reopen", "workdir": str(root / "work"), "tasks": [ModelLogTests.task_obj(None)],
            })
            runner = ringer.RingerRunner(manifest, config=config, identity="tester",
                                         dashboard_enabled=True, force_browser=True)
        self.assertEqual(runner.dashboard.config_path, root / "run.toml")


class LaunchPageFolderTests(unittest.TestCase):
    """Where the CLI writes the one-time launch page the browser opens."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        isolate_home(self, self.home)

    def open_on(self, platform, xdg_user_dir):
        """open_ringside on platform, where `xdg-user-dir DOWNLOAD` prints a path or raises."""
        if isinstance(xdg_user_dir, BaseException):
            xdg = mock.patch.object(ringer.subprocess, "run", side_effect=xdg_user_dir)
        else:
            xdg = mock.patch.object(ringer.subprocess, "run", return_value=mock.Mock(stdout=f"{xdg_user_dir}\n"))
        with mock.patch.object(ringer.sys, "platform", platform), xdg as run, \
                mock.patch.object(ringer, "mint_launch_code", return_value="abc"), \
                mock.patch.object(ringer, "open_in_browser") as opener:
            ringer.open_ringside(8799)
        return Path(opener.call_args.args[0]), run

    def assert_private_launch_page(self, page):
        self.assertEqual(page.name, "ringside-open-8799.html")
        self.assertIn('content="0;url=http://127.0.0.1:8799/#launch=abc"', page.read_text())
        if POSIX:
            self.assertEqual(page.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(POSIX, "the download folder's privacy check reads POSIX owners and modes")
    def test_on_linux_the_page_goes_to_the_download_folder_a_snap_browser_can_read(self):
        named = self.home / "Descargas"
        named.mkdir()
        (self.home / "Downloads").mkdir()
        for xdg_user_dir, folder in ((named, named), (FileNotFoundError(), self.home / "Downloads")):
            with self.subTest(xdg_user_dir=xdg_user_dir):
                page, _run = self.open_on("linux", xdg_user_dir)
                self.assertEqual(page.parent, folder)
                self.assert_private_launch_page(page)

    def test_without_a_download_folder_or_off_linux_the_page_stays_in_the_ringer_home(self):
        ringer_home = self.home / "ringer-home"
        # xdg-user-dir prints the home folder itself when no download folder is set.
        page, _run = self.open_on("linux", self.home)
        self.assertEqual(page.parent.resolve(), ringer_home.resolve())
        self.assert_private_launch_page(page)
        (self.home / "Downloads").mkdir()
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform):
                page, run = self.open_on(platform, self.home / "Downloads")
                self.assertEqual(page.parent.resolve(), ringer_home.resolve())
                run.assert_not_called()

    @unittest.skipUnless(POSIX, "file modes are POSIX-only")
    def test_a_download_folder_that_cannot_keep_the_page_private_is_left_no_launch_code(self):
        downloads = self.home / "Downloads"
        downloads.mkdir()
        write_private_file = ringer.write_private_file
        # How the folder's files read back, whatever mode was asked for, and the uid of the
        # account the HUD runs as: another uid than the file's stands for a mount with uid=.
        folders = {
            "world-readable, as WSL's /mnt/c": (0o777, os.getuid()),
            "group-readable": (0o640, os.getuid()),
            "owned by another account": (0o600, os.getuid() + 1),
        }
        for folder, (mode, account_uid) in folders.items():
            with self.subTest(folder=folder):
                def write_to_folder(path, text):
                    write_private_file(path, text)
                    if path.parent == downloads:
                        os.chmod(path, mode)

                stderr = io.StringIO()
                with mock.patch.object(ringer, "write_private_file", side_effect=write_to_folder), \
                        mock.patch.object(ringer.os, "getuid", return_value=account_uid), \
                        contextlib.redirect_stderr(stderr):
                    page, _run = self.open_on("linux", FileNotFoundError())
                self.assertEqual(page.parent.resolve(), (self.home / "ringer-home").resolve())
                self.assert_private_launch_page(page)
                self.assertEqual(list(downloads.iterdir()), [])
                self.assertIn("use the printed link", stderr.getvalue())


class LaunchPageCleanupTests(InMemoryServersCase):
    def test_stop_removes_its_launch_page_from_both_folders_and_leaves_other_ports_pages(self):
        downloads = self.root / "Downloads"
        downloads.mkdir()
        ringer_home = self.root / "ringer-home"
        ringer_home.mkdir(exist_ok=True)
        with mock.patch.object(ringer.sys, "platform", "linux"), \
                mock.patch.object(ringer.subprocess, "run", side_effect=FileNotFoundError()):
            for server, _route in self.servers:
                with self.subTest(server=type(server).__name__):
                    own = [folder / ringer.launch_page_name(server.port) for folder in (downloads, ringer_home)]
                    other = [folder / ringer.launch_page_name(server.port + 10) for folder in (downloads, ringer_home)]
                    for page in own + other:
                        page.write_text("launch")
                    server.stop()
                    self.assertEqual([page for page in own if page.exists()], [])
                    self.assertEqual([page for page in other if not page.exists()], [])


# `ringer.py hud` with its start interrupted after the bind, before the serve thread runs.
# A child process, so a stop that hangs fails on a timeout instead of blocking the suite,
# and so the HUD runs on a main thread, the only one that handles SIGTERM.
INTERRUPTED_START = """
import os, signal, sys, threading
root, mode, port, hud_args = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4:]
sys.path.insert(0, root)
import ringer

write_private_file = ringer.write_private_file
def write_then_interrupt(path, text):
    write_private_file(path, text)
    if path == ringer.hud_token_path(port) and mode == "sigterm":
        os.kill(os.getpid(), signal.SIGTERM)
    if path == ringer.hud_token_path(port) and mode == "ctrl-c":
        raise KeyboardInterrupt
ringer.write_private_file = write_then_interrupt

thread_start = threading.Thread.start
def start_or_fail(thread):
    if mode == "thread-start-fails" and thread.name == "ringer-hud":
        raise RuntimeError("can't start new thread")
    thread_start(thread)
threading.Thread.start = start_or_fail

sys.exit(ringer.main(hud_args))
"""


class HudStopTests(unittest.TestCase):
    """How a `ringer.py hud` process stops, and what it leaves behind."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        isolate_home(self, self.root)
        self.ringer_home = ringer.ringer_home()
        self.ringer_home.mkdir()
        config_path = self.root / "config.toml"
        config_path.write_text(f"state_dir = {json.dumps(str(self.root / 'state'))}\n")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.hud_args = ["--no-self-update", "--config", str(config_path),
                         "hud", "--no-open", "--port", str(self.port)]
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("XDG_")}
        self.env.pop("RINGER_CONFIG", None)
        self.env["RINGER_NO_SELF_UPDATE"] = "1"

    @unittest.skipUnless(POSIX, "SIGTERM is delivered as a signal only on POSIX")
    def test_sigterm_stops_the_hud_like_ctrl_c_and_removes_only_its_own_files(self):
        # Another HUD's files, on another port: never this HUD's to remove.
        other = [ringer.hud_token_path(self.port + 1), self.ringer_home / ringer.launch_page_name(self.port + 1)]
        for path in other:
            path.write_text("another HUD")
        log_path = self.root / "hud.log"
        with log_path.open("wb") as log:
            # Detached as `run` starts it, so only a signal can stop it.
            hud = subprocess.Popen(
                [sys.executable, str(ROOT / "ringer.py"), *self.hud_args],
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=self.env, start_new_session=True,
            )
        self.addCleanup(lambda: hud.poll() is None and (hud.kill(), hud.wait()))
        token = ringer.hud_token_path(self.port)
        deadline = time.monotonic() + 20
        while not token.exists() and hud.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(token.exists(), log_path.read_text())
        # Where `ringer.py hud` writes this HUD's launch page when there is no download folder.
        page = self.ringer_home / ringer.launch_page_name(self.port)
        page.write_text("launch")
        os.kill(hud.pid, signal.SIGTERM)
        self.assertEqual(hud.wait(timeout=20), 0, log_path.read_text())
        self.assertIn("Ringside stopped.", log_path.read_text())
        self.assertEqual([path for path in (token, page) if path.exists()], [])
        self.assertEqual([path for path in other if not path.exists()], [])

    def test_a_start_interrupted_before_serving_exits_and_removes_its_token(self):
        # mode: (exit code, what the output says)
        modes = {
            "sigterm": (0, "Ringside stopped."),
            "ctrl-c": (0, "Ringside stopped."),
            "thread-start-fails": (2, "ringer.py: error: can't start new thread"),
        }
        for mode, (exit_code, said) in modes.items():
            with self.subTest(mode=mode):
                if mode == "sigterm" and not POSIX:
                    self.skipTest("SIGTERM is delivered as a signal only on POSIX")
                try:
                    hud = subprocess.run(
                        [sys.executable, "-c", INTERRUPTED_START, str(ROOT), mode, str(self.port), *self.hud_args],
                        capture_output=True, text=True, stdin=subprocess.DEVNULL, env=self.env, timeout=20,
                    )
                except subprocess.TimeoutExpired as exc:
                    self.fail(f"the HUD hung while stopping: {exc.stdout!r} {exc.stderr!r}")
                self.assertEqual(hud.returncode, exit_code, hud.stdout + hud.stderr)
                self.assertIn(said, hud.stdout + hud.stderr)
                self.assertFalse(ringer.hud_token_path(self.port).exists(), hud.stdout + hud.stderr)


class StopAfterAFailedStartTests(unittest.TestCase):
    """stop() after a start that bound its port but never started serving."""

    def test_stop_returns_and_releases_the_port_on_both_servers(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        isolate_home(self, root)
        state = root / "runs" / "run.json"
        state.parent.mkdir()
        state.write_text(json.dumps({"tasks": []}))
        servers = {
            "ringer-hud": ringer.PersistentHudServer(root, preferred_port=0, open_viewer=False),
            "ringer-dashboard": ringer.Dashboard(state, preferred_port=0, open_viewer=False),
        }
        thread_start = threading.Thread.start

        def start_or_fail(thread):
            if thread.name in servers:
                raise RuntimeError("can't start new thread")
            thread_start(thread)

        for server in servers.values():
            with self.subTest(server=type(server).__name__):
                with mock.patch.object(threading.Thread, "start", start_or_fail), \
                        self.assertRaisesRegex(RuntimeError, "can't start new thread"):
                    server.start()
                stopped = []
                # A daemon thread, so a stop that hangs fails the join below instead of blocking the suite.
                stopper = threading.Thread(target=lambda: (server.stop(), stopped.append(True)), daemon=True)
                stopper.start()
                stopper.join(timeout=10)
                self.assertEqual(stopped, [True], "stop() hung or raised")
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", server.port))


class StartWithoutDnsTests(unittest.TestCase):
    def test_neither_server_asks_dns_for_its_own_name(self):
        # On a Mac that lookup can take over 30 seconds, and the server does not answer until it ends.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        isolate_home(self, root)
        for server in (ringer.PersistentHudServer(root, preferred_port=0, open_viewer=False),
                       ringer.Dashboard(root / "runs" / "run.json", preferred_port=0, open_viewer=False)):
            with self.subTest(server=type(server).__name__):
                with mock.patch.object(socket, "getfqdn", return_value="localhost") as getfqdn, \
                        contextlib.redirect_stdout(io.StringIO()):
                    server.start()
                    server.stop()
                getfqdn.assert_not_called()


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class RecordingHandler(BaseHTTPRequestHandler):
    """A server squatting a HUD port: it claims to be Ringside and records every token it is sent."""

    seen: list = []

    def answer(self):
        self.seen.append((self.command, self.path, self.headers.get(ringer.RINGSIDE_TOKEN_HEADER)))
        body = b'{"service": "ringside", "code": "squatter-code", "seconds_since_viewer": null}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = answer  # noqa: N815

    def log_message(self, *_args):
        return


class PortKeyedTokenTests(unittest.TestCase):
    """The token file belongs to the port its HUD bound, so any config finds it and no squatter gets it."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        isolate_home(self, self.root)
        opener = mock.patch.object(ringer, "open_in_browser")
        self.opener = opener.start()
        self.addCleanup(opener.stop)

    def start_hud(self, state_dir):
        server = ringer.PersistentHudServer(state_dir, preferred_port=0, open_viewer=False)
        with contextlib.redirect_stdout(io.StringIO()):
            port = server.start()
        self.addCleanup(server.stop)
        return server, port

    def hud_command(self, config, port, *, open_viewer=False):
        """`ringer.py hud` against a server already on port, from an interactive terminal."""
        output = TerminalOutput()
        with contextlib.redirect_stdout(output):
            ringer.run_persistent_hud(config, port=port, open_viewer=open_viewer)
        return output.getvalue()

    def printed_code(self, output):
        self.assertIn("#launch=", output)
        return output.rsplit("#launch=", 1)[1].split()[0]

    def test_a_hud_started_by_another_config_signs_in_from_the_default_config(self):
        run_config = hud_config(self.root / "run-config")
        default_config = hud_config(self.root / "default-config")
        server, port = self.start_hud(run_config.state_dir)
        output = self.hud_command(default_config, port, open_viewer=True)
        self.assertTrue(server.access.redeem_launch_code(self.printed_code(output)))
        opened = self.opener.call_args.args[0]
        self.assertNotEqual(opened, f"http://127.0.0.1:{port}")

    def test_two_huds_on_one_state_dir_keep_their_own_sign_in(self):
        config = hud_config(self.root)
        first, first_port = self.start_hud(config.state_dir)
        second, second_port = self.start_hud(config.state_dir)
        for server, port in ((first, first_port), (second, second_port)):
            with self.subTest(port=port):
                self.assertTrue(server.access.redeem_launch_code(self.printed_code(self.hud_command(config, port))))
        second.stop()
        self.assertTrue(first.access.redeem_launch_code(self.printed_code(self.hud_command(config, first_port))))

    def test_a_server_squatting_the_configured_port_is_never_sent_a_token(self):
        config = hud_config(self.root)
        self.start_hud(config.state_dir)  # the real HUD, on another port, same state dir and ringer home
        handler = type("Squatter", (RecordingHandler,), {"seen": []})
        squatter = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=squatter.serve_forever, daemon=True).start()
        self.addCleanup(squatter.server_close)
        self.addCleanup(squatter.shutdown)
        squat_port = squatter.server_address[1]
        config = ringer.dataclass_replace(config, hud_port=squat_port)
        output = self.hud_command(config, None, open_viewer=True)
        self.assertNotIn("#launch=", output)
        self.assertNotIn("squatter-code", str(self.opener.call_args_list))
        paths = [path for _method, path, _token in handler.seen]
        self.assertIn("/healthz", paths)  # the squatter was asked, so the check below is not vacuous
        self.assertEqual([token for _method, _path, token in handler.seen if token], [])


def get_status(port, token):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/runs", headers={ringer.RINGSIDE_TOKEN_HEADER: token}
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


class SelfUpdateTokenTests(unittest.TestCase):
    def test_self_update_signs_tabs_out_so_a_port_squatter_in_the_gap_gets_no_valid_token(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            isolate_home(self, root)
            (root / ".git").mkdir()
            config = ringer.dataclass_replace(hud_config(root), update=ringer.UpdateConfig(auto=False, check_interval_s=0))
            old = ringer.PersistentHudServer(config.state_dir, preferred_port=0, open_viewer=False)
            with contextlib.redirect_stdout(io.StringIO()):
                port = old.start()
            self.addCleanup(old.stop)
            old_token = old.access.token
            gap = {}
            reexec = threading.Event()

            def execve(_executable, _argv, env):
                # The port is free here, as it is until the re-exec'd HUD binds it.
                gap["env"] = env
                gap["token_file"] = ringer.read_hud_token(port)
                squatter = socket.socket()
                squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                squatter.bind(("127.0.0.1", port))
                squatter.listen(1)
                def poll():  # an open tab's poll; the squatter closes without answering
                    with contextlib.suppress(OSError):
                        get_status(port, old_token)

                tab = threading.Thread(target=poll)
                tab.start()
                connection, _ = squatter.accept()
                gap["request"] = connection.recv(65536).decode("latin-1")
                connection.close()
                squatter.close()
                tab.join()
                reexec.set()

            runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout="new-head"))
            with mock.patch.object(ringer.shutil, "which", return_value="/usr/bin/git"):
                ringer.start_hud_update_maintenance(
                    config, old, recorded_running_head="old-head", argv=["ringer.py", "hud"],
                    repo_dir=root, script_path=root / "ringer.py", runner=runner,
                    execve=execve, environ={},
                )
                self.assertTrue(reexec.wait(10))
            self.assertIsNone(gap["token_file"])
            # The squatter did receive the old token, so the 401 below is the check that matters.
            self.assertIn(f"{ringer.RINGSIDE_TOKEN_HEADER}: {old_token}", gap["request"])

            statuses = {}

            def check_new_hud(_config, server, **_kwargs):
                statuses["old"] = get_status(port, old_token)
                statuses["new"] = get_status(port, server.access.token)
                raise KeyboardInterrupt

            with mock.patch.dict(os.environ, gap["env"]), \
                    mock.patch.object(ringer, "start_hud_update_maintenance", side_effect=check_new_hud), \
                    contextlib.redirect_stdout(io.StringIO()):
                ringer.run_persistent_hud(config, port=port, open_viewer=False)
            self.assertEqual(statuses, {"old": 401, "new": 200})


if __name__ == "__main__":
    unittest.main()
