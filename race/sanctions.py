"""The penalties in Race Control messages, such as "DRIVE THROUGH CARS #38 #592 - OVERTAKING".

Feeds send only text. A message that is not clearly a decision counts as none, because engineers can add
a penalty to the totals by hand. Later messages can cancel, correct or repeat a penalty.
"""
import re

from .teamstream import mentioned_cars

DRIVE_THROUGH = re.compile(r"\bdrive[\s-]*(?:through|thru)\b", re.I)
STOP_AND_GO = re.compile(r"\bstop\s*(?:-\s*)?(?:and|&|n|\+)?\s*(?:-\s*)?go\b", re.I)
AMOUNT = r"(\d+)\s*-?\s*(s|secs?|seconds?|mins?|minutes?)\b"
DURATION = re.compile(r"\b" + AMOUNT, re.I)
TIME_PENALTY = re.compile(
    rf"\b{AMOUNT}\.?\s*(?:time\s+)?penalty\b|\bpenalty\s*(?:of|:|-)?\s*{AMOUNT}", re.I)
NOT_A_DECISION = re.compile(
    r"\b(?:investigat\w+|no (?:further|penalty|action)|nfa|(?<!be )served|cancel\w*|rescind\w*|revoked?|withdrawn"
    r"|removed|annulled|overturned|may|might|could|possible|if|reminder|risk)\b", re.I)
# What follows the car numbers is the reason, which can name another car.
REASON = re.compile(r"\bfor\b|\s-|-\s|:\s", re.I)
CANCELLED = re.compile(r"\b(?:cancel\w*|rescind\w*|revoked?|withdrawn|removed|annulled|overturned)\b", re.I)
PENALTY = re.compile(r"\bpenalt(?:y|ies)\b", re.I)
CORRECTION = re.compile(r"^\W*correct(?:ion|ed)\b", re.I)
REPEATED = 600  # The same penalty for the same reason this soon after is the same one, sent again.
CORRECTED = 1800
FIRST_CAR = re.compile(r"(?:\bcars?\s*#?\s*|#)\d{1,4}", re.I)


def seconds(number, unit):
    return int(number) * (60 if unit.lower().startswith("m") else 1)


def penalised_cars(text):
    first = FIRST_CAR.search(text)
    if not first:
        return []
    end = next((found.start() for found in REASON.finditer(text, first.end())
                if not re.match(r"[\s:-]*#", text[found.start():])), len(text))
    return mentioned_cars(text[:end])


def penalty_kind(text):
    found = {}
    time = TIME_PENALTY.search(text)
    if STOP_AND_GO.search(text):
        found["type"] = "stop-and-go"
        held = DURATION.search(text)
        if held:
            found["seconds"] = seconds(*held.groups())
    elif DRIVE_THROUGH.search(text):
        found["type"] = "drive-through"
    elif time:
        found["type"] = "time"
        found["seconds"] = seconds(*(time.groups()[:2] if time[1] else time.groups()[2:]))
    return found


def sanction_in(text):
    """The kind of penalty, its seconds when given, and the cars that got it. None when there is no penalty."""
    found = None if NOT_A_DECISION.search(text) else penalty_kind(text)
    cars = penalised_cars(text) if found else []
    return found | {"cars": cars} if cars else None


def reason(text):
    """What follows the cars, without spacing and punctuation."""
    first = FIRST_CAR.search(text)
    found = REASON.search(text, first.end()) if first else None
    return re.sub(r"[\W_]+", "", text[found.end():]).lower() if found else ""


def within(row, earlier, limit):
    times = row.get("time"), earlier.get("time")
    return None not in times and times[0] - times[1] <= limit


def read_penalties(rows):
    """Set each message's `sanction`. Its cars are only those for which that penalty still stands."""
    standing = {}  # The messages that penalise each car, oldest first.
    for row in sorted(rows, key=lambda row: row.get("time") or 0):
        text = row.get("text") or ""
        row["sanction"] = sanction = sanction_in(text)
        if sanction:
            for car in sanction["cars"]:
                given = standing.setdefault(car, [])
                for earlier in reversed(given):
                    same = all(sanction.get(key) == earlier["sanction"].get(key) for key in ("type", "seconds"))
                    if (CORRECTION.search(text) and within(row, earlier, CORRECTED)
                            or same and reason(text) == reason(earlier["text"]) and within(row, earlier, REPEATED)):
                        withdraw(given, earlier, car)
                        break
                given.append(row)
        elif CANCELLED.search(text) and not re.search(r"\b(?:investigat|not? )", text, re.I):
            kind = penalty_kind(text).get("type")
            if not kind and not PENALTY.search(text):
                continue  # It cancels something else, such as a lap time.
            for car in penalised_cars(text):
                given = standing.get(car, [])
                matching = [earlier for earlier in given if kind in (None, earlier["sanction"]["type"])]
                exact = [earlier for earlier in matching if reason(earlier["text"]) and
                         reason(earlier["text"]) in re.sub(r"[\W_]+", "", text).lower()]
                if matching:
                    withdraw(given, (exact or matching)[-1], car)
    return rows


def withdraw(given, row, car):
    given.remove(row)
    row["sanction"]["cars"].remove(car)


def with_sanctions(snapshot):
    """A recording from before penalties were read, with them added."""
    messages = read_penalties([dict(message) for message in snapshot.get("messages", [])])
    return dict(snapshot, messages=messages, penaltySupported=True)
