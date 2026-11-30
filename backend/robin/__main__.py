"""Command line entry point:  python -m robin <command> [options]

    ingest     MQTT -> database (+ weather if weather.enabled in config.yaml)
    brain      decisions + actions (reminders, check-ins, alerts)
    run        ingest + brain together (normal use and demo)
    train      train + evaluate the anomaly model on your recorded data
    simulate   virtual robot (testing without hardware)
    latency    measure MQTT round-trip time to the robot
    report     data-quality numbers for your test plan
    cmd        send one command to the robot, e.g.  python -m robin cmd "say 3"
    casas-route   open dataset: which CASAS motion sensors are on the night toilet route
    casas-import  open dataset: CASAS log -> Robin telemetry rows in data/open/<device>.db
    casas-peek    open dataset: show the stored movement between two clock times (TEST-09)
    casas-trips   open dataset: how long a normal night toilet trip lasts (-> anomaly.trip_limit_min)
    tune       sweep detectors and settings on held-out nights with planted wandering (criterion 2)
    personal   train the personal episode model on Robin's own data (+ a little open data); old vs new
"""
from __future__ import annotations

import argparse
import logging
import threading
import time
from datetime import datetime, timedelta

from .config import load_config


def _demo_offset(fake_time: str | None) -> float:
    """--fake-time 03:00 -> seconds to add to the real clock so the brain believes it is 03:00."""
    if not fake_time:
        return 0.0
    hours, minutes = (int(x) for x in fake_time.split(":"))
    now = datetime.now()
    target = now.replace(hour=hours, minute=minutes, second=now.second, microsecond=now.microsecond)
    if target < now - timedelta(hours=12):
        target += timedelta(days=1)
    return (target - now).total_seconds()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m robin", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--device", help="override device_id from the config (e.g. sim-01)")
    parser.add_argument("--database", help="override the database file from the config (e.g. data/open/casas-aruba.db)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ingest")
    for name in ("brain", "run"):
        p = sub.add_parser(name)
        p.add_argument("--fake-time", help="DEMO: pretend the local time is HH:MM (time-of-day features, schedule)")
        p.add_argument("--window-min", type=float, help="DEMO: shorter scoring window, e.g. 2")
        p.add_argument("--check-every", type=float, help="DEMO: seconds between anomaly checks, e.g. 15")
        p.add_argument("--cooldown-min", type=float, help="DEMO: minutes between check-ins, e.g. 1")
        p.add_argument("--answer-timeout", type=float, help="DEMO: seconds to wait for a button, e.g. 20")
        p.add_argument("--episode-model", help="DEMO: use (and learn into) this episode model file, not the real one")

    p = sub.add_parser("train")
    p.add_argument("--window-min", type=float)
    p.add_argument("--algorithm", default="iforest", choices=["iforest", "lof"])
    p.add_argument("--contamination", type=float, help="default: anomaly.contamination in config.yaml (0.005, tuned)")
    p.add_argument("--test-days", type=int, default=1)
    p.add_argument("--allow-synthetic", action="store_true", help="dry run on simulator data only")
    p.add_argument("--days", type=float, help="use only the most recent N days (e.g. 90 for an open dataset)")
    p.add_argument("--since", help='leave out older data, local time "YYYY-MM-DD HH:MM" (e.g. bench tests)')

    p = sub.add_parser("simulate")
    p.add_argument("--backfill-days", type=float, default=0, help="write N days of history, then exit")
    p.add_argument("--auto-answer", choices=["yes", "no"], help="press this button after every question")

    p = sub.add_parser("latency")
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--interval", type=float, default=0.5)

    p = sub.add_parser("report")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--since", help='start of a fixed period, local time "YYYY-MM-DD HH:MM" (TEST-04 read-out)')
    p.add_argument("--until", help='end of that period, local time "YYYY-MM-DD HH:MM" (default: now)')

    p = sub.add_parser("cmd")
    p.add_argument("text")

    p = sub.add_parser("casas-route")
    p.add_argument("file", help="the CASAS data file, e.g. data/open/aruba/data")
    p.add_argument("--activity", default="Bed_to_Toilet")

    p = sub.add_parser("casas-import")
    p.add_argument("file")
    p.add_argument("--sensors", required=True, help="route motion sensors, e.g. M004,M005")
    p.add_argument("--device", dest="casas_device", default="casas-aruba")
    p.add_argument("--out", help="database file (default data/open/<device>.db)")
    p.add_argument("--start", help="first day to convert, YYYY-MM-DD (default: start of the file)")
    p.add_argument("--end", help="day to stop at, YYYY-MM-DD (default: end of the file)")

    p = sub.add_parser("tune")
    p.add_argument("--casas", help="CASAS file whose night toilet trips give the trip-limit candidates")
    p.add_argument("--days", type=float, help="use only the most recent N days")
    p.add_argument("--since", help='leave out older data, local time "YYYY-MM-DD HH:MM"')
    p.add_argument("--test-days", type=int, default=14)
    p.add_argument("--max-false-per-month", type=float, default=1.0)

    p = sub.add_parser("personal")
    p.add_argument("--since", help='leave out older data, local time "YYYY-MM-DD HH:MM" (bench tests)')
    p.add_argument("--until", help='leave out newer data, local time "YYYY-MM-DD HH:MM" (demo takes)')
    p.add_argument("--casas-db", help="open dataset database (supplement), e.g. data/open/casas-aruba.db")
    p.add_argument("--casas-device", default="casas-aruba")
    p.add_argument("--open-days", type=float, default=90, help="most recent N days of the open dataset")
    p.add_argument("--max-checkins", type=float, default=1.0,
                   help="most check-ins allowed on a normal night when choosing the setting (default 1)")

    p = sub.add_parser("casas-trips")
    p.add_argument("file")
    p.add_argument("--activity", default="Bed_to_Toilet")

    p = sub.add_parser("casas-peek")
    p.add_argument("db_file")
    p.add_argument("start", help='local clock time, "YYYY-MM-DD HH:MM:SS"')
    p.add_argument("end", help='local clock time, "YYYY-MM-DD HH:MM:SS"')
    p.add_argument("--device", dest="casas_device", default="casas-aruba")

    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("matplotlib").setLevel(logging.WARNING)
    cfg = load_config(args.config)
    if args.device:
        cfg["device_id"] = args.device
    if args.database:
        cfg["database"] = args.database

    if args.command in ("brain", "run"):
        a = cfg["anomaly"]
        if args.window_min:
            a["window_min"] = args.window_min
        if args.check_every:
            a["check_every_s"] = args.check_every
        if args.cooldown_min is not None:
            a["cooldown_min"] = args.cooldown_min
        if args.answer_timeout:
            cfg["answers"]["timeout_s"] = args.answer_timeout
        if args.episode_model:
            a["episode_model_path"] = args.episode_model

    stop = threading.Event()
    try:
        if args.command == "ingest":
            from . import ingest
            ingest.run(cfg, stop)
        elif args.command == "brain":
            from . import brain
            brain.run(cfg, _demo_offset(args.fake_time), stop)
        elif args.command == "run":
            from . import brain, ingest
            threading.Thread(target=ingest.run, args=(cfg, stop), name="ingest", daemon=True).start()
            time.sleep(1)
            brain.run(cfg, _demo_offset(args.fake_time), stop)
        elif args.command == "train":
            from . import train
            contamination = args.contamination or float(cfg["anomaly"].get("contamination", 0.005))
            train.run(cfg, args.window_min, args.algorithm, contamination, args.test_days, args.allow_synthetic,
                      args.days, args.since)
        elif args.command == "simulate":
            from . import simulate
            device = simulate.sim_name(args.device or "sim-01")
            if args.backfill_days:
                simulate.backfill(cfg, device, args.backfill_days)
            else:
                simulate.run(cfg, device, args.auto_answer, stop)
        elif args.command == "latency":
            from . import tools
            tools.latency(cfg, args.count, args.interval)
        elif args.command == "report":
            from . import tools
            tools.report(cfg, args.hours, args.since, args.until)
        elif args.command == "cmd":
            from . import tools
            tools.send_command(cfg, args.text)
        elif args.command == "casas-route":
            from . import casas
            casas.print_route(args.file, args.activity)
        elif args.command == "casas-import":
            from . import casas
            casas.run_import(cfg, args.file, args.sensors, args.casas_device, args.out, args.start, args.end)
        elif args.command == "tune":
            from . import tune
            tune.run(cfg, args.casas, args.days, args.test_days, args.max_false_per_month, args.since)
        elif args.command == "personal":
            from . import personal
            personal.run(cfg, args.since, args.until, args.casas_db, args.casas_device, args.open_days,
                         max_checkins=args.max_checkins)
        elif args.command == "casas-trips":
            from . import casas
            casas.print_trips(args.file, args.activity)
        elif args.command == "casas-peek":
            from . import casas
            casas.peek(args.db_file, args.casas_device, args.start, args.end)
    except KeyboardInterrupt:
        stop.set()
        print("\nstopped")


if __name__ == "__main__":
    main()
