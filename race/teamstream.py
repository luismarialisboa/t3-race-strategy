"""Serve the local race app and relay GetRaceResults TeamStream live race timing."""
from contextlib import nullcontext
import gzip
from datetime import datetime
import math
import re
import io
import socket
import ssl
import struct
import threading
import time
import xml.etree.ElementTree as ET

REPLAY_HOST = "replayer.timeservice.nl"
REPLAY_KEY = "bv8dr79as"  # Public developer replay key documented by Time Service.
LIMIT = 32 * 1024 * 1024
CONNECTOR_BUILD = "live-race-20261212c"

def number(node, key):
    try:
        return int(node.findtext(key, ""))
    except ValueError:
        return None

def read_frame(reader):
    header = reader.read(4)
    if len(header) != 4:
        raise EOFError("Timing stream ended")
    if header == b"AUTH":
        raise PermissionError("TeamStream rejected the access key")
    length, = struct.unpack("<I", header)
    if not 0 < length <= LIMIT:
        raise ValueError("Invalid TeamStream frame size")
    data = reader.read(length)
    if len(data) != length:
        raise EOFError("Incomplete timing frame")
    if data.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as original:
            data = original.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("Timing frame exceeds decoded size limit")
    return data

def read_replay_line(reader):
    data = reader.readline(LIMIT + 1)
    if not data:
        raise EOFError("Timing stream ended")
    if len(data) > LIMIT:
        raise ValueError("Timing message exceeds the size limit")
    if not data.endswith(b"\n"):
        if data.strip() == b"AUTH DENIED":
            raise PermissionError("Public replay access key rejected")
        raise EOFError("Incomplete TeamStream replay message")
    return data.rstrip(b"\r\n")


FLAGS = {-2:"Finished", -3:"Red", -4:"Green", -5:"Code 60", -6:"SC", -7:"Green",
         -8:"Green", -9:"Green", -13:"FCY", -14:"Green", -9992:"Green"}
LOWER_FLAGS = {-7:"Red", -8:"Code 60", -9:"SC", -14:"FCY"}
CAUTIONS = {"SC", "FCY", "Code 60", "Red"}
CONTROL_FLAGS = (
    (re.compile(r"^(?:(?:the )?safety car|sc) (?:is )?(?:deployed|on track|active)\b",re.I), "SC"),
    (re.compile(r"^(?:full course yellow|fcy) (?:is )?(?:deployed|active|in effect)\b",re.I), "FCY"),
    (re.compile(r"^code ?60 (?:is )?(?:deployed|active|in effect)\b",re.I), "Code 60"),
    (re.compile(r"^red flag (?:is )?(?:deployed|shown|active)\b",re.I), "Red"),
    (re.compile(r"^(?:green flag(?: at all posts)?|track (?:is )?green)[.!]?$",re.I), "Green"),
)

def state_from_message(message):
    for pattern,state in CONTROL_FLAGS:
        if pattern.search(message.strip()):
            return state
    return None

CAR_LIST = re.compile(
    r"(?:\bcars\s*#?\s*)(\d{1,4}(?:(?:\s*(?:,|&|/|\+)\s*(?:and\s+)?|\s+and\s+)#?\s*\d{1,4}\b"
    r"(?![:.]\d|\s*-?\s*(?:s|secs?|seconds?|mins?|minutes?|laps?)\b))*)", re.I)
# Race Control sometimes leaves out the space after a number, as in "CAR #432UNDER INVESTIGATION".
CAR_NUMBER = re.compile(r"(?:\bcar\s*#?\s*|#)(\d{1,4})(?:\b|(?=[a-z]{3}))", re.I)

def mentioned_cars(text):
    """Every car number named in a message, in reading order."""
    found = [(match.start(), int(match[1])) for match in CAR_NUMBER.finditer(text)]
    for group in CAR_LIST.finditer(text):
        found += [(group.start(1)+item.start(), int(item[0])) for item in re.finditer(r"\d+", group[1])]
    return list(dict.fromkeys(number for _position, number in sorted(found)))

ORIGIN = datetime(2000, 1, 1)

def clock_value(text):
    if not text:
        return None
    try:
        parts = [float(part) for part in text.replace(",", ".").split(":")]
        if not 1 <= len(parts) <= 3 or not all(math.isfinite(part) and part >= 0 for part in parts):
            return None
        return sum(part * 60**index for index, part in enumerate(reversed(parts)))
    except ValueError:
        return None

def local_milliseconds(text):
    if not text:
        return None
    for fmt in ("%d.%m.%Y %H:%M:%S.%f", "%d.%m.%Y %H:%M:%S"):
        try:
            return round((datetime.strptime(text, fmt) - ORIGIN).total_seconds() * 1000)
        except ValueError:
            pass
    return None

def competitor_name(node):
    return " ".join(filter(None, (node.findtext("first"), node.findtext("name")))) or node.findtext("short", "")

def gap_between(car, reference):
    if not reference or car is reference:
        return None
    laps = reference["laps"] - car["laps"]
    if laps > 0:
        return f"{laps} lap" + ("s" if laps != 1 else "")
    if laps == 0 and car["line"] and reference["line"] and car["line"][1] == reference["line"][1]:
        return max(0, (car["line"][0] - reference["line"][0]) / 1000)
    return None

class TimingSession:
    def __init__(self):
        self.lock = threading.Lock()
        self.status = "Connecting to TeamStream"
        self.session = None
        self.loops = {}
        self.enrolled = {}
        self.events = {}
        self.messages = {}
        self.remaining = None
        self.received = None

    def reset_events(self):
        self.events.clear()
        self.messages.clear()
        self.remaining = None
        self.received = None

    def ingest(self, frame):
        if frame.strip() in (b"AUTH DENIED", b"<error>AUTH DENIED</error>"):
            raise PermissionError("TeamStream rejected the access key")
        frame = frame.removeprefix(b"\xef\xbb\xbf").strip()
        if not frame:
            return False
        if b"<!DOCTYPE" in frame.upper() or b"<!ENTITY" in frame.upper():
            raise ValueError("Unsupported XML declaration")
        frame = re.sub(rb"<\?xml\s+[^?]*\?>",b"",frame)
        nodes = ET.fromstring(b"<data>" + frame + b"</data>")
        refresh = False
        with self.lock:
            for node in nodes:
                if node.tag == "session":
                    session = tuple(node.findtext(field, "") for field in ("event", "track", "name", "start", "end"))
                    if self.session is None or session[:4] != self.session[:4]:
                        self.reset_events()
                    self.session = session
                    self.loops = {
                        loop.findtext("id"): (loop.findtext("func", ""), number(loop, "pos"), loop.findtext("pit") == "1")
                        for loop in node.findall("loop")
                    }
                    self.enrolled = {}
                    for car in node.findall("enrollment"):
                        no = number(car, "nr")
                        if no is None or no < 0:
                            continue
                        drivers = {member.findtext("nr", ""): competitor_name(member) for member in car.findall("teammember")}
                        self.enrolled[no] = {
                            "team": car.findtext("team") or competitor_name(car) or f"Car #{no}",
                            "category": car.findtext("class") or None,
                            "drivers": drivers, "solo": competitor_name(car) if not drivers else None,
                        }
                    self.status = "TeamStream connected"
                elif node.tag in ("pass", "pas", "mpass", "mpas"):
                    timestamp = number(node, "ms")
                    raw_number = node.findtext("nr", "").strip().translate(str.maketrans({"⚐":None,"⚑":None,"️":None,"︎":None,"−":"-"})).strip()
                    try:
                        no = int(raw_number)
                    except ValueError:
                        continue
                    event_id = node.findtext("enr") or (no, timestamp, node.findtext("loopid"))
                    if node.findtext("status", "").strip():
                        self.events.pop(event_id, None)
                    elif node.tag in ("mpass", "mpas") and event_id in self.events:
                        if node.findtext("dnr"):
                            self.events[event_id]["driver"] = node.findtext("dnr")
                    elif timestamp is not None and node.tag in ("pass", "pas"):
                        self.events[event_id] = {
                            "stamp":timestamp, "no":no, "loop":node.findtext("loopid"),
                            "lap":number(node,"lap"), "pos":number(node,"pos"), "classPos":number(node,"cpos"),
                            "seconds":clock_value(node.findtext("laptime")), "driver":node.findtext("dnr"),
                        }
                        self.received = time.monotonic()
                elif node.tag == "smsg" and node.findtext("text"):
                    stamp = local_milliseconds(node.findtext("start"))
                    self.messages[node.findtext("id") or (stamp,node.findtext("text"))] = (
                        stamp, node.findtext("text"), number(node,"type"))
                elif node.tag == "remaining":
                    self.remaining = clock_value(node.text)
                elif node.tag in ("brk","refresh"):
                    refresh = True
        return refresh

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def _messages(self, elapsed):
        from .sanctions import read_penalties  # It uses this module.
        tags = {1:"Race Director",2:"Penalty notice",3:"Race Director report",4:"Race Control",5:"Timing"}
        rows = []
        for identifier,(stamp,value,kind) in self.messages.items():
            match = CAR_NUMBER.search(value)
            known = isinstance(identifier,str)
            rows.append({"time":elapsed(stamp) if stamp is not None and elapsed else None,
                         "car":int(match[1]) if match else None,"cars":mentioned_cars(value),
                         "type":tags.get(kind,"Timing message"),"text":value,
                         "ref":identifier if known else "",
                         "key":f"id:{identifier}" if known else f"at:{stamp}:{value}"})
        return read_penalties(rows)

    def _snapshot(self):
        result = {"status":self.status,"session":None,"cars":[],"messages":[],"elapsed":None,"remaining":self.remaining,
                  "flag":None,"neutralizations":[],"pitSupported":False,"penaltySupported":True,
                  "build":CONNECTOR_BUILD,"passagesReceived":sum(item["no"]>=0 for item in self.events.values())}
        if self.session is None:
            return result
        event, track, name, planned_start, planned_end = self.session
        result.update(session=" | ".join(self.session),name=" · ".join(filter(None,(event,track,name))))
        ordered = sorted(self.events.values(),key=lambda p:p["stamp"])
        events = [entry for entry in ordered if entry["no"] < 0 and entry["no"] in FLAGS]
        green = next((entry["stamp"] for entry in events if entry["no"] == -4),None)
        if green is None:
            green = next((entry["stamp"] for entry in events if entry["no"] == -9992),None)
        start = green if green is not None else local_milliseconds(planned_start)
        latest = ordered[-1]["stamp"] if ordered else None
        # Race Control can speak before any car crosses a loop, so there is no race clock yet.
        result["messages"] = self._messages(None)
        if latest is None:
            if self.status == "TeamStream connected":
                result["status"] = "TeamStream connected · waiting for timing passages"
            return result
        if start is None or start > latest:
            vehicle = next((entry for entry in ordered if entry["no"] >= 0),None)
            if vehicle is None:
                return result
            start = vehicle["stamp"]
            result["clockSource"] = "First received vehicle passage"
        else:
            result["clockSource"] = "Start flag" if green is not None else "Scheduled start"
        def elapsed(stamp):
            return max(0,(stamp-start)/1000)
        flag = None
        state_begin = 0
        neutralizations = []
        last_seen = elapsed(latest)
        duration = local_milliseconds(planned_end)
        duration = (duration-start)/1000 if duration and duration>start and result["clockSource"] != "First received vehicle passage" else None
        result.update(elapsed=last_seen,duration=duration)
        transitions = [(event["stamp"],1,event["no"],FLAGS[event["no"]]) for event in events]
        for stamp,text,kind in self.messages.values():
            if stamp is None or stamp > latest+120000 or kind not in (0,1,4,5,None):
                continue
            reported = state_from_message(text)
            if reported:
                transitions.append((stamp,0,None,reported))
        flag_source = None
        for stamp,priority,code,next_flag in sorted(transitions,key=lambda row:(row[0],row[1])):
            if stamp < start or flag == "Finished" or code == -9992 and flag is not None:
                continue
            if code in LOWER_FLAGS and flag in CAUTIONS and flag != LOWER_FLAGS[code]:
                continue
            at = elapsed(stamp)
            if flag in CAUTIONS and flag != next_flag:
                neutralizations.append({"from":state_begin,"to":at,"label":flag})
            if flag != next_flag:
                state_begin = at
            flag = next_flag
            flag_source = "TeamStream flag" if priority else "Race Control message"
        if flag in CAUTIONS:
            neutralizations.append({"from":state_begin,"to":max(state_begin,last_seen),"label":flag})
        result.update(flag=flag,flagSource=flag_source,neutralizations=neutralizations)
        by_car = {}
        for passing in ordered:
            if passing["no"] >= 0 and passing["stamp"] >= start:
                by_car.setdefault(passing["no"],[]).append(passing)
        cars = []
        for no, history in by_car.items():
            meta = self.enrolled.get(no, {})
            car = {"no":no,"team":meta.get("team") or f"Car #{no}", "category":meta.get("category"),"pits":[],
                   "lapTimes":[],"stints":[],"laps":0,"pos":None,"classPos":None,"startPos":None,
                   "startClassPos":None,"line":None}
            driver = meta.get("solo")
            stint = {"start":0,"driver":driver}
            laps = {}
            pit = None
            for passing in history:
                func, position, in_pit = self.loops.get(passing["loop"], ("",None,False))
                now = elapsed(passing["stamp"])
                name_for_driver = meta.get("drivers",{}).get(passing["driver"])
                if "O" in func and pit is not None:
                    pit["exit"] = stint["exit"] = now
                    car["stints"].append(stint)
                    stint = {"start":now,"driver":None}
                    driver = None
                    pit = None
                if name_for_driver:
                    driver = name_for_driver
                    stint["driver"] = driver
                if "I" in func and pit is None:
                    pit = {"entry":now}
                    car["pits"].append(pit)
                    stint["entry"] = now
                if passing["lap"] is not None:
                    car["laps"] = max(car["laps"],passing["lap"])
                if passing["pos"] is not None and 0 <= passing["pos"] < 999:
                    if car["startPos"] is None:
                        car["startPos"] = passing["pos"]
                    car["pos"] = passing["pos"]
                if passing["classPos"] is not None and 0 <= passing["classPos"] < 999:
                    if car["startClassPos"] is None:
                        car["startClassPos"] = passing["classPos"]
                    car["classPos"] = passing["classPos"]
                if stint.get("pos") is None and car["pos"] is not None:
                    stint["pos"] = car["pos"]
                    stint["classPos"] = car["classPos"]
                if passing["seconds"] and passing["lap"] is not None and passing["lap"] > 0:
                    lap_flag = next((term["label"] for term in reversed(neutralizations) if term["from"] <= now < term["to"]),None)
                    laps[passing["lap"]] = {"no":passing["lap"],"time":now,"seconds":passing["seconds"],"driver":driver,
                                             "condition":"Pit lap" if in_pit or pit else lap_flag or ("Green" if green is not None else "—")}
                    car["line"] = (passing["stamp"],passing["loop"])
                car["last"] = (position,passing["stamp"],passing["loop"])
            car["lapTimes"] = sorted(laps.values(),key=lambda lap:lap["time"])
            car["driver"] = driver
            car["stintPos"] = stint.get("pos")
            car["stintClassPos"] = stint.get("classPos")
            car["stints"].append(stint)
            cars.append(car)
        cars.sort(key=lambda c:(c["pos"] is None, c["pos"] if c["pos"] is not None else 0,-c["laps"],c["no"]))
        track_order = sorted((car for car in cars if car["last"][0] is not None and not
                              (car["pits"] and "exit" not in car["pits"][-1])),key=lambda c:(-c["last"][0],c["last"][1]))
        for index,car in enumerate(track_order):
            car["track"] = index+1
            prev = track_order[index-1] if index else None
            car["interval"] = (car["last"][1]-prev["last"][1])/1000 if prev and car["last"][2]==prev["last"][2] else None
        for index,car in enumerate(cars):
            car["leader"] = 0 if index == 0 else gap_between(car,cars[0])
            car["ahead"] = gap_between(car,cars[index-1] if index else None)
        result["messages"] = self._messages(elapsed)
        result["cars"] = cars
        result["pitSupported"] = all(any(kind in loop[0] for loop in self.loops.values()) for kind in ("I","O"))
        result["running"] = flag not in ("Red","Finished") and self.status == "TeamStream connected"
        if result["running"] and self.received is not None:
            result["clockAge"] = min(45,max(0,time.monotonic()-self.received))
        return result

def timing_commands(key):
    auth = ET.Element("key")
    auth.text = key
    return ET.tostring(auth, encoding="utf-8") + b"\r\n<all/>\r\n"

def receive_timing(map_data, stream, read_message, key):
    last_refresh = 0.0
    announced_session = None
    announced_passages = False
    stream.sendall(timing_commands(key))
    with stream.makefile("rb") as reader:
        while True:
            frame = read_message(reader)
            try:
                refresh = map_data.ingest(frame)
            except (ValueError, ET.ParseError) as error:
                print(f"Ignored malformed timing message: {type(error).__name__}: {error}", flush=True)
                continue
            if map_data.session is not None and map_data.session[:4] != announced_session:
                announced_session = map_data.session[:4]
                announced_passages = False
                print("TeamStream session received:", " · ".join(filter(None,announced_session[:3])), flush=True)
            if not announced_passages and any(item["no"]>=0 for item in map_data.events.values()):
                print("Vehicle timing passages received", flush=True)
                announced_passages = True
            if refresh and time.monotonic()-last_refresh >= 2:
                stream.sendall(b"<all/>\r\n")
                last_refresh = time.monotonic()

def connect(map_data, host, port, key, public_replay=False):
    context = None if public_replay else ssl.create_default_context()
    read_message = read_replay_line if public_replay else read_frame
    mode = "public replay" if public_replay else "verified TLS"
    print(f"Connecting to {host}:{port} ({mode})", flush=True)
    last_error = None
    while True:
        stage = "TCP connection"
        try:
            with socket.create_connection((host, port), timeout=12) as tcp:
                stage = "TLS handshake" if not public_replay else stage
                transport = nullcontext(tcp) if public_replay else context.wrap_socket(tcp, server_hostname=host)
                with transport as stream:
                    stage = "Timing stream"
                    stream.settimeout(45)
                    receive_timing(map_data,stream,read_message,key)
        except PermissionError as error:
            print(f"TeamStream authorization failed: {error}", flush=True)
            with map_data.lock:
                map_data.status = "TeamStream access key rejected"
            return
        except (OSError, EOFError, ValueError, ET.ParseError) as error:
            detail = f"{stage}: {type(error).__name__}: {error}"
            if detail != last_error:
                print(f"TeamStream reconnecting. {detail}", flush=True)
                last_error = detail
            with map_data.lock:
                map_data.status = f"TeamStream reconnecting · {detail}"
            time.sleep(5)
