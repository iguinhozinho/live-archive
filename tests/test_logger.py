from __future__ import annotations

import logging
import os
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

import live_archive.logger as app_logger


class ApplicationLogRotationTests(unittest.TestCase):
    def test_rotating_handler_caps_file_count_and_is_shared_within_process(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "poller.log"
            formatter = logging.Formatter("%(message)s")
            with patch.dict(
                os.environ,
                {"LOG_ROTATION_ENABLED": "true", "LOG_MAX_BYTES": "32", "LOG_BACKUP_COUNT": "2"},
            ):
                handler = app_logger._get_file_handler(path, formatter)
                self.assertIs(handler, app_logger._get_file_handler(path, formatter))
                for index in range(8):
                    record = logging.LogRecord("test", logging.INFO, __file__, 1, f"line-{index:02d}-12345", (), None)
                    handler.emit(record)
                handler.flush()

            files = list(Path(temp_dir).glob("poller.log*"))
            self.assertLessEqual(len(files), 3)
            self.assertTrue(path.is_file())

            handler.close()
            app_logger._file_handlers.pop(path.resolve(), None)

    def test_legacy_shared_log_keeps_non_rotating_file_handler(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "ripper.log"
            with patch.dict(os.environ, {"LOG_ROTATION_ENABLED": "false"}):
                handler = app_logger._get_file_handler(path, logging.Formatter("%(message)s"))
            self.assertIsInstance(handler, logging.FileHandler)
            self.assertNotIsInstance(handler, RotatingFileHandler)
            handler.close()
            app_logger._file_handlers.pop(path.resolve(), None)


if __name__ == "__main__":
    unittest.main()
