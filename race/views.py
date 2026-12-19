import hashlib
import json
import re
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.views import LoginView
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import (
    FileResponse, Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse,
)
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string, salted_hmac
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .feeds import replay_snapshot
from .forms import (
    AccountDetailsForm, AddByRoleForm, AddDriverForm, AdminPasswordForm, BotTokenForm,
    CreateAccountForm, InvitationForm, RoleAccessForm, TeamMessageForm, TelegramChannelForm, WorkspaceForm,
)
from .models import (
    Acknowledgement, Invitation, Membership, Profile, RoleAccess, Section, SignInWindow, TelegramBot, TelegramChannel,
    TelegramDelivery, TelegramFoundChannel, Workspace,
)
from .settings import BASE
from .models import TimingPlayback, TimingRecording
from .portimao import VIEWER as PORTIMAO_VIEWER, portimao_snapshot
from .raceclock import KEY as CLOCK_KEY, ClockError, change_clock, with_clock
from .recordings import (
    AUTOMATIC, MANUAL, RECORDABLE, SAVED, SPEEDS, STALE, cover_for_worker, create_playback, playback_offset, recorded_snapshot,
    recording_name, recording_status, stop_recording, summary_data,
)
from .shanghai import shanghai_snapshot
from .telegram import (
    TelegramError, latest_test, queue_reminder, queue_team_message, queue_test, reminders, save_token, saved_token,
    team_text,
)
from .themes import paint_dashboard

SHARED = frozenset({
    "portimao-team-number-v1", "portimao-24h-plan-v1", "portimao-248-actual-overrides-v1",
    "portimao-248-ballast-v1", "portimao-alternative-plan-v1",
    "portimao-tracker-event-v1", "portimao-248-pit-box-to-exit",
})
PLAN_KEY = "portimao-24h-plan-v1"
DASHBOARD = (BASE / "race/assets/dashboard.html").read_text(encoding="utf-8")  # shared app header
STORAGE_SCRIPT = (BASE / "race/assets/storage.js").read_text(encoding="utf-8")  # workspace sync strip
PROPOSAL_SCRIPT = (BASE / "race/assets/proposal.js").read_text(encoding="utf-8")  # pit stop counts
BOARD_SCRIPT = (BASE / "race/assets/board.js").read_text(encoding="utf-8")  # shared app header
RECORDINGS_SCRIPT = (BASE / "race/assets/recordings.js").read_text(encoding="utf-8")
DRIVER_SCRIPT = (BASE / "race/assets/driver.js").read_text(encoding="utf-8")
User = get_user_model()


def with_app_header(request, page):
    styles = render_to_string("race/header_styles.html", request=request)
    header = render_to_string("race/app_header.html", request=request)
    return page.replace("</style>", styles + "</style>", 1).replace('<div id="app">', header + '<div id="app">', 1)


class SignIn(LoginView):
    template_name = "race/login.html"

    def post(self, request, *args, **kwargs):
        now = timezone.now()
        key = salted_hmac("sign-in", request.POST.get("username", "").casefold()[:150],
                          algorithm="sha256").hexdigest()
        window, _ = SignInWindow.objects.get_or_create(key=key)
        SignInWindow.objects.filter(key=key, started_at__lt=now-timedelta(minutes=2)).update(
            started_at=now, attempts=0
        )
        reserved = SignInWindow.objects.filter(key=key, attempts__lt=15).update(attempts=F("attempts")+1)
        if not reserved:
            return render(request, self.template_name, {
                "form": self.get_form(), "error": "Too many sign-in attempts. Try again in two minutes.",
            }, status=429)
        response = super().post(request, *args, **kwargs)
        if request.user.is_authenticated:
            window.delete()
        return response

    def get_success_url(self):
        if not self.get_redirect_url():
            home = driver_home_url(self.request.user)
            if home:
                return home
        return super().get_success_url()


def profile_for(user):
    return Profile.ensure(user)


def account_roles(user):
    return profile_for(user).role_values


def role_permissions(user):
    return profile_for(user).permissions()


def driver_membership(user):
    """The car this person drives, if any."""
    driving = Membership.objects.filter(user=user, roles__can_driver_area=True).order_by("pk")
    return off_replays(driving).first() or driving.first()


def off_replays(members):
    """Leave out copies made to replay a recording: they do not count as a second car for a driver."""
    return members.exclude(workspace__source=Workspace.Source.RECORDING)


def driver_home_url(user):
    """The driver area, for someone who only drives. Anyone who also edits or administers starts at the list."""
    if any((role.can_edit or role.can_admin) and not role.can_driver_area for role in profile_for(user).roles.all()):
        return ""
    member = driver_membership(user)
    return reverse("driver", args=[member.workspace_id]) if member else ""


def driver_weight_label(space, name):
    section = Section.objects.filter(workspace=space, key="portimao-248-ballast-v1").first()
    if section is None or not name:
        return ""
    try:
        saved = json.loads(section.value)
    except (json.JSONDecodeError, TypeError):
        return ""
    weights = saved.get("weights") if isinstance(saved, dict) else None
    if not isinstance(weights, dict):
        return ""
    raw = weights.get(name.strip())
    if raw is None:
        for key, value in weights.items():
            if str(key).strip() == name.strip():
                raw = value
                break
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    rounded = round(number, 1)
    text = str(int(rounded)) if rounded == int(rounded) else f"{rounded:.1f}"
    return text + " kg"


def greeting_for(person, name):
    profile = profile_for(person)
    visible = (name or profile.display_name or person.get_username()).strip()
    return {
        "welcome_name": visible,
        "initials": (visible[:1] or "?").upper(),
        "avatar_url": reverse("account_avatar", args=[person.pk]) if profile.avatar else "",
    }


class Access:
    """What one person may do on one car: their tasks there, plus an admin's role, which covers every car."""

    def __init__(self, workspace, profile, membership):
        self.workspace = workspace
        self.profile = profile
        held = {role.role: role for role in profile.roles.all() if role.can_admin}
        if membership:
            held.update((role.role, role) for role in membership.roles.all())
        self.roles = [role for role in Profile.Role.values if role in held]
        self.perms = RoleAccess.combined(held.values())
        self.membership = membership
        self.driver_name = membership.driver_name if membership else ""
        self.can_edit = self.perms.can_edit
        self.can_manage = self.perms.can_manage
        self.can_view_desk = self.perms.can_view_desk
        self.can_view_pit = self.perms.can_view_pit
        self.can_driver_area = self.perms.can_driver_area


def access(request, workspace_id):
    profile = profile_for(request.user)
    perms = profile.permissions()
    if perms.can_admin:
        space = get_object_or_404(Workspace, pk=workspace_id)
        member = Membership.objects.filter(user=request.user, workspace=space).first()
        return Access(space, profile, member)
    member = get_object_or_404(
        Membership.objects.select_related("workspace"), user=request.user, workspace_id=workspace_id
    )
    return Access(member.workspace, profile, member)


def can_create_workspace(user):
    return role_permissions(user).can_create


def can_manage_workspace(user, space):
    member = Membership.objects.filter(user=user, workspace=space).first()
    return Access(space, profile_for(user), member).can_manage


def workspace_from_post(request):
    try:
        return Workspace.objects.get(pk=request.POST.get("workspace"))
    except (Workspace.DoesNotExist, ValidationError, ValueError):
        return None


def sync_team_number(space, user):
    number = str(space.car_number)
    current = Section.objects.filter(workspace=space, key="portimao-team-number-v1").first()
    if current is None:
        Section.objects.create(workspace=space, key="portimao-team-number-v1", value=number, updated_by=user)
        return
    if current.value == number:
        return
    Section.objects.filter(pk=current.pk).update(
        value=number, updated_by=user, updated_at=timezone.now(), revision=F("revision") + 1,
    )


def roster_names(workspace):
    section = Section.objects.filter(workspace=workspace, key=PLAN_KEY).first()
    if not section:
        return []
    try:
        config = json.loads(section.value).get("config") or {}
    except (json.JSONDecodeError, AttributeError):
        return []
    names = []
    for part in str(config.get("drivers") or "").split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return names


def accounts_available_for(workspace, role):
    """Accounts with this role that can still take it on this car. They may already do something else there."""
    holding = Membership.objects.filter(roles__role=role)
    taken = holding.filter(workspace=workspace).values("user_id")
    available = User.objects.filter(profile__roles__role=role).exclude(pk__in=taken)
    if role == Profile.Role.DRIVER:  # A driver drives one car only.
        available = available.exclude(pk__in=off_replays(holding).values("user_id"))
    return (available.select_related("profile").order_by("username"))


def add_member(workspace, user, role, driver_name=""):
    if role == Profile.Role.DRIVER:
        return assign_driver(workspace, user, driver_name)
    Membership.join(workspace, user, [role])
    return ""


def assign_driver(workspace, user, driver_name):
    name = driver_name.strip()
    if not name:
        return "Enter the roster name."
    if len(name) > 80:
        return "Enter a roster name of at most 80 characters."
    with transaction.atomic():
        try:
            profile = Profile.objects.select_for_update().get(user=user)
        except Profile.DoesNotExist:
            return "Choose a driver account."
        if Profile.Role.DRIVER not in profile.role_values:
            return "Choose a driver account."
        list(Membership.objects.select_for_update().filter(user=user))
        driving = off_replays(Membership.objects.filter(user=user, roles__role=Profile.Role.DRIVER))
        if workspace.source != Workspace.Source.RECORDING and driving.exclude(workspace=workspace).exists():
            return "This driver already belongs to a workspace."
        if Membership.objects.filter(workspace=workspace, driver_name=name).exclude(user=user).exists():
            return "That roster name is already used on this car."
        Membership.join(workspace, user, [Profile.Role.DRIVER], driver_name=name)
    return ""


def set_account_roles(user, roles):
    with transaction.atomic():
        profile = profile_for(user)
        profile = Profile.objects.select_for_update().get(pk=profile.pk)
        # With another role as well, the person keeps the other cars in that role.
        if set(roles) == {Profile.Role.DRIVER} and off_replays(Membership.objects.filter(user=user)).count() > 1:
            return "A driver can belong to only one workspace. Remove the extra workspaces first."
        profile.set_roles(roles)
    return ""


def save_role_access(cleaned):
    role = cleaned["role"]
    if role not in Profile.Role.values:
        return "Choose a role."
    access = RoleAccess.for_role(role)
    if cleaned.get("apply_defaults"):
        access.apply_defaults()
    else:
        for field in RoleAccess.PERMISSION_FIELDS:
            setattr(access, field, bool(cleaned.get(field)))
    if role == Profile.Role.ADMIN and not access.can_admin:
        return "The Admin role must keep Admin access."
    if not access.can_admin and not RoleAccess.objects.filter(can_admin=True).exclude(pk=access.pk).exists():
        if not Profile.objects.filter(roles__role=Profile.Role.ADMIN).exists():
            return "Keep Admin access on at least one role."
    access.save(update_fields=list(RoleAccess.PERMISSION_FIELDS))
    return ""


def delete_account(actor, target):
    if target.pk == actor.pk:
        return "You cannot delete the account you are signed in with."
    if (Profile.Role.ADMIN in account_roles(target)
            and not Profile.objects.filter(roles__role=Profile.Role.ADMIN).exclude(user=target).exists()):
        return "Keep at least one admin."
    profile = Profile.objects.filter(user=target).first()
    if profile and profile.avatar:
        profile.avatar.delete(save=False)
    target.delete()
    return ""


def script_json(payload):
    return json.dumps(payload).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def workspaces(request):
    if request.method == "GET" and request.GET.get("list") != "1":
        home = driver_home_url(request.user)
        if home:
            return redirect(home)
    creating = can_create_workspace(request.user)
    action = request.POST.get("action", "create") if request.method == "POST" else ""
    form = WorkspaceForm(request.POST if action == "create" and creating else None)
    edit_form = WorkspaceForm()
    if action == "delete":
        space = workspace_from_post(request)
        if space is None:
            return HttpResponseBadRequest("Choose a workspace.")
        if not can_manage_workspace(request.user, space):
            return HttpResponseForbidden("You cannot delete this workspace.")
        with transaction.atomic():
            space = Workspace.objects.select_for_update().get(pk=space.pk)
            if TimingPlayback.objects.filter(recording__workspace=space).exists():
                return HttpResponseBadRequest("Delete this workspace's replay copies before deleting its recordings.")
            space.delete()
        flash(request, f"{space.name} deleted.")
        return redirect("workspaces")
    if action == "update":
        space = workspace_from_post(request)
        if space is None:
            return HttpResponseBadRequest("Choose a workspace.")
        if not can_manage_workspace(request.user, space):
            return HttpResponseForbidden("You cannot edit this workspace.")
        edit_form = WorkspaceForm(request.POST, instance=space)
        if edit_form.is_valid():
            with transaction.atomic():
                previous = Workspace.objects.select_for_update().get(pk=space.pk)
                active = TimingRecording.objects.select_for_update().filter(workspace=previous, stopped_at=None).first()
                if active and previous.source != edit_form.cleaned_data["source"]:
                    if previous.source not in AUTOMATIC:
                        return HttpResponseBadRequest("Stop the timing recording before changing its source.")
                    stop_recording(active, timezone.now(), SAVED)
                space = edit_form.save()
                sync_team_number(space, request.user)
            flash(request, f"{space.name} saved.")
            return redirect("workspaces")
    elif request.method == "POST":
        if not creating:
            return HttpResponseForbidden("Only an engineer can create a workspace.")
        if form.is_valid():
            with transaction.atomic():
                space = form.save()
                Membership.join(space, request.user, [
                    role.role for role in profile_for(request.user).roles.all() if role.can_create])
                Section.objects.create(workspace=space, key="portimao-team-number-v1",
                                       value=str(space.car_number), updated_by=request.user)
            return redirect("dashboard", workspace_id=space.pk)
    profile = profile_for(request.user)
    perms = profile.permissions()
    entries = []
    if perms.can_admin:
        own = {member.workspace_id: member for member in
               Membership.objects.filter(user=request.user).prefetch_related("roles")}
        spaces = Workspace.objects.select_related("telegram").order_by("name")
        for space in spaces:
            entries.append(workspace_entry(space, own.get(space.pk), profile))
    else:
        memberships = (Membership.objects.filter(user=request.user).select_related("workspace__telegram")
                       .prefetch_related("roles").order_by("workspace__name"))
        entries = [workspace_entry(member.workspace, member, profile) for member in memberships]
    empty = (
        "An engineer still has to attach you to a car."
        if perms.can_driver_area and not entries else "You have no workspaces yet."
    )
    return render(request, "race/workspaces.html", {
        "entries": entries, "form": form, "edit_form": edit_form, "can_create": creating, "empty_message": empty,
        "can_delete": any(entry["can_manage"] for entry in entries),
        "role_labels": profile.role_labels, "is_admin": perms.can_admin,
        "is_driver": perms.can_driver_area and not perms.can_edit,
        "is_guest": not perms.can_edit and not perms.can_driver_area and perms.can_view_desk,
    })


def driver_card(user, roster):
    row = account_row(user, [])
    return {**row, "roster": roster, "initials": (row["display_name"] or roster)[:1].upper()}


def attached_drivers(space):
    """The car's drivers for its card: photo or initial, account name, and roster name."""
    members = (Membership.objects.filter(workspace=space, roles__role=Profile.Role.DRIVER)
               .exclude(driver_name="").select_related("user__profile").order_by("driver_name"))
    return [driver_card(member.user, member.driver_name) for member in members]


def driver_photos(space):
    members = Membership.objects.filter(workspace=space).exclude(driver_name="").exclude(user__profile__avatar="")
    return {name.strip(): reverse("account_avatar", args=[user_id])
            for name, user_id in members.filter(user__profile__isnull=False).values_list("driver_name", "user_id")}


def workspace_entry(space, member, profile):
    gate = Access(space, profile, member)
    driver_name = gate.driver_name
    sees_drivers = gate.can_edit or gate.can_manage
    if sees_drivers:
        drivers = attached_drivers(space)
    elif gate.can_driver_area and driver_name:
        drivers = [driver_card(profile.user, driver_name)]
    else:
        drivers = []
    return {
        "workspace": space,
        "driver_name": driver_name,
        "drivers": drivers,
        "no_drivers": sees_drivers and not drivers,
        "desk_url": reverse("dashboard", args=[space.pk]),
        "telegram_url": space.telegram.subscribe_url if hasattr(space, "telegram") else "",
        "telegram_nudge": hasattr(space, "telegram") and space.telegram.nudges(profile.user),
        "show_desk": gate.can_view_desk,
        "show_pit": gate.can_view_pit,
        "can_edit": gate.can_edit,
        "can_manage": gate.can_manage,
    }


def workspace_sections(workspace_id):
    return {section.key: {
        "value": section.value, "revision": section.revision,
        "editor": section.updated_by.get_username() if section.updated_by else "",
    } for section in Section.objects.filter(workspace_id=workspace_id).exclude(key=CLOCK_KEY)
        .select_related("updated_by")}


def boot_payload(request, gate):
    space = gate.workspace
    driver_url = ""
    if gate.can_driver_area and gate.membership and gate.driver_name:
        driver_url = reverse("driver", args=[space.pk])
    admin_url = reverse("accounts") if gate.perms.can_admin else ""
    return dict(
        id=str(space.id), user=request.user.pk, roles=gate.roles, canEdit=gate.can_edit,
        name=space.name, epoch=space.started_at.isoformat(), driverUrl=driver_url, adminUrl=admin_url,
        boardUrl=reverse("board", args=[space.pk]) if gate.can_view_pit else "",
        messageUrl=reverse("telegram", args=[space.pk]) + "#message"
        if gate.can_manage and TelegramChannel.objects.filter(workspace=space).exists() else "",
        stateUrl=reverse("state", args=[space.pk]), timingUrl=reverse("timing", args=[space.pk]),
        csrf=get_token(request), sections=workspace_sections(space.pk),
        source=dict(mode=space.source, label=space.get_source_display()),
    )


@login_required
@never_cache
def dashboard(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_view_desk:
        raise Http404
    boot = boot_payload(request, gate)
    if gate.workspace.source == Workspace.Source.SHANGHAI:
        boot["source"]["viewer"] = "https://livetiming.getraceresults.com/demo#screen-results"
    if gate.workspace.source == Workspace.Source.PORTIMAO:
        boot["source"]["viewer"] = PORTIMAO_VIEWER
    if gate.can_manage and gate.workspace.source in {*RECORDABLE, Workspace.Source.RECORDING}:
        boot["source"]["recordingsUrl"] = reverse("recordings", args=[workspace_id])
        if gate.workspace.source in MANUAL:
            boot["source"]["recordUrl"] = reverse("recording", args=[workspace_id])
    if gate.can_edit and gate.workspace.source != Workspace.Source.SAMPLE:
        boot["source"]["clockUrl"] = reverse("race_clock", args=[workspace_id])
    script = f"<script>window.t3Workspace={script_json(boot)};\n{STORAGE_SCRIPT}</script>"
    page = with_app_header(request, paint_dashboard(DASHBOARD, gate.workspace.theme))
    head = render_to_string("race/site_head.html", request=request)
    title = f"<title>{escape(gate.workspace.name)} · Race strategy · T3 Racing</title>"
    return HttpResponse(re.sub("<title>.*?</title>", lambda _: head + script + title, page, count=1))


@login_required
@never_cache
def board(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_view_pit:
        raise Http404
    space = gate.workspace
    boot = dict(
        id=str(space.id), name=space.name, roles=gate.roles, canEdit=gate.can_edit, source=space.source,
        car=space.car_number,
        timingUrl=reverse("timing", args=[space.pk]), stateUrl=reverse("state", args=[space.pk]),
        dashboardUrl=reverse("dashboard", args=[space.pk]) if gate.can_view_desk else "",
        driverPhotos=driver_photos(space),
    )
    return render(request, "race/board.html", {
        "boot": script_json(boot), "proposal": PROPOSAL_SCRIPT, "board_script": BOARD_SCRIPT,
        "desk_url": boot["dashboardUrl"],
    })


@login_required
@never_cache
def driver(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_driver_area or not gate.membership:
        raise Http404
    name = gate.driver_name.strip()
    greeting = greeting_for(request.user, name)
    if not name:
        return render(request, "race/driver.html", {
            "space": gate.workspace, "waiting": True, "driver_name": "",
            "greeting": greeting, "driver_weight": "",
        })
    space = gate.workspace
    boot = dict(
        id=str(space.id), name=space.name, driverName=name, car=space.car_number, source=space.source,
        timingUrl=reverse("timing", args=[space.pk]),
        stateUrl=reverse("state", args=[space.pk]), dashboardUrl=reverse("dashboard", args=[space.pk]),
        sections=workspace_sections(space.pk),
    )
    return render(request, "race/driver.html", {
        "space": space, "waiting": False, "driver_name": name,
        "greeting": greeting, "driver_weight": driver_weight_label(space, name),
        "boot": script_json(boot), "proposal": PROPOSAL_SCRIPT, "driver_script": DRIVER_SCRIPT,
    })


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def state(request, workspace_id):
    gate = access(request, workspace_id)
    if request.method == "GET":
        return JsonResponse({"sections": workspace_sections(workspace_id),
                             "epoch": gate.workspace.started_at.isoformat()})
    if not gate.can_edit:
        return JsonResponse({"error": "Read-only access."}, status=403)
    try:
        body = json.loads(request.body)
        key, value, revision = body["key"], body["value"], body["revision"]
        if (key not in SHARED or not isinstance(value, str) or len(value) > 200_000
                or type(revision) is not int or revision < 0):
            raise ValueError
        if key.endswith("plan-v1") or key.endswith("overrides-v1") or key.endswith("ballast-v1"):
            if not isinstance(json.loads(value), dict):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid workspace data."}, status=400)
    if revision == 0:
        try:
            with transaction.atomic():
                Section.objects.create(workspace_id=workspace_id, key=key, value=value, updated_by=request.user)
            return JsonResponse({"revision": 1})
        except IntegrityError:
            pass
    elif Section.objects.filter(workspace_id=workspace_id, key=key, revision=revision).update(
        value=value, updated_by=request.user, updated_at=timezone.now(), revision=F("revision")+1
    ):
        return JsonResponse({"revision": revision+1})
    return JsonResponse({"error": "Another engineer saved this section first."}, status=409)


def feed_snapshot(space):
    """The timing as the feed gives it, before the workspace's race clock."""
    if space.source == Workspace.Source.SHANGHAI:
        return shanghai_snapshot()
    if space.source == Workspace.Source.PORTIMAO:
        return portimao_snapshot()
    if space.source == Workspace.Source.RECORDING:
        return recorded_snapshot(get_object_or_404(TimingPlayback, workspace=space))
    if space.source == Workspace.Source.REPLAY:
        return replay_snapshot(space)
    raise Http404


@login_required
@never_cache
def timing(request, workspace_id):
    gate = access(request, workspace_id)
    space = gate.workspace
    snapshot = feed_snapshot(space)
    data = with_clock(snapshot, space)
    if space.source in RECORDABLE:
        cover_for_worker(space, snapshot)
        if gate.can_view_desk:
            data = dict(data, recording=recording_status(space))
    return JsonResponse(data)


def posted_json(request):
    try:
        body = json.loads(request.body)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@login_required
@never_cache
@require_POST
def race_clock(request, workspace_id):
    """Set the remaining time, or give it back to the timing."""
    gate = access(request, workspace_id)
    if not gate.can_edit:
        return JsonResponse({"error": "Read-only access."}, status=403)
    body = posted_json(request)
    snapshot = feed_snapshot(gate.workspace)
    try:
        change_clock(gate.workspace, snapshot, body.get("action"), request.user, body.get("remaining"))
    except ClockError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse({"clock": with_clock(snapshot, gate.workspace)["clock"]})


def start_recording(workspace_id, name):
    with transaction.atomic():
        space = Workspace.objects.select_for_update().get(pk=workspace_id)
        if space.source not in MANUAL:
            raise Http404
        TimingRecording.objects.get_or_create(workspace=space, stopped_at=None, defaults={"name": name})


@login_required
@never_cache
@require_POST
def recording(request, workspace_id):
    """The desk's record button. It answers with the status that is now stored."""
    gate = access(request, workspace_id)
    if not gate.can_manage or gate.workspace.source not in MANUAL:
        raise Http404
    body = posted_json(request)
    if body.get("action") == "start":
        snapshot = feed_snapshot(gate.workspace)
        name = str(body.get("name") or "").strip() or recording_name(snapshot, timezone.now())
        if len(name) > 100:
            return JsonResponse({"error": "Enter a recording name up to 100 characters."}, status=400)
        start_recording(workspace_id, name)
        cover_for_worker(gate.workspace, snapshot)
    elif body.get("action") == "stop":
        with transaction.atomic():
            Workspace.objects.select_for_update().get(pk=workspace_id)
            active = TimingRecording.objects.select_for_update().filter(
                workspace=gate.workspace, pk=body.get("id"), stopped_at=None).first() if type(body.get("id")) is int else None
            if active:
                stop_recording(active, timezone.now(), SAVED)
    else:
        return JsonResponse({"error": "Choose a recording action."}, status=400)
    return JsonResponse({"recording": recording_status(gate.workspace)})


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def recordings(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_manage:
        raise Http404
    space = gate.workspace
    now = timezone.now()
    if space.source == Workspace.Source.RECORDING:
        playback = get_object_or_404(TimingPlayback.objects.select_related("recording"), workspace=space)
        last = playback.recording.frames.order_by("-offset").values_list("offset", flat=True).first() or 0
        if request.method == "POST":
            action = request.POST.get("action")
            if action not in {"play", "pause", "seek", "restart"}:
                return HttpResponseBadRequest("Choose a playback action.")
            with transaction.atomic():
                playback = TimingPlayback.objects.select_for_update().get(pk=playback.pk)
                offset = playback_offset(playback, last, now)
                if action == "seek":
                    try:
                        offset = int(request.POST.get("offset", ""))
                    except ValueError:
                        return HttpResponseBadRequest("Enter a replay position in seconds.")
                elif action == "restart" or (action == "play" and offset == last):
                    offset = 0
                try:
                    speed = int(request.POST.get("speed", playback.speed))
                except ValueError:
                    return HttpResponseBadRequest("Choose a valid playback speed.")
                if speed not in SPEEDS:
                    return HttpResponseBadRequest("Choose a valid playback speed.")
                playing = action in {"play", "restart"} or (action == "seek" and playback.playing_since)
                playback.offset = min(last, max(0, offset))
                playback.speed = speed
                playback.playing_since = now if playing and playback.offset < last else None
                playback.save(update_fields=["offset", "speed", "playing_since"])
            return redirect("recordings", workspace_id=workspace_id)
        offset = playback_offset(playback, last, now)
        return render(request, "race/recordings.html", {
            "space": space, "playback": playback, "offset": offset, "duration": last,
            "playing": bool(playback.playing_since) and offset < last, "speeds": SPEEDS,
        })

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "start":
            if space.source not in MANUAL:
                raise Http404
            name = request.POST.get("name", "").strip() or recording_name(feed_snapshot(space), now)
            if len(name) > 100:
                return HttpResponseBadRequest("Enter a recording name up to 100 characters.")
            start_recording(workspace_id, name)
        elif action in {"stop", "replay"}:
            with transaction.atomic():
                space = Workspace.objects.select_for_update().get(pk=workspace_id)
                try:
                    recording_id = int(request.POST.get("recording", ""))
                except ValueError:
                    return HttpResponseBadRequest("Choose a recording.")
                recording = get_object_or_404(TimingRecording.objects.select_for_update(), workspace=space,
                                              pk=recording_id)
                if action == "stop" and space.source in AUTOMATIC:
                    return HttpResponseBadRequest("Every session of this workspace is recorded automatically.")
                if action == "stop" and not recording.stopped_at:
                    stop_recording(recording, now, SAVED)
                elif action == "replay":
                    if not recording.stopped_at or not recording.frames.exists() or not gate.perms.can_create:
                        return HttpResponseBadRequest("A completed recording with timing data is required.")
                    replay = create_playback(recording, request.user)
                    return redirect("recordings", workspace_id=replay.pk)
        else:
            return HttpResponseBadRequest("Choose a recording action.")
        return redirect("recordings", workspace_id=workspace_id)

    entries = TimingRecording.objects.filter(workspace=space).order_by("-started_at")
    active = entries.filter(stopped_at=None).first()
    return render(request, "race/recordings.html", {
        "space": space, "entries": entries, "active": active,
        "worker_stale": active and (active.worker_at or active.started_at) < now - STALE,
        "proposal": PROPOSAL_SCRIPT, "recordings_script": RECORDINGS_SCRIPT,
        "recordable": space.source in RECORDABLE, "automatic": space.source in AUTOMATIC, "can_create": gate.perms.can_create,
        "viewer": PORTIMAO_VIEWER if space.source == Workspace.Source.PORTIMAO else None,
    })


@login_required
@never_cache
def recording_summary(request, workspace_id, recording_id):
    """What the Recordings page needs to list one session's stints."""
    gate = access(request, workspace_id)
    if not gate.can_manage:
        raise Http404
    data = summary_data(get_object_or_404(TimingRecording, workspace=gate.workspace, pk=recording_id))
    if data is None:
        raise Http404
    return JsonResponse(data)


@login_required
@require_POST
def restart(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_manage or gate.workspace.source != Workspace.Source.REPLAY:
        raise Http404
    Workspace.objects.filter(pk=workspace_id).update(started_at=timezone.now())
    return redirect("dashboard", workspace_id=workspace_id)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def telegram(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_manage:
        raise Http404
    space = gate.workspace
    channel = TelegramChannel.objects.filter(workspace=space).first()
    drivers = workspace_drivers(space)
    if request.method == "POST" and channel and "remind" in request.POST:
        return send_reminder(request, channel, drivers)
    names = [person_name(user) for user in drivers]
    message_form = TeamMessageForm(request.POST or None, initial={"nonce": get_random_string(24)}, drivers=[
        # Two drivers with the same name are told apart by their account.
        (user.pk, f"{name} ({user.get_username()})" if names.count(name) > 1 else name)
        for user, name in zip(drivers, names)
    ])
    if request.method == "POST" and channel is None:
        return redirect("telegram", workspace_id=space.pk)
    if message_form.is_valid():
        values = message_form.cleaned_data
        one = next((user for user in drivers if str(user.pk) == values["to"]), None)
        asked = [one] if one else drivers if values["to"] == "all" else []
        row = queue_team_message(
            channel, values["text"], person_name(request.user), values["nonce"],
            drivers=asked, driver_url=request.build_absolute_uri(reverse("driver", args=[space.pk])),
            only=person_name(one) if one else "", ask=values["ask"],
        )
        return redirect(f"{reverse('telegram', args=[space.pk])}?sent={row.pk}")
    sent = request.GET.get("sent", "")
    return render(request, "race/telegram.html", {
        "space": space, "channel": channel, "message_form": message_form,
        "has_drivers": bool(drivers),
        "sent": channel.deliveries.filter(pk=sent).first() if channel and sent.isdecimal() and len(sent) < 19 else None,
        "requests": acknowledgement_rows(channel, drivers) if channel else [],
    })


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def telegram_settings(request, workspace_id):
    """The channel form shown in the dialog on the workspace list."""
    gate = access(request, workspace_id)
    if not gate.can_manage:
        raise Http404
    space = gate.workspace
    channel = TelegramChannel.objects.filter(workspace=space).first()
    action = request.POST.get("action") if request.method == "POST" else None
    if action not in (None, "save", "test", "disconnect"):
        return HttpResponseBadRequest("Choose an action.")
    form = TelegramChannelForm(request.POST) if action == "save" else None
    saved = False
    if action == "disconnect" and channel:
        channel.delete()
        channel = None
    elif action == "test" and channel:
        queue_test(channel)
    elif action == "save" and form.is_valid():
        previous = channel.chat_id if channel else ""
        channel = save_channel(space, channel, form.cleaned_data)
        if channel.chat_id != previous:
            queue_test(channel)
        form, saved = None, True
    if form is None:
        form = TelegramChannelForm(initial={
            "channel": channel.chat_id, "invite_url": channel.invite_url,
            "scope": channel.scope, "language": channel.language, "enabled": channel.enabled,
        } if channel else None)
    return render(request, "race/telegram_settings.html", {
        "space": space, "channel": channel, "form": form, "saved": saved,
        "subscribe_url": channel.subscribe_url if channel else "",
        "bot": TelegramBot.objects.values_list("username", flat=True).first(),
        "found": [] if channel else free_channels(),
        "test": latest_test(channel) if channel else None,
    })


def free_channels():
    """Channels the bot can post in that no workspace uses yet."""
    used = set(TelegramChannel.objects.values_list("chat_id", flat=True))
    return [item for item in TelegramFoundChannel.objects.order_by("-id")
            if item.chat_id not in used and item.value not in used]


def save_channel(space, channel, values):
    defaults = {"chat_id": values["channel"], "invite_url": values["invite_url"],
                "scope": values["scope"], "enabled": values["enabled"]}
    if values["language"]:
        defaults["language"] = values["language"]
    if channel and (channel.chat_id != values["channel"] or channel.enabled != values["enabled"]):
        # A different, paused or resumed channel drops its queue and later starts from that moment.
        defaults.update(baseline_session="", last_error="")
        channel.deliveries.filter(status=TelegramDelivery.Status.PENDING).update(
            status=TelegramDelivery.Status.SKIPPED)
    moved = channel is not None and channel.chat_id != values["channel"]
    channel = TelegramChannel.objects.update_or_create(workspace=space, defaults=defaults)[0]
    if moved:
        channel.opened_by.clear()  # Nobody has opened the new channel yet.
    return channel


@login_required
@require_POST
def telegram_opened(request, workspace_id):
    """Remember that this person used the Telegram button, so it stops blinking."""
    channel = get_object_or_404(TelegramChannel, workspace=access(request, workspace_id).workspace)
    channel.opened_by.add(request.user)
    return HttpResponse(status=204)


def person_name(user):
    return profile_for(user).display_name or user.get_username()


def workspace_drivers(space):
    return list(User.objects.filter(membership__workspace=space, membership__roles__can_driver_area=True)
                .distinct().select_related("profile").order_by("username"))


def send_reminder(request, channel, drivers):
    """Send a message again for the drivers still on the car who have not acknowledged it."""
    pk, _, number = request.POST["remind"].partition(":")
    if not all(value.isdecimal() and len(value) < 19 for value in (pk, number)):
        return HttpResponseBadRequest("Choose a message.")
    delivery = get_object_or_404(channel.deliveries, pk=pk)
    waiting = set(delivery.acknowledgements.filter(acknowledged_at=None).values_list("user_id", flat=True))
    names = [person_name(user) for user in drivers if user.pk in waiting]
    if names:
        queue_reminder(channel, delivery, names, int(number))
    return redirect(reverse("telegram", args=[channel.workspace_id]) + "#activity")


def acknowledgement_rows(channel, drivers):
    """The latest team messages that asked drivers to confirm, with who has and who has not."""
    asked = (channel.deliveries.filter(acknowledgements__isnull=False).distinct()
             .prefetch_related("acknowledgements__user__profile").order_by("-id")[:5])
    on_car = {user.pk for user in drivers}
    rows = []
    for delivery in asked:
        sent = list(reminders(delivery))
        answers = sorted(delivery.acknowledgements.all(), key=lambda item: item.user.get_username())
        waiting = any(item.acknowledged_at is None and item.user_id in on_car for item in answers)
        rows.append({
            "remind": f"{delivery.pk}:{len(sent)}" if waiting else "",
            "reminders": len(sent), "reminder": sent[-1] if sent else None,
            "text": delivery.text, "status": delivery.get_status_display(), "created_at": delivery.created_at,
            "people": [{"name": person_name(item.user), "at": item.acknowledged_at} for item in answers],
            "done": sum(item.acknowledged_at is not None for item in answers), "total": len(answers),
        })
    return rows


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def driver_notices(request, workspace_id):
    """The signed-in driver's open requests. A post confirms one of them."""
    gate = access(request, workspace_id)
    if not gate.can_driver_area or not gate.membership:
        raise Http404
    own = Acknowledgement.objects.filter(user=request.user, delivery__channel__workspace=gate.workspace)
    if request.method == "POST":
        try:
            chosen = own.filter(pk=int(request.POST.get("id", "")))
        except ValueError:
            return HttpResponseBadRequest("Choose a message.")
        if not chosen.exists():
            raise Http404
        chosen.filter(acknowledged_at=None).update(acknowledged_at=timezone.now())
    return JsonResponse({"notices": [
        {"id": item.pk, "text": team_text(item.delivery), "at": item.delivery.created_at.isoformat(),
         "reminded": [row.created_at.isoformat() for row in reminders(item.delivery)][-1:]}
        for item in own.filter(acknowledged_at=None).select_related("delivery").order_by("-id")
    ]})


def invite_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def invite(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_manage:
        raise Http404
    form = InvitationForm(request.POST if request.method == "POST" else None)
    link = None
    if request.method == "POST" and form.is_valid():
        token = secrets.token_urlsafe(32)
        with transaction.atomic():
            invitation = Invitation.objects.create(workspace=gate.workspace, digest=invite_digest(token),
                                                   expires_at=timezone.now()+timedelta(days=2))
            invitation.roles.set(RoleAccess.for_roles(form.cleaned_data["roles"]))
        link = request.build_absolute_uri(reverse("accept", args=[token]))
    return render(request, "race/invite.html", {"form": form, "link": link, "space": gate.workspace,
                                                "for_driver": bool(link) and Profile.Role.DRIVER in form.cleaned_data["roles"]})


def open_invitation(token):
    if len(token) != 43:
        raise Http404
    return get_object_or_404(Invitation.objects.select_related("workspace"),
                             digest=invite_digest(token), claimed_at=None, expires_at__gt=timezone.now())


def invite_tasks(invitation, user=None):
    """The roles an invite gives on its car. Driving is left out: an engineer adds that with a roster name.

    An existing account never gains a role from an invite. With none of the invited ones, it joins with its own.
    """
    invited = invitation.role_values - {Profile.Role.DRIVER}
    if user is None or not invited:
        return invited
    own = account_roles(user) - {Profile.Role.DRIVER}
    return invited & own or own


def invite_block(request, invitation):
    if not request.user.is_authenticated:
        return ""
    if not invite_tasks(invitation):
        return "This invite creates a new driver account. Sign out to use it."
    if not invite_tasks(invitation, request.user):
        return "A driver is attached to a car by an engineer. This invite will not change your account."
    return ""


@never_cache
@require_http_methods(["GET", "POST"])
def accept(request, token):
    invitation = open_invitation(token)
    blocked = invite_block(request, invitation)
    signed_in = request.user.is_authenticated
    tasks = invite_tasks(invitation, request.user if signed_in else None)
    form = None if signed_in or blocked else UserCreationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and not blocked and (signed_in or form.is_valid()):
        with transaction.atomic():
            now = timezone.now()
            if not Invitation.objects.filter(pk=invitation.pk, claimed_at=None, expires_at__gt=now).update(claimed_at=now):
                raise Http404
            if signed_in:
                user = request.user
            else:
                user = form.save()
                Profile.ensure(user, *invitation.role_values)
            if tasks:
                Membership.join(invitation.workspace, user, tasks)
        if not signed_in:
            login(request, user)
        if not tasks:
            return redirect("workspaces")
        return redirect("dashboard", workspace_id=invitation.workspace_id)
    return render(request, "race/accept.html", {
        "invitation": invitation, "form": form, "blocked": blocked, "theme": invitation.workspace.theme,
        "joins": [label for value, label in Profile.Role.choices if value in tasks],
        "for_driver": not signed_in and Profile.Role.DRIVER in invitation.role_values,
    })


def member_add_form(request, space, role, action_name):
    available = accounts_available_for(space, role)
    posting = request.method == "POST" and request.POST.get("action") == action_name
    if role == Profile.Role.DRIVER:
        form = AddDriverForm(request.POST if posting else None)
        form.fields["driver_name"].widget.attrs["list"] = "roster-names"
    else:
        form = AddByRoleForm(request.POST if posting else None, role=role)
    form.fields["user"].queryset = available
    form.fields["user"].label = {
        Profile.Role.ENGINEER: "Engineer account",
        Profile.Role.DRIVER: "Driver account",
        Profile.Role.GUEST: "Guest account",
    }.get(role, "Account")
    return form, available


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def members(request, workspace_id):
    gate = access(request, workspace_id)
    if not gate.can_manage:
        raise Http404
    space = gate.workspace
    add_actions = {"add-engineer": Profile.Role.ENGINEER, "add-driver": Profile.Role.DRIVER,
                   "add-guest": Profile.Role.GUEST}
    add_forms = {name: member_add_form(request, space, role, name) for name, role in add_actions.items()}
    notice = ""
    if request.method == "POST":
        action = request.POST.get("action")
        if action in add_actions and add_forms[action][0].is_valid():
            values = add_forms[action][0].cleaned_data
            notice = add_member(space, values["user"], add_actions[action], values.get("driver_name", ""))
            if not notice:
                flash(request, f"{values['user']} added to {space.name}.")
                return redirect("members", workspace_id=space.pk)
        elif action == "rename":
            member = get_object_or_404(Membership, pk=request.POST.get("membership"), workspace=space)
            notice = assign_driver(space, member.user, request.POST.get("driver_name", ""))
            if not notice:
                flash(request, "Roster name saved.")
                return redirect("members", workspace_id=space.pk)
        elif action == "remove":
            member = get_object_or_404(
                Membership.objects.select_related("user__profile"), pk=request.POST.get("membership"), workspace=space
            )
            tasks = member.role_values
            chosen = request.POST.get("role")
            if not tasks & set(add_actions.values()) or (chosen and chosen not in tasks & set(add_actions.values())):
                raise Http404
            if chosen and len(tasks) > 1:
                member.set_roles(tasks - {chosen})
                flash(request, f"{member.user} is still on {space.name} with another role.")
            else:
                member.delete()
                flash(request, f"{member.user} removed from {space.name}.")
            return redirect("members", workspace_id=space.pk)
    roster = roster_names(space)
    people = list(
        Membership.objects.filter(workspace=space).select_related("user__profile")
        .prefetch_related("roles").order_by("user__username")
    )
    groups = [
        {
            "key": "engineers", "role": Profile.Role.ENGINEER, "title": "Engineers", "icon": "engineer",
            "blurb": "Edit strategy and manage this car.",
            "action": "add-engineer", "button": "Add engineer",
            "empty_add": "No free engineer accounts. Invite an engineer, or create one in Admin.",
        },
        {
            "key": "drivers", "role": Profile.Role.DRIVER, "title": "Drivers", "icon": "driver",
            "blurb": "One car only. Needs a roster name for the driver area.",
            "action": "add-driver", "button": "Add driver",
            "empty_add": "No free driver accounts. Invite a driver, or give an account the Driver role in Admin. Then attach them here with a roster name.",
            "needs_roster": True,
        },
        {
            "key": "guests", "role": Profile.Role.GUEST, "title": "Guests", "icon": "guest",
            "blurb": "View the desk and Pit TV. Cannot edit.",
            "action": "add-guest", "button": "Add guest",
            "empty_add": "No free guest accounts. Invite a guest, or create one in Admin.",
        },
    ]
    for group in groups:
        group["form"], available = add_forms[group["action"]]
        group["can_add"] = available.exists()
        # The same person is listed once for each thing they do on this car.
        group["people"] = [{
            "pk": person.pk, "user": person.user, "driver_name": person.driver_name,
            "card": account_row(person.user, []),
            "others": [role.get_role_display() for role in person.held() if role.role != group["role"]],
        } for person in people if group["role"] in person.role_values]
    return render(request, "race/members.html", {
        "space": space, "notice": notice, "roster": roster, "groups": groups,
    })


ADMIN_GOALS = {
    "users": "Users",
    "access": "Access",
    "passwords": "Passwords",
    "memberships": "Memberships",
    "telegram": "Telegram",
}

PERMISSION_LABELS = (
    ("can_edit", "Edit strategy"),
    ("can_manage", "Manage car"),
    ("can_create", "Create workspace"),
    ("can_view_desk", "View desk"),
    ("can_view_pit", "Pit TV"),
    ("can_driver_area", "Driver area"),
    ("can_admin", "Admin"),
)
ACCOUNT_SCREENS = {"add", "details"}


def save_account_details(user, cleaned):
    profile = profile_for(user)
    profile.display_name = cleaned["display_name"]
    user.email = cleaned["email"]
    user.save(update_fields=["email"])
    avatar = cleaned.get("avatar")
    if avatar:
        if profile.avatar:
            profile.avatar.delete(save=False)
        profile.avatar.save(f"{user.pk}.png", avatar, save=False)
    elif cleaned.get("clear_avatar") and profile.avatar:
        profile.avatar.delete(save=False)
    profile.save()


def details_form_for(user):
    profile = profile_for(user)
    return AccountDetailsForm(initial={
        "display_name": profile.display_name, "email": user.email, "roles": list(profile.role_values)})


def account_row(person, memberships):
    profile = profile_for(person)
    visible_name = profile.display_name.strip()
    return {
        "user": person, "role_labels": profile.role_labels,
        "memberships": memberships, "display_name": visible_name,
        "initials": (visible_name or person.get_username())[:1].upper(),
        "avatar_url": reverse("account_avatar", args=[person.pk]) if profile.avatar else "",
    }


def role_access_rows():
    RoleAccess.ensure_all()
    rows = []
    for value, role_label in Profile.Role.choices:
        access = RoleAccess.for_role(value)
        values = access.permission_values()
        rows.append({
            "role": value, "role_label": role_label,
            "permissions": [
                {"key": key, "label": perm_label, "on": values[key]}
                for key, perm_label in PERMISSION_LABELS
            ],
            **values,
        })
    return rows


def save_bot_token(data):
    """Keep the token if Telegram accepts it. Returns what went wrong, without the token."""
    form = BotTokenForm(data)
    if not form.is_valid():
        return form_notice(form)
    try:
        save_token(form.cleaned_data["bot_token"])
    except TelegramError as error:
        if str(error).startswith(("Telegram 401", "Telegram 404")):
            return "Telegram did not accept this token. Copy it again from @BotFather."
        return "Telegram could not check the token. Try again in a moment."
    return ""


def accounts_target(goal):
    if goal not in ADMIN_GOALS or goal == "users":
        return redirect("accounts")
    return redirect(f"{reverse('accounts')}?goal={goal}")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def accounts(request):
    if not role_permissions(request.user).can_admin:
        raise Http404
    notice = ""
    create_form = CreateAccountForm()
    details_form = None
    selected = None
    goal = "users"
    if request.method == "POST":
        action = request.POST.get("action", "")
        goal = request.POST.get("goal") or {
            "create": "add", "access": "access", "password": "passwords",
            "save-bot": "telegram", "remove-bot": "telegram", "detach": "memberships", "delete": "delete", "details": "details",
        }.get(action, "users")
        if goal == "new":
            goal = "add"
        if goal not in ADMIN_GOALS and goal not in ACCOUNT_SCREENS:
            goal = "users"
        if action == "details":
            selected = get_object_or_404(User, pk=request.POST.get("user"))
            details_form = AccountDetailsForm(request.POST, request.FILES)
            if details_form.is_valid():
                roles = details_form.cleaned_data["roles"]
                if selected.pk == request.user.pk and Profile.Role.ADMIN not in roles:
                    notice = "Keep your own account as admin so you can still open this panel."
                else:
                    notice = set_account_roles(selected, roles)
                if not notice:
                    save_account_details(selected, details_form.cleaned_data)
                    flash(request, "Details saved.")
                    return redirect(f"{reverse('accounts')}?goal=details&user={selected.pk}")
            else:
                notice = form_notice(details_form)
        elif action == "create":
            create_form = CreateAccountForm(request.POST)
            goal = "add"
            if create_form.is_valid():
                flash(request, f"Account {create_form.save()} created.")
                return accounts_target("users")
        elif action == "access":
            form = RoleAccessForm(request.POST)
            if form.is_valid():
                notice = save_role_access(form.cleaned_data)
                if not notice:
                    flash(request, f"Access saved for {Profile.Role(form.cleaned_data['role']).label.lower()}.")
                    return accounts_target("access")
            else:
                notice = form_notice(form)
        elif action == "password":
            form = AdminPasswordForm(request.POST)
            form.fields["user"].queryset = User.objects.all()
            if form.is_valid():
                target = form.cleaned_data["user"]
                target.set_password(form.cleaned_data["password1"])
                target.save(update_fields=["password"])
                flash(request, f"New password set for {target}.")
                return accounts_target("passwords")
            notice = form_notice(form)
        elif action == "save-bot":
            notice = save_bot_token(request.POST)
            if not notice:
                flash(request, "Bot token saved.")
                return accounts_target("telegram")
        elif action == "remove-bot":
            TelegramBot.objects.filter(pk=1).update(sealed_token="", username="")
            flash(request, "Bot token removed.")
            return accounts_target("telegram")
        elif action == "detach":
            member = get_object_or_404(Membership.objects.select_related("user", "workspace"), pk=request.POST.get("membership"))
            member.delete()
            flash(request, f"{member.user} removed from {member.workspace.name}.")
            return accounts_target("memberships")
        elif action == "delete":
            selected = get_object_or_404(User, pk=request.POST.get("user"))
            name = selected.get_username()
            notice = delete_account(request.user, selected)
            if not notice:
                flash(request, f"Account {name} deleted.")
                return accounts_target("users")
            goal = "details"
            details_form = details_form_for(selected)
    else:
        goal = request.GET.get("goal", "users")
        if goal == "new" or request.GET.get("add") == "1":
            goal = "add"
        if goal == "details" and not request.GET.get("user"):
            return redirect("accounts")
        if goal not in ADMIN_GOALS and goal not in ACCOUNT_SCREENS:
            goal = "users"
        if goal == "details" and request.GET.get("user"):
            selected = get_object_or_404(User, pk=request.GET.get("user"))
            details_form = details_form_for(selected)
    grouped = {}
    for member in Membership.objects.select_related("workspace").prefetch_related("roles").order_by("workspace__name"):
        grouped.setdefault(member.user_id, []).append(member)
    rows = [account_row(person, grouped.get(person.pk, [])) for person in User.objects.order_by("username")]
    selected_row = account_row(selected, grouped.get(selected.pk, [])) if selected else None
    return render(request, "race/accounts.html", {
        "rows": rows, "notice": notice, "create_form": create_form, "roles": Profile.Role.choices,
        "goal": goal, "nav_goal": "users" if goal in ACCOUNT_SCREENS else goal,
        "goals": ADMIN_GOALS.items(),
        "has_memberships": any(row["memberships"] for row in rows),
        "details_form": details_form, "selected": selected_row,
        "permission_labels": PERMISSION_LABELS,
        "bot": TelegramBot.objects.filter(pk=1).first() if goal == "telegram" else None,
        "bot_ready": goal == "telegram" and bool(saved_token()),
        "bot_form": BotTokenForm(),
        "access_rows": role_access_rows() if goal == "access" else [],
    })


@login_required
@never_cache
@require_http_methods(["GET"])
def account_avatar(request, user_id):
    profile = get_object_or_404(Profile, user_id=user_id)
    if not profile.avatar:
        raise Http404
    try:
        opened = profile.avatar.open("rb")
    except OSError:
        raise Http404
    return FileResponse(opened, content_type="image/png")


@require_http_methods(["GET"])
def brand_logo(request):
    logo = BASE / "race" / "assets" / "logo.png"
    if not logo.is_file():
        raise Http404
    response = FileResponse(logo.open("rb"), content_type="image/png")
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_http_methods(["GET", "HEAD"])
def site_icon(request, name):
    """One of the icons listed in urls.py. They are public, for browser tabs and link previews."""
    kind = "image/x-icon" if name.endswith(".ico") else "image/png"
    response = FileResponse((BASE / "race" / "assets" / name).open("rb"), content_type=kind)
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_http_methods(["GET", "HEAD"])
def site_manifest(request):
    """What a phone uses when someone adds the app to the home screen."""
    response = JsonResponse({
        "name": "T3 Racing", "short_name": "T3 Racing", "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#07161d", "theme_color": "#0d2834",
        "icons": [{"src": f"/icon-{size}.png", "sizes": f"{size}x{size}", "type": "image/png", "purpose": "any maskable"}
                  for size in (192, 512)],
    }, content_type="application/manifest+json")
    response["Cache-Control"] = "public, max-age=86400"
    return response


def flash(request, text):
    """One confirmation for the next page that extends race/base.html."""
    request.session["flash"] = text


def form_notice(form):
    messages = []
    for errors in form.errors.values():
        messages.extend(str(error) for error in errors)
    return " ".join(messages)


def health(request):
    return HttpResponse("ok", content_type="text/plain")
