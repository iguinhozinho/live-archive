from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv() -> bool:
        env_file = BASE_DIR / ".env"
        if not env_file.exists():
            return False

        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())
        return False

load_dotenv()

def resolve_runtime_path(value: str) -> Path:
    """Resolve caminhos de runtime preservando /data no Linux e usando ./data no Windows."""
    expanded = os.path.expandvars(os.path.expanduser(value.strip()))
    normalized = expanded.replace("\\", "/")
    if os.name == "nt" and (normalized == "/data" or normalized.startswith("/data/")):
        relative = normalized.removeprefix("/data").lstrip("/")
        return (BASE_DIR / "data" / relative).resolve()
    return Path(expanded).resolve()


TARGETS_RAW = os.getenv("TARGETS", os.getenv("TARGET_USERNAME", "")).strip()
TARGETS = [t.strip() for t in TARGETS_RAW.split(",") if t.strip()]
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

DOWNLOAD_DIR = resolve_runtime_path(os.getenv("DOWNLOAD_DIR", "/data/downloads"))
LOG_FILE = resolve_runtime_path(os.getenv("LOG_FILE", "/data/logs/ripper.log"))
LOG_DIR = LOG_FILE.parent
SESSION_FILE = resolve_runtime_path(os.getenv("SESSION_FILE", "/data/session.json"))
INSTAGRAM_ACCOUNTS_FILE = Path(
    os.getenv("INSTAGRAM_ACCOUNTS_FILE", str(BASE_DIR / "instagram_accounts.json"))
).resolve()
YTDLP_COOKIES_FILE = resolve_runtime_path(
    os.getenv("YTDLP_COOKIES_FILE", "/data/cookies/instagram.txt")
)
YTDLP_COOKIES_FROM_BROWSER = os.getenv("YTDLP_COOKIES_FROM_BROWSER", "").strip()
RECORDING_CONTAINER = os.getenv("RECORDING_CONTAINER", "mkv").strip().lower() or "mkv"
YTDLP_FORMAT = os.getenv("YTDLP_FORMAT", "bestvideo*+bestaudio/best").strip()
AUDIO_REPAIR_ENABLED = os.getenv("AUDIO_REPAIR_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
AUDIO_REPAIR_BITRATE_KBPS = max(64, int(os.getenv("AUDIO_REPAIR_BITRATE_KBPS", "128")))
YTDLP_DOWNLOADER_ARGS = os.getenv(
    "YTDLP_DOWNLOADER_ARGS",
    (
        "ffmpeg_i:-reconnect 1 -reconnect_streamed 1 "
        "-reconnect_on_network_error 1 -reconnect_on_http_error 429,500,502,503,504 "
        "-reconnect_delay_max 10"
    ),
).strip()
YTDLP_STALL_TIMEOUT_SECONDS = int(os.getenv("YTDLP_STALL_TIMEOUT_SECONDS", "90"))
YTDLP_STALL_CHECK_SECONDS = int(os.getenv("YTDLP_STALL_CHECK_SECONDS", "15"))
RECORDING_PROGRESS_WARN_AFTER_SECONDS = int(os.getenv("RECORDING_PROGRESS_WARN_AFTER_SECONDS", "120"))
RECORDING_PROGRESS_MIN_KBPS = float(os.getenv("RECORDING_PROGRESS_MIN_KBPS", "120"))
DASH_SEGMENT_CAPTURE_ENABLED = os.getenv("DASH_SEGMENT_CAPTURE_ENABLED", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
DASH_SEGMENT_PREROLL_SECONDS = max(0, int(os.getenv("DASH_SEGMENT_PREROLL_SECONDS", "30")))
DASH_SEGMENT_POLL_INTERVAL_SECONDS = max(1, float(os.getenv("DASH_SEGMENT_POLL_INTERVAL_SECONDS", "2")))
DASH_SEGMENT_END_IDLE_SECONDS = max(30, int(os.getenv("DASH_SEGMENT_END_IDLE_SECONDS", "180")))
DUAL_RECORDING_ENABLED = os.getenv("DUAL_RECORDING_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}
SECONDARY_RECORDER = os.getenv("SECONDARY_RECORDER", "ffmpeg").strip().lower() or "ffmpeg"
SECONDARY_RECORDER_WAIT_TIMEOUT_SECONDS = int(os.getenv("SECONDARY_RECORDER_WAIT_TIMEOUT_SECONDS", "21600"))
SECONDARY_MANIFEST_RESOLVE_TIMEOUT_SECONDS = int(os.getenv("SECONDARY_MANIFEST_RESOLVE_TIMEOUT_SECONDS", "90"))
MANIFEST_RACE_ENABLED = os.getenv("MANIFEST_RACE_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}
MANIFEST_RACE_TIMEOUT_SECONDS = int(os.getenv("MANIFEST_RACE_TIMEOUT_SECONDS", "20"))
MANIFEST_RACE_MAX_WORKERS = int(os.getenv("MANIFEST_RACE_MAX_WORKERS", "3"))
MANIFEST_RACE_SETTLE_SECONDS = float(os.getenv("MANIFEST_RACE_SETTLE_SECONDS", "3"))
MANIFEST_RACE_SCORE_TIMEOUT_SECONDS = int(os.getenv("MANIFEST_RACE_SCORE_TIMEOUT_SECONDS", "6"))
QUALITY_WARN_MIN_BITRATE_KBPS = float(os.getenv("QUALITY_WARN_MIN_BITRATE_KBPS", "300"))
QUALITY_WARN_MAX_VIDEO_GAP_SECONDS = float(os.getenv("QUALITY_WARN_MAX_VIDEO_GAP_SECONDS", "2.0"))
QUALITY_WARN_MAX_VIDEO_GAP_COUNT = int(os.getenv("QUALITY_WARN_MAX_VIDEO_GAP_COUNT", "10"))
QUALITY_WARN_MAX_AUDIO_GAP_SECONDS = float(os.getenv("QUALITY_WARN_MAX_AUDIO_GAP_SECONDS", "1.0"))
QUALITY_WARN_MANIFEST_BITRATE_RATIO = float(os.getenv("QUALITY_WARN_MANIFEST_BITRATE_RATIO", "0.35"))
EXTERNAL_LIVE_SIGNALS_ENABLED = os.getenv("EXTERNAL_LIVE_SIGNALS_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}
EXTERNAL_LIVE_SIGNALS_FILE = resolve_runtime_path(
    os.getenv("EXTERNAL_LIVE_SIGNALS_FILE", "/data/external_live_signals.json")
)
EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS = int(os.getenv("EXTERNAL_LIVE_SIGNALS_TIMEOUT_SECONDS", "8"))
BROADCAST_AUDIT_FILE = resolve_runtime_path(
    os.getenv("BROADCAST_AUDIT_FILE", str(LOG_DIR / "broadcast_ids.log"))
)
LATEST_BROADCAST_FILE = resolve_runtime_path(
    os.getenv("LATEST_BROADCAST_FILE", str(LOG_DIR / "latest_broadcast_id.txt"))
)

RCLONE_REMOTE = os.getenv("RCLONE_REMOTE", "gdrive").strip()
RCLONE_FOLDER = os.getenv("RCLONE_FOLDER", "Live-Archive").strip()
RCLONE_CONFIG_FILE = resolve_runtime_path(os.getenv("RCLONE_CONFIG_FILE", "/data/rclone.conf"))
AUTO_RECOVERY_UPLOADS = os.getenv("AUTO_RECOVERY_UPLOADS", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}
UPLOAD_RETRY_ATTEMPTS = int(os.getenv("UPLOAD_RETRY_ATTEMPTS", "3"))
UPLOAD_RETRY_SLEEP_SECONDS = int(os.getenv("UPLOAD_RETRY_SLEEP_SECONDS", "60"))
LOCAL_RECORDING_RETENTION_DAYS = int(os.getenv("LOCAL_RECORDING_RETENTION_DAYS", "30"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "300"))
FALLBACK_POLL_INTERVAL = int(os.getenv("FALLBACK_POLL_INTERVAL", "300"))
FALLBACK_POLL_JITTER_MIN = int(os.getenv("FALLBACK_POLL_JITTER_MIN", "20"))
FALLBACK_POLL_JITTER_MAX = int(os.getenv("FALLBACK_POLL_JITTER_MAX", "45"))
FBNS_DOWN_ALERT_INTERVAL_SECONDS = int(os.getenv("FBNS_DOWN_ALERT_INTERVAL_SECONDS", "3600"))
LOCK_MAX_AGE_SECONDS = int(os.getenv("LOCK_MAX_AGE_SECONDS", "900"))
FBNS_ONLY = os.getenv("FBNS_ONLY", "false").strip().lower() in {"1", "true", "yes"}
POLL_WHEN_FBNS_ACTIVE = os.getenv("POLL_WHEN_FBNS_ACTIVE", "true").strip().lower() not in {
    "0",
    "false",
    "no",
}
RECORDING_LOCK_MAX_AGE_SECONDS = int(os.getenv("RECORDING_LOCK_MAX_AGE_SECONDS", "21600"))
ACCOUNT_CHECK_TIMEOUT_SECONDS = int(os.getenv("ACCOUNT_CHECK_TIMEOUT_SECONDS", "45"))
ACCOUNT_TIMEOUT_COOLDOWN_MINUTES = int(os.getenv("ACCOUNT_TIMEOUT_COOLDOWN_MINUTES", "15"))
OFFLINE_CONFIRMATION_ACCOUNTS = int(os.getenv("OFFLINE_CONFIRMATION_ACCOUNTS", "1"))
POLL_JITTER_MIN = int(os.getenv("POLL_JITTER_MIN", "20"))
POLL_JITTER_MAX = int(os.getenv("POLL_JITTER_MAX", "45"))
RATE_LIMIT_COOLDOWN_MINUTES = int(os.getenv("RATE_LIMIT_COOLDOWN_MINUTES", "120"))
AUTH_REJECTION_EGRESS_COOLDOWN_MINUTES = int(
    os.getenv("AUTH_REJECTION_EGRESS_COOLDOWN_MINUTES", "360")
)
AUTH_CHALLENGE_EGRESS_COOLDOWN_HOURS = int(
    os.getenv("AUTH_CHALLENGE_EGRESS_COOLDOWN_HOURS", "24")
)

IMAP_SERVER = os.getenv("IMAP_SERVER", "").strip()
IMAP_USER = os.getenv("IMAP_USER", "").strip()
IMAP_PASS = os.getenv("IMAP_PASS", "").strip()


def ensure_directories() -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    BROADCAST_AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    LATEST_BROADCAST_FILE.parent.mkdir(parents=True, exist_ok=True)
    YTDLP_COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)


def has_ytdlp_cookie_file() -> bool:
    return YTDLP_COOKIES_FILE.exists() and YTDLP_COOKIES_FILE.stat().st_size > 0


def is_placeholder_value(value: str | None) -> bool:
    text = (value or "").strip()
    lowered = text.lower()
    return (
        not text
        or "cole_aqui" in lowered
        or lowered.startswith("seu_")
        or lowered.startswith("sua_")
        or lowered in {"password", "username", "sessionid"}
    )


def validate_configuration() -> list[str]:
    issues = validate_runtime_configuration()

    if not RCLONE_CONFIG_FILE.exists():
        issues.append(f"Arquivo de configuracao do rclone nao encontrado: {RCLONE_CONFIG_FILE}")

    if shutil.which("rclone") is None:
        issues.append("Binario ausente no PATH: rclone")

    return issues


def validate_runtime_configuration() -> list[str]:
    """
    Valida apenas o que e fatal para detectar e gravar uma live.
    Upload/Drive ficam fora para nao impedir gravacao local quando o rclone quebrar.
    """
    issues: list[str] = []

    if not TARGETS:
        issues.append("TARGETS nao pode ficar vazio.")

    try:
        from live_archive.instagram_accounts import load_instagram_accounts

        accounts = load_instagram_accounts()
        if FBNS_ONLY:
            captures = [a for a in accounts if a.role == "capture" and getattr(a, "enabled", True)]
            if len(captures) != 1 or not captures[0].session_file.is_file() or not captures[0].session_file.stat().st_size:
                issues.append("FBNS_ONLY exige uma conta capture com sessao local.")
            notification_accounts = [
                account for account in accounts if account.role == "notification_only" and getattr(account, "enabled", True)
            ]
            if len(notification_accounts) != 1:
                issues.append(
                    "FBNS_ONLY exige exatamente uma conta ativa com role=notification_only."
                )
            elif not (
                notification_accounts[0].session_file.is_file()
                and notification_accounts[0].session_file.stat().st_size > 0
            ):
                issues.append(
                    "A conta notification_only precisa de um arquivo de sessao existente e nao vazio."
                )
        else:
            capture_accounts = [
                account for account in accounts if account.is_capture_account()
            ]
            usable_accounts = [
                account for account in capture_accounts if account.is_usable()
            ]

            if not usable_accounts:
                if capture_accounts:
                    issues.append(
                        "Contas de captura existem, mas nenhuma tem sessao ou credenciais utilizaveis."
                    )
                else:
                    issues.append(
                        "Nenhuma conta de captura ativa. Configure uma conta com role=capture em instagram_accounts.json."
                    )
    except Exception as exc:
        issues.append(f"Contas Instagram invalidas: {exc}")

    if shutil.which("yt-dlp") is None:
        try:
            subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--version"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            issues.append("Binario ausente no PATH: yt-dlp")

    for binary in ("ffmpeg", "ffprobe"):
        if shutil.which(binary) is None:
            issues.append(f"Binario ausente no PATH: {binary}")

    return issues
