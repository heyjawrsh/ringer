#!/usr/bin/env python3
"""The hourly update check runs in the background and never delays a command."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

GIT_WRAPPER = """#!/bin/sh
if [ "$3" = fetch ]; then
  echo "$$" >> "{root}/pids"
  echo start >> "{root}/fetches"
  sleep "$(cat "{root}/delay")" &
  echo "$!" >> "{root}/pids"
  wait
  echo end >> "{root}/fetches"
fi
exec "{git}" "$@"
"""


class BackgroundUpdateCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.addCleanup(self._wait_until_idle)
        self.origin = self.root / "origin.git"
        self.upstream = self.root / "upstream"
        self.checkout = self.root / "checkout"
        self.state_path = self.root / "state" / "self-update.json"
        self._git("init", "--bare", "--initial-branch=main", str(self.origin))
        self._git("init", "--initial-branch=main", str(self.upstream))
        for key, value in (("name", "Ringer Test"), ("email", "ringer@example.test")):
            self._git("-C", str(self.upstream), "config", f"user.{key}", value)
        # A short timeout keeps the hung fetch test quick.
        source = (ROOT / "ringer.py").read_text(encoding="utf-8")
        source, count = re.subn(
            r"(?m)^SELF_UPDATE_FETCH_TIMEOUT_S = \d+$", "SELF_UPDATE_FETCH_TIMEOUT_S = 5", source
        )
        self.assertEqual(1, count)
        (self.upstream / "ringer.py").write_text(source, encoding="utf-8")
        shutil.copytree(ROOT / "registry", self.upstream / "registry")
        self._git("-C", str(self.upstream), "add", ".")
        self._git("-C", str(self.upstream), "commit", "-m", "initial")
        self._git("-C", str(self.upstream), "remote", "add", "origin", str(self.origin))
        self._git("-C", str(self.upstream), "push", "-u", "origin", "main")
        self._git("clone", str(self.origin), str(self.checkout))

        wrapper = self.root / "bin" / "git"
        wrapper.parent.mkdir()
        wrapper.write_text(
            GIT_WRAPPER.format(root=self.root, git=shutil.which("git")), encoding="utf-8"
        )
        wrapper.chmod(0o755)
        self._set_delay(0.2)
        (self.root / "config.toml").write_text(
            f'state_dir = "{self.root / "state"}"\n', encoding="utf-8"
        )
        (self.root / "manifest.json").write_text(
            json.dumps(
                {
                    "run_name": "update-check",
                    "workdir": str(self.root / "work"),
                    "tasks": [
                        {
                            "key": "a",
                            "task_type": "code-feature",
                            "spec": "Create output.txt in the task folder. " * 10,
                            "check": "test -s output.txt || { echo missing; exit 1; }",
                            "verified": "output.txt exists and is not empty",
                            "expect_files": ["output.txt"],
                            "known_bad": "touch output.txt",
                            "known_good": "echo made > output.txt",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("RINGER_", "GIT_"))
        }
        self.env.update(
            HOME=str(self.root),
            XDG_CONFIG_HOME=str(self.root / "xdg"),
            RINGER_HOME=str(self.root / "home"),
            PATH=f"{wrapper.parent}{os.pathsep}{self.env['PATH']}",
        )
        self.command = [
            sys.executable,
            str(self.checkout / "ringer.py"),
            "--config",
            str(self.root / "config.toml"),
            "lint",
            str(self.root / "manifest.json"),
        ]

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True, timeout=20
        ).stdout.strip()

    def _set_delay(self, seconds: float) -> None:
        (self.root / "delay").write_text(str(seconds), encoding="utf-8")

    def _head(self) -> str:
        return self._git("-C", str(self.checkout), "rev-parse", "HEAD")

    def _push_update(self) -> str:
        target = self.upstream / "ringer.py"
        text = target.read_text(encoding="utf-8")
        self.assertIn('f"lint: clean (', text)
        target.write_text(text.replace('f"lint: clean (', 'f"lint: v2 clean ('), encoding="utf-8")
        self._git("-C", str(self.upstream), "commit", "-am", "update")
        self._git("-C", str(self.upstream), "push", "origin", "main")
        return self._git("-C", str(self.upstream), "rev-parse", "HEAD")

    def _run(self, **env: str) -> subprocess.CompletedProcess[str]:
        # Capturing through pipes also proves that nothing keeps them open.
        result = subprocess.run(
            self.command, env={**self.env, **env}, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return result

    def _fetches(self) -> list[str]:
        path = self.root / "fetches"
        return path.read_text(encoding="utf-8").split() if path.exists() else []

    def _entry(self) -> dict[str, object]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))[str(self.checkout)]

    def _age_last_check(self) -> None:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        old = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
        state[str(self.checkout)]["last_check"] = old.isoformat()
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def _leftovers(self) -> list[str]:
        """Processes from this test's folder, plus the fetches and sleeps it recorded."""
        pids = self.root / "pids"
        recorded = set(pids.read_text(encoding="utf-8").split()) if pids.exists() else set()
        listing = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,stat=,command="], capture_output=True, text=True, check=True
        ).stdout.splitlines()
        return [
            line
            for line in listing
            if str(self.root) in line or line.split(None, 1)[0] in recorded
        ]

    def _children(self) -> set[str]:
        """Pids of this process's children, zombies included, without the ps itself."""
        process = subprocess.Popen(
            ["ps", "-axo", "pid=,ppid="], stdout=subprocess.PIPE, text=True
        )
        listing = process.communicate()[0].splitlines()
        pairs = [line.split() for line in listing]
        return {pid for pid, ppid in pairs if ppid == str(os.getpid())} - {str(process.pid)}

    def _wait_for(self, condition, what: str, timeout: float = 20) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for {what}; still running: {self._leftovers()}")
            time.sleep(0.05)

    def _wait_until_idle(self) -> None:
        self._wait_for(lambda: not self._leftovers(), "background work to end")

    def _check_in_background(self) -> None:
        """Run one due command and let the check it starts finish."""
        self._run()
        self._wait_until_idle()

    def test_due_command_returns_before_the_slow_fetch_ends(self) -> None:
        self._set_delay(3)
        result = self._run()
        self.assertNotIn("end", self._fetches())
        self.assertIn("lint: clean", result.stdout)
        self.assertNotIn("self-update", result.stderr)
        self._wait_for(lambda: self._fetches() == ["start", "end"], "the fetch to end")
        self._wait_until_idle()
        self.assertEqual("up to date", self._entry()["reason"])
        self.assertEqual(0, self._entry()["behind"])

    def test_available_update_applies_on_the_next_command(self) -> None:
        old = self._head()
        new = self._push_update()
        self._check_in_background()
        self.assertEqual(old, self._head(), "the background check must only fetch")
        self.assertEqual(1, self._entry()["behind"])
        self._age_last_check()
        fetched_at = self._entry()["last_check"]

        result = self._run()
        self.assertEqual(new, self._head())
        self.assertRegex(
            result.stderr,
            r"\[ringer\] self-update: applied 1 commit\(s\) [0-9a-f]+\.\.[0-9a-f]+; restarting\n",
        )
        self.assertIn("lint: v2 clean", result.stdout)
        self.assertEqual("applied", self._entry()["reason"])
        self.assertEqual(["start", "end"], self._fetches())
        # Applying is not a check: the next one is due when it would have been.
        self.assertEqual(fetched_at, self._entry()["last_check"])
        self.assertNotIn("self-update", self._run().stderr)
        self._wait_for(lambda: len(self._fetches()) == 4, "the next check")

    def test_blocked_update_is_announced_once_on_the_next_command(self) -> None:
        old = self._head()
        self._push_update()
        with (self.checkout / "ringer.py").open("a", encoding="utf-8") as handle:
            handle.write("# local edit\n")
        self._check_in_background()
        result = self._run()
        self.assertIn(
            "[ringer] self-update: 1 commit(s) behind; tracked files are modified\n",
            result.stderr,
        )
        self.assertIn("lint: clean", result.stdout)
        self.assertEqual(old, self._head())
        self.assertNotIn("self-update", self._run().stderr)

    def test_block_that_appears_after_the_fetch_is_respected(self) -> None:
        old = self._head()
        self._push_update()
        self._check_in_background()
        self._git("-C", str(self.checkout), "switch", "-c", "feature")
        self.assertIn("current branch is feature, not main", self._run().stderr)
        self.assertEqual(old, self._head())

    def test_disabled_by_environment_starts_nothing(self) -> None:
        self._run(RINGER_NO_SELF_UPDATE="1")
        self.assertEqual([], self._leftovers())
        self.assertEqual([], self._fetches())
        self.assertFalse(self.state_path.exists())

        self._push_update()
        self._check_in_background()
        old = self._head()
        self.assertNotIn("self-update", self._run(RINGER_NO_SELF_UPDATE="1").stderr)
        self.assertEqual(old, self._head())

    def test_five_commands_at_once_start_one_fetch(self) -> None:
        self._set_delay(3)
        processes = [
            subprocess.Popen(
                self.command, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            for _ in range(5)
        ]
        self.assertEqual([0] * 5, [process.wait(timeout=30) for process in processes])
        self._wait_for(lambda: "end" in self._fetches(), "the fetch to end")
        self._wait_until_idle()
        self.assertEqual(["start", "end"], self._fetches())

    def test_slow_fetch_is_not_repeated_inside_the_interval(self) -> None:
        self._set_delay(3)
        self._run()
        self._run()
        self.assertNotIn("end", self._fetches())
        self._wait_until_idle()
        self.assertEqual(["start", "end"], self._fetches())

    def test_failed_fetch_waits_for_the_next_interval(self) -> None:
        self._set_delay(0)
        self._git("-C", str(self.checkout), "remote", "set-url", "origin", str(self.root / "gone"))
        self._check_in_background()
        self.assertIn("fetch failed", str(self._entry()["error"]))
        self._check_in_background()
        self.assertEqual(1, self._fetches().count("start"))
        self._age_last_check()
        self._check_in_background()
        self.assertEqual(2, self._fetches().count("start"))

    def test_hung_fetch_times_out_and_leaves_nothing_running(self) -> None:
        self._set_delay(60)
        self._run()
        self._wait_for(lambda: self._entry().get("error"), "the timeout to be recorded")
        self.assertIn("timed out", str(self._entry()["error"]))
        self._wait_for(lambda: not self._leftovers(), "the hung fetch to be stopped", timeout=5)

    def test_unwritable_state_folder_still_checks_in_the_foreground(self) -> None:
        new = self._push_update()
        self.state_path.parent.mkdir()
        self.state_path.parent.chmod(0o500)
        self.addCleanup(self.state_path.parent.chmod, 0o700)
        self.assertIn("applied 1 commit(s)", self._run().stderr)
        self.assertEqual(new, self._head())

    def test_long_lived_command_keeps_no_zombie(self) -> None:
        self._set_delay(0)
        config = ringer.AppConfig.load(self.root / "config.toml")
        before = self._children()  # Other tests in this process may have left some.
        result = ringer.maybe_self_update(
            self.command[1:],
            config=config,
            background=True,
            repo_dir=self.checkout,
            script_path=self.checkout / "ringer.py",
            environ=self.env,
        )
        self.assertEqual("checking", result.status)
        self.assertTrue(self._children() - before, "the check should be our child")
        self._wait_for(lambda: self._fetches() == ["start", "end"], "the fetch to end")

        self._wait_for(lambda: self._children() <= before, "the finished check to be reaped", timeout=5)

    def test_background_check_finishes_without_process_groups(self) -> None:
        config = ringer.AppConfig.load(self.root / "config.toml")
        with mock.patch.object(ringer, "perform_self_update") as perform, mock.patch.object(
            os, "killpg"
        ), mock.patch.object(os, "getpgrp"):
            # Windows has neither function; the patches put them back afterwards.
            del os.killpg, os.getpgrp
            ringer.run_background_update_check(config, self.command[1:])
        perform.assert_called_once()
        self.assertTrue(hasattr(os, "killpg"))


if __name__ == "__main__":
    unittest.main()
