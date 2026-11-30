"""Open dataset: turn a CASAS smart-home log (e.g. Aruba) into Robin's own telemetry rows.

    python -m robin casas-route  data/open/aruba/data                 which motion sensors are on the night toilet route?
    python -m robin casas-import data/open/aruba/data --sensors M004,M005,M007
    python -m robin casas-trips  data/open/aruba/data                 how long is a normal night toilet trip?

ELI5: Aruba has ~30 motion sensors all over the house and writes a line only when one changes
("M004 ON", "M004 OFF"). Robin has ONE PIR on the bedroom-toilet route and writes a summary every
2 s, also when nothing happens. So we pretend there was one Robin standing on her route: we pick the
route's sensors, glue them into one "virtual PIR" (ON when any of them is ON) and write a row every
2 s exactly like robin.ino would have sent it.

One CASAS line (fields separated by spaces or tabs, the activity part is optional):
    2010-11-04 00:03:50.209589 M003 ON Sleeping begin

Row fields, as robin.ino fills them:
    edges    ON messages from the route sensors in these 2 s ("a new movement was seen")
    high_ms  ms of these 2 s the virtual PIR was ON (0..2000)
    pir      virtual PIR state at the end of the 2 s
    light    0: CASAS Aruba has no light sensor. Light features must not be learned from these rows
             (a `source` row in the database says so).
    n=20, boot=1, seq = row number, ms = time since the first row, rssi = empty

Time: CASAS writes wall-clock time. Robin's processing reads the hour with time.localtime(ts), so a
row's ts is chosen so that the laptop's local clock shows CASAS's wall-clock time. Rows are 2 s apart
in real seconds, so there are never duplicated or missing timestamps. Only on the laptop's own
clock-change nights (02:00-03:00, last Sunday of March/October) one CASAS hour is skipped or read twice.

The rows go into their OWN database file (default data/open/<device>.db), so open data never mixes
with Robin's recordings by accident. Train on it with
    python -m robin --device casas-aruba --database data/open/casas-aruba.db train
"""
from __future__ import annotations

import calendar
import logging
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from . import db
from .config import resolve

log = logging.getLogger(__name__)

STEP_S = 2.0               # robin.ino PUBLISH_MS
SAMPLES = 20               # 10 Hz x 2 s
MAX_ON_S = 120.0           # a sensor ON without an OFF for longer than this is treated as a lost OFF
CHUNK_ROWS = 43_200        # one day of rows per database transaction
NIGHT = ("23:00", "06:30")

LINE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})[ T\t]+(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)\s+(\S+)\s+(\S+)(?:\s+(\S+)\s+(begin|end)\b)?",
    re.IGNORECASE,
)


@dataclass
class Event:
    wall: float            # wall-clock seconds (the CASAS date and time read as if it were UTC)
    sensor: str
    value: str             # "ON", "OFF" or anything else (temperature, door OPEN/CLOSE ...)
    activity: str | None = None
    marker: str | None = None   # "begin" / "end"


@dataclass
class ParseResult:
    events: list[Event] = field(default_factory=list)
    unreadable: int = 0
    examples: list[str] = field(default_factory=list)


def wall_seconds(date: str, clock: str) -> float:
    whole, _, frac = clock.partition(".")
    t = time.strptime(f"{date} {whole}", "%Y-%m-%d %H:%M:%S")
    return calendar.timegm(t) + (float("0." + frac) if frac else 0.0)


def wall_text(wall: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(wall))


def motion_value(value: str) -> str | None:
    """CASAS logs contain a few typos such as 'ONc' or 'OFF5'. Motion = starts with ON / OF."""
    v = value.upper()
    if v.startswith("ON"):
        return "ON"
    if v.startswith("OF"):
        return "OFF"
    return None


def parse(path: str | Path) -> ParseResult:
    out = ParseResult()
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            m = LINE.match(line)
            if not m:
                out.unreadable += 1
                if len(out.examples) < 5:
                    out.examples.append(line.rstrip()[:120])
                continue
            date, clock, sensor, value, activity, marker = m.groups()
            try:
                wall = wall_seconds(date, clock)
            except ValueError:
                out.unreadable += 1
                continue
            out.events.append(Event(wall, sensor.upper(), value, activity, marker.lower() if marker else None))
    out.events.sort(key=lambda e: e.wall)   # stable: lines with the same time keep their order
    return out


def episodes(events: list[Event], activity: str) -> list[tuple[float, float]]:
    """(begin, end) wall times of one labelled activity, e.g. Bed_to_Toilet."""
    result, start = [], None
    for e in events:
        if not e.activity or e.activity.lower() != activity.lower():
            continue
        if e.marker == "begin":
            start = e.wall
        elif e.marker == "end" and start is not None:
            result.append((start, e.wall))
            start = None
    return result


def is_night(wall: float) -> bool:
    hm = time.strftime("%H:%M", time.gmtime(wall))
    return hm >= NIGHT[0] or hm < NIGHT[1]


# --------------------------------------------------------------------------------------------
# Which sensors are on the route?
# --------------------------------------------------------------------------------------------
def route_table(events: list[Event], activity: str = "Bed_to_Toilet") -> tuple[list[tuple], int]:
    """Per motion sensor: ON messages inside night episodes of `activity`, and its share of that
    sensor's night ON messages. Sensors high on both are the toilet route."""
    eps = [ep for ep in episodes(events, activity) if is_night(ep[0])]
    starts = np.array([b for b, _ in eps])
    ends = np.array([e for _, e in eps])
    inside, night_total = Counter(), Counter()
    for e in events:
        if motion_value(e.value) != "ON" or not e.sensor.startswith("M") or not is_night(e.wall):
            continue
        night_total[e.sensor] += 1
        i = np.searchsorted(starts, e.wall, side="right") - 1
        if i >= 0 and e.wall <= ends[i]:
            inside[e.sensor] += 1
    rows = [(s, inside[s], night_total[s], inside[s] / night_total[s]) for s in night_total]
    rows.sort(key=lambda r: (-r[1], -r[3]))
    return rows, len(eps)


def print_route(path: str | Path, activity: str = "Bed_to_Toilet", top: int = 12) -> list[tuple]:
    parsed = parse(path)
    rows, n_eps = route_table(parsed.events, activity)
    print(f"{len(parsed.events)} lines read, {parsed.unreadable} unreadable, {n_eps} night '{activity}' episodes")
    print(f"{'sensor':>8} {'ON in episodes':>15} {'ON at night':>12} {'share':>6}")
    for sensor, inside, total, share in rows[:top]:
        print(f"{sensor:>8} {inside:>15} {total:>12} {share:>6.0%}")
    if rows:
        print("Pick the few sensors at the top that you can also find on the floor plan between bedroom and toilet.")
    return rows


# --------------------------------------------------------------------------------------------
# Conversion
# --------------------------------------------------------------------------------------------
def on_intervals(events: list[Event], sensors: set[str], max_on_s: float = MAX_ON_S) -> tuple[np.ndarray, np.ndarray, int]:
    """Wall-time intervals [start, end) when at least one route sensor is ON (the virtual PIR).
    Returns starts, ends and how many ON periods were cut at max_on_s (a lost OFF message)."""
    per_sensor: list[tuple[float, float]] = []
    on_since: dict[str, float] = {}
    capped = 0
    for e in events:
        if e.sensor not in sensors:
            continue
        v = motion_value(e.value)
        if v == "ON" and e.sensor not in on_since:
            on_since[e.sensor] = e.wall
        elif v == "OFF" and e.sensor in on_since:
            start = on_since.pop(e.sensor)
            end = e.wall
            if end - start > max_on_s:
                end, capped = start + max_on_s, capped + 1
            per_sensor.append((start, end))
    for start in on_since.values():          # still ON when the file ends
        per_sensor.append((start, start + max_on_s))
        capped += 1
    per_sensor.sort()
    merged: list[list[float]] = []
    for start, end in per_sensor:            # OR of all route sensors = union of their intervals
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    arr = np.array(merged, dtype=float).reshape(-1, 2)
    return arr[:, 0], arr[:, 1], capped


def _on_time_before(x: np.ndarray, starts: np.ndarray, ends: np.ndarray, cum: np.ndarray) -> np.ndarray:
    """Total ON seconds of the virtual PIR before wall time x (vectorised)."""
    if len(starts) == 0:
        return np.zeros_like(x)
    i = np.searchsorted(starts, x, side="right") - 1
    inside = np.where(i >= 0, np.clip(x - starts[np.maximum(i, 0)], 0, (ends - starts)[np.maximum(i, 0)]), 0.0)
    before = np.where(i >= 0, cum[np.maximum(i, 0)], 0.0)
    return before + inside


def ts_for_wall(wall: float) -> float:
    """Unix time at which the laptop's local clock shows this wall-clock time."""
    return time.mktime(time.gmtime(wall)[:8] + (-1,)) + (wall % 1)


def wall_for_ts(ts: np.ndarray) -> np.ndarray:
    """Inverse of ts_for_wall for many rows: local clock time of each ts, as wall seconds."""
    whole = np.floor(ts)
    offsets = {}
    out = np.empty_like(ts)
    # the local UTC offset only changes twice a year, so compute it per hour and cache it
    hours = (whole // 3600).astype(np.int64)
    for h in np.unique(hours):
        sec = int(h) * 3600
        lt = time.localtime(sec)
        offsets[h] = calendar.timegm(lt) - sec
    out[:] = ts + np.vectorize(offsets.get)(hours)
    return out


def convert(path: str | Path, sensors: list[str], out_db: str | Path, device: str,
            start: str | None = None, end: str | None = None, max_on_s: float = MAX_ON_S) -> dict:
    sensors_set = {s.strip().upper() for s in sensors if s.strip()}
    if not sensors_set:
        raise ValueError("give the route sensors, e.g. --sensors M004,M005 (see: python -m robin casas-route FILE)")
    parsed = parse(path)
    if not parsed.events:
        raise ValueError(f"no readable CASAS lines in {path} (first unreadable: {parsed.examples[:1]})")
    known = {e.sensor for e in parsed.events}
    missing = sorted(sensors_set - known)
    if missing:
        raise ValueError(f"sensors not in the file: {missing}")

    first_wall, last_wall = parsed.events[0].wall, parsed.events[-1].wall
    if start:
        first_wall = max(first_wall, wall_seconds(start, "00:00:00"))
    if end:
        last_wall = min(last_wall, wall_seconds(end, "00:00:00"))
    if last_wall <= first_wall:
        raise ValueError("nothing to convert between --start and --end")

    starts, ends, capped = on_intervals(parsed.events, sensors_set, max_on_s)
    cum = np.concatenate([[0.0], np.cumsum(ends - starts)])[:-1]
    on_walls = np.array([e.wall for e in parsed.events
                         if e.sensor in sensors_set and motion_value(e.value) == "ON"], dtype=float)

    ts_first, ts_last = ts_for_wall(first_wall), ts_for_wall(last_wall)
    ts0 = ts_first + STEP_S                     # row k covers the 2 s that end at ts0 + 2k
    n_rows = int((ts_last - ts_first) // STEP_S) + 1   # the last row ends after the last line

    out_db = Path(out_db)
    out_db.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(out_db)
    already = conn.execute("SELECT COUNT(*) FROM telemetry WHERE device=?", (device,)).fetchone()[0]
    if already:
        conn.close()
        raise ValueError(f"{out_db} already has {already} rows for '{device}'. Delete the file or use another --device.")
    conn.execute("CREATE TABLE IF NOT EXISTS source (device TEXT PRIMARY KEY, file TEXT, sensors TEXT, "
                 "light_measured INTEGER, first_wall TEXT, last_wall TEXT, rows INTEGER, created REAL)")

    edges_total = 0
    for chunk_start in range(0, n_rows, CHUNK_ROWS):
        k = np.arange(chunk_start, min(n_rows, chunk_start + CHUNK_ROWS))
        ts = ts0 + k * STEP_S
        w_end = wall_for_ts(ts)
        w_start = w_end - STEP_S
        edges = np.searchsorted(on_walls, w_end, side="left") - np.searchsorted(on_walls, w_start, side="left")
        high = _on_time_before(w_end, starts, ends, cum) - _on_time_before(w_start, starts, ends, cum)
        high_ms = np.clip(np.rint(high * 1000), 0, STEP_S * 1000).astype(int)
        if len(starts):
            i = np.searchsorted(starts, w_end, side="right") - 1
            pir = (i >= 0) & (w_end < ends[np.maximum(i, 0)])
        else:
            pir = np.zeros(len(k), dtype=bool)
        dev_ms = ((ts - ts0) * 1000 + STEP_S * 1000).astype(np.int64)
        edges_total += int(edges.sum())
        rows = zip([device] * len(k), ts.tolist(), [1] * len(k), k.tolist(), dev_ms.tolist(),
                   [SAMPLES] * len(k), pir.astype(int).tolist(), edges.tolist(), high_ms.tolist(),
                   [0] * len(k), [None] * len(k))
        with conn:
            conn.executemany("INSERT INTO telemetry (device, ts, boot, seq, dev_ms, n, pir, edges, high_ms, light, rssi)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)

    with conn:
        conn.execute("INSERT OR REPLACE INTO source VALUES (?,?,?,?,?,?,?,?)",
                     (device, str(path), ",".join(sorted(sensors_set)), 0,
                      wall_text(first_wall), wall_text(last_wall), n_rows, time.time()))
    conn.close()
    route_on_in_range = int(((on_walls >= first_wall) & (on_walls <= last_wall)).sum())
    return {
        "file": str(path),
        "lines_read": len(parsed.events),
        "unreadable_lines": parsed.unreadable,
        "first_line": wall_text(parsed.events[0].wall),
        "last_line": wall_text(parsed.events[-1].wall),
        "converted_from": wall_text(first_wall),
        "converted_to": wall_text(last_wall),
        "route_sensors": ",".join(sorted(sensors_set)),
        "route_on_messages": route_on_in_range,
        "edges_stored": edges_total,
        "on_periods_cut_at_max": capped,
        "rows": n_rows,
        "expected_rows": int((last_wall - first_wall) // STEP_S) + 1,
        "database": str(out_db),
        "device": device,
    }


def run_import(cfg: dict, path: str, sensors: str, device: str, out: str | None,
               start: str | None, end: str | None) -> dict:
    out_db = resolve(cfg, out or f"data/open/{device}.db")
    t0 = time.time()
    result = convert(path, sensors.split(","), out_db, device, start, end)
    result["seconds"] = round(time.time() - t0, 1)
    print(f"CASAS import into {result['database']} as device '{device}'")
    for k, v in result.items():
        print(f"{k:>22}: {v}")
    print(f"Train on it: python -m robin --device {device} --database {result['database']} train")
    return result


def describe(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def peek(db_path: str | Path, device: str, wall_from: str, wall_to: str) -> list[sqlite3.Row]:
    """Rows between two local clock times, for checking an episode by hand (TEST-09)."""
    conn = db.connect(db_path)
    a = ts_for_wall(wall_seconds(*wall_from.split(" ")))
    b = ts_for_wall(wall_seconds(*wall_to.split(" ")))
    rows = conn.execute("SELECT ts, pir, edges, high_ms FROM telemetry WHERE device=? AND ts BETWEEN ? AND ? ORDER BY ts",
                        (device, a, b)).fetchall()
    conn.close()
    for r in rows:
        if r["edges"] or r["high_ms"]:
            print(f"{describe(r['ts'])}  pir={r['pir']}  edges={r['edges']}  high_ms={r['high_ms']}")
    return rows


# --------------------------------------------------------------------------------------------
# How long is a normal night toilet trip? (sets anomaly.trip_limit_min for Robin's own home)
# --------------------------------------------------------------------------------------------
TRIP_QUANTILE = 0.99
TRIP_MARGIN = 1.2      # same idea as the inactivity limit: longer than ~ever seen, plus 20 %


def trip_profile(events: list[Event], activity: str = "Bed_to_Toilet") -> dict:
    minutes = np.array([(e - b) / 60 for b, e in episodes(events, activity) if is_night(b)])
    if len(minutes) == 0:
        raise ValueError(f"no night '{activity}' episodes in the file")
    p99 = float(np.quantile(minutes, TRIP_QUANTILE))
    sleep = episodes(events, "Sleeping")

    def hour(w):
        return time.gmtime(w).tm_hour + time.gmtime(w).tm_min / 60

    begins = [hour(b) - 24 if hour(b) > 12 else hour(b) for b, _ in sleep]    # 23:30 -> -0.5
    ends = [hour(e) for _, e in sleep]
    if sleep:
        rule_hours = [int(np.ceil(np.median(begins))) % 24, int(np.floor(np.median(ends))) - 1]
        begin_txt = time.strftime("%H:%M", time.gmtime(float(np.median(begins)) % 24 * 3600))
        end_txt = time.strftime("%H:%M", time.gmtime(float(np.median(ends)) * 3600))
    else:
        rule_hours, begin_txt, end_txt = [1, 5], None, None
    return {
        "trips": int(len(minutes)),
        "median_min": round(float(np.median(minutes)), 1),
        "p90_min": round(float(np.quantile(minutes, 0.9)), 1),
        "p99_min": round(p99, 1),
        "max_min": round(float(minutes.max()), 1),
        "trip_limit_min": round(p99 * TRIP_MARGIN, 1),
        "sleep_begin_median": begin_txt,
        "sleep_end_median": end_txt,
        "trip_rule_hours": rule_hours,   # whole hours inside her usual sleep, ending one hour before waking
    }


def print_trips(path: str | Path, activity: str = "Bed_to_Toilet") -> dict:
    result = trip_profile(parse(path).events, activity)
    print(f"Night '{activity}' episodes in {path}")
    for k, v in result.items():
        print(f"{k:>16}: {v}")
    print(f"Starting point (p99 x 1.2): trip_limit_min {result['trip_limit_min']}, trip_rule_hours {result['trip_rule_hours']}."
          f" `python -m robin tune` compares this with other limits on held-out nights and picks the deployed one.")
    return result
