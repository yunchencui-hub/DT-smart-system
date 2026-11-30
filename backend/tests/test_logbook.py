import csv
import json
import time

from conftest import telemetry
from robin import db
from robin.ingest import handle_message
from robin.logbook import CSV_HEADER, Logbook, hour_stats, hour_verdict

T0 = time.mktime((2026, 11, 9, 8, 0, 0, 0, 0, -1))   # 09 Nov 2026 08:00 local time


def test_stored_readings_go_to_a_csv_per_day(conn, tmp_path):
    book = Logbook(tmp_path / "book")
    books = lambda device: book  # noqa: E731
    handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(1, high_ms=1000, light=1023)).encode(),
                   now=T0, logbooks=books)
    handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(1)).encode(), now=T0 + 1, logbooks=books)  # dup
    handle_message(conn, "robin/r1/telemetry", json.dumps(telemetry(2)).encode(), now=T0 + 86400, logbooks=books)
    with (tmp_path / "book" / "2026-11-09.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert list(rows[0]) == CSV_HEADER
    assert len(rows) == 1                                   # the duplicate is not written twice
    assert rows[0]["local_time"] == "2026-11-09 08:00:00"
    assert rows[0]["motion_pct"] == "50.0"                  # 1000 ms HIGH of 20 x 100 ms
    assert rows[0]["light_pct"] == "100.0"
    assert (tmp_path / "book" / "2026-11-10.csv").exists()  # next day, new file


def test_events_status_and_rejects_are_noted(conn, tmp_path):
    book = Logbook(tmp_path)
    books = lambda device: book  # noqa: E731
    event = {"boot": 1, "eseq": 1, "ms": 5000, "type": "button", "value": "yes"}
    handle_message(conn, "robin/r1/event", json.dumps(event).encode(), now=T0, logbooks=books)
    handle_message(conn, "robin/r1/status", b"offline", now=T0 + 5, logbooks=books)
    handle_message(conn, "robin/r1/telemetry", b"{broken", now=T0 + 9, logbooks=books)
    text = (tmp_path / "logbook.txt").read_text(encoding="utf-8")
    assert "2026-11-09 08:00:00  button yes" in text
    assert "2026-11-09 08:00:05  ROBOT OFFLINE" in text
    assert "REJECTED telemetry" in text


def test_a_locked_file_keeps_lines_until_it_is_free(tmp_path):
    book = Logbook(tmp_path)
    blocker = tmp_path / "logbook.txt"
    blocker.mkdir()                     # a folder with the file's name: opening it fails, like an Excel lock
    book.note("first", T0)
    blocker.rmdir()
    book.note("second", T0 + 1)
    lines = (tmp_path / "logbook.txt").read_text(encoding="utf-8").splitlines()
    assert [line.split("  ", 1)[1] for line in lines] == ["first", "second"]


def test_hour_line_summarises_the_database(conn, tmp_path):
    for seq in range(1800):             # a full hour, one message every 2 s, PIR HIGH 10 % of the time
        db.insert_telemetry(conn, "r1", T0 + seq * 2, telemetry(seq, high_ms=200, light=512))
    db.insert_event(conn, "r1", T0 + 60, {"boot": 1, "eseq": 1, "type": "button", "value": "no"})
    db.log_action(conn, "r1", "reminder", "{}", ts=T0 + 30)
    stats = Logbook(tmp_path).hour(conn, "r1", T0, T0 + 3600)
    assert stats["messages"] == 1800 and stats["loss_pct"] == 0.0
    assert stats["motion_pct"] == 10.0 and stats["coverage_pct"] == 100.0
    line = (tmp_path / "logbook.txt").read_text(encoding="utf-8")
    assert line.startswith("2026-11-09 08:00-09:00  HOUR")
    assert "lost 0.0%" in line and "buttons nox1" in line and "actions reminderx1" in line


def test_an_empty_hour_is_written_too(conn, tmp_path):
    Logbook(tmp_path).hour(conn, "r1", T0, T0 + 3600)
    assert "no data" in (tmp_path / "logbook.txt").read_text(encoding="utf-8")


def test_verdict_is_ok_or_check(conn):
    for stats in (hour_stats(conn, "r1", T0, T0 + 3600), {"messages": 0}):
        assert hour_verdict(stats).split(":")[0] in ("OK", "CHECK")


def test_unplug_and_replug_are_written_down(conn, tmp_path):
    book = Logbook(tmp_path)
    books = lambda device: book  # noqa: E731
    send = lambda topic, body, at: handle_message(conn, f"robin/r1/{topic}", body, now=at, logbooks=books)  # noqa: E731
    send("telemetry", json.dumps(telemetry(1)).encode(), T0)
    send("telemetry", json.dumps(telemetry(2)).encode(), T0 + 2)
    send("status", b"offline", T0 + 20)                                     # USB pulled out
    # plugged in again: first reading at robot uptime 4 s (matches the boot event's own clock below,
    # which ingest now uses to date events)
    send("telemetry", json.dumps(telemetry(0, boot=9, ms=4000)).encode(), T0 + 300)
    send("event", json.dumps({"boot": 9, "eseq": 0, "ms": 3000, "age_ms": 2000, "type": "boot",
                              "value": "1.0.1"}).encode(), T0 + 301)
    send("status", b"online", T0 + 301)
    lines = (tmp_path / "logbook.txt").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("2026-11-09 08:00:20  ROBOT OFFLINE")
    assert lines[1].startswith("2026-11-09 08:05:00  GAP") and "4 min 58 s (08:00:02 -> 08:05:00)" in lines[1]
    assert lines[2].startswith("2026-11-09 08:04:59  ROBOT STARTED") and "1.0.1" in lines[2]
    assert lines[3].startswith("2026-11-09 08:05:01  ROBOT ONLINE")


def test_verdict_names_what_is_wrong():
    good = {"messages": 1800, "reboots": 0, "loss_pct": 0.0, "coverage_pct": 100.0, "interval_max_s": 2.4,
            "offline_msgs": 0, "rssi_median_dbm": -60.0}
    assert hour_verdict(good) == "OK"
    assert hour_verdict({"messages": 0}) == "CHECK: no data"
    bad = hour_verdict({**good, "reboots": 1, "coverage_pct": 40.0, "interval_max_s": 1500.0})
    assert bad.startswith("CHECK: robot restarted 1x") and "40.0%" in bad and "1500 s" in bad
