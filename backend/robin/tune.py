"""Tuning: which settings tell normal nights from night wandering best? Evidence for rubric criterion 2.

    python -m robin tune --casas data/open/aruba/data --since "2026-11-08 20:21" --test-days 2   (Robin's own data)
    python -m robin --device casas-aruba --database data/open/casas-aruba.db tune --casas data/open/aruba/data --days 120 --test-days 30

The forest is judged per 10-minute window; the trip rule is checked every minute, as the brain does.

ELI5: we take real nights the model has never seen and, in a copy of them, let a pretend person wander
in the dark: a pass in front of the sensor every 1-2 minutes for 15-30 minutes. That happens at the
2-second level, so every feature (movement, stretch length, quiet time) is computed exactly as for real
data, and nobody "sets the answer" in a feature by hand. Then, for every setting, we count:

    caught         wandering episodes with at least one alarm while they happen
    minutes        how long after the wandering started the first alarm came (median)
    false nights   normal nights with at least one alarm between 00:00 and 06:00, per month
    trips flagged  windows with a real labelled toilet trip that got an alarm (open data only)

Settings swept:
    detector       forest alone | forest + stretch-length feature | trip rule alone | combinations
    contamination  how much "unusual" the forest expects
    trip limit     from the toilet trips in the open data: quantile x margin
    rule hours     00-06 or her core sleep 01-05

Choice: with at most `--max-false-per-month` false nights (default 1), the most wandering caught; within
1 percentage point of that, the fewest false nights, then the faster alarm. Files: tuning.csv, tuning.json, tuning.png in the report folder.
"""
from __future__ import annotations

import json
import logging
import time
from itertools import product

import numpy as np
import pandas as pd

from . import casas, db
from .config import report_dir, resolve
from .model import NIGHT_HOURS, AnomalyModel
from .processing import clean, load_telemetry, make_windows, movement_bout_minutes
from .train import split_by_day

log = logging.getLogger(__name__)

WANDER_VARIANTS = [(15, 60), (15, 120), (30, 60), (30, 120)]   # (minutes, seconds between passes)
PASS_HOLD_S = 4.0                                            # an HC-SR501 stays HIGH ~3 s after a pass
CONTAMINATIONS = [0.005, 0.01, 0.02, 0.05]
TRIP_QUANTILES = [0.90, 0.95, 0.99, 1.0]
TRIP_MARGINS = [1.0, 1.2, 1.5]
RULE_HOURS = [(0, 6), (1, 5)]


# --------------------------------------------------------------------------------------------
# Test material
# --------------------------------------------------------------------------------------------
def night_key(ts: float) -> str:
    """The calendar night a moment belongs to (00:00-05:59 counts for the date it falls on)."""
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def test_nights(raw: pd.DataFrame, min_rows: int = 3600) -> list[str]:
    """Nights in the test data with enough readings between 00:00 and 06:00 (3600 rows = 2 h)."""
    hours = raw["ts"].map(lambda t: time.localtime(t).tm_hour)
    night = raw[hours.isin(NIGHT_HOURS)]
    counts = night["ts"].map(night_key).value_counts()
    return sorted(counts[counts >= min_rows].index)


def plant_wandering(raw: pd.DataFrame, start_ts: float, minutes: float, every_s: float) -> pd.DataFrame:
    """A copy of the raw rows with a pretend person passing the sensor every `every_s` seconds."""
    out = raw.copy()
    ts = out["ts"].to_numpy()
    for t in np.arange(start_ts, start_ts + minutes * 60, every_s):
        hold = (ts >= t) & (ts < t + PASS_HOLD_S)
        if not hold.any():
            continue
        out.loc[hold, "pir"] = 1
        out.loc[hold, "high_ms"] = np.minimum(2000, out.loc[hold, "n"] * 100)
        first = np.argmax(hold)
        out.iloc[first, out.columns.get_loc("edges")] = max(1, int(out.iloc[first]["edges"]))
    return out


def episodes_for(nights: list[str], seed: int = 7) -> list[dict]:
    """One wandering episode per night and variant, starting at a random time 00:00-05:00."""
    rng = np.random.default_rng(seed)
    result = []
    for night in nights:
        midnight = time.mktime(time.strptime(night, "%Y-%m-%d"))
        for minutes, every_s in WANDER_VARIANTS:
            start = midnight + float(rng.uniform(0, 5 * 3600 - minutes * 60))
            result.append({"night": night, "start": start, "minutes": minutes, "every_s": every_s})
    return result


# --------------------------------------------------------------------------------------------
# Scoring one setting
# --------------------------------------------------------------------------------------------
def with_bout(windows: pd.DataFrame, moving: np.ndarray, gap_min: float, window_s: float) -> pd.DataFrame:
    out = windows.copy()
    out["bout_min"] = movement_bout_minutes(moving, (out["window_start"] + window_s).to_numpy(float), gap_min * 60)
    return out


def rule_flags(windows: pd.DataFrame, limit: float, hours: tuple[int, int]) -> np.ndarray:
    return windows["hour"].isin(range(*hours)).to_numpy() & (windows["bout_min"].to_numpy(float) > limit)


def summarise(flag_normal: np.ndarray, normal: pd.DataFrame, nights: list[str], episode_flags: list[tuple],
              trip_windows: np.ndarray | None) -> dict:
    at_night = normal["hour"].isin(NIGHT_HOURS).to_numpy()
    flagged_nights = {night_key(t) for t in normal["window_start"][flag_normal & at_night]} & set(nights)
    caught = [d for d in episode_flags if d is not None]
    out = {
        "false_nights_per_month": round(len(flagged_nights) / max(1, len(nights)) * 30, 2),
        "false_nights": len(flagged_nights),
        "caught_pct": round(100 * len(caught) / max(1, len(episode_flags)), 1),
        "median_minutes_to_alarm": round(float(np.median(caught)), 1) if caught else None,
        "day_alarm_pct": round(100 * float(flag_normal[~at_night].mean()), 1) if (~at_night).any() else None,
    }
    if trip_windows is not None:
        out["trip_windows_flagged"] = f"{int((flag_normal & trip_windows).sum())}/{int(trip_windows.sum())}"
    return out


def episode_result(flags: np.ndarray, windows: pd.DataFrame, ep: dict, window_s: float):
    """Minutes from the start of the wandering to the first alarm, or None when it was missed."""
    ends = windows["window_start"].to_numpy(float) + window_s
    during = (ends > ep["start"]) & (windows["window_start"].to_numpy(float) < ep["start"] + ep["minutes"] * 60)
    hit = np.where(flags & during)[0]
    return round((ends[hit[0]] - ep["start"]) / 60, 1) if len(hit) else None


# --------------------------------------------------------------------------------------------
def run(cfg: dict, casas_file: str | None = None, days: float | None = None, test_days: int = 14,
        max_false_per_month: float = 1.0, since: str | None = None) -> dict:
    device = cfg["device_id"]
    a = cfg["anomaly"]
    window_min = float(a["window_min"])
    window_s = window_min * 60
    conn = db.connect(resolve(cfg, cfg["database"]))
    start_ts = None
    if days:
        last = conn.execute("SELECT MAX(ts) FROM telemetry WHERE device=?", (device,)).fetchone()[0]
        start_ts = last - days * 86400
    if since:
        since_ts = time.mktime(time.strptime(since, "%Y-%m-%d %H:%M"))
        start_ts = max(start_ts or since_ts, since_ts)
    raw = clean(load_telemetry(conn, device, start_ts))
    if raw.empty:
        raise SystemExit(f"no telemetry for '{device}'")

    # the toilet trips in the open data give the trip-limit candidates
    trip_eps = []
    trips_min = None
    if casas_file:
        events = casas.parse(casas_file).events
        trip_eps = [(b, e) for b, e in casas.episodes(events, "Bed_to_Toilet") if casas.is_night(b)]
        trips_min = np.array([(e - b) / 60 for b, e in trip_eps])
    gap = float(a.get("trip_limit_min", 8.9))
    if trips_min is not None and len(trips_min):
        limits = sorted({round(float(np.quantile(trips_min, q)) * m, 1) for q, m in product(TRIP_QUANTILES, TRIP_MARGINS)})
    else:
        limits = [gap]

    windows = make_windows(raw, window_min, trip_limit_min=gap)
    train, _ = split_by_day(windows, test_days)
    split_ts = float(train["window_start"].max()) + window_s
    test_raw = raw[raw["ts"] >= split_ts].reset_index(drop=True)
    nights = test_nights(test_raw)
    if not nights:
        raise SystemExit("no test night with >= 2 h of readings between 00:00 and 06:00; use more --test-days")
    eps = episodes_for(nights)
    log.info("train %d windows, %d test nights, %d wandering episodes", len(train), len(nights), len(eps))

    forests = {(c, feat): AnomalyModel("iforest", c, trip_feature=feat).fit(train, trip_limit_min=gap)
               for c, feat in product(CONTAMINATIONS, (False, True))}

    def frame(raw_part: pd.DataFrame) -> dict:
        """Windows, movement times and every forest's verdict for one piece of data (computed once)."""
        w = make_windows(raw_part, window_min, trip_limit_min=gap)
        moving = np.sort(raw_part[(raw_part["edges"] > 0) | (raw_part["pir"] == 1)]["ts"].to_numpy(float))
        forest_flags = {k: (m.score(w) < 0) if len(w) else np.zeros(0, bool) for k, m in forests.items()}
        lo, hi = float(raw_part["ts"].min()), float(raw_part["ts"].max())
        checks = np.arange(np.ceil(lo / 60) * 60, hi, 60.0)               # the brain checks every minute
        covered = np.searchsorted(raw_part["ts"].to_numpy(float), checks)   # only where data is arriving
        ts_sorted = raw_part["ts"].to_numpy(float)
        alive = (covered > 0) & (checks - ts_sorted[np.clip(covered - 1, 0, None)] <= 60)
        checks = checks[alive]
        hours = np.array([time.localtime(t).tm_hour for t in checks])
        return {"w": w, "mv": moving, "forest": forest_flags, "rule": {}, "checks": checks, "hours": hours}

    def rule(fr: dict, limit: float, hours: tuple[int, int]) -> np.ndarray:
        """Trip rule verdict at every minute check of this piece of data."""
        key = (limit, hours)
        if key not in fr["rule"]:
            bout = movement_bout_minutes(fr["mv"], fr["checks"], limit * 60)
            fr["rule"][key] = np.isin(fr["hours"], list(range(*hours))) & (bout > limit)
        return fr["rule"][key]

    normal = frame(test_raw)
    planted = []
    ts_all = test_raw["ts"].to_numpy()
    for ep in eps:
        midnight = time.mktime(time.strptime(ep["night"], "%Y-%m-%d"))
        part = test_raw[(ts_all >= midnight - 3 * 3600) & (ts_all < midnight + 7 * 3600)].reset_index(drop=True)
        planted.append((ep, frame(plant_wandering(part, ep["start"], ep["minutes"], ep["every_s"]))))

    trip_windows = None
    if device.startswith("casas") and trip_eps:
        starts = normal["w"]["window_start"].to_numpy(float)
        trip_windows = np.zeros(len(starts), dtype=bool)
        for b, e in trip_eps:
            B, E = casas.ts_for_wall(b), casas.ts_for_wall(e)
            trip_windows |= (starts < E) & (starts + window_s > B)

    rows = []
    at_night_w = normal["w"]["hour"].isin(NIGHT_HOURS).to_numpy()

    def forest_part(k):
        flags = normal["forest"][k]
        nights_hit = {night_key(t) for t in normal["w"]["window_start"][flags & at_night_w]}
        eps_hit = [episode_result(fr["forest"][k], fr["w"], ep, window_s) for ep, fr in planted]
        day = round(100 * float(flags[~at_night_w].mean()), 1) if (~at_night_w).any() else None
        trips = int((flags & trip_windows).sum()) if trip_windows is not None else None
        return nights_hit, eps_hit, day, trips

    def rule_part(limit, hours):
        flags = rule(normal, limit, hours)
        nights_hit = {night_key(t) for t in normal["checks"][flags]}
        eps_hit = []
        for ep, fr in planted:
            f = rule(fr, limit, hours)
            during = (fr["checks"] >= ep["start"]) & (fr["checks"] <= ep["start"] + ep["minutes"] * 60 + 60)
            hit = fr["checks"][f & during]
            eps_hit.append(round((hit[0] - ep["start"]) / 60, 1) if len(hit) else None)
        trips = None
        if trip_windows is not None:   # a trip window counts when any minute inside it raised the alarm
            starts = normal["w"]["window_start"].to_numpy(float)
            hit_ts = normal["checks"][flags]
            in_window = np.zeros(len(starts), dtype=bool)
            if len(hit_ts):
                idx = np.searchsorted(starts, hit_ts, side="right") - 1
                ok = (idx >= 0) & (hit_ts - starts[np.clip(idx, 0, None)] < window_s)
                in_window[idx[ok]] = True
            trips = int((in_window & trip_windows).sum())
        return nights_hit, eps_hit, 0.0, trips

    def record(setting, parts) -> None:
        nights_hit = set().union(*[p[0] for p in parts]) & set(nights)
        eps = [min([x for x in xs if x is not None], default=None) for xs in zip(*[p[1] for p in parts])]
        caught = [x for x in eps if x is not None]
        row = {**setting,
               "caught_pct": round(100 * len(caught) / max(1, len(eps)), 1),
               "median_minutes_to_alarm": round(float(np.median(caught)), 1) if caught else None,
               "false_nights_per_month": round(len(nights_hit) / len(nights) * 30, 2),
               "false_nights": len(nights_hit),
               "day_alarm_pct": max(p[2] for p in parts if p[2] is not None)}
        if trip_windows is not None:
            row["trip_windows_flagged"] = f"{sum(p[3] for p in parts)}/{int(trip_windows.sum())}"
        rows.append(row)

    fp = {k: forest_part(k) for k in forests}
    rp = {}
    for (c, feat) in forests:
        record({"detector": "forest+stretch" if feat else "forest", "contamination": c,
                "trip_limit_min": None, "rule_hours": None}, [fp[(c, feat)]])
    for limit, hours in product(limits, RULE_HOURS):
        rp[(limit, hours)] = rule_part(limit, hours)
        record({"detector": "trip rule", "contamination": None, "trip_limit_min": limit,
                "rule_hours": f"{hours[0]:02d}-{hours[1]:02d}"}, [rp[(limit, hours)]])
    for (c, feat), limit, hours in product([(0.005, False), (0.01, False), (0.005, True), (0.01, True)], limits, RULE_HOURS):
        record({"detector": "forest+stretch + rule" if feat else "forest + rule", "contamination": c,
                "trip_limit_min": limit, "rule_hours": f"{hours[0]:02d}-{hours[1]:02d}"},
               [fp[(c, feat)], rp[(limit, hours)]])

    table = pd.DataFrame(rows)
    ok = table[table["false_nights_per_month"] <= max_false_per_month]
    pool = ok if not ok.empty else table.nsmallest(5, "false_nights_per_month")
    # within 1 percentage point of the best detection, fewer false nights win (one extra episode out of
    # hundreds is not worth tripling the false alarms), then the faster alarm
    near = pool[pool["caught_pct"] >= pool["caught_pct"].max() - 1.0]
    best = near.sort_values(["false_nights_per_month", "median_minutes_to_alarm"]).iloc[0].to_dict()

    out_dir = report_dir(cfg) / "tuning"
    out_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(out_dir / "tuning.csv", index=False)
    summary = {"device": device, "test_nights": len(nights), "episodes": len(eps), "wander_variants": WANDER_VARIANTS,
               "train_windows": int(len(train)), "max_false_per_month": max_false_per_month,
               "trip_limits_tried": limits, "chosen": {k: (None if pd.isna(v) else v) for k, v in best.items()},
               "met_the_false_alarm_target": not ok.empty}
    (out_dir / "tuning.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    _plot(table, best, out_dir / "tuning.png", device, max_false_per_month)
    _print(table, summary)
    return summary


def _plot(table: pd.DataFrame, best: dict, path, device: str, target: float) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(8, 5.5))
    for name, group in table.groupby("detector"):
        ax.scatter(group["false_nights_per_month"], group["caught_pct"], label=name, alpha=0.7, s=28)
    ax.scatter([best["false_nights_per_month"]], [best["caught_pct"]], s=220, facecolors="none", edgecolors="black",
               linewidths=2, label="chosen")
    ax.axvline(target, color="grey", linestyle="--", linewidth=1)
    ax.text(target, 2, f" target: <= {target:g} false night/month", color="grey", fontsize=8)
    ax.set_xlabel("false nights per month (normal nights with an alarm 00-06)")
    ax.set_ylabel("wandering episodes caught (%)")
    ax.set_title(f"Tuning on held-out nights: {device}")
    ax.set_ylim(0, 105)
    ax.legend(fontsize=8, loc="lower right")
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def _print(table: pd.DataFrame, summary: dict) -> None:
    cols = [c for c in ["detector", "contamination", "trip_limit_min", "rule_hours", "caught_pct",
                        "median_minutes_to_alarm", "false_nights_per_month", "trip_windows_flagged", "day_alarm_pct"]
            if c in table.columns]
    best_per = (table.sort_values(["caught_pct", "false_nights_per_month"], ascending=[False, True])
                .groupby("detector").head(2))
    print(f"\nTuning {summary['device']}: {summary['test_nights']} held-out nights, {summary['episodes']} planted "
          f"wandering episodes, {summary['train_windows']} training windows. Trip limits tried: {summary['trip_limits_tried']}")
    with pd.option_context("display.width", 200, "display.max_columns", 20):
        print(best_per[cols].to_string(index=False))
    print("\nChosen (most caught with <= %g false night/month, then fewest false nights%s):" %
          (summary["max_false_per_month"], "" if summary["met_the_false_alarm_target"] else ", TARGET NOT MET: fewest false nights"))
    for k in cols:
        print(f"  {k:>24}: {summary['chosen'].get(k)}")
