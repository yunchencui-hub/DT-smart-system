"""Tuning helpers: planted wandering must look like real passes, and alarms are timed correctly."""
import time

import numpy as np
import pandas as pd

from robin import tune
from robin.processing import make_windows, movement_bout_minutes


def quiet_night(night="2026-11-20", hours=6):
    """Rows every 2 s from 00:00, nobody moving, dark."""
    midnight = time.mktime(time.strptime(night, "%Y-%m-%d"))
    ts = midnight + np.arange(0, hours * 3600, 2.0)
    n = len(ts)
    return pd.DataFrame({"ts": ts, "boot": 1, "seq": np.arange(n), "dev_ms": 120000 + np.arange(n) * 2000,
                         "n": 20, "pir": 0, "edges": 0, "high_ms": 0, "light": 2, "rssi": -50.0}), midnight


def test_planted_wandering_is_one_pass_per_interval_held_like_a_pir():
    raw, midnight = quiet_night()
    start = midnight + 2 * 3600
    out = tune.plant_wandering(raw, start, minutes=15, every_s=60)
    assert int(out["edges"].sum()) == 15                              # one new movement per pass
    assert int(raw["edges"].sum()) == 0                               # the original is untouched
    held = out[out["high_ms"] > 0]
    assert len(held) == 15 * 2                                        # ~4 s HIGH = 2 rows per pass
    moving = np.sort(out[(out["edges"] > 0) | (out["pir"] == 1)]["ts"].to_numpy())
    stretch = movement_bout_minutes(moving, np.array([start + 15 * 60]), 8.9 * 60)[0]
    assert 13.5 <= stretch <= 15                                       # one long stretch, as long as the walk


def test_toilet_trip_like_passes_stay_a_short_stretch():
    raw, midnight = quiet_night()
    start = midnight + 3 * 3600
    out = tune.plant_wandering(raw, start, minutes=4, every_s=180)     # pass, 3 min in the bathroom, pass back
    moving = np.sort(out[(out["edges"] > 0) | (out["pir"] == 1)]["ts"].to_numpy())
    assert movement_bout_minutes(moving, np.array([start + 4 * 60]), 8.9 * 60)[0] <= 3.1


def test_episode_result_gives_minutes_to_first_alarm_or_none():
    raw, midnight = quiet_night()
    windows = make_windows(raw, 10)
    ep = {"start": midnight + 2 * 3600 + 120, "minutes": 30}
    flags = np.zeros(len(windows), dtype=bool)
    assert tune.episode_result(flags, windows, ep, 600) is None
    second = np.where(windows["window_start"] == midnight + 2 * 3600 + 600)[0][0]
    flags[second] = True                                               # window 02:10-02:20 raises the alarm
    assert tune.episode_result(flags, windows, ep, 600) == 18.0        # 02:02 -> 02:20


def test_test_nights_need_two_hours_of_readings():
    raw, _ = quiet_night(hours=6)
    short, _ = quiet_night(night="2026-11-21", hours=1)
    nights = tune.test_nights(pd.concat([raw, short]))
    assert nights == ["2026-11-20"]
