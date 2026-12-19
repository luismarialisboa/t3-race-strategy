from django.contrib.auth.views import LogoutView
from django.urls import path
from django.views.decorators.cache import never_cache
from . import language, views

urlpatterns = [
    path("", views.workspaces, name="workspaces"),
    path("login/", never_cache(views.SignIn.as_view()), name="login"),
    path("logo.png", views.brand_logo, name="logo"),
    path("favicon.ico", views.site_icon, {"name": "favicon.ico"}, name="favicon"),
    path("apple-touch-icon.png", views.site_icon, {"name": "apple-touch-icon.png"}),
    path("icon-192.png", views.site_icon, {"name": "icon-192.png"}),
    path("icon-512.png", views.site_icon, {"name": "icon-512.png"}),
    path("site.webmanifest", views.site_manifest, name="manifest"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("language/", language.set_language, name="set_language"),
    path("language/pt.js", language.language_script, name="language_script"),
    path("health/", views.health, name="health"),
    path("workspaces/<uuid:workspace_id>/", views.dashboard, name="dashboard"),
    path("workspaces/<uuid:workspace_id>/board/", views.board, name="board"),
    path("workspaces/<uuid:workspace_id>/driver/", views.driver, name="driver"),
    path("workspaces/<uuid:workspace_id>/driver/notices/", views.driver_notices, name="driver_notices"),
    path("workspaces/<uuid:workspace_id>/members/", views.members, name="members"),
    path("accounts/", views.accounts, name="accounts"),
    path("accounts/<int:user_id>/avatar/", views.account_avatar, name="account_avatar"),
    path("workspaces/<uuid:workspace_id>/state/", views.state, name="state"),
    path("workspaces/<uuid:workspace_id>/timing/", views.timing, name="timing"),
    path("workspaces/<uuid:workspace_id>/clock/", views.race_clock, name="race_clock"),
    path("workspaces/<uuid:workspace_id>/recording/", views.recording, name="recording"),
    path("workspaces/<uuid:workspace_id>/recordings/", views.recordings, name="recordings"),
    path("workspaces/<uuid:workspace_id>/recordings/<int:recording_id>/summary/", views.recording_summary,
         name="recording_summary"),
    path("workspaces/<uuid:workspace_id>/restart/", views.restart, name="restart"),
    path("workspaces/<uuid:workspace_id>/invite/", views.invite, name="invite"),
    path("workspaces/<uuid:workspace_id>/telegram/", views.telegram, name="telegram"),
    path("workspaces/<uuid:workspace_id>/telegram/settings/", views.telegram_settings, name="telegram_settings"),
    path("workspaces/<uuid:workspace_id>/telegram/opened/", views.telegram_opened, name="telegram_opened"),
    path("join/<str:token>/", views.accept, name="accept"),
]
