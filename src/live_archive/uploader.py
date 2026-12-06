from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from live_archive.config import RCLONE_CONFIG_FILE, RCLONE_FOLDER, RCLONE_REMOTE
from live_archive.logger import get_logger
from live_archive.recording_retention import mark_upload_confirmed

log = get_logger("uploader")


def _drive_destination(subfolder: str | None = None) -> str:
    base = f"{RCLONE_REMOTE}:{RCLONE_FOLDER}"
    if subfolder:
        return f"{base}/{subfolder.strip('/')}"
    return base


def _rclone_copy(filepath: str | Path, destination: str, timeout: int = 3600, *, immutable: bool = False) -> bool:
    path = Path(filepath)
    cmd = [
        "rclone",
        "--config",
        str(RCLONE_CONFIG_FILE),
        "copy",
        str(path),
        destination,
        "--checksum",
        "--progress",
        "--transfers",
        "1",
        "--retries",
        "10",
        "--low-level-retries",
        "10",
        "--timeout",
        "300s",
        "--contimeout",
        "30s",
        "--stats-one-line",
    ]

    if immutable:
        cmd.append("--immutable")

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            log.error(
                "rclone copy falhou (code %s): %s",
                result.returncode,
                (result.stderr or "").strip()[-1000:],
            )
            return False
    except subprocess.TimeoutExpired:
        log.error("rclone upload timeout (%ss) para: %s", timeout, path.name)
        return False
    except Exception as exc:
        log.error("Erro inesperado no upload: %s", exc)
        return False

    return True


def _remote_file_matches(destination: str, filepath: str | Path, digest: str) -> bool:
    check_cmd = [
        "rclone",
        "--config",
        str(RCLONE_CONFIG_FILE),
        "md5sum",
        f"{destination}/{Path(filepath).name}",
    ]

    try:
        check_result = subprocess.run(check_cmd, capture_output=True, text=True, timeout=30)
        rows = check_result.stdout.strip().splitlines()
        return check_result.returncode == 0 and len(rows) == 1 and rows[0].split()[0].lower() == digest
    except Exception as exc:
        log.warning("Nao foi possivel verificar arquivo no Drive: %s.", exc)
        return False


def related_diagnostic_files(filepath: str | Path) -> list[Path]:
    path = Path(filepath)
    candidates = [
        Path(str(path) + ".health.json"),
        path.with_suffix(".mpd"),
        path.with_suffix(".mpd.analysis.json"),
        path.with_suffix(".ytdlp.log"),
        path.with_suffix(".ffmpeg.log"),
        path.with_suffix(".raw.ffmpeg.log"),
        path.with_suffix(".secondary-ffmpeg.log"),
        path.with_suffix(".progress.json"),
    ]
    return [candidate for candidate in candidates if candidate.is_file()]


def upload_diagnostic_files(filepath: str | Path) -> int:
    if os.getenv("UPLOAD_DIAGNOSTICS", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return 0
    diagnostics = related_diagnostic_files(filepath)
    if not diagnostics:
        return 0

    destination = _drive_destination("diagnostics")
    uploaded = 0
    for diagnostic in diagnostics:
        log.info("Enviando diagnostico para Drive: %s -> %s", diagnostic.name, destination)
        if _rclone_copy(diagnostic, destination, timeout=300):
            uploaded += 1
        else:
            log.warning("Falha ao enviar diagnostico para Drive: %s", diagnostic)

    log.info("Diagnosticos enviados ao Drive: %d/%d", uploaded, len(diagnostics))
    return uploaded


def upload_to_drive(filepath: str) -> bool:
    """
    Faz upload do arquivo para Google Drive via rclone.
    Verifica integridade com checksum antes de remover o arquivo local.
    """
    if not os.path.exists(filepath):
        log.error("Arquivo nao encontrado para upload: %s", filepath)
        return False

    destination = _drive_destination()
    filename = os.path.basename(filepath)
    checksum = hashlib.md5(usedforsecurity=False)
    with open(filepath, "rb") as recording:
        verified_stat = os.fstat(recording.fileno())
        for chunk in iter(lambda: recording.read(1024 * 1024), b""):
            checksum.update(chunk)
    digest = checksum.hexdigest()

    log.info("Iniciando upload: %s -> %s", filename, destination)

    # Recovery can be interrupted after Drive accepted the file but before the
    # local upload marker was written. Reuse that remote object instead of
    # uploading a duplicate on the next recovery pass.
    if _remote_file_matches(destination, filepath, digest):
        log.info("Arquivo ja existe no Drive; evitando upload duplicado: %s", filename)
        upload_diagnostic_files(filepath)
        if not _same_recording(filepath, verified_stat):
            return False
        metadata_path = mark_upload_confirmed(filepath, destination, verified_stat=verified_stat)
        log.info("Upload existente confirmado; metadata salva: %s", metadata_path.name)
        return True

    if not _rclone_copy(filepath, destination, timeout=3600, immutable=True):
        return False

    # Verificar que o arquivo realmente chegou ao Drive antes de deletar local
    if not _remote_file_matches(destination, filepath, digest):
        log.error(
            "Upload sem checksum remoto correspondente; preservando copia local: %s",
            filename,
        )
        return False

    upload_diagnostic_files(filepath)
    if not _same_recording(filepath, verified_stat):
        return False
    metadata_path = mark_upload_confirmed(filepath, destination, verified_stat=verified_stat)
    log.info(
        "Upload confirmado; copia local preservada por retencao: %s (metadata: %s)",
        filename,
        metadata_path.name,
    )
    return True


def _same_recording(filepath: str, verified_stat: os.stat_result) -> bool:
    try:
        current = os.stat(filepath)
        if (current.st_ino, current.st_size, current.st_mtime_ns) == (
            verified_stat.st_ino, verified_stat.st_size, verified_stat.st_mtime_ns
        ):
            return True
    except OSError:
        pass
    log.warning("Gravacao local mudou durante o upload; comprovante nao emitido: %s", Path(filepath).name)
    return False
