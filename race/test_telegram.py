import io
import json
import tempfile
import urllib.error
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .management.commands.notify_worker import bot_token, wait_for_migrations
from .models import (
    Acknowledgement, Membership, Profile, TelegramBot, TelegramChannel, TelegramDelivery, TelegramFoundChannel, Workspace,
)
from .teamstream import TimingSession, mentioned_cars
from .portuguese import translate
from .telegram import (
    Notifier, TelegramError, collect, deliver, queue_team_message, queue_test, saved_token, send_message,
    team_text,
)

SESSION = (b"<session><event>E</event><track>T</track><name>R</name>"
           b"<start>01.01.2026 12:00:00</start><end>02.01.2026 12:00:00</end></session>")


def smsg(identifier, text):
    return (f"<smsg><id>{identifier}</id><start>01.01.2026 12:01:00</start>"
            f"<type>4</type><text>{text}</text></smsg>").encode()


class MessageTests(SimpleTestCase):
    def test_every_car_in_a_message_is_found(self):
        for text, cars in (
            ("Cars #45 and #248 under investigation", [45, 248]),
            ("Cars 45, 61 and 248 noted", [45, 61, 248]),
            ("CARS 45 & 248: contact", [45, 248]),
            ("Car 248, 5 second penalty", [248]),
            ("Cars 45 and 248, 10 second penalty", [45, 248]),
            ("Cars 45, 248 12:30 report to stewards", [45, 248]),
            ("Car #248: 5-second penalty for repeated track limits.", [248]),
            ("WARNING FLAG #33 - TRACK LIMITS", [33]),
            ("Safety car deployed", []),
            ("Pit lane opens in 5 minutes", []),
        ):
            self.assertEqual(mentioned_cars(text), cars, text)

    def test_messages_before_the_first_passage_are_in_the_snapshot(self):
        session = TimingSession()
        session.ingest(SESSION + smsg("1", "Pit lane opens in 5 minutes"))
        message, = session.snapshot()["messages"]
        self.assertEqual((message["text"], message["time"]), ("Pit lane opens in 5 minutes", None))


class TelegramTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.engineer = User.objects.create_user("engineer")
        self.guest = User.objects.create_user("guest")
        Profile.ensure(self.engineer, Profile.Role.ENGINEER)
        Profile.ensure(self.guest, Profile.Role.GUEST)
        self.space = Workspace.objects.create(name="T3", source="simulation")
        for user in (self.engineer, self.guest):
            Membership.join(workspace=self.space, user=user)
        self.client.force_login(self.engineer)
        self.url = reverse("telegram", args=[self.space.pk])
        self.settings_url = reverse("telegram_settings", args=[self.space.pk])
        self.sent = []
        # No test may reach Telegram. Looking for channels fails quietly unless a test supplies its own answers.
        offline = patch("urllib.request.urlopen", side_effect=OSError)
        offline.start()
        self.addCleanup(offline.stop)

    def connect(self, **extra):
        return TelegramChannel.objects.create(
            workspace=self.space, chat_id="@t3", invite_url="https://t.me/t3", **extra)

    def send(self, token, chat_id, text, button_url="", button_text=""):
        self.sent.append(text)

    def snapshot(self, *messages, elapsed=100, session="race"):
        return {"session": session, "elapsed": elapsed, "messages": [
            {"time": time, "text": text, "ref": ref, "type": "Race Control", "cars": mentioned_cars(text)}
            for ref, time, text in messages]}

    def test_replay_penalty_is_sent_once_across_restarts_and_again_next_loop(self):
        self.connect()
        base = timezone.now()
        # The replay runs at 30x: the #248 penalty comes after 29 seconds and a loop lasts 2895.
        for second in (0, 5, 10, 15, 28, 30, 31, 45, 50):
            with patch("race.feeds.timezone") as clock:
                clock.now.return_value = base + timedelta(seconds=second)
                Notifier("token", self.send).tick()
                Notifier("token", self.send).tick()
        penalties = [text for text in self.sent if "track limits" in text]
        self.assertEqual(len(penalties), 1)
        self.assertIn("OUR CAR #248", penalties[0])
        self.assertIn("00:14:30", penalties[0])
        self.assertFalse([text for text in self.sent if "#45" in text])
        with patch("race.feeds.timezone") as clock:
            clock.now.return_value = base + timedelta(seconds=2895 + 31)
            for _ in range(10):
                Notifier("token", self.send).tick()
        self.assertEqual(len([text for text in self.sent if "track limits" in text]), 2)

    def test_history_is_not_sent_and_old_messages_are_skipped(self):
        channel = self.connect()
        collect(channel, self.snapshot(("1", 50, "Already shown")))
        channel.refresh_from_db()
        collect(channel, self.snapshot(("1", 50, "Already shown"), ("2", 100, "Missed"), ("3", 1900, "New"), elapsed=2000))
        pending = TelegramDelivery.objects.filter(status="pending")
        self.assertEqual([row.text.split("\n")[1] for row in pending], ["New"])

    def test_edited_message_is_sent_as_an_update(self):
        channel = self.connect(baseline_session="x")
        collect(channel, self.snapshot(("1", 90, "Cars 45 and 248 under investigation")))
        for _ in range(2):
            collect(channel, self.snapshot(("1", 90, "Cars 45 and 248 no further action"), elapsed=5000))
        first, second = TelegramDelivery.objects.order_by("id")
        self.assertIn("OUR CAR #248\n", first.text)
        self.assertIn("UPDATED\nCars 45 and 248 no further action", second.text)
        self.assertEqual(second.status, "pending")

    def test_scope_filters_other_cars(self):
        channel = self.connect(baseline_session="x")
        snapshot = self.snapshot(("1", 90, "Car 45 penalty"), ("2", 91, "Green flag"))
        collect(channel, snapshot)
        self.assertEqual(TelegramDelivery.objects.count(), 1)
        channel.scope = "all"
        collect(channel, snapshot)
        self.assertEqual(TelegramDelivery.objects.count(), 2)

    def test_live_feed_waits_for_its_history_to_load(self):
        self.space.source = "shanghai"
        self.space.save()
        self.connect()
        now = [0]
        notifier = Notifier("token", self.send, clock=lambda: now[0])
        feed = self.snapshot(("1", 1, "Loading"), session="E | T | R | start | end")
        with patch("race.telegram.workspace_snapshot", return_value=feed):
            notifier.tick()
            self.assertFalse(TelegramDelivery.objects.exists())
            now[0] = 20
            notifier.tick()
        self.assertEqual(TelegramDelivery.objects.get().status, "skipped")

    def test_failures_retry_in_order_then_expire(self):
        channel = self.connect()
        first, second = queue_test(channel), queue_test(channel)
        calls = []

        def limited(token, chat_id, text, *button):
            calls.append(text)
            raise TelegramError("Telegram 429: Too Many Requests", retry_after=30)
        deliver("token", limited)
        deliver("token", limited)
        self.assertEqual(len(calls), 1)
        channel.refresh_from_db()
        self.assertIn("429", channel.last_error)
        TelegramDelivery.objects.update(next_attempt_at=timezone.now())
        deliver("token", self.send)
        first.refresh_from_db()
        second.refresh_from_db()
        channel.refresh_from_db()
        self.assertEqual((first.status, second.status, channel.last_error), ("sent", "pending", ""))
        TelegramDelivery.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        deliver("token", self.send)
        second.refresh_from_db()
        self.assertEqual((second.status, len(self.sent)), ("skipped", 1))

    def test_refused_channel_is_reported_without_blocking_the_queue(self):
        channel = self.connect()
        row = queue_test(channel)

        def refused(token, chat_id, text, *button):
            raise TelegramError("Telegram 403: bot is not a member", permanent=True)
        deliver("token", refused)
        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertContains(self.client.get(self.url), "bot is not a member")

    def test_send_errors_never_hold_the_token(self):
        refusal = urllib.error.HTTPError(
            "https://api.telegram.org/botSECRET/sendMessage", 429, "Too Many", {},
            io.BytesIO(b'{"description":"Too Many Requests","parameters":{"retry_after":7}}'))
        for failure in (refusal, urllib.error.URLError("botSECRET"), TimeoutError()):
            with patch("urllib.request.urlopen", side_effect=failure), self.assertRaises(TelegramError) as caught:
                send_message("SECRET", "@t3", "Hello")
            self.assertNotIn("SECRET", str(caught.exception))
            if failure is refusal:
                self.assertEqual(caught.exception.retry_after, 7)
                self.assertFalse(caught.exception.permanent)

    def test_channels_are_found_when_the_bot_is_added(self):
        def update(number, chat_id, status="administrator", post=True, **chat):
            return {"update_id": number, "my_chat_member": {
                "chat": {"id": chat_id, "type": "channel", "title": f"Car {chat_id}", **chat},
                "from": {"first_name": "Ana", "last_name": "Silva"},
                "new_chat_member": {"status": status, "can_post_messages": post}}}

        batches, calls, now, problems = [], [], [0], []

        def api(token, method, payload, timeout):
            calls.append((method, payload))
            if method == "getMe":
                return {"username": "T3_Bot"}
            if method == "getChat":
                if payload["chat_id"] == "@t3_pub":
                    return {"id": -1002, "type": "channel", "title": "Public", "username": "t3_pub"}
                return {"id": -1009, "type": "channel", "title": "Linked"}
            batch = batches.pop(0) if batches else []
            if isinstance(batch, Exception):
                raise batch
            return batch

        worker = Notifier("token", self.send, clock=lambda: now[0], api=api, report=problems.append)

        def tick(*batch):
            batches.append(batch[0] if batch and isinstance(batch[0], Exception) else list(batch))
            now[0] += 60
            worker.tick()

        page = self.client.get(self.settings_url)
        self.assertContains(page, "make the bot an administrator")
        self.assertContains(self.client.post(self.settings_url, {"action": "save", "scope": "ours"}), "Choose a channel first.")
        tick(update(7, -1001), update(8, -1002, username="t3_pub"), update(9, -1003, post=False),
             update(10, -5, type="group"))
        page = self.client.get(self.settings_url)
        self.assertContains(page, "make @T3_Bot an administrator")
        self.assertContains(page, 'value="-1001"')
        self.assertContains(page, 'value="@t3_pub"')
        self.assertContains(page, "added by Ana Silva")
        tick()
        self.assertEqual(calls[-1][1]["offset"], 11)
        before = len(calls)
        worker.tick()  # Too soon to ask again.
        self.assertEqual(len(calls), before)
        tick(TelegramError("offline"))
        tick(TelegramError("offline"))
        self.assertEqual(problems, ["Could not look for new channels. offline"])
        self.client.post(self.settings_url, {"action": "save", "channel": "@t3_pub", "scope": "ours", "enabled": "on"})
        other = Workspace.objects.create(name="Other", source="simulation")
        Membership.join(workspace=other, user=self.engineer)
        page = self.client.get(reverse("telegram_settings", args=[other.pk]))
        self.assertNotContains(page, "t3_pub")  # Already used by a workspace.
        self.assertContains(page, 'value="-1001"')
        tick(update(11, -1001, status="kicked"))
        page = self.client.get(reverse("telegram_settings", args=[other.pk]))
        self.assertContains(page, "No free channel yet")
        # A channel connected by link is listed too, and is free again after a disconnect.
        TelegramChannel.objects.create(workspace=other, chat_id="-1009", invite_url="https://t.me/+abc")
        queue_test(TelegramChannel.objects.get(workspace=other))
        tick()
        page = self.client.post(reverse("telegram_settings", args=[other.pk]), {"action": "disconnect"})
        self.assertContains(page, 'value="-1009"')

    def test_worker_waits_for_a_token_and_follows_changes(self):
        worker = "race.management.commands.notify_worker."
        out = io.StringIO()
        with patch(worker + "bot_token", return_value=""), patch(worker + "Notifier") as notifier, \
                patch(worker + "capture_active_recordings"), \
                patch(worker + "saved_token", side_effect=["", "one", "one", "two"]), \
                patch(worker + "time.sleep", side_effect=[None, None, None, KeyboardInterrupt]):
            call_command("notify_worker", stdout=out)
        self.assertIn("Waiting for a bot token", out.getvalue())
        self.assertEqual([item.args[0] for item in notifier.call_args_list], ["one", "two"])
        self.assertEqual(notifier.return_value.tick.call_count, 3)

    def test_admin_saves_the_bot_token_encrypted(self):
        boss = get_user_model().objects.create_user("boss")
        Profile.ensure(boss, Profile.Role.ADMIN)
        admin = Client()
        admin.force_login(boss)
        page, token = reverse("accounts"), "123456:" + "Ab-_" * 9
        form = {"action": "save-bot", "goal": "telegram", "bot_token": token}
        TelegramFoundChannel.objects.create(chat_id="-1", title="Old bot")
        with patch("race.telegram.call", return_value={"username": "t3_bot"}) as call:
            self.assertEqual(self.client.post(page, form).status_code, 404)  # An engineer cannot.
            self.assertContains(admin.post(page, {**form, "bot_token": "x/../y"}), "not a bot token")
            call.assert_not_called()
            self.assertRedirects(admin.post(page, form), page + "?goal=telegram")
        self.assertFalse(TelegramFoundChannel.objects.exists())
        self.assertNotIn(token, TelegramBot.objects.get().sealed_token)
        self.assertEqual(saved_token(), token)
        shown = admin.get(page + "?goal=telegram")
        self.assertContains(shown, "@t3_bot")
        self.assertNotContains(shown, token)
        for detail, message in (("Telegram 401: Unauthorized", "did not accept"), ("Could not reach Telegram", "Try again")):
            with patch("race.telegram.call", side_effect=TelegramError(detail)):
                refused = admin.post(page, form)
            self.assertContains(refused, message)
            self.assertNotContains(refused, token)
        self.assertEqual(saved_token(), token)  # A refused token leaves the saved one in place.
        with self.settings(SECRET_KEY="changed"):
            self.assertEqual(saved_token(), "")
        with patch("race.views.saved_token", return_value=""):
            self.assertContains(admin.get(page + "?goal=telegram"), "can no longer be read")
        admin.post(page, {"action": "remove-bot"})
        self.assertEqual(saved_token(), "")

    def test_worker_waits_for_the_database_migrations(self):
        said = []
        wait_for_migrations(said.append)
        self.assertEqual(said, [])
        worker = "race.management.commands.notify_worker."
        with patch(worker + "migrations_pending", side_effect=[True, True, False]), \
                patch(worker + "time.sleep") as sleep:
            wait_for_migrations(said.append)
        self.assertEqual((len(said), sleep.call_count), (1, 1))

    def test_token_comes_from_the_environment_or_the_env_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": ""}):
                self.assertEqual(bot_token(path), "")
                path.write_text("OTHER=1\nTELEGRAM_BOT_TOKEN= 12:ab=c \n", encoding="utf-8-sig")
                self.assertEqual(bot_token(path), "12:ab=c")
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "from-env"}):
                self.assertEqual(bot_token(path), "from-env")

    def test_engineer_connects_a_channel_and_members_can_subscribe(self):
        guest = Client()
        guest.force_login(self.guest)
        self.assertEqual(guest.get(self.settings_url).status_code, 404)
        self.assertNotContains(guest.get(reverse("workspaces")), "Subscribe on Telegram")
        invite = "https://t.me/+AbC_123"
        form = {"action": "save", "channel": "https://t.me/c/1234567890/5", "scope": "ours", "enabled": "on"}
        self.assertContains(self.client.post(self.settings_url, form), "invite link. It starts with")
        self.assertContains(self.client.post(self.settings_url, {**form, "invite_url": invite}), "Saved.")
        channel = TelegramChannel.objects.get()
        self.assertEqual((channel.chat_id, channel.invite_url), ("-1001234567890", invite))
        link = f'href="{invite}" target="_blank"'
        pages = [reverse("workspaces")]
        desk = reverse("dashboard", args=[self.space.pk])

        def refuse(permanent):
            def send(*args):
                raise TelegramError("no", permanent=permanent)
            return send

        self.assertEqual(TelegramDelivery.objects.filter(status="pending").count(), 1)  # Tested by itself.
        self.client.post(self.settings_url, {**form, "invite_url": invite})
        self.assertEqual(TelegramDelivery.objects.count(), 1)  # Saving the same channel again does not repeat it.
        for page in pages:  # Saved, but Telegram has not accepted anything yet.
            self.assertNotContains(guest.get(page), link)
        self.assertContains(self.client.get(self.settings_url), "Not confirmed yet")
        for send, visible in ((self.send, True), (refuse(True), False), (self.send, True), (refuse(False), True)):
            queue_test(channel)
            deliver("token", send)
            for page in pages:
                (self.assertContains if visible else self.assertNotContains)(guest.get(page), link)
        TelegramDelivery.objects.filter(status="pending").delete()
        TelegramChannel.objects.update(chat_id="@another")  # A new channel must be confirmed again.
        self.assertNotContains(guest.get(pages[0]), link)
        self.assertNotContains(self.client.get(self.settings_url), "Test message: Sent")
        self.assertContains(self.client.get(desk), f'"messageUrl": "{self.url}#message"')
        TelegramChannel.objects.update(chat_id=channel.chat_id)
        self.assertContains(self.client.get(reverse("workspaces")), f'data-telegram="{self.settings_url}"')
        self.assertNotContains(guest.get(reverse("workspaces")), "data-telegram=")
        self.assertContains(self.client.post(self.settings_url, {"action": "test"}), "Test message: Waiting")
        deliver("token", self.send)
        self.assertContains(self.client.get(self.settings_url), "Test message: Sent")
        self.assertNotContains(self.client.get(self.url), "Recent messages")
        self.assertContains(self.client.get(self.settings_url), 'data-telegram-action="disconnect"')
        gone = self.client.post(self.settings_url, {"action": "disconnect"})
        self.assertContains(gone, "Choose the channel")
        self.assertNotContains(gone, "data-telegram-ask")
        self.assertFalse(TelegramChannel.objects.exists())

    def test_known_phrases_are_translated_whole_or_not_at_all(self):
        for english, expected in (
            ("SAFETY CAR DEPLOYED", "Safety Car em pista."),
            ("Car #248: 5-second penalty for repeated track limits.",
             "Carro #248: penalização de 5 segundos por limites de pista repetidos."),
            ("Car #45: drive-through for speeding in the pit lane.",
             "Carro #45: passagem pelas boxes (drive-through) por excesso de velocidade na via das boxes."),
            ("CARS 1, 45 AND 59 SLOW AT T3", "Carros #1, #45 e #59 lentos na curva 3."),
            ("DOUBLE YELLOW AT TURN 23 TO 26", "Bandeira amarela dupla nas curvas 23 a 26."),
            ("ASIAN LMS - 1 MINUTE TO THE START OF GT QUALIFYING",
             "ASIAN LMS - Falta 1 minuto para começar a qualificação GT."),
            ("PIT EXIT OPEN AT 9:10 AND WILL BE CLOSED AT 9:32", "Saída das boxes aberta às 9:10, fecha às 9:32."),
            ("CAR 1 REPORTED TO THE STEWARDS FOR SOMETHING NEW", None),
            ("PIT EXIT CLOSED EXCEPT FOR CAR 7", None),
            ("GREEN FLAG AT T4 ONLY", None),
            ("NEW PROCEDURE UNDER INVESTIGATION", None),
        ):
            self.assertEqual(translate(english), expected, english)

    def test_channel_language(self):
        channel = self.connect(baseline_session="x")
        TelegramChannel.objects.update(chat_id="@t3race")
        form = {"action": "save", "channel": "@t3race", "scope": "all", "enabled": "on"}
        page = self.client.post(self.settings_url, {**form, "language": "pt"})
        self.assertContains(page, '<option value="pt" selected>Português</option>', html=True)
        self.client.post(self.settings_url, form)  # An older page does not send a language.
        channel.refresh_from_db()
        self.assertEqual(channel.language, "pt")
        collect(channel, self.snapshot(("1", None, "RED FLAG"), ("2", 65, "Car 248 something new")))
        self.assertEqual(list(channel.deliveries.order_by("id").values_list("text", flat=True)), [
            "📢 Direção de Corrida\nBandeira vermelha.\n(Original: RED FLAG)\n\nT3 · Antes da partida",
            "🚨 O NOSSO CARRO #248\nCar 248 something new\n\nT3 · 00:01:05"])
        channel.language = "en"  # Changing the language must not send the same messages again.
        collect(channel, self.snapshot(("1", None, "RED FLAG"), ("2", 65, "Car 248 something new")))
        self.assertEqual(channel.deliveries.count(), 2)
        channel.deliveries.all().delete()
        self.assertContains(self.client.post(self.settings_url, {"action": "test"}), "Test message: Waiting")
        self.assertEqual(channel.deliveries.get().text, "✅ Mensagem de teste\nT3 está ligado a este canal.")
        channel.language = "pt"
        row = queue_team_message(channel, "Box now", "Ana", "n", [self.guest], "https://t3.example/driver/")
        self.assertEqual(row.text, "💬 MENSAGEM DA EQUIPA\nBox now\n\n"
                                   "✋ Pilotos: confirmem na vossa área de piloto.\n\nT3 · Ana")
        self.assertEqual(team_text(row), "Box now\n\nT3 · Ana")
        buttons = []
        TelegramDelivery.objects.exclude(pk=row.pk).delete()
        deliver("token", lambda *args: buttons.append(args[-1]))
        self.assertEqual(buttons, ["Confirmar na app"])

    def test_button_blinks_until_each_person_opens_the_channel(self):
        channel = self.connect()
        queue_test(channel)
        deliver("token", self.send)
        guest = Client()
        guest.force_login(self.guest)
        opened = reverse("telegram_opened", args=[self.space.pk])
        pages = [reverse("workspaces")]
        for name in ("dashboard", "board"):  # The header has no Telegram link, for anyone.
            for person in (guest, self.client):
                self.assertNotContains(person.get(reverse(name, args=[self.space.pk])), "https://t.me/t3")
        blinking = f'data-telegram-link="{opened}" data-nudge'
        for page in pages:
            self.assertContains(guest.get(page), blinking)
        self.assertEqual(guest.get(opened).status_code, 405)
        self.assertEqual(guest.post(opened).status_code, 204)
        self.assertEqual(guest.post(opened).status_code, 204)
        for page in pages:
            self.assertContains(guest.get(page), f'data-telegram-link="{opened}"')
            self.assertNotContains(guest.get(page), blinking)
        self.assertContains(self.client.get(pages[0]), blinking)  # Someone else has not clicked yet.
        stranger = Client()
        stranger.force_login(get_user_model().objects.create_user("stranger"))
        self.assertEqual(stranger.post(opened).status_code, 404)
        form = {"action": "save", "channel": "@t3new", "scope": "ours", "enabled": "on"}
        self.client.post(self.settings_url, form)
        self.assertFalse(channel.opened_by.exists())  # A different channel blinks again.
        channel.opened_by.add(self.guest)
        self.client.post(self.settings_url, {**form, "language": "pt"})
        self.assertTrue(channel.opened_by.exists())

    def test_channel_formats(self):
        for value, chat in (("@t3racing", "@t3racing"), ("https://t.me/t3racing/12", "@t3racing"),
                            ("-1001234567890", "-1001234567890")):
            self.client.post(self.settings_url, {"action": "save", "channel": value, "scope": "ours",
                                        "invite_url": "https://t.me/+abc"})
            self.assertEqual(TelegramChannel.objects.get().chat_id, chat)
        for value, invite in (("https://t.me/+abc", ""), ("-1001234567890", "javascript:alert(1)"),
                              ("https://evil.example/x", "")):
            page = self.client.post(self.settings_url, {"action": "save", "channel": value, "scope": "ours", "invite_url": invite})
            self.assertContains(page, "errorlist")

    def test_pausing_drops_the_queue_and_resuming_starts_over(self):
        channel = self.connect(baseline_session="x")
        row = queue_test(channel)
        form = {"action": "save", "channel": "@t3race", "scope": "ours"}
        TelegramChannel.objects.update(chat_id="@t3race")
        self.client.post(self.settings_url, form)
        row.refresh_from_db()
        channel.refresh_from_db()
        self.assertEqual((row.status, channel.enabled, channel.baseline_session), ("skipped", False, ""))

    def test_engineers_and_admins_send_team_messages(self):
        self.connect(enabled=False)
        admin_user = get_user_model().objects.create_user("boss")
        Profile.ensure(admin_user, Profile.Role.ADMIN, display_name="Race Boss")
        admin = Client()
        admin.force_login(admin_user)
        desk = reverse("dashboard", args=[self.space.pk])
        for client, nonce, text, author in (
            (self.client, "a" * 24, "Box this lap <now>", "engineer"), (admin, "b" * 24, "Meeting at 14:00", "Race Boss"),
        ):
            self.assertContains(client.get(desk), f'"messageUrl": "{self.url}#message"')
            for _ in range(2):
                sent = client.post(self.url, {"action": "message", "text": text, "nonce": nonce})
                self.assertRedirects(sent, f"{self.url}?sent={TelegramDelivery.objects.latest('id').pk}")
                self.assertContains(client.get(sent.url), "Your message: Waiting")
            row = TelegramDelivery.objects.latest("id")
            self.assertEqual(row.text, f"💬 TEAM MESSAGE\n{text}\n\nT3 · {author}")
        self.assertEqual(TelegramDelivery.objects.count(), 2)
        deliver("token", self.send)
        self.assertEqual(len(self.sent), 1)

    def test_team_message_is_refused_for_others_and_when_invalid(self):
        channel = self.connect()
        form = {"action": "message", "text": "Hello", "nonce": "a" * 24}
        driver_user = get_user_model().objects.create_user("driver")
        outsider = get_user_model().objects.create_user("outsider")
        Profile.ensure(driver_user, Profile.Role.DRIVER)
        Profile.ensure(outsider, Profile.Role.ENGINEER)
        Membership.join(workspace=self.space, user=driver_user, driver_name="Driver 1")
        for user in (self.guest, driver_user, outsider):
            other = Client()
            other.force_login(user)
            self.assertEqual(other.post(self.url, form).status_code, 404)
        guest = Client()
        guest.force_login(self.guest)
        self.assertContains(guest.get(reverse("dashboard", args=[self.space.pk])), '"messageUrl": ""')
        self.assertContains(self.client.post(self.url, {**form, "text": "  "}), "Write a message first.")
        self.assertContains(self.client.post(self.url, {**form, "text": "x" * 1001}), "errorlist")
        self.assertFalse(TelegramDelivery.objects.exists())
        channel.delete()
        self.assertRedirects(self.client.post(self.url, form), self.url)

    def test_drivers_acknowledge_a_team_message(self):
        self.connect()
        form = {"action": "message", "text": "Drivers meeting", "to": "all", "ask": "on", "nonce": "a" * 24}
        self.assertContains(self.client.post(self.url, form), "no longer on this car")
        drivers = []
        for name in ("ana", "rui"):
            user = get_user_model().objects.create_user(name)
            Profile.ensure(user, Profile.Role.DRIVER)
            Membership.join(workspace=self.space, user=user, driver_name=name)
            client = Client()
            client.force_login(user)
            drivers.append(client)
        for _ in range(2):
            self.assertEqual(self.client.post(self.url, form).status_code, 302)
        ana, rui = drivers
        notices = reverse("driver_notices", args=[self.space.pk])
        self.assertContains(ana.get(reverse("driver", args=[self.space.pk])), notices)
        waiting, = ana.get(notices).json()["notices"]
        other, = rui.get(notices).json()["notices"]
        self.assertEqual(waiting["text"], "Drivers meeting\n\nT3 · engineer")
        self.assertContains(self.client.get(self.url), "0 of 2 acknowledged")
        self.assertEqual(ana.post(notices, {"id": other["id"]}).status_code, 404)
        self.assertEqual(ana.post(notices, {"id": "x"}).status_code, 400)
        self.assertEqual(ana.post(notices, {"id": waiting["id"]}).json(), {"notices": []})
        first = Acknowledgement.objects.get(pk=waiting["id"]).acknowledged_at
        ana.post(notices, {"id": waiting["id"]})
        self.assertEqual(Acknowledgement.objects.get(pk=waiting["id"]).acknowledged_at, first)
        self.assertEqual(len(rui.get(notices).json()["notices"]), 1)
        self.assertContains(self.client.get(self.url), "1 of 2 acknowledged")
        for client in (self.client, Client()):
            self.assertIn(client.get(notices).status_code, (302, 404))

    def test_a_team_message_can_be_for_one_driver(self):
        channel = self.connect()
        notices = reverse("driver_notices", args=[self.space.pk])
        people = {}
        for name in ("ana", "rui", "other"):
            user = get_user_model().objects.create_user(name)
            Profile.ensure(user, Profile.Role.DRIVER, display_name="" if name == "rui" else "Ana Sá")
            if name != "other":
                Membership.join(workspace=self.space, user=user, driver_name=name)
            people[name] = user, Client()
            people[name][1].force_login(user)
        (ana, ana_client), (_, rui_client) = people["ana"], people["rui"]
        self.assertContains(self.client.get(self.url), f'<option value="{ana.pk}">Ana Sá</option>', html=True)
        form = {"action": "message", "text": "Box now\n\nSoft tyres", "to": str(ana.pk), "ask": "on"}
        for language, nonce, ask in (
            ("en", "a" * 24, "✋ Ana Sá: acknowledge in your driver area."),
            ("pt", "b" * 24, "✋ Ana Sá: confirma na tua área de piloto."),
        ):
            TelegramChannel.objects.update(language=language)
            self.assertEqual(self.client.post(self.url, {**form, "nonce": nonce}).status_code, 302)
            row = TelegramDelivery.objects.latest("id")
            self.assertIn(f"Box now\n\nSoft tyres\n\n{ask}\n\nT3 · engineer", row.text)
            self.assertEqual([item.user for item in row.acknowledgements.all()], [ana])
            self.assertEqual(ana_client.get(notices).json()["notices"][0]["text"],
                             "Box now\n\nSoft tyres\n\nT3 · engineer")
        self.assertEqual(rui_client.get(notices).json(), {"notices": []})
        self.assertContains(self.client.get(self.url), "0 of 1 acknowledged")
        # A driver of another car cannot be chosen, and neither can anything else.
        for choice in (people["other"][0].pk, self.guest.pk, "x"):
            wrong = self.client.post(self.url, {**form, "to": choice, "nonce": "c" * 24})
            self.assertContains(wrong, "no longer on this car")
        self.assertEqual(channel.deliveries.count(), 2)

    def test_acknowledgement_is_optional_and_can_be_reminded(self):
        channel = self.connect()
        people = {}
        for name in ("ana", "rui"):
            user = get_user_model().objects.create_user(name)
            Profile.ensure(user, Profile.Role.DRIVER)
            Membership.join(workspace=self.space, user=user, driver_name=name)
            people[name] = user
        form = {"action": "message", "text": "Box now\n\nSoft tyres"}
        for language, to, nonce, line in (
            ("en", "all", "a", "👥 For all drivers."), ("pt", str(people["ana"].pk), "b", "👤 Para ana."),
        ):
            TelegramChannel.objects.update(language=language)
            self.client.post(self.url, {**form, "to": to, "nonce": nonce * 24})
            row = TelegramDelivery.objects.latest("id")
            self.assertIn(f"Soft tyres\n\n{line}\n\nT3 · engineer", row.text)
            self.assertFalse(row.acknowledgements.exists())
        self.assertNotContains(self.client.get(self.url), "Send reminder")

        self.client.post(self.url, {**form, "to": "all", "ask": "on", "nonce": "c" * 24})
        asked = TelegramDelivery.objects.latest("id")
        self.assertContains(self.client.get(self.url), f'value="{asked.pk}:0"')
        for _ in range(2):  # A double click sends one reminder.
            self.assertRedirects(self.client.post(self.url, {"remind": f"{asked.pk}:0"}), self.url + "#activity")
        self.assertEqual(TelegramDelivery.objects.count(), 4)
        self.assertEqual(TelegramDelivery.objects.latest("id").text,
                         "🔔 LEMBRETE\nBox now\n\nSoft tyres\n\n✋ ana, rui: confirmem na vossa área de piloto.\n\nT3 · engineer")
        self.assertContains(self.client.get(self.url), "1 reminder · last")
        asked.acknowledgements.filter(user=people["rui"]).update(acknowledged_at=timezone.now())
        self.client.post(self.url, {"remind": f"{asked.pk}:1"})
        self.assertIn("✋ ana: confirma na tua área de piloto.", TelegramDelivery.objects.latest("id").text)
        ana = Client()
        ana.force_login(people["ana"])
        notice, = ana.get(reverse("driver_notices", args=[self.space.pk])).json()["notices"]
        self.assertEqual((notice["text"], len(notice["reminded"])), ("Box now\n\nSoft tyres\n\nT3 · engineer", 1))
        self.assertEqual(ana.post(self.url, {"remind": f"{asked.pk}:2"}).status_code, 404)
        self.assertEqual(self.client.post(self.url, {"remind": "x"}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"remind": "999:0"}).status_code, 404)
        asked.acknowledgements.update(acknowledged_at=timezone.now())
        self.client.post(self.url, {"remind": f"{asked.pk}:2"})  # Nobody is left to remind.
        self.assertEqual(channel.deliveries.count(), 5)
        self.assertNotContains(self.client.get(self.url), "Send reminder")

    def test_telegram_button_is_only_used_for_acknowledgements_on_https(self):
        channel = self.connect()
        for nonce, people, url, expected in (
            ("a", [self.guest], "https://t3.example/driver/", "https://t3.example/driver/"),
            ("b", [self.guest], "http://127.0.0.1:8000/driver/", ""),
            ("c", [], "https://t3.example/driver/", ""),
        ):
            self.assertEqual(queue_team_message(channel, "Hi", "x", nonce, people, url).button_url, expected)
        with patch("urllib.request.urlopen") as call:
            call.return_value.__enter__.return_value.read.return_value = b'{"ok": true, "result": {}}'
            send_message("SECRET", "@t3", "Hi", "https://t3.example/driver/")
            send_message("SECRET", "@t3", "Hi")
        with_button, plain = (json.loads(item.args[0].data) for item in call.call_args_list)
        self.assertEqual(with_button["reply_markup"]["inline_keyboard"][0][0]["url"], "https://t3.example/driver/")
        self.assertNotIn("reply_markup", plain)
