from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from live_archive.account_identity import account_state_aliases, account_state_key
from live_archive.config import INSTAGRAM_ACCOUNTS_FILE, LOG_DIR, resolve_runtime_path
from live_archive.operational_state import state_lock


class AccountAdminError(ValueError):
    pass


_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_MAX_SECRET_LENGTH = 1024
STATE_FILE = (LOG_DIR / "account_pool_state.json").resolve()


def _read_accounts_file() -> list[dict[str, Any]]:
    if not INSTAGRAM_ACCOUNTS_FILE.exists():
        return []
    try:
        payload = json.loads(INSTAGRAM_ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AccountAdminError(f"Nao foi possivel ler o arquivo de contas: {exc}") from exc

    rows = payload.get("accounts", payload) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise AccountAdminError("Formato invalido: esperado uma lista de contas.")
    return [row for row in rows if isinstance(row, dict)]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.chmod(temporary_name, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        Path(temporary_name).replace(path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def _read_state() -> dict[str, Any]:
    try:
        payload = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _matching_state_keys(values: Any, label: str, username: str = "") -> set[str]:
    if not isinstance(values, dict):
        return set()
    canonical = account_state_key(label, username)
    aliases = account_state_aliases(label, username)
    return {
        key for key in values
        if key == canonical or str(key).casefold() in aliases
    }


def _state_entry(values: Any, label: str, username: str = "") -> Any:
    if not isinstance(values, dict):
        return None
    canonical = account_state_key(label, username)
    if canonical in values:
        return values[canonical]
    keys = _matching_state_keys(values, label, username)
    return values[next(iter(keys))] if keys else None


def _clear_account_state_locked(label: str, username: str = "", preserve_challenge: bool = False) -> None:
    state = _read_state()
    changed = False
    last = _state_entry(state.get("last_checks"), label, username) or {}
    reason = str(last.get("reason", "")) if isinstance(last, dict) else ""
    disabled = _state_entry(state.get("disabled"), label, username)
    if preserve_challenge and isinstance(disabled, dict) and any(x in reason for x in ("challenge", "checkpoint")):
        disabled.update(reason="challenge", scope="all")
        changed = True
    if preserve_challenge:
        # Editing labels, flags or credentials is not proof that Instagram
        # cleared a checkpoint. Keep every auth quarantine until explicitly confirmed.
        if changed:
            _write_json_atomic(STATE_FILE, state)
        return
    for key in ("disabled", "cooldowns"):
        values = state.get(key)
        matching_keys = _matching_state_keys(values, label, username)
        if preserve_challenge and key == "disabled" and any(
            isinstance(values.get(state_key), dict)
            and values[state_key].get("reason") == "challenge"
            for state_key in matching_keys
        ):
            continue
        for state_key in matching_keys:
            values.pop(state_key, None)
            changed = True
    if changed:
        _write_json_atomic(STATE_FILE, state)


def _clear_account_state(label: str, username: str = "", preserve_challenge: bool = False) -> None:
    with state_lock():
        _clear_account_state_locked(label, username, preserve_challenge)


def _session_path(row: dict[str, Any]) -> Path:
    raw_path = row.get("session_file") or f"/data/sessions/{row['label']}.json"
    return resolve_runtime_path(str(raw_path))


def _session_kind(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        auth = data.get("authorization_data") or {}
        cookie = (data.get("cookies") or {}).get("sessionid")
        if cookie and auth.get("sessionid") and cookie != auth["sessionid"]:
            return "invalid"
        sid = cookie or auth.get("sessionid")
        if not isinstance(sid, str) or not sid.strip():
            return "invalid"
        device = data.get("uuids") or {}
        if all(device.get(k) for k in ("phone_id", "uuid", "android_device_id")):
            return "device"
        return "cookie"
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError, AttributeError):
        return "invalid"


def _write_session_cookie(path: Path, session_id: str | None) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        payload = {}
    except (OSError, ValueError):
        raise AccountAdminError("Arquivo de sessão ilegível. Original preservado.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("cookies", {}), dict):
        raise AccountAdminError("Formato de sessão inválido. Original preservado.")
    cookies = payload.setdefault("cookies", {})
    auth = payload.get("authorization_data") or {}
    if not isinstance(auth, dict):
        raise AccountAdminError("Autorização inválida. Original preservado.")
    if auth.get("sessionid") and auth["sessionid"] != session_id:
        raise AccountAdminError("A sessão inclui autorização vinculada. Não misture cookies de sessões diferentes.")
    if session_id:
        cookies["sessionid"] = session_id
    else:
        cookies.pop("sessionid", None)
    _write_json_atomic(path, payload)


def _health_for(row: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    label = str(row.get("label") or "")
    username = str(row.get("username") or "")
    session_file = _session_path(row)
    disabled = state.get("disabled", {})
    cooldowns = state.get("cooldowns", {})
    last_checks = state.get("last_checks", {})
    disabled_entry = _state_entry(disabled, label, username)
    cooldown_until = _state_entry(cooldowns, label, username)
    last_check = _state_entry(last_checks, label, username)
    egress_until = (state.get("egress_cooldowns") or {}).get("instagram")
    egress_active = False
    if egress_until and str(row.get("role") or "capture").strip().lower() != "notification_only":
        try:
            parsed_until = datetime.fromisoformat(str(egress_until))
            if parsed_until.tzinfo is None:
                parsed_until = parsed_until.replace(tzinfo=timezone.utc)
            egress_active = datetime.now(timezone.utc) < parsed_until
        except ValueError:
            egress_active = False

    if not bool(row.get("enabled", True)):
        status, reason = "disabled", "Conta desativada manualmente"
    elif str(row.get("role") or "capture").strip().lower() == "notification_only":
        status, reason = "configured", "Recebe avisos; a entrega depende da conexão do listener"
    elif isinstance(disabled_entry, dict):
        status, reason = "blocked", str(disabled_entry.get("reason") or "auth_failed")
    elif egress_active:
        status, reason = "cooldown", "Pausa global de seguranca para proteger o IP compartilhado"
        cooldown_until = egress_until
    elif cooldown_until:
        status, reason = "cooldown", "Aguardando fim do cooldown"
    elif bool(row.get("enabled", True)) and not bool(row.get("private_api_enabled", False)):
        status, reason = "unknown", "Conta em reserva; ela nao participa do monitoramento de lives"
    elif not str(row.get("username") or "").strip() and not str(row.get("session_id") or "").strip() and not session_file.exists():
        status, reason = "missing", "Nenhuma credencial configurada"
    else:
        last_status = str(last_check.get("status") or "") if isinstance(last_check, dict) else ""
        status = {
            "live": "healthy",
            "offline": "healthy",
            "unknown": "unknown",
        }.get(last_status, "configured")
        reason = (
            str(last_check.get("reason") or "Ultima rodada sem detalhe")
            if isinstance(last_check, dict)
            else "Ainda nao testada nesta rodada"
        )

    return {
        "status": status,
        "reason": reason,
        "cooldown_until": cooldown_until,
        "updated_at": disabled_entry.get("updated_at") if isinstance(disabled_entry, dict) else None,
        "last_check": last_check if isinstance(last_check, dict) else None,
    }


def list_accounts() -> list[dict[str, Any]]:
    state = _read_state()
    result: list[dict[str, Any]] = []
    for row in _read_accounts_file():
        label = str(row.get("label") or "").strip()
        if not label:
            continue
        session_file = _session_path({**row, "label": label})
        kind = _session_kind(session_file)
        has_saved_session = kind in ("cookie", "device") or bool(row.get("session_id"))
        result.append(
            {
                "label": label,
                "username": str(row.get("username") or "").strip(),
                "enabled": bool(row.get("enabled", True)),
            "private_api_enabled": bool(row.get("private_api_enabled", False)),
                "role": str(row.get("role") or "capture").strip().lower() if str(row.get("role") or "capture").strip().lower() in {"capture", "notification_only"} else "capture",
                "has_password": bool(str(row.get("password") or "").strip()),
                "has_session_id": has_saved_session,
                "session_kind": kind,
                "session_file": session_file.name,
                "session_file_exists": session_file.exists(),
                "health": _health_for(row, state),
            }
        )
    return result


def _clean_label(value: Any) -> str:
    label = str(value or "").strip()
    if not _LABEL_RE.fullmatch(label):
        raise AccountAdminError("O identificador deve ter 1-32 caracteres: letras, numeros, _ ou -.")
    return label


def _clean_secret(value: Any, field: str) -> str:
    secret = str(value or "").strip()
    if len(secret) > _MAX_SECRET_LENGTH:
        raise AccountAdminError(f"{field} excede o limite permitido.")
    return secret


def save_account(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AccountAdminError("Payload invalido.")

    label = _clean_label(payload.get("label"))
    rows = _read_accounts_file()
    existing_index = next((i for i, row in enumerate(rows) if row.get("label") == label), None)
    if existing_index is None:
        row: dict[str, Any] = {
            "label": label,
            "session_file": f"/data/sessions/{label}.json",
            "cookies_file": "/data/cookies/instagram.txt",
            "enabled": True,
            "private_api_enabled": True,
            "role": "capture",
        }
        rows.append(row)
    else:
        row = dict(rows[existing_index])

    username = str(payload.get("username") or "").strip()
    if username:
        row["username"] = username.lstrip("@")[0:64]
    elif payload.get("clear_username"):
        row.pop("username", None)

    password = _clean_secret(payload.get("password"), "Senha")
    if password:
        row["password"] = password
    elif payload.get("clear_password"):
        row.pop("password", None)

    session_id = _clean_secret(payload.get("session_id"), "Session ID")
    session_file = _session_path(row)
    if session_id:
        row["session_id"] = session_id
        _write_session_cookie(session_file, session_id)
    elif payload.get("clear_session"):
        row.pop("session_id", None)
        _write_session_cookie(session_file, None)

    if "enabled" in payload:
        row["enabled"] = bool(payload["enabled"])
    if "role" in payload:
        role = str(payload.get("role") or "capture").strip().lower()
        if role not in {"capture", "notification_only"}:
            raise AccountAdminError("Papel invalido. Use capture ou notification_only.")
        row["role"] = role

    # The dashboard exposes a simple choice: monitor a live or keep a reserve.
    # The private Instagram transport is an implementation detail, never a user
    # decision; capture accounts need it and reserve accounts must not use it.
    row["private_api_enabled"] = row.get("role", "capture") == "capture" and bool(row.get("enabled", True))

    if existing_index is not None:
        rows[existing_index] = row
    _write_json_atomic(INSTAGRAM_ACCOUNTS_FILE, {"accounts": rows})
    _clear_account_state(
        label,
        str(row.get("username") or ""),
        preserve_challenge=payload.get("confirm_challenge_resolved") is not True,
    )
    return next(item for item in list_accounts() if item["label"] == label)


def delete_account(label_value: str) -> None:
    label = _clean_label(label_value)
    current_rows = _read_accounts_file()
    removed = next((row for row in current_rows if row.get("label") == label), None)
    rows = [row for row in current_rows if row.get("label") != label]
    if removed is None:
        raise AccountAdminError("Conta nao encontrada.")
    _write_json_atomic(INSTAGRAM_ACCOUNTS_FILE, {"accounts": rows})
    _clear_account_state(label, str(removed.get("username") or ""))
