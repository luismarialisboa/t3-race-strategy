"""Deterministic 24-hour C1 practice session."""
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from random import Random

DURATION = 24 * 3600
SPEED = 30
FINISH_HOLD = 15
START = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
PERIODS = (
    {"from": 180, "to": 420, "label": "Safety Car"},
    {"from": 1050, "to": 1260, "label": "FCY"},
    {"from": 40_000, "to": 40_840, "label": "Safety Car"},
)
ROSTER = [
    (248, "T3 Racing", "C1"), (45, "Algarve Motorsport", "C1"),
    (19, "Atlantic Racing", "C1"), (61, "South Coast Racing", "C1"),
    (72, "Apex Portugal", "C1"), (81, "Marina Racing", "C1"),
    (108, "West Coast Motorsport", "C1 Guest"), (124, "Lusitania Racing", "C1 Guest"),
]


def condition(at):
    return next((p["label"] for p in PERIODS if p["from"] <= at < p["to"]), "Green")


def build_car(index, number, name, category):
    random = Random(number)
    pace = 140 + index * 0.6
    laps, stints, pits = [], [], []
    start = 0
    long_stops = {3, 6, 9, 12, 14}
    short_anomaly = {0} if index == 1 else set()
    for stint in range(16):
        driver = f"Driver {(stint + index) % 5 + 1}"
        at = start + (index * 0.7 if stint == 0 else 0)
        # Bring the first stop forward so the timers can be tested promptly.
        target = 570 + index * 47 if stint == 0 else 5550 + random.randint(-55, 55)
        end = min(DURATION, start + target) if stint < 15 else DURATION
        while at < end:
            flag = condition(at)
            seconds = round(pace + random.uniform(-2.2, 2.2) + (45 if flag != "Green" else 0), 3)
            if at + seconds > end:
                break
            at += seconds
            laps.append(dict(no=len(laps)+1, time=at, seconds=seconds, driver=driver, condition=flag))
        row = dict(id=str(stint+1), start=start, driver=driver)
        stints.append(row)
        if stint == 15 or end >= DURATION:
            break
        entry = end
        stop_seconds = 362 if stint in long_stops else 124
        if stint in short_anomaly:
            stop_seconds = 45
        exit_at = entry + stop_seconds + random.randint(0, 7)
        pits.append(dict(entry=entry, exit=exit_at))
        row.update(entry=entry, exit=exit_at)
        start = exit_at
    return dict(no=number, team=name, category=category, lapTimes=laps,
                times=[lap["time"] for lap in laps], pits=pits, stints=stints, pace=pace)


def message(at, text, car=None, sanction=None):
    return dict(time=at, text=text, car=car, sanction=sanction, type="Penalty" if sanction else "Race Control",
                ref=f"SIM-{at}")


MESSAGES = sorted([
    message(0, "Green flag. Practice replay started."),
    *(message(p["from"], p["label"] + " deployed.") for p in PERIODS),
    *(message(p["to"], "Green flag. Racing resumes.") for p in PERIODS),
    message(870, "Car #248: 5-second penalty for repeated track limits.", 248,
            dict(type="time", seconds=5)),
    *(message(at, f"WARNING FLAG #{car} - TRACK LIMITS", car)
      for at, car in ((300, 248), (1000, 248), (1200, 45), (1600, 248), (2200, 248), (2800, 248), (3400, 248))),
    message(1470, "Car #45: drive-through for speeding in the pit lane.", 45,
            dict(type="drive-through")),
    message(DURATION, "Chequered flag. Practice replay complete."),
], key=lambda entry: entry["time"])


class PortimaoReplay:
    def __init__(self):
        self.roster = [build_car(i, *entry) for i, entry in enumerate(ROSTER)]

    def snapshot(self, age):
        real_elapsed = max(0, age)
        cycle, offset = divmod(real_elapsed, DURATION / SPEED + FINISH_HOLD)
        now = min(DURATION, offset * SPEED)
        cars = []
        class_starts = {}
        for index, source in enumerate(self.roster):
            lap_count = bisect_right(source["times"], now)
            last = source["times"][lap_count-1] if lap_count else 0
            pits = [{**pit, "exit": pit["exit"] if pit["exit"] <= now else None}
                    for pit in source["pits"] if pit["entry"] <= now]
            stints = [{**stint, "entry": stint.get("entry") if (stint.get("entry") or DURATION) <= now else None,
                       "exit": stint.get("exit") if (stint.get("exit") or DURATION) <= now else None}
                      for stint in source["stints"] if stint["start"] <= now]
            in_pits = bool(pits and pits[-1]["exit"] is None)
            progress = min(.999, max(0, now-max(last,stints[-1]["start"])) / source["pace"])
            category = source["category"]
            class_starts[category] = class_starts.get(category, 0) + 1
            cars.append(dict(no=source["no"], team=source["team"], category=category, laps=lap_count,
                             lapTimes=source["lapTimes"][:lap_count], pits=pits, stints=stints,
                             driver=stints[-1]["driver"], last=last, progress=progress, inPits=in_pits,
                             startPos=index + 1, startClassPos=class_starts[category]))

        def gap(car, reference):
            laps = reference["laps"] - car["laps"]
            return f"{laps} lap" + ("s" if laps != 1 else "") if laps else round(max(0, car["last"]-reference["last"]), 1)

        def rank_at(moment):
            ranked = []
            for car in cars:
                done = [lap for lap in car["lapTimes"] if lap["time"] <= moment]
                last = done[-1]["time"] if done else 0
                ranked.append((car, len(done), last))
            ranked.sort(key=lambda item: (-item[1], item[2], item[0]["no"]))
            overall, class_rank, seen = {}, {}, {}
            for index, (car, _laps, _last) in enumerate(ranked):
                overall[car["no"]] = index + 1
                category = car["category"]
                seen[category] = seen.get(category, 0) + 1
                class_rank[car["no"]] = seen[category]
            return overall, class_rank

        at_start = {}
        for car in cars:
            moment = car["stints"][-1]["start"] if car["stints"] else 0
            if moment not in at_start:
                at_start[moment] = rank_at(moment)
            overall, class_rank = at_start[moment]
            car["stintPos"] = overall[car["no"]]
            car["stintClassPos"] = class_rank[car["no"]]

        cars.sort(key=lambda c:(-c["laps"], c["last"], c["no"]))
        classes = {}
        for i, car in enumerate(cars):
            category = car["category"]
            classes[category] = classes.get(category, 0) + 1
            car.update(pos=i+1, classPos=classes[category], leader=gap(car,cars[0]),
                       ahead=gap(car,cars[i-1]) if i else None)
        on_track = sorted((c for c in cars if not c["inPits"]),key=lambda c:-c["progress"])
        for i, car in enumerate(on_track):
            car.update(track=i+1, interval=round((on_track[i-1]["progress"]-car["progress"])*140, 1) if i else None)
        return dict(status=f"C1 simulation · 30× · loop {int(cycle)+1}", session=f"c1-replay-{int(cycle)+1}",
                    name="Portimão 24H C1 practice replay", elapsed=now, remaining=DURATION-now,
                    duration=DURATION, startedAt=(START + timedelta(days=int(cycle))).isoformat(),
                    running=now < DURATION, playbackRate=SPEED, pitSupported=True, penaltySupported=True,
                    flag="Finished" if now == DURATION else condition(now),
                    flagSource="Simulated race control", cars=cars,
                    messages=[item for item in MESSAGES if item["time"] <= now],
                    neutralizations=[{**p, "to": min(p["to"], now)} for p in PERIODS if p["from"] <= now])
