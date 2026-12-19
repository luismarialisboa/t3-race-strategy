import base64
import json
import re
import shutil
import subprocess
import tempfile
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .language import CATALOG, SCRIPT
from .models import Invitation, Membership, Profile, Section, Workspace

KEY = "portimao-24h-plan-v1"


class WorkspaceTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username="engineer-one")
        self.colleague = User.objects.create_user(username="engineer-two")
        Profile.ensure(self.owner, Profile.Role.ENGINEER)
        Profile.ensure(self.colleague, Profile.Role.ENGINEER)
        self.space = Workspace.objects.create(name="T3 Practice", source="simulation",
                                               started_at=timezone.now()-timedelta(seconds=30))
        self.private = Workspace.objects.create(name="Private Replay", source="simulation")
        Membership.join(workspace=self.space, user=self.owner)
        Membership.join(workspace=self.private, user=self.colleague)
        self.client.force_login(self.owner)

    def save(self, value, revision=0, client=None):
        return (client or self.client).post(reverse("state", args=[self.space.pk]),
            {"key": KEY, "value": json.dumps(value), "revision":revision},
            content_type="application/json")

    def test_isolation_for_dashboard_timing_and_state(self):
        for endpoint in ("dashboard", "timing", "state"):
            route = reverse(endpoint, args=[self.private.pk])
            self.assertEqual(self.client.get(route).status_code, 404)
            self.assertEqual(Client().get(route).status_code, 302)
        self.assertEqual(self.client.post(reverse("state", args=[self.private.pk]),
                                          {}, content_type="application/json").status_code, 404)

    def test_independent_replays_and_restart(self):
        other = Client()
        other.force_login(self.colleague)
        original = self.client.get(reverse("timing", args=[self.space.pk])).json()
        separate = other.get(reverse("timing", args=[self.private.pk])).json()
        self.assertGreater(original["elapsed"], separate["elapsed"]+800)
        self.assertNotEqual(original["session"], separate["session"])
        self.assertEqual(self.client.post(reverse("restart", args=[self.space.pk])).status_code, 302)
        restarted = self.client.get(reverse("timing", args=[self.space.pk])).json()
        self.assertLess(restarted["elapsed"], 10)
        self.assertNotEqual(restarted["session"], original["session"])

    def test_shared_edits_and_stale_revision(self):
        Membership.join(workspace=self.space,user=self.colleague)
        self.assertEqual(self.save({"config": {"fuel": 35}}).json(), {"revision":1})
        other = Client()
        other.force_login(self.colleague)
        state_url = reverse("state", args=[self.space.pk])
        record = other.get(state_url).json()["sections"][KEY]
        self.assertEqual(json.loads(record["value"]), {"config":{"fuel":35}})
        self.assertEqual(self.save({"config":{"fuel":37}},revision=1,client=other).status_code, 200)
        self.assertEqual(self.save({},revision=1).status_code, 409)
        self.assertEqual(self.client.get(state_url).json()["sections"][KEY]["editor"], self.colleague.username)

    def test_viewer_writes_and_csrf_are_rejected(self):
        Profile.ensure(self.colleague, Profile.Role.GUEST)
        Membership.join(workspace=self.space,user=self.colleague)
        other = Client()
        other.force_login(self.colleague)
        dashboard = other.get(reverse("dashboard", args=[self.space.pk]))
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, '"canEdit": false')
        self.assertEqual(self.save({},client=other).status_code, 403)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        self.assertEqual(self.save({},client=strict).status_code, 403)

    def test_invite_is_single_use_and_assigns_access(self):
        token = "A"*43
        with patch("race.views.secrets.token_urlsafe", return_value=token):
            self.assertEqual(self.client.post(reverse("invite", args=[self.space.pk]),{"roles":"engineer"}).status_code, 200)
        self.assertFalse(Invitation.objects.filter(digest=token).exists())
        other = Client()
        join_url = reverse("accept", args=[token])
        response = other.post(join_url, {
            "username":"new-engineer", "password1":"Practice-Only-462!", "password2":"Practice-Only-462!",
        })
        self.assertEqual(response.status_code, 302)
        joined = Membership.objects.get(workspace=self.space,user__username="new-engineer")
        self.assertEqual(joined.user.profile.role_values, {Profile.Role.ENGINEER})
        self.assertEqual(Client().get(join_url).status_code, 404)

    def test_workspace_name_is_escaped_in_dashboard_bootstrap(self):
        self.space.name = "</script><script>alert(1)</script>"
        self.space.save()
        response = self.client.get(reverse("dashboard",args=[self.space.pk]))
        self.assertNotContains(response,self.space.name)
        self.assertContains(response,"\\u003c/script\\u003e")

    def test_logo_is_on_the_sign_in_page_and_the_menu(self):
        sign_in = Client().get(reverse("login"))
        self.assertContains(sign_in, reverse("logo"))
        # The form carries the logo, so this page has no header.
        self.assertContains(sign_in, 'class="sign-in-logo"')
        self.assertNotContains(sign_in, 'class="app-header"')
        picture = Client().get(reverse("logo"))
        self.assertEqual(picture.status_code, 200)
        self.assertEqual(picture["Content-Type"], "image/png")
        self.assertTrue(b"".join(picture.streaming_content).startswith(b"\x89PNG"))
        home = self.client.get(reverse("workspaces"))
        self.assertContains(home, reverse("logo"))
        self.assertContains(home, "T3 Racing")

    def test_sign_in_with_password_and_sign_out(self):
        self.owner.set_password("Practice-Only-462!")
        self.owner.save()
        visitor = Client()
        route = reverse("login")
        invalid = visitor.post(route, {"username":self.owner.username,"password":"invalid"})
        self.assertContains(invalid,"Please enter a correct username and password")
        valid = visitor.post(route, {"username":self.owner.username,"password":"Practice-Only-462!"})
        self.assertRedirects(valid, reverse("workspaces"))
        self.assertEqual(visitor.get(reverse("dashboard", args=[self.space.pk])).status_code, 200)
        visitor.post(reverse("logout"))
        self.assertEqual(visitor.get(reverse("dashboard", args=[self.space.pk])).status_code, 302)

    def test_shanghai_workspace_uses_provider_snapshot(self):
        self.space.source = Workspace.Source.SHANGHAI
        self.space.save(update_fields=["source"])
        url = reverse("timing", args=[self.space.pk])
        dashboard = self.client.get(reverse("dashboard", args=[self.space.pk]))
        self.assertContains(dashboard, '"mode": "shanghai"')
        self.assertContains(dashboard, "https://livetiming.getraceresults.com/demo#screen-results")
        timing = {
            "status":"TeamStream connected", "name":"Shanghai fixture",
            "cars":[{"no":45,"laps":1}], "elapsed":100,
        }
        with patch("race.views.shanghai_snapshot", return_value=timing) as connector:
            answer = self.client.get(url).json()
            self.assertEqual({key: answer[key] for key in timing}, timing)
            self.assertEqual(answer["clock"], {"raceSeconds": None})
            self.client.force_login(self.colleague)
            self.assertEqual(self.client.get(url).status_code, 404)
        connector.assert_called_once()

    def test_each_workspace_keeps_its_own_car(self):
        created = self.client.post(reverse("workspaces"), {
            "name": "Car 19", "source": "simulation", "car_number": 19, "theme": "blue",
        })
        self.assertEqual(created.status_code, 302)
        space = Workspace.objects.get(name="Car 19")
        self.assertEqual(space.car_number, 19)
        self.assertEqual(Section.objects.get(workspace=space, key="portimao-team-number-v1").value, "19")
        self.assertContains(self.client.get(reverse("board", args=[space.pk])), '"car": 19')
        desk = self.client.get(reverse("dashboard", args=[space.pk]))
        self.assertContains(desk, '"portimao-team-number-v1"')
        self.assertContains(desk, '"value": "19"')
        self.space.car_number = 45
        self.space.save(update_fields=["car_number"])
        own = self.client.get(reverse("board", args=[self.space.pk]))
        self.assertContains(own, '"car": 45')
        self.assertNotContains(own, '"car": 19')

    def test_pit_tv_is_member_only(self):
        route = reverse("board", args=[self.space.pk])
        page = self.client.get(route)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, reverse("timing", args=[self.space.pk]))
        self.assertContains(page, "Pit TV")
        self.assertContains(page, "Next in the car")
        self.assertContains(page, "Workspaces")
        self.assertContains(page, "Sign out")
        self.assertNotContains(page, "Engineer desk")
        self.assertEqual(self.client.get(reverse("board", args=[self.private.pk])).status_code, 404)
        self.assertEqual(Client().get(route).status_code, 302)

    def test_replay_start_positions_keep_race_order(self):
        from race.replay import ROSTER, PortimaoReplay
        snap = PortimaoReplay().snapshot(0)
        by_no = {car["no"]: car for car in snap["cars"]}
        class_index = {}
        for index, (number, _name, category) in enumerate(ROSTER):
            class_index[category] = class_index.get(category, 0) + 1
            car = by_no[number]
            self.assertEqual(car["startPos"], index + 1)
            self.assertEqual(car["startClassPos"], class_index[category])
            self.assertIn("leader", car)
            self.assertIn("laps", car)
        self.assertEqual(by_no[248]["pos"], 8)
        self.assertEqual(by_no[248]["startPos"], 1)
        self.assertEqual(by_no[248]["stintPos"], by_no[248]["pos"])
        self.assertEqual(by_no[248]["stintClassPos"], by_no[248]["classPos"])
        later = PortimaoReplay().snapshot(400 / 30)
        moved = {car["no"]: car for car in later["cars"]}[248]
        self.assertEqual(moved["stintPos"], 8)
        self.assertLess(moved["pos"], moved["stintPos"])
        self.assertEqual(moved["stintClassPos"], by_no[248]["classPos"])
        self.assertLess(moved["classPos"], moved["stintClassPos"])

    def test_teamstream_records_first_position_and_keeps_latest(self):
        from race.teamstream import TimingSession
        session = TimingSession()
        session.session = ("Event", "Track", "Race", "", "")
        session.loops = {"L": ("", 1, False)}
        session.enrolled[7] = {"team": "Ace", "category": "C1", "drivers": {"1": "Ada"}, "solo": None}
        session.events["early"] = {"stamp": 5000, "no": 7, "loop": "L", "lap": 1, "pos": 5, "classPos": 3,
                                    "seconds": 100.0, "driver": "1"}
        session.events["late"] = {"stamp": 15000, "no": 7, "loop": "L", "lap": 2, "pos": 2, "classPos": 1,
                                   "seconds": 90.0, "driver": "1"}
        car = session.snapshot()["cars"][0]
        self.assertEqual(car["pos"], 2)
        self.assertEqual(car["classPos"], 1)
        self.assertEqual(car["startPos"], 5)
        self.assertEqual(car["startClassPos"], 3)
        self.assertEqual(car["stintPos"], 5)
        self.assertEqual(car["stintClassPos"], 3)

    def test_live_proposal_pit_call_moves_after_a_stop(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node is required to check the pit-call copy")
        script = r"""
const {nextPitCall, defaults, newStops} = require("./race/assets/proposal.js");
const stops = newStops(defaults);
const early = nextPitCall({settings:defaults, stops, alternate:null, edits:{}, inPits:false, timing:{
  session:"s-248", elapsed:600, stints:[{start:0, driver:"Driver 1"}], lapTimes:[]}});
const done = nextPitCall({settings:defaults, stops, alternate:null, edits:{}, inPits:false, timing:{
  session:"s-248", elapsed:5000, lapTimes:[],
  stints:[{start:0, entry:4000, exit:4200, driver:"Driver 1"}, {start:4200, driver:"Driver 2"}]}});
const finished = nextPitCall({settings:defaults, stops, alternate:null, edits:{}, inPits:false, timing:{
  session:"s-248", elapsed:24*3600, stints:[{start:0, driver:"Driver 1"}], lapTimes:[]}});
const pitted = nextPitCall({settings:defaults, stops, alternate:null, edits:{}, inPits:true, timing:{
  session:"s-248", elapsed:4300, lapTimes:[],
  stints:[{start:0, entry:4000, driver:"Driver 1"}]}});
const assigned = {...defaults, stintDrivers:{1:"Driver 5"}};
const open = {session:"s-248", elapsed:600, stints:[{start:0, driver:"Driver 1"}], lapTimes:[]};
const planned = nextPitCall({settings:assigned, stops:newStops(assigned), alternate:null, edits:{}, inPits:false, timing:open});
const alternative = nextPitCall({settings:defaults, stops, edits:{}, inPits:false, timing:open, alternate:{
  view:"alternate", stints:[
    {driver:"Driver 1", start:0, finish:4000, stop:{kind:"long", tyres:true, brakes:true, extra:30}},
    {driver:"Driver 4", start:4300, finish:8000, stop:{kind:"short", tyres:false, brakes:false, extra:0}}
  ]}});
const blocked = nextPitCall({settings:defaults, stops, alternate:null, edits:{}, inPits:false, timing:{
  session:"s-248", elapsed:1200, lapTimes:[],
  stints:[{start:0, entry:500, exit:700, driver:"Driver 1"}, {start:700, driver:"Driver 2"}]}});
process.stdout.write(JSON.stringify({early, done, finished, pitted, planned, alternative, blocked}));
"""
        result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["early"]["state"], "pit")
        self.assertGreater(payload["early"]["timeLeft"], 0)
        self.assertTrue(payload["early"]["driver"])
        self.assertGreater(payload["done"]["target"], payload["early"]["target"])
        self.assertEqual(payload["finished"]["state"], "none")
        self.assertIsNone(payload["finished"]["timeLeft"])
        self.assertIn("Race duration", payload["finished"]["message"])
        self.assertEqual(payload["pitted"]["state"], "exit")
        self.assertTrue(payload["pitted"]["driver"])
        self.assertEqual(payload["planned"]["driver"], "Driver 5")
        self.assertLessEqual(payload["early"]["window"]["earliest"], payload["early"]["window"]["latest"])
        self.assertFalse(payload["early"]["window"]["inPit"])
        self.assertTrue(payload["pitted"]["window"]["inPit"])
        self.assertEqual(payload["early"]["stint"], 1)
        self.assertEqual(payload["early"]["nextStint"], 2)
        self.assertEqual(payload["done"]["stint"], 2)
        self.assertEqual(payload["alternative"]["stint"], 1)
        self.assertEqual(payload["alternative"]["nextStint"], 2)
        self.assertEqual(payload["early"]["stopClass"], "short")
        self.assertIn(payload["early"]["nextClass"], ("short", "long", "finish"))
        self.assertEqual(payload["alternative"]["driver"], "Driver 4")
        self.assertEqual(payload["alternative"]["stopClass"], "long")
        self.assertEqual(payload["alternative"]["nextClass"], "short")
        self.assertEqual(payload["alternative"]["service"], ["Tyres", "Brake pads", "Extra"])
        self.assertEqual(payload["alternative"]["nextService"], [])
        self.assertEqual(payload["early"]["shortDone"], 0)
        self.assertEqual(payload["early"]["longDone"], 0)
        self.assertEqual(payload["early"]["shortPlanned"], 10)
        self.assertEqual(payload["early"]["longPlanned"], 5)
        self.assertGreater(payload["pitted"]["pitTarget"], 0)
        self.assertEqual(payload["early"]["pitTarget"], payload["pitted"]["pitTarget"])
        self.assertGreaterEqual(payload["alternative"]["pitTarget"], 360)
        self.assertEqual(payload["blocked"]["state"], "pit")
        self.assertGreater(payload["blocked"]["timeLeft"], 0)
        self.assertGreater(payload["blocked"]["target"], 700)

    def test_workspace_list_adds_and_deletes_with_confirmation(self):
        page = self.client.get(reverse("workspaces"))
        self.assertContains(page, "Add workspace")
        self.assertContains(page, "Delete workspace")
        self.assertContains(page, 'id="add-workspace"')
        self.assertContains(page, 'id="delete-workspace"')
        self.assertNotContains(page, "Create a workspace")
        invalid = self.client.post(reverse("workspaces"), {
            "action": "create", "name": "Car", "source": "simulation", "car_number": 0,
        })
        self.assertContains(invalid, "Enter a car number from 1 to 9999.")
        self.assertContains(invalid, "data-open-now")
        self.assertFalse(Workspace.objects.filter(name="Car").exists())
        self.assertEqual(self.client.post(reverse("workspaces"), {
            "action": "delete", "workspace": "not-a-workspace",
        }).status_code, 400)
        Section.objects.create(workspace=self.space, key="note", value="keep")
        removed = self.client.post(reverse("workspaces"), {
            "action": "delete", "workspace": self.space.pk,
        })
        self.assertRedirects(removed, reverse("workspaces"))
        self.assertFalse(Workspace.objects.filter(pk=self.space.pk).exists())
        self.assertFalse(Membership.objects.filter(workspace=self.space).exists())
        self.assertFalse(Section.objects.filter(workspace=self.space).exists())
        blocked = self.client.post(reverse("workspaces"), {
            "action": "delete", "workspace": self.private.pk,
        })
        self.assertEqual(blocked.status_code, 403)
        self.assertTrue(Workspace.objects.filter(pk=self.private.pk).exists())
        User = get_user_model()
        boss = User.objects.create_user("boss-delete")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        gone = admin.post(reverse("workspaces"), {"action": "delete", "workspace": self.private.pk})
        self.assertRedirects(gone, reverse("workspaces"))
        self.assertFalse(Workspace.objects.filter(pk=self.private.pk).exists())

    def test_engineer_can_edit_a_workspace_name_source_and_car(self):
        Section.objects.create(workspace=self.space, key="portimao-team-number-v1", value="248", revision=2)
        page = self.client.get(reverse("workspaces"))
        self.assertContains(page, ">Edit<")
        self.assertContains(page, 'id="edit-workspace"')
        invalid = self.client.post(reverse("workspaces"), {
            "action": "update", "workspace": self.space.pk,
            "name": "Renamed", "source": "sample", "car_number": 0,
        })
        self.assertContains(invalid, "Enter a car number from 1 to 9999.")
        self.assertContains(invalid, 'id="edit-workspace"')
        self.assertContains(invalid, "data-open-now")
        self.space.refresh_from_db()
        self.assertEqual(self.space.name, "T3 Practice")
        self.assertEqual(self.space.car_number, 248)
        saved = self.client.post(reverse("workspaces"), {
            "action": "update", "workspace": self.space.pk,
            "name": "Renamed", "source": "sample", "car_number": 19, "theme": "green",
        })
        self.assertRedirects(saved, reverse("workspaces"))
        self.space.refresh_from_db()
        self.assertEqual(self.space.name, "Renamed")
        self.assertEqual(self.space.source, "sample")
        self.assertEqual(self.space.car_number, 19)
        self.assertEqual(self.space.theme, "green")
        section = Section.objects.get(workspace=self.space, key="portimao-team-number-v1")
        self.assertEqual(section.value, "19")
        self.assertEqual(section.revision, 3)
        other = Client()
        other.force_login(self.colleague)
        blocked = other.post(reverse("workspaces"), {
            "action": "update", "workspace": self.space.pk,
            "name": "Taken", "source": "simulation", "car_number": 45,
        })
        self.assertEqual(blocked.status_code, 403)
        self.space.refresh_from_db()
        self.assertEqual(self.space.name, "Renamed")

    def test_workspace_theme_colors_its_pages(self):
        saved = self.client.post(reverse("workspaces"), {
            "action": "update", "workspace": self.space.pk,
            "name": "T3 Practice", "source": "simulation", "car_number": 248, "theme": "red",
        })
        self.assertRedirects(saved, reverse("workspaces"))
        self.space.refresh_from_db()
        self.assertEqual(self.space.theme, Workspace.Theme.RED)
        home = self.client.get(reverse("workspaces"))
        self.assertContains(home, '<section data-theme="red">')
        self.assertContains(home, "Theme color")
        desk = self.client.get(reverse("dashboard", args=[self.space.pk]))
        self.assertContains(desk, '<html lang="en" data-theme="red">')
        self.assertContains(desk, "--accent:#ff8b93")
        self.assertContains(self.client.get(reverse("board", args=[self.space.pk])), '<html lang="en" data-theme="red">')
        self.assertContains(self.client.get(reverse("invite", args=[self.space.pk])), '<html lang="en" data-theme="red">')
        User = get_user_model()
        ada = User.objects.create_user("ada-theme")
        Profile.ensure(ada, Profile.Role.DRIVER)
        Membership.join(workspace=self.space, user=ada, driver_name="Driver 1")
        driver = Client()
        driver.force_login(ada)
        self.assertContains(driver.get(reverse("driver", args=[self.space.pk])), '<html lang="en" data-theme="red">')
        self.assertEqual(self.client.get(reverse("driver", args=[self.space.pk])).status_code, 404)
        rejected = self.client.post(reverse("workspaces"), {
            "action": "update", "workspace": self.space.pk,
            "name": "T3 Practice", "source": "simulation", "car_number": 248, "theme": "purple",
        })
        self.assertContains(rejected, "Select a valid choice.")
        self.space.refresh_from_db()
        self.assertEqual(self.space.theme, "red")

    def test_read_only_accounts_cannot_create_a_workspace(self):
        User = get_user_model()
        for name, role in (("ada-driver", Profile.Role.DRIVER), ("ada-guest", Profile.Role.GUEST)):
            person = User.objects.create_user(name)
            Profile.ensure(person, role)
            Membership.join(workspace=self.space, user=person)
            client = Client()
            client.force_login(person)
            home = client.get(reverse("workspaces") + "?list=1")
            self.assertNotContains(home, "Add workspace")
            self.assertNotContains(home, "Delete workspace")
            self.assertNotContains(home, 'data-open="edit-workspace"')
            edited = client.post(reverse("workspaces"), {
                "action": "update", "workspace": self.space.pk,
                "name": "Nope", "source": "sample", "car_number": 7,
            })
            self.assertEqual(edited.status_code, 403)
            denied = client.post(reverse("workspaces"), {"name":"Nope", "source":"sample", "car_number":7})
            self.assertEqual(denied.status_code, 403)
            kept = client.post(reverse("workspaces"), {"action": "delete", "workspace": self.space.pk})
            self.assertEqual(kept.status_code, 403)
        self.assertFalse(Workspace.objects.filter(name="Nope").exists())
        self.space.refresh_from_db()
        self.assertEqual(self.space.name, "T3 Practice")

    def test_guest_cannot_open_the_driver_page(self):
        Profile.ensure(self.colleague, Profile.Role.GUEST)
        Membership.join(workspace=self.space, user=self.colleague)
        other = Client()
        other.force_login(self.colleague)
        self.assertEqual(other.get(reverse("driver", args=[self.space.pk])).status_code, 404)
        self.assertEqual(other.get(reverse("accounts")).status_code, 404)
        self.assertEqual(self.client.get(reverse("driver", args=[self.space.pk])).status_code, 404)
        User = get_user_model()
        boss = User.objects.create_user("boss-driver-gate")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        self.assertEqual(admin.get(reverse("driver", args=[self.space.pk])).status_code, 404)
        self.assertContains(admin.get(reverse("workspaces")), "Admin")
        self.assertNotContains(admin.get(reverse("workspaces")), "Driver area")
        self.assertNotContains(self.client.get(reverse("workspaces")), "Admin")
        self.assertNotContains(self.client.get(reverse("workspaces")), "Driver area")

    def test_driver_belongs_to_one_workspace_and_reads_that_car(self):
        from race.views import assign_driver
        User = get_user_model()
        ada = User.objects.create_user("ada")
        bea = User.objects.create_user("bea")
        Profile.ensure(ada, Profile.Role.DRIVER)
        Profile.ensure(bea, Profile.Role.DRIVER)
        self.assertEqual(assign_driver(self.space, ada, "Driver 1"), "")
        self.assertIn("already belongs", assign_driver(self.private, ada, "Driver 2"))
        self.assertEqual(Membership.objects.filter(user=ada).get().workspace, self.space)
        self.assertIn("already used", assign_driver(self.space, bea, "Driver 1"))
        self.assertFalse(Membership.objects.filter(user=bea).exists())
        attached = self.client.post(reverse("members", args=[self.space.pk]), {
            "action":"add-driver", "user":bea.pk, "driver_name":"Driver 2",
        })
        self.assertRedirects(attached, reverse("members", args=[self.space.pk]))
        self.assertEqual(Membership.objects.get(user=bea).driver_name, "Driver 2")
        driver = Client()
        driver.force_login(ada)
        page = driver.get(reverse("driver", args=[self.space.pk]))
        self.assertContains(page, "Driver 1")
        self.assertContains(page, reverse("timing", args=[self.space.pk]))
        self.assertContains(page, reverse("state", args=[self.space.pk]))
        self.assertNotContains(page, reverse("timing", args=[self.private.pk]))
        self.assertEqual(driver.get(reverse("driver", args=[self.private.pk])).status_code, 404)
        self.assertEqual(driver.get(reverse("driver", args=[self.space.pk])+"?driver=Driver%209").status_code, 200)
        self.assertContains(driver.get(reverse("driver", args=[self.space.pk])+"?driver=Driver%209"), "Driver 1")
        self.assertNotContains(driver.get(reverse("driver", args=[self.space.pk])+"?driver=Driver%209"), "Driver 9")

    def test_driver_area_shows_the_saved_weight(self):
        User = get_user_model()
        ada = User.objects.create_user("ada-weight")
        Profile.ensure(ada, Profile.Role.DRIVER)
        Membership.join(workspace=self.space, user=ada, driver_name="Driver 1")
        Section.objects.create(
            workspace=self.space, key="portimao-248-ballast-v1", updated_by=self.owner,
            value=json.dumps({"weights": {"Driver 1": 82.4}, "margin": 0, "step": "5"}),
        )
        driver = Client()
        driver.force_login(ada)
        page = driver.get(reverse("driver", args=[self.space.pk]))
        self.assertContains(page, "Weight")
        self.assertContains(page, "82.4 kg")
        Section.objects.filter(workspace=self.space, key="portimao-248-ballast-v1").update(
            value=json.dumps({"weights": {}})
        )
        self.assertContains(driver.get(reverse("driver", args=[self.space.pk])), "Not set")

    def test_driver_without_a_name_sees_a_waiting_page(self):
        User = get_user_model()
        ada = User.objects.create_user("ada")
        Profile.ensure(ada, Profile.Role.DRIVER)
        Membership.join(workspace=self.space, user=ada)
        driver = Client()
        driver.force_login(ada)
        page = driver.get(reverse("driver", args=[self.space.pk]))
        self.assertContains(page, "still has to set your name")
        home = driver.get(reverse("workspaces"))
        self.assertRedirects(home, reverse("driver", args=[self.space.pk]))

    def test_a_driver_opens_the_driver_area_first(self):
        User = get_user_model()
        ada = User.objects.create_user("ada-home", password="Practice-Only-462!")
        Profile.ensure(ada, Profile.Role.DRIVER, display_name="Ada Costa")
        Membership.join(workspace=self.space, user=ada, driver_name="Driver 1")
        visitor = Client()
        signed = visitor.post(reverse("login"), {
            "username": "ada-home", "password": "Practice-Only-462!",
        })
        self.assertRedirects(signed, reverse("driver", args=[self.space.pk]))
        home = visitor.get(reverse("workspaces"))
        self.assertRedirects(home, reverse("driver", args=[self.space.pk]))
        page = visitor.get(reverse("driver", args=[self.space.pk]))
        self.assertContains(page, "Welcome")
        self.assertContains(page, "Driver 1")
        self.assertContains(page, "T3 Practice")
        self.assertContains(page, ">D<")
        listed = visitor.get(reverse("workspaces") + "?list=1")
        self.assertContains(listed, "T3 Practice")
        self.assertContains(listed, "?list=1")
        self.assertContains(listed, "Driver area")
        # The header tab is the only way in: the workspace card has no link to it.
        self.assertNotIn(reverse("driver", args=[self.space.pk]), listed.content.decode().split("</header>")[1])
        self.assertContains(listed, "View desk")
        self.assertContains(listed, reverse("driver", args=[self.space.pk]))
        self.assertContains(listed, reverse("dashboard", args=[self.space.pk]))
        self.assertNotContains(listed, "Open desk")
        self.assertNotContains(listed, ">Pit TV</")
        desk = visitor.get(reverse("dashboard", args=[self.space.pk]))
        self.assertEqual(desk.status_code, 200)
        self.assertContains(desk, '"canEdit": false')
        self.assertContains(desk, '"roles": ["driver"]')

    def test_guest_sees_view_desk_not_driver_area_on_cards(self):
        User = get_user_model()
        guest = User.objects.create_user("viewer-cards")
        Profile.ensure(guest, Profile.Role.GUEST)
        Membership.join(workspace=self.space, user=guest)
        client = Client()
        client.force_login(guest)
        home = client.get(reverse("workspaces"))
        self.assertContains(home, "View desk")
        self.assertContains(home, "Pit TV")
        self.assertContains(home, reverse("dashboard", args=[self.space.pk]))
        self.assertNotContains(home, reverse("driver", args=[self.space.pk]))
        desk = client.get(reverse("dashboard", args=[self.space.pk]))
        self.assertEqual(desk.status_code, 200)
        self.assertContains(desk, '"canEdit": false')

    def test_driver_invite_creates_an_unattached_account(self):
        token = "B"*43
        with patch("race.views.secrets.token_urlsafe", return_value=token):
            self.client.post(reverse("invite", args=[self.space.pk]), {"roles":"driver"})
        held = self.client.post(reverse("accept", args=[token]))
        self.assertContains(held, "Sign out")
        self.assertIsNone(Invitation.objects.get(workspace=self.space, roles__role="driver").claimed_at)
        visitor = Client()
        created = visitor.post(reverse("accept", args=[token]), {
            "username":"new-driver", "password1":"Practice-Only-462!", "password2":"Practice-Only-462!",
        })
        self.assertRedirects(created, reverse("workspaces"))
        user = get_user_model().objects.get(username="new-driver")
        self.assertEqual(user.profile.role_values, {Profile.Role.DRIVER})
        self.assertFalse(Membership.objects.filter(user=user).exists())
        self.assertIsNotNone(Invitation.objects.get(workspace=self.space, roles__role="driver").claimed_at)

    def test_an_attached_driver_cannot_join_through_an_invite(self):
        User = get_user_model()
        ada = User.objects.create_user("ada")
        Profile.ensure(ada, Profile.Role.DRIVER)
        Membership.join(workspace=self.space, user=ada, driver_name="Driver 1")
        token = "C"*43
        with patch("race.views.secrets.token_urlsafe", return_value=token):
            self.client.post(reverse("invite", args=[self.private.pk]), {"roles":"guest"})
        # engineer-one is not a member of the private workspace, so invite from the owner client 404s.
        other = Client()
        other.force_login(self.colleague)
        with patch("race.views.secrets.token_urlsafe", return_value=token):
            self.assertEqual(other.post(reverse("invite", args=[self.private.pk]), {"roles":"guest"}).status_code, 200)
        driver = Client()
        driver.force_login(ada)
        denied = driver.post(reverse("accept", args=[token]))
        self.assertContains(denied, "will not change")
        self.assertEqual(Membership.objects.filter(user=ada).count(), 1)
        self.assertIsNone(Invitation.objects.get(digest__isnull=False, roles__role="guest", claimed_at=None).claimed_at)

    def test_admin_can_open_and_edit_without_a_membership(self):
        User = get_user_model()
        boss = User.objects.create_user("boss")
        bea = User.objects.create_user("bea")
        Profile.ensure(boss, Profile.Role.ADMIN)
        Profile.ensure(bea, Profile.Role.DRIVER)
        admin = Client()
        admin.force_login(boss)
        self.assertEqual(self.client.get(reverse("accounts")).status_code, 404)
        self.assertEqual(admin.get(reverse("dashboard", args=[self.private.pk])).status_code, 200)
        self.assertEqual(self.save({"config":{"fuel":11}}, client=admin).status_code, 200)
        attached = admin.post(reverse("members", args=[self.private.pk]), {
            "action":"add-driver", "user":bea.pk, "driver_name":"Driver 3",
        })
        self.assertRedirects(attached, reverse("members", args=[self.private.pk]))
        self.assertEqual(Membership.objects.get(user=bea).workspace, self.private)
        self.assertFalse(Membership.objects.filter(user=boss).exists())
        guest = User.objects.create_user("pit-guest-add")
        Profile.ensure(guest, Profile.Role.GUEST)
        added_guest = admin.post(reverse("members", args=[self.private.pk]), {
            "action":"add-guest", "user":guest.pk,
        })
        self.assertRedirects(added_guest, reverse("members", args=[self.private.pk]))
        self.assertTrue(Membership.objects.filter(workspace=self.private, user=guest).exists())
        engineer = User.objects.create_user("pit-engineer-add")
        Profile.ensure(engineer, Profile.Role.ENGINEER)
        added_engineer = admin.post(reverse("members", args=[self.private.pk]), {
            "action":"add-engineer", "user":engineer.pk,
        })
        self.assertRedirects(added_engineer, reverse("members", args=[self.private.pk]))
        self.assertTrue(Membership.objects.filter(workspace=self.private, user=engineer).exists())
        people = admin.get(reverse("members", args=[self.private.pk]))
        self.assertContains(people, "People")
        self.assertContains(people, "Add engineer")
        self.assertContains(people, 'id="drivers"')
        self.assertContains(people, 'id="guests"')
        self.assertContains(people, "Engineers")
        self.assertContains(people, "Drivers")
        self.assertContains(people, "Guests")
        self.assertNotContains(people, ">Other</")
        self.assertContains(people, "pit-guest-add")
        self.assertContains(people, "pit-engineer-add")
        self.assertContains(people, reverse("invite", args=[self.private.pk]))
        removed = admin.post(reverse("members", args=[self.private.pk]), {
            "action":"remove", "membership":Membership.objects.get(user=guest, workspace=self.private).pk,
        })
        self.assertRedirects(removed, reverse("members", args=[self.private.pk]))
        self.assertFalse(Membership.objects.filter(user=guest).exists())
        Membership.join(workspace=self.space, user=self.colleague)
        blocked = admin.post(reverse("accounts"), {"action":"details", "user":self.colleague.pk, "roles":"driver"})
        self.assertContains(blocked, "only one workspace")
        self.colleague.profile.refresh_from_db()
        self.assertEqual(self.colleague.profile.role_values, {Profile.Role.ENGINEER})
        Membership.objects.filter(user=self.colleague, workspace=self.space).delete()
        promoted = admin.post(reverse("accounts"), {"action":"details", "user":self.colleague.pk, "roles":"driver"})
        self.assertRedirects(promoted, reverse("accounts") + f"?goal=details&user={self.colleague.pk}")
        self.colleague.profile.refresh_from_db()
        self.assertEqual(self.colleague.profile.role_values, {Profile.Role.DRIVER})
        from race.models import RoleAccess
        driver_access = RoleAccess.for_role(Profile.Role.DRIVER)
        self.assertTrue(driver_access.can_driver_area)
        self.assertFalse(driver_access.can_edit)

    def test_admin_can_edit_role_permissions(self):
        User = get_user_model()
        boss = User.objects.create_user("boss-perms")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        from race.models import RoleAccess
        page = admin.get(reverse("accounts") + "?goal=access")
        self.assertContains(page, "Access")
        self.assertContains(page, "Edit strategy")
        self.assertContains(page, "Guest (viewer)")
        custom = admin.post(reverse("accounts"), {
            "action": "access", "role": "guest",
            "can_view_desk": "1", "can_view_pit": "1", "can_edit": "1",
        })
        self.assertRedirects(custom, reverse("accounts") + "?goal=access")
        guest_access = RoleAccess.for_role(Profile.Role.GUEST)
        self.assertTrue(guest_access.can_edit)
        self.assertTrue(guest_access.can_view_desk)
        self.assertFalse(guest_access.can_manage)
        Profile.ensure(self.colleague, Profile.Role.GUEST)
        other = Client()
        other.force_login(self.colleague)
        Membership.join(workspace=self.space, user=self.colleague)
        desk = other.get(reverse("dashboard", args=[self.space.pk]))
        self.assertContains(desk, '"canEdit": true')
        reset = admin.post(reverse("accounts"), {
            "action": "access", "role": "guest", "apply_defaults": "1",
        })
        self.assertRedirects(reset, reverse("accounts") + "?goal=access")
        guest_access.refresh_from_db()
        self.assertFalse(guest_access.can_edit)

    def test_admin_panel_creates_resets_and_deletes_accounts(self):
        User = get_user_model()
        boss = User.objects.create_user("boss", password="Practice-Only-462!")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        panel = admin.get(reverse("accounts"))
        self.assertContains(panel, "Add new user")
        self.assertNotContains(panel, "?goal=new")
        self.assertNotContains(panel, '?goal=details"')
        self.assertContains(panel, "engineer-one")
        self.assertContains(panel, "Engineer")
        self.assertContains(panel, 'aria-label="Admin"')
        self.assertContains(panel, f'?goal=details&amp;user={self.owner.pk}"')
        self.assertContains(admin.get(reverse("accounts") + "?add=1"), "Create account")
        self.assertNotContains(panel, "?goal=delete")
        for goal, heading in (("access", "Edit strategy"), ("passwords", "Set password"), ("memberships", "Remove</button>")):
            page = admin.get(reverse("accounts") + "?goal=" + goal)
            self.assertContains(page, heading)
        other = admin.get(reverse("accounts") + f"?goal=details&user={self.owner.pk}")
        self.assertContains(other, "Delete account")
        self.assertContains(other, 'id="delete-account"')
        own = admin.get(reverse("accounts") + f"?goal=details&user={boss.pk}")
        self.assertNotContains(own, 'id="delete-account"')
        self.assertNotContains(admin.get(reverse("accounts") + "?goal=delete"), "Delete account")
        created = admin.post(reverse("accounts"), {
            "action":"create", "username":"new-guest", "roles":"guest",
            "password1":"Practice-Only-462!", "password2":"Practice-Only-462!",
        })
        self.assertRedirects(created, reverse("accounts"))
        guest = User.objects.get(username="new-guest")
        self.assertEqual(guest.profile.role_values, {Profile.Role.GUEST})
        self.assertTrue(guest.check_password("Practice-Only-462!"))
        weak = admin.post(reverse("accounts"), {
            "action":"create", "username":"weak-guest", "roles":"guest",
            "password1":"short", "password2":"short",
        })
        self.assertContains(weak, "too short")
        self.assertFalse(User.objects.filter(username="weak-guest").exists())
        Membership.join(workspace=self.space, user=guest, driver_name="Driver 4")
        detached = admin.post(reverse("accounts"), {
            "action":"detach", "membership":Membership.objects.get(user=guest).pk,
        })
        self.assertRedirects(detached, reverse("accounts") + "?goal=memberships")
        self.assertFalse(Membership.objects.filter(user=guest).exists())
        reset = admin.post(reverse("accounts"), {
            "action":"password", "user":guest.pk,
            "password1":"Replacement-462!", "password2":"Replacement-462!",
        })
        self.assertRedirects(reset, reverse("accounts") + "?goal=passwords")
        guest.refresh_from_db()
        self.assertTrue(guest.check_password("Replacement-462!"))
        kept = admin.post(reverse("accounts"), {"action":"details", "user":boss.pk, "roles":"guest"})
        self.assertContains(kept, "your own account")
        self.assertEqual(boss.profile.role_values, {Profile.Role.ADMIN})
        denied = admin.post(reverse("accounts"), {"action":"delete", "user":boss.pk})
        self.assertContains(denied, "cannot delete")
        removed = admin.post(reverse("accounts"), {"action":"delete", "user":guest.pk})
        self.assertRedirects(removed, reverse("accounts"))
        self.assertFalse(User.objects.filter(username="new-guest").exists())

    def test_admin_can_set_name_email_and_avatar(self):
        User = get_user_model()
        boss = User.objects.create_user("boss")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        self._check_avatar_upload(admin, boss)

    def _check_avatar_upload(self, admin, boss):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with override_settings(MEDIA_ROOT=folder):
            self._save_and_clear_avatar(admin, boss)

    def _save_and_clear_avatar(self, admin, boss):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        saved = admin.post(reverse("accounts"), {
            "action": "details", "goal": "details", "user": boss.pk,
            "display_name": "Pit Lead", "roles": "admin", "email": "pit@example.com",
            "avatar": SimpleUploadedFile("face.png", png, content_type="image/png"),
        })
        self.assertRedirects(saved, reverse("accounts") + f"?goal=details&user={boss.pk}")
        boss.refresh_from_db()
        boss.profile.refresh_from_db()
        self.assertEqual(boss.profile.display_name, "Pit Lead")
        self.assertEqual(boss.email, "pit@example.com")
        self.assertTrue(boss.profile.avatar.name.endswith(".png"))
        page = admin.get(reverse("accounts"))
        self.assertContains(page, "Pit Lead")
        self.assertContains(page, reverse("account_avatar", args=[boss.pk]))
        picture = admin.get(reverse("account_avatar", args=[boss.pk]))
        self.assertEqual(picture.status_code, 200)
        self.assertTrue(b"".join(picture.streaming_content).startswith(b"\x89PNG"))
        self.assertEqual(Client().get(reverse("account_avatar", args=[boss.pk])).status_code, 302)
        rejected = admin.post(reverse("accounts"), {
            "action": "details", "goal": "details", "user": boss.pk,
            "display_name": "Pit Lead", "roles": "admin", "email": "pit@example.com",
            "avatar": SimpleUploadedFile("notes.txt", b"not an image", content_type="text/plain"),
        })
        self.assertContains(rejected, "Upload a PNG, JPEG, or WebP image.")
        huge = admin.post(reverse("accounts"), {
            "action": "details", "goal": "details", "user": boss.pk,
            "display_name": "Pit Lead", "roles": "admin", "email": "pit@example.com",
            "avatar": SimpleUploadedFile("big.png", b"x" * 1_500_001, content_type="image/png"),
        })
        self.assertContains(huge, "1.5 MB or smaller")
        cleared = admin.post(reverse("accounts"), {
            "action": "details", "goal": "details", "user": boss.pk,
            "display_name": "Pit Lead", "roles": "admin", "email": "pit@example.com", "clear_avatar": "on",
        })
        self.assertRedirects(cleared, reverse("accounts") + f"?goal=details&user={boss.pk}")
        boss.profile.refresh_from_db()
        self.assertFalse(boss.profile.avatar)
        self.assertEqual(admin.get(reverse("account_avatar", args=[boss.pk])).status_code, 404)

    def test_home_menu_follows_the_account(self):
        User = get_user_model()
        engineer = self.client.get(reverse("workspaces"))
        self.assertContains(engineer, 'aria-label="Home"')
        self.assertContains(engineer, 'class="menu-icon"')
        self.assertContains(engineer, "Workspaces")
        self.assertNotContains(engineer, "Driver area")
        self.assertNotContains(engineer, reverse("accounts"))
        guest = User.objects.create_user("ada-guest-menu")
        Profile.ensure(guest, Profile.Role.GUEST)
        Membership.join(workspace=self.space, user=guest)
        guest_client = Client()
        guest_client.force_login(guest)
        guest_home = guest_client.get(reverse("workspaces"))
        self.assertContains(guest_home, "Workspaces")
        self.assertNotContains(guest_home, "Driver area")
        self.assertNotContains(guest_home, reverse("accounts"))
        driver = User.objects.create_user("ada-menu")
        Profile.ensure(driver, Profile.Role.DRIVER)
        waiting = Client()
        waiting.force_login(driver)
        unattached = waiting.get(reverse("workspaces"))
        self.assertContains(unattached, 'aria-disabled="true"')
        self.assertContains(unattached, "Driver area")
        Membership.join(workspace=self.space, user=driver, driver_name="Driver 1")
        attached = waiting.get(reverse("workspaces"))
        self.assertRedirects(attached, reverse("driver", args=[self.space.pk]))
        listed = waiting.get(reverse("workspaces") + "?list=1")
        self.assertContains(listed, reverse("driver", args=[self.space.pk]))
        area = waiting.get(reverse("driver", args=[self.space.pk]))
        self.assertContains(area, 'aria-current="page"')
        boss = User.objects.create_user("boss-menu")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        home = admin.get(reverse("workspaces"))
        self.assertContains(home, reverse("accounts"))
        self.assertNotContains(home, "Driver area")
        self.assertContains(home, "Driver 1")
        desk = admin.get(reverse("dashboard", args=[self.space.pk]))
        self.assertContains(desk, 'class="app-header"')
        self.assertContains(desk, 'aria-label="Home"')
        # The menu comes right after the logo; Sign out closes the bar.
        bar = desk.content.decode().split('class="app-header"')[1].split("</header>")[0]
        self.assertLess(bar.index('aria-label="Home"'), bar.index('class="sign-out"'))
        self.assertContains(desk, reverse("accounts"))
        self.assertContains(desk, "Sign out")
        self.assertContains(desk, "TV Board")
        # Reload and draft stay hidden until needed, although the buttons set their own display.
        self.assertContains(desk, ".workspace-sync [hidden]{display:none}")
        self.assertContains(desk, reverse("board", args=[self.space.pk]))
        self.assertNotContains(desk, "Engineer desk")
        self.assertNotContains(desk, ">Pit TV</")
        self.assertNotContains(desk, 'aria-label="Race workspace"')
        self.assertNotContains(desk, reverse("driver", args=[self.space.pk]))
        board = admin.get(reverse("board", args=[self.space.pk]))
        self.assertContains(board, 'class="app-header"')
        self.assertContains(board, "Workspaces")
        self.assertContains(board, f'href="{reverse("dashboard", args=[self.space.pk])}" aria-label="Back to desk"')
        self.assertContains(board, "Sign out")
        self.assertNotContains(board, "Engineer desk")
        # The workspace card shows each driver with a photo, or the first letter of the name.
        self.assertContains(self.client.get(reverse("workspaces")), '<ul class="card-drivers"')
        # The Pit TV gets a photo only for drivers who uploaded one.
        self.assertContains(board, '"driverPhotos": {}')
        Profile.objects.filter(user=driver).update(avatar="avatars/face.png")
        self.assertContains(admin.get(reverse("board", args=[self.space.pk])),
                            f'"Driver 1": "{reverse("account_avatar", args=[driver.pk])}"')
        self.assertContains(self.client.get(reverse("workspaces")),
                            f'<img src="{reverse("account_avatar", args=[driver.pk])}" alt="">')
        area = waiting.get(reverse("driver", args=[self.space.pk]))
        self.assertContains(area, 'class="app-header"')
        self.assertContains(area, "Driver area")
        self.assertContains(area, "Sign out")
        self.assertNotContains(area, "Engineer desk")

    def test_every_page_has_an_icon_and_a_description(self):
        self.space.name = "Night <b>\\1"
        self.space.save()
        pages = [reverse("workspaces")] + [reverse(name, args=[self.space.pk]) for name in ("dashboard", "board")]
        for client, page in [(Client(), reverse("login")), *((self.client, page) for page in pages)]:
            response = client.get(page)
            self.assertContains(response, '<link rel="icon" href="/favicon.ico"', count=1)
            self.assertContains(response, '<meta name="description"', count=1)
            self.assertContains(response, 'content="http://testserver/icon-512.png"')
        self.assertContains(self.client.get(pages[1]), "<title>Night &lt;b&gt;\\1 · Race strategy · T3 Racing</title>")
        for name, kind in (("favicon.ico", "image/x-icon"), ("apple-touch-icon.png", "image/png"),
                           ("icon-192.png", "image/png"), ("icon-512.png", "image/png"),
                           ("site.webmanifest", "application/manifest+json")):
            public = Client().get("/" + name)
            self.assertEqual((public.status_code, public["Content-Type"]), (200, kind))
            public.close()

    def test_a_saved_change_is_confirmed_once(self):
        people = reverse("members", args=[self.space.pk])
        guest = get_user_model().objects.create_user("pit-guest")
        Profile.ensure(guest, Profile.Role.GUEST)
        member = Membership.join(workspace=self.space, user=guest)
        self.assertContains(self.client.get(people), 'data-confirm="Remove pit-guest?"')
        self.client.post(people, {"action": "remove", "membership": member.pk})
        self.client.get(reverse("state", args=[self.space.pk]))  # A background request leaves it for the page.
        self.assertContains(self.client.get(people), "pit-guest removed from")
        self.assertNotContains(self.client.get(people), "pit-guest removed from")

    def test_restart_asks_first_and_error_pages_are_readable(self):
        home = self.client.get(reverse("workspaces"))
        self.assertContains(home, 'data-confirm="Restart practice replay?"')
        missing = self.client.get("/nowhere/")
        self.assertContains(missing, "This page is not available", status_code=404)
        strict = Client(enforce_csrf_checks=True)
        self.assertContains(strict.post(reverse("login"), {}), "This form has expired", status_code=403)

    def test_live_stints_follow_timing_and_compare_with_the_plan(self):
        script = r"""
const {liveStints, drivenSeconds, expectedSeconds} = require("./race/assets/proposal.js");
const {raceStart} = require("./race/assets/driver.js");
const run = (elapsed, stints, edits) => liveStints({timing:{session:"s", elapsed, stints}, edits});
const planned = liveStints({});
const stints = [{start:0, entry:5400, exit:5530, driver:"Driver 1"}, {start:5530, driver:"Driver 2"}];
const live = run(7000, stints);
const pit = run(5450, [{start:0, entry:5400, driver:"Driver 1"}]);
// One stop above the allowed count leaves no proposal: the saved plan carries on from the current stint.
const many = Array.from({length:17}, (_, i) => ({start:i*4800, entry:i*4800+4600, exit:(i+1)*4800, driver:"Driver 1"}));
const late = run(17*4800+10, [...many, {start:17*4800, driver:"Driver 3"}]);
const over = run(86400, [{start:80000, driver:"Driver 1"}]);
const at = Date.parse("2026-12-19T16:00:00Z"), seen = {running:true, session:"a"};
const first = raceStart(seen, 100, "", at+100000, null);
process.stdout.write(JSON.stringify({planned, live, pit, late, over,
  hidden:run(7000, stints, {s:{1:{hiddenStint:true}}}).rows[0].number,
  driven:drivenSeconds(live.rows, "Driver 1", 7000), driving:drivenSeconds(live.rows, "Driver 2", 7000),
  expected:expectedSeconds(live.rows, "Driver 1", 3000),
  starts:[first.at-at, raceStart(seen, 100, "", at+105000, first).at-at, raceStart(seen, 100, "", at+160000, first).at-at,
    raceStart({running:false, session:"a"}, 100, "", at+900000, first).at-at,
    raceStart({startedAt:"2026-12-19T16:00:00Z"}, 5, "", 0, null).at-at],
  fallback:raceStart(null, null, "2026-12-19T16:00", 0, null).live, none:raceStart(null, null, "", 0, null)}));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertFalse(data["planned"]["live"])
        self.assertEqual(len(data["planned"]["rows"]), 16)
        live = data["live"]["rows"]
        self.assertTrue(data["live"]["proposed"])
        self.assertEqual([row["state"] for row in live[:3]], ["done", "now", "upcoming"])
        self.assertEqual([row["driver"] for row in live[:3]], ["Driver 1", "Driver 2", "Driver 3"])
        self.assertEqual((live[0]["finish"], live[0]["stop"]["kind"], live[0]["planned"]["start"]), (5400, "short", 0))
        self.assertEqual((data["driven"], data["driving"], data["expected"]), (5400, 1470, 3000))
        self.assertEqual(data["pit"]["rows"][0]["state"], "pit")
        self.assertEqual(data["pit"]["rows"][0]["finish"], 5400)
        self.assertFalse(data["late"]["proposed"])
        self.assertEqual(data["over"]["rows"][-1]["state"], "done")
        for name in ("planned", "live", "pit", "late", "over"):
            rows = data[name]["rows"]
            self.assertEqual((rows[-1]["finish"], rows[-1]["stop"]), (86400, None), name)
            for before, after in zip(rows, rows[1:]):
                self.assertLessEqual(before["finish"], after["start"], name)
        self.assertEqual(data["starts"], [0, 0, 60000, 0, 0])
        self.assertFalse(data["fallback"])
        self.assertIsNone(data["none"])

    def test_track_limits_count_per_driver_stint(self):
        script = r"""
const {liveStints, trackLimitStatus, trackLimitTimes} = require("./race/assets/proposal.js");
const stints = [{start:0, entry:4000, exit:4130, driver:"Ana"}, {start:4130, entry:5000, exit:5030, driver:"Rui"},
  {start:5030, driver:"Rui"}];
const edits = {s:{1:{trackLimits:4}, 2:{trackLimits:3, stopAndGo:true}, 3:{trackLimits:2}}};
const rows = liveStints({timing:{session:"s", elapsed:6000, stints}, edits}).rows;
const said = (time, text, ...cars) => ({time, text, cars, car:cars[0] ?? null});
// The one at 4100 comes while the car is in the pits, so it is still Ana's.
const times = trackLimitTimes([said(100, "WARNING FLAG #33 - TRACK LIMITS", 33), said(4100, "Warning flag #7, #33 - track limits", 7, 33),
  said(4500, "WARNING FLAG #33 - TRACK LIMITS", 33), said(5020, "WARNING FLAG #33 - TRACK LIMITS", 33),
  said(5500, "WARNING FLAG #33 - TRACK LIMITS", 33), said(5600, "WARNING FLAG #34 - TRACK LIMITS", 34),
  said(5700, "Car #33: 5-second penalty for repeated track limits.", 33), said(5800, "WARNING FLAG #33 - PIT LANE", 33),
  said(null, "WARNING FLAG #33 - TRACK LIMITS", 33)], 33);
process.stdout.write(JSON.stringify({counts:rows.slice(0, 4).map(row => row.trackLimits ?? null),
  other:liveStints({timing:{session:"next", elapsed:6000, stints}, edits}).rows[0].trackLimits,
  times, fed:liveStints({timing:{session:"s", elapsed:6000, stints, limits:times}, edits:{s:{2:{stopAndGo:true}, 3:{trackLimits:-1}}}})
    .rows.slice(0, 3).map(row => row.trackLimits),
  levels:[0, 4, 5, 6, 9, 10, 12].map(count => trackLimitStatus(count))}));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertEqual(data["counts"], [4, 5, 5, None])
        self.assertEqual(data["other"], 0)
        self.assertEqual(data["times"], [100, 4100, 4500, 5020, 5500])
        self.assertEqual(data["fed"], [2, 2, 2])
        self.assertEqual([item["level"] for item in data["levels"]],
                         ["clear", "clear", "warning", "penalty", "penalty", "penalty", "penalty"])
        self.assertTrue(all("Drive-through penalty" in item["text"] for item in data["levels"][3:5]))
        self.assertTrue(all(item["text"].startswith("60 s stop and go") for item in data["levels"][5:]))

    def test_pit_card_counts_down_to_the_latest_pit_entry(self):
        script = r"""
const {nextPitCall, latestPitCall, defaults, newStops} = require("./race/assets/proposal.js");
const at = (elapsed, inPits=false, entry) => {
  const call = nextPitCall({settings:defaults, stops:newStops(defaults), alternate:null, edits:{}, inPits,
    timing:{session:"s", elapsed, lapTimes:[], stints:[{start:0, entry, driver:"Driver 1"}]}});
  return {call, shown:latestPitCall(call, elapsed)};
};
process.stdout.write(JSON.stringify({early:at(600), late:at(5800), pitted:at(4300, true, 4000),
  none:latestPitCall({state:"pit", timeLeft:50, window:{latest:null}}, 10)}));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        # 95 minutes is the maximum stint, and the proposal runs up to it.
        self.assertEqual(data["early"]["shown"], {"state": "pit", "timeLeft": 5700 - 600, "latest": True})
        self.assertEqual(data["early"]["call"]["timeLeft"], data["early"]["shown"]["timeLeft"])
        self.assertEqual(data["late"]["shown"], {"state": "overdue", "timeLeft": -100, "latest": True})
        self.assertEqual(data["pitted"]["shown"]["state"], "exit")
        self.assertEqual(data["pitted"]["shown"]["timeLeft"], data["pitted"]["call"]["timeLeft"])
        self.assertEqual(data["none"], {"state": "pit", "timeLeft": 50, "latest": False})

    def test_dashboard_scripts_parse(self):
        script = r"""
const html = require("fs").readFileSync("race/assets/dashboard.html", "utf8");
const scripts = [...html.matchAll(/<script(?![^>]*(?:src|json))[^>]*>([\s\S]*?)<\/script>/g)];
for (const [, code] of scripts) new Function(code);
process.stdout.write(String(scripts.length));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreater(int(result.stdout), 0)

    def test_proposal_runs_stints_to_the_maximum_and_cuts_the_end(self):
        script = r"""
const {actualProjection, nextPitCall, simulate, defaults, newStops} = require("./race/assets/proposal.js");
const run = (extra, elapsed=600, stints=[{start:0, driver:"Driver 1"}]) => {
  const settings = {...defaults, ...extra}, stops = newStops(settings);
  const timing = {session:"s", elapsed, lapTimes:[], stints};
  return {...actualProjection(timing, {}, simulate(settings, stops).stints, settings),
    window:nextPitCall({settings, stops, alternate:null, edits:{}, inPits:false, timing}).window};
};
const few = {hours:"6", shortCount:"3", longCount:"0"};
const targets = {alternate:"95", "alternate-2":"90"};
const plans = Object.fromEntries(["original", "alternate", "alternate-2", "alternate-3"].map(view => [view, nextPitCall({
  settings:defaults, stops:newStops(defaults), alternate:{view, plans:{}, targets}, edits:{}, inPits:false,
  timing:{session:"s", elapsed:600, lapTimes:[], stints:[{start:0, driver:"Driver 1"}]}}).target]));
process.stdout.write(JSON.stringify({plans, full:run({}), few:run(few), thirsty:run({burnHour:"40"}),
  aimed:run({target:"90"}), low:run({target:"70"}), past:run({target:"90"}, 5500), unset:run({target:undefined}),
  later:run({}, 6000, [{start:0, entry:5400, exit:5530, driver:"Driver 1"}, {start:5530, driver:"Driver 2"}])}));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        for name, stints in (("full", 16), ("few", 4), ("thirsty", 16), ("later", 15)):
            rows = data[name]["rows"]
            drives = [row["seconds"] for row in rows]
            self.assertEqual(len(rows), stints, (name, data[name]["message"]))
            self.assertEqual(rows[-1]["finish"], 6 * 3600 if name == "few" else 86400, name)
            self.assertEqual(drives, sorted(drives, reverse=True), name)
            self.assertEqual(drives[0], 5700, name)
            self.assertGreaterEqual(min(drives[:-1]), 3600, name)
            self.assertLess(drives[-1], 3600 if name != "few" else 5700, name)
            # Only the stint where the cut begins may sit between the minimum and the maximum.
            self.assertLessEqual(sum(3600 < seconds < 5700 for seconds in drives[:-1]), 1, name)
            for row in rows[:-1]:
                self.assertLessEqual(row["stop"]["litres"], 35, name)
        self.assertEqual([row["seconds"] for row in data["few"]["rows"][:3]], [5700] * 3)
        # A target below the maximum sets the stint length, and the pit window still reaches the maximum.
        aimed = [row["seconds"] for row in data["aimed"]["rows"]]
        self.assertEqual(aimed[:14], [5400] * 14)
        self.assertLess(aimed[-1], 3600)
        self.assertEqual(data["aimed"]["window"]["latest"], 5700)
        self.assertNotIn("raised", data["aimed"]["message"])
        # Too short a target cannot fill the race, so it is raised evenly and the message says so.
        low = [row["seconds"] for row in data["low"]["rows"]]
        self.assertEqual(data["low"]["rows"][-1]["finish"], 86400)
        self.assertTrue(4200 < max(low) < 5400)
        self.assertLess(max(low) - min(low), 120)
        self.assertIn("target stint raised to", data["low"]["message"])
        # Already past the target: the proposal is to pit now.
        self.assertEqual(data["past"]["rows"][0]["seconds"], 5500)
        self.assertEqual(data["unset"]["rows"], data["full"]["rows"])
        # Each alternative keeps its own target, and the open plan decides which one is used.
        self.assertEqual([data["plans"][view] for view in ("original", "alternate", "alternate-2", "alternate-3")],
                         [5700, 5700, 5400, 5700])
        # A tank that cannot last the stint does not shorten it or its pit window.
        self.assertEqual(data["thirsty"]["window"]["latest"], 5700)

    def test_last_stint_may_be_short_and_stop_and_go_needs_green(self):
        script = r"""
const {simulate, nextPitCall, stopAndGoConflict, defaults, newStops} = require("./race/assets/proposal.js");
const drives = hours => simulate({...defaults, hours:String(hours)}, newStops(defaults)).stints.map(stint => stint.seconds);
// Fourteen stops done. The race ends soon after the last one can be made.
const stints = [];
let at = 0;
for (let i=0;i<14;i++) {
  const entry = at+4500, exit = entry+(i<10 ? 130 : 370);
  stints.push({start:at, entry, exit, driver:"Driver "+(i%2+1)});
  at = exit;
}
const late = left => nextPitCall({settings:{...defaults, hours:String((at+left)/3600)}, stops:newStops(defaults),
  alternate:null, edits:{}, inPits:false, timing:{session:"s", elapsed:at+60, lapTimes:[],
  stints:[...stints, {start:at, driver:"Driver 1"}]}});
const periods = [{from:100, to:200, label:"Safety Car"}, {from:300, to:400, label:"FCY"},
  {from:500, to:600, label:"SC"}, {from:700, to:800, label:"Code 60"}];
process.stdout.write(JSON.stringify({full:drives(24), short:drives(16.5), at, late:late(5400), tooLate:late(3700),
  conflicts:[110,99,100,199,200,310,510,710,undefined]
    .map(entry => stopAndGoConflict(periods, entry)), none:stopAndGoConflict(undefined, 1)}));
"""
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=root, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertTrue(all(5000 < seconds < 5700 for seconds in data["full"]))
        self.assertEqual(len(data["short"]), 16)
        self.assertGreaterEqual(min(data["short"][:-1]), 3600)
        self.assertTrue(0 < data["short"][-1] < 3600)
        late = data["late"]
        self.assertEqual((late["state"], late["message"]), ("pit", ""))
        self.assertGreaterEqual(late["target"], data["at"] + 3600)
        self.assertGreater(late["target"], data["at"] + 5400 - 3600 - 360)
        self.assertGreaterEqual(late["window"]["earliest"], data["at"] + 3600)
        self.assertGreater(late["window"]["latest"], late["window"]["earliest"])
        self.assertIsNone(data["tooLate"]["window"]["earliest"])
        self.assertEqual(data["conflicts"], ["Safety Car", "", "Safety Car", "Safety Car", "", "FCY", "SC", "", ""])
        self.assertEqual(data["none"], "")
        # The desk and the shared copy must keep the same rules.
        copies = [(root / "race/assets" / name).read_text(encoding="utf-8") for name in ("dashboard.html", "proposal.js")]
        for name in ("minimumStint", "lastStintMinimum", "stopAndGoConflict", "trackLimitStatus", "trackLimitTimes", "allocate", "pitInWindow", "proposeRemainingStrategy"):
            bodies = [re.search(r"^function " + name + r"\(.*?^}", text, re.S | re.M).group() for text in copies]
            self.assertEqual(bodies[0], bodies[1], name)

    def test_team_ranking_orders_drivers_by_best_lap(self):
        script = r"""
const {teamRanking} = require("./race/assets/driver.js");
const rows = [{number:1, driver:"Ana", start:0, state:"done"}, {number:2, driver:"Rui", start:500, state:"done"},
  {number:3, driver:"Ana", start:900, state:"now"}, {number:4, driver:"Eva", start:2000, state:"upcoming"}];
const lap = (time, seconds, condition, driver) => ({time, seconds, condition, driver});
process.stdout.write(JSON.stringify({ranking:teamRanking(rows, [
  lap(140, 140, "Green"), lap(450, 100, "Pit lap"), lap(640, 138, "Green", "Feed name"), lap(780, null, "Green"),
  lap(1040, 137, "Green")]), empty:teamRanking(rows, undefined), unknown:teamRanking([], [lap(140, 140, "Green", "Ana")])}));
"""
        result = subprocess.run([shutil.which("node"), "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertEqual([(item["place"], item["driver"], item["stint"], item["best"], item["gap"], item["laps"]) for item in data["ranking"]],
                         [(1, "Ana", 3, 137, None, 3), (2, "Rui", 2, 138, 1, 2), (None, "Eva", None, None, None, 0)])
        self.assertEqual([item["place"] for item in data["empty"]], [None, None, None])
        self.assertEqual((data["unknown"][0]["driver"], data["unknown"][0]["stint"]), ("Ana", None))

    def test_standings_window_keeps_the_car_between_its_neighbours(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node is required to check the standings window")
        script = r"""
const {standingsWindow} = require("./race/assets/driver.js");
const cars = Array.from({length:10}, (_, index) => ({
  no:index+1, team:"Car "+(index+1), category:index<3 ? "C1" : "C2", laps:20, leader:index*2, ahead:index ? 2 : null,
}));
const middle = standingsWindow(cars, 7);
const first = standingsWindow(cars, 1);
const last = standingsWindow(cars, 10);
const inClass = standingsWindow(cars, 1, "C1");
const pair = standingsWindow(cars.slice(0, 2), 1);
const missing = standingsWindow(cars, 99);
process.stdout.write(JSON.stringify({middle, first, last, inClass, pair, missing}));
"""
        result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        payload = json.loads(result.stdout)
        self.assertEqual([line["place"] for line in payload["middle"]["lines"]], [6, 7, 8])
        self.assertEqual([line["you"] for line in payload["middle"]["lines"]], [False, True, False])
        self.assertEqual(payload["middle"]["lines"][0]["gap"], 2)
        self.assertEqual([line["place"] for line in payload["first"]["lines"]], [1, 2, 3])
        self.assertTrue(payload["first"]["lines"][0]["you"])
        self.assertIsNone(payload["first"]["lines"][0]["gap"])
        self.assertEqual([line["place"] for line in payload["last"]["lines"]], [8, 9, 10])
        self.assertTrue(payload["last"]["lines"][-1]["you"])
        self.assertEqual(payload["inClass"]["total"], 3)
        self.assertEqual([line["place"] for line in payload["inClass"]["lines"]], [1, 2, 3])
        self.assertEqual(len(payload["pair"]["lines"]), 2)
        self.assertIsNone(payload["missing"]["place"])
        self.assertEqual(payload["missing"]["lines"], [])


class LanguageTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username="engineer-one")
        Profile.ensure(user, Profile.Role.ENGINEER)
        self.space = Workspace.objects.create(name="T3 Practice", source="simulation", started_at=timezone.now())
        Membership.join(workspace=self.space, user=user)
        self.client.force_login(user)

    def choose(self, language, target="/"):
        return self.client.post(reverse("set_language"), {"language": language, "next": target})

    def test_english_is_the_default_whatever_the_browser_prefers(self):
        page = self.client.get("/", HTTP_ACCEPT_LANGUAGE="pt-PT,pt;q=0.9")
        self.assertContains(page, '<html lang="en"')
        self.assertNotContains(page, reverse("language_script"))
        self.assertContains(page, '<option value="en" lang="en" selected>English</option>')
        self.assertContains(page, '<option value="pt" lang="pt">Português</option>')

    def test_portuguese_applies_to_every_page_until_changed_back(self):
        target = reverse("board", args=[self.space.pk])
        self.assertRedirects(self.choose("pt", target), target)
        for name in ("dashboard", "board", "members", "telegram"):
            page = self.client.get(reverse(name, args=[self.space.pk]))
            self.assertContains(page, '<html lang="pt"', msg_prefix=name)
            self.assertContains(page, '<option value="pt" lang="pt" selected>Português</option>', msg_prefix=name)
            text = page.content.decode()
            self.assertLess(text.index(reverse("language_script")), text.index("<title"), name)
        self.choose("en")
        self.assertContains(self.client.get("/"), '<html lang="en"')

    def test_switch_works_before_signing_in(self):
        client = Client()
        self.assertContains(client.get("/login/"), reverse("set_language"))
        client.post(reverse("set_language"), {"language": "pt", "next": "/login/"})
        self.assertContains(client.get("/login/"), '<html lang="pt"')
        self.assertContains(client.post("/login/", {"username": "", "password": ""}), "obrigatório")

    def test_only_known_languages_and_own_addresses_are_accepted(self):
        response = self.choose("xx", "https://example.com/")
        self.assertEqual(response["Location"], "/")
        self.assertNotIn("t3_language", response.cookies)
        self.assertEqual(self.client.get(reverse("set_language")).status_code, 405)

    def test_translations_keep_every_value(self):
        for english, portuguese in CATALOG.items():
            values = len(re.findall(r"\{n?\}", english))
            used = re.findall(r"\{(\d?)\}", portuguese)
            self.assertEqual(len(used), values, english)
            self.assertTrue(portuguese.strip(), english)

    def test_translator_and_desk_text(self):
        """Runs translate.js itself, on samples and on every fixed text of the desk."""
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not installed")

        class Texts(HTMLParser):
            found, inside = set(), None

            def handle_starttag(self, tag, attrs):
                self.inside = tag

            def handle_endtag(self, tag):
                self.inside = None

            def handle_data(self, data):
                text = " ".join(data.split())
                if self.inside not in ("script", "style") and re.search("[A-Za-z]{3}", text):
                    self.found.add(text)

        assets = Path(__file__).resolve().parent / "assets"
        parser = Texts()
        parser.feed((assets / "dashboard.html").read_text(encoding="utf-8"))
        samples = {"Stint 3 · In the car": "Stint 3 · No carro", "Closes 19:22:25": "Fecha às 19:22:25",
                   "Overall pos. ↑": "Pos. geral ↑", "2 laps": "2 voltas", "Fri 10:34": "sex. 10:34",
                   "Remove Ana from T3 Practice": "Remover Ana de T3 Practice", "Algarve Motorsport": "Algarve Motorsport"}
        texts = list(samples) + sorted(parser.found)
        program = """
const shown = [];
globalThis.window = {alert: text => shown.push(text), confirm() {}};
globalThis.document = {};
globalThis.MutationObserver = class { observe() {} };
class Control { setCustomValidity() {} }
globalThis.HTMLInputElement = class extends Control {};
globalThis.HTMLSelectElement = class extends Control {};
globalThis.HTMLTextAreaElement = class extends Control {};
globalThis.CanvasRenderingContext2D = class { fillText() {} strokeText() {} measureText() {} };
const [script, texts] = JSON.parse(require("fs").readFileSync(0, "utf8"));
(0, eval)(script);
texts.forEach(text => window.alert(text));
process.stdout.write(JSON.stringify(shown));
"""
        result = subprocess.run([node, "-e", program], input=json.dumps([SCRIPT.decode(), texts]),
                                capture_output=True, encoding="utf-8", check=True)
        shown = dict(zip(texts, json.loads(result.stdout)))
        self.assertEqual({text: shown[text] for text in samples}, samples)
        missing = [text for text in parser.found
                   if shown[text] == text and CATALOG.get(text) != text and text not in self.SAME]
        self.assertEqual(missing, [], "Add these to race/assets/pt.json")

    # Names, and words that are the same in both languages.
    SAME = {"T3 Racing", "Virtual", "Auto", "GetRaceResults", "Pos.", "Portimão 24H ·"}
