from __future__ import annotations

import argparse
import json
import os
import socket
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse

from live_archive.config import (
    AUDIO_REPAIR_ENABLED,
    DUAL_RECORDING_ENABLED,
    DOWNLOAD_DIR,
    EXTERNAL_LIVE_SIGNALS_ENABLED,
    EXTERNAL_LIVE_SIGNALS_FILE,
    EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS,
    FALLBACK_POLL_INTERVAL,
    FALLBACK_POLL_JITTER_MAX,
    FALLBACK_POLL_JITTER_MIN,
    LOG_FILE,
    MANIFEST_RACE_ENABLED,
    OFFLINE_CONFIRMATION_ACCOUNTS,
    POLL_INTERVAL,
    POLL_JITTER_MAX,
    POLL_JITTER_MIN,
    QUALITY_WARN_MANIFEST_BITRATE_RATIO,
    QUALITY_WARN_MAX_VIDEO_GAP_COUNT,
    QUALITY_WARN_MAX_VIDEO_GAP_SECONDS,
    QUALITY_WARN_MIN_BITRATE_KBPS,
    RCLONE_CONFIG_FILE,
    RCLONE_REMOTE,
    RECORDING_CONTAINER,
    RECORDING_PROGRESS_MIN_KBPS,
    RECORDING_PROGRESS_WARN_AFTER_SECONDS,
    SECONDARY_RECORDER,
    SECONDARY_MANIFEST_RESOLVE_TIMEOUT_SECONDS,
    SECONDARY_RECORDER_WAIT_TIMEOUT_SECONDS,
    TARGETS,
    AUTO_RECOVERY_UPLOADS,
    FBNS_ONLY,
    YTDLP_COOKIES_FILE,
    YTDLP_COOKIES_FROM_BROWSER,
    YTDLP_DOWNLOADER_ARGS,
    YTDLP_FORMAT,
    YTDLP_STALL_CHECK_SECONDS,
    YTDLP_STALL_TIMEOUT_SECONDS,
    ensure_directories,
    validate_configuration,
)
from live_archive.instagram_accounts import load_instagram_accounts


def _ok(message: str) -> None:
    print(f"[OK] {message}")


def _warn(message: str) -> None:
    print(f"[WARN] {message}")


def _fail(message: str) -> None:
    print(f"[FAIL] {message}")


def _check_poll_interval(label: str, interval: int) -> bool:
    if interval < 120:
        _warn(f"{label}={interval}s e agressivo; use pelo menos 120s para reduzir chamadas autenticadas")
        return False
    if interval > 600:
        _warn(f"{label}={interval}s pode deixar uma janela de deteccao longa; 120-600s e a faixa operacional")
        return False
    _ok(f"{label}={interval}s (faixa equilibrada entre deteccao e protecao da conta)")
    return True


def _check_poll_jitter(label: str, minimum: int, maximum: int) -> bool:
    if minimum < 0 or maximum < minimum or maximum > 90:
        _warn(f"{label}={minimum}-{maximum}s invalido; use uma faixa crescente entre 0 e 90s")
        return False
    _ok(f"{label}={minimum}-{maximum}s (jitter moderado)")
    return True


def _check_legacy_live_from_start(value: str) -> bool:
    if value.strip().lower() in {"1", "true", "yes"}:
        _warn("YTDLP_LIVE_FROM_START foi removido: yt-dlp nao suporta essa opcao para Instagram")
        return False
    return True


def _check_audio_repair_policy(enabled: bool) -> bool:
    if enabled:
        _warn(
            "AUDIO_REPAIR_ENABLED=true reencoda o audio e pode alongar, cortar ou preencher amostras "
            "conforme timestamps; nao remove conteudo repetido. O perfil recomendado preserva o audio original."
        )
        return False
    _ok("AUDIO_REPAIR_ENABLED=false (audio original preservado por stream copy)")
    return True


def _run_check(cmd: list[str], timeout: int = 20) -> tuple[bool, str]:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:
        return False, str(exc)

    output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return result.returncode == 0, output


def _check_binary(name: str, args: list[str]) -> bool:
    path = shutil.which(name)
    if not path:
        _fail(f"binario ausente no PATH: {name}")
        return False

    ok, output = _run_check([name, *args])
    if ok:
        first_line = output.splitlines()[0] if output else path
        _ok(f"{name}: {first_line}")
        return True

    _fail(f"{name} encontrado, mas falhou ao executar: {output[-1200:]}")
    return False


def _check_accounts() -> bool:
    try:
        accounts = load_instagram_accounts()
    except Exception as exc:
        _fail(f"falha ao carregar contas Instagram: {exc}")
        return False

    if FBNS_ONLY:
        captures = [a for a in accounts if a.role == "capture" and getattr(a, "enabled", True)]
        if len(captures) != 1 or not captures[0].session_file.is_file() or not captures[0].session_file.stat().st_size:
            _fail("FBNS_ONLY exige uma conta capture com sessao local.")
            return False
        notification_accounts = [
            account for account in accounts if account.role == "notification_only" and getattr(account, "enabled", True)
        ]
        if len(notification_accounts) != 1:
            _fail(
                "FBNS_ONLY exige exatamente uma conta ativa com role=notification_only; "
                f"encontradas {len(notification_accounts)}"
            )
            return False
        account = notification_accounts[0]
        if not account.session_file.is_file() or account.session_file.stat().st_size == 0:
            _fail(f"conta FBNS '{account.label}' sem arquivo de sessao persistente")
            return False
        _ok(f"sessoes locais de captura e notificacoes presentes, nao verificadas: {account.label}")
        return True

    capture_accounts = [account for account in accounts if account.is_capture_account()]
    usable = [account for account in capture_accounts if account.is_usable()]
    if not usable:
        if capture_accounts:
            _fail("contas de captura existem, mas nenhuma tem sessao utilizavel")
        else:
            _fail("nenhuma conta com role=capture; contas notification_only nao fazem polling")
        return False

    _ok(
        f"{len(usable)}/{len(capture_accounts)} conta(s) de captura utilizaveis: "
        + ", ".join(account.label for account in usable)
    )
    for account in accounts:
        if account.session_file:
            print(f"     - {account.label}: session_file={account.session_file}")
    return True


def _check_redis() -> bool:
    if os.getenv("PROCESS_INLINE_DOWNLOADS", "false").strip().lower() in {"1", "true", "yes"}:
        _ok("PROCESS_INLINE_DOWNLOADS=true; Redis/Celery separado nao e obrigatorio.")
        return True

    broker_url = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    parsed = urlparse(broker_url)
    if parsed.scheme != "redis":
        _warn(f"CELERY_BROKER_URL nao e Redis: {broker_url}")
        return True

    try:
        import redis

        client = redis.Redis(
            host=parsed.hostname or "localhost",
            port=parsed.port or 6379,
            db=int((parsed.path or "/0").lstrip("/") or 0),
            socket_connect_timeout=3,
            socket_timeout=3,
        )
        client.ping()
    except Exception as exc:
        _fail(f"Redis/Celery broker indisponivel ({broker_url}): {exc}")
        return False

    _ok(f"Redis/Celery broker respondeu: {broker_url}")
    return True


def _check_celery_workers() -> bool:
    if os.getenv("PROCESS_INLINE_DOWNLOADS", "false").strip().lower() in {"1", "true", "yes"}:
        _ok("PROCESS_INLINE_DOWNLOADS=true; worker Celery separado nao e obrigatorio.")
        return True

    replies = []
    last_error = ""
    for attempt in range(1, 4):
        try:
            from live_archive.tasks import app

            replies = app.control.ping(timeout=3.0)
            if replies:
                break
            last_error = "nenhum worker respondeu"
        except Exception as exc:
            last_error = str(exc)

        if attempt < 3:
            _warn(f"worker Celery ainda nao respondeu (tentativa {attempt}/3). Aguardando 3s...")
            time.sleep(3)

    if not replies:
        _fail(f"nenhum worker Celery respondeu ao ping: {last_error}")
        return False

    worker_names = ", ".join(sorted(next(iter(item.keys())) for item in replies if item))
    _ok(f"worker(s) Celery respondendo: {worker_names}")
    return True


def _check_rclone_network() -> bool:
    if not RCLONE_CONFIG_FILE.exists():
        _fail(f"rclone.conf nao existe: {RCLONE_CONFIG_FILE}")
        return False

    ok, output = _run_check(
        ["rclone", "--config", str(RCLONE_CONFIG_FILE), "lsd", f"{RCLONE_REMOTE}:"],
        timeout=45,
    )
    if ok:
        _ok(f"rclone acessou {RCLONE_REMOTE}: com sucesso")
        return True

    _fail(f"rclone nao conseguiu acessar {RCLONE_REMOTE}: {output[-1200:]}")
    return False


def _check_external_signals_network() -> bool:
    if not EXTERNAL_LIVE_SIGNALS_ENABLED:
        _warn("sinais externos desativados; pulei teste de providers externos")
        return True

    if not EXTERNAL_LIVE_SIGNALS_FILE.exists():
        _fail(f"EXTERNAL_LIVE_SIGNALS_ENABLED=true, mas arquivo nao existe: {EXTERNAL_LIVE_SIGNALS_FILE}")
        return False

    try:
        from live_archive.external_signals import check_external_signal_providers

        if not TARGETS:
            _fail("Configure TARGETS antes de testar os provedores externos.")
            return False
        checks = check_external_signal_providers(TARGETS[0])
    except Exception as exc:
        _fail(f"falha ao carregar/testar providers externos: {exc}")
        return False

    if not checks:
        _fail(f"nenhum provider externo encontrado em {EXTERNAL_LIVE_SIGNALS_FILE}")
        return False

    all_ok = True
    for check in checks:
        if check.ok and check.status == "live":
            _ok(
                f"provider externo {check.provider}: LIVE ON "
                f"(evidencia {check.evidence_path}={check.evidence_value}, identifier={check.identifier or 'sem identifier'})"
            )
        elif check.ok and check.status == "reachable_no_live":
            _ok(f"provider externo {check.provider}: respondeu JSON valido, sem live agora")
        elif check.ok and check.status == "disabled":
            _warn(f"provider externo {check.provider}: disabled=true/false desligado no JSON")
        else:
            all_ok = False
            _fail(f"provider externo {check.provider}: {check.status}: {check.error}")

    return all_ok


def _check_pending_recordings() -> bool:
    try:
        from live_archive.recovery import scan_recordings

        pending, invalid = scan_recordings()
    except Exception as exc:
        _warn(f"nao foi possivel listar gravacoes pendentes: {exc}")
        return True

    if invalid:
        _warn(f"{len(invalid)} arquivo(s) local(is) invalido(s)/corrompido(s):")
        for path in invalid[:10]:
            size_mb = path.stat().st_size / (1024 * 1024)
            print(f"     - {path.name}: {size_mb:.2f} MB")
        if len(invalid) > 10:
            print(f"     - ... mais {len(invalid) - 10}")

    if not pending:
        _ok("nenhuma gravacao local pendente de upload")
        return True

    _warn(f"{len(pending)} gravacao(oes) local(is) pendente(s) de upload:")
    for path in pending[:10]:
        size_mb = path.stat().st_size / (1024 * 1024)
        print(f"     - {path.name}: {size_mb:.2f} MB")
    if len(pending) > 10:
        print(f"     - ... mais {len(pending) - 10}")
    return True


def _check_ipc_socket() -> bool:
    from live_archive.config import FBNS_ONLY

    socket_path = "/tmp/ipc/ig_live_trigger.sock"
    heartbeat_path = "/tmp/ipc/fbns_heartbeat.json"
    fbns_required = FBNS_ONLY or os.getenv("FBNS_REQUIRED", "false").strip().lower() in {"1", "true", "yes"}
    if os.name == "nt":
        _warn("checagem de socket IPC pulada no Windows")
        return True

    if os.path.exists(heartbeat_path):
        try:
            payload = json.loads(open(heartbeat_path, "r", encoding="utf-8").read())
            status = str(payload.get("status", ""))
            timestamp = float(payload.get("timestamp", 0)) / 1000
            age = time.time() - timestamp
            if status in {"authenticated", "connected", "triggering_download"} and age <= 600:
                _ok(f"heartbeat FBNS recente: status={status}, idade={age:.0f}s")
            else:
                message = f"heartbeat FBNS indica problema: status={status}, idade={age:.0f}s"
                if fbns_required:
                    _fail(message)
                    return False
                _warn(message + " (polling continua como caminho principal)")
                return True
        except Exception as exc:
            message = f"nao foi possivel ler heartbeat FBNS: {exc}"
            if fbns_required:
                _fail(message)
                return False
            _warn(message)
            return True
    else:
        message = f"heartbeat FBNS ausente: {heartbeat_path}"
        if fbns_required:
            _fail(message)
            return False
        _warn(message)

    if not os.path.exists(socket_path):
        message = f"socket IPC/FBNS nao encontrado: {socket_path}"
        if fbns_required:
            _fail(message)
            return False
        _warn(message + " (polling continua como caminho principal)")
        return True

    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(3)
        client.connect(socket_path)
        client.close()
    except Exception as exc:
        message = f"socket IPC/FBNS existe, mas nao aceitou conexao: {exc}"
        if fbns_required:
            _fail(message)
            return False
        _warn(message + " (polling continua como caminho principal)")
        return True

    _ok(f"socket IPC/FBNS ativo: {socket_path}")
    return True


def _check_capture_profile() -> bool:
    """Mostra se a instalacao esta no perfil recomendado para lives raras/importantes."""
    healthy = True

    if RECORDING_CONTAINER == "mkv":
        _ok("RECORDING_CONTAINER=mkv (mais resistente a queda/interrupcao)")
    else:
        _warn(f"RECORDING_CONTAINER={RECORDING_CONTAINER}; recomendado mkv para lives instaveis")
        healthy = False

    if DUAL_RECORDING_ENABLED:
        _warn("DUAL_RECORDING_ENABLED=true; modo experimental pode duplicar leituras do MPD e degradar audio")
        healthy = False
    else:
        _ok("DUAL_RECORDING_ENABLED=false (captura unica por manifest; perfil recomendado)")

    if DUAL_RECORDING_ENABLED:
        if SECONDARY_RECORDER == "ffmpeg":
            _ok("SECONDARY_RECORDER=ffmpeg")
        else:
            _warn(f"SECONDARY_RECORDER={SECONDARY_RECORDER}; este projeto espera ffmpeg como secundario")
            healthy = False

    if OFFLINE_CONFIRMATION_ACCOUNTS == 1:
        _ok("OFFLINE_CONFIRMATION_ACCOUNTS=1 (uma conta por rodada; timeout nunca confirma offline)")
    else:
        _warn("OFFLINE_CONFIRMATION_ACCOUNTS deve ser 1 no polling protegido")
        healthy = False

    healthy = _check_poll_interval("POLL_INTERVAL", POLL_INTERVAL) and healthy
    healthy = _check_poll_interval("FALLBACK_POLL_INTERVAL", FALLBACK_POLL_INTERVAL) and healthy
    healthy = _check_poll_jitter("POLL_JITTER", POLL_JITTER_MIN, POLL_JITTER_MAX) and healthy
    healthy = _check_poll_jitter(
        "FALLBACK_POLL_JITTER", FALLBACK_POLL_JITTER_MIN, FALLBACK_POLL_JITTER_MAX
    ) and healthy
    healthy = _check_legacy_live_from_start(os.getenv("YTDLP_LIVE_FROM_START", "")) and healthy
    healthy = _check_audio_repair_policy(AUDIO_REPAIR_ENABLED) and healthy

    if YTDLP_STALL_TIMEOUT_SECONDS > 0:
        _ok(f"YTDLP_STALL_TIMEOUT_SECONDS={YTDLP_STALL_TIMEOUT_SECONDS}s (watchdog ativo)")
    else:
        _warn("YTDLP_STALL_TIMEOUT_SECONDS=0; watchdog de gravacao travada desativado")
        healthy = False

    if RECORDING_PROGRESS_WARN_AFTER_SECONDS > 0 and RECORDING_PROGRESS_MIN_KBPS > 0:
        _ok(
            "telemetria de progresso ativa "
            f"(warn_after={RECORDING_PROGRESS_WARN_AFTER_SECONDS}s, min={RECORDING_PROGRESS_MIN_KBPS:.0f}kbps)"
        )
    else:
        _warn("telemetria de progresso/bitrate baixo desativada")

    if "bestvideo" in YTDLP_FORMAT or YTDLP_FORMAT == "":
        _ok(f"YTDLP_FORMAT={YTDLP_FORMAT or '(padrao yt-dlp)'}")
    else:
        _warn(f"YTDLP_FORMAT={YTDLP_FORMAT}; verifique se nao limita qualidade")
        healthy = False

    if EXTERNAL_LIVE_SIGNALS_ENABLED:
        if EXTERNAL_LIVE_SIGNALS_FILE.exists():
            _ok(f"EXTERNAL_LIVE_SIGNALS_ENABLED=true ({EXTERNAL_LIVE_SIGNALS_FILE})")
        else:
            _warn(f"EXTERNAL_LIVE_SIGNALS_ENABLED=true, mas arquivo nao existe: {EXTERNAL_LIVE_SIGNALS_FILE}")
            healthy = False
    else:
        _warn("EXTERNAL_LIVE_SIGNALS_ENABLED=false; sem segunda opiniao via API externa")

    if MANIFEST_RACE_ENABLED:
        _warn("MANIFEST_RACE_ENABLED=true e ignorado; chamadas paralelas entre contas foram desativadas por seguranca")
    else:
        _ok("Resolucao de MPD sequencial; nunca consulta varias contas em paralelo")

    return healthy


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnostico do Live Archive")
    parser.add_argument(
        "--network",
        action="store_true",
        help="Tambem testa servicos externos, como Google Drive via rclone.",
    )
    args = parser.parse_args()

    ensure_directories()
    failed = False

    print("== Caminhos ==")
    print(f"TARGETS={TARGETS}")
    print(f"DOWNLOAD_DIR={DOWNLOAD_DIR}")
    print(f"LOG_FILE={LOG_FILE}")
    print(f"YTDLP_COOKIES_FILE={YTDLP_COOKIES_FILE}")
    print(f"RCLONE_CONFIG_FILE={RCLONE_CONFIG_FILE}")
    print(f"RECORDING_CONTAINER={RECORDING_CONTAINER}")
    print(f"OFFLINE_CONFIRMATION_ACCOUNTS={OFFLINE_CONFIRMATION_ACCOUNTS}")
    print(f"YTDLP_FORMAT={YTDLP_FORMAT}")
    print(f"YTDLP_DOWNLOADER_ARGS={YTDLP_DOWNLOADER_ARGS}")
    print(f"YTDLP_STALL_TIMEOUT_SECONDS={YTDLP_STALL_TIMEOUT_SECONDS}")
    print(f"YTDLP_STALL_CHECK_SECONDS={YTDLP_STALL_CHECK_SECONDS}")
    print(f"RECORDING_PROGRESS_WARN_AFTER_SECONDS={RECORDING_PROGRESS_WARN_AFTER_SECONDS}")
    print(f"RECORDING_PROGRESS_MIN_KBPS={RECORDING_PROGRESS_MIN_KBPS}")
    print(f"DUAL_RECORDING_ENABLED={DUAL_RECORDING_ENABLED}")
    print(f"SECONDARY_RECORDER={SECONDARY_RECORDER}")
    print(f"SECONDARY_RECORDER_WAIT_TIMEOUT_SECONDS={SECONDARY_RECORDER_WAIT_TIMEOUT_SECONDS}")
    print(f"SECONDARY_MANIFEST_RESOLVE_TIMEOUT_SECONDS={SECONDARY_MANIFEST_RESOLVE_TIMEOUT_SECONDS}")
    print(f"MANIFEST_RACE_ENABLED={MANIFEST_RACE_ENABLED}")
    print("MANIFEST_MULTI_ACCOUNT_RACE=disabled")
    print(f"QUALITY_WARN_MIN_BITRATE_KBPS={QUALITY_WARN_MIN_BITRATE_KBPS}")
    print(f"QUALITY_WARN_MAX_VIDEO_GAP_SECONDS={QUALITY_WARN_MAX_VIDEO_GAP_SECONDS}")
    print(f"QUALITY_WARN_MAX_VIDEO_GAP_COUNT={QUALITY_WARN_MAX_VIDEO_GAP_COUNT}")
    print(f"QUALITY_WARN_MANIFEST_BITRATE_RATIO={QUALITY_WARN_MANIFEST_BITRATE_RATIO}")
    print(f"EXTERNAL_LIVE_SIGNALS_ENABLED={EXTERNAL_LIVE_SIGNALS_ENABLED}")
    print(f"EXTERNAL_LIVE_SIGNALS_FILE={EXTERNAL_LIVE_SIGNALS_FILE}")
    print(f"EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS={EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS}")
    print(f"AUTO_RECOVERY_UPLOADS={AUTO_RECOVERY_UPLOADS}")

    print("\n== Perfil de Captura ==")
    failed = not _check_capture_profile() or failed

    print("\n== Configuracao ==")
    issues = validate_configuration()
    if issues:
        failed = True
        for issue in issues:
            _fail(issue)
    else:
        _ok("main.py --check equivalente: configuracao basica valida")

    print("\n== Contas ==")
    failed = not _check_accounts() or failed

    print("\n== Cookies ==")
    if YTDLP_COOKIES_FROM_BROWSER:
        _ok(f"yt-dlp usara cookies do navegador: {YTDLP_COOKIES_FROM_BROWSER}")
    elif YTDLP_COOKIES_FILE.exists() and YTDLP_COOKIES_FILE.stat().st_size > 0:
        _ok(f"cookies.txt existe e nao esta vazio: {YTDLP_COOKIES_FILE}")
    else:
        _warn(
            f"cookies.txt ausente: {YTDLP_COOKIES_FILE}; captura por manifesto direto nao precisa dele, "
            "mas o fallback pelo perfil pode precisar."
        )

    print("\n== Binarios ==")
    failed = not _check_binary("ffmpeg", ["-version"]) or failed
    failed = not _check_binary("ffprobe", ["-version"]) or failed
    failed = not _check_binary("rclone", ["version"]) or failed
    if shutil.which("yt-dlp"):
        failed = not _check_binary("yt-dlp", ["--version"]) or failed
    else:
        ok, output = _run_check([sys.executable, "-m", "yt_dlp", "--version"])
        if ok:
            _ok(f"yt-dlp via modulo Python: {output.splitlines()[0] if output else 'ok'}")
        else:
            failed = True
            _fail("yt-dlp ausente no PATH e modulo Python falhou")

    print("\n== Redis/Celery ==")
    redis_ok = _check_redis()
    failed = not redis_ok or failed
    if redis_ok:
        failed = not _check_celery_workers() or failed
    else:
        _warn("ping do worker Celery pulado porque o broker Redis nao respondeu")

    print("\n== IPC/FBNS ==")
    failed = not _check_ipc_socket() or failed

    print("\n== Gravacoes Pendentes ==")
    _check_pending_recordings()

    if args.network:
        print("\n== Rede ==")
        failed = not _check_rclone_network() or failed
        print("\n== Sinais Externos ==")
        failed = not _check_external_signals_network() or failed
    else:
        print("\n== Rede ==")
        _warn("testes externos pulados. Rode `python -m live_archive.doctor --network` para testar rclone/Drive e providers externos.")

    if failed:
        print("\nDiagnostico final: FALHOU. Corrija os itens [FAIL] antes de confiar em uma live real.")
        return 1

    print("\nDiagnostico final: OK.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
