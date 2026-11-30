"""Logbook: a plain-text history of the data collection, written next to the database.

    data/logbook/<device>/2026-11-09.csv   every stored reading of that day, added the moment it arrives
    data/logbook/<device>/logbook.txt      one line per hour, plus every button press, every unplug/replug
                                           (ROBOT STARTED / OFFLINE / ONLINE, and how long the readings stopped),
                                           rejected message and every start/stop of the laptop program

Why text next to SQLite? The database is what the model trains on. These files are the human-readable
history for the test plan (open them in Notepad or Excel) and a second copy if the database ever breaks.
Append-only: lines are added, never changed. Everything is local time, like the rest of Robin.

Windows note: Excel locks a CSV while it is open. Then writing fails, so lines wait in memory and are
written as soon as the file is free again. Nothing is lost and ingest keeps running.
"""
from __future__ import annotations

import csv
import io
import logging
import threading
import time
from collections import Counter
from pathlib import Path

from .config import _file_safe, resolve
from .processing import SAMPLE_MS, load_telemetry, quality_report

log = logging.getLogger(__name__)

GAP_S = 10          # readings normally arrive every 2 s; a longer silence is written down as a gap

STATUS_TEXT = {
    "online": "ROBOT ONLINE   (connected to the laptop)",
    "offline": "ROBOT OFFLINE  (unplugged, no power, or Wi-Fi lost)",
}

CSV_HEADER = ["local_time", "unix_ts", "boot", "seq", "n", "pir", "edges", "high_ms",
              "motion_pct", "light_raw", "light_pct", "rssi"]


def local(ts: float, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return time.strftime(fmt, time.localtime(ts))


class Logbook:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()                     # MQTT thread and the hourly timer both write
        self._pending: dict[Path, list[str]] = {}          # text waiting because a file was locked
        self._warned: set[Path] = set()
        self._last_reading: float | None = None

    @classmethod
    def for_device(cls, cfg: dict, device: str) -> "Logbook":
        return cls(resolve(cfg, f"data/logbook/{_file_safe(device)}"))

    # ------------------------------------------------------------------ writing
    def _append(self, path: Path, text: str, header: str | None = None) -> None:
        with self._lock:
            waiting = self._pending.setdefault(path, [])
            waiting.append(text)
            try:
                new_file = not path.exists()
                with path.open("a", encoding="utf-8", newline="") as f:
                    if new_file and header:
                        f.write(header)
                    f.write("".join(waiting))
                waiting.clear()
                self._warned.discard(path)
            except OSError as exc:                        # e.g. PermissionError: open in Excel
                if path not in self._warned:
                    log.warning("logbook: can't write %s (%s). Keeping %d line(s) in memory until it's free.",
                                path.name, exc, len(waiting))
                    self._warned.add(path)

    def note(self, text: str, ts: float | None = None) -> None:
        """One line in logbook.txt, e.g. 'button yes' or 'robot offline'."""
        ts = time.time() if ts is None else ts
        self._append(self.folder / "logbook.txt", f"{local(ts)}  {text}\n")

    def status(self, value: str, ts: float) -> None:
        self.note(STATUS_TEXT.get(value, f"robot status: {value}"), ts)

    def event(self, kind: str, value: str, ts: float) -> None:
        if kind == "boot":
            self.note(f"ROBOT STARTED  (power on / USB plugged in), firmware {value}", ts)
        else:
            self.note(f"{kind} {value}".strip(), ts)

    def telemetry(self, ts: float, p: dict) -> None:
        """One stored reading -> one row in today's CSV (and a GAP line when readings had stopped)."""
        last, self._last_reading = self._last_reading, ts
        if last is not None and ts - last > GAP_S:
            self.note(f"GAP            no readings for {_duration(ts - last)} ({local(last, '%H:%M:%S')} -> "
                      f"{local(ts, '%H:%M:%S')})", ts)
        n = max(1, int(p["n"]))
        row = [local(ts), f"{ts:.3f}", p["boot"], p["seq"], p["n"], p["pir"], p["edges"], p["high_ms"],
               round(100.0 * p["high_ms"] / (n * SAMPLE_MS), 1), p["light"], round(p["light"] / 1023 * 100, 1),
               "" if p.get("rssi") is None else p["rssi"]]
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(row)
        self._append(self.folder / f"{local(ts, '%Y-%m-%d')}.csv", buf.getvalue(),
                     header=",".join(CSV_HEADER) + "\n")

    # ------------------------------------------------------------------ the hourly line
    def hour(self, conn, device: str, start: float, end: float) -> dict:
        stats = hour_stats(conn, device, start, end)
        stats["verdict"] = hour_verdict(stats)
        self._append(self.folder / "logbook.txt", format_hour(stats))
        return stats


def _duration(seconds: float) -> str:
    m, s = divmod(int(round(seconds)), 60)
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min" if h else f"{m} min {s:02d} s" if m else f"{s} s"


def hour_stats(conn, device: str, start: float, end: float) -> dict:
    """Everything worth knowing about one hour, from the database."""
    raw = load_telemetry(conn, device, start, end)
    q = quality_report(raw)
    stats = {"start": start, "end": end, **q}
    if len(raw):
        samples = float(raw["n"].sum())
        stats["motion_pct"] = round(100.0 * float(raw["high_ms"].sum()) / (samples * SAMPLE_MS), 1)
        stats["light_pct"] = round(float(raw["light"].mean()) / 1023 * 100, 1)
        stats["coverage_pct"] = round(100.0 * len(raw) * 2.0 / (end - start), 1)   # firmware sends every 2 s
    else:
        stats.update(motion_pct=None, light_pct=None, coverage_pct=0.0)

    def rows(sql: str):
        return conn.execute(sql, (device, start, end)).fetchall()

    stats["buttons"] = Counter(r["value"] for r in rows(
        "SELECT value FROM events WHERE device=? AND type='button' AND ts_event>=? AND ts_event<?"))
    stats["offline_msgs"] = len(rows(
        "SELECT id FROM status WHERE device=? AND value='offline' AND ts>=? AND ts<?"))
    stats["actions"] = Counter(r["kind"] for r in rows(
        "SELECT kind FROM actions WHERE device=? AND ts>=? AND ts<?"))
    return stats


def hour_verdict(stats: dict) -> str:
    """'OK' or 'CHECK: <reason>' for one hour of data, so a bad hour stands out in the logbook.

    stats has (see hour_stats): messages, lost, loss_pct, reboots, interval_max_s, samples_per_msg_mean,
    coverage_pct (share of the hour that has data, 100 = a message every 2 s), motion_pct, light_pct,
    rssi_median_dbm, offline_msgs, buttons, actions. An hour with no data has messages == 0 and few other keys.
    """
    if not stats.get("messages"):
        return "CHECK: no data"
    reasons = []
    if stats.get("reboots"):
        reasons.append(f"robot restarted {stats['reboots']}x")
    if (stats.get("loss_pct") or 0) > 2:
        reasons.append(f"lost {stats['loss_pct']}%")
    if (stats.get("coverage_pct") or 0) < 90:
        reasons.append(f"data for only {stats.get('coverage_pct', 0)}% of the hour")
    if (stats.get("interval_max_s") or 0) > 10:
        reasons.append(f"a gap of {stats['interval_max_s']:.0f} s")
    if stats.get("offline_msgs"):
        reasons.append("robot went offline")
    rssi = stats.get("rssi_median_dbm")
    if rssi is not None and rssi < -80:
        reasons.append(f"weak Wi-Fi ({rssi:.0f} dBm)")
    return "CHECK: " + "; ".join(reasons) if reasons else "OK"


def format_hour(s: dict) -> str:
    head = f"{local(s['start'], '%Y-%m-%d %H:%M')}-{local(s['end'], '%H:%M')}  HOUR  {s['verdict']:<6}"
    if not s.get("messages"):
        return f"{head}  no data\n"
    parts = [
        f"msgs {s['messages']}/{s['expected_by_seq']} (cover {s['coverage_pct']}%)",
        f"lost {s['loss_pct']}%",
        f"reboots {s['reboots']}",
        f"motion {s['motion_pct']}%",
        f"light {s['light_pct']}%",
    ]
    if s.get("rssi_median_dbm") is not None:
        parts.append(f"rssi {s['rssi_median_dbm']:.0f}")
    if s["offline_msgs"]:
        parts.append(f"offline x{s['offline_msgs']}")
    if s["buttons"]:
        parts.append("buttons " + " ".join(f"{k}x{v}" for k, v in sorted(s["buttons"].items())))
    if s["actions"]:
        parts.append("actions " + " ".join(f"{k}x{v}" for k, v in sorted(s["actions"].items())))
    return f"{head}  " + "  ".join(parts) + "\n"
