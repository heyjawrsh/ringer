"""Ringside resources, native CORS boundary, selected-folder routing and JS behavior."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ringer  # noqa: E402


class RingsideFrontendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env_patch = patch.dict(os.environ, {"RINGER_HOME":str(self.root / "home")})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.server = ringer.PersistentHudServer(self.root, preferred_port=0, open_viewer=False)
        self.base = f"http://127.0.0.1:{self.server.start()}"
        self.addCleanup(self.server.stop)
        self.token = {ringer.RINGSIDE_TOKEN_HEADER: self.server.access.token}

    def test_shared_resources_and_native_origin_are_allowlisted(self) -> None:
        for path, content_type in [("/ringside.js","text/javascript"),("/ringside-session.js","text/javascript"),("/ringside.css","text/css"),("/hud.js","text/javascript"),("/assets/ringside-mark.svg","image/svg+xml")]:
            with urlopen(self.base+path, timeout=5) as response:
                self.assertTrue(response.headers["Content-Type"].startswith(content_type))
                self.assertGreater(len(response.read()), 20)
        for origin in ("tauri://localhost", "https://tauri.localhost"):
            with urlopen(Request(self.base+"/api/runs", headers={"Origin":origin, "Sec-Fetch-Site":"cross-site", **self.token}), timeout=5) as response:
                self.assertEqual(origin, response.headers.get("Access-Control-Allow-Origin"))
                self.assertEqual([], json.loads(response.read())["runs"])
        with self.assertRaises(HTTPError) as refused:
            urlopen(Request(self.base+"/api/runs", headers={"Origin":"https://untrusted.example"}), timeout=5)
        self.assertEqual(403, refused.exception.code)
        self.assertIsNone(refused.exception.headers.get("Access-Control-Allow-Origin"))
        refused.exception.close()
        with self.assertRaises(Exception):
            urlopen(self.base+"/assets/../../ringer.py", timeout=5)

    def test_every_asset_the_page_names_is_served_without_a_token(self) -> None:
        with urlopen(self.base+"/", timeout=5) as response:
            html = response.read().decode("utf-8")
        # A page that names no icon makes the browser ask for /favicon.ico, which needs a token.
        self.assertIn('<link rel="icon"', html)
        assets = re.findall(r'<(?:link|script)\b[^>]*\b(?:href|src)="(/[^"]+)"', html)
        self.assertEqual(5, len(assets), assets)
        for asset in assets:
            with self.subTest(asset=asset), urlopen(self.base+asset, timeout=5) as response:
                self.assertEqual(200, response.status)

    @unittest.skipUnless(shutil.which("node"), "Node runs the page's own address rule")
    def test_live_preview_address_is_served_with_and_without_a_project(self) -> None:
        for project, name in ((self.root / "my site", "Build pages"), (None, "Flat run")):
            page = ringer.artifact_live_path(self.root, name, project)
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(f"preview of {name}", encoding="utf-8")
            ringer.update_artifact_library_live(self.root, run_name=name, run_id=name, identity="test", state="live", project=project)
        with urlopen(Request(self.base+"/api/library", headers=self.token), timeout=5) as response:
            library = json.loads(response.read())["artifacts"]
        self.assertEqual(2, len(library))
        source = (ROOT / "dashboard" / "ringside.js").read_text(encoding="utf-8")
        rule = re.search(r"  function artifactHref\(.*?\n  }\n", source, re.DOTALL).group(0)
        for name, entry in library.items():
            script = f"{rule}console.log(artifactHref({json.dumps({**entry, 'name': name})}, null))"
            href = subprocess.run(["node","-e",script],capture_output=True,text=True,timeout=15,check=True).stdout.strip()
            with self.subTest(href=href), urlopen(Request(self.base+href, headers=self.token), timeout=5) as response:
                self.assertEqual(f"preview of {name.split(':')[-1]}", response.read().decode("utf-8"))

    def test_open_folder_uses_selected_version_run(self) -> None:
        directory = self.root / "artifacts" / "deliverables" / "saved-run"
        directory.mkdir(parents=True)
        with patch.object(ringer.sys,"platform","darwin"), patch.object(ringer.subprocess,"Popen") as popen:
            with urlopen(Request(self.base+"/api/open-folder?artifact=Release&run=saved-run", headers={"Origin":"tauri://localhost", **self.token}, method="POST"), timeout=5) as response:
                self.assertEqual(204,response.status)
                self.assertEqual("tauri://localhost",response.headers.get("Access-Control-Allow-Origin"))
            self.assertEqual(["open",str(directory.resolve())],popen.call_args.args[0])

    @unittest.skipUnless(shutil.which("node"), "Node is optional; run the browser recipe in TESTING.md")
    def test_frontend_behavior_without_dependencies(self) -> None:
        result = subprocess.run(["node",str(ROOT / "tests" / "ringside_frontend_test.js")],capture_output=True,text=True,timeout=15)
        self.assertEqual(0,result.returncode,result.stdout+result.stderr)
        self.assertIn("PASS:",result.stdout)


if __name__ == "__main__":
    unittest.main()
