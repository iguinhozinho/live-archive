"""FBNS listener backed by instagrapi's maintained FBNS implementation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import socket
from urllib.parse import unquote
import tempfile
import time
import contextlib
from pathlib import Path
from typing import Any
import threading
from live_archive.fbns_listener import delivery, signals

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
METRICS = {"reconnects": 0}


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

    if any(a.get("role", "capture") == "capture" and _session_path(a, data_root).resolve() == session_path
           for a in accounts):
        raise RuntimeError("shared session is not allowed")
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
        account_id = unquote(str(session_id)).split(":", 1)[0]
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
        "details": {**METRICS, **(details or {})},
        "timestamp": int(time.time() * 1000),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    temp = HEARTBEAT_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(temp, HEARTBEAT_FILE)


def _extract_live_identifier(value):
    return signals.broadcast(value)


def _matches_target(notification):
    return signals.match(notification, TARGETS) is not None


def _send_live_trigger(notification):
    target = signals.match(notification, TARGETS)
    if not target:
        return
    event = {"event": "LIVE_START", "target": target}
    bid = _extract_live_identifier(notification)
    if bid:
        event["live_identifier"] = bid
    else:
        # No broadcast identity: suppress identical deliveries only in this short window.
        raw = json.dumps(notification, sort_keys=True) + str(int(time.time()) // 30)
        event["signal"] = hashlib.sha256(raw.encode()).hexdigest()
    delivery.submit(SOCKET_PATH, event)


def _on_push(notification):
    if not isinstance(notification, dict):
        return
    METRICS["last_event"] = int(time.time())
    if _matches_target(notification):
        METRICS["last_match"] = int(time.time())
        try:
            _send_live_trigger(notification)
        except Exception as exc:
            LOGGER.warning("Sinal sem confirmacao local (%s)", type(exc).__name__)


def _replay():
    while True:
        try:
            delivery.flush(SOCKET_PATH)
        except Exception as exc:
            LOGGER.warning("Fila local indisponivel (%s)", type(exc).__name__)
        time.sleep(10)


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
            state["stage"] = "delivered"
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
                state["stage"] = "awaiting_delivery"
        _on_push(notification)

    return handle_push


def _make_client(
    session_path: Path,
    state: dict[str, Any],
    fingerprint: str,
    account_fingerprint: str,
    source_account_label: str,
) -> Client:
    client = Client(private_transport="requests", public_transport="requests")
    client.load_settings(str(session_path))
    if client.proxy:
        raise ValueError("proxy disabled")
    if state.get("fbns_auth"):
        client.settings["fbns_auth"] = state["fbns_auth"]
    client.fbns_on(
        "push",
        _make_push_handler(state, fingerprint, account_fingerprint, source_account_label),
    )
    client.fbns.transport.timeout = 9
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


def rejected(exc):
    return (_mqtt_credentials_rejected(exc) or
            getattr(getattr(exc, "response", None), "status_code", None) in (401, 403, 429) or
            bool(re.search(r"connect failed: [45]|login.?required|challenge|checkpoint|twofactor|pleasewait",
                           type(exc).__name__ + " " + str(exc), re.I)))


def revision():
    paths = [ACCOUNTS_FILE, AUTH_STATE_FILE]
    with contextlib.suppress(Exception):
        paths.append(resolve_notification_session()[0])
    result = []
    for path in paths:
        try:
            stat = path.stat()
            result.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except OSError:
            result.append(None)
    return result


def run():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("instagrapi").disabled = True
    from live_archive.fbns_listener.pilot import exclusive
    threading.Thread(target=_replay, daemon=True).start()
    while True:
        before = revision()
        try:
            with exclusive(AUTH_STATE_FILE):
                reason, details = listen()
                before = revision() if reason == "fbns_credentials_rejected" else before
        except BlockingIOError:
            time.sleep(10)
            continue
        while before == revision():
            write_heartbeat("degraded", {"reason": reason, **details})
            time.sleep(60)


def missing_device_fields(settings):
    device = settings.get("uuids") or {}
    return [key for key in ("phone_id", "uuid", "android_device_id")
            if not isinstance(device.get(key), str) or not device[key].strip()]


def listen():
    reason = "session_missing"
    try:
        session_path, account_label = resolve_notification_session()
        reason = "session_unverified"
        fingerprint = _session_fingerprint(session_path)
        account_fingerprint = _account_fingerprint(session_path)
        reason = "state_incompatible" if AUTH_STATE_FILE.exists() else "state_missing"
        state = _read_auth_state(AUTH_STATE_FILE, fingerprint, account_fingerprint, account_label,
                                 ALLOW_LEGACY_STATE_MIGRATION)
        if not state:
            if reason == "state_missing":
                settings = json.loads(session_path.read_text(encoding="utf8"))
                if missing_device_fields(settings):
                    return "device_identity_missing", {}
            return reason, {}
        if state.get("stage") in ("auth_rejected", "http_rejected"):
            return "fbns_credentials_rejected", {}
        if not isinstance(state.get("fbns_auth"), dict):
            return "provision_incomplete", {}
        if (not state.get("push_token") or not state.get("fbns_auth") or
                state.get("stage") not in (None, "http_uncertain", "awaiting_delivery", "delivered")):
            return "provision_incomplete", {}
        state["registration_pending"] = state.get("stage") != "delivered"
        client = _make_client(session_path, state, fingerprint, account_fingerprint, account_label)
    except Exception as exc:
        return reason, {"error_type": type(exc).__name__, "category": "passive_fbns_state_unavailable"}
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
            last_ping = time.monotonic()
            while True:
                try:
                    client.fbns_read_once()
                except TimeoutError:
                    pass
                if time.monotonic() - last_ping >= 9:
                    if not fbns.ping():
                        raise ConnectionError("FBNS heartbeat nao foi confirmado")
                    last_ping = time.monotonic()
                    METRICS["last_ping"] = int(time.time())
                retry_delay = 5
                _write_connection_heartbeat(state)
        except Exception as exc:
            mqtt_credentials_rejected = rejected(exc)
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
                return reason, {"error_type": type(exc).__name__}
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
            METRICS["reconnects"] += 1
            client = _make_client(session_path, state, fingerprint, account_fingerprint, account_label)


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
