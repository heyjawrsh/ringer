#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

DEFAULT = ringer.DEFAULT_TOKEN_REGEX
OPENCODE = "opencode-json"
CUSTOM = r'"total_tokens"\s*:\s*([0-9]+)'


def event(kind: str, ensure_ascii: bool = True, **part: object) -> str:
    return json.dumps(
        {"type": kind, "part": part}, separators=(",", ":"), ensure_ascii=ensure_ascii
    )


def step(tokens: int, **extra: object) -> str:
    usage = {"input": tokens, "output": 2, "reasoning": 1, "cache": {"read": 9, "write": 3}}
    return event("step_finish", tokens=usage, **extra)


def filler(size: int) -> str:
    line = event("text", text="x" * 1000) + "\n"
    return line * (size // len(line) + 1)


CODEX_LOG = (
    "caf\u00e9 \U0001f600 start\ntokens used\n1,234\n"
    "tokens  used : 5\n\ntokens\tused:\n\n 77,000,1\nTOKENS USED 8,,9,\n"
    "token tokens used none\ntokens tokens used 12\u20283\n\u212a to\u212aens u\u017fed 31\n"
    "tokens used\u00a0\u2003:\u3000 640 tokens used,5 tokens use 4\ntokens used : : 3\ntokens used\n9,876"
).encode()

OPENCODE_LOG = "\n".join(
    [
        "banner tokens used: 41",
        event("step_start"),
        event("text", text='brace } { "quoted" \\ back\\" tokens used 7'),
        step(100, note='tail \\" } {'),
        "  \u00a0" + step(20) + " \u3000",
        step(7) + " trailing junk",
        step(8) + "}",
        step(9)[:-9],
        "{}{" + step(5),
        '{"type":"step_finish","part":[1]}',
        '{"type":"step_\\u0066inish","part":{"tokens":{"input":50}}}',
        event("text", False, text="caf\u00e9 \U0001f600 line\u2028split\u0085here"),
        step(3) + "\u2028" + step(4) + "\u0085" + step(6) + "\u00a0\u00e9",
        '{"\\',
        "[" + step(2) + "]",
        "",
        step(11),
    ]
).encode()

LOGS = {
    "codex": (CODEX_LOG, DEFAULT, None),
    "no regex set": (CODEX_LOG, None, None),
    "opencode": (OPENCODE_LOG, DEFAULT, OPENCODE),
    "opencode without steps": (CODEX_LOG, DEFAULT, OPENCODE),
    "custom regex": (b'{"total_tokens": 5}\ntokens used 9\n"total_tokens"\n:\n612 x', CUSTOM, None),
    "opencode with custom regex": (b'"total_tokens": 5\n' + OPENCODE_LOG, CUSTOM, OPENCODE),
    "broken utf-8": (
        b"\xff\xe2\x80tokens used 1\xc3\n\xf0\x9f" + step(5).encode() + b"\xc2\n"
        + step(6).encode() + b"\xe2\x80\xa8\xed\xa0\x80tokens used 2",
        DEFAULT,
        OPENCODE,
    ),
}


def whole_text_count(data: bytes, regex: str | None, fmt: str | None) -> int | None:
    """What the count was before it became incremental: parse everything again."""
    text = data.decode("utf-8", errors="replace")
    tokens = ringer.parse_opencode_json_tokens(text) if fmt == OPENCODE else None
    return ringer.parse_token_count(text, regex) if tokens is None else tokens


class FakeOutput:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = iter(chunks)
        self.after_chunk = lambda: None
        self.started = False

    async def read(self, _size: int) -> bytes:
        # The reader asks for more only after it has counted the previous chunk.
        if self.started:
            self.after_chunk()
        self.started = True
        return next(self.chunks, b"")


def live_counts(
    chunks: list[bytes], regex: str | None, fmt: str | None
) -> tuple[list[int | None], int | None]:
    """Run chunks through the real _tee_stream; return each shown count and the recorded one."""
    runtime = types.SimpleNamespace(tokens=None)
    capture = ringer.RollingBytes(1_000_000)
    output = FakeOutput(chunks)
    shown: list[int | None] = []
    output.after_chunk = lambda: shown.append(runtime.tokens)
    asyncio.run(
        ringer.RingerRunner._tee_stream(
            types.SimpleNamespace(lock=threading.RLock()),
            types.SimpleNamespace(stdout=output),
            io.BytesIO(),
            capture,
            runtime=runtime,
            token_regex=regex,
            token_format=fmt,
        )
    )
    if hasattr(capture, "tokens"):
        return shown, capture.tokens
    # Before the count was incremental, the recorded one came from the window.
    return shown, whole_text_count(bytes(capture.data), regex, fmt)


def split_at(data: bytes, cuts: list[int]) -> list[bytes]:
    edges = [0, *sorted(set(cuts) - {0, len(data)}), len(data)]
    return [data[a:b] for a, b in zip(edges, edges[1:])]


def in_blocks(data: bytes, size: int = 4096) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


class SameAnswerTests(unittest.TestCase):
    def assert_same(self, data: bytes, chunks: list[bytes], regex: str | None, fmt: str | None) -> None:
        shown, recorded = live_counts(chunks, regex, fmt)
        self.assertEqual(len(shown), len(chunks))
        seen = b""
        expected: int | None = None
        for index, chunk in enumerate(chunks):
            seen += chunk
            count = whole_text_count(seen, regex, fmt)
            expected = expected if count is None else count
            self.assertEqual(shown[index], expected, f"after {seen[-60:]!r}")
        self.assertEqual(seen, data)
        self.assertEqual(recorded, whole_text_count(data, regex, fmt))

    def test_one_byte_at_a_time(self) -> None:
        for name, (data, regex, fmt) in LOGS.items():
            with self.subTest(name):
                self.assert_same(data, in_blocks(data, 1), regex, fmt)

    def test_every_single_split(self) -> None:
        for name, (data, regex, fmt) in LOGS.items():
            with self.subTest(name):
                for cut in range(1, len(data)):
                    self.assert_same(data, split_at(data, [cut]), regex, fmt)

    def test_random_chunks(self) -> None:
        rng = random.Random(22)
        for name, (data, regex, fmt) in LOGS.items():
            with self.subTest(name):
                for _ in range(100):
                    cuts = [rng.randrange(1, len(data)) for _ in range(rng.randint(2, 40))]
                    self.assert_same(data, split_at(data, cuts), regex, fmt)

    def test_random_fragments(self) -> None:
        rng = random.Random(23)
        pieces = [b"tokens", b" ", b"\n", b"used", b":", b"12", b",", b"{", b"}", b'"', b"\\", b"x"]
        pieces += [b"\xc2", b"\x85", b"\xe2\x80", b"\xa8", b"\xc2\xa0", b"\xff", step(5).encode()]
        for _ in range(1500):
            chunks = [rng.choice(pieces) for _ in range(rng.randint(1, 25))]
            fmt = rng.choice([None, OPENCODE])
            with self.subTest(chunks=chunks, fmt=fmt):
                self.assert_same(b"".join(chunks), chunks, DEFAULT, fmt)

    def test_log_just_under_the_window(self) -> None:
        text = step(100) + "\ntokens used 5\n" + filler(960_000) + step(20) + "\ntokens used 6"
        data = text.encode()
        self.assertLess(len(data), 1_000_000)
        for fmt in (None, OPENCODE):
            with self.subTest(fmt=fmt):
                self.assert_same(data, in_blocks(data, 50_021), DEFAULT, fmt)


class LongLogTests(unittest.TestCase):
    def test_opencode_steps_never_leave_the_total(self) -> None:
        text = "\n".join([step(100_000), filler(600_000) + step(20_000), filler(600_000) + step(500)])
        shown, recorded = live_counts(in_blocks(text.encode()), DEFAULT, OPENCODE)
        self.assertEqual(shown, sorted(shown, key=lambda count: count or 0))
        self.assertEqual(shown[-1], 120_500 + 3 * 6)
        self.assertEqual(recorded, shown[-1])

    def test_tool_text_never_replaces_an_old_step(self) -> None:
        text = step(100_000) + "\n" + filler(1_100_000) + event("text", text="tokens used: 7")
        for regex in (DEFAULT, r"tokens used: ([0-9]+)"):
            with self.subTest(regex):
                shown, recorded = live_counts(in_blocks(text.encode()), regex, OPENCODE)
                self.assertEqual(shown[-1], 100_006)
                self.assertEqual(recorded, 100_006)

    def test_custom_regex_still_reads_only_the_window(self) -> None:
        data = b'"total_tokens": 5\n' + b"y" * 1_100_000
        shown, recorded = live_counts(in_blocks(data), CUSTOM, None)
        self.assertEqual(shown[-1], 5)
        self.assertIsNone(recorded)

    def run_worker(self, body: str, fmt: str | None) -> tuple[int | None, int | None]:
        """Run a local fixture worker; return the recorded and the shown count."""
        with tempfile.TemporaryDirectory(prefix="ringer-token-count-") as tmp:
            root = Path(tmp)
            (root / "worker.py").write_text(body, encoding="utf-8")
            config = [
                f"state_dir = {json.dumps(str(root / 'state'))}",
                "allow_full_access = false",
                "[eval]",
                'backend = "jsonl"',
                f"jsonl_path = {json.dumps(str(root / 'runs.jsonl'))}",
                "[engines.fake]",
                f"bin = {json.dumps(sys.executable)}",
                f"args_template = {json.dumps([str(root / 'worker.py'), '{spec}'])}",
                "sandbox_args = []",
                "full_access_args = []",
            ]
            if fmt:
                config.append(f"token_format = {json.dumps(fmt)}")
            (root / "config.toml").write_text("\n".join(config) + "\n", encoding="utf-8")
            task = {"key": "t1", "engine": "fake", "spec": "Print a log.", "check": "true"}
            manifest = {"run_name": "tokens", "workdir": str(root / "work"), "max_parallel": 1, "tasks": [task]}
            (root / "m.json").write_text(json.dumps(manifest), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "ringer.py"), "--config", str(root / "config.toml")]
                + ["run", str(root / "m.json"), "--identity", "test-runner", "--no-dashboard"],
                cwd=ROOT,
                env={
                    **os.environ,
                    "RINGER_NO_SELF_UPDATE": "1",
                    "HOME": str(root / "home"),
                    "RINGER_HOME": str(root / "ringer-home"),
                },
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            row = json.loads((root / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            state = next(
                data
                for path in (root / "state").rglob("*.json")
                if isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict)
                and isinstance(data.get("tasks"), list)
            )
            return row["worker_tokens"], state["tasks"][0]["tokens"]

    def test_recorded_opencode_total_covers_the_whole_attempt(self) -> None:
        steps = f"print({step(100_000)!r})\nprint({filler(1_100_000)!r})\nprint({step(500)!r})\n"
        self.assertEqual(self.run_worker(steps, OPENCODE), (100_512, 100_512))

    def test_recorded_count_keeps_an_old_usage_line(self) -> None:
        used = "print('tokens used\\n1,234')\nprint(('y' * 99 + '\\n') * 11000)\n"
        self.assertEqual(self.run_worker(used, None), (1234, 1234))


class CostTests(unittest.TestCase):
    def examined(self, chunks: list[bytes], fmt: str | None) -> int:
        """Characters handed to the parsers over a whole stream."""
        total = 0

        def counted(real, size):
            def wrapper(*args, **kwargs):
                nonlocal total
                total += size(*args)
                return real(*args, **kwargs)

            return wrapper

        def text_size(text: str, *_rest: object) -> int:
            return len(text)

        patches = [
            mock.patch.object(ringer, name, counted(getattr(ringer, name), text_size))
            for name in ("parse_opencode_json_tokens", "parse_token_count")
        ]
        rolling = ringer.RollingBytes
        patches.append(mock.patch.object(rolling, "text", counted(rolling.text, lambda self: len(self.data))))
        counter = getattr(ringer, "TokenCounter", None)
        if counter is not None:
            sizes = {
                "_scan_used": lambda self, text: len(self.carry) + len(text),
                "_feed_line": lambda self, piece: len(piece),
            }
            for name, size in sizes.items():
                patches.append(mock.patch.object(counter, name, counted(getattr(counter, name), size)))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        try:
            live_counts(chunks, DEFAULT, fmt)
        finally:
            for patch in patches:
                patch.stop()
        return total

    def test_work_is_linear_in_the_output(self) -> None:
        streams = {
            "codex": (("y" * 99 + "\n") * 600 + "tokens used\n12\n", None),
            "opencode": (step(5) + "\n" + filler(60_000) + step(6), OPENCODE),
            "one long json line": (event("text", text="} " * 30_000), OPENCODE),
            "blanks after used": ("tokens used" + " " * 6_000, None),
            "commas after a number": ("tokens used 1" + "," * 60_000, None),
        }
        for name, (text, fmt) in streams.items():
            with self.subTest(name):
                data = text.encode()
                self.assertLess(self.examined(in_blocks(data, 256), fmt), 4 * len(data))

    def test_memory_stays_bounded(self) -> None:
        capture = ringer.RollingBytes(1_000_000)
        counter = ringer.TokenCounter(capture, DEFAULT, OPENCODE)
        for head, body in ((b'{"a":"', b"x"), (b"\ntokens used", b" "), (b"\ntokens used 1", b",")):
            counter.feed(head)
            for _ in range(300):
                counter.feed(body * 4096)
                self.assertLessEqual(sum(map(len, counter.line_parts)), 1_000_000)
                self.assertLess(len(counter.carry), 100)


if __name__ == "__main__":
    unittest.main()
