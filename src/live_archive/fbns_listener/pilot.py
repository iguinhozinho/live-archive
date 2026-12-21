"""Offline diagnostics and explicit, single-attempt FBNS provisioning."""
import argparse
import os
from pathlib import Path
import contextlib
import json
import logging
import time
from importlib.metadata import version
from urllib.parse import unquote

from live_archive.fbns_listener import listener as l


@contextlib.contextmanager
def exclusive(path):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def single_http(client, allowed):
    """Bypass private_request's internal timeout retry, never retry challenges."""
    client.with_challenge_flow = False
    client.set_retry_config(session_retry_total=0, public_request_retries_count=1)
    client.private.max_redirects = 0
    client.private.trust_env = False
    used = set()

    def request(endpoint, *args, **kwargs):
        if endpoint in used or endpoint not in allowed:
            raise RuntimeError("unexpected second HTTP request")
        used.add(endpoint)
        # _send_private_request skips the SDK wrapper that attaches authorization.
        headers = dict(kwargs.get("headers") or {})
        if client.authorization and not any(k.lower() == "authorization" for k in headers):
            headers["Authorization"] = client.authorization
            kwargs["headers"] = headers
        client._send_private_request(endpoint, *args, **kwargs)
        return client.last_json

    client.private_request = request


def bind_session(client):
    """Restore the SDK's complete in-memory session header without invoking login."""
    sid = client.sessionid
    if not isinstance(sid, str) or not sid:
        raise ValueError("session missing")
    uid = unquote(sid).split(":", 1)[0]
    auth = dict(client.authorization_data or {})
    if (not uid.isascii() or not uid.isdecimal() or client.user_id not in (None, int(uid))
            or str(auth.get("ds_user_id") or uid) != uid
            or auth.get("sessionid") not in (None, "", sid)):
        raise ValueError("session identity mismatch")
    auth.update(ds_user_id=uid, sessionid=sid)
    auth.setdefault("should_use_header_over_cookies", True)
    client.authorization_data = auth


def restore(endpoint):
    path, label = l.resolve_notification_session()
    fp = l._session_fingerprint(path)
    owner = l._account_fingerprint(path)
    settings = json.loads(path.read_text(encoding="utf8"))
    if endpoint == "push/register/" and l.missing_device_fields(settings):
        raise ValueError("missing persistent device identity")
    if settings.get("proxy"):
        raise ValueError("proxy disabled")
    client = l.Client(private_transport="requests", public_transport="requests")
    client.set_settings(settings)
    if fp != l._session_fingerprint(path) or owner != l._account_fingerprint(path):
        raise ValueError("session changed")
    bind_session(client)
    single_http(client, {endpoint})
    return client, dict(session_fingerprint=fp, account_fingerprint=owner, source_account_label=label)


def provision():
    path = l.AUTH_STATE_FILE
    with exclusive(path):
        if path.exists():
            raise FileExistsError("existing state requires review")
        client, state = restore("push/register/")
        def save(stage):
            state.update(stage=stage, updated=int(time.time()), registration_pending=True)
            if not l._write_auth_state(path, state):
                raise OSError("state not durable")
            print(stage, flush=True)

        save("mqtt_started")
        try:
            fb = client.fbns_connect(register=False)
            state["fbns_auth"] = fb.auth.to_settings()
            save("mqtt_authenticated")
            fb.subscribe(l.FBNSTopics.MESSAGE)
            save("token_requested")
            state["push_token"] = fb.register_token()
            if not state["push_token"]:
                raise RuntimeError("token unavailable")
            save("token_received")
            save("http_uncertain")
            response = fb.register_push_token(state["push_token"])
            if response.get("status") == "ok":
                save("awaiting_delivery")
            else:
                save("http_rejected")
                raise RuntimeError("registration not accepted")
        except Exception as exc:
            state["failure_stage"] = state["stage"]
            save("auth_rejected" if l.rejected(exc) else state["stage"])
            raise
        finally:
            with contextlib.suppress(Exception):
                client.fbns_disconnect()


def diagnose():
    result = {"instagrapi": version("instagrapi"), "session": "missing",
              "state_exists": l.AUTH_STATE_FILE.is_file()}
    try:
        path, label = l.resolve_notification_session()
        result["session"] = "unverified"
        settings = json.loads(path.read_text(encoding="utf8"))
        result["missing_device_fields"] = l.missing_device_fields(settings)
        result["device_saved"] = not result["missing_device_fields"]
        state = l._read_auth_state(l.AUTH_STATE_FILE, l._session_fingerprint(path),
                                   l._account_fingerprint(path), label)
        auth = state.get("fbns_auth") or {}
        result["mqtt_components"] = {k: bool(auth.get(k)) for k in ("device_id", "user_id", "password", "device_secret")}
        result.update(sessionid_present=True, compatible=bool(state),
                      push_token=bool(state.get("push_token")), fbns_auth=bool(state.get("fbns_auth")))
        for name in ("stage", "failure_stage"):
            if state.get(name) in {"mqtt_started", "mqtt_authenticated", "token_requested", "token_received",
                                   "http_uncertain", "http_rejected", "auth_rejected", "awaiting_delivery", "delivered"}:
                result[name] = state[name]
    except Exception as exc:
        result["issue"] = type(exc).__name__
    for path in (l.HEARTBEAT_FILE, l.HEARTBEAT_FILE.with_name("realtime.json")):
        with contextlib.suppress(OSError, ValueError, AttributeError):
            heartbeat = json.loads(path.read_text())
            metrics = heartbeat.get("details", {})
            result[path.stem] = {k: v for k, v in metrics.items()
                                 if k in ("last_ping", "last_event", "last_match", "reconnects", "http_status") and isinstance(v, int)}
            result[path.stem]["status"] = heartbeat.get("status") if heartbeat.get("status") in (
                "connected", "connecting", "degraded", "rejected", "sync_failed", "disconnected", "connection_failed"
            ) else "unknown"
            if metrics.get("reason") in ("session_missing", "session_unverified", "state_incompatible",
                                          "state_missing", "device_identity_missing", "provision_incomplete", "fbns_credentials_rejected",
                                          "push_registration_uncertain"):
                result[path.stem]["reason"] = metrics["reason"]
            result[path.stem]["connected"] = (heartbeat.get("status") == "connected" or
                                               metrics.get("connection") == "connected") and (
                time.time() - heartbeat.get("timestamp", 0) / 1000 < 60)
    result["telegram_configured"] = all(os.getenv(k, "").strip() for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"))
    for field, filename in (("drive_config", "/data/rclone.conf"), ("ytdlp_cookies", "/data/cookies/instagram.txt")):
        path = Path(filename)
        result[field] = path.is_file() and os.access(path, os.R_OK) and path.stat().st_size > 0
    print(json.dumps(result))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("diagnose", "provision"))
    args = parser.parse_args()
    try:
        diagnose() if args.action == "diagnose" else provision()
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
