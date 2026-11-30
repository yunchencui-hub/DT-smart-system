"""Personal episode model: Robin learns what movement looks like in THIS home, from Robin's own data.

Why (the pivot of 30 Nov 2026): the old forest judged fixed 10-minute slices. With ~25 hours of our own
data that was only 151 training rows, and it caught 0 % of planted dark wandering; the Aruba-learned trip
rule did all the work, and it fired on our own nights because the PIR also sees the bed. So:

  * the unit of learning is a MOVEMENT EPISODE: movements with no pause longer than 3 minutes between them.
    A toilet trip, turning over in bed and wandering are each one episode, and each gets a few numbers:

        duration_min      how long the episode has lasted
        active_share      share of that time the PIR was HIGH (walking past: short bursts; restless in bed:
                          different rhythm)
        edges_per_min     new movements per minute
        light             average light during the episode (0-100 %)
        quiet_before_min  how long it was quiet before the episode started
        hour_sin/cos      time of day on a circle

  * an IsolationForest learns which combinations are normal HERE. One threshold looks at one number;
    the forest looks at all of them together, so "long but slow, like her restless nights" and "long and
    regular, like walking up and down" can end up on different sides.

  * while an episode is still going, the brain scores it every minute with the SAME function
    (`ongoing_features`), so training and live scoring can never drift apart.

Open data (CASAS Aruba) is a SUPPLEMENT only: it may make up a small share of the training examples
(night episodes of a real older adult) while Robin has seen few nights of its own, and that share shrinks as
Robin's own nights come in (`aruba_share`). It never trains the model on its own.

Learning from answers: when Robin asks "are you alright?" after an unusual episode and gets a green
button, that episode is stored as "normal for her" and the forest is refit at once (`learn_normal`).
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from .processing import PUBLISH_S, QUIET_CAP_MIN, local_hour

EPISODE_FEATURES = ["duration_min", "active_share", "edges_per_min", "light", "quiet_before_min",
                    "hour_sin", "hour_cos"]
EPISODE_GAP_S = 180.0      # a pause up to 3 min keeps one episode: wandering passes every 1-2 min stay ONE
                           # episode, and a toilet trip (pass, bathroom, pass back) usually too
FEEDBACK_COPIES = 5        # one "I'm fine" answer counts like 5 ordinary examples, so the forest moves
MAX_ARUBA_SHARE = 0.5            # the open data may never be more than half of what the model learns from
ARUBA_FADE_NIGHTS = 2            # own nights after which the open data has faded out completely
# Judge an episode only once it has lasted this long. Found 30 Nov 2026 in a demo replay: judged from its
# first 2-s reading, ONE movement looks like "30 movements/min, 75 % in front of the sensor" and even a
# toilet pass got a check-in. Wandering lasts far longer; half of Aruba's night toilet trips (median 2.6 min)
# are over before Robin judges them.
MIN_EPISODE_MIN = 3.0
NIGHT_HOURS = frozenset(range(6))
TRAIN_NIGHT_HOURS = frozenset({23, 0, 1, 2, 3, 4, 5, 6})   # the brain's night (23:00-06:30) + margin
# Why night-only: trained on all hours, the forest learned "light is normal" from the daytime episodes and
# missed lamp-on wandering at 03:00 (at most 12.5 % caught vs up to 75 %, reports/personal). Trees split one feature at
# a time, so "bright AND 3 am" is hard for them; leaving the day out makes bright light itself unusual.


def moving_timestamps(raw: pd.DataFrame) -> np.ndarray:
    """Times (sorted) of the 2-s messages in which the PIR saw movement."""
    if raw.empty:
        return np.zeros(0)
    return np.sort(raw[(raw["edges"] > 0) | (raw["pir"] == 1)]["ts"].to_numpy(dtype=float))


def ongoing_features(raw: pd.DataFrame, at_ts, gap_s: float = EPISODE_GAP_S,
                     clock_offset_s: float = 0.0) -> pd.DataFrame:
    """For every moment in at_ts: the episode going on at that moment (so far) and its features.

    `ongoing` is False when the last movement was more than gap_s ago (then the features are NaN).
    raw = clean telemetry rows. clock_offset_s shifts the time of day (demo mode only)."""
    at = np.atleast_1d(np.asarray(at_ts, dtype=float))
    out = pd.DataFrame({"at_ts": at})
    mv = moving_timestamps(raw)
    nan = np.full(len(at), np.nan)
    if len(mv) == 0:
        out["ongoing"] = False
        for col in ["start", "last", *EPISODE_FEATURES, "hour"]:
            out[col] = nan
        return out

    new = np.concatenate([[True], np.diff(mv) > gap_s])
    start_idx = np.maximum.accumulate(np.where(new, np.arange(len(mv)), 0))
    idx = np.searchsorted(mv, at, side="right") - 1
    safe = np.clip(idx, 0, None)
    ongoing = (idx >= 0) & (at - mv[safe] <= gap_s)
    first = start_idx[safe]
    start, last = mv[first], mv[safe]
    prev = np.where(first > 0, mv[np.clip(first - 1, 0, None)], np.nan)
    quiet_before = np.where(np.isnan(prev), QUIET_CAP_MIN, np.clip((start - prev) / 60.0, 0, QUIET_CAP_MIN))

    # sums over the rows from the start of the episode to its last movement (cumulative sums: fast)
    rows = raw.sort_values("ts")
    ts = rows["ts"].to_numpy(dtype=float)
    def csum(col):
        return np.concatenate([[0.0], np.cumsum(rows[col].to_numpy(dtype=float))])
    high, edges, light = csum("high_ms"), csum("edges"), csum("light")
    a = np.searchsorted(ts, start, side="left")
    b = np.searchsorted(ts, last, side="right")
    count = np.maximum(b - a, 1)
    duration_s = last - start + PUBLISH_S
    hours = np.array([local_hour(t + clock_offset_s) for t in start])

    out["ongoing"] = ongoing
    out["start"] = start
    out["last"] = last
    out["duration_min"] = duration_s / 60.0
    out["active_share"] = np.clip((high[b] - high[a]) / (duration_s * 1000.0), 0, 1)
    out["edges_per_min"] = (edges[b] - edges[a]) / (duration_s / 60.0)
    out["light"] = (light[b] - light[a]) / count / 1023.0 * 100.0
    out["quiet_before_min"] = quiet_before
    out["hour_sin"] = np.sin(2 * np.pi * hours / 24.0)
    out["hour_cos"] = np.cos(2 * np.pi * hours / 24.0)
    out["hour"] = np.floor(hours).astype(int)
    cols = ["start", "last", *EPISODE_FEATURES]
    out.loc[~ongoing, cols] = np.nan
    return out


def extract_episodes(raw: pd.DataFrame, gap_s: float = EPISODE_GAP_S) -> pd.DataFrame:
    """Every complete episode in the data, one row each (the features at its last movement)."""
    mv = moving_timestamps(raw)
    if len(mv) == 0:
        return ongoing_features(raw, [], gap_s).assign(night=pd.Series(dtype=bool))
    ends = mv[np.concatenate([np.diff(mv) > gap_s, [True]])]
    eps = ongoing_features(raw, ends, gap_s).drop(columns=["at_ts", "ongoing"])
    eps["night"] = eps["hour"].isin(NIGHT_HOURS)
    return eps.reset_index(drop=True)


def count_nights(episodes: pd.DataFrame) -> int:
    """How many different nights (00:00-05:59) Robin has seen movement in."""
    night = episodes[episodes["night"]]
    return int(night["start"].map(lambda t: time.strftime("%Y-%m-%d", time.localtime(t))).nunique())


def aruba_share(own_nights: int) -> float:
    """Share (0..MAX_ARUBA_SHARE) of the training examples that may come from the open dataset,
    given how many nights of its own Robin has already seen. Must never grow when own_nights grows."""
    # The open data is a cold-start helper: half of the examples before Robin's first own night (Robin knows
    # nothing of its own yet), a quarter after one, none from night 2 on. Measured 30 Nov 2026 with
    # `python -m robin personal` on Robin's 2 nights: at the same check-in budget every Aruba share lowered
    # detection (own only 17.5 % dark / 70 % lamp-on; 10 % Aruba 2.5 / 10 %; 25 % Aruba 7.5 / 32.5 %).
    # Linear, not a hard switch, so one extra night never makes the model jump.
    return MAX_ARUBA_SHARE * max(0.0, 1.0 - max(0, own_nights) / ARUBA_FADE_NIGHTS)


def mix_training(own: pd.DataFrame, aruba: pd.DataFrame | None, share: float,
                 random_state: int = 42) -> tuple[pd.DataFrame, int]:
    """Own episodes + a sample of open-data night episodes so that they make up `share` of the result."""
    share = float(np.clip(share, 0.0, MAX_ARUBA_SHARE))
    if aruba is None or aruba.empty or share <= 0 or own.empty:
        return own.reset_index(drop=True), 0
    n = int(round(share / (1.0 - share) * len(own)))
    if n == 0:
        return own.reset_index(drop=True), 0
    sample = aruba.sample(n=n, replace=n > len(aruba), random_state=random_state)
    return pd.concat([own, sample], ignore_index=True), n


class EpisodeModel:
    """IsolationForest over episode features, trained on this home's own episodes (+ a little open data)."""

    def __init__(self, contamination: float = 0.02, gap_s: float = EPISODE_GAP_S, random_state: int = 42,
                 night_only: bool = True):
        self.contamination = contamination
        self.gap_s = gap_s
        self.random_state = random_state
        self.night_only = night_only
        self.features = list(EPISODE_FEATURES)
        self.meta: dict = {}

    # ------------------------------------------------------------------ learning
    def fit(self, own: pd.DataFrame, aruba: pd.DataFrame | None = None, share: float = 0.0,
            feedback: pd.DataFrame | None = None, **meta) -> "EpisodeModel":
        if self.night_only and "hour" in own:
            own = own[own["hour"].isin(TRAIN_NIGHT_HOURS)]
        self.own = own[self.features + ["night"]].dropna().reset_index(drop=True)
        mixed, n_open = mix_training(self.own, aruba[self.features + ["night"]] if aruba is not None else None,
                                     share, self.random_state)
        self.open_sample = mixed.iloc[len(self.own):].reset_index(drop=True)
        self.feedback = (feedback[self.features].reset_index(drop=True) if feedback is not None
                         else pd.DataFrame(columns=self.features))
        self._refit()
        night = self.own[self.own["night"]]
        self.profile = {   # her usual night episodes, for the caregiver's explanation
            "night_episodes": int(len(night)),
            "duration_p90": float(night["duration_min"].quantile(0.9)) if len(night) else None,
            "active_share_median": float(night["active_share"].median()) if len(night) else None,
        }
        self.meta = {"trained_at": time.time(), "kind": "episodes", "contamination": self.contamination,
                     "gap_s": self.gap_s, "night_only": self.night_only, "own_episodes": int(len(self.own)), "open_episodes": n_open,
                     "open_share": round(n_open / max(1, len(self.own) + n_open), 3), **meta}
        return self

    def _matrix_for_fit(self) -> np.ndarray:
        parts = [self.own[self.features], self.open_sample[self.features]]
        if len(self.feedback):
            parts.append(pd.concat([self.feedback] * FEEDBACK_COPIES, ignore_index=True))
        return pd.concat(parts, ignore_index=True).to_numpy(dtype=float)

    def _refit(self) -> None:
        self.forest = IsolationForest(n_estimators=200, contamination=self.contamination,
                                      random_state=self.random_state)
        self.forest.fit(self._matrix_for_fit())

    def learn_normal(self, row) -> None:
        """The person said "I'm fine" about this episode: from now on it counts as normal for her."""
        values = pd.DataFrame([{f: float(row[f]) for f in self.features}])
        self.feedback = pd.concat([self.feedback, values], ignore_index=True)
        self._refit()
        self.meta["feedback_episodes"] = int(len(self.feedback))
        self.meta["last_learned_at"] = time.time()

    # ------------------------------------------------------------------ judging
    def score(self, feats: pd.DataFrame) -> np.ndarray:
        """Higher = more normal, below 0 = unusual. NaN for moments without an ongoing episode."""
        out = np.full(len(feats), np.nan)
        ok = feats["ongoing"].to_numpy(dtype=bool) if "ongoing" in feats else np.ones(len(feats), bool)
        if ok.any():
            out[ok] = self.forest.decision_function(feats.loc[ok, self.features].to_numpy(dtype=float))
        return out

    def unusual(self, feats: pd.DataFrame) -> np.ndarray:
        """Unusual = an episode that has lasted at least MIN_EPISODE_MIN and scores below 0."""
        s = self.score(feats)
        long_enough = feats["duration_min"].fillna(0).to_numpy(dtype=float) >= MIN_EPISODE_MIN
        return (np.nan_to_num(s, nan=1.0) < 0) & long_enough

    def explain(self, row) -> str:
        light = "dark" if row["light"] < 5 else f"light {row['light']:.0f}%"
        text = (f"moving for {row['duration_min']:.0f} min ({row['active_share']:.0%} of it in front of the "
                f"sensor, {row['edges_per_min']:.1f} new movements/min, {light}) after "
                f"{row['quiet_before_min']:.0f} quiet min")
        p = getattr(self, "profile", {}) or {}
        if p.get("duration_p90") is not None:
            text += (f"; her usual night episodes: 9 in 10 under {p['duration_p90']:.0f} min, "
                     f"in front of the sensor {p['active_share_median']:.0%} of the time")
        return text

    # ------------------------------------------------------------------ files
    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        joblib.dump(self, tmp)
        os.replace(tmp, path)   # a running brain never sees a half-written model file

    @staticmethod
    def load(path: str | Path) -> "EpisodeModel":
        return joblib.load(path)
