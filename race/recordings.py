"""Durable timing snapshots and their independent workspace playback clock."""
import json
import re
import zlib
from datetime import timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from django.db import DatabaseError, transaction
from django.utils import timezone

from .feeds import workspace_snapshot
from .raceclock import feed_now, same_session, session_identity
from .models import Membership, Profile, Section, TimingFrame, TimingPlayback, TimingRecording, Workspace

FRAME_SECONDS = 10
KEYFRAME_SECONDS = 300
MAX_DURATION = timedelta(hours=48)
STALE = timedelta(seconds=30)
NOTICE = timedelta(hours=12)  # How long the desk warns that a recording ended by itself.
WORKER_LATE = timedelta(seconds=12)  # The worker looks every five seconds.
SAVED = "Recording saved."
FINISHING = "Session finished. Waiting for the last cars."
SETTLED = timedelta(minutes=5)  # A finished session is saved when nothing has changed for this long.
OFFLINE = re.compile(r"connecting|rejected", re.I)
SPEEDS = (1, 5, 20)
SUMMARY_SECTIONS = {"portimao-24h-plan-v1", "portimao-alternative-plan-v1", "portimao-248-actual-overrides-v1"}
RECORDABLE = {Workspace.Source.REPLAY, Workspace.Source.SHANGHAI, Workspace.Source.PORTIMAO}
AUTOMATIC = {Workspace.Source.PORTIMAO}  # Every session is recorded by itself. Nobody starts or stops these.
MANUAL = RECORDABLE - AUTOMATIC


CIRCUIT_TIME = ZoneInfo("Europe/Lisbon")


def recording_name(snapshot, now):
    """ddmmyy_session, with the day on which the session started at the circuit."""
    snapshot = snapshot or {}
    parts = str(snapshot.get("session") or "").split(" | ")
    # TeamStream gives event, track, session, start and end. The other sources give a name of their own.
    title = str(snapshot.get("name") or "").split(" · ")[-1].strip() or (parts[2].strip() if len(parts) > 3 else "")
    started = now - timedelta(seconds=feed_now(snapshot) or 0)
    return f"{started.astimezone(CIRCUIT_TIME):%d%m%y}_{title or 'Session'}"[:100]


def lap_roster(snapshot):
    return {car["no"]: car.get("lapTimes", []) for car in snapshot.get("cars", [])}


def pack(snapshot, base=None):
    if base is not None:
        baseline = lap_roster(base)
        cars = []
        for car in snapshot.get("cars", []):
            prior = baseline.get(car["no"], [])
            laps = car.get("lapTimes", [])
            if prior and laps[:len(prior)] == prior:
                car = dict(car, lapTimes=laps[len(prior):], recordedLapPrefix=len(prior))
            cars.append(car)
        snapshot = dict(snapshot, cars=cars)
    return zlib.compress(json.dumps(snapshot, separators=(",", ":"), allow_nan=False).encode(), 3)


def unpack(payload, base=None):
    snapshot = json.loads(zlib.decompress(payload))
    if base is not None:
        baseline = lap_roster(base)
        for car in snapshot["cars"]:
            prefix = car.pop("recordedLapPrefix", 0)
            if prefix:
                car["lapTimes"] = baseline[car["no"]][:prefix] + car["lapTimes"]
    return snapshot


@lru_cache(maxsize=12)
def load_keyframe(frame_id):
    return unpack(TimingFrame.objects.values_list("payload", flat=True).get(pk=frame_id))


def stop_recording(recording, now, status):
    recording.stopped_at = now
    recording.status = status
    recording.sections = dict(Section.objects.filter(workspace_id=recording.workspace_id)
                              .values_list("key", "value"))
    recording.sections.setdefault("portimao-team-number-v1", str(recording.workspace.car_number))
    recording.save(update_fields=["stopped_at", "status", "sections"])


def due(space, snapshot):
    """Whether this session needs a recording: it is running, or it was never recorded."""
    if not snapshot or not snapshot.get("session") or not snapshot.get("cars"):
        return False
    if snapshot.get("running"):
        return True
    identity = session_identity(str(snapshot["session"])[:512])
    return not any(same_session(identity, session) for session in TimingRecording.objects.filter(
        workspace=space, first_frame_at__isnull=False).values_list("session", flat=True))


def start_automatic(space, snapshot, now=None):
    """Start recording the current session when nothing is being recorded."""
    if space.source not in AUTOMATIC or not due(space, snapshot):
        return
    now = now or timezone.now()
    with transaction.atomic():
        # The worker and an open desk can both get here for the same session.
        locked = Workspace.objects.select_for_update().filter(pk=space.pk, source__in=AUTOMATIC).first()
        if (not locked or TimingRecording.objects.filter(workspace=locked, stopped_at=None).exists()
                or not due(locked, snapshot)):
            return
        recording = TimingRecording.objects.create(
            workspace=locked, name=recording_name(snapshot, now), started_at=now)
        capture(recording.pk, snapshot, now)


def results(snapshot):
    """What can still change after the finish: laps, stops, places, messages and the flag itself."""
    return json.loads(json.dumps([
        [[car.get(name) for name in ("no", "pos", "lapTimes", "pits")] for car in snapshot.get("cars", [])],
        snapshot.get("messages"), snapshot.get("flag")]))


def saved_frame(frame):
    base = None if frame.keyframe else TimingFrame.objects.filter(
        recording=frame.recording_id, keyframe=True, offset__lte=frame.offset).order_by("-offset").values_list(
        "id", flat=True).first()
    return unpack(frame.payload, load_keyframe(base) if base else None)


def finish_automatic(recording, snapshot, now):
    """Save a finished session by itself. Returns whether this snapshot needs no frame of its own."""
    waiting = not snapshot.get("session") and "waiting for the start" in str(snapshot.get("status"))
    if not waiting and snapshot.get("flag") != "Finished":
        return False
    last = recording.frames.order_by("-offset").first()
    if last is None or not waiting and results(saved_frame(last)) != results(snapshot):
        return False
    if now - (recording.first_frame_at + timedelta(seconds=last.offset)) >= SETTLED:
        stop_recording(recording, now, SAVED)
    else:
        recording.checked_at = now
        recording.status = FINISHING
        recording.save(update_fields=["checked_at", "status"])
    return True


def capture(recording_id, snapshot, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        recording = TimingRecording.objects.select_for_update().filter(pk=recording_id, stopped_at=None).first()
        if not recording:
            return
        if now - recording.started_at >= MAX_DURATION:
            stop_recording(recording, now, "Stopped after the 48-hour recording limit.")
            return
        snapshot = snapshot or {}
        session = str(snapshot.get("session") or "")[:512]
        identity = session_identity(session)
        status = str(snapshot.get("status") or "Waiting for timing data")[:200]
        elapsed = snapshot.get("elapsed")
        automatic = recording.workspace.source in AUTOMATIC
        if recording.session and session and not same_session(identity, recording.session):
            stop_recording(recording, now, "Saved when the timing provider changed sessions.")
            if automatic:
                start_automatic(recording.workspace, snapshot, now)
                return
            # The practice replay changes session on every loop and would record forever.
            if recording.workspace.source != Workspace.Source.REPLAY:
                following = TimingRecording.objects.create(
                    workspace_id=recording.workspace_id, name=recording_name(snapshot, now),
                    started_at=now, worker_at=recording.worker_at)
                capture(following.pk, snapshot, now)
            return
        if automatic and finish_automatic(recording, snapshot, now):
            return
        recording.checked_at = now
        recording.status = status
        if not session or not (snapshot.get("cars") or snapshot.get("messages") or elapsed is not None):
            recording.save(update_fields=["checked_at", "status"])
            return
        first = recording.first_frame_at or now
        offset = max(0, int((now - first).total_seconds()))
        last = recording.frames.order_by("-offset").values_list("offset", flat=True).first()
        if last is not None and offset - last < FRAME_SECONDS:
            recording.save(update_fields=["checked_at", "status"])
            return
        base = recording.frames.filter(keyframe=True).order_by("-offset").values("id", "offset").first()
        keyframe = not base or offset - base["offset"] >= KEYFRAME_SECONDS
        TimingFrame.objects.create(recording=recording, offset=offset, keyframe=keyframe,
                                   payload=pack(snapshot, None if keyframe else load_keyframe(base["id"])))
        recording.first_frame_at = first
        recording.session = identity
        recording.save(update_fields=["first_frame_at", "session", "checked_at", "status"])


def capture_active_recordings(report):
    """One pass of the worker. A problem with one recording must not end the others, or the worker."""
    for space in Workspace.objects.filter(source__in=AUTOMATIC).exclude(
            pk__in=TimingRecording.objects.filter(stopped_at=None).values("workspace")):
        try:
            start_automatic(space, workspace_snapshot(space))
        except DatabaseError:
            raise
        except Exception as error:
            report(f"Workspace {space.pk}: {type(error).__name__} while starting a recording. {error}")
    for recording in TimingRecording.objects.filter(stopped_at=None).select_related("workspace").order_by("pk"):
        try:
            TimingRecording.objects.filter(pk=recording.pk).update(worker_at=timezone.now())
            capture(recording.pk, workspace_snapshot(recording.workspace))
        except DatabaseError:
            raise
        except Exception as error:
            report(f"Recording {recording.pk}: {type(error).__name__} while saving timing data. {error}")


def cover_for_worker(space, snapshot, now=None):
    """Save timing from a page request when the worker has not, so an open desk keeps a recording going."""
    now = now or timezone.now()
    recording = TimingRecording.objects.filter(workspace=space, stopped_at=None).first()
    if recording and recording.checked_at and now - recording.checked_at < WORKER_LATE:
        return
    try:
        if recording:
            capture(recording.pk, snapshot, now)
        else:
            start_automatic(space, snapshot, now)
    except Exception as error:  # The status shows that nothing was saved. Timing must still reach the page.
        print(f"Recording {recording.pk if recording else space.pk}: {type(error).__name__} while saving timing data. {error}", flush=True)


def recording_status(space, now=None):
    """What is really on disk, judged by the last saved frame and not by the recording being switched on."""
    now = now or timezone.now()
    entries = TimingRecording.objects.filter(workspace=space)
    active = entries.filter(stopped_at=None).first()
    automatic = space.source in AUTOMATIC
    if active is None:
        last = entries.order_by("-stopped_at").first()
        return {"state": "idle", "automatic": automatic, "last": last and {
            "name": last.name, "status": last.status, "captured": last.first_frame_at is not None,
            "expected": automatic or last.status == SAVED or now - last.stopped_at > NOTICE}}
    offset = active.frames.order_by("-offset").values_list("offset", flat=True).first()
    saved_at = active.first_frame_at + timedelta(seconds=offset) if offset is not None else None
    feed_down = bool(OFFLINE.search(active.status))
    problem = ""
    finishing = active.status == FINISHING and now - active.checked_at <= STALE
    if not finishing and now - (saved_at or active.started_at) > STALE:
        problem = "stalled" if saved_at else "waiting"
    if feed_down and now - active.started_at > STALE:
        problem = "feed"
    return {
        "state": "problem" if problem else "finishing" if finishing else "recording" if saved_at else "starting",
        "problem": problem, "automatic": automatic,
        "id": active.pk, "name": active.name, "detail": active.status, "seconds": offset or 0,
        "savedAgo": max(0, int((now - saved_at).total_seconds())) if saved_at else None,
        "worker": now - (active.worker_at or active.started_at) <= STALE,
    }


def summary_data(recording):
    """The car's last saved laps and stints, with the plan and corrections that name its drivers."""
    last = recording.frames.order_by("-offset").first()
    if last is None:
        return None
    sections = recording.sections if recording.stopped_at else dict(
        Section.objects.filter(workspace_id=recording.workspace_id).values_list("key", "value"))
    try:
        number = int(sections.get("portimao-team-number-v1", recording.workspace.car_number))
    except (ValueError, TypeError):
        number = recording.workspace.car_number
    snapshot = saved_frame(last)
    car = next((car for car in snapshot["cars"] if car["no"] == number), None)
    return {"number": number, "session": snapshot.get("session"), "elapsed": feed_now(snapshot),
            "car": car and {name: car.get(name) for name in ("stints", "lapTimes")},
            "sections": {key: value for key, value in sections.items() if key in SUMMARY_SECTIONS}}


def create_playback(recording, user):
    original = recording.workspace
    try:
        car_number = int(recording.sections.get("portimao-team-number-v1", original.car_number))
    except (ValueError, TypeError):
        car_number = original.car_number
    with transaction.atomic():
        space = Workspace.objects.create(name=f"{recording.name[:91]} · Replay", source=Workspace.Source.RECORDING,
                                         car_number=car_number, theme=original.theme)
        TimingPlayback.objects.create(workspace=space, recording=recording)
        for member in Membership.objects.filter(workspace=original).select_related("user").prefetch_related("roles"):
            Membership.join(space, member.user, member.role_values, driver_name=member.driver_name)
        # An admin may replay a car without being on it.
        Membership.join(space, user, [role.role for role in Profile.ensure(user).roles.all() if role.can_create])
        Section.objects.bulk_create([
            Section(workspace=space, key=key, value=value, updated_by=user)
            for key, value in recording.sections.items()
        ])
    return space


def playback_offset(playback, last, now=None):
    now = now or timezone.now()
    age = (now - playback.playing_since).total_seconds() if playback.playing_since else 0
    return min(last, max(0, playback.offset + int(age * playback.speed)))


def recorded_snapshot(playback):
    frames = playback.recording.frames
    last = frames.order_by("-offset").values_list("offset", flat=True).first() or 0
    offset = playback_offset(playback, last)
    frame = frames.filter(offset__lte=offset).order_by("-offset").first()
    if frame is None:
        return {"session": None, "status": "No recorded timing", "running": False, "elapsed": None,
                "cars": [], "messages": [], "neutralizations": []}
    base_id = frames.filter(offset__lte=frame.offset, keyframe=True).order_by("-offset").values_list("id", flat=True).first()
    data = unpack(frame.payload, load_keyframe(base_id) if not frame.keyframe else None)
    if data.get("elapsed") is not None and data.get("running"):
        data["elapsed"] += data.get("clockAge") or 0
    # Return the recorded state at each sample. Rewinding never projects time past a frame.
    data.update(status=f"Recorded replay · {offset // 60:02d}:{offset % 60:02d} · {data.get('status', '')}",
                running=False, clockAge=0, playbackRate=0,
                playback={"offset": offset, "duration": last, "playing": bool(playback.playing_since) and offset < last})
    return data
