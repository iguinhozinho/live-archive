from __future__ import annotations

from datetime import datetime

from live_archive.config import BROADCAST_AUDIT_FILE, LATEST_BROADCAST_FILE, ensure_directories
from live_archive.logger import get_logger

log = get_logger("broadcast_audit")


def save_broadcast_id(username: str, broadcast_id: str) -> None:
    """
    Salva o broadcast_id em arquivo de historico e em arquivo de ultimo ID.
    Isso garante trilha de auditoria separada do log principal.
    """
    ensure_directories()

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{timestamp}\t{username}\t{broadcast_id}\n"

    with BROADCAST_AUDIT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(line)

    latest = (
        f"timestamp={timestamp}\n"
        f"username={username}\n"
        f"broadcast_id={broadcast_id}\n"
    )
    LATEST_BROADCAST_FILE.write_text(latest, encoding="utf-8")

    log.info(
        "broadcast_id salvo explicitamente em %s e atualizado em %s",
        BROADCAST_AUDIT_FILE,
        LATEST_BROADCAST_FILE,
    )
