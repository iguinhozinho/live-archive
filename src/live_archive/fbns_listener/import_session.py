"""Explicit offline import for an existing notification account; never rewrite its session."""
import json
import logging
import secrets
import sys
from urllib.parse import unquote

from live_archive.fbns_listener import listener as l
from live_archive.fbns_listener.pilot import exclusive


def identity(settings):
    auth = settings.get("authorization_data") or {}
    cookie = (settings.get("cookies") or {}).get("sessionid")
    sid = cookie or auth.get("sessionid")
    if not isinstance(sid, str) or not sid or auth.get("sessionid") not in (None, "", sid):
        raise ValueError("inconsistent session")
    uid, sep, tail = unquote(sid).partition(":")
    if not uid.isascii() or not uid.isdigit() or not sep or not tail:
        raise ValueError("invalid session")
    for src in (auth, settings.get("cookies") or {}):
        if str(src.get("ds_user_id") or uid) != uid:
            raise ValueError("inconsistent account")
    return uid


def install(settings, config, root):
    from live_archive.dashboard_accounts import _write_json_atomic

    snapshot = config.read_bytes()
    payload = json.loads(snapshot)
    accounts = [a for a in l._account_list(payload)
                if a.get("role") == "notification_only" and a.get("enabled", True)]
    if len(accounts) != 1:
        raise ValueError("ambiguous account")
    account = accounts[0]
    current = l._session_path(account, root).resolve()
    if not current.is_relative_to(root.resolve()):
        raise ValueError("unexpected session path")
    previous = json.loads(current.read_bytes())
    if identity(previous) != identity(settings):
        raise ValueError("different account")
    if any(settings.get(key) for key in ("proxy", "password", "fbns_auth")):
        raise ValueError("unexpected credentials")
    ids = settings.get("uuids") or {}
    for key in ("uuid", "phone_id", "android_device_id"):
        if not isinstance(ids.get(key), str) or not ids[key].strip():
            raise ValueError("missing device")
    if not settings.get("device_settings") or not settings.get("authorization_data", {}).get("sessionid"):
        raise ValueError("incomplete profile")
    directory = (root / "sessions").resolve()
    if not directory.is_relative_to(root.resolve()):
        raise ValueError("unexpected directory")
    name = "notification-" + secrets.token_hex(16) + ".json"
    destination = directory / name
    if destination.exists():
        raise FileExistsError()
    _write_json_atomic(destination, settings)
    if snapshot != config.read_bytes():
        raise RuntimeError("configuration changed")
    account["session_file"] = "/data/sessions/" + name
    account.pop("session_id", None)
    _write_json_atomic(config, payload)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    if sys.argv[1:] != ["--activate"] or sys.stdin.isatty():
        raise SystemExit("Use --activate com JSON pela entrada padrao.")
    try:
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) > 1048576:
            raise ValueError()
        with exclusive(l.AUTH_STATE_FILE), exclusive(l.HEARTBEAT_FILE.with_name("realtime.json")):
            install(json.loads(raw), l.ACCOUNTS_FILE, l.DATA_ROOT)
        print("Perfil local selecionado. Sessao anterior preservada. Autenticacao nao testada.")
    except Exception as exc:
        raise SystemExit("Importacao recusada: " + type(exc).__name__) from None
