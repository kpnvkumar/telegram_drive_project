from unittest.mock import patch

from django.contrib.auth.hashers import check_password, make_password
from django.core import mail
from django.test import RequestFactory, TestCase
from django.test.utils import override_settings
from django.utils import timezone
from django.contrib.sessions.middleware import SessionMiddleware

from .email import send_otp_email
from .otp_service import (
    MAX_OTP_ATTEMPTS,
    send_login_otp,
    validate_otp,
)


class OtpServiceTests(TestCase):
    def setUp(self):
        self.request = RequestFactory().post("/")
        SessionMiddleware(lambda request: None).process_request(self.request)

    @patch("accounts.otp_service.users_collection")
    @patch("accounts.otp_service._spawn_delivery")
    @patch("accounts.otp_service.generate_otp", return_value="123456")
    def test_sent_otp_is_stored_hashed_and_can_be_verified(
        self, generate_otp, spawn_delivery, users_collection
    ):
        users_collection.find_one_and_update.return_value = {
            "otp_send_timestamps": [timezone.now().timestamp()]
        }
        self.assertTrue(send_login_otp(self.request, "user@example.com"))

        self.assertNotEqual(self.request.session["otp_hash"], "123456")
        self.assertTrue(validate_otp(self.request, "123456"))
        spawn_delivery.assert_called_once_with("user@example.com", "123456")
        generate_otp.assert_called_once_with()

    def test_expired_otp_is_rejected_and_cleared(self):
        self.request.session["otp_hash"] = make_password("123456")
        self.request.session["otp_email"] = "user@example.com"
        self.request.session["otp_purpose"] = "password_reset"
        self.request.session["otp_expires_at"] = timezone.now().timestamp() - 1

        self.assertFalse(validate_otp(self.request, "123456"))
        self.assertNotIn("otp_hash", self.request.session)
        self.assertEqual(self.request.session["otp_email"], "user@example.com")
        self.assertEqual(self.request.session["otp_purpose"], "password_reset")

    @patch("accounts.otp_service.users_collection")
    @patch("accounts.otp_service._spawn_delivery")
    @patch("accounts.otp_service.generate_otp", return_value="123456")
    def test_otp_is_stored_before_background_delivery(
        self, generate_otp, spawn_delivery, users_collection
    ):
        users_collection.find_one_and_update.return_value = {
            "otp_send_timestamps": [timezone.now().timestamp()]
        }
        previous_hash = make_password("654321")
        self.request.session["otp_hash"] = previous_hash
        self.request.session["otp_email"] = "user@example.com"
        self.request.session["otp_expires_at"] = timezone.now().timestamp() + 300

        # Delivery is queued in the background, so the request returns True
        # immediately with the new code stored in the session.
        self.assertTrue(send_login_otp(self.request, "user@example.com"))
        self.assertNotEqual(self.request.session["otp_hash"], previous_hash)
        self.assertTrue(validate_otp(self.request, "123456"))
        generate_otp.assert_called_once_with()
        spawn_delivery.assert_called_once_with("user@example.com", "123456")

    @patch("accounts.otp_service.users_collection")
    @patch("accounts.otp_service._spawn_delivery")
    def test_otp_send_limit_stops_email_delivery(self, spawn_delivery, users_collection):
        now = timezone.now().timestamp()
        users_collection.find_one_and_update.return_value = {
            "otp_send_timestamps": [
                now - offset for offset in range(4)
            ]
        }

        self.assertFalse(send_login_otp(self.request, "user@example.com"))
        spawn_delivery.assert_not_called()

    def test_otp_attempt_limit_invalidates_code_but_keeps_resend_identity(self):
        self.request.session["otp_hash"] = make_password("123456")
        self.request.session["otp_email"] = "user@example.com"
        self.request.session["otp_expires_at"] = timezone.now().timestamp() + 300
        self.request.session["otp_attempts"] = 0

        for _ in range(MAX_OTP_ATTEMPTS):
            self.assertFalse(validate_otp(self.request, "wrong"))

        self.assertNotIn("otp_hash", self.request.session)
        self.assertFalse(validate_otp(self.request, "123456"))
        self.assertEqual(self.request.session["otp_email"], "user@example.com")


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    SECURE_HSTS_SECONDS=0,
)
class AccountFlowTests(TestCase):
    @patch("accounts.views.users_collection")
    def test_signup_rejects_invalid_email(self, users_collection):
        response = self.client.post("/auth/signup/", {
            "email": "not-an-email",
            "password": "Xy!9qP_2mL#7vR",
            "password2": "Xy!9qP_2mL#7vR",
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Enter a valid email address", response.content)
        users_collection.find_one.assert_not_called()
        users_collection.insert_one.assert_not_called()

    @patch("accounts.views.users_collection")
    def test_signup_rejects_weak_password(self, users_collection):
        response = self.client.post("/auth/signup/", {
            "email": "user@example.com",
            "password": "short",
            "password2": "short",
        })

        self.assertEqual(response.status_code, 200)
        users_collection.find_one.assert_not_called()
        users_collection.insert_one.assert_not_called()

    @patch("accounts.views.send_login_otp", return_value=True)
    @patch("accounts.views.users_collection")
    def test_signup_starts_email_verification(self, users_collection, send_otp):
        users_collection.find_one.return_value = None

        response = self.client.post("/auth/signup/", {
            "email": " User@Example.com ",
            "password": "Xy!9qP_2mL#7vR",
            "password2": "Xy!9qP_2mL#7vR",
        })

        self.assertRedirects(response, "/auth/otp/", fetch_redirect_response=False)
        inserted_user = users_collection.insert_one.call_args.args[0]
        self.assertEqual(inserted_user["email"], "user@example.com")
        self.assertFalse(inserted_user["is_verified"])
        self.assertEqual(inserted_user["auth_version"], 0)
        send_otp.assert_called_once_with(response.wsgi_request, "user@example.com")

    @patch("accounts.views.send_login_otp", return_value=True)
    @patch("accounts.views.users_collection")
    def test_unverified_user_must_complete_otp_before_authentication(
        self, users_collection, send_otp
    ):
        users_collection.find_one.return_value = {
            "email": "user@example.com",
            "password": make_password("Xy!9qP_2mL#7vR"),
            "is_verified": False,
        }

        response = self.client.post("/auth/login/", {
            "email": "user@example.com",
            "password": "Xy!9qP_2mL#7vR",
        })

        self.assertRedirects(response, "/auth/otp/", fetch_redirect_response=False)
        self.assertNotIn("user_email", self.client.session)
        send_otp.assert_called_once()

    @patch("accounts.views.ensure_user_channel")
    @patch("accounts.views.validate_otp", return_value=True)
    @patch("accounts.views.users_collection")
    def test_successful_otp_marks_user_verified(
        self, users_collection, validate_otp_code, ensure_channel
    ):
        users_collection.find_one.return_value = {"email": "user@example.com"}
        session = self.client.session
        session["otp_email"] = "user@example.com"
        session["otp_hash"] = make_password("123456")
        session["otp_expires_at"] = timezone.now().timestamp() + 300
        session.save()
        old_session_key = session.session_key

        response = self.client.post("/auth/otp/", {"otp": "123456"})

        self.assertRedirects(response, "/files/", fetch_redirect_response=False)
        users_collection.update_one.assert_called_once_with(
            {"email": "user@example.com"},
            {"$set": {
                "is_verified": True,
            }},
        )
        self.assertEqual(self.client.session["user_email"], "user@example.com")
        self.assertEqual(self.client.session["auth_version"], 0)
        self.assertNotEqual(self.client.session.session_key, old_session_key)
        validate_otp_code.assert_called_once()
        ensure_channel.assert_called_once_with(users_collection.find_one.return_value)

    @patch("accounts.views.send_login_otp", return_value=True)
    def test_resend_preserves_password_reset_purpose(self, send_otp):
        session = self.client.session
        session["otp_email"] = "user@example.com"
        session["otp_purpose"] = "password_reset"
        session.save()

        response = self.client.post("/auth/resend_otp/")

        self.assertRedirects(response, "/auth/otp/", fetch_redirect_response=False)
        send_otp.assert_called_once_with(
            response.wsgi_request,
            "user@example.com",
            purpose="password_reset",
        )

    @patch("accounts.views.send_login_otp", return_value=True)
    @patch("accounts.views.users_collection")
    def test_forgot_password_requests_reset_code(self, users_collection, send_otp):
        users_collection.find_one.return_value = {"email": "user@example.com"}

        response = self.client.post("/auth/password/forgot/", {
            "email": " User@Example.com ",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "If an account exists")
        send_otp.assert_called_once_with(
            response.wsgi_request,
            "user@example.com",
            purpose="password_reset",
        )

    @patch("accounts.views.send_login_otp", return_value=False)
    @patch("accounts.views.users_collection")
    def test_forgot_password_does_not_claim_delivery_failed(
        self, users_collection, send_otp
    ):
        users_collection.find_one.return_value = {"email": "user@example.com"}

        response = self.client.post("/auth/password/forgot/", {
            "email": "user@example.com",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "If an account exists and email delivery is available"
        )
        self.assertNotContains(response, "a verification code has been sent")
        send_otp.assert_called_once()

    @patch("accounts.views.validate_otp", return_value=True)
    @patch("accounts.views.users_collection")
    def test_reset_otp_redirects_to_password_form_without_logging_in(
        self, users_collection, validate_otp_code
    ):
        users_collection.find_one.return_value = {"email": "user@example.com"}
        session = self.client.session
        session["otp_email"] = "user@example.com"
        session["otp_hash"] = make_password("123456")
        session["otp_expires_at"] = timezone.now().timestamp() + 300
        session["otp_purpose"] = "password_reset"
        session.save()

        response = self.client.post("/auth/otp/", {"otp": "123456"})

        self.assertRedirects(
            response, "/auth/password/reset/", fetch_redirect_response=False
        )
        self.assertEqual(
            self.client.session["password_reset_email"], "user@example.com"
        )
        self.assertNotIn("user_email", self.client.session)
        users_collection.update_one.assert_not_called()
        validate_otp_code.assert_called_once()

    @patch("accounts.views.users_collection")
    def test_password_reset_updates_password_and_clears_session(self, users_collection):
        users_collection.find_one.return_value = {"email": "user@example.com"}
        users_collection.update_one.return_value.matched_count = 1
        session = self.client.session
        session["password_reset_email"] = "user@example.com"
        session["password_reset_expires_at"] = timezone.now().timestamp() + 300
        session.save()
        new_password = "New!Secure_9P4w"

        response = self.client.post("/auth/password/reset/", {
            "password": new_password,
            "password2": new_password,
        })

        self.assertRedirects(response, "/auth/login/", fetch_redirect_response=False)
        updated_fields = users_collection.update_one.call_args.args[1]["$set"]
        self.assertTrue(check_password(new_password, updated_fields["password"]))
        self.assertTrue(updated_fields["is_verified"])
        self.assertEqual(
            users_collection.update_one.call_args.args[1]["$inc"]["auth_version"],
            1,
        )
        self.assertNotIn("password_reset_email", self.client.session)


class EmailTests(TestCase):
    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="drive@example.com",
    )
    def test_otp_email_uses_configured_mail_backend(self):
        self.assertTrue(send_otp_email("user@example.com", "123456"))

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["user@example.com"])
        self.assertIn("123456", mail.outbox[0].body)

    @override_settings(EMAIL_PROVIDER="brevo", BREVO_API_KEY="test-key", DEFAULT_FROM_EMAIL="sender@example.com")
    def test_brevo_https_path_sends_without_smtp(self):
        import json as _json
        from unittest.mock import Mock

        mock_response = Mock(status=201)
        mock_response.__enter__ = Mock(return_value=mock_response)
        mock_response.__exit__ = Mock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_response) as urlopen:
            self.assertTrue(send_otp_email("user@example.com", "123456"))
        request = urlopen.call_args.args[0]
        self.assertIn("api.brevo.com", request.full_url)
        payload = _json.loads(request.data.decode())
        self.assertEqual(payload["to"], [{"email": "user@example.com"}])
        self.assertIn("123456", payload["textContent"])

    @patch("accounts.email.send_mail", side_effect=OSError("SMTP unavailable"))
    def test_email_transport_failure_is_reported(self, send_mail_mock):
        self.assertFalse(send_otp_email("user@example.com", "123456"))
        send_mail_mock.assert_called_once()
