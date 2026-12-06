from __future__ import annotations

import re
import shutil
from datetime import datetime, timedelta
from typing import Dict

from live_archive.config import DOWNLOAD_DIR, LOG_FILE
from live_archive.logger import get_logger
from live_archive.notifier import send_message

log = get_logger("weekly_report")

LINE_RE = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+\w+\s+\S+\s+-\s+(?P<msg>.*)$"
)


def _new_stats() -> Dict[str, int]:
    return {
        "lives_detectadas": 0,
        "lives_gravadas_sucesso": 0,
        "falhas_download": 0,
        "uploads_concluidos": 0,
    }


def _is_recent(timestamp: datetime, now: datetime) -> bool:
    return timestamp >= (now - timedelta(days=7))


def _update_stats(stats: Dict[str, int], message: str) -> None:
    if "Live detectada" in message or "LIVE_START" in message:
        stats["lives_detectadas"] += 1
    if "Download concluido:" in message:
        stats["lives_gravadas_sucesso"] += 1
    if (
        "Download falhou ou retornou arquivo vazio." in message
        or "yt-dlp falhou com codigo" in message
        or "Arquivo baixado vazio:" in message
        or "Nenhum arquivo final foi encontrado" in message
        or "Download falhou na task" in message
    ):
        stats["falhas_download"] += 1
    if "Upload concluido e arquivo local removido:" in message:
        stats["uploads_concluidos"] += 1


def build_weekly_summary() -> str:
    now = datetime.now()
    stats = _new_stats()

    if LOG_FILE.exists():
        with LOG_FILE.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = LINE_RE.match(line.strip())
                if not match:
                    continue

                try:
                    timestamp = datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue

                if not _is_recent(timestamp, now):
                    continue

                _update_stats(stats, match.group("msg"))
    else:
        log.warning("Arquivo de log nao encontrado: %s", LOG_FILE)

    free_bytes = shutil.disk_usage(DOWNLOAD_DIR).free
    free_gb = free_bytes / (1024 * 1024 * 1024)
    period_start = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
    period_end = now.strftime("%Y-%m-%d %H:%M")

    return (
        "[WEEKLY REPORT] Live Archive\n"
        f"Periodo: {period_start} ate {period_end}\n"
        f"Lives detectadas: {stats['lives_detectadas']}\n"
        f"Lives gravadas com sucesso: {stats['lives_gravadas_sucesso']}\n"
        f"Falhas de download: {stats['falhas_download']}\n"
        f"Uploads concluidos: {stats['uploads_concluidos']}\n"
        f"Espaco livre em disco: {free_gb:.2f} GB"
    )


def main() -> None:
    summary = build_weekly_summary()
    log.info("Resumo semanal gerado.")
    send_message(summary)
    print(summary)


if __name__ == "__main__":
    main()
