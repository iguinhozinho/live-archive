from __future__ import annotations

import hashlib
import ctypes
import json
import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from celery import Celery
from celery.signals import after_setup_logger, after_setup_task_logger

from live_archive.config import (
    LOG_DIR,
    RECORDING_LOCK_MAX_AGE_SECONDS,
    UPLOAD_RETRY_ATTEMPTS,
    UPLOAD_RETRY_SLEEP_SECONDS,
    ensure_directories,
)
from live_archive.downloader import download_live
from live_archive.guardian import check_disk_space
from live_archive.logger import get_logger
from live_archive.monitor import get_broadcast_manifest_url, get_notification_manifest_url
from live_archive.notifier import (
    notify_download_failed,
    notify_exception,
    notify_live_started,
    notify_recording_quality_warning,
    notify_upload_failed,
    notify_upload_succeeded,
)
from live_archive.redaction import attach_redaction_filter
from live_archive.recording_quality import build_recording_quality_report
from live_archive.uploader import upload_to_drive

redis_url = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
PROCESS_INLINE_DOWNLOADS = os.getenv("PROCESS_INLINE_DOWNLOADS", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}

app = Celery("live_archive_tasks", broker=redis_url)
app.conf.broker_connection_retry_on_startup = True
app.conf.task_publish_retry_policy = {
    "max_retries": 3,
    "interval_start": 0,
    "interval_step": 0.2,
    "interval_max": 0.2,
}
log = get_logger("tasks")


def _install_celery_log_redaction(logger=None, **_kwargs) -> None:
    if logger is not None:
        attach_redaction_filter(logger)


after_setup_logger.connect(_install_celery_log_redaction, weak=False)
after_setup_task_logger.connect(_install_celery_log_redaction, weak=False)


def enqueue_or_run_live_task(
    target_user: str,
    live_identifier: str | None = None,
    trigger_source: str = "polling",
):
    """Enfileira no Celery ou executa inline quando nao ha broker/worker separado."""
    if PROCESS_INLINE_DOWNLOADS:
        return process_live_inline(target_user, live_identifier=live_identifier, trigger_source=trigger_source)
    return process_live_task.delay(target_user, live_identifier, trigger_source)


def _safe_lock_name(target_user: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in target_user)
    return safe or "unknown"


def _recording_lock_path(target_user: str, live_identifier: str | None = None) -> Path:
    identity = (live_identifier or "").strip()
    if identity.startswith(("https://", "http://")):
        # Signed CDN URLs change; the MPD filename identifies the broadcast.
        identity = Path(urlsplit(identity).path).stem
    suffix = "_" + hashlib.sha256(identity.encode()).hexdigest()[:24] if identity else ""
    return LOG_DIR / f"recording_{_safe_lock_name(target_user)}{suffix}.lock"


def _current_process_start_time(pid: int) -> str | None:
    stat_file = Path(f"/proc/{pid}/stat")
    if not stat_file.exists():
        return None

    try:
        return stat_file.read_text(encoding="utf-8").split()[21]
    except Exception:
        return None


def _process_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    # os.kill(pid, 0) can terminate a process on Windows. Query its handle instead.
    synchronize = 0x00100000
    wait_timeout = 0x00000102
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
    finally:
        kernel32.CloseHandle(handle)


def _read_recording_lock(lock_path: Path) -> dict[str, str | int | float] | None:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except Exception:
        return None

    if not raw:
        return None

    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            return payload
    except Exception:
        pass

    legacy: dict[str, str | int | float] = {"legacy": "true"}
    for line in raw.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        legacy[key.strip()] = value.strip()

    if "pid" in legacy:
        return legacy

    try:
        return {"pid": int(raw), "legacy": "true"}
    except Exception:
        return None


def _remove_recording_lock(lock_path: Path, log, reason: str) -> None:
    log.warning("%s Removendo lock de gravacao: %s", reason, lock_path)
    lock_path.unlink(missing_ok=True)


def _recording_lock_is_active(lock_path: Path, target_user: str, log) -> bool:
    age = time.time() - lock_path.stat().st_mtime
    if age > RECORDING_LOCK_MAX_AGE_SECONDS:
        _remove_recording_lock(lock_path, log, f"Lock de gravacao antigo (idade {age:.0f}s).")
        return False

    payload = _read_recording_lock(lock_path)
    if not payload:
        _remove_recording_lock(lock_path, log, "Lock de gravacao invalido/corrompido.")
        return False

    try:
        pid = int(str(payload.get("pid", "0")).strip())
    except Exception:
        _remove_recording_lock(lock_path, log, "Lock de gravacao sem PID valido.")
        return False

    expected_start_time = str(payload.get("start_time") or "")
    actual_start_time = _current_process_start_time(pid)
    if expected_start_time and actual_start_time and expected_start_time != actual_start_time:
        _remove_recording_lock(lock_path, log, f"Lock de gravacao aponta para PID reutilizado ({pid}).")
        return False

    is_legacy = str(payload.get("legacy", "")).lower() == "true" or not expected_start_time
    if is_legacy and age > min(600, RECORDING_LOCK_MAX_AGE_SECONDS):
        _remove_recording_lock(lock_path, log, f"Lock de gravacao legado sem identidade segura (idade {age:.0f}s).")
        return False

    if not _process_is_running(pid):
        _remove_recording_lock(lock_path, log, f"Lock de gravacao aponta para processo morto ({pid}).")
        return False

    log.warning("Ja existe gravacao ativa para @%s. Pulando task duplicada.", target_user)
    return True


def _acquire_recording_lock(target_user: str, log, live_identifier: str | None = None) -> Optional[Path]:
    lock_path = _recording_lock_path(target_user, live_identifier)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    if live_identifier and lock_path.with_suffix(".completed.json").exists():
        log.info("Transmissao de @%s ja arquivada; ignorando sinal repetido.", target_user)
        return None

    if lock_path.exists() and _recording_lock_is_active(lock_path, target_user, log):
        return None

    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            payload = {
                "pid": os.getpid(),
                "start_time": _current_process_start_time(os.getpid()),
                "target": target_user,
                "started_at": time.time(),
            }
            handle.write(json.dumps(payload))
        return lock_path
    except FileExistsError:
        log.warning("Ja existe gravacao ativa para @%s. Pulando task duplicada.", target_user)
        return None


def _release_recording_lock(lock_path: Optional[Path]) -> None:
    if lock_path:
        lock_path.unlink(missing_ok=True)


def _mark_recording_completed(target_user: str, live_identifier: str | None, *, local=False) -> None:
    if not live_identifier:
        return
    marker = _recording_lock_path(target_user, live_identifier).with_suffix(".completed.json")
    temp = marker.with_suffix(".tmp")
    key = "saved_locally_at" if local else "uploaded_at"
    temp.write_text(json.dumps({key: time.time()}), encoding="utf-8")
    os.replace(temp, marker)


def _update_capture_state(**fields: object) -> None:
    """Atualiza o painel sem deixar telemetria quebrar a captura."""
    try:
        from live_archive.operational_state import update_runtime_state

        update_runtime_state(**fields)
    except Exception as exc:
        log.warning("Nao foi possivel atualizar estado da captura: %s", exc)


def _run_live_pipeline(
    target_user: str,
    log,
    notify_start: bool = True,
    live_identifier: str | None = None,
    notify_failures: bool = True,
    trigger_source: str = "polling",
) -> bool:
    _update_capture_state(
        capture_status="starting",
        capture_target=target_user,
        capture_source=trigger_source,
        capture_started_at=time.time(),
        capture_error="",
    )
    if trigger_source == "fbns" and notify_start:
        notify_live_started(target_user)

    manifest_url = None
    manifest_resolver = None
    if trigger_source == "fbns":
        log.info("Push FBNS confirmado: resolucao pontual pela conta de captura.")
        manifest_url = get_notification_manifest_url(target_user, live_identifier=live_identifier)
        if not manifest_url:
            log.error("Captura via FBNS abortada: nao foi possivel obter manifest; sem fallback de perfil ou nova consulta.")
            _update_capture_state(capture_status="failed", capture_error="fbns_manifest_unavailable", capture_finished_at=time.time())
            notify_download_failed(target_user)
            return False
    else:
        manifest_url = get_broadcast_manifest_url(target_user, live_identifier=live_identifier)

    if notify_start and trigger_source != "fbns":
        notify_live_started(target_user)

    if not check_disk_space():
        log.warning("Task abortada: espaco insuficiente em disco.")
        _update_capture_state(capture_status="blocked", capture_error="disk_space")
        return False

    if trigger_source == "fbns":
        filepath = download_live(
            target_user,
            manifest_url=manifest_url,
            allow_profile_fallback=False,
        )
    else:
        filepath = download_live(
            target_user,
            manifest_url=manifest_url,
            manifest_resolver=manifest_resolver,
        )
    if not filepath:
        log.error("Download falhou na task para @%s", target_user)
        _update_capture_state(capture_status="failed", capture_error="download_failed", capture_finished_at=time.time())
        if trigger_source == "fbns":
            log.error("Captura iniciada por FBNS falhou; encerrando sem repetir consultas da conta de notificacao.")
            notify_download_failed(target_user)
            return False
        if notify_failures:
            notify_download_failed(target_user)
        raise RuntimeError(f"Download falhou para {target_user}")

    quality_report = build_recording_quality_report(filepath)
    quality_suspicious = bool(getattr(quality_report, "suspicious", False))
    quality_issues = list(getattr(quality_report, "issues", []) or [])
    quality_duration = getattr(quality_report, "duration_seconds", None)
    quality_bitrate = getattr(quality_report, "bitrate_kbps", None)
    _update_capture_state(
        capture_status="finalized",
        capture_file=Path(filepath).name,
        capture_quality=("suspeita" if quality_suspicious else "ok"),
        capture_duration_seconds=quality_duration,
        capture_finished_at=time.time(),
    )
    if quality_suspicious:
        log.warning("Gravacao suspeita para @%s: %s", target_user, "; ".join(quality_issues))
        notify_recording_quality_warning(target_user, quality_report.telegram_text(target_user))

    if os.getenv("LOCAL_RECORDING_ONLY", "").strip().lower() == "true":
        log.info("Gravacao finalizada localmente. Envio ao Drive desativado.")
        _update_capture_state(capture_status="saved_locally", capture_uploaded_at=None, capture_error="")
        _mark_recording_completed(target_user, live_identifier, local=True)
        return True

    log.info("Download concluido, enviando para o Drive...")
    success = _upload_with_retries(filepath, log)
    if not success:
        log.error("Upload falhou na task para @%s", target_user)
        _update_capture_state(capture_status="upload_failed", capture_error="drive_upload_failed")
        if notify_failures:
            notify_upload_failed(target_user)
        raise RuntimeError(f"Upload falhou para {target_user}")

    try:
        _mark_recording_completed(target_user, live_identifier)
        from live_archive.operational_state import update_runtime_state

        update_runtime_state(
            last_upload=Path(filepath).name,
            last_upload_at=time.time(),
            last_quality_status=("suspeita" if quality_suspicious else "ok"),
        )
    except Exception as exc:
        log.warning("Upload concluido, mas nao foi possivel atualizar estado operacional: %s", exc)

    try:
        notify_upload_succeeded(
            target_user,
            duration_seconds=quality_duration,
            size_mb=Path(filepath).stat().st_size / (1024 * 1024),
            bitrate_kbps=quality_bitrate,
            format_name=Path(filepath).suffix.lstrip(".").upper(),
        )
    except Exception as exc:
        log.warning("Upload concluido, mas alerta de sucesso falhou: %s", exc)

    _update_capture_state(capture_status="uploaded", capture_uploaded_at=time.time(), capture_error="")
    log.info("Task finalizada com sucesso para @%s", target_user)
    return True


def _upload_with_retries(filepath: str, log) -> bool:
    attempts = max(1, UPLOAD_RETRY_ATTEMPTS)
    for attempt in range(1, attempts + 1):
        if upload_to_drive(filepath):
            return True

        if attempt >= attempts:
            break

        log.warning(
            "Upload falhou para %s. Nova tentativa em %ds (%d/%d)",
            filepath,
            UPLOAD_RETRY_SLEEP_SECONDS,
            attempt + 1,
            attempts,
        )
        time.sleep(max(0, UPLOAD_RETRY_SLEEP_SECONDS))

    return False


def process_live_inline(
    target_user: str,
    live_identifier: str | None = None,
    trigger_source: str = "polling",
    max_attempts: int = 4,
) -> bool:
    """Executa a gravacao no proprio processo, usado em deploy sem Redis/Celery."""
    from live_archive.logger import get_logger

    log = get_logger("inline_worker")
    log.info("=== Iniciando processamento inline para @%s ===", target_user)

    ensure_directories()
    lock_path = _acquire_recording_lock(target_user, log, live_identifier)
    if lock_path is None:
        return False

    try:
        for attempt in range(max_attempts):
            try:
                return _run_live_pipeline(
                    target_user,
                    log,
                    notify_start=(attempt == 0),
                    live_identifier=live_identifier,
                    notify_failures=False,
                    trigger_source=trigger_source,
                )
            except Exception as exc:
                if attempt >= max_attempts - 1:
                    log.error("Falha definitiva no processamento inline: %s", exc, exc_info=True)
                    notify_exception(f"Falha definitiva apos {max_attempts} tentativas inline para @{target_user}")
                    return False

                retry_countdown = 60 * (3 ** attempt)
                log.warning(
                    "Erro no processamento inline: %s. Nova tentativa em %ds (%d/%d)",
                    exc,
                    retry_countdown,
                    attempt + 2,
                    max_attempts,
                )
                time.sleep(retry_countdown)
    finally:
        _release_recording_lock(lock_path)


@app.task(name="tasks.process_live_task", bind=True, max_retries=3)
def process_live_task(
    self,
    target_user: str,
    live_identifier: str | None = None,
    trigger_source: str = "polling",
    notify_start: bool | None = None,
):
    """Baixa a live e envia o arquivo final para o Google Drive."""
    from live_archive.logger import get_logger

    log = get_logger("celery_worker")
    log.info("=== Iniciando task para @%s ===", target_user)

    ensure_directories()
    lock_path = _acquire_recording_lock(target_user, log, live_identifier)
    if lock_path is None:
        return False

    try:
        return _run_live_pipeline(
            target_user,
            log,
            notify_start=(self.request.retries == 0) if notify_start is None else bool(notify_start),
            live_identifier=live_identifier,
            notify_failures=False,
            trigger_source=trigger_source,
        )

    except Exception as exc:
        log.error("Erro na task: %s", exc, exc_info=True)
        if trigger_source == "fbns":
            log.error("Task FBNS encerrada sem retry para evitar repetir consultas da conta reservada.")
            notify_exception(f"Falha na captura iniciada por notificacao para @{target_user}; confira o painel e o log da gravacao.")
            return False
        try:
            # Backoff exponencial: 60s, 180s, 540s
            retry_countdown = 60 * (3 ** self.request.retries)
            log.info("Agendando retry em %ds (tentativa %d/3)", retry_countdown, self.request.retries + 1)
            self.retry(countdown=retry_countdown)
        except self.MaxRetriesExceededError:
            notify_exception(f"Falha definitiva apos 3 tentativas na task para @{target_user}")
            return False
    finally:
        _release_recording_lock(lock_path)
