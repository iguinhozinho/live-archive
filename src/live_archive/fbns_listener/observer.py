"""Direct observer. Dispatch disabled unless explicitly enabled for an approved thread."""
import argparse
import contextlib
import hashlib
import json
import logging
import os
import re
import time

from live_archive.fbns_listener import listener as l, signals
from live_archive.fbns_listener.pilot import exclusive, restore
from live_archive.direct_settings import selection


def describe(event, payload, allowed, targets):
    pairs = list(signals.fields(payload))
    ids = {v for k, v in pairs if k in ("thread_id", "thread_fbid") and v.isdecimal()}
    for k, value in pairs:
        if k == "path" and (m := re.search(r"/threads/([0-9]+)(?:/|$)", value)):
            ids.add(m[1])
    thread = ids.pop() if len(ids) == 1 else ""
    tag = hashlib.sha256(thread.encode()).hexdigest()[:20] if thread else None
    accepted = bool(thread and allowed and allowed in (thread, tag))
    keys = {k for k, _ in pairs}
    kinds = {"text", "link", "media_share", "live_share", "reel_share", "attachment", "clip", "xma_live"}
    types = {v for k, v in pairs if k == "item_type" and v in kinds}
    links = [signals.player(x) for _, v in pairs for x in re.findall(r'https://[^\s"<>]+', v)]
    matches = [p for p in links if p and p[0] in targets]
    try:
        bid = signals.broadcast(payload)
    except ValueError:
        bid = None
        matches = []
    owner = any(v.lower() in targets for k, v in pairs if k in ("owner_username", "broadcast_owner_username"))
    return dict(event=event, thread_tag=tag, authorized=accepted, types=sorted(types | (keys & kinds)),
                has_item_id=bool(keys & {"item_id", "message_id"}), has_owner_id="owner_id" in keys,
                has_broadcast_id=bool(bid), player=bool(matches),
                target=bool(accepted and (matches or (owner and bid))))


def channel_signal(payload, allowed, targets, now, event="message"):
    """Only fresh, newly added items with a single explicit live identity."""
    if not isinstance(payload, dict):
        return None
    msg = payload.get("message") if event == "message" else payload
    if not isinstance(msg, dict) or msg.get("op") != "add" or not allowed:
        return None
    path = re.fullmatch(r"/direct_v2/(?:inbox/)?threads/([0-9]+)/items/([0-9]+)",
                        str(msg.get("path")))
    if not path or str(msg.get("item_id")) != path[2]:
        return None
    row = describe("message", payload, allowed, targets)
    if not row["authorized"] or not row["player"]:
        return None
    timestamp = str(msg.get("timestamp", ""))
    if not re.fullmatch("[0-9]{10}(?:[0-9]{3}){0,2}", timestamp):
        return None
    if not -10 <= now - int(timestamp) / 10 ** (len(timestamp) - 10) <= 120:
        return None
    pairs = list(signals.fields(msg))
    if any(k in ("broadcast_status", "live_status") and v.lower() not in ("active", "live")
           for k, v in pairs):
        return None
    links = {p for _, value in pairs for x in re.findall(r'https://[^\s"<>]+', value)
             if (p := signals.player(x))}
    if len(links) != 1:
        return None
    owner, bid = links.pop()
    try:
        explicit = signals.broadcast(msg)
    except ValueError:
        return None
    if not bid or owner not in targets or explicit not in (None, bid):
        return None
    return dict(event="LIVE_START", target=owner, live_identifier=bid)


def observe(client, allowed, attempts=None, *, forward=False):
    cursor = {}
    metrics = {"reconnects": 0}
    if forward:
        metrics["forward_enabled"] = True
    status = l.HEARTBEAT_FILE.with_name("realtime.json")

    def report(state):
        if os.getenv("DIRECT_SETTINGS_FILE") and len(l.TARGETS) == 1:
            metrics["control_target"] = l.TARGETS[0]
            metrics["forward_enabled"] = selection(l.TARGETS, allowed, forward)[1]
        l._write_auth_state(status, dict(status=state, details=metrics, timestamp=int(time.time()*1000)))

    def handle(event, payload):
        if isinstance(payload, dict):
            if event == "iris_sub_response" and (payload.get("error") or payload.get("error_code")):
                raise PermissionError("subscription rejected")
            if cursor and isinstance(payload.get("seq_id"), int):
                cursor["seq_id"] = max(int(cursor["seq_id"]), payload["seq_id"])
        if event == "iris_sub_response":
            print('{"iris":"response_received"}', flush=True)
            return
        thread, enabled = selection(l.TARGETS, allowed, forward)
        row = describe(event, payload, thread, l.TARGETS)
        metrics["last_event"] = int(time.time())
        if row["target"]:
            metrics["last_match"] = metrics["last_event"]
        print(json.dumps(row), flush=True)
        if event in ("message", "thread_update") and row["thread_tag"] and row["player"]:
            if channel_signal(payload, row["thread_tag"], l.TARGETS, metrics["last_event"], event):
                metrics.update(candidate=row["thread_tag"], candidate_at=metrics["last_event"])
        if enabled and event in ("message", "thread_update"):
            signal = channel_signal(payload, thread, l.TARGETS, metrics["last_event"], event)
            if signal:
                from live_archive.fbns_listener import delivery
                try:
                    delivery.submit(l.SOCKET_PATH, signal)
                except Exception as exc:
                    print(json.dumps({"delivery_error": type(exc).__name__}), flush=True)

    attempt = 0
    while attempts is None or attempt < attempts:
        metrics["reconnects"] = attempt
        syncing = False
        try:
            report("connecting")
            for name in ("message", "thread_update", "iris", "direct", "iris_sub_response"):
                client.realtime_on(name, lambda payload, event=name: handle(event, payload))
            client.realtime.transport.timeout = 9
            rt = client.realtime_connect()
            if not cursor:
                syncing = True
                cursor.update(rt.direct_subscribe(amount=1))
                syncing = False
            else:
                rt.iris_subscribe(**cursor)
            print('{"mqtt":"connected","delivery":"unverified"}', flush=True)
            last_ping = time.monotonic()
            while True:
                report("connected")
                try:
                    client.realtime_read_once()
                except TimeoutError:
                    pass
                if time.monotonic() - last_ping >= 9:
                    if not client.realtime_ping():
                        raise ConnectionError("missing ping response")
                    last_ping = time.monotonic()
                    metrics["last_ping"] = int(time.time())
        except Exception as exc:
            terminal = l.rejected(exc) or isinstance(exc, PermissionError)
            stage = "rejected" if terminal else "sync_failed" if syncing else "disconnected"
            response = getattr(exc, "response", None)
            if response is None and syncing:
                response = getattr(client, "last_response", None)
            code = getattr(response, "status_code", None)
            if isinstance(code, int) and 100 <= code <= 599:
                metrics["http_status"] = code
            print(json.dumps({"stage": stage, "http_status": metrics.get("http_status")}), flush=True)
            report(stage)
            if terminal or syncing or not isinstance(exc, (OSError, EOFError)):
                raise
        finally:
            with contextlib.suppress(Exception):
                client.realtime_disconnect()
            client.realtime = None
        delay = min(300, 10 * 2 ** min(attempt, 5))
        attempt += 1
        time.sleep(delay)


def options(argv, env, targets):
    parser = argparse.ArgumentParser()
    parser.add_argument("--thread", default=env.get("REALTIME_THREAD", "").strip())
    parser.add_argument('--once', action='store_true')
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--forward-live", action=argparse.BooleanOptionalAction)
    args = parser.parse_args(argv)
    configured = env.get("REALTIME_FORWARD_LIVE", "false").strip().lower()
    if configured not in ("true", "false"):
        parser.error("REALTIME_FORWARD_LIVE must be true or false")
    if args.forward_live is None:
        args.forward_live = configured == "true" and args.thread == env.get("REALTIME_THREAD", "").strip()
    if args.thread and not re.fullmatch(r"[0-9a-f]{20}|[0-9]{1,64}", args.thread):
        parser.error("Expected a numeric thread ID or a 20-character thread tag")
    if args.forward_live and not args.thread:
        parser.error("Forwarding requires a verified REALTIME_THREAD")
    if len(targets) != 1 or not re.fullmatch(r"[a-z0-9_.]{1,30}", targets[0]):
        parser.error("Set PILOT_TARGET to one lowercase username without @")
    return args


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    args = options(None, os.environ, l.TARGETS)
    if args.check:
        print(json.dumps(dict(thread_configured=bool(args.thread), forwarding=args.forward_live,
                              network_checked=False)))
        raise SystemExit(0)
    try:
        with exclusive(l.HEARTBEAT_FILE.with_name("realtime.json")):
            client, _ = restore("direct_v2/inbox/")
            observe(client, args.thread, 1 if args.once else None, forward=args.forward_live)
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
