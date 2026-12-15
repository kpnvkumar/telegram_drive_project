from django.http import JsonResponse
from django.urls import include, path
from django.views.generic import RedirectView

from dashboard.views import (
    admin_view,
    generate_api_key_view,
    revoke_api_key_view,
    shared_download_view,
    shared_file_view,
)

def health_view(request):
    return JsonResponse({"ok": True})


urlpatterns = [
    path("health/", health_view, name="health"),
    # Home -> file list (which itself redirects anonymous users to login).
    path("", RedirectView.as_view(pattern_name="files:list", permanent=False), name="home"),

    # Canonical namespaces.
    path("auth/", include(("accounts.urls", "accounts"), namespace="accounts")),
    path("files/", include(("dashboard.urls", "files"), namespace="files")),
    path("api/v1/", include("dashboard.api_urls")),

    # Public share links.
    path("s/<str:token>/", shared_file_view, name="shared_file"),
    path("s/<str:token>/download/", shared_download_view, name="shared_download"),

    # Settings and admin.
    path("settings/api-key/generate/", generate_api_key_view, name="generate_api_key"),
    path("settings/api-key/revoke/", revoke_api_key_view, name="revoke_api_key"),
    path("manage/", admin_view, name="admin_drive"),

    # Legacy root-level URLs -> permanent redirects to the canonical ones.
    path("signup/", RedirectView.as_view(pattern_name="accounts:signup", permanent=True)),
    path("login/", RedirectView.as_view(pattern_name="accounts:login", permanent=True)),
    path("otp/", RedirectView.as_view(pattern_name="accounts:otp", permanent=True)),
    path("resend_otp/", RedirectView.as_view(pattern_name="accounts:resend_otp", permanent=True)),
    path("logout/", RedirectView.as_view(pattern_name="accounts:logout", permanent=True)),
    path("forgot-password/", RedirectView.as_view(pattern_name="accounts:forgot_password", permanent=True)),
    path("reset-password/", RedirectView.as_view(pattern_name="accounts:password_reset", permanent=True)),
    path("upload/", RedirectView.as_view(pattern_name="files:upload", permanent=True)),
    path("preview/<int:message_id>/", RedirectView.as_view(pattern_name="files:preview", permanent=True)),
    path("download/<int:message_id>/", RedirectView.as_view(pattern_name="files:download", permanent=True)),
    path("delete/<int:message_id>/", RedirectView.as_view(pattern_name="files:delete", permanent=True)),
    path("api-key/generate/", RedirectView.as_view(pattern_name="generate_api_key", permanent=True)),
    path("api-key/revoke/", RedirectView.as_view(pattern_name="revoke_api_key", permanent=True)),
    path("admin-drive/", RedirectView.as_view(pattern_name="admin_drive", permanent=True)),
    path("api/files/", RedirectView.as_view(pattern_name="api_files", permanent=True)),
    path("api/files/<int:message_id>/download/", RedirectView.as_view(pattern_name="api_file_download", permanent=True)),
    path("api/files/<int:message_id>/preview/", RedirectView.as_view(pattern_name="api_file_preview", permanent=True)),
    path("api/files/<int:message_id>/delete/", RedirectView.as_view(pattern_name="api_file_delete", permanent=True)),
    path("api/files/<int:message_id>/copy/", RedirectView.as_view(pattern_name="api_file_copy", permanent=True)),
]
