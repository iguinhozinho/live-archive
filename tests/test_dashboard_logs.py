from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.dashboard as dashboard


class DashboardLogFeedTests(unittest.TestCase):
    def test_merges_service_logs_chronologically_and_filters_codec_progress(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_dir = Path(temp_dir)
            (log_dir / "ripper.log").write_text(
                "[2026-12-05 10:00:00] INFO legacy - old event\n",
                encoding="utf-8",
            )
            (log_dir / "poller.log").write_text(
                "[2026-12-05 10:02:00] INFO main - poller event\n"
                "frame=25213 fps=854 size=49664KiB time=00:14:04.32\n",
                encoding="utf-8",
            )
            (log_dir / "worker.log").write_text(
                "[2026-12-05 10:01:00] WARNING tasks - worker event\n",
                encoding="utf-8",
            )
            dashboard_log = log_dir / "dashboard.log"
            dashboard_log.write_text(
                "[2026-12-05 10:03:00] INFO dashboard - panel event\n",
                encoding="utf-8",
            )

            with patch.object(dashboard, "LOG_FILE", dashboard_log), patch.object(
                dashboard, "LOG_DIR", log_dir
            ):
                lines = dashboard.get_log_lines(num_lines=10)

        self.assertEqual(
            lines,
            [
                "[2026-12-05 10:00:00] INFO legacy - old event",
                "[2026-12-05 10:01:00] WARNING tasks - worker event",
                "[2026-12-05 10:02:00] INFO main - poller event",
                "[2026-12-05 10:03:00] INFO dashboard - panel event",
            ],
        )

    def test_missing_logs_are_reported_without_raising(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.object(dashboard, "LOG_FILE", root / "dashboard.log"), patch.object(
                dashboard, "LOG_DIR", root
            ):
                self.assertEqual(dashboard.get_log_lines(), ["[LOG NAO ENCONTRADO]"])

    def test_log_tail_reads_a_bounded_byte_window(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "poller.log"
            final_line = "[2026-12-05 10:00:00] INFO main - recent event"
            path.write_text("x" * 1024 + "\n" + final_line + "\n", encoding="utf-8")
            with patch.object(dashboard, "_LOG_TAIL_MAX_BYTES", 64):
                lines = dashboard._read_log_tail(path)

        self.assertEqual(lines, [final_line])


if __name__ == "__main__":
    unittest.main()
