"""Local durable outbox shared by the listener and the Unix socket consumer."""
import json
import re
import socket
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


def key(event):
    target = event["target"]
    bid = event.get("live_identifier")
    if event.get("event") != "LIVE_START" or not re.fullmatch(r"[a-zA-Z0-9_.]{1,30}", target):
        raise ValueError("invalid event")
    identity = bid if bid is not None else event["signal"]
    if not re.fullmatch("[0-9]{1,24}" if bid is not None else "[a-f0-9]{64}", identity):
        raise ValueError("invalid identity")
    return target.lower() + ":" + identity


@contextmanager
def db(path):
    with closing(sqlite3.connect(Path(path).with_name("signals.sqlite"))) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS signals (id TEXT PRIMARY KEY, body TEXT, sent INTEGER)")
        yield conn


def submit(path, event):
    with db(path) as conn:
        conn.execute("INSERT OR IGNORE INTO signals VALUES (?, ?, NULL)", (key(event), json.dumps(event)))
    flush(path)


def flush(path):
    with db(path) as conn:
        pending = conn.execute("SELECT body FROM signals WHERE sent IS NULL LIMIT 32").fetchall()
    for (body,) in pending:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(path))
            client.sendall((body + "\n").encode())
            if client.recv(1) != b"1":
                raise ConnectionError("missing queue receipt")


def accept(path, event, enqueue):
    identity = key(event)
    with db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT sent FROM signals WHERE id=?", (identity,)).fetchone()
        if not row or row[0] is None:
            enqueue(event["target"], live_identifier=event.get("live_identifier"), trigger_source="fbns")
            conn.execute("INSERT OR REPLACE INTO signals VALUES (?, NULL, ?)", (identity, int(time.time())))
