from __future__ import annotations

import shutil

from live_archive.config import DOWNLOAD_DIR
from live_archive.logger import get_logger
from live_archive.notifier import notify_low_disk_space

log = get_logger("guardian")
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024


def check_disk_space() -> bool:
    """
    Verifica o espaco livre na particao onde DOWNLOAD_DIR esta montado.
    Retorna False quando houver menos de 2 GB livres.
    """
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(DOWNLOAD_DIR)
    free_bytes = usage.free

    if free_bytes >= MIN_FREE_BYTES:
        from live_archive.operational_state import transition_alert

        transition_alert("low_disk_space", False)
        return True

    free_gb = free_bytes / (1024 * 1024 * 1024)
    min_gb = MIN_FREE_BYTES / (1024 * 1024 * 1024)
    message = (
        f"Espaco em disco criticamente baixo na particao de {DOWNLOAD_DIR}. "
        f"Livre: {free_gb:.2f} GB. Minimo exigido: {min_gb:.2f} GB."
    )

    log.critical(message)
    notify_low_disk_space(str(DOWNLOAD_DIR), free_gb, min_gb)
    return False
