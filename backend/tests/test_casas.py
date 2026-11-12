"""CASAS open-dataset converter: a hand-made night in the Aruba line format."""
import sqlite3

import numpy as np
import pytest

from robin import casas
from robin.processing import local_hour

NIGHT = """\
2010-11-10 02:59:58.000001 T001 21.5
2010-11-10 03:00:00.000000 M001 ON Bed_to_Toilet begin
2010-11-10 03:00:01.500000 M001 OFF
2010-11-10 03:00:03.000000 M004 ON
2010-11-10 03:00:04.000000 M005 ON
2010-11-10 03:00:05.000000 M004 OFF
2010-11-10 03:00:06.000000 M005 OFF
this line is broken
2010-11-10 03:05:00 M005\tONc
2010-11-10 03:05:01.000000 M005 OFF
2010-11-10 03:05:02.000000 M004 ON
2010-11-10 03:05:03.000000 M004 OFF Bed_to_Toilet end
2010-11-10 03:30:00.000000 M002 ON
2010-11-10 03:30:01.000000 M002 OFF
2010-11-10 04:00:00.000000 M004 ON
2010-11-10 04:10:00.000000 M004 OFF
2010-11-10 04:20:00.000000 T001 21.0
"""


@pytest.fixture
def night_file(tmp_path):
    path = tmp_path / "data"
    path.write_text(NIGHT, encoding="utf-8")
    return path


def rows(db_path, device="casas-test"):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    out = conn.execute("SELECT * FROM telemetry WHERE device=? ORDER BY seq", (device,)).fetchall()
    conn.close()
    return out


def test_parse_reads_typos_tabs_and_counts_broken_lines(night_file):
    parsed = casas.parse(night_file)
    assert parsed.unreadable == 1
    assert casas.motion_value("ONc") == "ON" and casas.motion_value("OFF") == "OFF"
    assert casas.motion_value("21.5") is None
    assert casas.episodes(parsed.events, "Bed_to_Toilet") == [
        (casas.wall_seconds("2010-11-10", "03:00:00"), casas.wall_seconds("2010-11-10", "03:05:03"))]


def test_route_table_puts_toilet_route_sensors_first(night_file):
    table, n_eps = casas.route_table(casas.parse(night_file).events)
    assert n_eps == 1
    top = [r[0] for r in table[:3]]
    assert set(top) == {"M001", "M004", "M005"}
    assert "M002" not in top            # moved at 03:30, outside the episode


def test_rows_every_2_s_with_edges_matching_on_messages(night_file, tmp_path):
    out = tmp_path / "open.db"
    result = casas.convert(night_file, ["M004", "M005"], out, "casas-test")
    r = rows(out)
    ts = np.array([x["ts"] for x in r])
    assert len(r) == result["rows"] == result["expected_rows"]
    assert np.allclose(np.diff(ts), 2.0)                     # no duplicated or missing timestamps
    assert sum(x["edges"] for x in r) == result["route_on_messages"] == 5
    assert all(x["light"] == 0 and x["n"] == 20 and x["rssi"] is None for x in r)
    assert all(0 <= x["high_ms"] <= 2000 for x in r)


def test_local_clock_shows_casas_wall_clock(night_file, tmp_path):
    out = tmp_path / "open.db"
    casas.convert(night_file, ["M004", "M005"], out, "casas-test")
    moving = [x for x in rows(out) if x["edges"]]
    first = moving[0]
    assert int(local_hour(first["ts"])) == 3                   # 03:00 in CASAS = 03:00 for processing
    assert casas.describe(first["ts"]).startswith("2010-11-10 03:00:0")


def test_toilet_trip_is_burst_quiet_burst(night_file, tmp_path):
    out = tmp_path / "open.db"
    casas.convert(night_file, ["M004", "M005"], out, "casas-test")
    r = rows(out)
    t = lambda clock: casas.ts_for_wall(casas.wall_seconds("2010-11-10", clock))
    window = lambda a, b: [x for x in r if t(a) < x["ts"] <= t(b)]
    assert sum(x["edges"] for x in window("03:00:00", "03:00:10")) == 2      # going
    assert sum(x["high_ms"] for x in window("03:00:00", "03:00:10")) == 3000  # M004 3-5 OR M005 4-6
    assert sum(x["edges"] + x["high_ms"] for x in window("03:01:00", "03:04:58")) == 0  # quiet
    assert sum(x["edges"] for x in window("03:04:58", "03:05:10")) == 2      # coming back


def test_sensor_stuck_on_is_cut_at_max_on(night_file, tmp_path):
    out = tmp_path / "open.db"
    result = casas.convert(night_file, ["M004", "M005"], out, "casas-test")
    assert result["on_periods_cut_at_max"] == 1                # M004 ON 04:00-04:10
    t = lambda clock: casas.ts_for_wall(casas.wall_seconds("2010-11-10", clock))
    high = sum(x["high_ms"] for x in rows(out) if t("04:00:00") < x["ts"] <= t("04:15:00"))
    assert high == casas.MAX_ON_S * 1000


def test_open_data_has_its_own_file_and_source_row(night_file, tmp_path):
    out = tmp_path / "open.db"
    casas.convert(night_file, ["M004"], out, "casas-test")
    conn = sqlite3.connect(out)
    assert conn.execute("SELECT DISTINCT device FROM telemetry").fetchall() == [("casas-test",)]
    assert conn.execute("SELECT light_measured, sensors FROM source").fetchone() == (0, "M004")
    conn.close()
    with pytest.raises(ValueError, match="already has"):
        casas.convert(night_file, ["M004"], out, "casas-test")


def test_unknown_sensor_and_no_sensor_are_refused(night_file, tmp_path):
    with pytest.raises(ValueError, match="not in the file"):
        casas.convert(night_file, ["M999"], tmp_path / "a.db", "casas-test")
    with pytest.raises(ValueError, match="give the route sensors"):
        casas.convert(night_file, [""], tmp_path / "b.db", "casas-test")


def test_us_clock_change_hour_read_twice_gives_no_duplicate_rows(tmp_path):
    # 7 Nov 2010: US clocks went back, so CASAS wrote 01:00-02:00 twice (times jump backwards)
    text = ("2010-11-07 00:59:00.0 M004 ON\n2010-11-07 00:59:01.0 M004 OFF\n"
            "2010-11-07 01:30:00.0 M004 ON\n2010-11-07 01:30:01.0 M004 OFF\n"
            "2010-11-07 01:10:00.0 M004 ON\n2010-11-07 01:10:01.0 M004 OFF\n"
            "2010-11-07 02:30:00.0 M004 ON\n2010-11-07 02:30:01.0 M004 OFF\n")
    path = tmp_path / "dst"
    path.write_text(text, encoding="utf-8")
    out = tmp_path / "dst.db"
    result = casas.convert(path, ["M004"], out, "casas-test")
    ts = np.array([x["ts"] for x in rows(out)])
    assert np.all(np.diff(ts) == 2.0)
    assert result["edges_stored"] == 4


def test_trip_profile_gives_the_limit_for_the_night_rule(night_file):
    result = casas.trip_profile(casas.parse(night_file).events)
    assert result["trips"] == 1
    assert result["max_min"] == pytest.approx(5.05, abs=0.1)           # 03:00:00 -> 03:05:03 (1 decimal)
    assert result["trip_limit_min"] == pytest.approx(round(5.05 * 1.2, 1), abs=0.11)
