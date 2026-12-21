#!/usr/bin/env python3
"""Servidor HTTP do Live Archive.

O React/Vite cuida da interface; este modulo permanece dono dos dados do
sistema, dos downloads e do streaming local das gravacoes.
"""

from __future__ import annotations

import http.server
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from datetime import datetime, timezone
from pathlib import Path

from live_archive.config import DOWNLOAD_DIR as _DOWNLOADS_DIR
from live_archive.config import LOG_FILE as _LOG_FILE
from live_archive.config import LOG_DIR as _LOG_DIR
from live_archive.config import TARGETS as _TARGETS
from live_archive import direct_settings

PORT = 8080
BIND_HOST = os.getenv("DASHBOARD_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
LOG_FILE = _LOG_FILE
LOG_DIR = _LOG_DIR
DOWNLOADS_DIR = _DOWNLOADS_DIR
APP_ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(
    os.getenv("DASHBOARD_STATIC_DIR", str(APP_ROOT / "frontend" / "dist"))
).resolve()
MEDIA_SUFFIXES = {".mkv", ".mp4", ".webm"}
CHUNK_SIZE = 64 * 1024
AUTH_COOKIE = "live_archive_dashboard_session"
AUTH_TTL_SECONDS = 12 * 60 * 60
DASHBOARD_ADMIN_PASSWORD = (
    os.getenv("DASHBOARD_ADMIN_PASSWORD", "").strip()
    or os.getenv("TTYD_PASSWORD", "").strip()
)
_auth_lock = threading.RLock()
_auth_sessions: dict[str, float] = {}
_failed_logins: dict[str, tuple[int, float]] = {}


def get_service_status() -> tuple[str, str]:
    """Retorna o status do broker usado pelos servicos do gravador."""
    try:
        with socket.create_connection(("redis", 6379), timeout=2):
            return "ativo", "green"
    except Exception:
        return "falha (redis inacessivel)", "red"


def get_fbns_status() -> tuple[str, str, str]:
    """Mostra o heartbeat real, nao apenas a existencia do socket IPC."""
    from live_archive.fbns_status import read_fbns_health

    health = read_fbns_health()
    return (
        str(health.get("state") or "degradado"),
        str(health.get("color") or "orange"),
        str(health.get("reason") or "sem detalhe"),
    )


def get_runtime_state() -> dict[str, object]:
    from live_archive.operational_state import read_runtime_state

    return read_runtime_state()


def _new_auth_session() -> str:
    token = secrets.token_urlsafe(32)
    with _auth_lock:
        _auth_sessions[token] = time.time() + AUTH_TTL_SECONDS
    return token


def _is_auth_session_valid(token: str) -> bool:
    if not token:
        return False
    now = time.time()
    with _auth_lock:
        expires_at = _auth_sessions.get(token)
        if expires_at is None:
            return False
        if expires_at <= now:
            _auth_sessions.pop(token, None)
            return False
        return True


def _remove_auth_session(token: str) -> None:
    with _auth_lock:
        _auth_sessions.pop(token, None)


def _request_cookie(handler: http.server.BaseHTTPRequestHandler, name: str) -> str:
    cookies = SimpleCookie()
    try:
        cookies.load(handler.headers.get("Cookie", ""))
    except Exception:
        return ""
    morsel = cookies.get(name)
    return morsel.value if morsel else ""


def _is_authenticated(handler: http.server.BaseHTTPRequestHandler) -> bool:
    return _is_auth_session_valid(_request_cookie(handler, AUTH_COOKIE))


def _account_admin_module():
    from live_archive.dashboard_accounts import AccountAdminError, delete_account, list_accounts, save_account

    return AccountAdminError, delete_account, list_accounts, save_account


_LOG_NOISE_MARKERS = (
    "ffmpeg finalizador stderr:",
    "comando ffmpeg finalizador:",
    "frame=",
    "last message repeated",
    "[aac @",
    "[out#",
    " qavg:",
    "video:",
)
_SERVICE_LOG_NAMES = ("poller.log", "worker.log", "dashboard.log", "ipc.log")
_LOG_TAIL_MAX_BYTES = 256 * 1024


def _is_operator_log_line(line: str) -> bool:
    """Remove progresso de codec; o painel mostra eventos, nao stdout do ffmpeg."""
    normalized = line.strip().lower()
    return bool(normalized) and not any(marker in normalized for marker in _LOG_NOISE_MARKERS)


def _read_log_tail(path: Path, max_lines: int = 1200) -> list[str]:
    try:
        with path.open("rb") as log_file:
            log_file.seek(0, os.SEEK_END)
            end = log_file.tell()
            start = max(0, end - _LOG_TAIL_MAX_BYTES)
            log_file.seek(start)
            data = log_file.read(_LOG_TAIL_MAX_BYTES)
        if start:
            _, separator, tail = data.partition(b"\n")
            if separator:
                data = tail
        return data.decode("utf-8", errors="ignore").splitlines()[-max_lines:]
    except OSError:
        return []


def _log_timestamp(line: str) -> str:
    match = re.match(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]", line)
    return match.group(1) if match else ""


def get_log_lines(num_lines: int = 80) -> list[str]:
    """Merge bounded tails from service logs for the dashboard activity feed."""
    paths = [LOG_FILE, LOG_DIR / "ripper.log"]
    paths.extend(LOG_DIR / name for name in _SERVICE_LOG_NAMES)
    unique_paths = list(dict.fromkeys(path.resolve() for path in paths))
    existing_paths = [path for path in unique_paths if path.is_file()]
    if not existing_paths:
        return ["[LOG NAO ENCONTRADO]"]

    lines = [
        line
        for path in existing_paths
        for line in _read_log_tail(path)
        if _is_operator_log_line(line)
    ]
    lines.sort(key=_log_timestamp)
    return lines[-num_lines:] if lines else ["[LOG VAZIO]"]


def get_downloads() -> list[dict[str, str | int]]:
    """Lista somente midias finais que podem ser reproduzidas ou baixadas."""
    if not DOWNLOADS_DIR.exists():
        return []

    files: list[dict[str, str | int]] = []
    try:
        candidates = sorted(
            DOWNLOADS_DIR.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True
        )
        for filepath in candidates:
            if not filepath.is_file() or filepath.suffix.lower() not in MEDIA_SUFFIXES:
                continue

            stat = filepath.stat()
            if stat.st_size <= 0 or ".raw." in filepath.name or ".tmp" in filepath.name:
                continue

            files.append(
                {
                    "name": filepath.name,
                    "size_mb": f"{stat.st_size / (1024 * 1024):.2f}",
                    "size_bytes": stat.st_size,
                    "mtime": datetime.fromtimestamp(stat.st_mtime).strftime(
                        "%d/%m/%Y %H:%M:%S"
                    ),
                }
            )
    except Exception as exc:
        return [{"name": f"[ERRO: {exc}]", "size_mb": "N/A", "size_bytes": 0, "mtime": "N/A"}]
    return files


def get_disk_space() -> dict[str, str]:
    """Informa o espaco da mesma particao onde os arquivos sao gravados."""
    try:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(DOWNLOADS_DIR)
        percent = (usage.used / usage.total) * 100
        color = "red" if percent >= 90 else "orange" if percent >= 75 else "green"
        return {
            "total_gb": f"{usage.total / (1024 ** 3):.2f}",
            "used_gb": f"{usage.used / (1024 ** 3):.2f}",
            "free_gb": f"{usage.free / (1024 ** 3):.2f}",
            "percent": f"{percent:.1f}",
            "color": color,
        }
    except Exception as exc:
        return {
            "total_gb": "N/A",
            "used_gb": "N/A",
            "free_gb": "N/A",
            "percent": "N/A",
            "color": "red",
            "error": str(exc),
        }


def get_api_data() -> dict[str, object]:
    """Payload consumido pelo React sem expor credenciais ou comandos."""
    status, status_color = get_service_status()
    from live_archive.fbns_status import realtime_summary
    fbns_status, fbns_color, fbns_reason = get_fbns_status()
    try:
        from live_archive.dashboard_accounts import list_accounts

        accounts = list_accounts()
        capture_accounts = [item for item in accounts if item.get("role", "capture") != "notification_only"]
        account_counts = {
            "total": len(accounts),
            "capture": len(capture_accounts),
            "notification_only": sum(1 for item in accounts if item.get("role") == "notification_only"),
            "healthy": sum(1 for item in capture_accounts if item.get("health", {}).get("status") == "healthy"),
            "attention": sum(1 for item in capture_accounts if item.get("health", {}).get("status") in {"blocked", "cooldown", "missing"}),
            "inconclusive": sum(1 for item in capture_accounts if item.get("health", {}).get("status") == "unknown"),
            "disabled": sum(1 for item in accounts if item.get("health", {}).get("status") == "disabled"),
        }
    except Exception as exc:
        accounts = []
        account_counts = {"total": 0, "capture": 0, "notification_only": 0, "healthy": 0, "attention": 0, "inconclusive": 0, "disabled": 0, "error": str(exc)}
    return {
        "status": status,
        "status_color": status_color,
        "fbns_status": fbns_status,
        "realtime_summary": realtime_summary(),
        "direct_control": direct_settings.panel(_TARGETS),
        "fbns_color": fbns_color,
        "fbns_reason": fbns_reason,
        "push_only": os.getenv("FBNS_ONLY", "").lower() in {"true", "1", "yes"},
        "runtime": get_runtime_state(),
        "accounts": accounts,
        "account_counts": account_counts,
        "disk": get_disk_space(),
        "targets": _TARGETS,
        "log_lines": [line.rstrip("\n") for line in get_log_lines()],
        "downloads": get_downloads(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _safe_download_path(filename: str) -> Path | None:
    """Resolve uma midia sem permitir path traversal ou extensoes inesperadas."""
    if not filename or Path(filename).name != filename:
        return None

    filepath = (DOWNLOADS_DIR / filename).resolve()
    try:
        filepath.relative_to(DOWNLOADS_DIR.resolve())
    except ValueError:
        return None

    if not filepath.is_file() or filepath.suffix.lower() not in MEDIA_SUFFIXES:
        return None
    return filepath


def _parse_range(range_header: str | None, file_size: int) -> tuple[int, int] | None:
    """Aceita um unico byte range para permitir seek no player HTML5."""
    if not range_header:
        return 0, file_size - 1

    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not match:
        return None

    start_text, end_text = match.groups()
    try:
        if not start_text:
            length = int(end_text)
            if length <= 0:
                return None
            return max(file_size - length, 0), file_size - 1

        start = int(start_text)
        end = int(end_text) if end_text else file_size - 1
    except ValueError:
        return None

    if start < 0 or end < start or start >= file_size:
        return None
    return start, min(end, file_size - 1)


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    """Entrega o bundle e uma API privada de operacao."""

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; media-src 'self'; "
            "script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
            "frame-ancestors 'self'",
        )
        super().end_headers()

    def do_GET(self) -> None:
        path = urllib.parse.unquote(self.path.split("?", 1)[0])

        if path == "/api/auth/session":
            self._send_json(
                {
                    "authenticated": _is_authenticated(self),
                    "configured": bool(DASHBOARD_ADMIN_PASSWORD),
                }
            )
            return
        if path == "/api/data":
            if not self._require_auth():
                return
            self._send_json(get_api_data())
            return
        if path == "/api/admin/accounts":
            if not self._require_auth():
                return
            try:
                _, _, list_accounts, _ = _account_admin_module()
                self._send_json({"accounts": list_accounts()})
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)
            return
        if path.startswith("/downloads/"):
            if not self._require_auth():
                return
            self._serve_download(path.removeprefix("/downloads/"))
            return
        if path.startswith("/media/"):
            if not self._require_auth():
                return
            self._serve_media(path.removeprefix("/media/"))
            return
        self._serve_static(path)

    def do_POST(self) -> None:
        path = urllib.parse.unquote(self.path.split("?", 1)[0])
        if path == "/api/auth/login":
            self._login()
            return
        if path == "/api/auth/logout":
            _remove_auth_session(_request_cookie(self, AUTH_COOKIE))
            self.send_response(204)
            self.send_header("Set-Cookie", f"{AUTH_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict")
            self.end_headers()
            return
        if path == "/api/admin/direct":
            if not self._require_auth():
                return
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError
                direct_settings.save(_TARGETS, self._read_json_body())
                self._send_json({"ok": True})
            except (ValueError, OSError):
                self._send_json({"error": "Não foi possível salvar. Verifique se o sinal ainda está disponível."}, status=400)
            return
        if path == "/api/admin/accounts":
            self._save_account()
            return
        self.send_error(404)

    def do_DELETE(self) -> None:
        path = urllib.parse.unquote(self.path.split("?", 1)[0])
        prefix = "/api/admin/accounts/"
        if not path.startswith(prefix):
            self.send_error(404)
            return
        if not self._require_auth():
            return
        try:
            _, delete_account, _, _ = _account_admin_module()
            delete_account(path.removeprefix(prefix))
            self._send_json({"ok": True})
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=400)

    def _require_auth(self) -> bool:
        if _is_authenticated(self):
            return True
        self._send_json({"error": "Autenticacao necessaria."}, status=401)
        return False

    def _read_json_body(self) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 64 * 1024:
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _login(self) -> None:
        payload = self._read_json_body() or {}
        password = str(payload.get("password") or "")
        remote = self.client_address[0] if self.client_address else "unknown"
        now = time.time()
        with _auth_lock:
            failures, locked_until = _failed_logins.get(remote, (0, 0.0))
            if locked_until > now:
                self._send_json({"error": "Muitas tentativas. Aguarde alguns minutos."}, status=429)
                return

        valid = bool(DASHBOARD_ADMIN_PASSWORD) and hmac.compare_digest(
            password, DASHBOARD_ADMIN_PASSWORD
        )
        if not valid:
            with _auth_lock:
                failures += 1
                _failed_logins[remote] = (0, now + 300) if failures >= 5 else (failures, 0.0)
            self._send_json(
                {"error": "Senha do painel invalida ou ainda nao configurada."}, status=401
            )
            return

        with _auth_lock:
            _failed_logins.pop(remote, None)
        token = _new_auth_session()
        self._send_json(
            {"authenticated": True},
            headers={
                "Set-Cookie": (
                    f"{AUTH_COOKIE}={token}; Max-Age={AUTH_TTL_SECONDS}; Path=/; "
                    "HttpOnly; SameSite=Strict"
                )
            },
        )

    def _save_account(self) -> None:
        if not self._require_auth():
            return
        payload = self._read_json_body()
        if payload is None:
            self._send_json({"error": "JSON invalido."}, status=400)
            return
        try:
            _, _, _, save_account = _account_admin_module()
            self._send_json({"account": save_account(payload)})
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=400)

    def _send_json(
        self,
        payload: dict[str, object],
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if status != 204:
            self.wfile.write(encoded)

    def _serve_download(self, filename: str) -> None:
        filepath = _safe_download_path(filename)
        if not filepath:
            self.send_error(404)
            return

        try:
            size = filepath.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(filepath.name)}")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            self._stream(filepath, 0, size)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _serve_media(self, filename: str) -> None:
        filepath = _safe_download_path(filename)
        if not filepath:
            self.send_error(404)
            return

        file_size = filepath.stat().st_size
        byte_range = _parse_range(self.headers.get("Range"), file_size)
        if byte_range is None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{file_size}")
            self.end_headers()
            return

        start, end = byte_range
        content_length = end - start + 1
        mime_type = mimetypes.guess_type(filepath.name)[0] or "video/x-matroska"
        partial = self.headers.get("Range") is not None
        try:
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", mime_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(content_length))
            self.send_header("Cache-Control", "private, no-store")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.end_headers()
            self._stream(filepath, start, content_length)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _serve_static(self, path: str) -> None:
        relative_path = path.lstrip('/') or 'index.html'
        candidate = (STATIC_DIR / relative_path).resolve()
        try:
            candidate.relative_to(STATIC_DIR)
        except ValueError:
            self.send_error(404)
            return
        if not candidate.is_file() and '.' not in Path(relative_path).name:
            candidate = STATIC_DIR / 'index.html'

        if not candidate.is_file():
            self.send_error(503, "Dashboard assets are not built yet")
            return

        mime_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        is_html = candidate.suffix == ".html"
        self.send_response(200)
        self.send_header("Content-Type", f"{mime_type}{'; charset=utf-8' if is_html else ''}")
        self.send_header("Cache-Control", "no-store" if is_html else "public, max-age=31536000, immutable")
        self.send_header("Content-Length", str(candidate.stat().st_size))
        self.end_headers()
        try:
            self._stream(candidate, 0, candidate.stat().st_size)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _stream(self, filepath: Path, offset: int, length: int) -> None:
        with filepath.open("rb") as file_obj:
            file_obj.seek(offset)
            remaining = length
            while remaining > 0:
                chunk = file_obj.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def log_message(self, format: str, *args: object) -> None:
        """Evita poluir os logs do Docker com cada polling do frontend."""


def run_server() -> None:
    server = http.server.ThreadingHTTPServer((BIND_HOST, PORT), DashboardHandler)
    print(f"Dashboard rodando em http://{BIND_HOST}:{PORT}")
    print(f"Assets estaticos: {STATIC_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    # The Telegram command bot remains available in the dashboard container.
    from live_archive.notifier import start_bot_polling

    start_bot_polling()
    run_server()
