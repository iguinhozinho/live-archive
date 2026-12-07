from __future__ import annotations

import argparse
import json
import os
import random
import socket
import tempfile
import time
from pathlib import Path

from live_archive.config import (
    FBNS_ONLY,
    AUTO_RECOVERY_UPLOADS,
    FALLBACK_POLL_INTERVAL,
    FALLBACK_POLL_JITTER_MAX,
    FALLBACK_POLL_JITTER_MIN,
    FBNS_DOWN_ALERT_INTERVAL_SECONDS,
    LOCK_MAX_AGE_SECONDS,
    LOG_DIR,
    POLL_INTERVAL,
    POLL_JITTER_MAX,
    POLL_JITTER_MIN,
    POLL_WHEN_FBNS_ACTIVE,
    TARGETS,
    ensure_directories,
    validate_configuration,
    validate_runtime_configuration,
)
from live_archive.logger import get_logger

log = get_logger("main")
LOCK_FILE = LOG_DIR / "live_archive_ripper.lock"

# Estado global para rastrear FBNS e evitar spam de alertas
_fbns_was_active: bool = True
_last_fbns_alert_time: float = 0.0
_last_fbns_log_signature: tuple[str, str] | None = None
_last_fbns_log_time: float = 0.0


def _current_process_start_time(pid: int) -> str | None:
    stat_file = Path(f"/proc/{pid}/stat")
    if not stat_file.exists():
        return None

    try:
        # Field 22 is the process start time in clock ticks since boot.
        return stat_file.read_text(encoding="utf-8").split()[21]
    except Exception:
        return None


def _read_lock() -> dict[str, str | int] | None:
    try:
        raw = LOCK_FILE.read_text(encoding="utf-8").strip()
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

    try:
        return {"pid": int(raw), "legacy": "true"}
    except Exception:
        return None


def is_already_running() -> bool:
    """Evita execucoes simultaneas usando arquivo de lock com PID."""
    if not LOCK_FILE.exists():
        return False

    lock_age = time.time() - LOCK_FILE.stat().st_mtime
    if lock_age > LOCK_MAX_AGE_SECONDS:
        log.warning(
            "Lock antigo encontrado (idade %.0fs). Removendo para retomar monitoramento.",
            lock_age,
        )
        LOCK_FILE.unlink(missing_ok=True)
        return False

    lock = _read_lock()
    if not lock:
        LOCK_FILE.unlink(missing_ok=True)
        return False

    try:
        pid = int(lock.get("pid", 0))
    except Exception:
        LOCK_FILE.unlink(missing_ok=True)
        return False

    if pid == os.getpid():
        log.warning("Lock aponta para o PID atual (%s). Removendo lock herdado/stale.", pid)
        LOCK_FILE.unlink(missing_ok=True)
        return False

    expected_start_time = str(lock.get("start_time") or "")
    actual_start_time = _current_process_start_time(pid)
    if expected_start_time and actual_start_time and expected_start_time != actual_start_time:
        log.warning("Lock aponta para PID reutilizado (%s). Removendo lock antigo.", pid)
        LOCK_FILE.unlink(missing_ok=True)
        return False

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        LOCK_FILE.unlink(missing_ok=True)
        return False
    except Exception:
        return False


def create_lock() -> None:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "start_time": _current_process_start_time(os.getpid()),
        "created_at": time.time(),
    }
    LOCK_FILE.write_text(json.dumps(payload), encoding="utf-8")


def remove_lock() -> None:
    LOCK_FILE.unlink(missing_ok=True)


def run_config_check() -> int:
    ensure_directories()
    issues = validate_configuration()

    if issues:
        print("Configuracao pendente:")
        for issue in issues:
            print(f"- {issue}")
        return 1

    print("Configuracao valida.")
    return 0


def get_fbns_health() -> dict[str, object]:
    global _last_fbns_log_signature, _last_fbns_log_time
    from live_archive.fbns_status import read_fbns_health

    health = read_fbns_health()
    if not health.get("active"):
        state = str(health.get("state", "degradado"))
        reason = str(health.get("reason", "sem motivo"))
        signature = (state, reason)
        now = time.time()
        if (
            signature != _last_fbns_log_signature
            or now - _last_fbns_log_time >= FBNS_DOWN_ALERT_INTERVAL_SECONDS
        ):
            log.warning("FBNS opcional em %s: %s", state, reason)
            _last_fbns_log_signature = signature
            _last_fbns_log_time = now
    return health


def is_fbns_active() -> bool:
    return bool(get_fbns_health().get("active"))


def run_daily_health_check() -> None:
    """Executa somente manutencao local; nao autentica contas fora do polling."""
    from live_archive.recording_retention import cleanup_confirmed_recordings

    health_file = LOG_DIR / "last_maintenance.txt"
    try:
        last_run = float(health_file.read_text(encoding="utf-8").strip())
        if time.time() - last_run < 86400:
            return
    except Exception:
        pass
    removed = cleanup_confirmed_recordings()
    health_file.write_text(str(time.time()), encoding="utf-8")
    log.info("Manutencao diaria concluida. Copias expiradas removidas: %d", len(removed))


def enqueue_live_task(
    target_user: str,
    live_identifier: str | None = None,
    trigger_source: str = "polling",
) -> None:
    from live_archive.tasks import enqueue_or_run_live_task

    enqueue_or_run_live_task(target_user, live_identifier=live_identifier, trigger_source=trigger_source)


def check_external_live_signal(target_user: str):
    from live_archive.external_signals import find_external_live_signal

    return find_external_live_signal(target_user)


def _handle_fbns_status(health: dict[str, object]) -> bool:
    """Alerta apenas em transicoes e nunca diagnostica cookie sem evidencia."""
    global _fbns_was_active
    from live_archive.notifier import notify_fbns_down, notify_fbns_recovered
    from live_archive.operational_state import transition_alert, update_runtime_state

    active = bool(health.get("active"))
    state = str(health.get("state") or "degradado")
    reason = str(health.get("reason") or "sem motivo")
    update_runtime_state(
        fbns_state=state,
        fbns_reason=reason,
        polling_mode="disabled" if FBNS_ONLY else ("normal" if active else "fallback_5_min"),
    )
    # O motivo pode oscilar durante uma tentativa interna de reconexao. Para o
    # Telegram importa apenas a transicao operacional, nao cada detalhe tecnico.
    alert_state = "active" if active else "degraded"
    if active:
        if transition_alert("fbns_operational", alert_state):
            if FBNS_ONLY:
                notify_fbns_recovered(push_only=True)
            else:
                notify_fbns_recovered()
        _fbns_was_active = True
        return True
    if transition_alert("fbns_operational", alert_state):
        notify_fbns_down(state, reason, 0 if FBNS_ONLY else FALLBACK_POLL_INTERVAL)
    _fbns_was_active = False
    return False


def _handle_account_availability(live_check) -> None:
    from live_archive.notifier import (
        notify_account_degraded,
        notify_accounts_recovered,
        notify_authentication_failed,
        notify_detection_inconclusive,
    )
    from live_archive.operational_state import transition_alert, update_runtime_state

    update_runtime_state(
        last_round_at=time.time(),
        last_round_status=live_check.status,
        last_round_reason=live_check.reason,
    )
    detection_uncertain = live_check.status in {"unknown", "unavailable"}
    uncertainty_started = transition_alert("live_detection_uncertain", detection_uncertain)

    if live_check.status == "unavailable":
        if transition_alert("accounts_unavailable", "true"):
            reason = str(live_check.reason or "").lower()
            account_auth_alert_already_sent = any(
                marker in reason
                for marker in ("auth_failed", "auth_rejected", "challenge", "login_required", "checkpoint")
            )
            if not account_auth_alert_already_sent:
                notify_authentication_failed(
                    "Todas as contas disponiveis para a rodada ficaram indisponiveis. "
                    "O polling foi preservado e aguardara o fim dos cooldowns."
                )
        return

    # A persistent unknown state is one incident; avoid repeating the same
    # Telegram alert every few hours. A confirmed result resets the transition.
    if live_check.status == "unknown" and uncertainty_started:
        notify_detection_inconclusive(live_check.reason)

    # Trata degradacao granular de conta individual caso sinalizada na checagem
    account_label = getattr(live_check, "account_label", None)
    if account_label and live_check.status == "unknown" and live_check.reason in {"rate_limit", "auth_failed", "challenge"}:
        if transition_alert(f"account_degraded_{account_label}", live_check.reason):
            notify_account_degraded(account_label, live_check.reason)

    # Uma consulta desconhecida nao recupera a conta: ela pode ser apenas timeout.
    if live_check.status in {"offline", "live"} and transition_alert(
        "accounts_unavailable", "false", initial="false"
    ):
        notify_accounts_recovered()


def _handle_runtime_configuration_issues(issues: list[str]) -> bool:
    """Report configuration problems once without crashing every poll round."""
    from live_archive.notifier import notify_detection_inconclusive
    from live_archive.operational_state import transition_alert, update_runtime_state

    if not issues:
        transition_alert("runtime_configuration", "ok")
        return False

    reason = "; ".join(issues)
    update_runtime_state(
        last_round_at=time.time(),
        last_round_status="unavailable",
        last_round_reason=f"config:{reason}",
    )
    log.error("Configuracao pendente; polling desta rodada nao sera executado: %s", reason)
    if transition_alert("runtime_configuration", reason):
        notify_detection_inconclusive(
            "Configuracao pendente: " + reason + ". O sistema continuara em espera e avisara quando voltar ao normal."
        )
    return True


def main(trigger_download_target: str | None = None) -> None:
    ensure_directories()
    from live_archive.broadcast_audit import save_broadcast_id
    from live_archive.monitor import is_user_live
    from live_archive.notifier import notify_exception
    from live_archive.operational_state import update_runtime_state
    from live_archive.recovery import upload_pending_recordings

    if is_already_running():
        log.info("Execucao ja em andamento (lock ativo). Encerrando.")
        return

    create_lock()

    try:
        try:
            update_runtime_state(
                poller_pid=os.getpid(),
                poller_active=True,
                last_poll_at=time.time(),
            )
        except Exception as exc:
            log.warning("Falha ao registrar inicio do poller (%s).", type(exc).__name__)

        issues = validate_runtime_configuration()
        if _handle_runtime_configuration_issues(issues):
            return

        if trigger_download_target:
            log.info("=== Evento FBNS recebido: ENVIANDO PARA FILA CELERY (@%s) ===", trigger_download_target)
            enqueue_live_task(trigger_download_target, trigger_source="manual")
            return

        fbns_health = get_fbns_health()
        try:
            fbns_active = _handle_fbns_status(fbns_health)
        except Exception as exc:
            fbns_active = bool(fbns_health.get("active"))
            log.warning("Falha ao registrar estado FBNS (%s).", type(exc).__name__)

        if FBNS_ONLY:
            log.info("Modo somente FBNS: consultas periodicas desativadas.")
            return

        if fbns_active and not POLL_WHEN_FBNS_ACTIVE:
            log.info("FBNS ativo. Deteccao instantanea funcionando. Polling desativado.")
            return

        if fbns_active:
            log.info("FBNS ativo, mas executando polling de seguranca.")

        if not fbns_active:
            log.warning(
                "FBNS offline. Usando FALLBACK LENTO (intervalo real: %ss) para proteger as contas.",
                FALLBACK_POLL_INTERVAL,
            )

        run_daily_health_check()

        for target in TARGETS:
            external_signal = check_external_live_signal(target)
            if not external_signal:
                continue

            log.warning(
                "Live detectada por provider externo. target=@%s provider=%s. Enviando para fila Celery.",
                target,
                external_signal.provider,
            )
            enqueue_live_task(
                target,
                live_identifier=external_signal.identifier,
                trigger_source=f"external:{external_signal.provider}",
            )
            if external_signal.identifier:
                try:
                    save_broadcast_id(target, external_signal.identifier)
                except Exception as exc:
                    log.warning("Falha na auditoria da live (%s).", type(exc).__name__)
            return

        if not fbns_active:
            jitter_min = FALLBACK_POLL_JITTER_MIN
            jitter_max = FALLBACK_POLL_JITTER_MAX
        else:
            jitter_min = POLL_JITTER_MIN
            jitter_max = POLL_JITTER_MAX

        if jitter_max > 0:
            min_delay = max(jitter_min, 0)
            max_delay = max(jitter_max, min_delay)
            delay = random.uniform(min_delay, max_delay)
            log.info("Jitter anti-padrao: aguardando %.0fs antes da verificacao", delay)
            time.sleep(delay)

        log.info("=== Verificacao iniciada (fallback) - alvos: %s ===", TARGETS)

        for target in TARGETS:
            live_check = is_user_live(target)
            is_live, broadcast_id = live_check
            try:
                _handle_account_availability(live_check)
            except Exception as exc:
                log.warning("Falha ao atualizar estado da rodada (%s).", type(exc).__name__)
            if not is_live:
                if live_check.status in {"unknown", "unavailable"}:
                    log.warning(
                        "Estado de @%s ficou %s nesta rodada; nenhuma gravacao sera iniciada.",
                        target,
                        live_check.status,
                    )
                else:
                    log.info("Nenhuma live detectada para @%s. Indo para o proximo alvo.", target)
                continue

            log.info(
                "Live detectada (fallback). target=@%s. Enviando para fila Celery.",
                target,
            )
            if broadcast_id:
                try:
                    save_broadcast_id(target, broadcast_id)
                except Exception as exc:
                    log.warning("Falha na auditoria da live (%s).", type(exc).__name__)

            try:
                enqueue_live_task(target, live_identifier=broadcast_id, trigger_source="polling")
            except Exception as exc:
                log.error("Falha ao iniciar tarefa para @%s (%s).", target, type(exc).__name__)
                try:
                    update_runtime_state(
                        last_dispatch_failure_at=time.time(),
                        last_dispatch_failure_target=target,
                        last_dispatch_failure_reason=type(exc).__name__,
                    )
                except Exception as state_error:
                    log.warning("Falha ao registrar erro de fila (%s).", type(state_error).__name__)
                try:
                    notify_exception(f"Falha ao iniciar tarefa para @{target} ({type(exc).__name__}).")
                except Exception as alert_error:
                    log.warning("Falha ao emitir alerta de captura (%s).", type(alert_error).__name__)
        if AUTO_RECOVERY_UPLOADS:
            try:
                upload_pending_recordings(notify=False)
            except Exception as exc:
                log.warning("Recuperacao de uploads falhou (%s).", type(exc).__name__)
    except Exception as exc:
        log.error("Erro critico em main(): %s", exc, exc_info=True)
        notify_exception(f"Erro critico em main(): {exc}")
    finally:
        remove_lock()
        try:
            update_runtime_state(poller_active=False)
        except Exception:
            pass
        log.info("=== Execucao finalizada ===\n")


def _effective_poll_interval() -> int:
    """Retorna o intervalo de polling correto baseado no estado do FBNS."""
    if _fbns_was_active:
        return POLL_INTERVAL
    return FALLBACK_POLL_INTERVAL


def loop_sleep_seconds(iteration_started_at: float, now: float | None = None) -> float:
    """Mantem o intervalo efetivo como intervalo aproximado entre inicios de verificacao."""
    current_time = time.monotonic() if now is None else now
    elapsed = max(current_time - iteration_started_at, 0)
    interval = _effective_poll_interval()
    return max(interval - elapsed, 0)


def run_loop(trigger_download_target: str | None = None) -> None:
    log.info("Iniciando loop continuo do poller. Intervalo normal: %ss / Fallback: %ss", POLL_INTERVAL, FALLBACK_POLL_INTERVAL)
    while True:
        iteration_started_at = time.monotonic()
        main(trigger_download_target=trigger_download_target)
        if trigger_download_target:
            return
        sleep_seconds = loop_sleep_seconds(iteration_started_at)
        mode = "somente FBNS" if FBNS_ONLY else ("FBNS ativo" if _fbns_was_active else "FALLBACK LENTO")
        log.info(
            "Aguardando %.0fs ate a proxima verificacao (%s).",
            sleep_seconds,
            mode,
        )
        time.sleep(sleep_seconds)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live Archive")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Valida configuracao e dependencias externas sem iniciar o monitoramento.",
    )
    parser.add_argument(
        "--trigger-download",
        type=str,
        help="Ignora verificacao de live e inicia download imediatamente para o usuario especificado (via FBNS).",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Executa verificacoes continuamente no mesmo processo para preservar sessoes em memoria.",
    )
    args = parser.parse_args()

    if args.check:
        raise SystemExit(run_config_check())

    if args.loop:
        run_loop(trigger_download_target=args.trigger_download)
    else:
        main(trigger_download_target=args.trigger_download)
