#!/usr/bin/env python3
"""Exercise real HUD parsing/dispatch with raw HTTP over in-memory streams."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ringer


def isolate_home(case, root):
    """Point the ringer home (token files) and the user's home (Linux launch pages) at root."""
    patcher = mock.patch.dict(os.environ, {
        "RINGER_HOME": str(root / "ringer-home"), "HOME": str(root), "USERPROFILE": str(root),
    })
    patcher.start()
    case.addCleanup(patcher.stop)


class InMemoryServersCase(unittest.TestCase):
    """Both local servers, with the real nested Handler classes and no socket."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        isolate_home(self, self.root)
        state = self.root / "runs" / "run.json"
        state.parent.mkdir()
        state.write_text(json.dumps({"run_name": "private-run", "tasks": []}))
        self.deliverables = self.root / "artifacts" / "deliverables"
        self.deliverables.mkdir(parents=True)
        (self.root / "artifacts" / "page.html").write_text("private-artifact")
        self.servers = [
            (ringer.PersistentHudServer(self.root, preferred_port=0, open_viewer=False), "/api/runs"),
            (ringer.Dashboard(state, preferred_port=0, open_viewer=False), "/state.json"),
        ]
        # Capture the real nested Handler classes without requiring a listening
        # socket. Only the transport is mocked; HTTP parsing and routing run.
        for index, (server, _) in enumerate(self.servers):
            def transport(address, handler):
                return mock.Mock(server_address=(address[0], 8700 + index), RequestHandlerClass=handler)

            with mock.patch.object(ringer, "ReusableThreadingHTTPServer", side_effect=transport), \
                    mock.patch.object(ringer, "ThreadingHTTPServer", side_effect=transport), \
                    mock.patch("builtins.print"):
                server.start()
            self.addCleanup(server.stop)

    def exchange(self, server, method, target, headers, body=b""):
        lines = [f"{method} {target} HTTP/1.1"]
        lines.extend(f"{key}: {value}" for key, value in headers)
        lines.extend(["Connection: close", f"Content-Length: {len(body)}", "", ""])
        output = io.BytesIO()
        connection = mock.Mock()
        connection.makefile.return_value = io.BytesIO("\r\n".join(lines).encode("ascii") + body)
        connection.sendall.side_effect = output.write
        server.httpd.RequestHandlerClass(connection, ("127.0.0.1", 12345), server.httpd)
        head, _, response_body = output.getvalue().partition(b"\r\n\r\n")
        # The token is never a cookie: cookies reach every server on the loopback.
        self.assertNotIn(b"set-cookie", head.lower())
        return head, response_body

    def request(self, server, method, target, headers, body=b""):
        head, response_body = self.exchange(server, method, target, headers, body)
        return int(head.split()[1]), response_body

    @staticmethod
    def token(server):
        return (ringer.RINGSIDE_TOKEN_HEADER, server.access.token)

    def assert_refused(self, server, method, target, headers, status=403):
        actual, body = self.request(server, method, target, headers)
        self.assertEqual(actual, status)
        if status == 403 and method != "HEAD":
            self.assertEqual(body, b"forbidden")
        self.assertNotIn(b"private-run", body)
        self.assertNotIn(b"private-artifact", body)


class HudOriginTests(InMemoryServersCase):
    def test_browser_requests_and_root_navigation(self):
        for server, data in self.servers:
            for name in ("localhost", "127.0.0.1", "LOCALHOST"):
                host = f"{name}:{server.port}"
                headers = [("Host", host), self.token(server)]
                for path in ("/", data, "/artifacts/page.html"):
                    for extra in ([], [("Sec-Fetch-Site", "same-origin")],
                                  [("Origin", f"http://{host.lower()}"), ("Sec-Fetch-Site", "none")]):
                        with self.subTest(server=type(server).__name__, host=host, path=path, extra=extra):
                            status, body = self.request(server, "GET", path, headers + extra)
                            self.assertEqual(status, 200)
                            if path == data:
                                self.assertIn(b"private-run", body)
                self.assertEqual(self.request(server, "GET", "/", headers + [
                    ("Origin", "http://evil.example"), ("Sec-Fetch-Site", "cross-site")])[0], 200)

    def test_a_cross_site_request_for_a_keyed_artifact_is_refused(self):
        # A link can carry the artifact key, so the browser checks still guard /k/ routes.
        for server, _ in self.servers:
            host = ("Host", f"127.0.0.1:{server.port}")
            target = f"/k/{server.access.artifact_key}/artifacts/page.html"
            with self.subTest(server=type(server).__name__, site="same-origin"):
                status, body = self.request(server, "GET", target, [host, ("Sec-Fetch-Site", "same-origin")])
                self.assertEqual((status, body), (200, b"private-artifact"))
            for extra in (("Sec-Fetch-Site", "cross-site"), ("Sec-Fetch-Site", "same-site"),
                          ("Origin", "http://evil.example")):
                with self.subTest(server=type(server).__name__, extra=extra):
                    self.assert_refused(server, "GET", target, [host, extra])

    def test_a_look_alike_native_origin_is_refused_even_with_the_token(self):
        # The native exemption is an exact match; a prefix would admit any site named tauri.localhost.*.
        for server, data in self.servers:
            host = ("Host", f"127.0.0.1:{server.port}")
            for origin in ("http://tauri.localhost.evil.test", "https://tauri.localhost.evil.test",
                           "tauri://localhost.evil.test"):
                with self.subTest(server=type(server).__name__, origin=origin):
                    head, body = self.exchange(server, "GET", data, [host, ("Origin", origin), self.token(server)])
                    self.assertEqual((int(head.split()[1]), body), (403, b"forbidden"))
                    self.assertNotIn(b"access-control-allow-origin", head.lower())

    def test_host_validation_and_duplicate_headers_before_dispatch(self):
        for server, data in self.servers:
            host = f"localhost:{server.port}"
            bad = [[], [("Host", host)] * 2,
                   [("Host", host), ("Origin", "http://" + host), ("Origin", "http://" + host)],
                   [("Host", host), ("Sec-Fetch-Site", "none"), ("Sec-Fetch-Site", "none")]]
            bad.extend([("Host", value)] for value in (
                f"evil.example:{server.port}", f"[::1]:{server.port}", f"localhost.:{server.port}",
                f"user@localhost:{server.port}", f"localhost:0{server.port}", f"127.1:{server.port}",
                f"localhost.evil.example:{server.port}", "localhost:9000@evil.example", "localhost:x",
                "localhost:", "localhost:123456", f"localhost:{server.port} evil.example"))
            for headers in bad:
                for method in ("GET", "HEAD", "POST", "OPTIONS", "PUT", "PATCH", "TRACE", "CONNECT"):
                    for path in ("/", data):
                        with self.subTest(headers=headers, method=method, path=path):
                            self.assert_refused(server, method, path, headers)

    def test_a_forwarded_port_is_served_when_the_origin_matches_the_request_host(self):
        # ssh -L 9000:localhost:8700: the browser sends its own port in Host and Origin.
        for server, data in self.servers:
            for host in ("localhost:9000", "127.0.0.1:9000", "LOCALHOST:9000", "localhost"):
                for extra in ([], [("Origin", f"http://{host.lower()}"), ("Sec-Fetch-Site", "same-origin")]):
                    with self.subTest(server=type(server).__name__, host=host, extra=extra):
                        status, body = self.request(server, "GET", data, [("Host", host), self.token(server)] + extra)
                        self.assertEqual(status, 200)
                        self.assertIn(b"private-run", body)

    def test_a_forwarded_port_still_refuses_a_cross_site_origin(self):
        for server, data in self.servers:
            host = "localhost:9000"
            for origin in ("http://evil.example", f"http://localhost:{server.port}", "http://127.0.0.1:9000",
                           "http://localhost:3000"):
                with self.subTest(server=type(server).__name__, origin=origin):
                    self.assert_refused(server, "GET", data, [("Host", host), ("Origin", origin), self.token(server)])
            self.assert_refused(server, "GET", data, [("Host", f"localhost:{server.port}"),
                                                      ("Origin", "http://localhost:3000"), self.token(server)])

    def test_non_origin_targets_never_reach_routes(self):
        for server, data in self.servers:
            headers = [("Host", f"localhost:{server.port}")]
            for target in (f"http://localhost:{server.port}{data}", f"localhost:{server.port}",
                           "/" + data, "//" + data, "//evil.example" + data, "*", data[1:], "http:" + data):
                for method in ("GET", "POST", "OPTIONS", "CONNECT"):
                    with self.subTest(target=target, method=method):
                        self.assert_refused(server, method, target, headers, 400)

    def test_data_route_origin_and_fetch_site_checks_apply_to_every_method(self):
        for server, data in self.servers:
            host = f"localhost:{server.port}"
            paths = [data, "/artifacts/page.html", "/logs/missing", "/api-extra"]
            if isinstance(server, ringer.Dashboard):
                paths.append("/missing")
            for extra in ([("Origin", origin)] for origin in (
                    "null", "", "http://evil.example", f"http://127.0.0.1:{server.port}",
                    "https://" + host, "http://" + host + "/", "http://LOCALHOST:" + str(server.port))):
                for path in paths:
                    for method in ("GET", "HEAD", "POST", "OPTIONS", "PATCH", "TRACE", "CONNECT"):
                        with self.subTest(path=path, method=method, extra=extra):
                            self.assert_refused(server, method, path, [("Host", host)] + extra)
            for value in ("cross-site", "same-site", "", "SAME-ORIGIN", "bogus"):
                self.assert_refused(server, "GET", data, [("Host", host), ("Sec-Fetch-Site", value)])
            for method in ("HEAD", "OPTIONS", "PUT", "DELETE", "PATCH", "TRACE", "CONNECT"):
                self.assertEqual(self.request(server, method, data, [("Host", host)])[0], 501)

    def test_native_webview_origins_keep_reading_data_routes(self):
        for server, data in self.servers:
            host = f"127.0.0.1:{server.port}"
            for origin in sorted(ringer.HUD_NATIVE_ORIGINS):
                with self.subTest(server=type(server).__name__, origin=origin):
                    status, body = self.request(server, "GET", data, [
                        ("Host", host), ("Origin", origin), ("Sec-Fetch-Site", "cross-site"), self.token(server)])
                    self.assertEqual(status, 200)
                    self.assertIn(b"private-run", body)
            self.assert_refused(server, "GET", data, [("Host", f"evil.example:{server.port}"),
                                                      ("Origin", "tauri://localhost")])

    def test_open_folder_requires_same_origin_post_and_keeps_folder_rules(self):
        server = self.servers[0][0]
        target = "/api/open-folder?artifact=private-run&run=run"
        run_dir = self.deliverables / "run"
        run_dir.mkdir()
        with mock.patch.object(ringer.sys, "platform", "darwin"), mock.patch.object(ringer.subprocess, "Popen") as popen:
            for name in ("localhost", "127.0.0.1", "LOCALHOST"):
                host = f"{name}:{server.port}"
                own = [("Host", host), ("Origin", "http://" + host.lower()), self.token(server)]
                for extra in ([], [("Sec-Fetch-Site", "same-origin")], [("Origin", "null")]):
                    self.assert_refused(server, "POST", target, [("Host", host), self.token(server)] + extra)
                self.assert_refused(server, "GET", target, own, 405)
                for bad in ("http://" + host + target, "/" + target):
                    self.assert_refused(server, "POST", bad, own, 400)
                popen.assert_not_called()
                self.assertEqual(self.request(server, "POST", target, own)[0], 204)
                popen.assert_called_once_with(["open", str(run_dir.resolve())],
                                             stdout=ringer.subprocess.DEVNULL, stderr=ringer.subprocess.DEVNULL)
                popen.reset_mock()
            dashboard = self.servers[1][0]
            host = f"localhost:{dashboard.port}"
            self.assertEqual(self.request(dashboard, "POST", target,
                                          [("Host", host), ("Origin", "http://" + host)])[0], 501)
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
