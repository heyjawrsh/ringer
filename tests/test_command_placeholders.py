#!/usr/bin/env python3
"""Only an engine template's own placeholders are filled, never text inside a value."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ringer import WORKER_ROLE_NOTE, EngineConfig, build_worker_command  # noqa: E402

# The backslashes catch a fill that reads the value as a regex replacement.
SPEC = (
    'Write "--model", "{model}" and "--dir", "{taskdir}" to sample.json.\n'
    'Keep {spec}, {engine_args}, {{model}}, {other}, \\1, \\g<0> and caf\u00e9 as they are.\n'
)


def build(*template: str, spec: str = "do it", taskdir: str = "/tmp/t", model: str = "sonnet") -> list[str]:
    engine = EngineConfig(
        name="fake",
        bin="fake",
        args_template=template,
        full_access_args=("--full",),
        sandbox_args=("--sandbox",),
        token_regex=None,
    )
    return build_worker_command(
        engine,
        taskdir=Path(taskdir),
        spec=spec,
        full_access=False,
        engine_args=("--extra",),
        model=model,
    )[1:]


class CommandPlaceholderTests(unittest.TestCase):
    def test_placeholder_text_in_the_spec_is_kept(self) -> None:
        for text in ("{model}", "{taskdir}", "{spec}", SPEC):
            with self.subTest(text):
                self.assertEqual([text], build("{spec}", spec=text))
                self.assertEqual([f"sonnet:{text}:/tmp/t"], build("{model}:{spec}:{taskdir}", spec=text))

    def test_placeholder_text_in_the_task_folder_is_kept(self) -> None:
        for name in ("{model}", "{spec}", "{taskdir}"):
            with self.subTest(name):
                self.assertEqual(
                    [f"/tmp/{name}", f"--dir=/tmp/{name}", "do it"],
                    build("{taskdir}", "--dir={taskdir}", "{spec}", taskdir=f"/tmp/{name}"),
                )

    def test_placeholder_text_in_the_model_is_kept(self) -> None:
        for model in ("{spec}", "{taskdir}", "{model}"):
            with self.subTest(model):
                self.assertEqual([model, f"{model}:do it"], build("{model}", "{model}:{spec}", model=model))

    def test_backslashes_in_values_are_kept(self) -> None:
        spec, taskdir = r"a\\b \n \1 \g<0>", r"/tmp/a\b\\c"
        self.assertEqual(
            [spec, f"--dir={taskdir}", f"{taskdir}:{spec}"],
            build("{spec}", "--dir={taskdir}", "{taskdir}:{spec}", spec=spec, taskdir=taskdir),
        )

    def test_every_placeholder_in_an_item_is_filled(self) -> None:
        self.assertEqual(
            ["--dir=/tmp/t", "sonnet:do it", "do itdo it", "do it /tmp/t sonnet /tmp/t"],
            build("--dir={taskdir}", "{model}:{spec}", "{spec}{spec}", "{spec} {taskdir} {model} {taskdir}"),
        )
        self.assertEqual(["--model=", ""], build("--model={model}", "{model}", model=""))

    def test_other_template_text_is_unchanged(self) -> None:
        self.assertEqual(
            ["--sandbox", "-m", "sonnet", "--extra", "--sandbox", "--full"],
            build("{access_args}", "{model_args}", "{engine_args}", "{sandbox_args}", "{full_access_args}"),
        )
        literal = ["x{access_args}", "{model_args} ", "{other}", "{}", "{ spec }", "{SPEC}"]
        self.assertEqual(literal, build(*literal))


class RealRunTests(unittest.TestCase):
    def test_worker_gets_the_spec_in_the_manifest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ringer-placeholders-") as temp:
            root = Path(temp).resolve()
            workdir = root / "work-{model}-{spec}"
            (root / "home").mkdir()
            worker = root / "worker.py"
            worker.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "Path(__file__).with_name('argv').write_bytes(b'\\0'.join(map(os.fsencode, sys.argv[1:])))\n",
                encoding="utf-8",
            )
            template = [str(worker), "--model", "{model}", "--dir={taskdir}", "{spec}"]
            config = root / "config.toml"
            config.write_text(
                f"state_dir = {json.dumps(str(root / 'state'))}\n"
                f"[eval]\nbackend = \"jsonl\"\njsonl_path = {json.dumps(str(root / 'runs.jsonl'))}\n"
                "[artifact]\nenabled = false\n"
                f"[engines.fake]\nbin = {json.dumps(sys.executable)}\n"
                f"args_template = {json.dumps(template)}\n"
                "sandbox_args = []\nfull_access_args = []\n",
                encoding="utf-8",
            )
            task = {"key": "t1", "engine": "fake", "model": "sonnet", "spec": SPEC, "check": "true"}
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({"run_name": "placeholders", "workdir": str(workdir), "tasks": [task]}),
                encoding="utf-8",
            )
            env = os.environ | {
                "HOME": str(root / "home"),
                "RINGER_HOME": str(root / "ringer-home"),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "RINGER_NO_HUD": "1",
                "RINGER_NO_SELF_UPDATE": "1",
            }
            proc = subprocess.run(
                [sys.executable, str(ROOT / "ringer.py"), "run", str(manifest), "--config", str(config),
                 "--no-dashboard", "--identity", "placeholder-test"],
                cwd=root, env=env, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
            self.assertEqual(
                [b"--model", b"sonnet", os.fsencode(f"--dir={workdir / 't1'}"),
                 f"{WORKER_ROLE_NOTE}\n\n{SPEC}".encode()],
                (root / "argv").read_bytes().split(b"\0"),
            )


if __name__ == "__main__":
    unittest.main()
