#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import io
import os
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402


class FakeOutput:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = iter(chunks)

    async def read(self, _size: int) -> bytes:
        return next(self.chunks, b"")


def logged(*chunks: bytes) -> bytes:
    """Return what _tee_stream writes to the log for these chunks of worker output."""
    log = io.BytesIO()
    capture = ringer.RollingBytes(1_000_000)
    proc = types.SimpleNamespace(stdout=FakeOutput(list(chunks)))
    asyncio.run(ringer.RingerRunner._tee_stream(None, proc, log, capture))
    assert bytes(capture.data) == log.getvalue()
    return log.getvalue()


CASES = {
    "CR CR LF is one newline": (b"a\r\r\nb", b"a\nb"),
    "a longer run is one newline": (b"a\r\r\r\nb", b"a\nb"),
    "CR CR without LF is one newline": (b"a\r\rb", b"a\nb"),
    "CR LF is one newline": (b"a\r\nb", b"a\nb"),
    "a lone CR is one newline": (b"a\rb", b"a\nb"),
    "a lone LF is one newline": (b"a\nb", b"a\nb"),
    "text between two CRs keeps both": (b"a\rb\rc", b"a\nb\nc"),
    "a multi-byte character between two CRs keeps both": (b"\r\xc3\xa9\r", b"\n\xc3\xa9\n"),
    "a blank line stays": (b"a\r\n\r\nb", b"a\n\nb"),
    "a blank line with doubled CRs stays": (b"a\r\r\n\r\r\nb", b"a\n\nb"),
    "LF then CR keeps both": (b"a\n\rb", b"a\n\nb"),
    # An escape sequence never reaches the cleaned stream, so it separates nothing.
    "an escape sequence between CRs": (b"a\r\x1b[0m\r\nb", b"a\nb"),
}


class DoubledCarriageReturnTests(unittest.TestCase):
    def test_cases_whole_and_across_chunks(self) -> None:
        for name, (raw, expected) in CASES.items():
            with self.subTest(name):
                self.assertEqual(logged(raw), expected)
                self.assertEqual(logged(*(bytes([byte]) for byte in raw)), expected)
                for cut in range(1, len(raw)):
                    self.assertEqual(logged(raw[:cut], raw[cut:]), expected, f"cut at {cut}")

    @unittest.skipUnless(os.name == "posix", "The worker path uses a real POSIX PTY")
    def test_through_a_real_pty(self) -> None:
        import pty
        import tty

        master, slave = pty.openpty()
        tty.setraw(slave)

        async def read() -> bytes:
            log = io.BytesIO()
            proc = types.SimpleNamespace(stdout=None)
            reader = asyncio.create_task(
                ringer.RingerRunner._tee_stream(None, proc, log, ringer.RollingBytes(1000), master)
            )
            for part in (b"one\r", b"\r\ntwo\r\r\n", b"three\r\n"):
                before = log.tell()
                os.write(slave, part)
                async with asyncio.timeout(10):
                    while log.tell() == before:
                        await asyncio.sleep(0.01)
            os.close(slave)
            await reader
            return log.getvalue()

        self.assertEqual(asyncio.run(read()), b"one\ntwo\nthree\n")


if __name__ == "__main__":
    unittest.main()
