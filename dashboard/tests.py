from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    SECURE_HSTS_SECONDS=0,
)
class FileViewTests(TestCase):
    def setUp(self):
        auth_patcher = patch("accounts.decorators.users_collection")
        self.auth_users_collection = auth_patcher.start()
        self.addCleanup(auth_patcher.stop)
        self.auth_users_collection.find_one.return_value = {
            "email": "user@example.com",
            "auth_version": 0,
        }

        session = self.client.session
        session["user_email"] = "user@example.com"
        session["auth_version"] = 0
        session.save()

    @patch("dashboard.views.users_collection")
    def test_forgot_password_link_points_to_reset_flow(self, users_collection):
        response = self.client.get(reverse("accounts:login"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("accounts:forgot_password"))

    def test_old_session_is_rejected_after_password_reset(self):
        self.auth_users_collection.find_one.return_value = {
            "email": "user@example.com",
            "auth_version": 1,
        }

        response = self.client.get(reverse("files:list"))

        self.assertRedirects(response, "/auth/login/", fetch_redirect_response=False)
        self.assertNotIn("user_email", self.client.session)
