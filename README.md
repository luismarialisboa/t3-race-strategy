# T3 Racing hosted workspace

Each engineer signs in with an individual account. A newly created workspace is
private to its owner. Invite an editor or viewer from the Workspaces page using
a one-time link that expires after 48 hours.

- **Owner** creates invitations, edits shared state and can restart a practice replay.
- **Editor** edits shared strategy and race settings.
- **Viewer** can open the dashboard and read the team's data. The server rejects
  shared writes from this role.
- Each workspace has its own sample or simulated timing source. All members of
  a practice workspace see the same replay clock. Its owner can restart it.
- Shared inputs include both plans, ballast, actual-stint corrections, car number
  and pit-exit estimate. Dashboard layout and column widths are per browser,
  account and workspace.
- When a teammate saves changes, use **Reload** to pick them up.
  Changes are checked every five seconds. A version check prevents conflicting
  edits to the same section from silently overwriting one another. Download an
  unsaved draft before reloading if you hit a conflict.
- The previous desktop app's browser storage and account are separate from
  this app. Existing plans do not transfer automatically.

## Run locally

From the repository directory, using Python 3.12 or newer:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:T3_DEV = "1"
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser
.\.venv\Scripts\python.exe manage.py runserver
```

Open http://127.0.0.1:8000. On macOS or Linux use `python3` to create the
virtual environment, `export T3_DEV=1`, and `.venv/bin/python` for the
remaining commands. Local development uses SQLite.

## Deploy an invite-only staging site on Render

1. Put the files in this bundle at the root of a private Git repository.
2. Connect that repository to Render and create a Blueprint from `render.yaml`.
   Review the web, worker and database plans and their recurring charges before creating them.
3. After the deployment succeeds, run `python manage.py createsuperuser` in
   the web service shell to create the first account.
4. Sign in at the generated HTTPS URL, create a practice workspace, and use
   **Invite an engineer** to create the second account or invite an existing one.
5. For a staging acceptance test, have the engineers open two private replays,
   restart one, then verify the other keeps running. Join the same workspace,
   save a strategy change from one account, and reload from the other.

The Blueprint configures PostgreSQL, HTTPS cookie settings, application
migrations and a health route. Set `T3_ALLOWED_HOSTS` to the permitted
hostnames if adding a custom domain and include the Render hostname if it
should continue to serve the site. Keep `T3_DEV` off on Render.

## Telegram channel

A workspace can publish its Race Control messages to a Telegram channel. Everyone
in the workspace gets a **Subscribe on Telegram** button on Workspaces that opens the channel.

1. Create a bot with [@BotFather](https://t.me/BotFather). An admin pastes its token under
   **Admin**, **Telegram**. It is stored encrypted with `SECRET_KEY` and never shown again.
2. Run the worker next to the web app, against the same database:

```powershell
$env:T3_DEV = "1"
.\.venv\Scripts\python.exe manage.py notify_worker
```

3. Create the channel in Telegram and add the bot as an administrator that can post
   messages. Private is safer: anyone can read a public channel.
4. On Workspaces, open the gear menu and choose **Telegram channel**. Choose the
   channel from the list, paste a private channel's invite link
   and press **Connect**. The app sends a test message by itself, and members see
   **Subscribe** once Telegram accepts it.

The Subscribe button blinks for each person until they open the channel once.

Each channel has its own language, English or Portuguese. Portuguese translates the Race
Control phrases listed in `race/portuguese.py` and shows the original below. A message that
is not fully recognised stays as Race Control wrote it.

The worker learns about new channels from Telegram, which keeps each notice for 24 hours.
Telegram cannot list a bot's channels, so one that got the bot earlier may be missing;
enter the link of one of its posts under **Channel not listed?**.

Engineers and admins can also write to the channel with **Send message** on the desk, next to **TV Board**.
Those messages are marked as team messages and carry the sender's name.

Under **For**, choose the whole team, all drivers or one driver. With **Ask for acknowledgement**
on, drivers you choose see the message in their driver area until they press **Acknowledge**, and
the sender sees who has. **Send reminder** sends it again, naming the drivers who have not.
With it off, the message only goes to the channel.
Every message still goes to the channel, so a message for one driver is not private.

The worker picks up a token saved in the app within seconds. Without one, it reads
`TELEGRAM_BOT_TOKEN` from the environment, or from a `.env` file in the project folder with
the line `TELEGRAM_BOT_TOKEN=<token>`. Git ignores that file. If `SECRET_KEY` changes, paste
the token in the app again.

Messages that were already on screen when the channel is connected are not sent.
After an interruption, messages older than ten minutes are skipped. Removing someone
from a workspace does not remove them from the Telegram channel; do that in Telegram.

On Render, `render.yaml` creates the worker as its own service, `t3-race-strategy-telegram`,
with a separate charge, and every deploy updates it. It waits until an admin saves the bot
token in the app. Run one worker per bot, so use another bot for local testing.

## Race clock, driver and recording

The top of the Strategy page holds the controls used during a race.

- **Remaining time** is what the timing reports. With the public timing page it is the page's own "To go", which
  stands still whenever Race Control holds that clock. The app itself does nothing to the time under a red flag.
- **Edit** sets the remaining time, and the live strategy then plans for that race length. It counts down from there,
  for everyone in the workspace and for one timing session. **Back to automatic** returns to the timing.
- **Driver on car** sets the driver of the current stint. While the car is in the pits it sets the next stint's driver.
- **Track limits this stint** counts the track limits of the driver on the car. It counts Race Control messages such as
  "WARNING FLAG #33 - TRACK LIMITS" for this car. **−** and **+** correct the total. It turns red at the 5th. The 6th is a drive-through and the 10th a 60-second stop and go. The count
  shows in the driver area and starts again when the driver changes.
- **Session recording** shows what was really saved, and when. The worker saves timing every 10 seconds. If it
  is not running, any open desk or Pit TV does, and the desk warns about it. When the timing moves to
  another session, such as from qualifying to the race, the recording is saved and a new one starts for that session,
  named after it. This goes on until someone presses **Stop and save**, or one recording reaches 48 hours. The practice
  replay is the exception: its recording ends with the loop, and the desk says so.

### Race Control messages and penalties

The app follows the official message list of the public timing page and reads it again every minute, so changed and
withdrawn messages are followed too. Marshal post yellow flags are left out. Drive-throughs, stop and go and time
penalties count for every car they name. A message that cancels or corrects a penalty changes the totals, and the same
penalty sent again within 10 minutes counts once. A value entered by hand always comes first.

## Engineer workflow

Run `python manage.py test` with `T3_DEV=1`. The included GitHub Actions
workflow runs the tests and checks migrations. The invite and workspace backend
is in `race/views.py`. The current dashboard is in `race/assets/dashboard.html`,
the browser persistence adapter is in `race/assets/storage.js`, and the
deterministic practice replay is in `race/replay.py`.

This milestone covers sample and C1 practice workspaces. The public TeamStream
demo and Portimão live ingestion need a hosted timing worker. Before using the
online app for a real race, verify the host's network access, the event
credentials and the timing payload with the timekeeper.
