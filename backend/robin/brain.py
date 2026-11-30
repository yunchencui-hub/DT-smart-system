"""Autonomous action component ("the brain"). Every second it looks at the database and decides:

  1. Reminders from the caregiver's schedule, spoken only when someone is actually in the room
     (Tessa speaks at a fixed time, even to an empty room; Robin waits for the PIR).
  2. Check-ins: every minute the model scores the last window. Unusual -> Robin asks "are you alright?"
  3. Answers: green = fine; red, or no answer after one repeat -> the caregiver gets a push alert.
  4. Health: robot silent/offline too long -> caregiver alert (a system should fail loudly, not quietly).
  5. Context: a hot day (weather API) -> an extra water reminder.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import db
from .config import episode_model_file, model_file, resolve
from .episodes import EpisodeModel, ongoing_features
from .model import AnomalyModel
from .processing import clean, features_for_window, load_telemetry

log = logging.getLogger(__name__)

TRACK_THANKS, TRACK_CALLING_HELP, TRACK_REPEAT, TRACK_NO_PROBLEM = 9, 10, 11, 13
TRACK_CHECKIN_DAY, TRACK_CHECKIN_NIGHT, TRACK_HOT_DAY = 7, 8, 5


def load_model_for(cfg: dict, path: Path) -> AnomalyModel | None:
    """The model at `path`, or None if it is missing or was trained on ANOTHER device.

    A model learned from the simulator (or from another robot) knows someone else's routine: using it would
    start check-ins and caregiver alerts about a life that is not this person's.
    """
    if not path.exists():
        return None
    model = AnomalyModel.load(path)
    trained_on, device = model.meta.get("device"), cfg["device_id"]
    if trained_on and trained_on != device:
        log.warning("Ignoring the model at %s: it was trained on '%s' data, but this is '%s'.", path, trained_on, device)
        return None
    return model


def load_episode_model_for(cfg: dict, path: Path) -> EpisodeModel | None:
    """The personal episode model at `path`, or None if missing, unreadable or from another device."""
    if not path.exists():
        return None
    try:
        model = EpisodeModel.load(path)
    except Exception as exc:              # e.g. copied in half-way: the next check tries again
        log.warning("could not load %s (%s)", path, exc)
        return None
    trained_on, device = model.meta.get("device"), cfg["device_id"]
    if trained_on and trained_on != device:
        log.warning("Ignoring the episode model at %s: trained on '%s', but this is '%s'.", path, trained_on, device)
        return None
    return model


@dataclass
class Conversation:
    name: str
    track: int
    ask: bool
    alert_on_no: bool
    require_presence: bool
    deadline: float                  # stop waiting for someone to show up at this time
    kind: str = "reminder"           # reminder | checkin
    detail: str = ""
    state: str = "waiting"           # waiting -> asked (-> repeat -> asked) -> done
    asked_at: float = 0.0
    repeats_left: int = 1
    next_at: float = 0.0
    episode: dict | None = None      # the movement episode that made Robin ask (learned from on "yes")


def _parse_hhmm(text: str) -> tuple[int, int]:
    hours, minutes = text.split(":")
    return int(hours), int(minutes)


class Brain:
    def __init__(self, cfg: dict, conn, robot, notifier, model: AnomalyModel | None = None,
                 clock_offset_s: float = 0.0):
        self.cfg, self.conn, self.robot, self.notifier, self.model = cfg, conn, robot, notifier, model
        self.device = cfg["device_id"]
        self.offset = clock_offset_s
        self.queue: list[Conversation] = []
        self.active: Conversation | None = None
        self.fired: set[tuple[str, str]] = set()
        self.extra_reminders: list[dict] = []
        self.last_anomaly_check = 0.0
        self.last_checkin = -math.inf
        self.offline_alerted = False
        self.night: bool | None = None
        self.face_after: float | None = None     # restore the resting face after the last sentence
        self.model_path = model_file(cfg)
        self.model_mtime = self.model_path.stat().st_mtime if self.model_path.exists() else None
        self.episode_path = episode_model_file(cfg)
        self.episode_model: EpisodeModel | None = None
        self.episode_mtime: float | None = None
        self.durations = self._load_durations()

    # ------------------------------------------------------------------ helpers
    def _load_durations(self) -> dict[int, int]:
        path = resolve(self.cfg, self.cfg["audio"]["durations_file"])
        try:
            return {int(k): int(v) for k, v in json.loads(Path(path).read_text()).items()}
        except (OSError, ValueError):
            log.warning("no durations file at %s, assuming 4 s per track", path)
            return {}

    def duration_ms(self, track: int) -> int:
        return self.durations.get(track, 4000)

    def local(self, now: float) -> datetime:
        """Local clock. In demo mode it can be shifted (e.g. pretend it is 03:00)."""
        return datetime.fromtimestamp(now + self.offset)

    def is_night(self, now: float) -> bool:
        t = self.local(now)
        start, end = _parse_hhmm(self.cfg["anomaly"]["night_start"]), _parse_hhmm(self.cfg["anomaly"]["night_end"])
        minutes = t.hour * 60 + t.minute
        s, e = start[0] * 60 + start[1], end[0] * 60 + end[1]
        return minutes >= s or minutes < e if s > e else s <= minutes < e

    def robot_online(self, now: float) -> bool:
        """Only talk to (and judge data from) a robot that is really there."""
        status = db.latest_status(self.conn, self.device)
        last = db.last_telemetry_ts(self.conn, self.device)
        return (status is None or status["value"] != "offline") and last is not None and now - last <= 60

    def present(self, now: float) -> bool:
        last = db.last_motion_ts(self.conn, self.device)
        return last is not None and now - last <= self.cfg["presence"]["recent_motion_s"]

    def say(self, track: int, ask: bool = False) -> None:
        self.robot.send(f"{'ask' if ask else 'say'} {track} {self.duration_ms(track)}")

    def log(self, kind: str, detail: dict, now: float) -> None:
        db.log_action(self.conn, self.device, kind, json.dumps(detail), ts=now)

    # ------------------------------------------------------------------ main loop
    def start(self, now: float) -> None:
        self.robot.send(f"vol {int(self.cfg['audio']['volume'])}")
        self.night = self.is_night(now)
        self.robot.send("face sleep" if self.night else "face happy")
        self.log("brain_start", {"model": self.model is not None, "clock_offset_s": self.offset}, now)

    def tick(self, now: float) -> None:
        self._health(now)
        self._weather(now)
        self._schedule(now)
        self._anomaly(now)
        self._converse(now)
        self._faces(now)

    # ------------------------------------------------------------------ 1. reminders
    def _schedule(self, now: float) -> None:
        local = self.local(now)
        for r in list(self.cfg["reminders"]) + self.extra_reminders:
            h, m = _parse_hhmm(r["time"])
            due = local.replace(hour=h, minute=m, second=0, microsecond=0)
            end = due + timedelta(minutes=r.get("window_min", 60))
            key = (local.strftime("%Y-%m-%d"), r["name"])
            if due <= local < end and key not in self.fired:
                self.fired.add(key)
                self.queue.append(Conversation(
                    name=r["name"], track=int(r["track"]), ask=bool(r.get("ask", False)),
                    alert_on_no=bool(r.get("alert_on_no", False)), require_presence=True,
                    deadline=now + (end - local).total_seconds(),
                    repeats_left=int(self.cfg["answers"]["repeats"])))
                self.log("reminder_due", {"name": r["name"]}, now)

    # ------------------------------------------------------------------ 5. weather context
    def _weather(self, now: float) -> None:
        if not self.cfg["weather"].get("enabled", False):
            return
        row = db.latest_weather(self.conn)
        today = self.local(now).strftime("%Y-%m-%d")
        if row is None or row["temp_max_c"] is None or ("weather", today) in self.fired:
            return
        if time.strftime("%Y-%m-%d", time.localtime(row["ts"] + self.offset)) != today:
            return  # stale forecast
        self.fired.add(("weather", today))
        if row["temp_max_c"] >= self.cfg["weather"]["hot_day_c"]:
            self.extra_reminders.append({"name": "hot_day", "time": self.cfg["weather"]["hot_day_reminder_time"],
                                         "track": TRACK_HOT_DAY, "ask": False, "window_min": 120})
            self.log("hot_day", {"temp_max_c": row["temp_max_c"]}, now)

    # ------------------------------------------------------------------ 2. anomaly check-ins
    def _anomaly(self, now: float) -> None:
        a = self.cfg["anomaly"]
        if now - self.last_anomaly_check < a["check_every_s"]:
            return
        self.last_anomaly_check = now
        self._reload_model_if_retrained()
        self._reload_episode_model()
        night = self.is_night(now)
        # At night the personal episode model replaces the old 10-minute forest (pivot of 30 Nov 2026)
        use_episodes = (night and self.episode_model is not None
                        and a.get("night_detector", "episodes") == "episodes")
        if (self.model is None and not use_episodes) or not self.robot_online(now):
            return
        window_min = a["window_min"]
        history_s = 3 * 3600 if use_episodes else window_min * 60 + 5   # an episode can have started long ago
        rows = clean(load_telemetry(self.conn, self.device, now - history_s, now))
        trip_limit = getattr(self.model, "trip_limit_min", None) or float(a.get("trip_limit_min", 10.4))
        recent = db.motion_ts_since(self.conn, self.device, now - 3 * 3600)   # for the night trip rule
        feats = features_for_window(rows, now, window_min, db.last_motion_ts(self.conn, self.device),
                                    clock_offset_s=self.offset, recent_motion_ts=recent,
                                    trip_limit_min=trip_limit)
        if feats is None:
            return  # not enough data (robot offline or just booted); the health check covers that
        row = feats.iloc[0]
        score = float(self.model.score(feats)[0]) if self.model is not None else math.nan
        inactive = bool(self.model.inactive(feats)[0]) if self.model is not None else False
        # The trip rule belongs to the old window design; next to the episode model it runs only if asked for.
        wandering = (not use_episodes or bool(a.get("trip_rule", False))) and self._trip_rule(row, trip_limit)
        forest_unusual = score < 0 and not use_episodes
        episode, episode_score, episode_unusual = None, math.nan, False
        if use_episodes:
            ef = ongoing_features(rows, [now], self.episode_model.gap_s, clock_offset_s=self.offset)
            episode_score = float(self.episode_model.score(ef)[0])
            episode_unusual = bool(self.episode_model.unusual(ef)[0])
            if bool(ef["ongoing"].iloc[0]):
                episode = {k: float(ef.iloc[0][k]) for k in self.episode_model.features}
        anomaly = forest_unusual or inactive or wandering or episode_unusual
        features = {k: round(float(row[k]), 4)
                    for k in ("motion_ratio", "motion_rate", "light", "quiet_min", "bout_min", "hour")}
        if use_episodes:
            features["episode_score"] = None if math.isnan(episode_score) else round(episode_score, 4)
            features["episode_min"] = round(episode["duration_min"], 2) if episode else 0.0
        db.insert_score(self.conn, self.device, now, window_min, score, inactive, anomaly, features)
        log.info("check %02d:%02d  %s%s%s  movement %.0f%%  light %.0f%%  quiet %.0f min  moving %.0f min",
                 self.local(now).hour, self.local(now).minute,
                 (f"episode {episode_score:+.3f}" if episode else "no episode") if use_episodes else f"score {score:+.3f}",
                 "  INACTIVE" if inactive else "",
                 ("  UNUSUAL EPISODE" if episode_unusual else "") + ("  WANDERING?" if wandering else ""),
                 row["motion_ratio"] * 100, row["light"], row["quiet_min"], row["bout_min"])
        if not anomaly:
            return
        busy = self.active is not None and self.active.kind == "checkin"
        if busy or now - self.last_checkin < a["cooldown_min"] * 60:
            return
        self.last_checkin = now
        if episode_unusual:
            explanation = self.episode_model.explain(episode)
        elif self.model is not None:
            explanation = self.model.explain(row)
        else:
            explanation = f"moving for {row['bout_min']:.0f} min (a normal night trip is under {trip_limit:.0f} min)"
        self.log("anomaly", {"score": None if math.isnan(score) else round(score, 3), "inactive": inactive,
                             "wandering": wandering, "unusual_episode": episode_unusual,
                             "episode_score": None if math.isnan(episode_score) else round(episode_score, 3),
                             "why": explanation}, now)
        self.queue.insert(0, Conversation(
            name="night check-in" if night else "check-in", kind="checkin",
            track=TRACK_CHECKIN_NIGHT if night else TRACK_CHECKIN_DAY, ask=True, alert_on_no=True,
            require_presence=False, deadline=now + 600, detail=explanation,
            repeats_left=int(self.cfg["answers"]["repeats"]),
            episode=episode if episode_unusual else None))

    def _trip_rule(self, row, trip_limit: float) -> bool:
        """Safety net: in her core sleep hours, moving for longer than a normal toilet trip."""
        start, end = getattr(self.model, "trip_hours", None) or tuple(self.cfg["anomaly"].get("trip_rule_hours", [1, 5]))
        return int(row["hour"]) in range(start, end) and float(row["bout_min"]) > trip_limit

    def _reload_episode_model(self) -> None:
        if not self.episode_path.exists():
            return
        mtime = self.episode_path.stat().st_mtime
        if mtime == self.episode_mtime:
            return
        self.episode_mtime = mtime          # also for a refused file: warn once, not every check
        model = load_episode_model_for(self.cfg, self.episode_path)
        if model is not None:
            self.episode_model = model
            log.info("loaded personal episode model %s (%s)", self.episode_path, model.meta)

    def _learn_from_yes(self, c: Conversation, now: float) -> None:
        """She said she is fine: this kind of episode is normal for her. Refit now, keep it for next time."""
        if c.episode is None or self.episode_model is None:
            return
        self.episode_model.learn_normal(c.episode)
        try:
            self.episode_model.save(self.episode_path)
            self.episode_mtime = self.episode_path.stat().st_mtime   # our own save is not a "retrain"
        except OSError as exc:
            log.warning("learned from the answer, but could not save %s (%s)", self.episode_path, exc)
        self.log("learned_normal", {"episode": {k: round(v, 3) for k, v in c.episode.items()},
                                    "feedback_episodes": self.episode_model.meta.get("feedback_episodes")}, now)
        log.info("learned: an episode like this (%.0f min) is normal for her", c.episode["duration_min"])

    def _reload_model_if_retrained(self) -> None:
        if not self.model_path.exists():
            return
        mtime = self.model_path.stat().st_mtime
        if mtime == self.model_mtime:
            return
        try:
            model = load_model_for(self.cfg, self.model_path)
        except Exception as exc:                # unreadable (e.g. copied in half-way): try again at the next check
            log.warning("could not load %s yet (%s); retrying at the next check", self.model_path, exc)
            return
        self.model_mtime = mtime                # also for a refused model: warn once, not every check
        if model is not None:
            self.model = model
            log.info("loaded model %s (%s)", self.model_path, model.meta)
        elif self.model is not None:
            log.warning("Keeping the model that was already loaded.")
        else:
            log.warning("Anomaly check-ins stay off until you run `python -m robin train` for this device.")

    # ------------------------------------------------------------------ 3. conversations
    def _converse(self, now: float) -> None:
        if self.active is None and self.queue:
            self.active = self.queue.pop(0)
        c = self.active
        if c is None:
            return
        if not self.robot_online(now):   # pause; the health check already alerts the caregiver
            if c.state == "waiting" and now > c.deadline:
                self.log("conversation", {"name": c.name, "kind": c.kind, "outcome": "robot_offline"}, now)
                self.active = None
            return
        if c.state == "waiting":
            if not c.require_presence or self.present(now):
                self._ask(c, now)
            elif now > c.deadline:
                self._finish(c, now, "missed", "warning" if c.alert_on_no else "info",
                             f"Nobody walked past Robin during the '{c.name}' reminder window.")
        elif c.state == "asked":
            answers = db.button_events_since(self.conn, self.device, c.asked_at)
            if answers:
                self._answered(c, now, answers[0]["value"])
            elif now - c.asked_at > self.cfg["answers"]["timeout_s"]:
                if c.repeats_left > 0:
                    c.repeats_left -= 1
                    c.state = "repeat"
                    c.next_at = now + self.duration_ms(TRACK_REPEAT) / 1000 + 0.5
                    self.say(TRACK_REPEAT)
                else:
                    level = "alert" if c.alert_on_no else "info"
                    self._finish(c, now, "no_answer", level, f"No answer to '{c.name}'. {c.detail}".strip())
        elif c.state == "repeat" and now >= c.next_at:
            self._ask(c, now)

    def _ask(self, c: Conversation, now: float) -> None:
        self.say(c.track, ask=c.ask)
        if c.ask:
            c.state, c.asked_at = "asked", now
            self.log("asked", {"name": c.name, "track": c.track}, now)
        else:
            self._finish(c, now, "delivered", None, f"'{c.name}' was said while someone was present.")

    def _answered(self, c: Conversation, now: float, value: str) -> None:
        if value == "yes":
            self._learn_from_yes(c, now)
            self.say(TRACK_THANKS)
            self._finish(c, now, "yes", "info", f"'{c.name}': answered YES.", after_track=TRACK_THANKS)
        elif c.alert_on_no:
            self.say(TRACK_CALLING_HELP)
            self._finish(c, now, "no", "alert", f"'{c.name}': answered NO. {c.detail}".strip(),
                         after_track=TRACK_CALLING_HELP)
        else:
            self.say(TRACK_NO_PROBLEM)
            self._finish(c, now, "no", "info", f"'{c.name}': answered no (not urgent).",
                         after_track=TRACK_NO_PROBLEM)

    def _finish(self, c: Conversation, now: float, outcome: str, level: str | None, message: str,
                after_track: int | None = None) -> None:
        self.log("conversation", {"name": c.name, "kind": c.kind, "outcome": outcome}, now)
        if level:
            title = f"Robin: {c.name} - {outcome.replace('_', ' ')}"
            self.notifier.send(level, title, message)
        self.active = None
        delay = self.duration_ms(after_track) / 1000 + 1 if after_track else 1
        self.face_after = now + delay

    # ------------------------------------------------------------------ 4. health
    def _health(self, now: float) -> None:
        limit = self.cfg["offline_alert_min"] * 60
        last = db.last_telemetry_ts(self.conn, self.device)
        status = db.latest_status(self.conn, self.device)
        silent = last is not None and now - last > limit
        said_offline = status is not None and status["value"] == "offline" and now - status["ts"] > limit
        if (silent or said_offline) and not self.offline_alerted:
            self.offline_alerted = True
            minutes = (now - last) / 60 if last else self.cfg["offline_alert_min"]
            self.notifier.send("alert", "Robin is offline",
                               f"No data from Robin for {minutes:.0f} minutes. Check power and WiFi.")
        elif self.offline_alerted and last is not None and now - last < 30:
            self.offline_alerted = False
            self.notifier.send("info", "Robin is back online", "Data is flowing again.")

    # ------------------------------------------------------------------ faces
    def _faces(self, now: float) -> None:
        """Resting face: sleepy at night, happy by day. Never sent while Robin is still talking,
        because a face command would cut off the talking animation on the robot."""
        if self.active is not None:
            return
        night = self.is_night(now)
        if self.face_after is not None:
            if now >= self.face_after:
                self.face_after = None
                self.night = night
                self.robot.send("face sleep" if night else "face happy")
            return
        if self.night is None:
            self.night = night            # start() already showed the right face
        elif night != self.night:
            self.night = night
            self.robot.send("face sleep" if night else "face happy")


def run(cfg: dict, clock_offset_s: float = 0.0, stop: threading.Event | None = None) -> None:
    from .mqtt_link import RobotLink
    from .notify import Notifier

    stop = stop or threading.Event()
    conn = db.connect(resolve(cfg, cfg["database"]))
    model_path = model_file(cfg)
    try:
        model = load_model_for(cfg, model_path)
    except Exception as exc:
        log.warning("could not load %s (%s)", model_path, exc)
        model = None
    if model is not None:
        log.info("model loaded: %s", model.meta)
    elif model_path.exists():
        log.warning("Reminders work, but anomaly check-ins stay off until you run `python -m robin train` "
                    "for '%s'.", cfg["device_id"])
    else:
        log.warning("No trained model at %s yet: reminders work, anomaly check-ins are off. "
                    "Collect data, then run `python -m robin train`.", model_path)
    robot = RobotLink(cfg)
    brain = Brain(cfg, conn, robot, Notifier(cfg, conn), model, clock_offset_s)
    time.sleep(1)  # let the MQTT connection settle
    brain.start(time.time())
    if clock_offset_s:
        log.info("DEMO CLOCK: brain thinks it is %s", brain.local(time.time()).strftime("%H:%M"))
    try:
        while not stop.wait(1.0):
            brain.tick(time.time())
    finally:
        robot.close()
