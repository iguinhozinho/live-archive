"""Safely replace the FBNS-only Instagram session from stdin."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

from live_archive.fbns_listener.listener import resolve_notification_session


def _replace_session_id(session_id: str, config_path: Path, data_root: Path = Path("/data")) -> str:
    if len(session_id) < 30 or not re.match(r"^\d+:", session_id):
        raise ValueError("Sessao invalida: formato inesperado.")

    session_path, label = resolve_notification_session(config_path, "", data_root)
    settings = json.loads(session_path.read_text(encoding="utf-8"))
    if not isinstance(settings, dict):
        raise ValueError("Arquivo de sessao invalido; arquivo anterior preservado.")
    cookies = settings.get("cookies") or {}
    if not isinstance(cookies, dict):
        raise ValueError("Cookies da sessao invalidos; arquivo anterior preservado.")
    auth = settings.get("authorization_data") or {}
    if not isinstance(auth, dict):
        auth = {}
    old_session = cookies.get("sessionid") or auth.get("sessionid", "")
    if isinstance(old_session, dict):
        old_session = old_session.get("value", "")
    old_user_id = re.match(r"^(\d+):", str(old_session))
    new_user_id = re.match(r"^(\d+):", session_id)
    if not old_user_id or old_user_id.group(1) != new_user_id.group(1):
        raise ValueError("Sessao recusada: ela nao pertence a mesma conta dedicada.")

    cookies["sessionid"] = session_id
    settings["cookies"] = cookies
    if "sessionid" in auth:
        auth["sessionid"] = session_id
        settings["authorization_data"] = auth

    fd, temp_name = tempfile.mkstemp(prefix=f".{session_path.name}.", dir=session_path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, separators=(",", ":"), ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, session_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)

    return label


def main() -> int:
    session_id = sys.stdin.read().strip()
    config_path = Path(os.getenv("INSTAGRAM_ACCOUNTS_FILE", "/data/config/instagram_accounts.json"))
    try:
        label = _replace_session_id(session_id, config_path)
    except Exception as exc:
        print(f"{exc} (nenhuma chamada ao Instagram foi feita.)", file=sys.stderr)
        return 2

    print(f"Sessao local da conta dedicada '{label}' atualizada. A validade nao foi testada no Instagram.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
