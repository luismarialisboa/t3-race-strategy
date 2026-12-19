"""Read the public GetRaceResults live timing page, for events without a TeamStream key.

The page holds the state from when it was loaded. A server-sent event stream then sends changes,
after the full state when the page has fallen behind. It has no lap
history, so laps and stops are known from the first connection on, and livehistory.py keeps them.
"""
import http.client
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from .sanctions import read_penalties
from .teamstream import CAUTIONS, clock_value, mentioned_cars

HOST = "livetiming.getraceresults.com"
LIMIT = 8 * 1024 * 1024
UNKNOWN = 2**63 - 1  # The page sends this for a time that is not set yet.
SECOND = 1_000_000  # Timestamps are microseconds since 1 January 2000, UTC.
EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
SAME_HEAT = 600 * SECOND  # A start can be corrected by a moment. A larger change is another heat.
FLAGS = {2: "Red", 3: "SC", 4: "Code 60", 5: "Finished", 6: "Green", 7: "FCY"}
HISTORY_FLAGS = {"RedFlag": "Red", "YellowFlag": "SC", "PurpleFlag": "Code 60", "FullCourseYellow": "FCY"}
DRIVER_COLUMNS = {"driver", "drivername", "currentdriver", "activedriver"}
PIT_COLORS = {"-2", "-3"}  # The page marks in laps and out laps with these.
LOG_INTERVAL = 60
LOCAL_YELLOW = re.compile(r"^(double )?yellow flag at\b", re.I)
CONNECTED = "Public live timing connected"


class ReloadRequested(Exception):
    """The server asked its clients to load the page again."""


def unpack(text):
    """Decompress lz-string's UTF-16 format."""
    bits = ((ord(char) - 32) >> shift & 1 for char in text for shift in range(14, -1, -1))

    def read(count):
        value = 0
        for index in range(count):
            value |= next(bits) << index
        return value

    try:
        code = read(2)
        if code == 2:
            return ""
        entry = chr(read(16 if code else 8))
        words, size, width, left = {3: entry}, 4, 3, 4
        out, length = [entry], 1
        while True:
            code = read(width)
            if code == 2:
                return "".join(out)
            if code < 2:
                words[size] = chr(read(16 if code else 8))
                code, size, left = size, size + 1, left - 1
                if not left:
                    left, width = 1 << width, width + 1
            if code in words:
                word = words[code]
            elif code == size:
                word = entry + entry[0]
            else:
                raise ValueError("Invalid compressed timing data")
            out.append(word)
            length += len(word)
            if length > LIMIT:
                raise ValueError("Timing data exceeds the size limit")
            words[size] = entry + word[0]
            size, left, entry = size + 1, left - 1, word
            if not left:
                left, width = 1 << width, width + 1
    except StopIteration:
        raise ValueError("Incomplete compressed timing data") from None


def whole(value):
    """A number from the page, or None when it is empty or not set."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return None if value == UNKNOWN else value


def gap_value(text):
    """Seconds, or a lap count such as "2 laps", from a gap cell."""
    text = (text or "").strip()
    laps = re.search(r"(\d+)\s*l(?:aps?)?\b", text, re.I)
    if laps:
        return f"{laps[1]} lap" + ("s" if int(laps[1]) != 1 else "")
    return clock_value(text.lstrip("+"))


class PublicSession:
    def __init__(self, name, clock=time.monotonic):
        self.lock = threading.Lock()
        self.name = name
        self.clock = clock
        self.status = "Connecting to public live timing"
        self.heat = {}
        self.offset = None
        self.received = None
        self.messages = {}
        self.columns = []
        self.rows = {}
        self.reset()

    def reset(self):
        """Forget what belongs to one heat."""
        self.cars = {}
        self.periods = []
        self.history = {}
        self.finished = None
        self.first_start = None

    def now(self):
        return None if self.offset is None else int(self.clock() * SECOND) + self.offset

    def set_time(self, stamp, exact=True):
        """Follow the server's clock. A time that is not exact can be old, so it only moves the clock forward."""
        if whole(stamp):
            offset = int(stamp) - int(self.clock() * SECOND)
            self.offset = offset if exact or self.offset is None else max(self.offset, offset)

    def heard(self):
        with self.lock:
            self.received = self.clock()

    def open(self, frame):
        """Apply the first message of a stream: the server time, or the compressed full state."""
        if frame.startswith("OK"):  # The state in the page is still current.
            with self.lock:
                self.set_time(frame[2:])
                self.status = CONNECTED
            return
        body, _, tail = frame.rpartition("::")
        try:
            stamp = int(tail, 16) if body else None
        except ValueError:
            stamp = None
        self.load(json.loads(unpack(body or frame)), stamp)
        with self.lock:
            self.status = CONNECTED

    def load(self, entries, stamp=None):
        """Apply a full state."""
        # Heat first, as it decides whether this is still the same one. Cars must exist before their passings.
        order = {"h_i": 0, "r_i": 1, "t_i": 2}
        with self.lock:
            self.set_time(stamp)
            for handle, data in sorted(entries, key=lambda entry: order.get(entry[0], 3)):
                self.apply(handle, data, live=False)

    def ingest(self, handle, data):
        if handle == "_":
            self.open(data)
        elif handle.startswith("$_Reload"):
            raise ReloadRequested("The timing server asked for a reload")
        else:
            with self.lock:
                self.apply(handle, data, live=True)

    def apply(self, handle, data, live):
        if handle == "s_t":
            self.set_time(data)
        elif handle in ("h_i", "h_h") and data:
            self.apply_heat(data)
        elif handle == "r_i" and data:
            self.apply_layout(data.get("l"))
            self.apply_cells(data.get("r") or [], live=False)
        elif handle == "r_l":
            self.apply_layout(data)
        elif handle == "r_c" and data:
            self.apply_cells(data, live)
        elif handle == "r_d":
            first = whole(data) or 0
            self.rows = {index: row for index, row in self.rows.items() if index < first}
        elif handle == "t_i" and data:
            for passing in data.get("d") or []:
                self.apply_passing(passing)
        elif handle == "t_p" and data:
            for passing in data:
                self.apply_passing(passing)
        elif handle in ("a_i", "a_u") and data:
            self.apply_statistics(data)
        elif handle == "e_l":
            self.apply_log(json.loads(unpack(data)) if isinstance(data, str) and data else data)
        elif handle == "e_a":
            self.messages = {}
        elif handle == "e_d" and data:
            self.messages.pop(data, None)
        elif handle == "m_i" and data:
            for message in data:
                self.apply_message(message)
        elif handle in ("m_c", "e_m") and data:
            self.apply_message(data)

    def apply_heat(self, data):
        self.set_time(data.get("q"), exact=False)
        name, start = data.get("n"), whole(data.get("s"))
        known = whole(self.heat.get("s"))
        renamed = name and self.heat.get("n") and name != self.heat["n"]
        restarted = start and (not known or abs(start - known) > SAME_HEAT)
        if renamed:
            self.heat = {}
        if renamed or restarted:
            self.reset()
            self.heat.pop("r", None)
        kept = {key: value for key, value in data.items() if value is not None}
        if known and not renamed and not start:
            kept.pop("s", None)
        if "r" in kept:
            kept["read"] = kept.get("q")  # When the running clock showed this time.
        self.heat.update(kept)
        self.first_start = self.first_start or whole(self.heat.get("s"))
        if "f" in kept:
            self.apply_flag(FLAGS.get(kept["f"]))

    def apply_flag(self, label):
        now = self.now()
        if self.periods and self.periods[-1][0] == label:
            return
        if self.periods and self.periods[-1][2] is None:
            self.periods[-1][2] = now
        self.periods.append([label, now, None])
        self.finished = (self.finished or now) if label == "Finished" else None

    def apply_layout(self, layout):
        self.rows = {}
        self.columns = []
        for column in (layout or {}).get("h") or []:
            name = (column.get("n") or "").lower().replace(" ", "")
            if name in DRIVER_COLUMNS or (column.get("c") or "").strip().lower() == "driver":
                name = "driver"
            self.columns.append(name)

    def apply_cells(self, cells, live):
        changed = {}
        for cell in cells:
            row, column, value = cell[:3]
            if row < 0 or not 0 <= column < len(self.columns) or value is None:
                continue
            name = self.columns[column]
            # The three sector columns share a name, and none of them is used here.
            self.rows.setdefault(row, {})[name] = (value, cell[3] if len(cell) > 3 else None)
            changed.setdefault(row, set()).add(name)
        for index, names in changed.items():
            row = self.rows[index]
            number = whole(self.value(row, "startnumber"))
            if number is None:
                continue
            car = self.car(number)
            moved = "startnumber" in names
            if moved or names & {"position", "position_in_class"}:
                self.note_places(car, row)
            if moved or "lastroundtime" in names:
                self.note_lap(car, row, live and not moved)

    @staticmethod
    def value(row, name):
        return row.get(name, ("", None))[0]

    def car(self, number):
        return self.cars.setdefault(number, {
            "laps": [], "pits": [], "start": None, "crossed": None,
            "passing": None, "in_pit": False, "driven": False,
        })

    def note_places(self, car, row):
        places = [whole(self.value(row, "position")), whole(self.value(row, "position_in_class"))]
        if places[0] is None:
            return
        if car["start"] is None and self.heat.get("s"):
            car["start"] = places
        stop = car["pits"][-1] if car["pits"] else None
        if stop and stop["exit"] and stop["places"] is None:
            stop["places"] = places

    def note_lap(self, car, row, live):
        value, color = row.get("lastroundtime", ("", None))
        duration, now, start = whole(value), self.now(), whole(self.heat.get("s"))
        if not duration or duration < 0 or now is None or not start:
            return
        car["driven"] = True
        last = car["laps"][-1] if car["laps"] else None
        if not live and last and last["duration"] == duration:
            return
        state = self.value(row, "state")
        # The expected arrival is the last crossing plus the best lap, or the last lap when there is no best yet.
        at = whole(state[1:]) if state.startswith("E") else None
        at = at - (whole(self.value(row, "fastestroundtime")) or duration) if at else None
        # Each sector updates the expected arrival, so it is exact only when the lap has just ended.
        estimated = not live
        if at is None or not (now - 30 * SECOND if live else start) <= at <= now + 5 * SECOND:
            at = car["crossed"]
            if at is None or (live and now - at > 15 * SECOND):
                if not live:
                    return
                at, estimated = now, True
        if last and at - last["at"] < 20 * SECOND:
            if abs(at - last["at"]) < 20 * SECOND:
                last["duration"] = duration  # The timekeeper corrected this lap.
            return
        counted = whole(self.value(row, "laps")) or 0
        best = whole(self.value(row, "fastestroundnumber")) or 0
        number = max(counted, best, last["no"] + 1 if last else 1)
        pitted = any(pit["entry"] <= at and (pit["exit"] is None or pit["exit"] > at - duration)
                     for pit in car["pits"])
        car["laps"].append({
            "no": number, "at": at, "duration": duration, "estimated": estimated,
            "pit": pitted or color in PIT_COLORS, "driver": self.value(row, "driver") or None,
        })

    def apply_passing(self, passing):
        number, distance, sector = whole(passing[1]), passing[2], passing[4]
        in_lane, at = bool(passing[6]), whole(passing[7])
        start = whole(self.heat.get("s"))
        if number is None or at is None:
            return
        car = self.car(number)
        if car["passing"] and car["passing"]["at"] > at:
            return
        # A passing of the pit exit loop is still in the lane, but already belongs to a sector.
        in_pit = sector < 0
        car["passing"] = {"at": at, "distance": distance}
        car["in_pit"] = in_pit
        if not start or at < start:
            return
        if distance == 0 or in_lane and 0 <= distance < 1000:
            car["crossed"] = at
            last = car["laps"][-1] if car["laps"] else None
            if last and last["estimated"] and abs(at - last["at"]) < 60 * SECOND:
                last.update(at=at, estimated=False)
        stop = car["pits"][-1] if car["pits"] else None
        if in_pit:
            # A car that has not driven yet is waiting in its garage, which is not a stop.
            if car["driven"] and (stop is None or stop["exit"] is not None):
                car["pits"].append({"entry": at, "exit": None, "places": None})
        else:
            car["driven"] = True
            if stop and stop["exit"] is None:
                stop["exit"] = at
                for row in self.rows.values():
                    if whole(self.value(row, "startnumber")) == number:
                        self.note_places(car, row)

    def history_states(self):
        """The heat, and what is known of each car in a form that can be stored."""
        with self.lock:
            if not self.first_start or not self.heat.get("n"):
                return None, {}
            return (self.heat["n"], self.first_start), {
                number: {
                    "start": car["start"],
                    "laps": [[lap["no"], lap["at"], lap["duration"], int(lap["estimated"]), int(lap["pit"]),
                              lap["driver"]] for lap in car["laps"]],
                    "pits": [[pit["entry"], pit["exit"], pit["places"]] for pit in car["pits"]],
                } for number, car in self.cars.items() if car["driven"]}

    def restore(self, heat, states):
        """Add the stored history of this heat to what this connection has seen."""
        with self.lock:
            if heat[0] != self.heat.get("n") or not self.first_start or abs(heat[1] - self.first_start) > SAME_HEAT:
                return
            self.first_start = heat[1]
            for number, state in states.items():
                self.merge(self.car(number), state)

    @staticmethod
    def merge(car, state):
        car["driven"] = True
        car["start"] = state["start"] or car["start"]
        names = ("no", "at", "duration", "estimated", "pit", "driver")
        laps = []
        stored = [dict(zip(names, lap)) for lap in state["laps"]]
        found = []
        # Exact times come first, then the earliest estimate, as later sectors only push the estimate back.
        for lap in sorted(car["laps"] + stored, key=lambda lap: (bool(lap["estimated"]), lap["at"])):
            if not lap["estimated"] or not any(lap["duration"] == other["duration"] and
                                               abs(lap["at"] - other["at"]) < 300 * SECOND for other in found):
                found.append(lap)
        for lap in sorted(found, key=lambda lap: lap["at"]):
            lap = lap | {"estimated": bool(lap["estimated"]), "pit": bool(lap["pit"])}
            if laps and lap["at"] - laps[-1]["at"] < 20 * SECOND:
                known = laps[-1]
                better = lap if known["estimated"] and not lap["estimated"] else known
                laps[-1] = better | {"no": max(known["no"], lap["no"]), "pit": known["pit"] or lap["pit"],
                                     "driver": known["driver"] or lap["driver"]}
            else:
                laps.append(lap)
        for before, lap in zip(laps, laps[1:]):
            lap["no"] = max(lap["no"], before["no"] + 1)
        car["laps"] = laps

        pits = []
        stored = [dict(zip(("entry", "exit", "places"), pit)) for pit in state["pits"]]
        for pit in sorted(car["pits"] + stored, key=lambda pit: pit["entry"]):
            known = pits[-1] if pits else None
            # A connection made during a stop only knows a later loop in the pit lane as its entry.
            if known and pit["entry"] < (known["exit"] or known["entry"] + 120 * SECOND):
                known["exit"] = known["exit"] or pit["exit"]
                known["places"] = known["places"] or pit["places"]
            else:
                pits.append(dict(pit))
        passing = car["passing"]
        for index, pit in enumerate(pits):
            if pit["exit"]:
                continue
            # Nobody saw this car leave. It was out by its next lap, stop or passing on track.
            later = [lap["at"] for lap in laps if lap["at"] > pit["entry"] + 120 * SECOND]
            if index + 1 < len(pits):
                pit["exit"] = min([pits[index + 1]["entry"], *later])
            elif passing and not car["in_pit"] and passing["at"] > pit["entry"]:
                pit["exit"] = min([passing["at"], *later])
        car["pits"] = pits

    def apply_statistics(self, data):
        finish = whole(data.get("f"))
        if finish and self.finished and finish > (self.first_start or 0):
            self.finished = finish
        for index, entry in (data.get("i") or {}).items():
            self.history.setdefault(index, {}).update(entry)
        if whole(data.get("iC")) is not None:
            self.history = {index: entry for index, entry in self.history.items() if int(index) <= int(data["iC"])}

    def apply_log(self, listed):
        """Follow the official list of messages, also when Race Control took one away."""
        if not listed:
            return
        for message in listed:
            self.apply_message(message)
        kept = {message.get("Id") for message in listed}
        oldest = min((whole(message.get("ts")) or 0 for message in listed), default=0)
        for identifier, message in list(self.messages.items()):
            # The list can be a moment older than the stream, and it may not go back to the first message.
            settled = self.clock() - message["heard"] > 2 * LOG_INTERVAL
            if identifier not in kept and settled and (message["at"] or 0) >= oldest:
                del self.messages[identifier]

    def refresh_log(self, listed):
        with self.lock:
            self.apply_log(listed)

    def apply_message(self, message):
        identifier, text = message.get("Id"), message.get("t")
        if not identifier:
            return
        known = self.messages.get(identifier)
        stamp = whole(message.get("ts"))
        if known:
            known["text"] = text or known["text"]
            known["at"] = stamp or known["at"]
        # Marshal post yellows change every few seconds and would bury the messages to the teams.
        elif text and not LOCAL_YELLOW.match(text.strip()):
            self.messages[identifier] = {"text": text.strip(), "at": stamp or self.now(), "heard": self.clock()}

    def neutralizations(self, elapsed, now):
        official = []
        current, changed, _end = self.periods[-1] if self.periods else (None, None, None)
        for entry in self.history.values():
            label, begin = HISTORY_FLAGS.get(entry.get("k")), whole(entry.get("f"))
            if label and begin:
                end = whole(entry.get("t"))
                if end is None and current not in (None, label):
                    end = max(begin, changed or begin)  # The flag has changed, and the list will follow.
                official.append((label, begin, end))
        own = [(label, begin, end) for label, begin, end in self.periods if label in CAUTIONS and begin]
        if official:
            # The official list can trail the flag, so keep a running period it does not have yet.
            covered = max(end or now for _label, _begin, end in official)
            own = [period for period in own if period[2] is None and period[1] >= covered]
        return [{"from": elapsed(begin), "to": elapsed(end or now), "label": label}
                for label, begin, end in sorted(official + own, key=lambda period: period[1])]

    def message_rows(self, start, elapsed):
        rows = []
        for identifier, message in self.messages.items():
            at = message["at"]
            if start and at is not None and at < start:
                continue  # It belongs to an earlier session of the event.
            cars = mentioned_cars(message["text"])
            rows.append({
                "time": elapsed(at) if start and at is not None else None, "text": message["text"],
                "car": cars[0] if cars else None, "cars": cars, "ref": identifier, "key": f"id:{identifier}",
                "type": "Penalty notice" if re.search(r"\bpenalty\b", message["text"], re.I) else "Race Control",
            })
        rows = read_penalties(sorted(rows, key=lambda row: row["time"] or 0))
        for row in rows:
            if row["sanction"]:
                row["type"] = "Penalty notice"
        return rows

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def _snapshot(self):
        start, now = whole(self.heat.get("s")), self.now()
        heat = self.heat.get("n")
        result = {
            "status": self.status, "session": None, "name": " · ".join(filter(None, (self.name, heat))),
            "cars": [], "elapsed": None, "remaining": None, "running": False, "flag": None,
            "flagSource": "Official live timing page", "neutralizations": [], "pitSupported": True,
            "penaltySupported": True,
        }
        if not start or now is None:
            result["messages"] = self.message_rows(None, None)
            if heat and self.status == CONNECTED:
                result["status"] = f"{CONNECTED} · waiting for the start"
            return result
        age = max(0, self.clock() - self.received) if self.received is not None else 0
        # The server writes at least every ten seconds. After a longer silence the clock stops.
        if age > 45:
            now -= int((age - 45) * SECOND)
        now = max(start, min(now, self.finished or now))

        def elapsed(stamp):
            return max(0, (stamp - start) / SECOND)

        end = whole(self.heat.get("e"))
        flag = self.periods[-1][0] if self.periods else None
        if flag is None:
            # While a stopped session waits to restart, only the official list still names its flag.
            flag = next((HISTORY_FLAGS.get(entry.get("k")) for entry in self.history.values()
                         if whole(entry.get("f")) and not whole(entry.get("t"))), None)
        neutral = self.neutralizations(elapsed, now)
        result.update(
            session=f"{self.name} | {heat} | {self.first_start // SECOND}", elapsed=elapsed(now), flag=flag,
            neutralizations=neutral, messages=self.message_rows(start, elapsed),
            startedAt=(EPOCH + timedelta(seconds=start / SECOND)).isoformat(timespec="seconds"),
            running=flag not in ("Red", "Finished", None) and self.status == CONNECTED,
        )
        left = self.to_go(now)
        if left is None and end and end > start:
            left = max(0, end - now)
        if left is not None:
            result.update(duration=elapsed(now + left), remaining=left / SECOND)
        if age > 20 and result["running"]:
            result["clockAge"] = min(45, age)
            result["elapsed"] = max(0, result["elapsed"] - result["clockAge"])
        cars = [self.car_row(row, elapsed, neutral) for row in self.rows.values()
                if whole(self.value(row, "startnumber")) is not None]
        cars.sort(key=lambda car: (car["pos"] is None, car["pos"] or 0, car["no"]))
        self.add_track_order(cars, now)
        result["cars"] = cars
        return result

    def to_go(self, now):
        """The page's "To go": the session's length minus its own running clock, which Race Control can hold."""
        length, shown, read = (whole(self.heat.get(key)) for key in ("lt", "r", "read"))
        if not length or length < 0 or shown is None or not read:
            return None
        return max(0, length - shown - (0 if self.heat.get("h") else now - read))

    def car_row(self, row, elapsed, neutral):
        number = whole(self.value(row, "startnumber"))
        car = self.car(number)
        driver = self.value(row, "driver") or None

        def condition(lap, at):
            if lap["pit"]:
                return "Pit lap"
            return next((term["label"] for term in reversed(neutral) if term["from"] <= at < term["to"]), "Green")

        laps = [{"no": lap["no"], "time": elapsed(lap["at"]), "seconds": lap["duration"] / SECOND,
                 "driver": lap["driver"], "condition": condition(lap, elapsed(lap["at"]))} for lap in car["laps"]]
        pits = [{"entry": elapsed(pit["entry"])} | ({"exit": elapsed(pit["exit"])} if pit["exit"] else {})
                for pit in car["pits"]]
        stints = []
        begin = 0
        for pit in [*pits, {}]:
            if begin is None:
                break
            until = pit.get("entry", float("inf"))
            names = [lap["driver"] for lap in laps if begin < lap["time"] <= until and lap["driver"]]
            stints.append({"start": begin, "driver": names[-1] if names else None} | pit)
            begin = pit.get("exit")
        if driver and "entry" not in stints[-1]:
            stints[-1]["driver"] = driver
        # These are the places at the start of the current stint.
        finished = [pit for pit in car["pits"] if pit["exit"]]
        places = (finished[-1]["places"] if finished else car["start"]) or (None, None)
        started = car["start"] or (None, None)
        position = whole(self.value(row, "position"))
        laps_done = max(whole(self.value(row, "laps")) or 0, whole(self.value(row, "fastestroundnumber")) or 0,
                        laps[-1]["no"] if laps else int(whole(self.value(row, "lastroundtime")) is not None))
        best = whole(self.value(row, "fastestroundtime"))
        return {
            "no": number, "bestLap": best / SECOND if best and best > 0 else None, "team": self.value(row, "name") or f"Car #{number}",
            "category": self.value(row, "class") or None, "laps": laps_done, "lapTimes": laps, "pits": pits,
            "stints": stints, "driver": driver, "inPits": car["in_pit"], "pos": position,
            "classPos": whole(self.value(row, "position_in_class")), "startPos": started[0],
            "startClassPos": started[1], "stintPos": places[0], "stintClassPos": places[1],
            "leader": 0 if position == 1 else gap_value(self.value(row, "hole")),
            "ahead": None if position == 1 else gap_value(self.value(row, "diff")),
        }

    def add_track_order(self, cars, now):
        def passing(car):
            return self.cars[car["no"]]["passing"]

        # A car that has stopped passing loops is not on track any more.
        moving = [car for car in cars if not car["inPits"] and passing(car)
                  and now - passing(car)["at"] < 600 * SECOND]
        moving.sort(key=lambda car: (-passing(car)["distance"], passing(car)["at"]))
        previous = None
        for index, car in enumerate(moving):
            here = passing(car)
            same_loop = previous is not None and previous["distance"] == here["distance"]
            car.update(track=index + 1, interval=(here["at"] - previous["at"]) / SECOND if same_loop else None)
            previous = here


def fetch(path, accept="*/*", timeout=20):
    connection = http.client.HTTPSConnection(HOST, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Accept": accept})
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
    except BaseException:
        connection.close()
        raise
    return connection, response


def fetch_text(path):
    connection, response = fetch(path)
    try:
        data = response.read(LIMIT + 1)
    finally:
        connection.close()
    if len(data) > LIMIT:
        raise ValueError("Timing page exceeds the size limit")
    return data.decode("utf-8")


def page_details(page):
    """The stream's address details, and the state in the page as the messages the stream would send."""
    app = re.search(r"LiveTimingApp\((\{.*\})\);", page)
    if not app:
        raise ValueError("The timing page has changed")
    details = json.loads(app[1])
    found = {}
    for call in re.finditer(r"\b(h_h|r_l|r_c|a_u|m_i|t_i|setMessages)\((?=[\[{])", page):
        found[call[1]], _end = json.JSONDecoder().raw_decode(page, call.end())
    state = [["h_i", found.get("h_h")], ["r_i", {"l": found.get("r_l"), "r": found.get("r_c")}],
             ["t_i", found.get("t_i")], ["a_i", found.get("a_u")], ["m_i", found.get("m_i")],
             ["e_l", found.get("setMessages")]]
    return details["tid"], str(details["dm"]), state


def begin(query):
    """Confirm the stream. The server can answer this only after it has sent the first data."""
    try:
        fetch_text(f"/lt/start?{query}")
    except (OSError, ValueError, http.client.HTTPException) as error:
        print(f"Public live timing start: {type(error).__name__}: {error}", flush=True)


def keep_log(session, event, stopped):
    """Read the official list of messages again and again. The stream does not report every change to it."""
    while not stopped.wait(LOG_INTERVAL):
        try:
            _stream, _build, state = page_details(fetch_text(f"/{event}"))
            session.refresh_log(dict(state)["e_l"])
        except Exception as error:  # The stream goes on, and the next round tries again.
            print(f"Race Control messages were not read again. {type(error).__name__}: {error}", flush=True)


def receive(session, event, sync):
    stream_id, build, state = page_details(fetch_text(f"/{event}"))
    session.load(state)
    sync(session)
    query = {"_tk": stream_id, "_gr": "w", "_tkdm": build, "clientProtocol": "1.5"}
    query["connectionToken"] = json.loads(fetch_text(f"/lt/negotiate?{urlencode(query)}"))["ConnectionToken"]
    query = urlencode(query | {"transport": "serverSentEvents"})
    connection, response = fetch(f"/lt/connect?{query}", "text/event-stream", timeout=45)
    stopped = threading.Event()
    threading.Thread(target=keep_log, args=(session, event, stopped), daemon=True).start()
    try:
        started = False
        while True:
            line = response.readline(LIMIT + 1)
            if not line:
                raise EOFError("Timing stream ended")
            if len(line) > LIMIT:
                raise ValueError("Timing message exceeds the size limit")
            session.heard()
            sync(session)
            line = line.strip()
            if not line.startswith(b"data: {"):
                continue
            frame = json.loads(line[6:])
            if frame.get("S") and not started:
                started = True
                threading.Thread(target=begin, args=(query,), daemon=True).start()
            for entry in frame.get("M") or []:
                if isinstance(entry, list) and len(entry) == 2:
                    session.ingest(*entry)
    finally:
        stopped.set()
        connection.close()


def follow(session, event, sync=lambda session: None):
    """Keep the session connected for as long as the process runs. `sync` stores its history."""
    delay, last_error = 5, None
    while True:
        begun = time.monotonic()
        try:
            receive(session, event, sync)
        except Exception as error:  # An unexpected page change must not end the timing thread.
            detail = f"{type(error).__name__}: {error}"
            if detail != last_error:
                print(f"Public live timing reconnecting. {detail}", flush=True)
                last_error = detail
            with session.lock:
                session.status = "Public live timing reconnecting"
        delay = 5 if time.monotonic() - begun > 60 else min(60, delay * 2)
        time.sleep(delay)
