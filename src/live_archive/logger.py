from __future__ import annotations

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from live_archive.config import LOG_FILE, ensure_directories
from live_archive.redaction import attach_redaction_filter

_dirs_ensured = False
_file_handlers: dict[Path, logging.Handler] = {}
_file_handlers_lock = threading.RLock()


def _get_file_handler(path: Path, formatter: logging.Formatter) -> logging.Handler:
    resolved_path = path.resolve()
    with _file_handlers_lock:
        existing = _file_handlers.get(resolved_path)
        if existing:
            return existing

        rotation_enabled = os.getenv("LOG_ROTATION_ENABLED", "false").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if rotation_enabled:
            max_bytes = max(1, int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024))))
            backup_count = max(0, int(os.getenv("LOG_BACKUP_COUNT", "2")))
            handler = RotatingFileHandler(
                resolved_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
        else:
            handler = logging.FileHandler(resolved_path, encoding="utf-8")
        handler.setFormatter(formatter)
        _file_handlers[resolved_path] = handler
        return handler


def get_logger(name: str) -> logging.Logger:
    global _dirs_ensured
    if not _dirs_ensured:
        ensure_directories()
        _dirs_ensured = True

    logger = logging.getLogger(name)

    if logger.handlers:
        attach_redaction_filter(logger)
        return logger

    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = _get_file_handler(LOG_FILE, formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    attach_redaction_filter(logger)

    return logger
