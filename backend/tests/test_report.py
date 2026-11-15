import time

from conftest import telemetry
from robin import db, tools


def _ts(text):
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


def test_report_reads_a_fixed_night_the_next_day(cfg, conn):
    """TEST-04 is read out the morning after: --since/--until pick exactly that night."""
    start = _ts("2026-11-20 23:00")
    for i in range(50):                                   # 100 s of the night, one message per 2 s
        db.insert_telemetry(conn, cfg["device_id"], start + 2 * i, telemetry(i + 1))
    for i in range(10):                                   # the next afternoon: must be left out
        db.insert_telemetry(conn, cfg["device_id"], _ts("2026-11-21 14:00") + 2 * i, telemetry(100 + i))
    db.insert_reject(conn, start + 10, "robin/x/telemetry", "garbage", "not JSON")
    db.insert_reject(conn, _ts("2026-11-21 14:00"), "robin/x/telemetry", "garbage", "not JSON")
    conn.commit()

    result = tools.report(cfg, since_text="2026-11-20 23:00", until_text="2026-11-21 06:30")

    assert result["messages"] == 50
    assert result["rejected_messages"] == 1


def test_report_without_a_period_still_means_the_last_hours(cfg, conn):
    now = time.time()
    db.insert_telemetry(conn, cfg["device_id"], now - 60, telemetry(1))
    db.insert_telemetry(conn, cfg["device_id"], now - 3 * 3600, telemetry(2))
    conn.commit()
    assert tools.report(cfg, hours=1)["messages"] == 1
