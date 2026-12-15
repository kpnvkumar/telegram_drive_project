import hashlib
from datetime import datetime, timezone
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class ApiTests(TestCase):
    def setUp(self):
        self.user = {
            "_id": "user-id",
            "email": "user@example.com",
            "api_key_hash": hashlib.sha256(b"test-key").hexdigest(),
            "phone_channel": {"type": "phone_channel", "id": 123, "access_hash": 456},
        }
        patcher = patch("dashboard.api_views.users_collection")
        self.users = patcher.start()
        self.addCleanup(patcher.stop)
        self.users.find_one.return_value = self.user
        self.entry = {
            "id": 9, "name": "note.txt", "size": 5,
            "date": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "mime_type": "text/plain", "sha": "abc", "folder": "",
            "starred": False, "encrypted": False, "is_previewable": True,
        }

    def test_missing_key_is_unauthorized(self):
        response = self.client.get(reverse("api_files"))
        self.assertEqual(response.status_code, 401)

    @patch("dashboard.api_views.list_files")
    def test_list_files_with_key(self, list_files):
        list_files.return_value = [self.entry]
        response = self.client.get(reverse("api_files"), HTTP_X_API_KEY="test-key")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["files"][0]["name"], "note.txt")

    @patch("dashboard.api_views.find_entry")
    @patch("dashboard.api_views.upload_file", return_value=42)
    @patch("dashboard.api_views.list_files", return_value=[])
    def test_upload_file_with_key(self, list_files, upload_file, find_entry):
        find_entry.return_value = self.entry
        response = self.client.post(
            reverse("api_files"),
            {"file": SimpleUploadedFile("note.txt", b"hello")},
            HTTP_X_API_KEY="test-key",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["id"], 42)
        upload_file.assert_called_once()

    @patch("dashboard.api_views.delete_file", return_value=True)
    def test_delete_file_with_key(self, delete_file):
        response = self.client.delete(reverse("api_file_delete", args=[9]), HTTP_X_API_KEY="test-key")
        self.assertEqual(response.status_code, 200)
        delete_file.assert_called_once_with(self.user["phone_channel"], 9)
