import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Membership, Profile, Section, TimingPlayback, TimingRecording, Workspace
from .recordings import capture, capture_active_recordings, cover_for_worker, create_playback, recording_name, recording_status, stop_recording


class RecordingTests(TestCase):
    """Recordings, their playback and the status shown on the desk."""

    def setUp(self):
        self.engineer = get_user_model().objects.create_user("recording-engineer")
        Profile.ensure(self.engineer, Profile.Role.ENGINEER)
        self.space = Workspace.objects.create(name="Portimão Race", source=Workspace.Source.SHANGHAI)
        Membership.join(workspace=self.space, user=self.engineer)
        self.client.force_login(self.engineer)
        self.route = reverse("recordings", args=[self.space.pk])

    def snapshot(self, elapsed, laps, session="Portimão | Algarve | Race | 16:00 | 16:00"):
        return {
            "status": "TeamStream connected", "session": session, "elapsed": elapsed,
            "running": True, "clockAge": 1, "cars": [{"no": 248, "lapTimes": laps}],
            "messages": [], "neutralizations": [],
        }

    def start(self):
        response = self.client.post(self.route, {"action": "start", "name": "Race archive"})
        self.assertRedirects(response, self.route)
        return TimingRecording.objects.get(workspace=self.space)

    def test_official_viewer_and_timing(self):
        Workspace.objects.update(source=Workspace.Source.PORTIMAO)
        self.assertContains(self.client.get(reverse("dashboard", args=[self.space.pk])),
                            "https://livetiming.getraceresults.com/autodromodoalgarve")
        route = reverse("timing", args=[self.space.pk])
        snapshot = self.snapshot(300, [])
        with patch("race.views.portimao_snapshot", return_value=snapshot):
            answer = self.client.get(route).json()
            self.assertEqual({key: answer[key] for key in snapshot}, snapshot)

    def test_capture_save_replay_and_seek(self):
        recording = self.start()
        self.start()
        laps = [{"time": 140, "seconds": 140.0}]
        with patch("race.recordings.workspace_snapshot", return_value=self.snapshot(150, laps)):
            capture_active_recordings(self.fail)
        recording.refresh_from_db()
        first = recording.first_frame_at
        extra_laps = laps + [{"time": 152, "seconds": 12}]
        capture(recording.pk, self.snapshot(153, extra_laps), first + timedelta(seconds=5))
        capture(recording.pk, self.snapshot(160, extra_laps), first + timedelta(seconds=10))
        self.assertEqual(list(recording.frames.values_list("keyframe", flat=True).order_by("offset")), [True, False])
        key = "portimao-24h-plan-v1"
        Section.objects.create(workspace=self.space, key=key, value='{"config":{"hours":"24"}}')
        self.client.post(self.route, {"action": "stop", "recording": recording.pk})
        self.assertIsNotNone(TimingRecording.objects.get(pk=recording.pk).stopped_at)
        original = Section.objects.get(workspace=self.space, key=key)
        original.value = "{}"
        original.save(update_fields=["value"])
        self.assertEqual(self.client.post(self.route, {"action": "replay", "recording": recording.pk}).status_code, 302)
        playback = TimingPlayback.objects.get(recording=recording)
        self.assertEqual(Section.objects.get(workspace=playback.workspace, key=key).value, '{"config":{"hours":"24"}}')
        replay_url = reverse("recordings", args=[playback.workspace_id])
        timing_url = reverse("timing", args=[playback.workspace_id])
        self.assertEqual(self.client.get(timing_url).json()["cars"][0]["lapTimes"], laps)
        self.client.post(replay_url, {"action": "seek", "offset": "10", "speed": "5"})
        replayed = self.client.get(timing_url).json()
        self.assertEqual(replayed["cars"][0]["lapTimes"], extra_laps)
        self.assertEqual(replayed["elapsed"], 161)
        self.assertFalse(replayed["running"])
        self.client.post(replay_url, {"action": "play", "speed": 5})
        playback.refresh_from_db()
        self.assertEqual(playback.offset, 0)
        self.assertEqual(playback.speed, 5)
        self.assertIsNotNone(playback.playing_since)
        self.client.post(replay_url, {"action": "pause"})
        playback.refresh_from_db()
        self.assertIsNone(playback.playing_since)
        visitor = get_user_model().objects.create_user("recording-outsider")
        self.client.force_login(visitor)
        self.assertEqual(self.client.get(timing_url).status_code, 404)
        self.assertEqual(self.client.post(replay_url, {"action": "play"}).status_code, 404)

    def test_replay_copies_everyone_with_their_roles(self):
        from .views import assign_driver, driver_membership, set_account_roles
        driver = get_user_model().objects.create_user("recording-driver")
        Profile.ensure(driver, Profile.Role.DRIVER)
        own = Membership.join(self.space, driver, driver_name="Driver 1")
        boss = get_user_model().objects.create_user("recording-boss")
        Profile.ensure(boss, Profile.Role.ADMIN, Profile.Role.DRIVER)
        recording = self.start()
        replay = create_playback(recording, boss)
        tasks = {member.user: member.role_values for member in Membership.objects.filter(workspace=replay)}
        self.assertEqual(tasks, {self.engineer: {"engineer"}, driver: {"driver"}, boss: {"admin"}})
        self.assertEqual(Membership.objects.get(workspace=replay, user=driver).driver_name, "Driver 1")
        self.assertEqual(self.client.get(reverse("recordings", args=[replay.pk])).status_code, 200)
        # The copy is not a second car: the driver can still be renamed, saved and sent home.
        self.assertEqual(assign_driver(self.space, driver, "Driver 2"), "")
        self.assertEqual(set_account_roles(driver, [Profile.Role.DRIVER]), "")
        self.assertEqual(driver_membership(driver), own)
        other = Workspace.objects.create(name="Other car", source="sample")
        self.assertIn("already belongs", assign_driver(other, driver, "Driver 2"))

    def test_session_change_saves_previous_session(self):
        recording = self.start()
        now = timezone.now()
        capture(recording.pk, self.snapshot(100, []), now)
        capture(recording.pk, self.snapshot(110, [], "Portimão | Algarve | Race | 16:00 | 17:00"),
                now + timedelta(seconds=10))
        capture(recording.pk, self.snapshot(10, [], "Portimão | Algarve | Qualifying | 17:00 | 18:00"),
                now + timedelta(seconds=20))
        recording.refresh_from_db()
        self.assertIsNotNone(recording.stopped_at)
        self.assertEqual(recording.frames.count(), 2)
        # The next session goes on in its own recording, from its first frame.
        following = TimingRecording.objects.get(workspace=self.space, stopped_at=None)
        self.assertEqual((following.name, following.frames.count()), ("%s_Qualifying" % f"{now:%d%m%y}", 1))
        self.assertEqual(recording_status(self.space, now + timedelta(seconds=21))["state"], "recording")
        capture(following.pk, self.snapshot(20, [], "Portimão | Algarve | Race | 19:00 | 19:00") | {"name": "Portimão · Race"},
                now + timedelta(seconds=30))
        self.assertEqual(TimingRecording.objects.get(stopped_at=None).name, f"{now:%d%m%y}_Race")
        self.assertEqual(TimingRecording.objects.count(), 3)

    def desk(self, body):
        return self.client.post(reverse("recording", args=[self.space.pk]), body, content_type="application/json")

    def test_desk_starts_records_without_worker_and_stops(self):
        with patch("race.views.shanghai_snapshot", return_value=self.snapshot(100, [])):
            status = self.desk({"action": "start"}).json()["recording"]
            # The first frame is saved by the request itself, so the status is true from the first second.
            self.assertEqual((status["state"], status["savedAgo"]), ("recording", 0))
            again = self.desk({"action": "start", "name": "Second click"}).json()["recording"]
            self.assertEqual(again["id"], status["id"])
            recording = TimingRecording.objects.get()
            TimingRecording.objects.update(checked_at=timezone.now() - timedelta(seconds=20),
                                           first_frame_at=timezone.now() - timedelta(seconds=20))
            self.assertEqual(self.client.get(reverse("timing", args=[self.space.pk])).json()["recording"]["savedAgo"], 0)
            self.assertEqual(recording.frames.count(), 2)
            self.assertEqual(self.desk({"action": "stop", "id": status["id"] + 1}).json()["recording"]["state"], "recording")
            ended = self.desk({"action": "stop", "id": status["id"]}).json()["recording"]
        self.assertEqual((ended["state"], ended["last"]["expected"], ended["last"]["captured"]), ("idle", True, True))
        self.assertEqual(self.desk({"action": "pause"}).status_code, 400)
        guest = get_user_model().objects.create_user("recording-guest")
        Profile.ensure(guest, Profile.Role.GUEST)
        Membership.join(self.space, guest)
        self.client.force_login(guest)
        self.assertEqual(self.desk({"action": "start"}).status_code, 404)

    def test_status_reports_what_is_saved(self):
        recording = self.start()
        now = recording.started_at
        status = lambda seconds: recording_status(self.space, now + timedelta(seconds=seconds))
        self.assertEqual(status(5)["state"], "starting")
        self.assertEqual((status(40)["state"], status(40)["problem"]), ("problem", "waiting"))
        capture(recording.pk, self.snapshot(100, []), now + timedelta(seconds=41))
        self.assertEqual((status(50)["state"], status(50)["worker"]), ("recording", False))
        self.assertEqual((status(80)["state"], status(80)["problem"]), ("problem", "stalled"))
        capture(recording.pk, self.snapshot(110, []) | {"status": "Public live timing reconnecting"},
                now + timedelta(seconds=81))
        self.assertEqual(status(82)["problem"], "feed")
        # A heat's start can be corrected by a moment. The practice replay ends with its loop, and the desk says so.
        Workspace.objects.filter(pk=self.space.pk).update(source=Workspace.Source.REPLAY)
        recording.refresh_from_db()
        TimingRecording.objects.update(session="Portimão | Race | 1000")
        capture(recording.pk, self.snapshot(120, [], "Portimão | Race | 1030"), now + timedelta(seconds=95))
        self.assertEqual(status(96)["state"], "recording")
        capture(recording.pk, self.snapshot(1, [], "Portimão | Race | 9000"), now + timedelta(seconds=106))
        self.assertEqual((status(107)["state"], status(107)["last"]["expected"]), ("idle", False))

    def test_one_failure_does_not_end_the_worker_pass(self):
        self.start()
        other = Workspace.objects.create(name="Other car", source=Workspace.Source.PORTIMAO)
        second = TimingRecording.objects.create(workspace=other, name="Other")
        problems = []
        with patch("race.recordings.workspace_snapshot", side_effect=[KeyError("cars"), self.snapshot(5, [])]):
            capture_active_recordings(problems.append)
        self.assertEqual((len(problems), second.frames.count()), (1, 1))
        self.assertIsNotNone(TimingRecording.objects.get(workspace=self.space).worker_at)
        with patch("race.recordings.capture", side_effect=KeyError("cars")), patch("builtins.print") as note:
            cover_for_worker(self.space, {})
        note.assert_called_once()


class AutomaticRecordingTests(TestCase):
    """Every session of the official live timing is recorded and saved without anyone asking."""

    def setUp(self):
        self.space = Workspace.objects.create(name="Car", source=Workspace.Source.PORTIMAO)
        self.now = datetime(2026, 12, 19, 12, tzinfo=UTC)
        self.q1, self.race = "191226_Q1", "191226_Race"

    def snapshot(self, elapsed, session="Portimão | Q1 | 1000", flag="Green", laps=()):
        return {"status": "Public live timing connected", "session": session, "name": session.split(" | ")[1],
                "elapsed": elapsed, "flag": flag, "running": flag not in ("Red", "Finished"), "messages": [],
                "cars": [{"no": 248, "pos": 1, "lapTimes": [{"time": lap} for lap in laps], "pits": []}]}

    def waiting(self):
        return {"status": "Public live timing connected · waiting for the start", "session": None, "elapsed": None,
                "running": False, "flag": None, "cars": [], "messages": []}

    def work(self, seconds, snapshot):
        with patch("race.recordings.workspace_snapshot", return_value=snapshot), \
                patch("race.recordings.timezone.now", return_value=self.now + timedelta(seconds=seconds)):
            capture_active_recordings(self.fail)

    def recorded(self):
        return [(entry.name, entry.frames.count(), entry.stopped_at is not None)
                for entry in TimingRecording.objects.order_by("pk")]

    def status(self, seconds):
        return recording_status(self.space, self.now + timedelta(seconds=seconds))["state"]

    def test_a_session_starts_finishes_and_is_saved_once(self):
        self.work(0, self.waiting())
        self.assertEqual(self.recorded(), [])
        self.work(10, self.snapshot(5))
        self.assertEqual(self.recorded(), [(self.q1, 1, False)])
        self.work(20, self.snapshot(15, flag="Finished"))
        self.work(40, self.snapshot(15, flag="Finished"))
        self.assertEqual((self.recorded(), self.status(100 - 40)), ([(self.q1, 2, False)], "finishing"))
        # The last car still completes its lap after the flag.
        self.work(200, self.snapshot(15, flag="Finished", laps=[14]))
        self.work(490, self.snapshot(15, flag="Finished", laps=[14]))
        self.assertEqual(self.recorded(), [(self.q1, 3, False)])
        self.work(501, self.snapshot(15, flag="Finished", laps=[14]))
        self.work(520, self.snapshot(15, flag="Finished", laps=[14]))
        self.work(530, self.waiting())
        self.assertEqual(self.recorded(), [(self.q1, 3, True)])
        status = recording_status(self.space, self.now + timedelta(seconds=530))
        self.assertTrue(status["automatic"] and status["last"]["expected"])
        self.work(600, self.snapshot(1, "Portimão | Race | 90000"))
        self.assertEqual(self.recorded(), [(self.q1, 3, True), (self.race, 1, False)])

    def test_the_next_session_saves_the_previous_one(self):
        self.work(0, self.snapshot(5))
        self.work(10, self.snapshot(1, "Portimão | Race | 90000"))
        self.assertEqual(self.recorded(), [(self.q1, 1, True), (self.race, 1, False)])

    def test_the_next_heat_on_the_page_saves_a_finished_one(self):
        self.work(0, self.snapshot(5))
        self.work(100, self.waiting())
        self.assertEqual(self.recorded(), [(self.q1, 1, False)])
        self.work(310, self.waiting())
        self.assertEqual(self.recorded(), [(self.q1, 1, True)])

    def test_a_stopped_or_disconnected_session_stays_open(self):
        for step in range(50):
            self.work(step * 10, self.snapshot(60, flag="Red"))
        self.assertEqual(self.recorded(), [(self.q1, 50, False)])
        self.work(5000, self.waiting() | {"status": "Connecting to live timing"})
        self.assertEqual(self.recorded(), [(self.q1, 50, False)])

    def test_a_session_found_after_its_finish_is_recorded(self):
        self.work(0, self.snapshot(60, flag="Finished", laps=[30, 60]))
        self.work(301, self.snapshot(60, flag="Finished", laps=[30, 60]))
        self.work(310, self.snapshot(60, flag="Finished", laps=[30, 60]))
        self.assertEqual(self.recorded(), [(self.q1, 1, True)])

    def test_a_session_goes_on_after_the_48_hour_limit(self):
        self.work(0, self.snapshot(5))
        self.work(48 * 3600, self.snapshot(48 * 3600))
        self.work(48 * 3600 + 5, self.snapshot(48 * 3600 + 5))
        self.assertEqual(self.recorded(), [(self.q1, 1, True), (self.q1, 1, False)])

    def test_a_recording_started_by_hand_before_the_update_goes_on(self):
        running = TimingRecording.objects.create(workspace=self.space, name="Q1 by hand", started_at=self.now)
        capture(running.pk, self.snapshot(5), self.now)
        # A deploy stops the worker for a while. The same recording then continues.
        self.work(90, self.snapshot(95))
        self.work(100, self.snapshot(105))
        self.assertEqual(self.recorded(), [("Q1 by hand", 3, False)])

    def test_an_open_page_starts_it_without_the_worker(self):
        for _request in range(2):
            cover_for_worker(self.space, self.snapshot(5), self.now)
        self.assertEqual(self.recorded(), [(self.q1, 1, False)])

    def test_one_workspace_that_fails_does_not_stop_the_others(self):
        Workspace.objects.create(name="Other car", source=Workspace.Source.PORTIMAO)
        problems = []
        with patch("race.recordings.workspace_snapshot",
                   side_effect=[KeyError("cars"), self.snapshot(5), self.snapshot(5)]):
            capture_active_recordings(problems.append)
        self.assertEqual((len(problems), TimingRecording.objects.count()), (1, 1))

    def test_names_use_the_day_the_session_started(self):
        name = lambda **snapshot: recording_name(snapshot, datetime(2026, 12, 20, 1, 30, tzinfo=UTC))
        self.assertEqual(name(name="Portimão · C1 24H Endurance - Race", elapsed=9 * 3600),
                         "191226_C1 24H Endurance - Race")
        self.assertEqual(name(session="C1 | Algarve | Qualifying | 01:00 | 02:00", elapsed=60), "201226_Qualifying")
        self.assertEqual(name(), "201226_Session")

    def test_nobody_starts_or_stops_it(self):
        engineer = get_user_model().objects.create_user("automatic-engineer")
        Profile.ensure(engineer, Profile.Role.ENGINEER)
        Membership.join(self.space, engineer)
        self.client.force_login(engineer)
        route = reverse("recordings", args=[self.space.pk])
        page = self.client.get(route)
        self.assertContains(page, "Waiting for the next session")
        self.assertNotContains(page, "Start recording")
        self.work(0, self.snapshot(5))
        active = TimingRecording.objects.get()
        self.assertNotContains(self.client.get(route), "Stop and save")
        self.assertEqual(self.client.post(route, {"action": "stop", "recording": active.pk}).status_code, 400)
        self.assertEqual(self.client.post(route, {"action": "start", "name": "Mine"}).status_code, 404)
        self.assertEqual(self.client.post(reverse("recording", args=[self.space.pk]),
                                          {"action": "stop", "id": active.pk},
                                          content_type="application/json").status_code, 404)
        # Another source ends the recording, but still saves it.
        answer = self.client.post(reverse("workspaces"), {
            "action": "update", "workspace": self.space.pk, "name": "Car", "source": "sample",
            "car_number": 248, "theme": "blue"})
        self.space.refresh_from_db()
        self.assertEqual((answer.status_code, self.space.source), (302, "sample"))
        self.assertEqual(self.recorded(), [(self.q1, 1, True)])


class SessionSummaryTests(TestCase):
    """The stints, drivers and best laps of one recorded session."""

    def setUp(self):
        self.space = Workspace.objects.create(name="Car", source=Workspace.Source.PORTIMAO, car_number=52)
        self.engineer = get_user_model().objects.create_user("summary-engineer")
        Profile.ensure(self.engineer, Profile.Role.ENGINEER)
        Membership.join(self.space, self.engineer)
        self.client.force_login(self.engineer)
        Section.objects.create(workspace=self.space, key="portimao-team-number-v1", value="52")
        laps = [(150, 150, "Green"), (300, 148.5, "Green"), (470, 120, "Pit lap"), (800, 149.25, "Green")]
        self.snapshot = {
            "status": "Public live timing connected", "session": "Portimão | Race | 1000", "name": "Portimão · Race",
            "elapsed": 900, "flag": "Green", "running": True, "messages": [], "cars": [
                {"no": 248, "lapTimes": [], "pits": [], "stints": [{"start": 0}]},
                {"no": 52, "pits": [{"entry": 460, "exit": 640}],
                 "stints": [{"start": 0, "entry": 460, "exit": 640}, {"start": 640}],
                 "lapTimes": [{"time": at, "seconds": seconds, "condition": kind} for at, seconds, kind in laps]}]}
        with patch("race.recordings.workspace_snapshot", return_value=self.snapshot):
            capture_active_recordings(self.fail)
        self.recording = TimingRecording.objects.get()
        self.route = reverse("recording_summary", args=[self.space.pk, self.recording.pk])

    def save(self, key, value):
        Section.objects.update_or_create(workspace=self.space, key=key, defaults={"value": json.dumps(value)})

    def summary(self):
        script = """
const {sessionSummary} = require("./race/assets/recordings.js");
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(sessionSummary(input, require("./race/assets/proposal.js"))));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                input=json.dumps(self.client.get(self.route).json()), capture_output=True,
                                encoding="utf-8", check=True)
        return json.loads(result.stdout)

    def test_stints_with_their_best_lap(self):
        summary = self.summary()
        self.assertEqual((summary["laps"], summary["best"]), (4, 148.5))
        # The pit lap is the quickest, but is never a best lap. Nothing names a driver yet.
        self.assertEqual([(s["number"], s["driver"], s["planned"], s["best"], s["laps"]) for s in summary["stints"]],
                         [(1, "", False, 148.5, 3), (2, "", False, 149.25, 1)])

    def test_drivers_from_the_desk_and_the_plan(self):
        self.save("portimao-24h-plan-v1", {"config": {"drivers": "Ana, Rui"}})
        self.save("portimao-248-actual-overrides-v1", {"Portimão | Race | 1000-52": {"2": {"driver": "Pedro"}}})
        drivers = [(s["driver"], s["planned"]) for s in self.summary()["stints"]]
        self.assertEqual(drivers, [("Ana", True), ("Pedro", False)])
        # A saved recording keeps the drivers it had.
        with transaction.atomic():
            stop_recording(self.recording, timezone.now(), "Recording saved.")
        Section.objects.filter(workspace=self.space).delete()
        self.assertEqual([(s["driver"], s["planned"]) for s in self.summary()["stints"]], drivers)

    def test_a_car_outside_the_session(self):
        self.save("portimao-team-number-v1", 7)
        self.assertEqual(self.summary(), {"stints": [], "laps": 0, "best": None})

    def test_page_and_access(self):
        self.assertContains(self.client.get(reverse("recordings", args=[self.space.pk])), self.route)
        other = Workspace.objects.create(name="Other", source=Workspace.Source.PORTIMAO)
        Membership.join(other, self.engineer)
        self.assertEqual(self.client.get(reverse("recording_summary", args=[other.pk, self.recording.pk])).status_code, 404)
        guest = get_user_model().objects.create_user("summary-guest")
        Profile.ensure(guest, Profile.Role.GUEST)
        Membership.join(self.space, guest)
        self.client.force_login(guest)
        self.assertEqual(self.client.get(self.route).status_code, 404)
