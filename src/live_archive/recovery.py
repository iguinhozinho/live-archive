from __future__ import annotations

import argparse
from pathlib import Path

from live_archive.config import DOWNLOAD_DIR, ensure_directories
from live_archive.downloader import is_valid_media_file
from live_archive.logger import get_logger
from live_archive.notifier import notify_upload_failed, notify_upload_succeeded
from live_archive.recording_retention import upload_is_confirmed
from live_archive.uploader import upload_to_drive

log = get_logger("recovery")
MEDIA_EXTENSIONS = {".mkv", ".mp4", ".webm"}


def _is_final_media(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and path.suffix.lower() in MEDIA_EXTENSIONS
        and not path.name.startswith("capture_drill_live_")
        and ".raw." not in path.name
        and ".tmp" not in path.name
        and not path.name.endswith(".part")
    )


def iter_pending_recordings() -> list[Path]:
    """Lista somente midias validas cujo upload ainda nao foi confirmado."""
    ensure_directories()
    if not DOWNLOAD_DIR.exists():
        return []
    candidates = [
        path
        for path in DOWNLOAD_DIR.iterdir()
        if _is_final_media(path)
        and not upload_is_confirmed(path)
        and is_valid_media_file(path)
    ]
    return sorted(candidates, key=lambda item: item.stat().st_mtime)


def iter_invalid_recordings() -> list[Path]:
    """Lista midias finais invalidas sem apaga-las automaticamente."""
    ensure_directories()
    if not DOWNLOAD_DIR.exists():
        return []
    invalid = [
        path
        for path in DOWNLOAD_DIR.iterdir()
        if _is_final_media(path) and not is_valid_media_file(path)
    ]
    return sorted(invalid, key=lambda item: item.stat().st_mtime)


def scan_recordings() -> tuple[list[Path], list[Path]]:
    """Classifica as gravacoes finais com uma analise por arquivo."""
    ensure_directories()
    pending, invalid = [], []
    candidates = DOWNLOAD_DIR.iterdir() if DOWNLOAD_DIR.exists() else []
    for path in candidates:
        if not _is_final_media(path):
            continue
        if not is_valid_media_file(path):
            invalid.append(path)
        elif not upload_is_confirmed(path):
            pending.append(path)
    return tuple(sorted(group, key=lambda path: path.stat().st_mtime) for group in (pending, invalid))


def upload_pending_recordings(notify: bool = False) -> int:
    """Reenvia apenas gravacoes validas que ainda estao pendentes."""
    return _upload_recordings(iter_pending_recordings(), notify)


def _upload_recordings(pending: list[Path], notify: bool) -> int:
    uploaded = 0
    if not pending:
        log.info("Nenhuma gravacao local pendente para upload.")
        return 0
    log.warning("Encontradas %d gravacao(oes) local(is) pendente(s) de upload.", len(pending))
    for path in pending:
        log.info("Tentando reenviar gravacao pendente: %s", path)
        try:
            success = upload_to_drive(str(path))
        except Exception as exc:
            log.error("Erro no upload de %s (%s).", path.name, type(exc).__name__)
            success = False
        if success:
            uploaded += 1
            if notify:
                notify_upload_succeeded(path.stem)
            continue
        log.error("Falha ao reenviar gravacao pendente: %s", path)
        if notify:
            notify_upload_failed(path.stem)
    log.info("Recuperacao de uploads finalizada. Enviados com sucesso: %d/%d", uploaded, len(pending))
    return uploaded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recupera uploads de gravacoes locais.")
    parser.add_argument("--dry-run", action="store_true", help="Lista pendencias sem enviar arquivos.")
    args = parser.parse_args(argv)
    if args.dry_run:
        pending, invalid = scan_recordings()
        for path in pending:
            print(path.name)
        print(f"Gravacoes pendentes: {len(pending)} (nenhum envio realizado)")
        if invalid:
            print("Gravacoes invalidas preservadas, fora da fila:")
            for path in invalid:
                print(path.name)
        return 0
    pending = iter_pending_recordings()
    uploaded = _upload_recordings(pending, notify=True)
    print(f"Uploads pendentes enviados: {uploaded}/{len(pending)}")
    return 0 if uploaded == len(pending) else 1


if __name__ == "__main__":
    raise SystemExit(main())
