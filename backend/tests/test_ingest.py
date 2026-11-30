import json

from conftest import telemetry
from robin import db
from robin.ingest import handle_message, session_id
from robin.mqtt_link import make_client


def test_valid_telemetry_is_stored_once(conn):
    payload = json.dumps(telemetry(1)).encode()
    assert handle_message(conn, "robin/r1/telemetry", payload, now=1000.0) == "telemetry"
    assert handle_message(conn, "robin/r1/telemetry", payload, now=1001.0) == "duplicate"
    assert conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 1


def test_same_seq_after_reboot_is_a_new_message(conn):
    handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(0, boot=1)).encode(), now=1.0)
    handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(0, boot=2)).encode(), now=2.0)
    assert conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 2


def test_broken_json_goes_to_rejects(conn):
    assert handle_message(conn, "robin/r1/telemetry", b"{not json", now=1.0) == "rejected"
    row = conn.execute("SELECT topic, reason FROM rejects").fetchone()
    assert row["topic"] == "robin/r1/telemetry"


def test_missing_field_and_out_of_range_are_rejected(conn):
    bad = telemetry(1)
    del bad["light"]
    assert handle_message(conn, "robin/r1/telemetry", json.dumps(bad).encode(), now=1.0) == "rejected"
    assert handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(2, light=5000)).encode(), now=1.0) == "rejected"
    assert handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(3, pir=7)).encode(), now=1.0) == "rejected"
    assert conn.execute("SELECT COUNT(*) FROM rejects").fetchone()[0] == 3


def test_event_time_is_corrected_for_queue_delay(conn):
    event = {"boot": 1, "eseq": 4, "ms": 5000, "age_ms": 3000, "type": "button", "value": "yes"}
    assert handle_message(conn, "robin/r1/event", json.dumps(event).encode(), now=100.0) == "event"
    assert handle_message(conn, "robin/r1/event", json.dumps(event).encode(), now=101.0) == "duplicate"
    row = conn.execute("SELECT ts, ts_event, value FROM events").fetchone()
    assert row["ts"] == 100.0 and row["ts_event"] == 97.0 and row["value"] == "yes"


def test_ingest_session_id_is_fixed_per_database(tmp_path):
    a = session_id(str(tmp_path / "robin.db"))
    assert a == session_id(str(tmp_path / "robin.db"))          # same database -> same session
    assert a != session_id(str(tmp_path / "demo.db"))           # the demo never steals it
    assert len(a) <= 23                                         # MQTT 3.1.1 safe client id length


def test_fixed_client_id_means_persistent_session(cfg):
    assert make_client(cfg, "ingest", client_id="robin-ingest-x")._clean_session is False
    assert make_client(cfg, "latency")._clean_session is True


def _robot_running_since(conn, offset=880.0, until=1060.0):
    """Telemetry of boot 1 every 2 s up to `until`: robot uptime ms = (laptop time - offset) * 1000,
    received with 0-0.6 s network delay."""
    ts, seq = 1000.0, 0
    while ts <= until:
        row = telemetry(seq, ms=int((ts - offset) * 1000))
        handle_message(conn, "robin/r1/telemetry", json.dumps(row).encode(), now=ts + (seq % 4) * 0.2)
        ts, seq = ts + 2.0, seq + 1


def test_press_held_by_the_broker_keeps_its_real_time(conn):
    # pressed at laptop time 1010 (robot uptime 130 s); ingest was down, so the broker held the
    # message and handed it over 5 minutes later. The robot sent it at once: age_ms only 200.
    _robot_running_since(conn)
    press = {"boot": 1, "eseq": 1, "ms": 130_000, "age_ms": 200, "type": "button", "value": "yes"}
    handle_message(conn, "robin/r1/event", json.dumps(press).encode(), now=1310.0)
    assert abs(conn.execute("SELECT ts_event FROM events").fetchone()[0] - 1010.0) < 1.0


def test_late_press_does_not_answer_a_later_checkin(conn):
    _robot_running_since(conn)
    press = {"boot": 1, "eseq": 1, "ms": 130_000, "age_ms": 200, "type": "button", "value": "yes"}
    handle_message(conn, "robin/r1/event", json.dumps(press).encode(), now=1310.0)
    assert db.button_events_since(conn, "r1", 1200.0) == []     # check-in asked at 1200: not answered


def test_live_press_with_network_delay_stays_on_time(conn):
    _robot_running_since(conn)
    press = {"boot": 1, "eseq": 1, "ms": 180_000, "age_ms": 0, "type": "button", "value": "no"}
    handle_message(conn, "robin/r1/event", json.dumps(press).encode(), now=1060.3)
    assert abs(conn.execute("SELECT ts_event FROM events").fetchone()[0] - 1060.0) < 1.0


def test_status_and_unknown_topics(conn):
    assert handle_message(conn, "robin/r1/status", b"offline", now=5.0) == "status"
    assert db.latest_status(conn, "r1")["value"] == "offline"
    assert handle_message(conn, "robin/r1/cmd", b"say 3", now=5.0) == "ignored"
    assert handle_message(conn, "something/else", b"x", now=5.0) == "rejected"
