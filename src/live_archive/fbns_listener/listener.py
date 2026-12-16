"""FBNS listener backed by instagrapi's maintained FBNS implementation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import socket
import tempfile
import time
import contextlib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from instagrapi import Client
from instagrapi.realtime.fbns import FBNSTopics, FbnsDeviceAuth


LOGGER = logging.getLogger("fbns_listener")
HEARTBEAT_FILE = Path(os.getenv("FBNS_HEARTBEAT_FILE", "/tmp/ipc/fbns_heartbeat.json"))
SOCKET_PATH = Path(os.getenv("FBNS_TRIGGER_SOCKET", "/tmp/ipc/ig_live_trigger.sock"))
DATA_ROOT = Path(os.getenv("FBNS_ACCOUNT_DATA_ROOT", "/host-data"))
ACCOUNTS_FILE = Path(os.getenv("INSTAGRAM_ACCOUNTS_FILE", "/host-data/config/instagram_accounts.json"))
SESSION_SOURCE_FILE = os.getenv("FBNS_SESSION_SOURCE_FILE", "").strip()
AUTH_STATE_FILE = Path(os.getenv("FBNS_AUTH_STATE_FILE", "/data/instagrapi_fbns_state.json"))
ALLOW_LEGACY_STATE_MIGRATION = os.getenv("FBNS_ALLOW_LEGACY_STATE_MIGRATION", "false").casefold() in {
    "1", "true", "yes"
}
TARGETS = [
    item.strip()
    for item in (os.getenv("TARGETS") or os.getenv("TARGET_USERNAME") or "").split(",")
    if item.strip()
]
TARGET_ALIASES = [
    item.strip().casefold()
    for item in os.getenv("TARGET_ALIASES", "").split(",")
    if item.strip()
]
STRICT_TARGET_MATCH = os.getenv("FBNS_STRICT_TARGET_MATCH", "false").casefold() in {"1", "true", "yes"}
TRIGGER_COOLDOWN_SECONDS = max(0, int(os.getenv("FBNS_TRIGGER_COOLDOWN_SECONDS", "300")))
last_trigger_at = 0.0


def _account_list(payload: Any) -> list[dict[str, Any]]:
    accounts = payload if isinstance(payload, list) else payload.get("accounts", []) if isinstance(payload, dict) else []
    return [account for account in accounts if isinstance(account, dict)]


def _data_path(value: str, data_root: Path = DATA_ROOT) -> Path:
    path = Path(value)
    if path == Path("/data"):
        return data_root
    if path.is_absolute() and path.parts[:2] == ("/", "data"):
        return data_root.joinpath(*path.parts[2:])
    return path


def _session_path(account: dict[str, Any], data_root: Path = DATA_ROOT) -> Path:
    label = str(account.get("label") or "")
    configured = str(account.get("session_file") or f"/data/sessions/{label}.json")
    return _data_path(configured, data_root)


def resolve_notification_session(
    accounts_file: Path = ACCOUNTS_FILE,
    explicit_source: str = SESSION_SOURCE_FILE,
    data_root: Path = DATA_ROOT,
) -> tuple[Path, str]:
    payload = json.loads(accounts_file.read_text(encoding="utf-8"))
    accounts = [account for account in _account_list(payload) if account.get("enabled", True) is not False]
    notification_accounts = [account for account in accounts if account.get("role") == "notification_only"]
    if explicit_source:
        source_path = _data_path(explicit_source, data_root).resolve()
        matches = [account for account in notification_accounts if _session_path(account, data_root).resolve() == source_path]
        if len(matches) != 1:
            raise RuntimeError("FBNS source must match exactly one enabled notification_only account")
        account = matches[0]
        session_path = source_path
    else:
        if len(notification_accounts) != 1:
            raise RuntimeError("Configure exactly one enabled notification_only account for FBNS")
        account = notification_accounts[0]
        session_path = _session_path(account, data_root).resolve()

    if not session_path.is_file():
        raise FileNotFoundError("Dedicated FBNS session file is unavailable")
    return session_path, str(account.get("label") or "notification account")


def _session_fingerprint(session_path: Path) -> str:
    settings = json.loads(session_path.read_text(encoding="utf-8"))
    cookies = settings.get("cookies") or {}
    auth = settings.get("authorization_data") or {}
    session_id = cookies.get("sessionid") or auth.get("sessionid") or settings.get("session_id") or ""
    if isinstance(session_id, dict):
        session_id = session_id.get("value", "")
    if not isinstance(session_id, str) or not session_id.strip():
        raise RuntimeError("Dedicated FBNS session file has no sessionid")
    return hashlib.sha256(session_id.encode()).hexdigest()


def _account_fingerprint(session_path: Path) -> str:
    """Bind FBNS state to the Instagram account, not a rotatable session cookie."""
    settings = json.loads(session_path.read_text(encoding="utf-8"))
    authorization = settings.get("authorization_data") or {}
    account_id = authorization.get("ds_user_id") or authorization.get("user_id")
    if not account_id:
        cookies = settings.get("cookies") or {}
        session_id = cookies.get("sessionid") or (settings.get("authorization_data") or {}).get("sessionid") or ""
        if isinstance(session_id, dict):
            session_id = session_id.get("value", "")
        account_id = str(session_id).split(":", 1)[0]
    if not isinstance(account_id, (str, int)) or not str(account_id).isdigit():
        raise RuntimeError("Notification session has no stable Instagram account identity")
    return hashlib.sha256(f"instagram-account:{account_id}".encode()).hexdigest()


def _read_auth_state(
    path: Path,
    fingerprint: str,
    account_fingerprint: str = "",
    source_account_label: str = "",
    allow_legacy_migration: bool = False,
) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        saved_account_fingerprint = state.get("account_fingerprint")
        if saved_account_fingerprint:
            if saved_account_fingerprint == account_fingerprint:
                return state
            return {}
        if state.get("session_fingerprint") == fingerprint:
            return state
        legacy_auth = state.get("fbns_auth") or {}
        if (
            allow_legacy_migration
            and not state.get("source_account_label")
            and source_account_label
            and state.get("push_token")
            and legacy_auth.get("device_id")
            and state.get("registration_pending") is True
        ):
            LOGGER.warning(
                "Migrando estado FBNS legado para a conta notification_only '%s'; sem novo registro HTTP.",
                source_account_label,
            )
            state["_legacy_state_migration"] = True
            return state
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _write_auth_state(path: Path, state: dict[str, Any]) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        return True
    except OSError:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        LOGGER.warning("Nao foi possivel persistir o estado FBNS; a conexao atual continua ativa.")
        return False


def write_heartbeat(status: str, details: dict[str, Any] | None = None) -> None:
    HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": status,
        "details": details or {},
        "timestamp": int(time.time() * 1000),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    temp = HEARTBEAT_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(temp, HEARTBEAT_FILE)


def _normalize_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str).casefold()
    return str(value or "").casefold()


def _extract_live_identifier(value: Any, depth: int = 0) -> str | None:
    if value is None or depth > 6:
        return None
    if isinstance(value, str):
        if value.startswith(("http://", "https://")):
            return value
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return None
        return _extract_live_identifier(parsed, depth + 1)
    if isinstance(value, list):
        for item in value:
            found = _extract_live_identifier(item, depth + 1)
            if found:
                return found
        return None
    if not isinstance(value, dict):
        return None

    preferred = (
        "dash_playback_url",
        "dash_abr_playback_url",
        "dash_live_predictive_playback_url",
        "playback_url",
        "hls_url",
        "hls_playlist_url",
        "stream_url",
        "url",
        "broadcast_id",
        "live_broadcast_id",
        "media_id",
    )
    for key in preferred:
        if value.get(key) is not None:
            found = _extract_live_identifier(value[key], depth + 1)
            if found:
                return found
            if key in {"broadcast_id", "live_broadcast_id", "media_id"}:
                return str(value[key])
    for nested in value.values():
        found = _extract_live_identifier(nested, depth + 1)
        if found:
            return found
    return None


def _send_live_trigger(notification: dict[str, Any]) -> None:
    global last_trigger_at
    now = time.monotonic()
    if TRIGGER_COOLDOWN_SECONDS and now - last_trigger_at < TRIGGER_COOLDOWN_SECONDS:
        LOGGER.info("LIVE_START ignorado pelo cooldown FBNS.")
        return

    collapse_key = str(notification.get("collapse_key") or notification.get("collapseKey") or "")
    title = str(notification.get("title") or "")
    body = str(notification.get("body") or notification.get("message") or "")
    live_identifier = _extract_live_identifier(notification)
    event = {
        "event": "LIVE_START",
        "target": ", ".join(TARGETS),
        "reason": "live_broadcast_target_match" if _matches_target(notification) else "live_broadcast_aggressive",
        "fbns_title": title,
        "fbns_body": body,
        "fbns_collapse_key": collapse_key,
        "timestamp": int(time.time() * 1000),
    }
    if live_identifier:
        event["live_identifier"] = live_identifier

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(SOCKET_PATH))
        client.sendall((json.dumps(event, separators=(",", ":")) + "\n").encode())
    last_trigger_at = now
    write_heartbeat("triggering_download", {"reason": event["reason"], "live_identifier": live_identifier})
    LOGGER.warning("Sinal de live recebido via FBNS; trigger enviado ao gravador.")


def _matches_target(notification: dict[str, Any]) -> bool:
    searchable = _normalize_text(notification)
    targets = [*TARGETS, *TARGET_ALIASES]
    return any(target.casefold() in searchable for target in targets if target)


def _on_push(notification: Any) -> None:
    if not isinstance(notification, dict):
        return
    collapse_key = str(notification.get("collapse_key") or notification.get("collapseKey") or "")
    if "live_broadcast" not in collapse_key:
        # Never treat a shared player link as a media manifest.
        if len(TARGETS) != 1 or "channel" not in collapse_key.lower():
            return
        for field in ("url", "body", "message"):
            value = notification.get(field)
            if not isinstance(value, str):
                continue
            match = re.fullmatch(
                r"https://(?:www\.)?instagram\.com/" + re.escape(TARGETS[0]) + r"/live/?(?:\?[^\s#]*)?",
                value.strip(), re.IGNORECASE,
            )
            if match:
                ids = parse_qs(urlsplit(match[0]).query, keep_blank_values=True).get("broadcast_id", [])
                if ids and (len(ids) != 1 or not re.fullmatch(r"[0-9]{1,24}", ids[0])):
                    return
                notification = {"title": TARGETS[0], "collapse_key": "shared_live_link"}
                if ids:
                    notification["broadcast_id"] = ids[0]
                break
        else:
            return
    target_match = _matches_target(notification)
    if STRICT_TARGET_MATCH and not target_match:
        LOGGER.info("Push de live ignorado: nao corresponde ao alvo configurado.")
        return
    try:
        _send_live_trigger(notification)
    except OSError as exc:
        LOGGER.error("Falha ao encaminhar sinal FBNS ao gravador (%s).", type(exc).__name__)


def _make_push_handler(
    state: dict[str, Any],
    fingerprint: str,
    account_fingerprint: str,
    source_account_label: str,
    auth_state_path: Path = AUTH_STATE_FILE,
):
    def handle_push(notification: Any) -> None:
        if isinstance(notification, dict) and state.get("registration_pending"):
            state["registration_pending"] = False
            state["session_fingerprint"] = fingerprint
            state["account_fingerprint"] = account_fingerprint
            state["source_account_label"] = source_account_label
            state.pop("_legacy_state_migration", None)
            if _write_auth_state(auth_state_path, state):
                write_heartbeat(
                    "connected",
                    {
                        "method": "instagrapi_fbns",
                        "push_registration_confirmed": True,
                        "confirmation": "push_received",
                    },
                )
                LOGGER.info("Push FBNS recebido; registro confirmado pela entrega de notificacao.")
            else:
                state["registration_pending"] = True
        _on_push(notification)

    return handle_push


def _make_client(
    session_path: Path,
    state: dict[str, Any],
    fingerprint: str,
    account_fingerprint: str,
    source_account_label: str,
) -> Client:
    client = Client(private_transport="requests")
    client.load_settings(str(session_path))
    if state.get("fbns_auth"):
        client.settings["fbns_auth"] = state["fbns_auth"]
    client.fbns_on(
        "push",
        _make_push_handler(state, fingerprint, account_fingerprint, source_account_label),
    )
    return client


def _connect_passively(
    client: Client,
    state: dict[str, Any],
    fingerprint: str,
    account_fingerprint: str = "",
    source_account_label: str = "",
) -> Any:
    """Use only previously provisioned FBNS auth; never call Instagram HTTP APIs."""
    if not state.get("push_token") or not state.get("fbns_auth"):
        raise RuntimeError("No previously provisioned FBNS state; passive connection unavailable")

    auth = FbnsDeviceAuth.from_client(client)
    fbns = client.fbns_connect(auth=auth, register=False)
    fbns.subscribe(FBNSTopics.MESSAGE)
    state["fbns_auth"] = fbns.auth.to_settings()
    state["session_fingerprint"] = fingerprint
    if account_fingerprint:
        state["account_fingerprint"] = account_fingerprint
    if source_account_label:
        state["source_account_label"] = source_account_label
    state.pop("_legacy_state_migration", None)
    if not _write_auth_state(AUTH_STATE_FILE, state):
        raise RuntimeError("Cannot persist refreshed passive FBNS device state")
    return fbns


def _write_connection_heartbeat(state: dict[str, Any]) -> None:
    """Do not call an MQTT socket ready when push registration is unconfirmed."""
    if state.get("registration_pending"):
        write_heartbeat(
            "degraded",
            {
                "reason": "push_registration_uncertain",
                "connection": "connected",
                "push_registration_confirmed": False,
            },
        )
        return
    write_heartbeat(
        "connected",
        {"method": "instagrapi_fbns", "push_registration_confirmed": True},
    )


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s fbns - %(message)s")
    write_heartbeat("starting")
    try:
        session_path, account_label = resolve_notification_session()
        fingerprint = _session_fingerprint(session_path)
        account_fingerprint = _account_fingerprint(session_path)
        state = _read_auth_state(
            AUTH_STATE_FILE,
            fingerprint,
            account_fingerprint,
            account_label,
            ALLOW_LEGACY_STATE_MIGRATION,
        )
        if not state.get("push_token") or not state.get("fbns_auth"):
            raise RuntimeError("No previously provisioned FBNS state; passive connection unavailable")
        client = _make_client(session_path, state, fingerprint, account_fingerprint, account_label)
    except Exception as exc:
        reason = "passive_fbns_state_unavailable"
        LOGGER.error(
            "FBNS passivo indisponivel (%s); nenhuma chamada HTTP de autenticacao/registro sera tentada.",
            type(exc).__name__,
        )
        write_heartbeat("degraded", {"reason": reason, "error_type": type(exc).__name__})
        while True:
            time.sleep(60)
            write_heartbeat("degraded", {"reason": reason, "error_type": type(exc).__name__})
    LOGGER.info("Sessao dedicada de notificacoes carregada para a conta '%s'.", account_label)

    retry_delay = 5
    while True:
        write_heartbeat("connecting")
        try:
            fbns = _connect_passively(client, state, fingerprint, account_fingerprint, account_label)
            _write_connection_heartbeat(state)
            if state.get("registration_pending"):
                LOGGER.warning("FBNS conectado ao MQTT, mas registro de push sem confirmacao; estado degradado.")
            else:
                LOGGER.info("FBNS conectado passivamente ao MQTT com registro de push provisionado.")
            while True:
                try:
                    client.fbns_read_once()
                except TimeoutError:
                    if not fbns.ping():
                        raise ConnectionError("FBNS heartbeat nao foi confirmado")
                retry_delay = 5
                _write_connection_heartbeat(state)
        except Exception as exc:
            mqtt_credentials_rejected = _mqtt_credentials_rejected(exc)
            if mqtt_credentials_rejected:
                reason = "fbns_credentials_rejected"
                LOGGER.error(
                    "FBNS indisponivel sem retry automatico (%s, detalhe=%s).",
                    type(exc).__name__,
                    _safe_error_summary(exc),
                )
                write_heartbeat("degraded", {"reason": reason, "error_type": type(exc).__name__})
                with contextlib.suppress(Exception):
                    client.fbns_disconnect()
                while True:
                    time.sleep(60)
                    write_heartbeat("degraded", {"reason": reason, "error_type": type(exc).__name__})
            LOGGER.warning(
                "Conexao FBNS caiu (%s, detalhe=%s); nova tentativa em %ss.",
                type(exc).__name__,
                _safe_error_summary(exc),
                retry_delay,
            )
            write_heartbeat("connection_failed", {"error_type": type(exc).__name__, "retry_delay": retry_delay})
            with contextlib.suppress(Exception):
                client.fbns_disconnect()
            time.sleep(retry_delay + random.uniform(0, min(3, retry_delay / 2)))
            retry_delay = min(retry_delay * 2, 60)


def _safe_error_summary(exc: Exception) -> str:
    """Expose only non-secret transport/status diagnostics in logs."""
    message = str(exc)
    mqtt_code = re.search(r"FBNS MQTT connect failed:\s*(\d+)", message, re.IGNORECASE)
    if mqtt_code:
        return f"FBNS MQTT connect failed: {mqtt_code.group(1)}"
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    status_code = status_code or getattr(exc, "status_code", None)
    if status_code:
        return f"HTTP {status_code}"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ConnectionError):
        return "conexao recusada/encerrada"
    return "falha sem detalhe seguro"


def _mqtt_credentials_rejected(exc: Exception) -> bool:
    match = re.search(r"FBNS MQTT connect failed:\s*(\d+)", str(exc), re.IGNORECASE)
    return bool(match and match.group(1) in {"4", "5"})


if __name__ == "__main__":
    run()
