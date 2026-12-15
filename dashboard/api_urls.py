from django.urls import path
from .api_views import (
    api_file_copy_view,
    api_file_delete_view,
    api_file_download_view,
    api_file_preview_view,
    api_files_view,
)

urlpatterns = [
    path("files/", api_files_view, name="api_files"),
    path("files/<int:message_id>/download/", api_file_download_view, name="api_file_download"),
    path("files/<int:message_id>/preview/", api_file_preview_view, name="api_file_preview"),
    path("files/<int:message_id>/delete/", api_file_delete_view, name="api_file_delete"),
    path("files/<int:message_id>/copy/", api_file_copy_view, name="api_file_copy"),
]
