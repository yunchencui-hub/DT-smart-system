"""`python -m robin personal`: train the personal episode model on Robin's OWN data and compare it with the
old design on Robin's own nights. Open data only as a small, shrinking supplement.

    python -m robin personal --since "2026-11-08 20:21" --until "2026-11-12 16:57" --casas-db data/open/casas-aruba.db

ELI5 of the test: we have only a few nights of our own, so every night takes a turn as "the unseen night".
The model learns from all the other data, then we replay that night minute by minute, exactly as the brain
would, twice:
    1. as it really was                -> how often would Robin have woken her? (check-ins, with the cooldown)
    2. with pretend wandering planted  -> did Robin notice, and after how many minutes?
       (a pass in front of the sensor every 1-2 min for 15-30 min, written into the 2-s rows, like `tune`)

Then the feedback test: Robin lives through the first night, every check-in gets "I'm fine" (green), Robin
learns from it, and we count check-ins on the next night with and without that learning.

Files (reports/<device>/personal or reports/personal): personal.csv, personal.json, episodes.png, compare.png.
The model goes to models/episodes-<device>.joblib, which the brain uses at night.
"""
from __future__ import annotations

import json
import logging
import time
from itertools import product
import numpy as np
import pandas as pd

from . import db
from .config import episode_model_file, report_dir, resolve
from .episodes import (EPISODE_FEATURES, EpisodeModel, aruba_share, count_nights, extract_episodes,
                       ongoing_features)
from .model import AnomalyModel
from .processing import clean, features_for_window, load_telemetry, make_windows
from .tune import WANDER_VARIANTS, plant_wandering, test_nights

log = logging.getLogger(__name__)

CONTAMINATIONS = [0.01, 0.02, 0.05, 0.1]
OPEN_SHARES = [0.0, 0.1, 0.25]
STARTS_PER_VARIANT = 5          # planted wandering: 4 variants x 5 start times per night
NIGHT_START_H, NIGHT_END_H = 0, 6


def _ts(text: str) -> float:
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


def load_open_episodes(cfg: dict, casas_db: str, casas_device: str = "casas-aruba", days: float = 90) -> pd.DataFrame:
    """Night episodes of the open dataset (cached next to the database: reading 1 GB takes a while)."""
    src = resolve(cfg, casas_db)
    cache = src.with_name(f"{casas_device}-episodes-gap{int(cfg['_gap_s'])}-{int(days)}d.csv")
    if cache.exists():
        return pd.read_csv(cache)
    conn = db.connect(src)
    last = conn.execute("SELECT MAX(ts) FROM telemetry WHERE device=?", (casas_device,)).fetchone()[0]
    if last is None:
        raise SystemExit(f"no '{casas_device}' telemetry in {src}")
    raw = clean(load_telemetry(conn, casas_device, last - days * 86400))
    eps = extract_episodes(raw, cfg["_gap_s"])
    eps = eps[eps["night"]].reset_index(drop=True)
    eps.to_csv(cache, index=False)
    log.info("open data: %d night episodes from %d days (cached in %s)", len(eps), days, cache.name)
    return eps


# --------------------------------------------------------------------------------------------
# Replaying a night minute by minute
# --------------------------------------------------------------------------------------------
def minute_checks(part: pd.DataFrame, lo: float, hi: float) -> np.ndarray:
    """Every minute in [lo, hi) at which data was arriving (the brain only judges a robot that is online)."""
    ts = part["ts"].to_numpy(dtype=float)
    checks = np.arange(np.ceil(lo / 60) * 60, hi, 60.0)
    i = np.searchsorted(ts, checks, side="right") - 1
    alive = (i >= 0) & (checks - ts[np.clip(i, 0, None)] <= 60)
    return checks[alive]


def old_flags(model: AnomalyModel, part: pd.DataFrame, checks: np.ndarray, window_min: float,
              rule_only: bool = False) -> np.ndarray:
    """The deployed design as the brain runs it: window forest OR inactivity OR trip rule (every minute)."""
    from .episodes import moving_timestamps
    mv = moving_timestamps(part)
    flags = np.zeros(len(checks), dtype=bool)
    for k, t in enumerate(checks):
        past = mv[mv <= t]
        feats = features_for_window(part, t, window_min, past[-1] if len(past) else None,
                                    recent_motion_ts=past[past >= t - 3 * 3600],
                                    trip_limit_min=model.trip_limit_min)
        if feats is None:
            continue
        wandering = bool(model.wandering(feats)[0])
        flags[k] = wandering if rule_only else bool(model.predict(feats)[0])
    return flags


def new_flags(model: EpisodeModel, part: pd.DataFrame, checks: np.ndarray, rule: AnomalyModel | None = None,
              window_min: float = 10) -> np.ndarray:
    flags = model.unusual(ongoing_features(part, checks, model.gap_s))
    if rule is not None:
        flags = flags | old_flags(rule, part, checks, window_min, rule_only=True)
    return flags


def checkins(flags: np.ndarray, checks: np.ndarray, cooldown_min: float) -> int:
    """How many times Robin would actually ask (after a check-in it waits cooldown_min before the next)."""
    n, last = 0, -np.inf
    for t in checks[flags]:
        if t - last >= cooldown_min * 60:
            n, last = n + 1, t
    return n


def plant_lit(raw: pd.DataFrame, start: float, minutes: float, every_s: float, light_raw: float) -> pd.DataFrame:
    """Wandering with a lamp switched on: the same passes, and the light sensor reads `light_raw` meanwhile."""
    out = plant_wandering(raw, start, minutes, every_s)
    ts = out["ts"].to_numpy(dtype=float)
    on = (ts >= start) & (ts < start + minutes * 60)
    out.loc[on, "light"] = np.maximum(out.loc[on, "light"], int(light_raw))
    return out


def lamp_level(raw: pd.DataFrame) -> float:
    """What 'a lamp on' reads in THIS room: the 75th percentile of the evening light (18:00-23:00)."""
    hours = raw["ts"].map(lambda t: time.localtime(t).tm_hour)
    evening = raw[(hours >= 18) & (hours < 23)]["light"]
    return float(evening.quantile(0.75)) if len(evening) else 300.0


def plant_plan(part: pd.DataFrame, midnight: float, rng: np.random.Generator) -> list[dict]:
    """Wandering episodes at random times 00:00-05:00 where the data has no holes for the whole episode."""
    ts = part["ts"].to_numpy(dtype=float)
    plans = []
    for minutes, every_s in WANDER_VARIANTS:
        for _ in range(STARTS_PER_VARIANT):
            for _try in range(200):
                start = midnight + float(rng.uniform(0, 5 * 3600 - minutes * 60))
                inside = ts[(ts >= start - 60) & (ts <= start + minutes * 60 + 60)]
                if len(inside) > 10 and np.diff(inside).max() < 10:
                    plans.append({"start": start, "minutes": minutes, "every_s": every_s})
                    break
    return plans


# --------------------------------------------------------------------------------------------
def run(cfg: dict, since: str | None, until: str | None, casas_db: str | None, casas_device: str = "casas-aruba",
        open_days: float = 90, seed: int = 7, max_checkins: float = 1.0) -> dict:
    device = cfg["device_id"]
    a = cfg["anomaly"]
    window_min = float(a["window_min"])
    cooldown = float(a["cooldown_min"])
    trip_limit = float(a.get("trip_limit_min", 10.4))
    trip_hours = tuple(a.get("trip_rule_hours", [1, 5]))
    cfg["_gap_s"] = float(a.get("episode_gap_s", 180))
    conn = db.connect(resolve(cfg, cfg["database"]))
    raw = clean(load_telemetry(conn, device, _ts(since) if since else None, _ts(until) if until else None))
    if raw.empty:
        raise SystemExit(f"no telemetry for '{device}'")
    nights = test_nights(raw)
    if not nights:
        raise SystemExit("no night with >= 2 h of readings between 00:00 and 06:00")
    open_eps = load_open_episodes(cfg, casas_db, casas_device, open_days) if casas_db else None
    rng = np.random.default_rng(seed)
    lamp = lamp_level(raw)
    ts_all = raw["ts"].to_numpy(dtype=float)
    rows: list[dict] = []
    planted_points = []

    for night in nights:
        midnight = _ts(f"{night} 00:00")
        lo, hi = midnight - 3 * 3600, midnight + 7 * 3600
        held = (ts_all >= lo) & (ts_all < hi)
        train_raw, part = raw[~held].reset_index(drop=True), raw[held].reset_index(drop=True)
        checks = minute_checks(part, midnight + NIGHT_START_H * 3600, midnight + NIGHT_END_H * 3600)
        plans = plant_plan(part, midnight, rng)
        planted = []
        for p in plans:
            for lit in (False, True):
                fake = (plant_lit(part, p["start"], p["minutes"], p["every_s"], lamp) if lit
                        else plant_wandering(part, p["start"], p["minutes"], p["every_s"]))
                c = minute_checks(fake, p["start"], p["start"] + p["minutes"] * 60 + 60)
                planted.append(({**p, "lit": lit}, fake, c))
                end_feats = ongoing_features(fake, [p["start"] + p["minutes"] * 60], cfg["_gap_s"])
                planted_points.append(end_feats.iloc[0].to_dict() | {"lit": lit})

        # the old design, trained on the same "other" data
        windows = make_windows(train_raw, window_min, trip_limit_min=trip_limit)
        old = AnomalyModel("iforest", float(a.get("contamination", 0.005)),
                           trip_feature=bool(a.get("trip_feature", True))).fit(
            windows, trip_limit_min=trip_limit, trip_hours=trip_hours)

        def record(name, setting, judge):
            normal = judge(part, checks)
            caught = {False: [], True: []}
            for p, fake, c in planted:
                # only alarms the wandering CAUSED count: the same minute without the wandering was quiet.
                # (A detector that already alarms on her restless sleep does not get credit for that.)
                f = judge(fake, c) & ~judge(part, c)
                caught[p["lit"]].append(round((c[f][0] - p["start"]) / 60, 1) if f.any() else None)
            rows.append({"night": night, "detector": name, **setting,
                         "checkins_normal_night": checkins(normal, checks, cooldown),
                         "alarm_minutes": int(normal.sum()), "night_minutes": int(len(checks)),
                         "caught_dark": sum(x is not None for x in caught[False]),
                         "caught_lit": sum(x is not None for x in caught[True]),
                         "episodes": len(caught[False]),
                         "minutes_to_alarm": [x for x in caught[False] + caught[True] if x is not None]})

        record("old: window forest + rules (deployed)", {}, lambda p, c: old_flags(old, p, c, window_min))
        record("old: trip rule alone", {}, lambda p, c: old_flags(old, p, c, window_min, rule_only=True))
        own_eps = extract_episodes(train_raw, cfg["_gap_s"])
        for night_only, cont, share in product((True, False), CONTAMINATIONS,
                                               OPEN_SHARES if open_eps is not None else [0.0]):
            m = EpisodeModel(cont, cfg["_gap_s"], night_only=night_only).fit(own_eps, open_eps, share)
            setting = {"train_on": "night" if night_only else "all hours", "contamination": cont, "open_share": share}
            record("new: episode model", setting, lambda p, c, m=m: new_flags(m, p, c))
            record("new: episode model + trip rule", setting, lambda p, c, m=m: new_flags(m, p, c, old, window_min))
        log.info("night %s: %d minutes replayed, %d wandering episodes planted", night, len(checks), len(planted))

    table = _summarise(pd.DataFrame(rows))
    best = _choose(table, max_checkins)
    feedback = _feedback_test(cfg, raw, nights, best, open_eps) if len(nights) >= 2 else None

    # the model the brain will use: ALL own data, the chosen sensitivity, open data by aruba_share()
    own_all = extract_episodes(raw, cfg["_gap_s"])
    own_nights = count_nights(own_all)
    share = aruba_share(own_nights) if open_eps is not None else 0.0
    final = EpisodeModel(best["contamination"], cfg["_gap_s"], night_only=best["train_on"] == "night").fit(
        own_all, open_eps, share, device=device, own_nights=own_nights,
        data_span=f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts_all[0]))} .. "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts_all[-1]))}")
    path = episode_model_file(cfg)
    final.save(path)

    out_dir = report_dir(cfg) / "personal"
    out_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(out_dir / "personal.csv", index=False)
    summary = {"device": device, "nights": nights, "own_episodes": int(len(own_all)), "own_nights": own_nights,
               "open_night_episodes": int(len(open_eps)) if open_eps is not None else 0,
               "planted_per_night": len(WANDER_VARIANTS) * STARTS_PER_VARIANT, "cooldown_min": cooldown,
               "max_checkins_per_normal_night": max_checkins,
               "chosen": best, "feedback_test": feedback, "deployed_open_share": share,
               "model_path": str(path), "model_meta": final.meta}
    (out_dir / "personal.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    _plot_episodes(own_all, open_eps, pd.DataFrame(planted_points), out_dir / "episodes.png", device)
    _plot_compare(table, best, out_dir / "compare.png", device)
    _print(table, summary)
    return summary


def _summarise(rows: pd.DataFrame) -> pd.DataFrame:
    keys = ["detector", "train_on", "contamination", "open_share"]
    rows = rows.copy()
    for k in keys[1:]:
        if k not in rows:
            rows[k] = np.nan
    rows["train_on"] = rows["train_on"].fillna("-")
    rows[keys[2:]] = rows[keys[2:]].fillna(-1)          # groupby drops NaN keys
    g = rows.groupby(keys, sort=False)
    out = pd.DataFrame({
        "checkins_per_normal_night": g["checkins_normal_night"].mean(),
        "alarm_minutes_pct": 100 * g["alarm_minutes"].sum() / g["night_minutes"].sum(),
        "caught_dark_pct": 100 * g["caught_dark"].sum() / g["episodes"].sum(),
        "caught_lit_pct": 100 * g["caught_lit"].sum() / g["episodes"].sum(),
        "median_minutes_to_alarm": g["minutes_to_alarm"].apply(lambda s: float(np.median(sum(s, []))) if sum(s, []) else np.nan),
    }).round(2).reset_index()
    out.insert(out.columns.get_loc("caught_lit_pct") + 1, "caught_pct",
               ((out["caught_dark_pct"] + out["caught_lit_pct"]) / 2).round(2))
    out[keys[2:]] = out[keys[2:]].replace(-1, np.nan)
    return out


def _choose(table: pd.DataFrame, max_checkins: float) -> dict:
    """At most `max_checkins` check-ins on a normal night (waking her more often gets Robin switched off),
    then the most wandering caught, then fewer check-ins, the faster alarm, and the least open data (own
    data first). Only the new design is a candidate; if nothing meets the budget, the fewest check-ins."""
    new = table[table["detector"].str.startswith("new")].copy()
    new["open_share"] = new["open_share"].fillna(0)
    ok = new[new["checkins_per_normal_night"] <= max_checkins]
    pool = ok if not ok.empty else new[new["checkins_per_normal_night"] == new["checkins_per_normal_night"].min()]
    best = pool.sort_values(["caught_pct", "checkins_per_normal_night", "median_minutes_to_alarm", "open_share"],
                            ascending=[False, True, True, True]).iloc[0]
    out = {k: (None if pd.isna(v) else v) for k, v in best.to_dict().items()}
    out["met_checkin_budget"] = not ok.empty
    return out


def _feedback_test(cfg: dict, raw: pd.DataFrame, nights: list[str], best: dict, open_eps) -> dict:
    """Night 1 lived with "I'm fine" answers, then night 2: check-ins with and without what Robin learned."""
    gap, cooldown = cfg["_gap_s"], float(cfg["anomaly"]["cooldown_min"])
    first, second = nights[0], nights[-1]
    m2 = _ts(f"{second} 00:00")
    ts = raw["ts"].to_numpy(dtype=float)
    before = raw[ts < m2 - 3 * 3600].reset_index(drop=True)          # everything Robin knew before night 2
    night2 = raw[(ts >= m2 - 3 * 3600) & (ts < m2 + 7 * 3600)].reset_index(drop=True)
    m1 = _ts(f"{first} 00:00")
    night1 = raw[(ts >= m1 - 3 * 3600) & (ts < m1 + 7 * 3600)].reset_index(drop=True)
    share = float(best.get("open_share") or 0)
    model = EpisodeModel(best["contamination"], gap, night_only=best["train_on"] == "night").fit(
        extract_episodes(before, gap), open_eps, share)
    c2 = minute_checks(night2, m2, m2 + 6 * 3600)
    without = checkins(model.unusual(ongoing_features(night2, c2, gap)), c2, cooldown)

    c1 = minute_checks(night1, m1, m1 + 6 * 3600)
    learned, last = 0, -np.inf
    for t in c1:                                   # live: one minute at a time, learning as it goes
        f = ongoing_features(night1, [t], gap)
        if model.unusual(f)[0] and t - last >= cooldown * 60:
            model.learn_normal(f.iloc[0])          # she pressed green
            learned, last = learned + 1, t
    with_fb = checkins(model.unusual(ongoing_features(night2, c2, gap)), c2, cooldown)
    rng = np.random.default_rng(11)
    lamp = lamp_level(raw)
    caught = {False: 0, True: 0}
    total = 0
    for p in plant_plan(night2, m2, rng):         # does learning make Robin blind to real wandering?
        total += 1
        for lit in (False, True):
            fake = (plant_lit(night2, p["start"], p["minutes"], p["every_s"], lamp) if lit
                    else plant_wandering(night2, p["start"], p["minutes"], p["every_s"]))
            c = minute_checks(fake, p["start"], p["start"] + p["minutes"] * 60 + 60)
            caused = model.unusual(ongoing_features(fake, c, gap)) & ~model.unusual(ongoing_features(night2, c, gap))
            caught[lit] += bool(caused.any())
    return {"lived_night": first, "test_night": second, "contamination": best["contamination"],
            "answers_learned": learned,
            "checkins_test_night_without_learning": without, "checkins_test_night_with_learning": with_fb,
            "after_learning_dark_wandering_caught_pct": round(100 * caught[False] / max(1, total), 1),
            "after_learning_lit_wandering_caught_pct": round(100 * caught[True] / max(1, total), 1)}


def _plot_episodes(own: pd.DataFrame, open_eps, planted: pd.DataFrame, path, device: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, (ax, ax2) = plt.subplots(1, 2, figsize=(13, 5.5))
    day, night = own[~own["night"]], own[own["night"]]
    if open_eps is not None and len(open_eps):
        sample = open_eps.sample(min(400, len(open_eps)), random_state=1)
        ax.scatter(sample["duration_min"], sample["active_share"], s=10, c="#bbbbbb", label="open data nights (Aruba, sample)")
    ax.scatter(day["duration_min"], day["active_share"], s=18, c="#f2a541", label="Robin: day episodes")
    ax.scatter(night["duration_min"], night["active_share"], s=22, c="#3a6ea5", label="Robin: night episodes (normal)")
    if len(planted):
        for lit, colour, name in ((False, "#c0392b", "dark"), (True, "#8e44ad", "lamp on")):
            p = planted[planted["lit"] == lit]
            ax2.scatter(p["duration_min"], p["light"], s=40, marker="x", c=colour,
                        label=f"planted wandering, {name}")
            if not lit:
                ax.scatter(p["duration_min"], p["active_share"], s=40, marker="x", c=colour,
                           label="planted wandering (end of episode)")
    ax2.scatter(day["duration_min"], day["light"], s=18, c="#f2a541", label="Robin: day episodes")
    ax2.scatter(night["duration_min"], night["light"], s=22, c="#3a6ea5", label="Robin: night episodes (normal)")
    ax.set_xscale("log")
    ax2.set_xscale("log")
    ax.set_xlabel("episode duration (min, log scale)")
    ax2.set_xlabel("episode duration (min, log scale)")
    ax.set_ylabel("share of the episode in front of the sensor")
    ax2.set_ylabel("light during the episode (%)")
    ax.set_title("Dark: wandering looks like her restless sleep")
    ax2.set_title("Lamp on: two clues together tell them apart")
    fig.suptitle(f"Movement episodes: {device}")
    ax.legend(fontsize=7)
    ax2.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def _plot_compare(table: pd.DataFrame, best: dict, path, device: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(8, 5.5))
    for name, g in table.groupby("detector"):
        ax.scatter(g["checkins_per_normal_night"], g["caught_pct"], label=name, alpha=0.75, s=36)
    ax.scatter([best["checkins_per_normal_night"]], [best["caught_pct"]], s=240, facecolors="none",
               edgecolors="black", linewidths=2, label="chosen")
    ax.set_xlabel("check-ins on a normal night (Robin wakes her)")
    ax.set_ylabel("planted wandering caught (%)")
    ax.set_ylim(-3, 105)
    ax.set_title(f"Old vs new on our own nights (each night unseen in turn): {device}")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def _print(table: pd.DataFrame, summary: dict) -> None:
    print(f"\nPersonal episode model, {summary['device']}: nights {summary['nights']} (each unseen in turn), "
          f"{summary['planted_per_night']} planted wandering episodes per night, cooldown {summary['cooldown_min']:g} min.")
    print(f"Own data: {summary['own_episodes']} episodes in {summary['own_nights']} nights; "
          f"open data available: {summary['open_night_episodes']} night episodes.")
    best_per = (table.sort_values(["checkins_per_normal_night", "caught_pct"], ascending=[True, False])
                .groupby("detector", sort=False).head(3))
    with pd.option_context("display.width", 200, "display.max_columns", 20):
        print(best_per.to_string(index=False))
    print("\nChosen:", {k: summary["chosen"][k] for k in summary["chosen"]})
    if summary["feedback_test"]:
        print("Learning from answers:", summary["feedback_test"])
    print(f"Deployed model: open-data share {summary['deployed_open_share']} (aruba_share({summary['own_nights']} own nights)), "
          f"saved to {summary['model_path']}")
    if (summary["chosen"].get("open_share") or 0) != summary["deployed_open_share"]:
        print(f"  note: the best tested setting used open-data share {summary['chosen'].get('open_share')}; the deployed "
              f"model follows aruba_share() instead, so its behaviour can differ from the chosen row.")
