"""Ingestion component: MQTT stream -> validate -> SQLite. Plus the weather API poller.

Every message is checked before it is stored. Bad messages are not thrown away silently:
they go to the `rejects` table so you can count them in your tests.
Everything stored is also written to the plain-text logbook (data/logbook/<device>/, see logbook.py).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path

from . import db, weather
from .config import resolve
from .logbook import Logbook
from .mqtt_link import connect, make_client

log = logging.getLogger(__name__)


def session_id(db_path: str) -> str:
    """Fixed MQTT client id for ingest, one per database. The broker keeps a persistent session per
    client id, so the same database always gets back the button presses that waited for it, and a
    second `robin run` on ANOTHER database (the demo) never takes over the real collector's session."""
    digest = hashlib.sha1(str(Path(db_path).resolve()).lower().encode()).hexdigest()[:8]
    return f"robin-ingest-{digest}"


def handle_message(conn, topic: str, payload: bytes, now: float | None = None, logbooks=None) -> str:
    """Stores one MQTT message. Returns what happened (useful for tests and logging).
    logbooks: optional function device -> Logbook; stored messages are then also written as text."""
    now = time.time() if now is None else now
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "robin":
        db.insert_reject(conn, now, topic, payload.decode(errors="replace"), "unexpected topic")
        return "rejected"
    _, device, kind = parts
    text = payload.decode(errors="replace")

    book = logbooks(device) if logbooks else None
    if kind == "status":
        db.insert_status(conn, device, now, text.strip())
        if book:
            book.status(text.strip(), now)
        return "status"
    if kind not in ("telemetry", "event"):
        return "ignored"  # cmd / pong are not ours to store
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise db.ValidationError("not a JSON object")
        stored = (db.insert_telemetry if kind == "telemetry" else db.insert_event)(conn, device, now, data)
        if stored and book:
            if kind == "telemetry":
                book.telemetry(now, data)
            else:
                book.event(str(data["type"]), str(data.get("value", "")), db.event_time(conn, device, now, data))
        return kind if stored else "duplicate"
    except (json.JSONDecodeError, db.ValidationError) as exc:
        db.insert_reject(conn, now, topic, text, str(exc))
        log.warning("rejected %s: %s", topic, exc)
        if book:
            book.note(f"REJECTED {kind} message: {exc}", now)
        return "rejected"


def run(cfg: dict, stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    db_path = str(resolve(cfg, cfg["database"]))
    conn = db.connect(db_path)
    counts: dict[str, int] = {}
    books: dict[str, Logbook] = {}

    def logbooks(device: str) -> Logbook:
        if device not in books:
            books[device] = Logbook.for_device(cfg, device)
        return books[device]

    main_book = logbooks(cfg["device_id"])
    main_book.note(f"=== laptop program started (ingest, device {cfg['device_id']}) ===")
    hour_start = time.time() // 3600 * 3600     # the first hour line covers the hour we started in

    def on_connect(client, userdata, flags, reason_code, properties):
        # session_present: the broker still had our session, so events that waited for us follow now
        resumed = "resumed session, waiting events follow" if flags.session_present else "new session"
        log.info("ingest connected (%s, %s), subscribing to robin/+/#", reason_code, resumed)
        # telemetry QoS 0: not kept while we are away (the next reading comes 2 s later anyway);
        # events + status QoS 1: kept by the broker in our persistent session
        client.subscribe([("robin/+/telemetry", 0), ("robin/+/event", 1), ("robin/+/status", 1)])

    def on_message(client, userdata, msg):
        result = handle_message(conn, msg.topic, msg.payload, logbooks=logbooks)
        counts[result] = counts.get(result, 0) + 1
        if result == "event":
            log.info("event %s", msg.payload.decode(errors="replace"))
        elif result == "status":
            log.info("status %s: %s", msg.topic, msg.payload.decode(errors="replace"))

    client = make_client(cfg, "ingest", client_id=session_id(db_path))
    client.on_connect = on_connect
    client.on_message = on_message
    connect(client, cfg)
    if cfg["weather"].get("enabled", False):
        weather.start_polling(cfg, db_path, stop)
    client.loop_start()
    log.info("ingest running, database %s, logbook %s", db_path, main_book.folder)
    try:
        while not stop.wait(60):
            log.info("ingest last minute: %s", counts or "nothing received")
            counts.clear()
            while time.time() >= hour_start + 3600:     # an hour is complete: write its line
                try:
                    main_book.hour(conn, cfg["device_id"], hour_start, hour_start + 3600)
                except Exception:                       # the logbook must never stop data collection
                    log.exception("logbook hour line failed")
                hour_start += 3600
    finally:
        main_book.note("=== laptop program stopped ===")
        client.loop_stop()
        client.disconnect()
