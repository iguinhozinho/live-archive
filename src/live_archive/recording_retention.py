from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from live_archive.config import DOWNLOAD_DIR, LOCAL_RECORDING_RETENTION_DAYS, ensure_directories
from live_archive.logger import get_logger

log = get_logger("retention")
MEDIA_EXTENSIONS = {".mkv", ".mp4", ".webm"}
UPLOAD_METADATA_SUFFIX = ".upload.json"


def upload_metadata_path(recording: str | Path) -> Path:
    return Path(f"{Path(recording)}{UPLOAD_METADATA_SUFFIX}")


def _confirmed_at(recording: str | Path) -> float | None:
    recording = Path(recording)
    path = upload_metadata_path(recording)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        stat = recording.stat()
        uploaded_at = payload.get("uploaded_at") if isinstance(payload, dict) else None
        if (
            isinstance(payload, dict)
            and payload.get("version") == 2
            and payload.get("verified") is True
            and payload.get("filename") == recording.name
            and payload.get("size_bytes") == stat.st_size
            and payload.get("mtime_ns") == stat.st_mtime_ns
            and type(uploaded_at) in (int, float)
            and 0 < uploaded_at < float("inf")
        ):
            return float(uploaded_at)
    except Exception:
        pass
    return None


def upload_is_confirmed(recording: str | Path) -> bool:
    return _confirmed_at(recording) is not None


def mark_upload_confirmed(
    recording: str | Path, destination: str, *, verified_stat: os.stat_result | None = None
) -> Path:
    recording_path = Path(recording)
    stat = verified_stat if verified_stat is not None else recording_path.stat()
    metadata = {
        "version": 2,
        "filename": recording_path.name,
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "destination": destination,
        "uploaded_at": time.time(),
        "verified": True,
    }
    metadata_path = upload_metadata_path(recording_path)
    fd, temporary_name = tempfile.mkstemp(prefix=".upload-", dir=metadata_path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(metadata, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary_path.replace(metadata_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return metadata_path


def _is_final_recording(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and path.suffix.lower() in MEDIA_EXTENSIONS
        and ".raw." not in path.name
        and ".tmp" not in path.name
        and not path.name.endswith(".part")
        and not path.name.startswith("capture_drill_live_")
    )


def cleanup_confirmed_recordings(now: float | None = None) -> list[Path]:
    """Remove apenas copias locais cujo upload foi confirmado e expirou a retencao."""
    ensure_directories()
    current_time = time.time() if now is None else now
    minimum_age = max(0, LOCAL_RECORDING_RETENTION_DAYS) * 86400
    removed: list[Path] = []
    for recording in DOWNLOAD_DIR.iterdir() if DOWNLOAD_DIR.exists() else []:
        if not _is_final_recording(recording):
            continue
        confirmed_at = _confirmed_at(recording)
        if confirmed_at is None or current_time - confirmed_at < minimum_age:
            continue
        try:
            recording.unlink()
            upload_metadata_path(recording).unlink(missing_ok=True)
            removed.append(recording)
            log.info("Retencao: copia local removida apos upload confirmado: %s", recording.name)
        except Exception as exc:
            log.warning("Retencao: nao foi possivel remover %s: %s", recording.name, exc)
    if removed:
        log.info("Retencao finalizada: %d arquivo(s) removido(s).", len(removed))
    return removed
