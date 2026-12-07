from __future__ import annotations

import asyncio
import io
import logging
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from live_archive.config import RCLONE_CONFIG_FILE, RCLONE_FOLDER, RCLONE_REMOTE, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from live_archive.logger import get_logger
from live_archive.redaction import attach_redaction_filter, sanitize_sensitive_text

log = get_logger("notifier")

# HTTP request URLs contain the Telegram bot token. Never emit them in logs.
for _http_logger_name in ("httpx", "httpcore", "telegram"):
    _http_logger = logging.getLogger(_http_logger_name)
    _http_logger.setLevel(logging.WARNING)
    attach_redaction_filter(_http_logger)

_bot_loop: asyncio.AbstractEventLoop | None = None
_bot_thread: threading.Thread | None = None
_last_send_time: float = 0.0
_send_lock = threading.Lock()
_MIN_MSG_INTERVAL_SECONDS = 0.5


def _execute_async_send(coro_fn) -> None:
    """Executa corrotina assincrona de forma segura em qualquer contexto de thread ou loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: asyncio.run(coro_fn()))
            return future.result(timeout=20)
    elif _bot_loop and not _bot_loop.is_closed():
        future = asyncio.run_coroutine_threadsafe(coro_fn(), _bot_loop)
        return future.result(timeout=20)
    else:
        return asyncio.run(coro_fn())


def send_message(text: str, max_retries: int = 3) -> bool:
    """
    Envia mensagem no Telegram via bot com backoff, retentativas e protecao de taxa.
    Se token/chat_id nao estiverem definidos, ignora silenciosamente.
    """
    global _last_send_time
    text = sanitize_sensitive_text(text)
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("Telegram nao configurado. Notificacao ignorada.")
        return False

    async def _send() -> None:
        from telegram import Bot

        bot = Bot(token=TELEGRAM_BOT_TOKEN)
        if len(text) > 4000:
            short_msg = text[:200] + "\n\n...(Mensagem muito longa, veja o anexo)"
            await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=short_msg)

            f = io.BytesIO(text.encode("utf-8"))
            f.name = "mensagem_longa.txt"
            await bot.send_document(chat_id=TELEGRAM_CHAT_ID, document=f)
        else:
            await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)

    with _send_lock:
        now = time.time()
        elapsed = now - _last_send_time
        if elapsed < _MIN_MSG_INTERVAL_SECONDS:
            time.sleep(_MIN_MSG_INTERVAL_SECONDS - elapsed)

        for attempt in range(1, max_retries + 1):
            try:
                _execute_async_send(_send)
                _last_send_time = time.time()
                log.info("Mensagem enviada para o Telegram.")
                return True
            except Exception as exc:
                exc_str = str(exc).lower()
                retry_after = 2.0 * attempt

                retry_attr = getattr(exc, "retry_after", None)
                if isinstance(retry_attr, (int, float)) and retry_attr > 0:
                    retry_after = float(retry_attr) + 0.5
                elif "retry after" in exc_str or "too many requests" in exc_str or "429" in exc_str:
                    import re

                    match = re.search(r"retry after\s+(\d+)", exc_str)
                    if match:
                        retry_after = float(match.group(1)) + 0.5

                if attempt < max_retries:
                    log.warning(
                        "Falha ao enviar Telegram (tentativa %d/%d: %s). Retentando em %.1fs...",
                        attempt,
                        max_retries,
                        exc,
                        retry_after,
                    )
                    time.sleep(retry_after)
                else:
                    log.error("Falha definitiva ao enviar Telegram apos %d tentativas: %s", max_retries, exc)
                    return False
    return False


def notify_live_started(username: str) -> None:
    send_message(
        f"LIVE ON!\n\n"
        f"@{username} acabou de entrar ao vivo.\n"
        f"O sistema detectou a live e esta tentando iniciar a gravacao."
    )


def notify_download_failed(username: str, reason: str | None = None) -> None:
    msg = f"AVISO\n\nA live de @{username} terminou, mas houve falha no download."
    if reason:
        msg += f"\nMotivo: {reason}"
    send_message(msg)


def notify_upload_succeeded(
    username: str,
    duration_seconds: float | None = None,
    size_mb: float | None = None,
    resolution: str | None = None,
    bitrate_kbps: float | None = None,
    format_name: str | None = None,
    source: str | None = None,
    extra_stats: dict[str, Any] | None = None,
) -> None:
    lines = [
        "Upload concluido",
        "",
        f"A live de @{username} foi encerrada e enviada para o Google Drive.",
    ]
    stats_lines = []
    if duration_seconds is not None:
        stats_lines.append(f"• Duracao: {duration_seconds:.1f}s ({duration_seconds/60:.1f} min)")
    if size_mb is not None:
        stats_lines.append(f"• Tamanho: {size_mb:.2f} MB")
    if resolution:
        stats_lines.append(f"• Resolucao: {resolution}")
    if bitrate_kbps is not None:
        stats_lines.append(f"• Bitrate: {bitrate_kbps:.0f} kbps")
    if format_name:
        stats_lines.append(f"• Formato: {format_name}")
    if source:
        stats_lines.append(f"• Fonte de captura: {source}")
    if extra_stats:
        for k, v in extra_stats.items():
            stats_lines.append(f"• {k}: {v}")

    if stats_lines:
        lines.append("")
        lines.append("Metricas da gravacao:")
        lines.extend(stats_lines)

    send_message("\n".join(lines))


def notify_upload_failed(username: str, reason: str | None = None) -> None:
    msg = f"Falha de upload\n\nA live de @{username} foi baixada, mas o upload para o Google Drive falhou."
    if reason:
        msg += f"\nDetalhes: {reason}"
    send_message(msg)


def notify_recording_finalized(
    username: str,
    filepath: str | Path | None = None,
    duration_seconds: float | None = None,
    size_mb: float | None = None,
    resolution: str | None = None,
    bitrate_kbps: float | None = None,
    format_name: str | None = None,
    source: str | None = None,
) -> None:
    lines = [
        "GRAVACAO FINALIZADA",
        "",
        f"Conta alvo: @{username}",
    ]
    if filepath:
        lines.append(f"Arquivo: {Path(filepath).name}")
    if duration_seconds is not None:
        lines.append(f"• Duracao: {duration_seconds:.1f}s ({duration_seconds/60:.1f} min)")
    if size_mb is not None:
        lines.append(f"• Tamanho: {size_mb:.2f} MB")
    if resolution:
        lines.append(f"• Resolucao: {resolution}")
    if bitrate_kbps is not None:
        lines.append(f"• Bitrate: {bitrate_kbps:.0f} kbps")
    if format_name:
        lines.append(f"• Formato: {format_name}")
    if source:
        lines.append(f"• Fonte: {source}")
    send_message("\n".join(lines))


def notify_stream_promoted(
    username: str,
    source: str,
    candidate_path: str | Path | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    lines = [
        "STREAM PROMOVIDO",
        "",
        f"Conta alvo: @{username}",
        f"Fonte promovida: {source}",
    ]
    if candidate_path:
        lines.append(f"Arquivo: {Path(candidate_path).name}")
    if details:
        lines.append("")
        lines.append("Detalhes:")
        for k, v in details.items():
            lines.append(f"• {k}: {v}")
    send_message("\n".join(lines))


def notify_account_degraded(
    label: str,
    reason: str,
    remaining_usable: int | None = None,
) -> None:
    lines = [
        "CONTA INSTAGRAM DEGRADADA",
        "",
        f"Conta: {label}",
        f"Motivo: {reason}",
    ]
    if remaining_usable is not None:
        lines.append(f"Contas restantes ativas: {remaining_usable}")
    lines.extend([
        "",
        "O pool isolou esta conta automaticamente para proteger o monitoramento.",
    ])
    send_message("\n".join(lines))


def notify_recording_quality_warning(username: str, report_text: str) -> None:
    send_message(
        "ALERTA DE QUALIDADE\n\n"
        "A live foi gravada, mas o arquivo final parece suspeito.\n"
        "O upload vai continuar para nao perder a copia.\n\n"
        f"{report_text}"
    )


def notify_low_disk_space(path: str, free_gb: float, min_gb: float) -> None:
    from live_archive.operational_state import transition_alert

    if not transition_alert("low_disk_space", True):
        return
    send_message(
        f"ALERTA: DISCO QUASE CHEIO\n\n"
        f"Espaco insuficiente para iniciar novas gravacoes.\n"
        f"Diretorio: {path}\n"
        f"Livre: {free_gb:.2f} GB\n"
        f"Minimo exigido: {min_gb:.2f} GB"
    )


def notify_authentication_failed(message: str) -> bool:
    return send_message(
        f"ALERTA DE AUTENTICACAO\n\n"
        f"O sistema precisa de intervencao manual.\n\n"
        f"Detalhes: {message}"
    )


def notify_authentication_failed_once(account_key: str, message: str) -> bool:
    """Envia um alerta por incidente de conta, persistindo a deduplicacao em /data."""
    from live_archive.operational_state import transition_alert

    if not transition_alert(f"account_auth_failure:{account_key}", True):
        return False
    return notify_authentication_failed(message)


def clear_authentication_alert(account_key: str) -> None:
    """Permite novo alerta apenas depois que a conta voltar a responder de forma confiavel."""
    from live_archive.operational_state import transition_alert

    transition_alert(f"account_auth_failure:{account_key}", False)


def notify_fbns_down(state: str, reason: str, interval_seconds: int) -> None:
    """Explica a degradacao sem afirmar que uma sessao do navegador expirou."""
    minutes = max(1, round(interval_seconds / 60))
    if interval_seconds == 0:
        send_message(
            f"FBNS INDISPONIVEL\n\nMotivo: {reason}\n"
            "Deteccao por push indisponivel; consultas periodicas continuam desativadas."
        )
        return
    send_message(
        "FBNS EM MODO OPCIONAL\n\n"
        f"Estado: {state}\n"
        f"Motivo reportado: {reason}\n\n"
        f"O polling continua tentando a cada {minutes} minuto(s), mas pode nao detectar uma live.\n"
        "Isso nao prova que o sessionid do navegador expirou; o cliente privado pode "
        "rejeitar uma sessao ainda valida. Consulte o estado da ultima rodada no painel."
    )


def notify_fbns_recovered(*, push_only: bool = False) -> None:
    if push_only:
        send_message("FBNS RECUPERADO\n\nPush voltou a ficar disponivel, sem polling.")
        return
    send_message("FBNS RECUPERADO\n\nPush voltou a ficar disponivel. O polling de seguranca continua ativo.")


def notify_accounts_recovered() -> None:
    send_message("CONTAS INSTAGRAM RECUPERADAS\n\nUma conta voltou a ficar disponivel para as proximas rodadas de polling.")


def notify_detection_inconclusive(reason: str | None = None) -> None:
    details = f"\n\nMotivo: {reason}" if reason else ""
    send_message(
        "DETECCAO INCONCLUSIVA\n\n"
        "Nao foi possivel confirmar se o perfil monitorado esta ao vivo ou offline. "
        "Nenhuma gravacao foi iniciada nesta rodada.\n\n"
        "O polling continua, mas nao garante detectar uma live enquanto as fontes "
        "nao fornecerem um sinal confiavel."
        f"{details}"
    )


def notify_detection_recovered() -> None:
    send_message("DETECCAO RECUPERADA\n\nO monitor voltou a receber uma resposta confiavel do Instagram.")


def notify_error(message: str) -> None:
    send_message(f"ERRO INTERNO\n\n{message}")


def notify_exception(context_msg: str) -> None:
    """Envia um alerta contendo o contexto e o stacktrace completo."""
    tb = traceback.format_exc()
    send_message(f"FALHA CRITICA\n\n{context_msg}\n\nTraceback:\n{tb}")


# ============================================================================
# Bot Polling (Comandos)
# ============================================================================


def _get_service_status() -> str:
    """Retorna status verificando conexao com Redis."""
    try:
        import socket as _sock
        s = _sock.create_connection(("redis", 6379), timeout=2)
        s.close()
        return "active"
    except Exception:
        try:
            import socket as _sock
            s = _sock.create_connection(("localhost", 6379), timeout=2)
            s.close()
            return "active"
        except Exception as e:
            return f"inactive ({e})"


def _get_last_log_lines(num_lines: int = 5) -> str:
    """Retorna ultimas N linhas do log."""
    from live_archive.config import LOG_FILE
    log_file = LOG_FILE

    if not log_file.exists():
        return "[LOG NAO ENCONTRADO]"

    try:
        with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        if not lines:
            return "[LOG VAZIO]"

        last_lines = lines[-num_lines:]
        return "".join(last_lines)
    except Exception as e:
        return f"[ERRO AO LER LOG: {e}]"


def _get_disk_space() -> str:
    """Retorna info de espaco em disco."""
    try:
        from live_archive.config import DOWNLOAD_DIR

        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(DOWNLOAD_DIR)
        total_gb = usage.total / (1024 ** 3)
        used_gb = usage.used / (1024 ** 3)
        free_gb = usage.free / (1024 ** 3)
        percent = (usage.used / usage.total) * 100

        return (
            f"Disco de {DOWNLOAD_DIR}:\n"
            f"  Total: {total_gb:.2f} GB\n"
            f"  Usado: {used_gb:.2f} GB\n"
            f"  Livre: {free_gb:.2f} GB\n"
            f"  Uso: {percent:.1f}%"
        )
    except Exception as e:
        return f"[ERRO: {e}]"


def _get_operation_summary() -> str:
    """Resume o estado persistido sem despejar o log inteiro no Telegram."""
    try:
        from live_archive.operational_state import read_runtime_state

        state = read_runtime_state()
        capture = state.get("capture_status", "idle")
        target = state.get("capture_target", "-")
        last_round = state.get("last_round_status", "waiting")
        last_upload = state.get("last_upload", "nenhum")
        quality = state.get("last_quality_status", "-")
        return (
            f"Captura: {capture} (@{target})\n"
            f"Ultima rodada: {last_round}\n"
            f"Ultimo upload: {last_upload}\n"
            f"Qualidade: {quality}"
        )
    except Exception as exc:
        return f"Operacao: indisponivel ({exc})"


async def _cmd_status(update, context) -> None:
    """Comando /status."""
    if not _is_authorized_update(update):
        return
    status = _get_service_status()
    last_logs = _get_last_log_lines(5)
    disk_info = _get_disk_space()
    operation = _get_operation_summary()

    status_label = "OK" if "active" in status else "FALHA"
    response = f"""
Live Archive

Servico: [{status_label}] {status}

Armazenamento:
{disk_info}

Operacao:
{operation}

Ultimos Logs:
{last_logs}
"""
    await update.message.reply_text(response)


async def _cmd_lives(update, context) -> None:
    """Comando /lives."""
    if not _is_authorized_update(update):
        return
    from live_archive.config import DOWNLOAD_DIR
    downloads_dir = DOWNLOAD_DIR

    if not downloads_dir.exists() or not any(downloads_dir.iterdir()):
        await update.message.reply_text("Nenhuma live gravada ainda.")
        return

    files_info = []
    try:
        for filepath in sorted(downloads_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if filepath.is_file() and filepath.suffix.lower() in {".mkv", ".mp4", ".webm"} and filepath.stat().st_size > 0:
                size_mb = filepath.stat().st_size / (1024 * 1024)
                files_info.append(f"{filepath.name}: {size_mb:.2f} MB")
    except Exception as e:
        await update.message.reply_text(f"[ERRO] Nao consegui listar os arquivos: {e}")
        return

    response = "Lives gravadas\n\n" + "\n".join(files_info)

    if len(response) > 4000:
        for i in range(0, len(response), 4000):
            await update.message.reply_text(response[i : i + 4000])
    else:
        await update.message.reply_text(response)


async def _cmd_drive(update, context) -> None:
    """Comando /drive - lista arquivos no Google Drive."""
    if not _is_authorized_update(update):
        return
    try:
        result = subprocess.run(
            [
                "rclone",
                "--config",
                str(RCLONE_CONFIG_FILE),
                "ls",
                f"{RCLONE_REMOTE}:{RCLONE_FOLDER}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

        if result.returncode != 0:
            await update.message.reply_text(
                f"Erro ao conectar com o Drive:\n{result.stderr}",
            )
            return

        if not result.stdout.strip():
            await update.message.reply_text("Nenhum arquivo no Drive ainda.")
            return

        lines = result.stdout.strip().split("\n")
        formatted_lines = []
        for line in lines:
            parts = line.split(maxsplit=1)
            if len(parts) == 2:
                size_bytes = int(parts[0])
                filename = parts[1]
                size_mb = size_bytes / (1024 * 1024)
                formatted_lines.append(f"{filename}: {size_mb:.2f} MB")

        response = "Arquivos no Google Drive:\n\n" + "\n".join(formatted_lines)

        if len(response) > 4000:
            for i in range(0, len(response), 4000):
                await update.message.reply_text(response[i : i + 4000])
        else:
            await update.message.reply_text(response)

    except subprocess.TimeoutExpired:
        await update.message.reply_text("Timeout ao conectar com o Drive.")
    except Exception as e:
        await update.message.reply_text(f"[ERRO] {e}")


async def _cmd_restart(update, context) -> None:
    """Comando /restart - nao disponivel no Docker (use docker compose restart)."""
    if not _is_authorized_update(update):
        return
    await update.message.reply_text(
        "Comando indisponivel no modo Docker.\n"
        "Use docker compose restart diretamente na VPS.",
    )


def _is_authorized_update(update) -> bool:
    """Impede que um bot privado exponha status ou nomes de arquivos a terceiros."""
    expected = TELEGRAM_CHAT_ID.strip()
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    return bool(expected and chat_id is not None and str(chat_id) == expected)


async def _cmd_help(update, context) -> None:
    if not _is_authorized_update(update):
        return
    await update.message.reply_text(
        "Comandos disponiveis:\n"
        "/status - servicos, disco e ultimos eventos\n"
        "/lives - gravacoes locais validas\n"
        "/drive - arquivos confirmados no Google Drive\n"
        "/restart - instrucoes de reinicio seguro"
    )


async def _bot_main() -> None:
    """Loop assincrono do bot, sem signal handlers para uso em thread."""
    from telegram.ext import Application, CommandHandler

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("status", _cmd_status))
    app.add_handler(CommandHandler("lives", _cmd_lives))
    app.add_handler(CommandHandler("drive", _cmd_drive))
    app.add_handler(CommandHandler("restart", _cmd_restart))
    app.add_handler(CommandHandler("help", _cmd_help))

    async with app:
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        await asyncio.Event().wait()


def _run_bot_async() -> None:
    """Roda o bot em event loop dedicado com reconexao automatica."""
    global _bot_loop

    backoff = 5
    max_backoff = 300  # 5 minutos maximo

    while True:
        try:
            _bot_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(_bot_loop)
            _bot_loop.run_until_complete(_bot_main())
            backoff = 5  # Reseta backoff em caso de sucesso
        except Exception as e:
            log.error("Erro no bot Telegram (reconectando em %ds): %s", backoff, e)
            import time
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)
        finally:
            if _bot_loop and not _bot_loop.is_closed():
                try:
                    _bot_loop.close()
                except Exception:
                    pass
            _bot_loop = None


def start_bot_polling() -> None:
    """
    Inicia o bot do Telegram em thread separada.
    Chamar uma unica vez no processo do dashboard (processo de longa duracao).
    """
    global _bot_thread

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("Bot Telegram nao configurado (token/chat_id ausente). Pulando.")
        return

    if _bot_thread and _bot_thread.is_alive():
        return

    _bot_thread = threading.Thread(
        target=_run_bot_async,
        daemon=True,
        name="telegram-bot",
    )
    _bot_thread.start()
    log.info("Bot Telegram iniciado em thread separada (com reconexao automatica).")


def run_bot_forever() -> None:
    """Executa o bot no processo principal (uso opcional via telegram_bot.py)."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausente. Configure o .env e reinicie o servico.")
        raise SystemExit(1)

    from telegram.ext import Application, CommandHandler

    log.info("Iniciando bot Telegram (polling continuo)...")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("status", _cmd_status))
    app.add_handler(CommandHandler("lives", _cmd_lives))
    app.add_handler(CommandHandler("drive", _cmd_drive))
    app.add_handler(CommandHandler("restart", _cmd_restart))
    app.add_handler(CommandHandler("help", _cmd_help))

    app.run_polling(drop_pending_updates=True)
