#!/usr/bin/env python3
"""Artifact isolation on both HTTP servers, including filesystem replacement races."""

import http.client
import io
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from tests.test_hud_origin import InMemoryServersCase, isolate_home  # noqa: E402

# Both UIs show worker HTML inline with this sandbox: same origin for styles and
# images, popups for links, and no scripts.
PREVIEW_SANDBOX = "allow-same-origin allow-popups allow-popups-to-escape-sandbox"


def js_function(page, name):
    start = page.index(f"function {name}(")
    return page[start:page.index("\n    }\n", start)]


class ArtifactSandboxTests(unittest.TestCase):
    CSP = ringer.WORKER_ARTIFACT_CSP
    ORIGINAL = b"<p>original artifact</p>"
    REPLACEMENT = b"outside replacement bytes"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        isolate_home(self, self.base)
        state = self.base / "state"
        (state / "runs").mkdir(parents=True)
        (state / "runs" / "run-id.json").write_text("{}", encoding="utf-8")
        self.artifacts = state / "artifacts"
        self.artifacts.mkdir()
        # A trusted root may itself be reached through a symlinked ancestor.
        alias = self.base / "alias"
        try:
            alias.symlink_to(state, target_is_directory=True)
        except OSError as error:  # Windows without Developer Mode or an admin shell
            self.skipTest(f"this account cannot create symlinks: {error}")
        self.served_root = alias / "artifacts"
        self.secret = self.base / "secret.html"
        self.secret.write_bytes(self.REPLACEMENT)
        servers = [
            ringer.PersistentHudServer(alias, preferred_port=0, open_viewer=False),
            ringer.Dashboard(alias / "runs" / "run-id.json", preferred_port=0, open_viewer=False),
        ]
        self.ports = []
        self.tokens = {}
        for server in servers:
            port = server.start()
            self.ports.append(port)
            self.tokens[port] = server.access.token
            self.addCleanup(server.stop)

    def write(self, relative, body=None):
        path = self.artifacts / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.ORIGINAL if body is None else body)
        return path

    def request(self, port, relative):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("GET", "/artifacts/" + quote(relative, safe="/%"),
                         headers={ringer.RINGSIDE_TOKEN_HEADER: self.tokens[port]})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def assert_rejected(self, relative):
        for port in self.ports:
            with self.subTest(port=port, relative=relative):
                status, headers, body = self.request(port, relative)
                self.assertEqual(status, 404)
                self.assertEqual(headers.get_all("X-Content-Type-Options"), ["nosniff"])
                self.assertEqual(headers.get_all("Referrer-Policy"), ["no-referrer"])
                self.assertNotIn(self.REPLACEMENT, body)

    def test_generated_locations_and_worker_content_headers(self):
        generated = [
            "report.html", "a--b.html", "library.json", "live/Nightly-Run.html",
            "versions/Nightly-Run/run-20261109-a.html",
            "view/run-20261109-a/task-one--worker.log.html",
            "view/run-20261109-a/fix-2--check--output.html",
            "view/run-20261109-a/---source.html",
        ]
        worker = [
            "deliverables/run-id/task/page.html", "deliverables/run-id/task/image.svg",
            "deliverables/library.json", "baseline/run-id/report.html", "custom-output/report.html",
            "live/x/y.html", "other/live/run.html", "versions/only.html", "versions/a/b/c.html",
            "view/run-id/plain.html", "view/task--source.html", "view/run-id/extra/a--b.html",
            "view/run-id/a--b.svg", "live/a b.html", "live/a+b.html", "live/a.HTML",
            "..html", "live/...html", "versions/run/.html", "versions/..../run.svg",
            "view/run-id/..--x.html", "view/run-id/a--..html",
            "view/run-id/--x.html", "view/run-id/x--.html", "notes.svg", "data.json",
        ]
        for relative in generated + worker:
            self.write(relative)
            for port in self.ports:
                with self.subTest(port=port, relative=relative):
                    status, headers, body = self.request(port, relative)
                    self.assertEqual(status, 200)
                    self.assertEqual(body, self.ORIGINAL)
                    self.assertEqual(headers.get_all("X-Content-Type-Options"), ["nosniff"])
                    # Generated and worker pages alike get no-referrer as the default. It is only the
                    # default: a worker page's own meta referrer tag can override it, so a click on
                    # an external link can still send the /k/<key> URL.
                    self.assertEqual(headers.get_all("Referrer-Policy"), ["no-referrer"])
                    self.assertEqual(headers.get_all("Content-Security-Policy"),
                                     None if relative in generated else [self.CSP])
                    self.assertEqual(headers["Content-Type"], ringer.artifact_content_type(Path(relative)))
                    self.assertEqual(headers["Content-Length"], str(len(body)))
                    self.assertEqual(headers["Cache-Control"], "no-store")
            with self.subTest(helper=relative):
                self.assertEqual(ringer.artifact_is_ringer_generated(self.served_root, relative.split("/")),
                                 relative in generated)

    def test_symlinks_at_leaf_and_middle_components(self):
        generated_target = self.write("live/real.html")
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "page.html").write_bytes(self.REPLACEMENT)
        (outside / "a--b.html").write_bytes(self.REPLACEMENT)
        links = {
            "linked.html": self.secret,
            "live/linked.html": self.secret,
            "versions/run-name/alias.html": generated_target,
            "view/run-id/alias--log.html": generated_target,
            "deliverables/run/task/linked.html": self.secret,
            "versions/linked-run": outside,
            "view/linked-run": outside,
            "deliverables/run/linked-task": outside,
        }
        for relative, target in links.items():
            path = self.artifacts / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target, target_is_directory=target.is_dir())
            requested = relative + ("/a--b.html" if relative == "view/linked-run" else
                                    "/page.html" if target.is_dir() else "")
            self.assert_rejected(requested)
            self.assertFalse(ringer.artifact_is_ringer_generated(self.served_root, requested.split("/")))

    def test_symlinked_top_level_generated_directories(self):
        for directory, tail in [("live", "Nightly.html"), ("versions", "Nightly/run-id.html"),
                                ("view", "run-id/task--worker.log.html"),
                                ("deliverables", "run-id/task/page.html")]:
            target = self.write("storage/" + directory + "/" + tail)
            (self.artifacts / directory).symlink_to(self.artifacts / "storage" / directory,
                                                   target_is_directory=True)
            self.assert_rejected(directory + "/" + tail)
            for port in self.ports:
                status, headers, body = self.request(port, target.relative_to(self.artifacts).as_posix())
                self.assertEqual((status, body), (200, self.ORIGINAL))
                self.assertEqual(headers["Content-Security-Policy"], self.CSP)
        target = self.write("storage/library.json")
        (self.artifacts / "library.json").symlink_to(target)
        self.assert_rejected("library.json")

    def test_nonregular_missing_and_lexically_unsafe_paths(self):
        self.write("live/real.html")
        (self.artifacts / "live" / "directory.html").mkdir()
        os.mkfifo(self.artifacts / "live" / "pipe.html")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(str(self.artifacts / "socket.html"))
        for relative in ["live/directory.html", "live/pipe.html", "socket.html", "live/missing.html",
                         "live", "live/", "", "../secret.html", "%2e%2e/secret.html",
                         "live/..%2f..%2fsecret.html", "/" + str(self.secret),
                         "live/./real.html", "live/%2e/real.html", "live//real.html",
                         "live/../live/real.html", "live/%00.html"]:
            self.assert_rejected(relative)

    def test_replacement_after_classification_never_serves_replacement_bytes(self):
        original_helper = ringer.artifact_is_ringer_generated
        for port in self.ports:
            for generated in (False, True):
                for kind in ("file", "file-link", "fifo", "directory", "directory-link"):
                    with self.subTest(port=port, generated=generated, kind=kind):
                        relative = ("versions" if generated else "deliverables") + "/race/run-id.html"
                        path = self.write(relative)
                        replacement = self.base / "new-entry"
                        fired = []

                        def classify(root, parts):
                            result = original_helper(root, parts)
                            if parts == relative.split("/") and not fired:
                                fired.append(True)
                                if kind.startswith("directory"):
                                    path.parent.rename(self.base / "old-directory")
                                    if kind == "directory-link":
                                        outside = self.base / "replacement-directory"
                                        outside.mkdir()
                                        (outside / path.name).write_bytes(self.REPLACEMENT)
                                        path.parent.symlink_to(outside, target_is_directory=True)
                                    else:
                                        path.parent.mkdir()
                                        path.write_bytes(self.REPLACEMENT)
                                else:
                                    if kind == "file":
                                        replacement.write_bytes(self.REPLACEMENT)
                                    elif kind == "file-link":
                                        replacement.symlink_to(self.secret)
                                    else:
                                        os.mkfifo(replacement)
                                    os.replace(replacement, path)
                            return result

                        try:
                            with mock.patch.object(ringer, "artifact_is_ringer_generated", side_effect=classify):
                                status, headers, body = self.request(port, relative)
                            self.assertEqual(fired, [True])
                            self.assertIn(status, (200, 404))
                            self.assertNotIn(self.REPLACEMENT, body)
                            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                            if status == 200:
                                self.assertEqual(body, self.ORIGINAL)
                                self.assertEqual(headers.get("Content-Security-Policy"),
                                                 None if generated else self.CSP)
                        finally:
                            # Each race gets a fresh parent without following planted links. Also after a
                            # failed assertion: the next write() into a leftover fifo would block forever.
                            if path.parent.is_symlink():
                                path.parent.unlink()
                            else:
                                path.unlink()
                                path.parent.rmdir()
                            moved = self.base / "old-directory"
                            if moved.exists():
                                (moved / path.name).unlink()
                                moved.rmdir()
                            outside = self.base / "replacement-directory"
                            if outside.exists():
                                (outside / path.name).unlink()
                                outside.rmdir()


class WorkerPageAssetTests(InMemoryServersCase):
    """A worker HTML page keeps its styling, links and images, and still runs no script."""

    FOLDER = "deliverables/run/task"
    SIBLINGS = (
        ("style.css", "style", "text/css"),
        ("chart.png", "image", "image/png"),
        ("page2.html", "document", "text/html"),
    )

    def setUp(self):
        super().setUp()
        folder = self.deliverables / "run" / "task"
        folder.mkdir(parents=True)
        (folder / "index.html").write_text(
            '<link rel="stylesheet" href="style.css"><img src="chart.png"><a href="page2.html">next</a>'
        )
        (folder / "style.css").write_text("h1 { color: red }")
        (folder / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (folder / "page2.html").write_text("<p>page 2</p>")

    def keyed(self, server, name):
        return f"/k/{server.access.artifact_key}/artifacts/{self.FOLDER}/{name}"

    def served_csp(self, server):
        head, _ = self.exchange(server, "GET", self.keyed(server, "index.html"), [("Host", f"127.0.0.1:{server.port}")])
        policy = next(line.split(b":", 1)[1].decode().strip() for line in head.split(b"\r\n")
                      if line.lower().startswith(b"content-security-policy:"))
        return {part.split()[0]: part.split()[1:] for part in policy.split(";") if part.strip()}

    def test_the_page_sandbox_keeps_its_origin_and_allows_no_script_form_popup_or_navigation(self):
        for server, _ in self.servers:
            with self.subTest(server=type(server).__name__):
                directives = self.served_csp(server)
                # Only the origin is relaxed; every other sandbox flag (scripts, forms,
                # popups, top navigation, plugins) stays set.
                self.assertEqual(directives["sandbox"], ["allow-same-origin"])
                self.assertEqual(directives["default-src"], ["'none'"])
                for absent in ("script-src", "script-src-elem", "script-src-attr", "object-src",
                               "frame-src", "child-src", "connect-src", "form-action"):
                    self.assertNotIn(absent, directives)  # falls back to default-src 'none'
                self.assertIn("'self'", directives["style-src"])
                self.assertIn("'self'", directives["img-src"])

    def test_sibling_css_images_and_pages_load_through_the_key_from_the_page_origin(self):
        # A same-origin sandbox makes the browser send Sec-Fetch-Site: same-origin for these.
        for server, _ in self.servers:
            for name, destination, content_type in self.SIBLINGS:
                with self.subTest(server=type(server).__name__, name=name):
                    head, _ = self.exchange(server, "GET", self.keyed(server, name), [
                        ("Host", f"127.0.0.1:{server.port}"),
                        ("Sec-Fetch-Site", "same-origin"),
                        ("Sec-Fetch-Dest", destination),
                    ])
                    self.assertEqual(int(head.split()[1]), 200)
                    self.assertIn(f"content-type: {content_type}".encode(), head.lower())


class ArtifactSandboxResolvedFallbackTests(ArtifactSandboxTests):
    """The same isolation through the path-checking fallback that native Windows uses."""

    def setUp(self):
        patcher = mock.patch.object(ringer, "NOFOLLOW_OPENS", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()


class ArtifactResolvedFallbackTests(unittest.TestCase):
    """The fallback for an os.open that cannot refuse links, forced on so it runs on every OS."""

    SECRET = b"outside secret"

    def setUp(self):
        patcher = mock.patch.object(ringer, "NOFOLLOW_OPENS", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "artifacts"
        (self.root / "live").mkdir(parents=True)
        (self.root / "live" / "report.html").write_bytes(b"original")
        self.secret = self.base / "secret.html"
        self.secret.write_bytes(self.SECRET)

    def serve(self, relative):
        handler = mock.Mock(wfile=io.BytesIO())
        self.assertTrue(ringer.serve_artifact_path(handler, self.root, "/artifacts/" + quote(relative, safe="/%")))
        headers = {call.args[0]: call.args[1] for call in handler.send_header.call_args_list}
        return handler.send_response.call_args.args[0], headers, handler.wfile.getvalue()

    def assert_refused(self, relative):
        with self.subTest(relative=relative):
            status, headers, body = self.serve(relative)
            self.assertEqual(status, 404)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertNotIn(self.SECRET, body)

    def link(self, link, target):
        """Make a symlink, or on Windows without the privilege a directory junction; False if neither."""
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
            return True
        except OSError:
            if os.name != "nt" or not target.is_dir():
                return False
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return True

    def test_serves_regular_files_with_their_sandbox_headers(self):
        page = self.root / "deliverables" / "run" / "task" / "page.html"
        page.parent.mkdir(parents=True)
        page.write_bytes(b"worker page")
        status, headers, body = self.serve("live/report.html")
        self.assertEqual((status, body), (200, b"original"))
        self.assertNotIn("Content-Security-Policy", headers)
        status, headers, body = self.serve("deliverables/run/task/page.html")
        self.assertEqual((status, body), (200, b"worker page"))
        self.assertEqual(headers["Content-Security-Policy"], ArtifactSandboxTests.CSP)

    def test_refuses_paths_that_leave_the_root(self):
        # Backslashes and drives separate paths only on Windows; elsewhere these name missing files.
        for relative in ["../secret.html", "live/../../secret.html", "..\\secret.html",
                         "live\\..\\..\\secret.html", str(self.secret), "live/missing.html", "live",
                         "live/report.html/", "live/%00.html"]:
            self.assert_refused(relative)

    def test_refuses_links_and_junctions_below_the_root(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "page.html").write_bytes(self.SECRET)
        links = [
            ("linked.html", self.secret, ""),
            ("live/alias.html", self.root / "live" / "report.html", ""),
            ("linked-dir", outside, "/page.html"),
            ("inner-dir", self.root / "live", "/report.html"),
        ]
        made = [name for name, target, _ in links if self.link(self.root / name, target)]
        if not made:
            self.skipTest("this account can create neither symlinks nor junctions")
        for name, _, tail in links:
            if name in made:
                self.assert_refused(name + tail)

    def test_refuses_a_file_swapped_in_after_the_checks(self):
        leaf = self.root / "live" / "report.html"
        real_open = os.open
        fired = []

        def open_swapping(path, flags, *args, **kwargs):
            if not fired and os.fspath(path) == os.path.join(os.path.realpath(self.root), "live", "report.html"):
                fired.append(True)
                swapped = self.base / "swapped.html"
                swapped.write_bytes(self.SECRET)
                os.replace(swapped, leaf)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ringer.os, "open", side_effect=open_swapping):
            self.assert_refused("live/report.html")
        self.assertEqual(fired, [True])


class ArtifactDescriptorTests(unittest.TestCase):
    # The fallback opens only the leaf, by its full path; its swap test is in ArtifactResolvedFallbackTests.
    @unittest.skipUnless(ringer.NOFOLLOW_OPENS, "replaces entries opened through dir_fd")
    def test_replacement_between_lstat_and_open_is_rejected(self):
        for replace_parent in (False, True):
            with self.subTest(replace_parent=replace_parent), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                parent = root / "live"
                parent.mkdir()
                leaf = parent / "report.html"
                leaf.write_bytes(b"original")
                real_open = os.open
                fired = []

                def open_replacing(path, flags, *args, **kwargs):
                    if path == ("live" if replace_parent else "report.html") and not fired:
                        fired.append(True)
                        if replace_parent:
                            parent.rename(root / "old-live")
                            parent.mkdir()
                            leaf.write_bytes(b"replacement")
                        else:
                            replacement = root / "new.html"
                            replacement.write_bytes(b"replacement")
                            os.replace(replacement, leaf)
                    return real_open(path, flags, *args, **kwargs)

                handler = mock.Mock(wfile=io.BytesIO())
                with mock.patch.object(ringer.os, "open", side_effect=open_replacing):
                    self.assertTrue(ringer.serve_artifact_path(handler, root, "/artifacts/live/report.html"))
                self.assertEqual(fired, [True])
                handler.send_response.assert_called_once_with(404)
                self.assertNotIn(b"replacement", handler.wfile.getvalue())
                handler.send_header.assert_any_call("X-Content-Type-Options", "nosniff")

    def test_404_responses_have_nosniff_and_classify_lexical_parts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "live").mkdir()
            (root / "live" / "report.html").write_bytes(b"original")
            if hasattr(os, "mkfifo"):  # Windows has no FIFOs; pipe.html is then just missing
                os.mkfifo(root / "live" / "pipe.html")
            for relative in ["missing.html", "live", "live/pipe.html", "live/./report.html",
                             "live//report.html", "live/../live/report.html", "live/%00.html"]:
                with self.subTest(relative=relative):
                    handler = mock.Mock(wfile=io.BytesIO())
                    with mock.patch.object(ringer, "artifact_is_ringer_generated",
                                           wraps=ringer.artifact_is_ringer_generated) as classify:
                        self.assertTrue(ringer.serve_artifact_path(handler, root, "/artifacts/" + relative))
                    classify.assert_called_once_with(root, ringer.urllib.parse.unquote(relative).split("/"))
                    handler.send_response.assert_called_once_with(404)
                    handler.send_header.assert_any_call("X-Content-Type-Options", "nosniff")

    def test_iframe_sandbox_precedes_srcdoc(self):
        page = (ROOT / "dashboard" / "ringside.js").read_text(encoding="utf-8")
        creation = page.index('const iframe = document.createElement("iframe");')
        assignment = page.index("iframe.srcdoc = html;", creation)
        region = page[creation:assignment]
        self.assertIn(f'iframe.setAttribute(\n        "sandbox",\n        "{PREVIEW_SANDBOX}",\n      );', region)
        self.assertNotIn("allow-scripts", region)

    def test_dashboard_sandboxes_inline_artifacts_but_not_url_frames(self):
        page = (ROOT / "dashboard" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn(f'const INLINE_FRAME_SANDBOX = "{PREVIEW_SANDBOX}";', page)
        # showArtifactHtml is the only place that puts HTML into the frame.
        self.assertEqual(page.count("frame[INLINE_FRAME_ATTR] ="), 1)
        inline = js_function(page, "showArtifactHtml")
        self.assertLess(inline.index('frame.setAttribute("sandbox", INLINE_FRAME_SANDBOX);'),
                        inline.index("frame[INLINE_FRAME_ATTR] ="))
        # The live page reloads itself by meta refresh, which a sandbox without scripts blocks.
        by_url = js_function(page, "showArtifactFrameHref")
        self.assertLess(by_url.index('frame.removeAttribute("sandbox");'),
                        by_url.index('frame.setAttribute("src", src);'))


if __name__ == "__main__":
    unittest.main()
