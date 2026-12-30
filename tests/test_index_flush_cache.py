#!/usr/bin/env python3
"""The all-runs index stays exact while each flush re-reads only changed run files."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ringer import (  # noqa: E402
    ArtifactConfig,
    ArtifactRenderer,
    StateWriter,
    atomic_write_json,
    file_href,
    render_artifact_index_html,
    scan_run_states,
)

OLD_RUNS = 5


class IndexFlushCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="ringer-index-cache-test-")
        self.addCleanup(temp.cleanup)
        self.state_dir = Path(temp.name).resolve() / "state"
        self.runs = self.state_dir / "runs"
        self.artifacts = self.state_dir / "artifacts"
        self.runs.mkdir(parents=True)
        for number in range(OLD_RUNS):
            path = self.write_run(f"old-{number}", passed=number)
            os.utime(path, (1_700_000_000 + number, 1_700_000_000 + number))
        self.writer = StateWriter(
            run_id="mine",
            run_name="mine",
            identity="test",
            state_dir=self.state_dir,
            engines={},
            started_at=datetime.now(timezone.utc),
            runtimes=[],
            lock=threading.RLock(),
            artifact=ArtifactConfig(
                enabled=True,
                out_template=str(self.artifacts / "{run_id}.html"),
                report_template=str(self.artifacts / "{run_id}-report.html"),
                index_out=self.artifacts / "index.html",
            ),
        )
        self.flush_and_check()

    def run_state(self, run_id: str, *, passed: int = 1, **extra: object) -> dict[str, object]:
        return {
            "run_id": run_id,
            "run_name": f"name-{run_id}",
            "identity": "other",
            "state": "finished",
            "pass": passed,
            "fail": 0,
            "elapsed_s": 12,
            "artifact_path": str(self.artifacts / f"{run_id}.html"),
            "report_path": str(self.artifacts / f"{run_id}-report.html"),
            "report_ready": True,
            **extra,
        }

    def write_run(self, run_id: str, **extra: object) -> Path:
        """Write a run file the way another Ringer process does."""
        path = self.runs / f"{run_id}.json"
        atomic_write_json(path, self.run_state(run_id, **extra))
        return path

    def flush_and_check(self) -> str:
        """Flush, then compare the written page with a rebuild that has no cache."""
        self.writer.flush()
        written = (self.artifacts / "index.html").read_text(encoding="utf-8")
        rebuilt = render_artifact_index_html(
            scan_run_states(self.state_dir),
            renderer=ArtifactRenderer(self.artifacts / "rebuild.html"),
        )
        self.assertEqual(rebuilt, written)
        return written

    def run_file_reads(self, action) -> list[str]:
        reads: list[str] = []
        read_text = Path.read_text

        def counting(path: Path, *args: object, **kwargs: object) -> str:
            if path.parent == self.runs:
                reads.append(path.stem)
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting):
            action()
        return sorted(reads)

    def test_another_process_changes_its_run_file(self) -> None:
        self.write_run("old-1", passed=77)
        page = self.flush_and_check()
        self.assertIn("77 pass", page)
        self.assertLess(page.index("name-old-1"), page.index("name-old-4"))

    def test_new_run_file_appears(self) -> None:
        self.write_run("brand-new")
        self.assertIn("name-brand-new", self.flush_and_check())

    def test_run_file_is_deleted_and_comes_back(self) -> None:
        path = self.runs / "old-2.json"
        path.unlink()
        self.assertNotIn("name-old-2", self.flush_and_check())
        self.write_run("old-2", passed=55)
        self.assertIn("55 pass", self.flush_and_check())

    def test_half_written_file_drops_out_until_it_is_complete(self) -> None:
        path = self.runs / "old-3.json"
        whole = json.dumps(self.run_state("old-3", passed=66)).encode()
        for broken in (whole[: len(whole) // 2], b"", b"\xff\xfe", b"[1, 2]", b"not json"):
            with self.subTest(broken=broken[:10]):
                path.write_bytes(broken)
                self.assertNotIn("name-old-3", self.flush_and_check())
                self.assertNotIn("name-old-3", self.flush_and_check())
                path.write_bytes(whole)
                self.assertIn("66 pass", self.flush_and_check())

    def test_same_size_rewrite_in_place(self) -> None:
        path = self.runs / "old-4.json"
        before = path.stat()
        path.write_text(path.read_text().replace('"pass": 4', '"pass": 8'), encoding="utf-8")
        self.assertEqual(before.st_size, path.stat().st_size)
        self.assertIn("8 pass", self.flush_and_check())

    def test_same_size_rewrite_with_the_modified_time_put_back(self) -> None:
        path = self.runs / "old-4.json"
        before = path.stat()
        path.write_text(path.read_text().replace('"pass": 4', '"pass": 8'), encoding="utf-8")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual(
            (before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns)
        )
        self.assertIn("8 pass", self.flush_and_check())

    def test_modified_time_goes_backwards(self) -> None:
        page = self.flush_and_check()
        self.assertLess(page.index("name-old-4"), page.index("name-old-0"))
        path = self.write_run("old-4", passed=44)
        os.utime(path, (1_600_000_000, 1_600_000_000))
        page = self.flush_and_check()
        self.assertIn("44 pass", page)
        self.assertGreater(page.index("name-old-4"), page.index("name-old-0"))

    def test_non_html_report_link_follows_the_report_file(self) -> None:
        # This link depends on a file outside the runs folder.
        report = self.state_dir / "report.md"
        self.write_run("markdown", report_path=str(report))
        self.assertIn("/report.md", self.flush_and_check())
        report.write_text("first\n", encoding="utf-8")
        self.assertIn("run--report.md.html", self.flush_and_check())
        report.write_text("second text\n", encoding="utf-8")
        self.writer.flush()
        wrapper = self.artifacts / "view" / "markdown" / "run--report.md.html"
        self.assertIn("second text", wrapper.read_text(encoding="utf-8"))
        report.unlink()
        self.assertIn("/report.md\"", self.flush_and_check())

    def test_row_is_rendered_again_when_its_run_file_changes(self) -> None:
        self.assertNotIn("renamed", self.flush_and_check())
        self.write_run("old-1", run_name="renamed", artifact_path=str(self.artifacts / "moved.html"))
        page = self.flush_and_check()
        self.assertIn("renamed", page)
        self.assertIn("/moved.html", page)
        self.assertNotIn("/old-1.html", page)

    def test_row_follows_a_linked_page_that_becomes_a_symlink(self) -> None:
        for name in ("old-1.html", "old-1-report.html"):
            with self.subTest(name=name):
                page = self.artifacts / name
                for target in ("first.html", "second.html"):
                    page.symlink_to(self.state_dir / target)
                    written = self.flush_and_check()
                    self.assertIn(f"/{target}", written)
                    self.assertNotIn(f"/{name}", written)
                    page.unlink()
                self.assertIn(f"/{name}", self.flush_and_check())
                page.write_text("a real page", encoding="utf-8")
                self.assertIn(f"/{name}", self.flush_and_check())

    def test_row_follows_a_folder_that_becomes_a_symlink(self) -> None:
        pages = self.state_dir / "outer" / "pages"
        pages.mkdir(parents=True)
        self.write_run(
            "elsewhere",
            artifact_path=str(pages / "live.html"),
            report_path=str(pages / "report.html"),
        )
        self.assertIn("/outer/pages/live.html", self.flush_and_check())
        # The parent folder, then the one above it.
        for folder, moved in ((pages, "moved"), (pages.parent, "moved-again")):
            folder.rename(self.state_dir / moved)
            folder.symlink_to(self.state_dir / moved)
            written = self.flush_and_check()
            self.assertIn(f"/{moved}", written)
            self.assertNotIn("/outer/pages/live.html", written)
            folder.unlink()
            (self.state_dir / moved).rename(folder)
            self.assertIn("/outer/pages/live.html", self.flush_and_check())

    def test_unusable_link_path_does_not_stop_the_page(self) -> None:
        self.write_run("odd", artifact_path="/no\0where/live.html")
        self.assertIn("name-odd", self.flush_and_check())
        self.assertIn("name-odd", self.flush_and_check())

    def test_unchanged_folder_is_not_read_again(self) -> None:
        everything = self.run_file_reads(lambda: scan_run_states(self.state_dir))
        self.assertEqual(OLD_RUNS + 1, len(everything))
        self.assertEqual([], self.run_file_reads(self.writer._write_index_safe))
        # A full flush rewrites this run's own file, so only that one is read.
        self.assertEqual(["mine"], self.run_file_reads(self.writer.flush))

    def test_unchanged_rows_do_not_resolve_their_links_again(self) -> None:
        with mock.patch("ringer.file_href", wraps=file_href) as resolve:
            self.writer._write_index_safe()
            self.assertEqual(0, resolve.call_count)
            self.write_run("old-1", passed=9)
            self.writer._write_index_safe()
            self.assertEqual(2, resolve.call_count)

    def test_one_changed_file_is_read_once(self) -> None:
        self.write_run("old-1", passed=9)
        self.assertEqual(["old-1"], self.run_file_reads(self.writer._write_index_safe))
        self.assertEqual([], self.run_file_reads(self.writer._write_index_safe))

    def test_invalid_file_is_not_read_again_until_it_changes(self) -> None:
        path = self.runs / "old-3.json"
        path.write_text("{", encoding="utf-8")
        self.assertEqual(["old-3"], self.run_file_reads(self.writer._write_index_safe))
        self.assertEqual([], self.run_file_reads(self.writer._write_index_safe))


if __name__ == "__main__":
    unittest.main()
