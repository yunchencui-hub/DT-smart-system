"""Loads config.yaml on top of sensible defaults, so a missing key never crashes the system."""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "device_id": "robin-01",
    "mqtt": {"host": "127.0.0.1", "port": 1883, "username": "", "password": ""},
    "database": "data/robin.db",
    "location": {"latitude": 51.44, "longitude": 5.48},
    "caregiver": {"ntfy_topic": "", "ntfy_server": "https://ntfy.sh"},
    "audio": {"durations_file": "../audio/en/durations.json", "volume": 20},
    "reminders": [],
    "presence": {"recent_motion_s": 120},
    "answers": {"timeout_s": 60, "repeats": 1},
    "anomaly": {
        "model_path": "models/anomaly-{device}.joblib",   # {device} = device_id: robot and simulator never share
        "window_min": 10,
        "check_every_s": 60,
        "cooldown_min": 60,
        "night_start": "23:00",
        "night_end": "06:30",
        "trip_limit_min": 10.4,     # night trip rule: longest Aruba night trip x 1.2 (chosen by `python -m robin tune`)
        "trip_rule_hours": [1, 5],  # ... only from 01:00 to 05:00 (her core sleep; tune: 0.3 vs 2.7 false nights/month)
        "trip_feature": True,       # the forest also gets the stretch length (tune: catches more at every setting)
        "contamination": 0.005,     # forest: expected share of unusual windows (tune: 0.6 extra false nights/month)
        # personal episode model (`python -m robin personal`, 30 Nov 2026): learned from Robin's own data
        "episode_model_path": "models/episodes-{device}.joblib",
        "episode_gap_s": 180,       # a pause up to 3 min keeps one movement episode
        "night_detector": "episodes",   # at night: "episodes" (personal model) or "windows" (old 10-min forest)
        "trip_rule": False,         # also run the trip rule NEXT TO the episode model (off: 4 check-ins/night, reports/personal)
    },
    "weather": {"enabled": False, "poll_every_min": 30, "hot_day_c": 25, "hot_day_reminder_time": "14:00"},
    "offline_alert_min": 5,
}


def _merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(path: str | Path | None = "config.yaml") -> dict:
    """Returns the merged config. Relative paths inside it are resolved against the config's folder."""
    user: dict = {}
    base_dir = Path.cwd()
    if path is not None and Path(path).exists():
        user = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        base_dir = Path(path).resolve().parent
    cfg = _merge(DEFAULTS, user)
    cfg["device_id"] = str(cfg["device_id"])      # `device_id: 42` in YAML is a number; topics and files need text
    cfg["_base_dir"] = str(base_dir)
    return cfg


def resolve(cfg: dict, relative: str) -> Path:
    """Turns a path from the config into an absolute path (relative to config.yaml's folder)."""
    p = Path(relative)
    return p if p.is_absolute() else Path(cfg.get("_base_dir", ".")) / p


def _file_safe(name: str) -> str:
    """The device_id as part of a file name (Windows forbids characters such as : * ? in names)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(name))


def model_file(cfg: dict) -> Path:
    """Where the anomaly model of this device lives ({device} in model_path becomes the device_id)."""
    return resolve(cfg, cfg["anomaly"]["model_path"].replace("{device}", _file_safe(cfg["device_id"])))


def episode_model_file(cfg: dict) -> Path:
    """Where the personal episode model of this device lives (`python -m robin personal` writes it)."""
    path = cfg["anomaly"].get("episode_model_path", "models/episodes-{device}.joblib")
    return resolve(cfg, path.replace("{device}", _file_safe(cfg["device_id"])))


def report_dir(cfg: dict) -> Path:
    """reports/ for a real robot; reports/<device>/ for the simulator and open datasets (casas-…),
    so dry runs and open data never overwrite your robot's evidence."""
    device = str(cfg["device_id"])
    own_folder = device.startswith(("sim", "casas"))
    return resolve(cfg, f"reports/{_file_safe(device)}" if own_folder else "reports")


def topic(cfg: dict, leaf: str, device: str | None = None) -> str:
    return f"robin/{device or cfg['device_id']}/{leaf}"
