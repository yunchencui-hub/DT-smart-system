"""Personal episode model: episodes are cut right, live scoring = training features, open data stays a
supplement, and an "I'm fine" answer teaches the model."""
import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from conftest import telemetry
from robin import db
from robin.brain import Brain
from robin.config import episode_model_file
from robin.episodes import (EPISODE_FEATURES, MAX_ARUBA_SHARE, EpisodeModel, aruba_share, extract_episodes,
                            mix_training, ongoing_features)
from test_brain import FakeNotifier, FakeRobot, press

BASE = datetime(2026, 10, 2, 1, 0).timestamp()      # 01:00 local


def rows(minutes, moving_minutes, light=5, start=BASE):
    """Clean telemetry rows every 2 s; a movement in the row at each minute in moving_minutes."""
    n = int(minutes * 30)
    ts = start + 2.0 * (np.arange(n) + 1)
    moving = np.zeros(n, dtype=bool)
    moving[[int(m * 30) for m in moving_minutes if int(m * 30) < n]] = True
    return pd.DataFrame({"ts": ts, "boot": 1, "seq": np.arange(n), "dev_ms": 120000 + 2000 * np.arange(n),
                         "n": 20, "pir": moving.astype(int), "edges": moving.astype(int),
                         "high_ms": np.where(moving, 1500, 0), "light": light, "rssi": -60.0})


def normal_episodes(n=200, seed=0):
    """Her usual nights: short trips, mostly in front of the sensor, dark, long quiet before."""
    rng = np.random.default_rng(seed)
    hours = rng.uniform(0, 6, n)
    return pd.DataFrame({"duration_min": rng.uniform(0.05, 2.0, n), "active_share": rng.uniform(0.2, 0.9, n),
                         "edges_per_min": rng.uniform(2, 20, n), "light": rng.uniform(0, 2, n),
                         "quiet_before_min": rng.uniform(10, 120, n),
                         "hour_sin": np.sin(2 * np.pi * hours / 24), "hour_cos": np.cos(2 * np.pi * hours / 24),
                         "night": True})


def test_pauses_shorter_than_the_gap_stay_one_episode():
    raw = rows(60, moving_minutes=[10, 10.5, 12, 30])        # 10-12: one episode (pauses < 3 min); 30: another
    eps = extract_episodes(raw, gap_s=180)
    assert len(eps) == 2
    assert eps["duration_min"].iloc[0] == pytest.approx(2.0 + 2 / 60, abs=0.01)
    assert eps["quiet_before_min"].iloc[1] == pytest.approx(18.0, abs=0.1)
    assert bool(eps["night"].all())


def test_live_features_at_the_last_movement_equal_the_training_features():
    raw = rows(60, moving_minutes=[5, 6, 7.5, 9])
    complete = extract_episodes(raw).iloc[0]
    live = ongoing_features(raw, [complete["last"]]).iloc[0]
    for f in EPISODE_FEATURES:
        assert live[f] == pytest.approx(complete[f])


def test_no_episode_after_the_gap():
    raw = rows(60, moving_minutes=[5])
    f = ongoing_features(raw, [BASE + 5 * 60 + 2 + 60, BASE + 20 * 60])
    assert f["ongoing"].tolist() == [True, False]
    assert np.isnan(f["duration_min"].iloc[1])


def test_open_data_never_takes_over_and_never_grows_back():
    shares = [aruba_share(n) for n in range(0, 61)]
    assert all(0.0 <= s <= MAX_ARUBA_SHARE for s in shares)
    assert all(a >= b for a, b in zip(shares, shares[1:]))


def test_mix_gives_the_open_data_exactly_its_share():
    own, open_eps = normal_episodes(100), normal_episodes(50, seed=1)
    mixed, n = mix_training(own, open_eps, 0.2)
    assert n == 25 and len(mixed) == 125                    # 25 / 125 = 20 %
    _, capped = mix_training(own, open_eps, 0.9)
    assert capped == 100                                    # capped at 50 %: as many as our own


def test_an_im_fine_answer_makes_that_kind_of_episode_more_normal():
    model = EpisodeModel(contamination=0.05).fit(normal_episodes())
    restless = {"duration_min": 25.0, "active_share": 0.05, "edges_per_min": 1.0, "light": 0.5,
                "quiet_before_min": 4.0, "hour_sin": np.sin(2 * np.pi * 3 / 24), "hour_cos": np.cos(2 * np.pi * 3 / 24)}
    frame = pd.DataFrame([restless])
    before = model.score(frame)[0]
    assert model.unusual(frame)[0]
    model.learn_normal(restless)
    model.learn_normal(restless)
    assert model.score(frame)[0] > before
    assert model.meta["feedback_episodes"] == 2


# ---------------------------------------------------------------- in the brain
NIGHT = datetime(2026, 10, 2, 3, 30).timestamp()


def test_brain_asks_about_an_unusual_episode_and_learns_from_yes(cfg, conn):
    cfg["reminders"] = []
    cfg["anomaly"]["trip_rule"] = False                     # the default: only the episode model may ask at night
    EpisodeModel(contamination=0.05).fit(normal_episodes(), device="robin-test").save(episode_model_file(cfg))
    for i in range(30 * 30):                                # 30 min, lamp on, a movement every 30 s for 25 min
        before = 30 * 30 - i
        moving = before <= 25 * 30 and before % 15 == 0
        db.insert_telemetry(conn, "robin-test", NIGHT - before * 2,
                            telemetry(i, pir=int(moving), edges=int(moving), high_ms=1500 if moving else 0, light=800))
    brain = Brain(cfg, conn, FakeRobot(), FakeNotifier())   # no window model at all
    brain.tick(NIGHT)
    assert brain.robot.sent[-1].startswith("ask 8")         # night check-in
    detail = json.loads(conn.execute("SELECT detail FROM actions WHERE kind='anomaly'").fetchone()[0])
    assert detail["unusual_episode"] and "her usual night episodes" in detail["why"]
    press(conn, NIGHT + 3, "yes", 1)
    brain.tick(NIGHT + 4)
    learned = conn.execute("SELECT detail FROM actions WHERE kind='learned_normal'").fetchone()
    assert learned is not None
    assert EpisodeModel.load(episode_model_file(cfg)).meta["feedback_episodes"] == 1   # kept for next time


def test_episode_model_of_another_device_is_ignored(cfg, conn):
    EpisodeModel().fit(normal_episodes(), device="sim-01").save(episode_model_file(cfg))
    brain = Brain(cfg, conn, FakeRobot(), FakeNotifier())
    brain._reload_episode_model()
    assert brain.episode_model is None


def test_trip_rule_stays_quiet_next_to_the_episode_model_by_default(cfg, conn, monkeypatch):
    cfg["reminders"] = []
    EpisodeModel(contamination=0.05).fit(normal_episodes(), device="robin-test").save(episode_model_file(cfg))
    for i in range(30 * 30):                                # 30 quiet, dark minutes
        db.insert_telemetry(conn, "robin-test", NIGHT - (30 * 30 - i) * 2, telemetry(i, light=5))
    brain = Brain(cfg, conn, FakeRobot(), FakeNotifier())
    monkeypatch.setattr(brain, "_trip_rule", lambda row, limit: True)   # pretend the rule would fire
    brain.tick(NIGHT)
    assert not any(s.startswith("ask") for s in brain.robot.sent)
    cfg["anomaly"]["trip_rule"] = True                      # switched back on: the rule may ask again
    brain.last_anomaly_check = 0                            # (the brain checks only every check_every_s)
    brain.tick(NIGHT + 1)
    assert brain.robot.sent[-1].startswith("ask 8")


def test_open_data_only_helps_the_cold_start():
    assert aruba_share(0) == MAX_ARUBA_SHARE                # nothing of our own yet: half open data
    assert 0.0 < aruba_share(1) < MAX_ARUBA_SHARE           # fades, no hard switch
    assert aruba_share(2) == 0.0                            # measured on our 2 nights: own data only is best


def test_a_just_started_episode_is_not_judged_yet():
    model = EpisodeModel(contamination=0.05).fit(normal_episodes())
    burst = {"duration_min": 0.0, "active_share": 0.75, "edges_per_min": 30.0, "light": 0.5, "quiet_before_min": 360.0,
             "hour_sin": np.sin(2 * np.pi * 3 / 24), "hour_cos": np.cos(2 * np.pi * 3 / 24)}
    frame = pd.DataFrame([burst])
    assert model.score(frame)[0] < 0                         # odd-looking numbers...
    assert not model.unusual(frame)[0]                       # ...but too early to call it wandering
