"""Opt-in single-account story check for the isolated Compose installation."""
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from instagrapi import config as ig_config

from live_archive import monitor as m
from live_archive.account_pool import AccountPool
from live_archive.config import LOG_DIR, TARGETS, RECORDING_LOCK_MAX_AGE_SECONDS
from live_archive.fbns_listener import delivery
from live_archive.fbns_listener.listener import SOCKET_PATH
from live_archive.fbns_listener.pilot import exclusive
from live_archive.fbns_status import read_fbns_health
from live_archive.notifier import send_message
from live_archive.operational_state import read_runtime_state, update_runtime_state

INTERVAL = 600


def identify(payload, uid):
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raise ValueError("unrecognized response")
    if not any(key in payload for key in ("broadcast", "broadcasts", "reel")):
        raise ValueError("missing feed")
    group = payload.get("broadcasts", [])
    if isinstance(group, dict):
        group = [group] if "broadcast_status" in group else list(group.values())
    if not isinstance(group, list):
        raise ValueError("invalid broadcasts")
    candidates = set()
    if payload.get("broadcast") is not None:
        bid = _active_id(payload["broadcast"], uid)
        if bid:
            candidates.add(bid)
    for item in group:
        bid = _active_id(item, uid, grouped=True)
        if bid:
            candidates.add(bid)
    if len(candidates) > 1:
        raise ValueError("conflicting broadcasts")
    return next(iter(candidates), None)


def _active_id(live, uid, grouped=False):
    if not isinstance(live, dict):
        raise ValueError("invalid broadcast")
    status = str(live.get("broadcast_status", "" if grouped else "active")).lower()
    if status in ("ended", "stopped", "post_live", "replay", "preview", "inactive"):
        return None
    owner = live.get("broadcast_owner") or live.get("owner") or {}
    owner_id = owner.get("pk") or owner.get("id") or live.get("broadcast_owner_id")
    if grouped and owner_id and str(owner_id) != uid:
        return None
    if (grouped or owner_id is not None) and str(owner_id) != uid:
        raise ValueError("owner mismatch")
    if status not in ("active", "live"):
        raise ValueError("unknown broadcast status")
    bid = live.get("broadcast_id") or live.get("id") or live.get("live_broadcast_id")
    if not bid:
        for key in ("dash_abr_playback_url", "dash_playback_url", "dash_live_predictive_playback_url"):
            path = Path(urlsplit(live.get(key) or "").path)
            if path.suffix == ".mpd" and path.stem.isdecimal():
                bid = path.stem
                break
    if not re.fullmatch("[0-9]{1,24}", str(bid)):
        raise ValueError("missing broadcast id")
    return str(bid)


def _feed_rejection(data):
    if not isinstance(data, dict):
        return None
    codes = {str(data.get(k, "")).strip().lower() for k in ("message", "error_type")}
    if data.get("challenge") or data.get("checkpoint_url") or data.get("two_factor_required") or codes & {
        "challenge_required", "checkpoint_required", "two_factor_required", "feedback_required"
    }:
        return "challenge"
    if codes & {"login_required", "user_has_logged_out"}:
        return "auth_failed"
    if codes & {"rate_limit_error", "rate_limit", "please_wait_few_minutes", "too_many_requests"}:
        return "rate_limit"
    return None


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
        data = client.private_request(endpoint, params={
            "supported_capabilities_new": json.dumps(ig_config.SUPPORTED_CAPABILITIES)
        })
        stage = "response"
        if _feed_rejection(data) or (isinstance(data, dict) and "error_title" in data):
            raise ValueError("feed rejected")
        bid = identify(data, uid)
    except Exception as exc:
        print(f"stage={stage} error={type(exc).__name__} http={m._http_status_code(exc)}", flush=True)
        if stage == "response" and isinstance(data, dict):
            print("feed fields:", [key for key in ("status", "broadcast", "broadcasts", "reel", "user", "items")
                                  if key in data], "ok:", data.get("status") == "ok", flush=True)
        # The SDK stores JSON before raising ClientError, even on HTTP 200.
        body = data if stage == "response" else getattr(client, "last_json", None) if stage == "request" else None
        reason = _feed_rejection(body)
        if reason in ("auth_failed", "challenge"):
            pool.mark_auth_failed(account, scope="all", reason=reason)
            return "unavailable", reason, None
        if reason == "rate_limit" or m._is_rate_limit_error(exc):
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
        reason = "story_inconclusive"
        if isinstance(body, dict) and (body.get("status") == "fail" or "error_title" in body):
            reason = "story_api_error"
        pool.mark_cooldown(account, 30, reason)
        return "unknown", reason, None
    status = "live" if bid else "offline"
    pool.record_check(account, status, "story_feed")
    return status, "story_feed", bid


def notify_coverage(status):
    # The experimental Direct observer cannot trigger a recording.
    try:
        polling = status in ("offline", "live")
        blind = not polling and not read_fbns_health()["active"]
        if read_runtime_state().get("protected_blind", False) == blind:
            return
        if blind:
            message = ("Detecção indisponível: a consulta não confirmou o estado da live "
                       "e o push não está ativo. Uma transmissão pode passar despercebida.")
        elif polling:
            message = "A consulta de lives voltou a responder. Isso não confirma uma gravação."
        else:
            message = "O recebimento de avisos por push voltou a ficar ativo."
        if send_message(message, max_retries=1):
            update_runtime_state(protected_blind=blind)
    except Exception as exc:
        print(f"coverage_alert_error={type(exc).__name__}", flush=True)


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
            notify_coverage(status)
            time.sleep(INTERVAL)


if __name__ == "__main__":
    run()
