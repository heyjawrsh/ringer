"""A sandboxed OpenCode worker cannot read Ringside's sign-in files or reach its port."""
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

WRAPPER = ROOT / "engines" / "opencode-sandboxed.sh"
SECRET = "sign-in-secret"
REFUSED = "Operation not permitted"
NAMES = ("hud-token-8700", "ringside-open-8700.html")
CONNECT = """import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as s:
    s.settimeout(3)
    try: s.connect((host, port)); print("connected")
    except OSError as exc: print(exc.strerror)
"""


@unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec"), "requires sandbox-exec")
class OpenCodeWrapperRingsideTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.taskdir = self.root / "task"
        self.home = self.root / "ringer-home"
        for folder in (self.taskdir, self.home, self.root / "bin"):
            folder.mkdir()
        # The prompt is the worker's shell script, so no model is called.
        fake = self.root / "bin" / "opencode"
        fake.write_text('#!/bin/bash\neval "$1"\n', encoding="utf-8")
        fake.chmod(0o755)
        self.env = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.root),
            "RINGER_HOME": str(self.home),
        }

    def work(self, script, *args, sandboxed=True):
        mode = [] if sandboxed else ["--no-sandbox"]
        return subprocess.run(
            ["/bin/bash", str(WRAPPER), str(self.taskdir), *mode, script, *args],
            env=self.env, cwd=self.taskdir, capture_output=True, text=True, timeout=30)

    def read(self, path, **kwargs):
        return self.work(f"cat {shlex.quote(str(path))}", **kwargs)

    def assert_sign_in_files_refused(self, home):
        home.mkdir(parents=True, exist_ok=True)
        for name in NAMES:
            with self.subTest(home=home, name=name):
                (home / name).write_text(SECRET)
                result = self.read(home / name)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(REFUSED, result.stderr)

    def listener(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        return server.getsockname()[1]

    def connect(self, port, host="127.0.0.1"):
        result = self.work(shlex.join([sys.executable, "-c", CONNECT, host, str(port)]))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return result.stdout.strip()

    def test_sign_in_files_in_ringer_home_are_refused(self):
        self.assert_sign_in_files_refused(self.home)

    def test_sign_in_files_are_refused_while_ringer_writes_them(self):
        for name in NAMES:
            # Stop Ringer's own writer before the rename, so the name is the real one.
            with mock.patch.object(ringer.os, "replace"):
                ringer.write_private_file(self.home / name, SECRET)
        written = sorted(self.home.iterdir())
        self.assertEqual(len(written), len(NAMES))
        for path in written:
            with self.subTest(name=path.name):
                self.assertNotIn(path.name, NAMES)
                self.assertEqual(path.read_text(), SECRET)
                result = self.read(path)
                self.assertEqual(result.stdout, "")
                self.assertIn(REFUSED, result.stderr)

    def test_sign_in_files_in_the_default_home_are_refused(self):
        for value in (None, "", " \t"):
            with self.subTest(RINGER_HOME=value):
                self.env.pop("RINGER_HOME", None)
                if value is not None:
                    self.env["RINGER_HOME"] = value
                self.assert_sign_in_files_refused(self.root / ".ringer")

    def test_sign_in_files_are_refused_through_links(self):
        link = self.root / "linked-home"
        link.symlink_to(self.home)
        self.env["RINGER_HOME"] = str(link)
        self.assert_sign_in_files_refused(self.home)
        self.assert_sign_in_files_refused(link)
        for got, command in enumerate(("ln -s", "ln", "cp", "cp -c", "mv")):
            with self.subTest(command=command):
                result = self.work(f"{command} {shlex.quote(str(self.home / NAMES[0]))} {got}; cat {got}")
                self.assertEqual(result.stdout, "")
                self.assertIn(REFUSED, result.stderr)
                self.assertTrue((self.home / NAMES[0]).exists())

    def test_only_ports_with_a_token_file_are_refused(self):
        # Several, because a badly mixed rule misses only some ports.
        ports = [self.listener() for _ in range(6)]
        other = self.listener()
        for port in ports:
            (self.home / f"hud-token-{port}").write_text(SECRET)
        for host in ("127.0.0.1", "0.0.0.0", "::ffff:127.0.0.1"):
            for port in ports:
                with self.subTest(host=host, port=ports.index(port)):
                    self.assertEqual(self.connect(port, host), REFUSED)
            with self.subTest(host=host, port="other"):
                self.assertEqual(self.connect(other, host), "connected")
        # A documentation address: nothing answers, but the sandbox must let it try.
        self.assertNotEqual(self.connect(ports[0], "192.0.2.1"), REFUSED)

    def test_everything_else_works_as_before(self):
        (self.home / "hud-token-8700").write_text(SECRET)
        readable = [self.home / name for name in
                    ("runs/run.json", "xhud-token-8700", "hud-tokens", "task/hud-token-8700", "task/ringside-open-1.html",
                     "task/.hud-token-8700.tmp", "..hud-token-8700", ".xhud-token-8700", ".hud-tokens")]
        for path in readable:
            path.parent.mkdir(exist_ok=True)
            path.write_text("plain")
            with self.subTest(read=path.name):
                self.assertEqual(self.read(path).stdout, "plain")
        outside = self.root / "outside"
        result = self.work(f"echo in > inside; echo out > {shlex.quote(str(outside))}")
        self.assertIn(REFUSED, result.stderr)
        self.assertEqual((self.taskdir / "inside").read_text(), "in\n")
        self.assertFalse(outside.exists())
        result = self.work('echo "$TMPDIR"; echo x > "$TMPDIR/x"; echo "[$2]"; exit 7', "an arg *")
        scratch, arg = result.stdout.splitlines()
        self.assertEqual((result.returncode, arg, result.stderr), (7, "[an arg *]", ""))
        self.assertFalse(Path(scratch).exists())

    def test_no_sandbox_mode_reads_the_token(self):
        (self.home / "hud-token-8700").write_text(SECRET)
        self.assertEqual(self.read(self.home / "hud-token-8700", sandboxed=False).stdout, SECRET)

    def test_a_home_with_no_token_files_adds_no_port_rule(self):
        port = self.listener()
        for home in (self.home, self.root / "missing" / "home"):
            with self.subTest(exists=home.exists()):
                self.env["RINGER_HOME"] = str(home)
                self.assertEqual(self.connect(port), "connected")

    def test_a_home_made_after_the_start_is_covered(self):
        self.env["RINGER_HOME"] = str(self.taskdir / "new" / "home")
        result = self.work(f"mkdir -p new/home && cd new/home && echo {SECRET} > hud-token-8700 && cat hud-token-8700")
        self.assertTrue((self.taskdir / "new" / "home" / "hud-token-8700").exists())
        self.assertEqual(result.stdout, "")
        self.assertIn(REFUSED, result.stderr)

    def test_hostile_home_paths_cannot_change_the_profile(self):
        for name in ('a")) (allow file-write*) ("', "x[a]*.$^|{2}\\1", "two\nlines\n", "J\u00f6sh h\u00f6me", "$(touch ran)"):
            self.env["RINGER_HOME"] = str(self.root / name)
            self.assert_sign_in_files_refused(self.root / name)
            with self.subTest(name=name):
                self.work(f"touch {shlex.quote(str(self.root / 'outside'))}")
                self.assertFalse((self.root / "outside").exists())

    def test_token_names_that_are_not_a_port_add_no_rule(self):
        named, blocked = self.listener(), self.listener()
        for suffix in ("", "0", "65536", "99999999999999999999", f"0{named}", f"{named}x", f"{named}.tmp", f"{named}\n",
                       f"-{named}", f'{named}")) (deny default) ("', "*", "$(touch ran)"):
            (self.home / f"hud-token-{suffix}").write_text(SECRET)
        self.assertEqual(self.connect(named), "connected")
        (self.home / f"hud-token-{blocked}").write_text(SECRET)
        self.assertEqual(self.connect(blocked), REFUSED)
        self.assertEqual(self.connect(named), "connected")
        self.assertEqual(list(self.taskdir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
