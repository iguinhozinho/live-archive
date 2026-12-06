from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

HEARTBEAT_PATH = Path("/tmp/ipc/fbns_heartbeat.json")
ACTIVE_STATUSES = {"authenticated", "triggering_download"}


def read_fbns_health(max_age_seconds: int = 600) -> dict[str, Any]:
    """Converte o heartbeat do listener em um estado operacional honesto."""
    if not HEARTBEAT_PATH.exists():
        return {
            "state": "nao configurado",
            "active": False,
            "reason": "heartbeat ausente",
            "color": "orange",
        }
    try:
        payload = json.loads(HEARTBEAT_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "state": "degradado",
            "active": False,
            "reason": f"heartbeat invalido: {exc}",
            "color": "orange",
        }
    status = str(payload.get("status") or "").strip()
    details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
    timestamp = float(payload.get("timestamp") or 0) / 1000
    age = max(0, time.time() - timestamp) if timestamp else None
    push_registration_confirmed = details.get("push_registration_confirmed") is True
    is_connected_and_ready = status == "connected" and push_registration_confirmed
    if (status in ACTIVE_STATUSES or is_connected_and_ready) and age is not None and age <= max_age_seconds:
        return {
            "state": "ativo",
            "active": True,
            "reason": "push conectado",
            "color": "green",
            "age_seconds": age,
            "listener_status": status,
        }
    reason = str(details.get("reason") or status or "sem status")
    if status == "connected" and not push_registration_confirmed:
        state, label = "degradado", "MQTT conectado, mas registro de push sem confirmacao"
    elif reason == "missing_credentials":
        state, label = "nao configurado", "credencial FBNS nao configurada"
    elif reason == "notification_session_rejected":
        state, label = "degradado", "sessao da conta de notificacoes rejeitada; polling segue ativo"
    elif reason in {"private_client_rejected_session", "private_client_rejected"}:
        state, label = "degradado", "cliente privado rejeitou a sessao"
    elif reason == "push_registration_rejected":
        state, label = "degradado", "cliente privado rejeitou o registro de push"
    elif reason == "fbns_credentials_rejected":
        state, label = "degradado", "servidor FBNS rejeitou as credenciais de notificacao"
    elif reason == "push_registration_uncertain":
        state, label = "degradado", "registro FBNS sem confirmacao; sem nova tentativa automatica"
    elif reason == "passive_fbns_state_unavailable":
        state, label = "degradado", "estado MQTT passivo ausente ou incerto; login/registro automatico desativado"
    elif status == "connection_failed":
        state, label = "degradado", "conexao FBNS indisponivel"
    else:
        state, label = "degradado", reason
    return {
        "state": state,
        "active": False,
        "reason": label,
        "color": "orange",
        "age_seconds": age,
        "listener_status": status,
    }
