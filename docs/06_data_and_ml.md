# 06 · Data collection and the smart algorithm

## 1. ELI5: what does Robin learn?
Imagine you visit grandma every day for two weeks and keep a notebook: *"08:00 kitchen busy, lights on at 18:00, quiet at 03:00..."*. After two weeks you just *know* her rhythm. If one day at 10:00 the house is silent for three hours, or the lights are on at 03:00, you feel "hmm, that's odd". **Robin's model is that notebook plus that feeling**, written in numbers.

- **Normal** = what the robot saw most of the time *at that hour* during the recording weeks.
- **Anomaly** = a window that is far away from normal.
- Robin never "knows" someone fell. It only knows "this is unusual", and then it **asks** before it alerts. That's why the design is *ask first, alert second*.

### The two detectors in one picture
```
 every minute:  last 10 min of data ──► features ──┬──► IsolationForest ──► "unusual NOW?"      (e.g. lights + moving at 03:00)
                                                   └──► learned limit    ──► "quiet TOO LONG?"   (e.g. no movement 3 h at 10:00)
                                                              │
                                              either one = check-in: "Are you alright?"
```

**ELI5 IsolationForest:** play "20 questions" with random yes/no splits ("is light > 40%?", "is it after 22:00?"). A *normal* window looks like hundreds of others, so it takes many questions to isolate it. A *weird* window is alone in its corner, so a few questions isolate it. **Few questions = anomaly.** It builds 200 such random trees and averages them.

**Why it needed help (a story for your oral exam):** our first version fed the forest only *raw* values + time of day. In our tests it **missed night wandering**, because "40% movement" is normal (by day) and "03:00" is normal (at night); only the *combination* is weird. The forest asks about one feature at a time, so it struggled. Fix: we added two **context features**, "how many standard deviations is movement / light away from what's usual *for this hour*?". Night wandering then gets a z-score of 10+ and is caught at once. (Classic trick: turn a *contextual* anomaly into a *point* anomaly.)

**Why a separate inactivity rule?** Ten quiet minutes are normal (people leave the room). Danger is *hours* of quiet at a time you're normally active. So we compute "minutes since the last movement" and learn, per hour, the longest quiet period that is still normal (99th percentile × 1.2, at least 30 min). Longer than that = alarm. It's a threshold *learned from your data*, reviewed each time you retrain: exactly the "periodically reviewed threshold" the assignment mentions, but data-driven.

## 2. Collecting YOUR data (requirement 6)
**Goal:** at least **7 full days** (better 10–14) of Robin living somewhere real, with you living your normal life.

**Setup at home**
- [ ] Put Robin where life happens (living room or kitchen), PIR pointing into the room, **not** at a window, heater or pet bed (PIRs see heat changes).
- [ ] Robin on a USB phone charger. Laptop: plugged in, **sleep disabled** (Windows: *Settings → System → Power → Screen and sleep → Never* when plugged in).
- [ ] Laptop runs Mosquitto + `python -m robin run` (or `ingest` only) the whole time.
- [ ] Every evening: `python -m robin report --hours 24`. You want `loss_pct` < 2%, `samples_per_msg_mean` ≈ 20, `reboots` ≈ 0. Screenshot it: that's test evidence for your test plan.
- [ ] The **logbook** writes itself while `ingest`/`run` runs (git-ignored, private), in `backend/data/logbook/<device>/`:
  - `YYYY-MM-DD.csv`: every stored reading of that day, as it arrives (local time, PIR, movements, motion %, light %, RSSI). Opens in Excel. Excel locks the file while it's open, so lines wait in memory until you close it.
  - `logbook.txt`: one `HOUR` line per hour (messages, loss, reboots, motion %, light %, buttons, actions, `OK`/`CHECK: …`), plus every button press, online/offline, rejected message and program start/stop. A `CHECK` line or a missing hour is something to explain in your diary.

**Keep a short diary** (a note on your phone): visitors, parties, days away, the laptop crashing. It explains strange data later.

**Stage a few anomalies, safely, and write them down** in `backend/data/labels.csv`:
```csv
start,end,label
2026-10-12 10:00,2026-10-12 13:00,staged_inactivity
2026-10-14 03:10,2026-10-14 03:30,staged_night_activity
```
- *Inactivity:* leave the room (or the house) for 3 hours at a time you're normally home and active.
- *Night activity:* set an alarm, get up at 03:00, lights on, walk around in front of Robin for 15 min.
- Labelled windows are **removed from training** (they're not normal) and **used as a real test** in the evaluation table (`detect_staged_real`).

> **Ethics check:** if you record in a shared house, tell your housemates what Robin measures (only movement and light, no camera, no audio) and ask if they're OK with it. That's informed consent in practice.

## 3. Train and evaluate
```bash
python -m robin train                        # IsolationForest, 10-min windows, 1 held-out day
python -m robin train --algorithm lof        # try the other model
python -m robin train --contamination 0.01   # fewer alarms, but maybe misses more
```
It prints a table like this. **These numbers come from SIMULATED data** (7 days, `sim-01`), so yours will be different and messier, and that's fine:

| detector | false_alarm_rate | detect_night_activity | detect_3h_inactivity |
|---|---|---|---|
| iforest_only | 0.008 | 1.0 | 0.106 |
| lof_only | 0.04 | 0.833 | 0.061 |
| hourly_zscore | 0.0 | 1.0 | 0.091 |
| inactivity_rule | 0.0 | 0.0 | 1.0 |
| **DEPLOYED (iforest + rule)** | **0.008** | **1.0** | **1.0** |

**How to read it:**
- `false_alarm_rate`: share of *normal* windows (a day the model never saw) flagged as unusual. 0.008 × 144 windows/day ≈ **1 unnecessary check-in per day**. Is that acceptable for Mrs. Jansen? (The one-per-hour cooldown limits nagging. Discuss!)
- `detect_*`: share of injected anomalies caught. Injected = real held-out windows, changed to look like the anomaly.
- Each detector is good at one thing, and the **combination** covers both risks. That's your main design argument, backed by numbers.
- Files: `reports/metrics.json` (all numbers + the learned inactivity limits per hour), `reports/hourly_profile.png` (what a normal day looks like), `reports/test_scores.png` (score over the held-out day).

## 4. Tuning knobs (and what they trade)
| Knob | Where | ↑ means | Trade-off |
|---|---|---|---|
| `contamination` | `train --contamination` | expects more anomalies | more alarms (false positives) vs fewer misses |
| `window_min` | config `anomaly.window_min` | longer windows | calmer, fewer false alarms, but slower detection |
| `INACTIVITY_QUANTILE`, `INACTIVITY_MARGIN` | `model.py` | higher limit | fewer inactivity alarms, later detection |
| `cooldown_min` | config | fewer check-ins | less nagging, but a second real problem waits longer |
| `answers.timeout_s`, `repeats` | config | more patience | kinder for slow users, slower escalation |

🔬 **Explore:** train with contamination 0.005 / 0.01 / 0.02 / 0.05 and plot false-alarm rate against detection rate. That little curve is a great figure for your Design Notes and for rubric criterion 2 ("what model best deals with given data characteristics").

## 5. Retraining ("periodically reviewed")
Routines change (seasons, a new hobby). Retrain weekly:
`python -m robin train`. The running brain **reloads the new model automatically** (it watches the file's timestamp).
Before replacing a model, compare the new `metrics.json` with the old one. Never deploy a model whose false-alarm rate got much worse.

## 6. Honest limitations (say them before the examiner does)
- 1–2 weeks is a small dataset, so weekends and rare events are under-represented.
- Evaluating with injected anomalies measures "can it see *this kind* of change", not real-world accuracy. Your staged anomalies are better evidence; real incidents would be best (and are rare, luckily).
- Unsupervised = no ground truth. The model finds *unusual*, not *dangerous*. That's why a human (the person, then the caregiver) stays in the loop.

## 7. Open dataset: CASAS Aruba (added 12 Nov 2026)
Robin's own nights are too few to learn a normal night, so the smart part also learns from **CASAS Aruba** (one older woman living alone, ~220 days, motion sensors in every room, labelled `Bed_to_Toilet`; CC BY 4.0, cite the CASAS project).

**ELI5:** Aruba has ~30 motion sensors and writes a line only when one changes. Robin has one PIR and writes a row every 2 s. The converter pretends one Robin stood on her toilet route: it glues the route's sensors into one "virtual PIR" and writes rows exactly like `robin.ino` would.

```bash
python -m robin casas-route  data/open/aruba/data                  # which sensors fire during night toilet trips?
python -m robin casas-import data/open/aruba/data --sensors M004,M005   # -> data/open/casas-aruba.db (~1 GB, ~1 min)
python -m robin casas-peek   data/open/casas-aruba.db "2010-11-05 03:00:00" "2010-11-05 03:30:00"
python -m robin --device casas-aruba --database data/open/casas-aruba.db train --days 90 --test-days 14
```
- The open data lives in its **own database file**, so it never mixes with Robin's recordings by accident.
- Aruba has **no light sensor**: light is stored as 0 and the `source` table says `light_measured = 0`. Don't learn light features from it. That's why `train` also injects `night_dark` (wandering with the light unchanged) next to `night_activity` (wandering with a lamp on).
- How to combine it with Robin's own data (tune on open data vs a weighted mix) is still open.
- TEST-09 in [test_plan_night_wandering.md](test_plan_night_wandering.md) checks the conversion.

**First real import (12 Nov 2026).** Source: `aruba.txt` from `new_labeled_data.zip` ([Zenodo 17180309](https://zenodo.org/records/17180309), 33.0 MB, md5 `86954063…`), saved as `backend/data/open/aruba/data` (git-ignored). 1,719,558 lines, 4 Nov 2010 to 11 Jun 2011, 0 unreadable. 157 `Bed_to_Toilet` episodes, 144 at night. `casas-route` picked **M004 + M005**. Result: 9,502,030 rows (1.06 GB, 52 s), 27,808 ON messages = 27,808 edges, 7 stuck-ON periods cut.
- All 144 night toilet trips show movement at both ends, and all 85 trips longer than 2.5 min have a fully quiet middle: the "pass, quiet, pass back" pattern survives the conversion.
- Her night trips last a median of 2.6 min (p90 3.7, p99 7.4, max 8.7 min). A learned trip-time limit (p99 × 1.2) would be about 9 min, much shorter than a cautious 30-min starting value.


**First model on Aruba (12 Nov 2026).** `train --days 90 --test-days 14` (90 days = 3.9 M rows → 12,960 windows; `--days` keeps memory low next to the running collector). Report in `reports/casas-aruba/`, model `models/anomaly-casas-aruba.joblib`.

| detector | false_alarm_rate | detect_night_activity | detect_night_dark | detect_3h_inactivity |
|---|---|---|---|---|
| iforest_only | 0.025 | 1.0 | 1.0 | 0.0 |
| lof_only | 0.021 | 0.694 | 0.694 | 0.0 |
| hourly_zscore | 0.007 | 0.0 | 0.0 | 0.0 |
| inactivity_rule | 0.01 | 0.0 | 0.0 | 0.0 |
| night_motion_rule | 0.0 | 0.0 | 0.0 | 0.0 |
| DEPLOYED (iforest + rule) | 0.036 | 1.0 | 1.0 | 0.0 |
| CANDIDATE (+ night rule) | 0.036 | 1.0 | 1.0 | 0.0 |

**Normal vs unusual at night, on the 14 held-out days:** 1 of 504 normal night windows flagged, **0 of 11** windows with a real labelled toilet trip flagged, **504 of 504** fake wandering windows flagged (about 1 pass per minute, motion 8.5 % of the time, in the dark).

What we learned (good material for criterion 2):
- **Fake wandering must fit the sensor.** The first recipe ("move like the 90th percentile of all day windows") gave 0.02 motion at a hallway sensor, the same as one normal toilet trip, so nothing caught it. A route sensor is quiet most of the day. Wandering is now "move like her busiest daytime moments *with* movement" (90th percentile of moving day windows).
- **The forest alone can miss dark wandering in a home where light changes.** On synthetic days with bright days and dark nights it caught only 11 %: the light looks normal for the night, so only one of its seven inputs (the movement z-score) is odd. The `night_motion_rule` (at night, movement > 3 std above this hour's usual) catches it (unit test `test_dark_night_injection…`). On Aruba it adds nothing and costs nothing: its 0.03 floor on the motion std is too high for a hallway sensor. It is a CANDIDATE in the table, **not yet in the brain**: decide after the collection week.
- **Inactivity can't be learned at a route sensor** (0.0): long quiet in a hallway is normal. Inactivity stays a job for Robin in the living room.
- Day false alarms are high (71 of 1,512 held-out day windows). Not this prototype's focus, but say it: June afternoons looked different from March, so retraining weekly matters.


## 8. Final design: one home, plus a night rule learned from open data (12 Nov 2026)
**Decisions (ours):** data collection has ended; the model serves **one home** (Robin's own sensor, as requirement 6 asks); the weather API is switched off (`weather.enabled: false`), and CASAS Aruba is the complementary source.

**How the two sources work together**
- Robin's own data teaches the forest and the inactivity rule what is normal in *this* home: `python -m robin train --since "2026-11-08 20:21"` (the `--since` leaves out the bench tests of 28 Oct–8 Nov).
- Aruba teaches what a normal **night toilet trip** looks like, which 4 nights of our own can't: `python -m robin casas-trips data/open/aruba/data` → 144 night trips, median 2.6 min, p99 7.4 min → `trip_limit_min: 8.9` (p99 × 1.2), and her `Sleeping` labels (median 00:34–06:01) → `trip_rule_hours: [1, 5]`.
- **Trip rule** (`AnomalyModel.wandering`): from 01:00 to 05:00, a *stretch* of movement (movements with no pause longer than 8.9 min, so a trip's quiet middle stays inside one stretch) that lasts longer than 8.9 min = possible wandering → night check-in. It doesn't depend on how busy the room is, so it carries over from Aruba's hallway to another home.

**Honest check on unseen Aruba nights** (limit learned only from trips before 15 Feb 2011): 0 of 61 later real toilet trips set it off. Over 00–06 it fired on 17 of 117 nights (mostly going to bed and getting up); limited to 01–05 it fired on **4 of 117 nights** (about once a month).

**Results** (`train`, held-out data):

| detector | Robin: false alarms | Robin: dark wandering | Aruba: false alarms | Aruba: dark wandering |
|---|---|---|---|---|
| iforest_only | 0.027 | 0.0 | 0.025 | 1.0 |
| trip_rule | **0.203** | 0.667 | **0.0** | 0.667 |
| DEPLOYED (iforest + inactivity + trip rule) | 0.23 | 0.667 | 0.036 | 1.0 |

(The trip rule's detection is 0.667 because it only runs 01–05, four of the six injected night hours; the injected wandering lasts 20 min by definition, so the real evidence is the false alarms.)

**Why 20 % false alarms in our own home: placement.** Between 01:00 and 05:00, in the dark (light 1–2), Robin saw 20–60 small movements an hour with a median pause of 12 s. That is someone moving in bed: the PIR could see the bed. The small movements chain into stretches of 69 and 114 minutes on our two recorded nights, so the rule fires. In Aruba's hallway it never did on a normal night.
- **Improvement:** Robin must stand on the route between bedroom and toilet, with the PIR **not seeing the bed** (as the design always said). Test plan TEST-01 now checks this.
- **Oral exam story (criterion 5):** cause (PIR sees the sleeper) → impact (about one false night check-in every 5 checks in our room, which would wake her) → improvement (placement; later, learn each home's own longest normal stretch) → re-test (the trip rule's false-alarm rate on a night with the new placement).
- `night_motion_rule` stays in the table as a comparison; the trip rule replaced it in the deployed detector.
- The limit 8.9 min and contamination 0.02 above were starting points; section 9 tunes them.


## 9. Tuning: which settings tell normal nights from wandering best? (13 Nov 2026)
A threshold you compute once isn't "smart" yet; choosing it with evidence is. `python -m robin tune` does that:

```bash
python -m robin --device casas-aruba --database data/open/casas-aruba.db tune --casas data/open/aruba/data --days 219 --test-days 100
python -m robin tune --casas data/open/aruba/data --since "2026-11-08 20:21" --test-days 1      # Robin's own data
```
- **Test material:** real nights the models never saw. In a copy of each night a pretend person wanders in the dark (a pass every 60 or 120 s, for 15 or 30 min, starting at a random time 00:00–05:00), planted at the 2-second level, so movement, stretch length and quiet time are computed exactly as for real data; nobody writes the answer into a feature.
- **Measured per setting:** wandering caught (%), minutes from the start of the wandering to the first alarm, false nights per month (normal nights with any alarm 00–06), real labelled toilet trips flagged, daytime alarms. The trip rule is checked every minute, as the brain does; the forest per 10-min window.
- **Swept:** forest with/without the **stretch-length feature** × contamination (0.005–0.05); trip rule × 12 limits (Aruba trip quantiles 0.90–1.0 × margins 1.0–1.5) × hours (00–06 / 01–05); and forest + rule combinations. 128 settings.
- **Choice:** at most 1 false night a month; the most wandering caught; within 1 point of that, the fewest false nights. Files: `reports/casas-aruba/tuning/tuning.csv`, `tuning.json`, **`tuning.png`** (the trade-off plot for the Design Notes).

**Results on 100 held-out Aruba nights (400 planted episodes, 68 real toilet-trip windows):**

| setting | caught | minutes to alarm | false nights / month | toilet trips flagged | day alarms |
|---|---|---|---|---|---|
| **trip rule, 10.4 min, 01–05 (chosen)** | **88.5 %** | **12.1** | **0.3** | **0/68** | 0 % |
| trip rule, 8.9 min, 01–05 (the untuned starting point) | 88.5 % | 10.1 | 0.6 | 1/68 | 0 % |
| trip rule, 8.9 min, 00–06 | 100 % | 10.0 | 2.7 | 1/68 | 0 % |
| forest + stretch + rule (0.005, 10.4, 01–05) = deployed | 88.8 % | 12.1 | 0.9 | 0/68 | 0.8 % |
| forest alone, contamination 0.02 | 40.8 % | 13.2 | 2.7 | 0/68 | 2.6 % |
| forest **+ stretch feature**, 0.02 | 67.5 % | 16.2 | 2.4 | 0/68 | 2.6 % |
| forest alone, 0.05 | 79.8 % | 11.1 | 12.9 | 14/68 | 5.6 % |
| forest **+ stretch feature**, 0.05 | 100 % | 12.0 | 7.5 | 3/68 | 6.0 % |

What the tuning taught us:
- **The stretch-length feature (from the open data) makes the forest better at every contamination**: 27 % vs 1.5 % caught at 0.01, 67.5 % vs 40.8 % at 0.02, 100 % vs 80 % at 0.05 with fewer false nights and 3 instead of 14 toilet trips flagged. So the deployed forest uses it (`anomaly.trip_feature: true`).
- **Trip limit:** 10.4 min (her longest normal night trip × 1.2) halves the false nights of 8.9 min (0.3 vs 0.6 a month) for a 2-minute slower alarm, and flags no toilet trip.
- **Hours:** checking 00–06 catches everything but gives 2.7 false nights a month (going to bed, getting up). 01–05, her core sleep, gives 0.3, and misses wandering that starts before 01:00 or after about 04:30: that is the price, and the forest is the backup there.
- **Contamination 0.005** for the deployed forest: it adds 0.6 false nights a month and 0.8 % day alarms (about one a day) on top of the rule; 0.02 would add about four a day.
- **Robin's own data can't tune anything** (1 held-out night, 77 training windows): every rule setting fires on that night because the PIR saw the bed (section 8). The settings therefore come from the 100 Aruba nights, and our own data is the reason for the placement requirement.

**Deployed (config defaults):** `trip_limit_min: 10.4`, `trip_rule_hours: [1, 5]`, `trip_feature: true`, `contamination: 0.005`. `python -m robin train` uses them; the brain reloads the new model.
