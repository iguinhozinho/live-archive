"""Opt-in single-account story check for the isolated Compose installation."""
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from live_archive import monitor as m
from live_archive.account_pool import AccountPool
from live_archive.config import LOG_DIR, TARGETS, RECORDING_LOCK_MAX_AGE_SECONDS
from live_archive.fbns_listener import delivery
from live_archive.fbns_listener.listener import SOCKET_PATH
from live_archive.fbns_listener.pilot import exclusive
from live_archive.operational_state import read_runtime_state, update_runtime_state

INTERVAL = 600


def identify(payload, uid):
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raise ValueError("unrecognized response")
    live = payload.get("broadcast")
    if not live:
        if "reel" not in payload and "broadcast" not in payload:
            raise ValueError("missing feed")
        return None
    owner = live.get("broadcast_owner") or live.get("owner") or {}
    if str(owner.get("pk") or owner.get("id") or uid) != uid:
        raise ValueError("owner mismatch")
    if str(live.get("broadcast_status", "active")).lower() in ("ended", "stopped", "post_live"):
        return None
    bid = live.get("broadcast_id") or live.get("id") or live.get("live_broadcast_id")
    if not bid:
        bid = Path(urlsplit(m._extract_live_identifier(live) or "").path).stem
    if not re.fullmatch("[0-9]{1,24}", str(bid)):
        raise ValueError("missing broadcast id")
    return str(bid)


def check(uid):
    accounts = m.load_instagram_accounts()
    captures = [a for a in accounts if a.enabled and a.role == "capture"]
    if len(captures) != 1:
        return "unavailable", "require_one_capture", None
    account = captures[0]
    if (not account.private_api_enabled or account.proxy or not account.session_file.is_file()
            or any(a.role == "notification_only" and a.session_file.resolve() == account.session_file.resolve()
                   for a in accounts)):
        return "unavailable", "capture_config", None
    pool = AccountPool(accounts)
    if pool._is_disabled(account) or pool._is_on_cooldown(account):
        return "unavailable", "account_paused", None
    endpoint = f"feed/user/{uid}/story/"
    stage = "restore"
    try:
        client = m._event_client(account, {endpoint})
        stage = "request"
        data = client.private_request(endpoint)
        stage = "response"
        if isinstance(data, dict) and (data.get("challenge") or data.get("checkpoint_url")):
            pool.mark_auth_failed(account, scope="all", reason="challenge")
            return "unavailable", "challenge", None
        if isinstance(data, dict) and data.get("status") != "ok":
            if data.get("message") in ("login_required", "challenge_required", "checkpoint_required"):
                reason = "auth_failed" if data["message"] == "login_required" else "challenge"
                pool.mark_auth_failed(account, scope="all", reason=reason)
                return "unavailable", reason, None
        bid = identify(data, uid)
    except Exception as exc:
        print(f"stage={stage} error={type(exc).__name__} http={m._http_status_code(exc)}", flush=True)
        if stage == "response" and isinstance(data, dict):
            print("feed fields:", [key for key in ("status", "broadcast", "reel", "user", "items")
                                  if key in data], "ok:", data.get("status") == "ok", flush=True)
        if m._is_rate_limit_error(exc):
            pool.mark_rate_limited(account)
            return "unavailable", "rate_limit", None
        if m._is_challenge_response(exc) or m._is_auth_rejection_error(exc):
            reason = "challenge" if m._is_challenge_response(exc) else "auth_failed"
            pool.mark_auth_failed(account, scope="all", reason=reason)
            return "unavailable", reason, None
        code = m._http_status_code(exc)
        if code and 400 <= code < 500:
            pool.mark_auth_failed(account, scope="all", reason="manual_review")
            return "unavailable", "http_rejected", None
        pool.mark_cooldown(account, 30, "story_inconclusive")
        return "unknown", "story_inconclusive", None
    status = "live" if bid else "offline"
    pool.record_check(account, status, "story_feed")
    return status, "story_feed", bid


def recording_active(state, target):
    if state.get("capture_status") != "starting" or state.get("capture_target") != target:
        return False
    age = time.time() - float(state.get("capture_started_at") or 0)
    return 0 <= age < RECORDING_LOCK_MAX_AGE_SECONDS and any(LOG_DIR.glob("recording_*.lock"))


def run():
    uid = os.environ["PILOT_TARGET_ID"]
    if len(TARGETS) != 1 or not re.fullmatch("[0-9]{1,24}", uid):
        raise SystemExit("Expected one target and its numeric ID")
    with exclusive(LOG_DIR / "protected_poll.json"):
        while True:
            state = read_runtime_state()
            if recording_active(state, TARGETS[0]):
                update_runtime_state(next_story_check=time.time() + 30, polling_mode="protected")
                time.sleep(30)
                continue
            remaining = max(state.get("next_story_check", 0),
                            state.get("last_round_at", 0) + INTERVAL) - time.time()
            if remaining > 0:
                time.sleep(remaining)
                continue
            update_runtime_state(next_story_check=time.time() + INTERVAL, polling_mode="protected")
            try:
                status, reason, bid = check(uid)
                if bid:
                    delivery.submit(SOCKET_PATH, dict(event="LIVE_START", target=TARGETS[0], live_identifier=bid))
            except Exception as exc:
                status, reason = "unavailable", "local_" + type(exc).__name__
            print(f"story_feed: {status} ({reason})", flush=True)
            update_runtime_state(last_round_at=time.time(), last_round_status=status, last_round_reason=reason,
                                 next_story_check=time.time() + INTERVAL)
            time.sleep(INTERVAL)


if __name__ == "__main__":
    run()
