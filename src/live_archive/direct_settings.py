"""Local pilot controls. Never store a message, URL or raw thread ID."""
import json
import os
import re
import time
from pathlib import Path

from live_archive.fbns_status import HEARTBEAT_PATH


def selection(targets, default_thread="", default_forward=False):
    path = os.getenv("DIRECT_SETTINGS_FILE")
    if not path:
        return default_thread, default_forward
    try:
        data = json.loads(Path(path).read_text(encoding="utf8"))
    except FileNotFoundError:
        return default_thread, default_forward
    except (OSError, ValueError):
        return "", False
    if not isinstance(data, dict) or list(targets) != [data.get("target")]:
        return "", False
    tag = data.get("tag")
    if not isinstance(tag, str) or not re.fullmatch("[a-f0-9]{20}", tag):
        return "", False
    return tag, data.get("forward") is True


def panel(targets):
    if not os.getenv("DIRECT_SETTINGS_FILE") or len(targets) != 1:
        return None
    tag, forward = selection(targets)
    result = dict(target=targets[0], tag=tag, forward=forward, online=False)
    try:
        heartbeat = json.loads(HEARTBEAT_PATH.with_name("realtime.json").read_text())
        info = heartbeat["details"]
        if (heartbeat["status"] != "connected" or not 0 <= time.time()-heartbeat["timestamp"]/1000 <= 60
                or info.get("control_target") != targets[0]):
            return result
        result.update(online=True, active=info.get("forward_enabled") is True)
        candidate = info.get("candidate")
        seen = info.get("candidate_at")
        if (isinstance(candidate, str) and re.fullmatch("[a-f0-9]{20}", candidate)
                and type(seen) is int and 0 <= time.time()-seen < 86400):
            result.update(candidate=candidate, seen=seen)
    except (KeyError, OSError, ValueError, TypeError, AttributeError):
        pass
    return result


def save(targets, body):
    from live_archive.dashboard_accounts import _write_json_atomic
    state = panel(targets)
    if not state or not isinstance(body, dict) or type(body.get("forward")) is not bool:
        raise ValueError
    enabled = body["forward"]
    tag = state.get("candidate") if enabled else ""
    if enabled and (not tag or body.get("tag") != tag or body.get("target") != targets[0]
                    or body.get("seen") != state.get("seen")):
        raise ValueError
    _write_json_atomic(Path(os.environ["DIRECT_SETTINGS_FILE"]),
                       dict(target=targets[0], tag=tag, forward=enabled))
