"""Only forward public target names and explicit broadcast IDs, never player URLs."""
import json
import re
from urllib.parse import parse_qs, urlsplit


def fields(value, depth=0):
    if depth > 8:
        return
    if isinstance(value, str) and value.startswith(("{", "[")):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (int, str)):
                yield key, str(item)
            yield from fields(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from fields(item, depth + 1)


def player(value):
    if not re.fullmatch(r"https://(?:www\.)?instagram\.com/[\w.]+/live/?(?:\?[^\s#]*)?", value, re.I):
        return None
    parts = urlsplit(value)
    ids = parse_qs(parts.query, keep_blank_values=True).get("broadcast_id", [])
    if ids and (len(ids) != 1 or not re.fullmatch("[0-9]{1,24}", ids[0])):
        return None
    return parts.path.split("/")[1].lower(), ids[0] if ids else None


def broadcast(value):
    ids = set()
    for key, item in fields(value):
        if key in ("broadcast_id", "live_broadcast_id"):
            ids.add(item)
        elif player(item):
            if player(item)[1]:
                ids.add(player(item)[1])
        elif key == "ig" and item.startswith("instagram://"):
            try:
                query = parse_qs(urlsplit(item).query, keep_blank_values=True)
            except ValueError:
                raise ValueError("invalid deep link") from None
            for name in ("live_broadcast_id", "broadcast_id"):
                ids.update(query.get(name, []))
    if not ids:
        return None
    if len(ids) != 1 or not re.fullmatch("[0-9]{1,24}", next(iter(ids))):
        raise ValueError("ambiguous broadcast")
    return ids.pop()


def match(payload, targets):
    values = list(fields(payload))
    links = {p[0] for _, item in values if (p := player(item.strip()))}
    kinds = {str(payload.get(k) or "").strip().lower() for k in ("c", "collapse_key", "collapseKey")}
    starts = {"live_broadcast", "live_broadcast_start", "live_broadcast_started",
              "ig_live_broadcast_start_notification_type"}
    if any("live_broadcast" in kind and kind not in starts for kind in kinds):
        return None
    if not kinds.intersection(starts) and not (links and any("channel" in k for k in kinds)):
        return None
    names = {v.lower().lstrip("@") for k, v in values if k in ("username", "owner_username")}
    if not names and not links:
        names = {word.lower() for k, v in values if k in ("title", "body", "message", "t", "m")
                 for word in re.findall(r"[\w.]+", v) if word.lower() in targets}
    found = links | names
    if len(found) == 1 and found <= set(targets):
        return found.pop()
