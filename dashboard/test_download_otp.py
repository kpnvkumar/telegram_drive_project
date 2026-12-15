from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.core.files.uploadedfile import SimpleUploadedFile
from accounts.telegram_service import TelegramSetupRequired


@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class DownloadOtpTests(TestCase):
    def setUp(self):
        auth = patch("accounts.decorators.users_collection").start()
        self.addCleanup(patch.stopall)
        auth.find_one.return_value = {"email": "user@example.com", "auth_version": 0}
        self.user = {"_id": "user-id", "email": "user@example.com",
                     "phone_channel": {"type": "phone_channel", "id": 123, "access_hash": 456}}
        self.users = patch("dashboard.views.users_collection").start()
        self.users.find_one.return_value = self.user
        self.exists = patch("dashboard.views.file_exists", return_value=True).start()
        self.download = patch("dashboard.views.download_file").start()
        session = self.client.session
        session["user_email"] = self.user["email"]
        session["auth_version"] = 0
        session.save()

    def _otp(self, purpose="download", message_id=9):
        session = self.client.session
        session["otp_hash"] = make_password("123456")
        session["otp_email"] = self.user["email"]
        session["otp_purpose"] = purpose
        session["otp_message_id"] = message_id
        session["otp_expires_at"] = timezone.now().timestamp() + 300
        session.save()

    def test_get_and_wrong_code_do_not_download(self):
        url = reverse("files:download", args=[9])
        self.assertEqual(self.client.get(url).status_code, 200)
        self._otp()
        response = self.client.post(url, {"otp": "000000"})
        self.assertContains(response, "Invalid or expired code")
        self.download.assert_not_called()

    @patch("dashboard.views.send_login_otp", return_value=True)
    def test_send_code_is_bound_to_file(self, send):
        response = self.client.post(reverse("files:download", args=[9]), {"action": "send"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["otp_message_id"], 9)
        send.assert_called_once_with(response.wsgi_request, "user@example.com", purpose="download")

    def test_existence_check_is_cached_in_session(self):
        url = reverse("files:download", args=[9])
        self.client.get(url)
        self.assertEqual(self.exists.call_count, 1)
        with patch("dashboard.views.send_login_otp", return_value=True):
            self.client.post(url, {"action": "send"})
        self.assertEqual(self.exists.call_count, 1)  # not checked again per request

    def test_code_cannot_be_used_for_another_file_or_login(self):
        self._otp()
        self.client.post(reverse("files:download", args=[10]), {"otp": "123456"})
        self.assertEqual(self.client.get(reverse("accounts:otp")).status_code, 302)
        self.download.assert_not_called()

    def test_correct_code_downloads_once(self):
        self._otp()
        def write(locator, message_id, target, password=None, raw=False):
            target.write(b"file-data")
            return "file.txt"
        self.download.side_effect = write
        # Verifying shows an interstitial page that starts the download
        # and then returns the user to the dashboard.
        response = self.client.post(reverse("files:download", args=[9]), {"otp": "123456"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("files:download_file", args=[9]))
        self.assertNotIn("otp_hash", self.client.session)
        self.download.assert_not_called()
        # The one-time download link serves the file exactly once.
        response = self.client.get(reverse("files:download_file", args=[9]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"file-data")
        response.close()
        self.download.assert_called_once()
        self.client.post(reverse("files:download", args=[9]), {"otp": "123456"})
        self.download.assert_called_once()

    def test_other_users_file_returns_404(self):
        self.exists.return_value = False
        self._otp()
        self.assertEqual(self.client.post(reverse("files:download", args=[9]), {"otp": "123456"}).status_code, 404)
        self.download.assert_not_called()

    @patch("dashboard.views.get_file_preview")
    def test_pdf_preview_serves_original_format(self, preview):
        preview.return_value = {"type": "pdf", "data": b"%PDF-1.4", "mime_type": "application/pdf", "name": "doc.pdf"}
        response = self.client.get(reverse("files:preview", args=[9]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("inline", response["Content-Disposition"])
        self.assertEqual(response.content, b"%PDF-1.4")

    @patch("dashboard.views.update_file_meta", return_value=9)
    def test_meta_rename(self, update_meta):
        response = self.client.post(reverse("files:meta", args=[9]), {"action": "rename", "new_name": "new.txt"})
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        update_meta.assert_called_once_with(self.user["phone_channel"], 9, name="new.txt")

    @patch("dashboard.views.update_file_meta", return_value=9)
    def test_bulk_star_multiple_files(self, update_meta):
        response = self.client.post(reverse("files:bulk_meta"), {"action": "star", "file_ids": ["9", "10"]})
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        self.assertEqual(update_meta.call_count, 2)
        update_meta.assert_any_call(self.user["phone_channel"], 9, starred=True)
        update_meta.assert_any_call(self.user["phone_channel"], 10, starred=True)

    @patch("dashboard.views.lock_file", return_value=99)
    def test_lock_action(self, lock_file):
        response = self.client.post(reverse("files:meta", args=[9]), {"action": "lock", "password": "lockpw123"})
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        lock_file.assert_called_once_with(self.user["phone_channel"], 9, "lockpw123")

    @patch("dashboard.views.list_files")
    def test_locker_lists_only_encrypted_files(self, list_files):
        list_files.return_value = [
            {"id": 9, "name": "locked.txt", "size": 10, "date": None, "encrypted": True,
             "trashed": False, "enc": {"e2e": 2, "wrap_nonce": "n", "wrapped_key": "w", "nonce": "x"}},
            {"id": 10, "name": "plain.txt", "size": 5, "date": None, "encrypted": False,
             "trashed": False, "enc": None},
        ]
        response = self.client.get(reverse("files:locker"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "locked.txt")
        self.assertNotContains(response, "plain.txt")

    @patch("dashboard.views.delete_file", return_value=True)
    def test_bulk_delete(self, delete):
        response = self.client.post(reverse("files:bulk_delete"), {"file_ids": ["9", "10"]})
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        self.assertEqual(delete.call_count, 2)

    @patch("dashboard.views.upload_file")
    @patch("dashboard.views.list_files", return_value=[{"id": 9, "name": "big.txt", "size": 999999, "date": None, "mime_type": "text/plain", "trashed": False, "folder": "", "starred": False, "encrypted": False, "is_previewable": False, "share": None, "share_token": None}])
    @override_settings(TELEGRAM_DRIVE_QUOTA_BYTES=1000)
    def test_quota_blocks_upload(self, list_files, upload_file):
        response = self.client.post(
            reverse("files:upload"), {"file": SimpleUploadedFile("note.txt", b"hello")}, follow=True
        )
        self.assertContains(response, "Storage quota exceeded")
        upload_file.assert_not_called()

    @patch("dashboard.views.get_file_preview")
    @patch("dashboard.views.list_files")
    def test_shared_link_serves_preview(self, list_files, preview):
        import time as _time
        entry = {"id": 9, "name": "shared.txt", "trashed": False,
                 "share": {"token": "tok123", "expires_at": _time.time() + 3600, "pw_hash": None, "pw_salt": None}}
        self.users.find.return_value = [self.user]
        list_files.return_value = [entry]
        preview.return_value = {"type": "text", "content": "shared-body", "name": "shared.txt", "mime_type": "text/plain"}
        response = self.client.get(reverse("shared_file", args=["tok123"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "shared-body")

    @override_settings(TELEGRAM_ADMIN_EMAIL="user@example.com")
    @patch("dashboard.views.list_files", return_value=[])
    def test_admin_page_lists_users(self, list_files):
        self.users.find.return_value = [self.user]
        response = self.client.get(reverse("admin_drive"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "user@example.com")

    @patch("dashboard.views.upload_file")
    @patch("dashboard.views.list_files", return_value=[])
    def test_upload_accepts_client_encryption_metadata(self, list_files, upload_file):
        import base64
        import json as _json
        meta = {
            "e2e": True,
            "salt": base64.b64encode(b"0123456789abcdef").decode(),
            "nonce": base64.b64encode(b"0123456789ab").decode(),
            "iters": 200000,
            "osha": "b" * 64,
        }
        response = self.client.post(reverse("files:upload"), {
            "file": SimpleUploadedFile("note.txt", b"cipher"),
            "client_enc_meta": _json.dumps(meta),
        })
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        self.assertEqual(upload_file.call_args.kwargs["client_enc"]["osha"], "b" * 64)

    @patch("dashboard.views.find_entry")
    def test_e2e_preview_renders_browser_decryption_page(self, find_entry):
        find_entry.return_value = {
            "id": 9, "name": "secret.txt", "mime_type": "text/plain",
            "enc": {"e2e": True, "salt": "c2FsdA==", "nonce": "bm9uY2U=", "iters": 200000},
        }
        response = self.client.get(reverse("files:preview", args=[9]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "e2e-passphrase")

    @patch("dashboard.views.get_file_preview")
    @patch("dashboard.views.find_entry", return_value=None)
    def test_preview_password_is_not_stored(self, find_entry, preview):
        preview.return_value = {"type": "text", "content": "hello", "name": "n.txt", "mime_type": "text/plain"}
        response = self.client.post(reverse("files:preview", args=[9]), {"password": "pw123"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(preview.call_args.kwargs["password"], "pw123")
        self.assertNotIn("enc_password_9", self.client.session)

    def test_api_key_generation_stores_only_hash(self):
        import hashlib
        import re
        response = self.client.post(reverse("generate_api_key"))
        self.assertEqual(response.status_code, 200)
        token = re.search(r"[A-Za-z0-9_-]{40,}", response.content.decode()).group(0)
        stored = self.users.update_one.call_args.args[1]["$set"]["api_key_hash"]
        self.assertEqual(stored, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn("new_api_key", self.client.session)

    @patch("dashboard.views.find_entry", return_value={"id": 9})
    @patch("dashboard.views.delete_file", return_value=True)
    def test_delete_removes_file_and_redirects(self, delete, find_entry):
        response = self.client.post(reverse("files:delete", args=[9]))
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        delete.assert_called_once_with(self.user["phone_channel"], 9)

    @patch("dashboard.views.delete_file", return_value=True)
    def test_delete_requires_post(self, delete):
        response = self.client.get(reverse("files:delete", args=[9]))
        self.assertRedirects(response, reverse("files:list"), fetch_redirect_response=False)
        delete.assert_not_called()

    @patch("dashboard.views.list_files", return_value=[])
    @patch("dashboard.views.upload_file")
    @patch("dashboard.views._storage_for_user", side_effect=TelegramSetupRequired())
    def test_missing_phone_setup_shows_actionable_error(self, storage, upload, list_files):
        response = self.client.post(
            reverse("files:upload"), {"file": SimpleUploadedFile("note.txt", b"hello")}, follow=True
        )
        self.assertContains(response, "Telegram storage is not connected")
        upload.assert_not_called()

    @patch("dashboard.views.list_files", return_value=[])
    @patch("dashboard.views.ensure_user_channel")
    def test_large_upload_is_rejected_before_channel_creation(self, ensure_channel, list_files):
        self.user.pop("phone_channel")
        with patch("dashboard.views.MAX_UPLOAD_SIZE", 3):
            response = self.client.post(
                reverse("files:upload"), {"file": SimpleUploadedFile("note.txt", b"hello")}, follow=True
            )
        self.assertContains(response, "Uploads are limited to 50 MB")
        ensure_channel.assert_not_called()
