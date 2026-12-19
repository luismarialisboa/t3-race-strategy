import json
from unittest.mock import patch

from django.test import SimpleTestCase

from . import portimao
from .publictiming import CONNECTED, SECOND, UNKNOWN, PublicSession, ReloadRequested, gap_value, page_details, unpack
from .sanctions import read_penalties, sanction_in, with_sanctions
from .teamstream import TimingSession

START = 850_991_400 * SECOND
COLUMNS = ["position", "marker", "startnumber", "State", "name", "class", "position_in_class",
           "fastestRoundTime", "fastestRoundNumber", "hole", "diff", "lastRoundTime"]

COMPRESSED = (
    "\u1b78\u1120\u585e\u414d\u2054\u039a\u405b\u2825\u6520\u4a24"
    "\u1838\u6073\u0024\u1c2e\u17de\u5025\u782b\u56c8\u0020\u0020"
)

def at(seconds):
    return START + int(seconds * SECOND)


def cells(row, **values):
    names = [name.lower() for name in COLUMNS]
    return [[row, names.index(name.lower()), value] for name, value in values.items()]


def passing(number, seconds, distance=0, sector=0, lane=False):
    return [0, str(number), distance, 0, sector, 0, lane, at(seconds)]


class PublicTimingTests(SimpleTestCase):
    def setUp(self):
        self.time = 0
        self.session = PublicSession("Portimão", clock=lambda: self.time)

    def tell(self, handle, data, seconds=None):
        if seconds is not None:
            self.time = seconds
        self.session.heard()
        self.session.ingest(handle, data)

    def load(self, seconds=0, rows=(), passings=(), heat=None, statistics=None, messages=()):
        self.time = seconds
        self.session.heard()
        self.session.load([
            ["r_i", {"l": {"h": [{"n": name, "c": ""} for name in COLUMNS]}, "r": list(rows)}],
            ["t_i", {"d": list(passings)}], ["a_i", statistics or {}], ["e_l", list(messages)],
            ["h_i", {"n": "Race", "s": START, "e": at(86400), "f": 6, "q": at(seconds)} | (heat or {})],
        ], at(seconds))
        self.session.ingest("_", f"OK{at(seconds)}")

    def row(self, index=0, number=248, position=1):
        return cells(index, startnumber=str(number), name="T3", position=str(position), position_in_class="1",
                     **{"class": "PORTUGAL"})

    def lap(self, seconds, duration, index=0):
        self.tell("r_c", cells(index, lastRoundTime=str(int(duration * SECOND)),
                               State=f"E{at(seconds + duration)}"), seconds + 1)

    def car(self, number=248):
        return next(car for car in self.session.snapshot()["cars"] if car["no"] == number)

    def test_best_lap_comes_from_the_page(self):
        self.load(rows=self.row())
        self.assertIsNone(self.car()["bestLap"])
        # It was set before this connection, so it is not among the known laps.
        self.tell("r_c", cells(0, fastestRoundTime=str(int(139.25 * SECOND))), 2)
        self.assertEqual((self.car()["bestLap"], self.car()["lapTimes"]), (139.25, []))

    def test_laps_use_the_exact_crossing_and_count_once(self):
        self.load(rows=self.row())
        self.lap(150.5, 150.5)
        self.lap(300.25, 149.75)
        car = self.car()
        self.assertEqual([(lap["no"], lap["time"], lap["seconds"]) for lap in car["lapTimes"]],
                         [(1, 150.5, 150.5), (2, 300.25, 149.75)])
        self.assertEqual((car["laps"], car["team"], car["category"], car["pos"]), (2, "T3", "PORTUGAL", 1))
        self.lap(300.25, 149.5)
        self.assertEqual([lap["seconds"] for lap in self.car()["lapTimes"]], [150.5, 149.5])
        # A new connection repeats the last lap in its full state.
        self.load(310, self.row() + cells(0, lastRoundTime=str(149_500_000), State=f"E{at(449.75)}"))
        self.assertEqual(len(self.car()["lapTimes"]), 2)

    def test_a_slow_lap_is_timed_from_the_best_lap(self):
        self.load(rows=self.row())
        self.lap(150, 150)
        # The page expects the car after its best lap of 150 seconds, although the last one took 240.
        self.tell("r_c", cells(0, lastRoundTime=str(240 * SECOND), fastestRoundTime=str(150 * SECOND),
                               State=f"E{at(390 + 150)}"), 391)
        self.assertEqual([lap["time"] for lap in self.car()["lapTimes"]], [150, 390])

    def test_remaining_is_the_to_go_of_the_page(self):
        """As in Q1 at Portimão on 19 December 2026: 90 minutes, with 818 seconds held under two red flags."""
        def left():
            snapshot = self.session.snapshot()
            return snapshot["remaining"], snapshot["duration"]

        self.load(600, heat={"e": at(5400), "lt": 5400 * SECOND, "r": 600 * SECOND, "h": False})
        self.assertEqual(left(), (4800, 5400))
        self.time = 610
        self.assertEqual(left(), (4790, 5400))
        self.tell("h_h", {"r": 610 * SECOND, "q": at(610), "h": True})
        self.time = 640
        self.assertEqual(left(), (4790, 5430), "Race Control holds the clock")
        self.tell("h_h", {"r": 5069 * SECOND, "q": at(5887), "h": False}, 5887)
        self.assertEqual(left(), (331, 6218), "Past the scheduled end")
        self.time = 5897
        self.assertEqual(left()[0], 321)
        # Another heat does not continue on the old clock.
        self.tell("h_i", {"n": "Q2", "s": at(7200), "e": at(9000), "lt": 1800 * SECOND, "f": 6}, 7210)
        self.assertEqual(left(), (1790, 1800))

    def test_an_old_heat_time_does_not_hold_the_clock_back(self):
        self.load(100, self.row())
        self.tell("h_h", {"q": at(85)})
        self.assertEqual(self.session.snapshot()["elapsed"], 100)
        self.tell("h_h", {"q": at(103)})
        self.assertEqual(self.session.snapshot()["elapsed"], 103)

    def test_a_lap_without_an_arrival_time_takes_the_crossing_that_follows(self):
        self.load(rows=self.row())
        self.tell("r_c", cells(0, lastRoundTime=str(150 * SECOND), State="SPit"), 152)
        self.assertEqual(self.car()["lapTimes"][0]["time"], 152)
        self.tell("t_p", [passing(248, 150.4, 10, -1, True)])
        self.assertEqual(self.car()["lapTimes"][0]["time"], 150.4)

    def test_pit_stops_split_the_stints(self):
        self.load(rows=self.row(), passings=[passing(248, 60, 1616430, 1)])
        self.tell("t_p", [passing(248, 500, -68500, -1, True)], 501)
        self.tell("t_p", [passing(248, 505, 10, -1, True)], 506)
        car = self.car()
        self.assertTrue(car["inPits"])
        self.assertEqual(car["pits"], [{"entry": 500}])
        self.tell("r_c", cells(0, position="7", position_in_class="3"), 700)
        self.tell("t_p", [passing(248, 800, 404000, 0, True)], 801)
        car = self.car()
        self.assertFalse(car["inPits"])
        self.assertEqual(car["pits"], [{"entry": 500, "exit": 800}])
        self.assertEqual([(stint["start"], stint.get("entry")) for stint in car["stints"]], [(0, 500), (800, None)])
        self.assertEqual((car["startPos"], car["stintPos"], car["stintClassPos"]), (1, 7, 3))
        self.lap(850, 350)
        self.assertEqual(self.car()["lapTimes"][0]["condition"], "Pit lap")

    def test_waiting_in_the_garage_is_not_a_stop(self):
        self.load(rows=self.row(), passings=[passing(248, 5, 225500, -1, True)])
        self.assertTrue(self.car()["inPits"])
        self.tell("t_p", [passing(248, 90, 404000, 0, True)], 91)
        self.assertEqual(self.car()["pits"], [])

    def test_flags_and_official_caution_times(self):
        self.load(rows=self.row())
        self.tell("h_h", {"f": 3}, 100)
        snapshot = self.session.snapshot()
        self.assertEqual((snapshot["flag"], snapshot["running"]), ("SC", True))
        self.assertEqual(snapshot["neutralizations"], [{"from": 100, "to": 100, "label": "SC"}])
        self.tell("a_u", {"i": {"1": {"k": "YellowFlag", "f": str(at(98)), "t": str(UNKNOWN)}}}, 110)
        self.assertEqual(self.session.snapshot()["neutralizations"], [{"from": 98, "to": 110, "label": "SC"}])
        self.tell("h_h", {"f": 6}, 200)
        self.tell("a_u", {"i": {"1": {"t": str(at(199))}}})
        snapshot = self.session.snapshot()
        self.assertEqual(snapshot["flag"], "Green")
        self.assertEqual(snapshot["neutralizations"], [{"from": 98, "to": 199, "label": "SC"}])

    def test_a_stopped_session_stays_red_while_it_waits_to_restart(self):
        self.load(700, self.row(), heat={"f": 1, "e": START},
                  statistics={"i": {"2": {"k": "RedFlag", "f": str(at(594)), "t": str(UNKNOWN)}}})
        snapshot = self.session.snapshot()
        self.assertEqual((snapshot["flag"], snapshot["running"], snapshot["remaining"]), ("Red", False, None))
        self.tell("h_h", {"f": 6}, 1045)
        self.time = 1050
        snapshot = self.session.snapshot()
        self.assertEqual((snapshot["flag"], snapshot["running"]), ("Green", True))
        self.assertEqual(snapshot["neutralizations"], [{"from": 594, "to": 1045, "label": "Red"}])

    def test_the_clock_stops_at_the_finish(self):
        self.load(rows=self.row())
        self.tell("h_h", {"f": 5}, 300)
        self.time = 340
        snapshot = self.session.snapshot()
        self.assertEqual((snapshot["elapsed"], snapshot["flag"], snapshot["running"]), (300, "Finished", False))

    def test_messages_skip_marshal_yellows_and_earlier_sessions(self):
        listed = [
            {"Id": "old", "t": "Car #5 penalty", "ts": at(-900)},
            {"Id": "a", "t": "Yellow flag at T2, T3", "ts": at(5)},
            {"Id": "b", "t": "TEAM MANAGERS OF CARS #75 AND #175 PLEASE REPORT", "ts": at(20)},
        ]
        self.load(30, self.row(), messages=listed)
        self.tell("m_c", {"Id": "c", "t": "Car #248 drive-through penalty", "l": 1}, 40)
        self.tell("m_c", {"Id": "b", "t": listed[2]["t"], "l": 2}, 41)
        rows = self.session.snapshot()["messages"]
        self.assertEqual([(row["ref"], row["time"], row["cars"], row["type"]) for row in rows],
                         [("b", 20, [75, 175], "Race Control"), ("c", 40, [248], "Penalty notice")])

    def test_penalties_are_read_for_every_car_that_got_one(self):
        for text, kind, cars in (
            ("DRIVE THROUGH CARS #248 #69 #126 - OVERTAKING BEFORE THE LINE SC POCEDURE 7", ("drive-through", None), [248, 69, 126]),
            ("DRIVE THROUGH CARS #71#911 #24 #481 - OVERTAKING DURING SC PROCEDURE 3", ("drive-through", None), [71, 911, 24, 481]),
            ("DRIVE THROUGH CARS #38 #592 - OVERTAKING CAR #126 BEFORE THE LINE", ("drive-through", None), [38, 592]),
            ("STOP & GO 60 SEC CAR #284 - EXIT PIT LANE WITH RED LIGHT", ("stop-and-go", 60), [284]),
            ("Car #248: 5-second penalty for repeated track limits.", ("time", 5), [248]),
            ("CAR #248 - 10 SEC TIME PENALTY - CONTACT WITH CAR #33", ("time", 10), [248]),
            ("Cars 45 and 248, 10 second penalty", ("time", 10), [45, 248]),
            ("CAR #5 DRIVE THROUGH TO BE SERVED WITHIN THE NEXT 3 LAPS", ("drive-through", None), [5]),
            ("TIME PENALTY 30 SECONDS CAR #7 - PIT LANE SPEED", ("time", 30), [7]),
        ):
            found = sanction_in(text)
            self.assertIsNotNone(found, text)
            self.assertEqual(((found["type"], found.get("seconds")), found["cars"]), (kind, cars), text)
        for text in (
            "CARS #38 #592 UNDER INVESTIGATION- OVERTAKING CAR #126 BEFORE THE LINE IN SC3",
            "WARNING FLAG #33 - TRACK LIMITS", "DRIVE THROUGH CAR #18 CANCELLED", "DRIVE THROUGH SERVED CAR #18",
            "CAR #18 NO PENALTY", "TEAM MANAGER CAR #18 PLEASE REPORT TO RACE CONTROL IMMEDIATELY",
        ):
            self.assertIsNone(sanction_in(text), text)

    def test_later_messages_cancel_correct_and_repeat_penalties(self):
        def standing(*messages):
            rows = read_penalties([{"time": time, "text": text} for time, text in messages])
            return [row["sanction"] and row["sanction"]["cars"] for row in rows]
        given = (100, "DRIVE THROUGH CARS #248 #69 - OVERTAKING SC PROCEDURE 7")
        self.assertEqual(standing(given, (900, "DRIVE THROUGH CAR #248 CANCELLED")), [[69], None])
        self.assertEqual(standing(given, (900, "PENALTY CAR #69 RESCINDED")), [[248], None])
        for text in ("CAR #248 LAP TIME REMOVED", "STOP & GO CAR #248 CANCELLED", "CAR #248 NO FURTHER ACTION",
                     "DRIVE THROUGH CAR #248 SERVED"):
            self.assertEqual(standing(given, (900, text)), [[248, 69], None], text)
        # Sent again at once it is the same penalty, and much later it is another one.
        self.assertEqual(standing(given, (160, given[1])), [[], [248, 69]])
        self.assertEqual(standing(given, (5000, given[1])), [[248, 69], [248, 69]])
        self.assertEqual(standing(given, (160, "DRIVE THROUGH CAR #248 - OVERTAKING SC PROCEDURE 8")), [[248, 69], [248]])
        self.assertEqual(standing(given, (400, "CORRECTION: STOP & GO 60 SEC CAR #69 - OVERTAKING")), [[248], [69]])
        two = ((100, "DRIVE THROUGH CAR #5 - SC PROCEDURE 1"), (5000, "DRIVE THROUGH CAR #5 - PIT SPEED"))
        self.assertEqual(standing(*two, (6000, "DRIVE THROUGH CAR #5 CANCELLED - SC PROCEDURE 1")), [[], [5], None])

    def test_messages_follow_the_official_list(self):
        one = {"Id": "a", "t": "DRIVE THROUGH CAR #7 - SPEED", "ts": at(5)}
        two = {"Id": "b", "t": "DRIVE THROUGH CAR #8 - SPEED", "ts": at(20)}
        self.load(30, self.row(), messages=[one, two])
        def texts():
            return [row["text"] for row in self.session.snapshot()["messages"]]
        self.tell("m_c", {"Id": "c", "t": "CAR #432UNDER INVESTIGATION", "l": 1}, 400)
        self.assertEqual(self.session.snapshot()["messages"][-1]["cars"], [432])
        # A list from just before the newest message does not remove it. A withdrawn one goes.
        self.session.refresh_log([one | {"t": "DRIVE THROUGH CAR #9 - SPEED"}])
        self.assertEqual(texts(), ["DRIVE THROUGH CAR #9 - SPEED", "CAR #432UNDER INVESTIGATION"])
        self.session.refresh_log(None)
        self.assertEqual(len(texts()), 2)
        self.tell("e_d", "a", 401)
        self.assertEqual(texts(), ["CAR #432UNDER INVESTIGATION"])

    def test_live_penalties_reach_the_totals(self):
        self.load(30, self.row(), messages=[{"Id": "d", "t": "DRIVE THROUGH CARS #7 #248 - OVERTAKING", "ts": at(20)}])
        snapshot = self.session.snapshot()
        self.assertTrue(snapshot["penaltySupported"])
        self.assertEqual(snapshot["startedAt"], "2026-12-19T10:30:00+00:00")
        message, = snapshot["messages"]
        self.assertEqual((message["type"], message["sanction"]),
                         ("Penalty notice", {"type": "drive-through", "cars": [7, 248]}))
        stream = TimingSession()
        stream.messages["1"] = (None, "STOP & GO 60 SEC CAR #248 - RED LIGHT", 4)
        self.assertEqual(stream._messages(None)[0]["sanction"], {"type": "stop-and-go", "seconds": 60, "cars": [248]})
        old = {"messages": [{"text": "DRIVE THROUGH CAR #248 - OVERTAKING", "car": 248}]}
        self.assertEqual(with_sanctions(old)["messages"][0]["sanction"]["cars"], [248])

    def test_waits_for_the_start_then_begins_again_for_the_next_heat(self):
        self.load(rows=self.row(), heat={"n": "Q1", "s": 0, "e": 5400 * SECOND, "f": -1})
        snapshot = self.session.snapshot()
        self.assertIsNone(snapshot["session"])
        self.assertEqual(snapshot["status"], f"{CONNECTED} · waiting for the start")
        self.tell("h_h", {"s": START, "f": 6}, 1)
        self.lap(150, 149)
        first = self.session.snapshot()["session"]
        self.tell("h_h", {"s": START + SECOND})
        self.assertEqual(self.session.snapshot()["session"], first)
        self.assertEqual(len(self.car()["lapTimes"]), 1)
        self.tell("h_i", {"n": "Race", "s": at(7200), "f": 6}, 7201)
        self.assertNotEqual(self.session.snapshot()["session"], first)
        self.assertEqual(self.car()["lapTimes"], [])

    def test_a_silent_connection_is_marked_late(self):
        self.load(100, self.row())
        self.time = 130
        snapshot = self.session.snapshot()
        self.assertEqual((snapshot["elapsed"], snapshot["clockAge"]), (100, 30))
        self.time = 500
        snapshot = self.session.snapshot()
        self.assertEqual(snapshot["elapsed"] + snapshot["clockAge"], 145)

    def test_gaps_and_track_order(self):
        self.load(rows=self.row() + self.row(1, 45, 2) + cells(1, hole="1:02.500", diff="2 Laps"),
                  passings=[passing(248, 60, 1616430, 1), passing(45, 63.5, 1616430, 1)])
        leader, second = self.session.snapshot()["cars"]
        self.assertEqual((leader["leader"], leader["ahead"], leader["track"]), (0, None, 1))
        self.assertEqual((second["leader"], second["ahead"], second["track"], second["interval"]),
                         (62.5, "2 laps", 2, 3.5))
        self.assertEqual([gap_value(text) for text in ("", "1 lap", "+5.5")], [None, "1 lap", 5.5])

    def test_compressed_state(self):
        # Made with lz-string's compressToUTF16, the library the page uses.
        self.assertEqual(unpack(COMPRESSED), '[["h_i",{"n":"Race Race Race"}]]')
        with self.assertRaises(ValueError):
            unpack(COMPRESSED[:5])

    def test_page_state_and_reload_request(self):
        page = "\n".join([
            'a.h_h({"n":"Q1","s":0});', 'b.r_c([[0,0,"1"]], true);', 'c.setMessages([{"Id":"x","t":"(ok);"}]);',
            'ltapp = new liveTiming.LiveTimingApp({"tid":"abc","dm":"1290"});'])
        stream, build, state = page_details(page)
        self.assertEqual((stream, build), ("abc", "1290"))
        state = dict(state)
        self.assertEqual(state["h_i"], {"n": "Q1", "s": 0})
        self.assertEqual(state["r_i"]["r"], [[0, 0, "1"]])
        self.assertEqual(state["e_l"], [{"Id": "x", "t": "(ok);"}])
        with self.assertRaises(ValueError):
            page_details("<html></html>")
        with self.assertRaises(ReloadRequested):
            self.session.ingest("$_Reload", None)

    def test_a_key_selects_teamstream_and_no_key_the_public_page(self):
        key = {"PORTIMAO_TEAMSTREAM_HOST": "host.test", "PORTIMAO_TEAMSTREAM_PORT": "443",
               "PORTIMAO_TEAMSTREAM_KEY": "test-key"}
        for environment, kind in ((key, TimingSession), (dict.fromkeys(key, ""), PublicSession)):
            with patch.dict("os.environ", environment), patch.multiple(
                    portimao, _thread=None, _session=None, _snapshot=None, _snapshot_at=float("-inf")), \
                    patch.object(portimao, "Thread") as thread:
                snapshot = portimao.portimao_snapshot()
                self.assertIsInstance(portimao._session, kind)
                self.assertEqual(snapshot["cars"], [])
                json.dumps(snapshot, allow_nan=False)
                thread.return_value.start.assert_called_once()
