from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

HEARTBEAT_PATH = Path("/tmp/ipc/fbns_heartbeat.json")
REASONS = {
    "device_identity_missing": "Avisos inativos. Falta a identidade do dispositivo na sessão de avisos. Só o cookie não basta para registrar o push.",
    "state_missing": "Falta o registro FBNS. Nenhum aviso chega por esta conexão.",
    "state_incompatible": "O registro FBNS não corresponde à conta de avisos.",
    "session_missing": "Sessão da conta de avisos ausente.",
    "session_unverified": "Não foi possível validar os dados locais da sessão.",
    "provision_incomplete": "Registro FBNS incompleto. Confira a última etapa antes de prosseguir.",
}


def realtime_summary():
    try:
        data = json.loads(HEARTBEAT_PATH.with_name("realtime.json").read_text())
        status = data.get("status")
        if status == "sync_failed":
            code = data.get("details", {}).get("http_status")
            return "Direct: falha na sincronização" + (f" (HTTP {code})" if type(code) is int and 100 <= code < 600 else "")
        if status == "rejected":
            return "Direct: acesso recusado"
        if status == "connected" and 0 <= time.time() - data["timestamp"]/1000 <= 60:
            if data.get("details", {}).get("forward_enabled") is True:
                return "Direct: encaminhamento habilitado para um canal"
            return "Direct: em observação, sem gravação"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return "Direct: observador parado"


def read_fbns_health(max_age_seconds: int = 120) -> dict[str, Any]:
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
    if not isinstance(payload, dict) or type(payload.get("timestamp")) not in (int, float):
        return dict(state="degradado", active=False, reason="heartbeat invalido", color="orange")
    status = str(payload.get("status") or "").strip()
    details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
    timestamp = float(payload.get("timestamp") or 0) / 1000
    age = time.time() - timestamp if timestamp else None
    push_registration_confirmed = details.get("push_registration_confirmed") is True
    is_connected_and_ready = status == "connected" and push_registration_confirmed
    if is_connected_and_ready and age is not None and 0 <= age <= max_age_seconds:
        return {
            "state": "ativo",
            "active": True,
            "reason": "push conectado",
            "color": "green",
            "age_seconds": age,
            "listener_status": status,
        }
    reason = str(details.get("reason") or status or "sem status")
    if age is None or not 0 <= age <= max_age_seconds:
        state, label = "degradado", "Sem sinal recente do listener."
    elif reason in REASONS:
        state, label = "degradado", REASONS[reason]
    elif status == "connected" and not push_registration_confirmed:
        state, label = "degradado", "MQTT conectado, mas registro de push sem confirmacao"
    elif reason == "missing_credentials":
        state, label = "nao configurado", "credencial FBNS nao configurada"
    elif reason == "notification_session_rejected":
        state, label = "degradado", "sessao da conta de notificacoes rejeitada"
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


if __name__ == "__main__":
    health = read_fbns_health()
    print(health["reason"])
    raise SystemExit(0 if health["active"] else 1)
