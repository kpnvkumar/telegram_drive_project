from django.urls import path
from .views import (
    bulk_delete_view,
    bulk_download_view,
    bulk_meta_view,
    dashboard_view,
    delete_view,
    download_file_view,
    download_view,
    locker_view,
    raw_file_view,
    file_meta_view,
    own_encryption_key_view,
    preview_view,
    upload_view,
)

urlpatterns = [
    path("", dashboard_view, name="list"),
    path("locker/", locker_view, name="locker"),
    path("upload/", upload_view, name="upload"),
    path("bulk-delete/", bulk_delete_view, name="bulk_delete"),
    path("bulk-download/", bulk_download_view, name="bulk_download"),
    path("bulk-meta/", bulk_meta_view, name="bulk_meta"),
    path("encryption-key/", own_encryption_key_view, name="own_encryption_key"),
    path("<int:message_id>/preview/", preview_view, name="preview"),
    path("<int:message_id>/download/", download_view, name="download"),
    path("<int:message_id>/download-file/", download_file_view, name="download_file"),
    path("<int:message_id>/raw/", raw_file_view, name="raw"),
    path("<int:message_id>/delete/", delete_view, name="delete"),
    path("<int:message_id>/meta/", file_meta_view, name="meta"),
]
