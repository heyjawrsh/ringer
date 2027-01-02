#!/usr/bin/env python3
"""Every worker is told it is the worker, and nothing Ringer records changes."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

NOTE = (
    "[Worker role: added by ringer.py]\n"
    "You are the worker for the one task below. You were already chosen for it and you are already "
    "running. Nobody is standing by to answer questions, so carry the task through to the end on your "
    "own. Material about Ringer, swarms, manifests or other agent workflows describes how other "
    "sessions are run, whether you meet it in this repository or your own tools offer it as a skill or "
    "playbook. Unless the task below is about that material itself, leave it unloaded, and do not plan "
    "or start work for other agents. Your whole job is the task below.\n"
    "[End worker role]\n\n"
)
SPEC = "  Write result.txt.\n\nKeep caf\u00e9 and 'quotes' as they are.\n"
# The first attempt leaves no result.txt.
WORKER = """
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
count = len(list(root.glob("worker-*.json")))
(root / f"worker-{count}.json").write_text(json.dumps({"argv": sys.argv[1:], "marker": os.environ.get("RINGER_WORKER")}))
Path("answer.md").write_text("answer")
if count:
    Path("result.txt").write_text("done")
"""
NEEDS_RETRY = "test -f result.txt || { echo no result.txt; exit 1; }"
PROFILE = """---
model: fake-model
profile_version: 1.0.0
---

## R1 \u00b7 look-first

```yaml
id: look-first
status: confirmed
audience: worker
```

**Inject:** Look before you edit.
"""


class RoleNoteTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="ringer-role-note-")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()

    def setup_root(self, name: str = "a", worker: str = "", steering: bool = False) -> Path:
        root = self.temp / name
        (root / "home").mkdir(parents=True)
        (root / "worker.py").write_text(WORKER, encoding="utf-8")
        if steering:
            (root / "steering" / "profiles").mkdir(parents=True)
            (root / "steering" / "profiles" / "fake-model.md").write_text(PROFILE, encoding="utf-8")
            worker += f"[steering]\ndir = {json.dumps(str(root / 'steering'))}\n"
        (root / "config.toml").write_text(
            f"state_dir = {json.dumps(str(root / 'state'))}\nallow_full_access = true\n{worker}"
            f"[eval]\nbackend = \"jsonl\"\njsonl_path = {json.dumps(str(root / 'runs.jsonl'))}\n"
            f"[engines.fake]\nbin = {json.dumps(sys.executable)}\nmodel_default = \"fake-model\"\n"
            f"args_template = {json.dumps([str(root / 'worker.py'), '{access_args}', '{engine_args}', '{spec}'])}\n"
            "sandbox_args = [\"--sandboxed\"]\nfull_access_args = [\"--full\"]\n",
            encoding="utf-8",
        )
        return root

    def env(self, root: Path) -> dict[str, str]:
        env = os.environ | {
            "HOME": str(root / "home"),
            "RINGER_HOME": str(root / "ringer-home"),
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "RINGER_NO_HUD": "1",
            "RINGER_NO_SELF_UPDATE": "1",
            "RINGER_NO_CATALOG_REFRESH": "1",
        }
        # A Ringer worker may be the one running this suite.
        for name in ("RINGER_WORKER", "RINGER_STEERING_DIR", "RINGER_CONFIG"):
            env.pop(name, None)
        return env

    def command(self, root: Path, *args: str) -> list[str]:
        return [sys.executable, str(ROOT / "ringer.py"), *args, "--config", str(root / "config.toml")]

    def ringer(self, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(root, *args), cwd=root, env=self.env(root), text=True, capture_output=True, timeout=60
        )

    def manifest(self, root: Path, task: dict[str, object] | None = None, **run: object) -> str:
        fields = {"key": "t1", "engine": "fake", "spec": SPEC, "check": "true", **(task or {})}
        data = {"run_name": "role-note", "workdir": str(root / "work"), "tasks": [fields], **run}
        (root / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
        return str(root / "manifest.json")

    def run_task(
        self, root: Path, task: dict[str, object] | None = None, code: int = 0, **run: object
    ) -> subprocess.CompletedProcess[str]:
        proc = self.ringer(root, "run", self.manifest(root, task, **run), "--no-dashboard", "--identity", "t")
        self.assertEqual(code, proc.returncode, proc.stdout + proc.stderr)
        return proc

    def workers(self, root: Path) -> list[dict[str, object]]:
        return [json.loads(path.read_text()) for path in sorted(root.glob("worker-*.json"))]

    def prompts(self, root: Path) -> list[str]:
        return [worker["argv"][-1] for worker in self.workers(root)]

    def log(self, root: Path) -> str:
        return (root / "work" / "t1" / "worker.log").read_bytes().decode().replace("\r\n", "\n")

    def test_first_attempt_is_the_note_then_the_spec(self) -> None:
        root = self.setup_root()
        self.run_task(root)
        self.assertEqual([NOTE + SPEC], self.prompts(root))
        self.assertIn(f"{shlex.quote(NOTE + SPEC)} < /dev/null\n", self.log(root))

    def test_retry_holds_the_note_and_the_spec_once(self) -> None:
        for name, worker, note in (("on", "", NOTE), ("off", "[worker]\nrole_note = false\n", "")):
            with self.subTest(name):
                root = self.setup_root(name, worker)
                self.run_task(root, {"check": NEEDS_RETRY})
                first, second = self.prompts(root)
                self.assertEqual(note + SPEC, first)
                self.assertEqual(f"{note}{SPEC}\n\nPrevious attempt failed: no result.txt. Fix it.", second)

    def test_note_comes_before_the_steering_block(self) -> None:
        root = self.setup_root(steering=True)
        self.run_task(root, {"check": NEEDS_RETRY})
        block = (
            "[Steering profile fake-model v1.0.0 \u2014 auto-injected by ringer.py]\n"
            "- Look before you edit.\n[End steering profile]\n\n"
        )
        first, second = self.prompts(root)
        self.assertEqual(NOTE + block + SPEC, first)
        self.assertEqual(f"{NOTE}{block}{SPEC}\n\nPrevious attempt failed: no result.txt. Fix it.", second)
        state = json.loads(next((root / "state" / "runs").glob("*.json")).read_text())
        self.assertEqual(["look-first"], state["tasks"][0]["steering"]["rule_ids"])

    def test_switch_off_sends_todays_prompt(self) -> None:
        root = self.setup_root(worker="[worker]\nrole_note = false\n")
        self.run_task(root)
        self.assertEqual([{"argv": ["--sandboxed", SPEC], "marker": "1"}], self.workers(root))
        self.assertNotIn("[Worker role", self.log(root))

    def test_switch_must_be_a_boolean(self) -> None:
        for text, message in (
            ('[worker]\nrole_note = "false"\n', "worker.role_note must be true or false, got str 'false'"),
            ("[worker]\nrole_note = 0\n", "worker.role_note must be true or false, got int 0"),
            ("worker = false\n", "worker must be a TOML table"),
        ):
            with self.subTest(text):
                path = self.temp / "bad.toml"
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    ringer.AppConfig.load(path)
                self.assertEqual(message, str(caught.exception))

    def test_only_workers_carry_the_marker(self) -> None:
        for name, full_access in (("sandboxed", False), ("full", True)):
            with self.subTest(name):
                root = self.setup_root(name)

                def record(what: str) -> str:
                    return f"echo \"{what}=$RINGER_WORKER\" >> {shlex.quote(str(root / 'env'))}"

                task = {
                    "full_access": full_access,
                    "check": f"{record('check')}; {NEEDS_RETRY}",
                    "known_bad": record("bad"),
                    "known_good": f"{record('good')}; touch result.txt",
                }
                self.run_task(root, task, integration_check=record("integration"))
                self.assertEqual(
                    [("--full" if full_access else "--sandboxed", "1")] * 2,
                    [(worker["argv"][0], worker["marker"]) for worker in self.workers(root)],
                )
                for mode in ("--prove-fail", "--prove-pass"):
                    proc = self.ringer(root, "run", self.manifest(root, task), mode)
                    self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
                self.assertEqual(
                    ["check=", "check=", "integration=", "bad=", "check=", "good=", "check="],
                    (root / "env").read_text().split(),
                )

    def test_records_keep_the_authors_spec(self) -> None:
        root = self.setup_root()
        self.run_task(root)
        self.assertEqual([NOTE + SPEC], self.prompts(root))
        state = json.loads(next((root / "state" / "runs").glob("*.json")).read_text())
        self.assertEqual(SPEC, state["tasks"][0]["spec"])
        rows = [json.loads(line) for line in (root / "runs.jsonl").read_text().splitlines()]
        self.assertEqual([SPEC], [row["spec"] for row in rows])
        pages = {path: path.read_text() for path in (root / "state" / "artifacts").rglob("*.html")}
        self.assertTrue(any("Write result.txt." in page for page in pages.values()), list(pages))
        for path, page in pages.items():
            # The work log page shows the real command, as worker.log does.
            if "<title>Work log</title>" not in page:
                self.assertNotIn("Your whole job is the task below", page, path)
        proc = self.ringer(root, "run", self.manifest(root), "--dry-run")
        self.assertIn(shlex.quote(SPEC), proc.stdout)
        self.assertNotIn("[Worker role", proc.stdout)

    def test_redaction_still_hides_the_spec(self) -> None:
        # "task below" is also in the note: the gaps it left there would give it away.
        for name, spec in (("long", "PRIVATE PHRASE 82"), ("short", "task below")):
            with self.subTest(spec):
                root = self.setup_root(name)
                self.run_task(root, {"spec": spec, "redact_spec": True, "engine_args": [f"--title={spec}"]})
                self.assertEqual([NOTE + spec], self.prompts(root))
                command = next(line for line in self.log(root).splitlines() if "[ringer.py] command:" in line)
                self.assertTrue(
                    command.endswith(
                        " --sandboxed '--title=[request packet omitted]' '[request packet omitted]' < /dev/null"
                    ),
                    command,
                )

    def test_ask_worker_gets_the_note(self) -> None:
        root = self.setup_root()
        proc = self.ringer(root, "ask", "What ships?", "--engine", "fake", "--workdir", str(root / "ask"))
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        state = json.loads(next((root / "state" / "runs").glob("*.json")).read_text())
        self.assertIn("What ships?", state["tasks"][0]["spec"])
        self.assertEqual([NOTE + state["tasks"][0]["spec"]], self.prompts(root))

    def test_pilot_revision_gets_the_note_once(self) -> None:
        root = self.setup_root()
        manifest = self.manifest(root, pilot="t1", pilot_wait_s=30)
        proc = subprocess.Popen(
            self.command(root, "run", manifest, "--no-dashboard", "--identity", "t"),
            cwd=root, env=self.env(root), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            for revisions, decision in enumerate((("revise", "--note", "Use a comma"), ("approve",))):
                run_id = self.wait_for_pilot(root, proc, revisions)
                sent = self.ringer(root, decision[0], run_id, *decision[1:])
                self.assertEqual(0, sent.returncode, sent.stdout + sent.stderr)
            output, _ = proc.communicate(timeout=30)
            self.assertEqual(0, proc.returncode, output)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
        revised = f"{NOTE}{SPEC}\n\nPrevious attempt failed: Use a comma. Fix it."
        self.assertEqual([NOTE + SPEC, revised], self.prompts(root))

    def wait_for_pilot(self, root: Path, proc: subprocess.Popen[str], revisions: int) -> str:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and proc.poll() is None:
            for path in (root / "state" / "runs").glob("*.json"):
                state = json.loads(path.read_text())
                pilot = state.get("pilot") or {}
                if pilot.get("status") == "awaiting" and (pilot.get("revisions") or 0) == revisions:
                    return state["run_id"]
            time.sleep(0.05)
        self.fail("the pilot did not wait for a decision")


if __name__ == "__main__":
    unittest.main()
