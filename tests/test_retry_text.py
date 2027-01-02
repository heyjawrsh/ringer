#!/usr/bin/env python3
"""A retry prompt quotes the check's output, then only what the worker printed in the failed attempt."""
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

from ringer import WORKER_ROLE_NOTE, build_failure_context  # noqa: E402

HEADER = (
    "\n[ringer.py] attempt {n} started 2027-01-01T00:00:00+00:00\n"
    "[ringer.py] engine: fake\n"
    "[ringer.py] command: fake 'Write a.txt.\nThen stop.' < /dev/null\n"
)
FOOTER = "\n[ringer.py] worker timed out after 5s\n[ringer.py] attempt {n} exited rc=0\n"


class FailureContextTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="ringer-retry-text-")
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name).resolve() / "t1.worker.log"

    def attempt(self, output: str, n: int = 1) -> tuple[os.stat_result, os.stat_result]:
        """Append one attempt to the log and return where its output starts and ends."""
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(HEADER.format(n=n))
            fh.flush()
            start = self.log.stat()
            fh.write(output)
            fh.flush()
            end = self.log.stat()
            fh.write(FOOTER.format(n=n))
        return start, end

    def context(self, output: str, check: str = "FAIL: no") -> str:
        return build_failure_context(self.log, check, self.attempt(output))

    def test_check_output_comes_first_then_the_worker_output(self) -> None:
        self.assertEqual("FAIL: no\none\ntwo\nthree", self.context("one\ntwo\nthree\n"))

    def test_silent_worker_leaves_the_check_output_alone(self) -> None:
        for output in ("", "\n", " \n\n"):
            with self.subTest(output=output):
                self.assertEqual("FAIL: no", self.context(output, "FAIL: no\n"))

    def test_silent_check_leaves_the_worker_output_alone(self) -> None:
        self.assertEqual("one", self.context("one\n", ""))

    def test_line_the_worker_printed_with_ringers_prefix_is_kept(self) -> None:
        self.assertEqual(
            "FAIL: no\n[ringer.py] hello\n[ringer.py] attempt 1 exited rc=0",
            self.context("[ringer.py] hello\n[ringer.py] attempt 1 exited rc=0\n"),
        )

    def test_earlier_and_later_attempts_are_left_out(self) -> None:
        self.attempt("from one\n", 1)
        span = self.attempt("from two\n", 2)
        self.attempt("from three\n", 3)
        self.assertEqual("FAIL: no\nfrom two", build_failure_context(self.log, "FAIL: no", span))

    def test_worker_output_keeps_its_line_and_byte_limits(self) -> None:
        lines = [f"line {i}" for i in range(50)]
        self.assertEqual("\n".join(["FAIL: no", *lines[10:]]), self.context("\n".join(lines) + "\n"))
        # Two bytes each, so 6,000 bytes are 3,000 characters.
        self.assertEqual("FAIL: no\n" + "\u00e9" * 3000, self.context("\u00e9" * 4000))

    def test_only_the_worker_output_shrinks_to_fit(self) -> None:
        for size in (3990, 5998, 5999, 6000, 7000):
            with self.subTest(check_chars=size):
                check = "FAIL: " + "c" * (size - 6)
                tail = "".join(chr(97 + i % 26) for i in range(5900))
                room = max(0, 6000 - size - 1)
                expected = f"{check}\n{tail[-room:]}" if room else check
                self.assertEqual(expected, self.context(tail, check))

    def test_timeout_line_comes_first_and_is_never_cut(self) -> None:
        line = "[ringer.py] worker timed out after 5s"
        for check, output, expected in (
            ("", "", line),
            ("FAIL: no\n", "", f"{line}\nFAIL: no"),
            ("", "one\n", f"{line}\none"),
            ("FAIL: no\n", "one\n", f"{line}\nFAIL: no\none"),
            ("c" * 3990, "w" * 5900, f"{line}\n{'c' * 3990}\n" + "w" * (6000 - len(line) - 3990 - 2)),
            ("c" * 6000, "one\n", f"{line}\n{'c' * 6000}"),
        ):
            with self.subTest(check_chars=len(check), output_chars=len(output)):
                self.assertEqual(expected, build_failure_context(self.log, check, self.attempt(output), 5))

    def test_log_that_is_a_link_or_another_file_is_not_quoted(self) -> None:
        span = self.attempt("one\n")
        other = self.log.with_name("other")
        other.write_text("not printed by the worker\n" * 50, encoding="utf-8")
        self.log.unlink()
        self.log.symlink_to(other)
        self.assertEqual("FAIL: no", build_failure_context(self.log, "FAIL: no", span))
        self.log.unlink()
        # Make sure the new file cannot be given the old one's inode number.
        self.assertNotEqual(span[0].st_ino, other.stat().st_ino)
        other.rename(self.log)
        self.assertEqual("FAIL: no", build_failure_context(self.log, "FAIL: no", span))


class RealRunTests(unittest.TestCase):
    """Runs with a fake engine that records each prompt it receives."""

    def run_task(
        self, worker: str, check: str, *, spec: str = "Write a.txt.", max_attempts: int = 2,
        timeout_s: int = 30, engine: str = "", config: str = "", check_exit: int = 1,
    ) -> tuple[list[str], str]:
        """Return the prompts of a task whose check always ends the same way, and its worker log."""
        temp = tempfile.TemporaryDirectory(prefix="ringer-retry-text-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        for name in ("home", "prompts", "steering"):
            (root / name).mkdir()
        (root / "check.txt").write_text(check, encoding="utf-8")
        (root / "worker.py").write_text(
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "prompts = Path(__file__).with_name('prompts')\n"
            "attempt = len(list(prompts.iterdir())) + 1\n"
            "(prompts / str(attempt)).write_bytes(sys.argv[-1].encode())\n"
            + worker,
            encoding="utf-8",
        )
        (root / "config.toml").write_text(
            f"state_dir = {json.dumps(str(root / 'state'))}\n"
            f"[eval]\nbackend = \"jsonl\"\njsonl_path = {json.dumps(str(root / 'runs.jsonl'))}\n"
            "[artifact]\nenabled = false\n"
            + config.format(root=root) +
            f"[engines.fake]\nbin = {json.dumps(sys.executable)}\n"
            f"args_template = [{json.dumps(str(root / 'worker.py'))}, \"{{spec}}\"]\n"
            "sandbox_args = []\nfull_access_args = []\n" + engine,
            encoding="utf-8",
        )
        task = {
            "key": "t1", "engine": "fake", "spec": spec, "max_attempts": max_attempts,
            "timeout_s": timeout_s, "check": f"cat '{root / 'check.txt'}'; exit {check_exit}",
        }
        (root / "manifest.json").write_text(
            json.dumps({"run_name": "retry-text", "workdir": str(root / "work"), "tasks": [task]}),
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
            [sys.executable, str(ROOT / "ringer.py"), "run", str(root / "manifest.json"),
             "--config", str(root / "config.toml"), "--no-dashboard", "--identity", "retry-text-test"],
            cwd=root, env=env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(check_exit, proc.returncode, proc.stdout + proc.stderr)
        prompts = [(root / "prompts" / str(n)).read_bytes().decode() for n in range(1, max_attempts + 1)]
        self.assertEqual(max_attempts, len(list((root / "prompts").iterdir())))
        self.assertEqual(f"{WORKER_ROLE_NOTE}\n\n{spec}", prompts[0])
        state_path, = (root / "state" / "runs").glob("*.json")
        task_state, = json.loads(state_path.read_text(encoding="utf-8"))["tasks"]
        return prompts, Path(task_state["log_path"]).read_text(encoding="utf-8")

    def retry(self, context: str, spec: str = "Write a.txt.") -> str:
        return f"{WORKER_ROLE_NOTE}\n\n{spec}\n\nPrevious attempt failed: {context}. Fix it."

    def test_silent_worker(self) -> None:
        prompts, _ = self.run_task("", "FAIL: a.txt is missing\n")
        self.assertEqual(self.retry("FAIL: a.txt is missing"), prompts[1])

    def test_multi_line_spec_is_not_repeated(self) -> None:
        spec = "Write a.txt.\n\nIt's one line:\n  \"hello\"\nThen stop."
        prompts, _ = self.run_task("print('done')\n", "FAIL: a.txt is missing\n", spec=spec)
        self.assertEqual(self.retry("FAIL: a.txt is missing\ndone", spec), prompts[1])

    def test_worker_that_prints_three_lines(self) -> None:
        prompts, _ = self.run_task("print('one\\ntwo\\nthree')\n", "FAIL: a.txt is missing\n")
        self.assertEqual(self.retry("FAIL: a.txt is missing\none\ntwo\nthree"), prompts[1])

    def test_check_failure_is_read_before_a_long_json_ending(self) -> None:
        worker = "print(json.dumps({f'key{i}': i for i in range(118)}, indent=2))\n"
        lines = json.dumps({f"key{i}": i for i in range(118)}, indent=2).splitlines()
        self.assertEqual(120, len(lines))
        prompts, _ = self.run_task(worker, "FAIL: a.txt is missing\n")
        self.assertEqual(self.retry("\n".join(["FAIL: a.txt is missing", *lines[-40:]])), prompts[1])

    def test_long_check_output_is_whole_and_the_worker_output_shrinks(self) -> None:
        check = "FAIL: a.txt is wrong\n" + "\n".join(f"row {i:03} {'c' * 90}" for i in range(41))[:3969]
        self.assertEqual(3990, len(check))
        worker = "print('\\n'.join(f'{i:03} ' + 'w' * 130 for i in range(60)))\n"
        tail = "\n".join(f"{i:03} " + "w" * 130 for i in range(60))
        prompts, _ = self.run_task(worker, check)
        self.assertEqual(self.retry(f"{check}\n{tail[-(6000 - 3990 - 1):]}"), prompts[1])

    def test_worker_line_with_ringers_prefix_is_kept(self) -> None:
        prompts, _ = self.run_task("print('[ringer.py] hello')\n", "FAIL: a.txt is missing\n")
        self.assertEqual(self.retry("FAIL: a.txt is missing\n[ringer.py] hello"), prompts[1])

    def test_third_attempt_quotes_only_the_second(self) -> None:
        prompts, _ = self.run_task("print('said in', attempt)\n", "FAIL: a.txt is missing\n", max_attempts=3)
        self.assertEqual(
            [self.retry(f"FAIL: a.txt is missing\nsaid in {n}") for n in (1, 2)], prompts[1:]
        )

    def test_timed_out_attempt_adds_only_the_timeout_line(self) -> None:
        prompts, log = self.run_task(
            "print('reported model: other\\nhalf done', flush=True)\nif attempt == 1: time.sleep(60)\n",
            "FAIL: a.txt is missing\n",
            timeout_s=5,
            engine="model_default = \"expected\"\nmodel_report_regex = 'reported model: (\\S+)'\n",
            config="[steering]\ndir = \"{root}/steering\"\n",
        )
        for line in ("steering: ", "attempt 1 started ", "engine: ", "command: ", "worker timed out ",
                     "attempt 1 exited ", "identity: "):
            self.assertIn(f"[ringer.py] {line}", log)
        self.assertEqual(
            self.retry("[ringer.py] worker timed out after 5s\nFAIL: a.txt is missing\n"
                       "reported model: other\nhalf done"),
            prompts[1],
        )

    def test_silent_timed_out_worker_with_a_silent_check(self) -> None:
        prompts, log = self.run_task("if attempt == 1: time.sleep(60)\n", "", timeout_s=5, check_exit=0)
        self.assertIn("\n[ringer.py] worker timed out after 5s\n", log)
        self.assertEqual(self.retry("[ringer.py] worker timed out after 5s"), prompts[1])

    def test_attempt_that_did_not_time_out_has_no_timeout_line(self) -> None:
        prompts, _ = self.run_task(
            "if attempt == 1: time.sleep(60)\n", "FAIL: a.txt is missing\n", timeout_s=5, max_attempts=3
        )
        self.assertEqual(
            [self.retry("[ringer.py] worker timed out after 5s\nFAIL: a.txt is missing"),
             self.retry("FAIL: a.txt is missing")],
            prompts[1:],
        )


if __name__ == "__main__":
    unittest.main()
