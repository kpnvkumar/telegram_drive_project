import json
import logging
import smtplib
import urllib.error
import urllib.request

from django.conf import settings
from django.core.mail import send_mail


logger = logging.getLogger(__name__)


def _send_via_https_api(subject, message, from_email, recipients):
    """Send through an HTTPS email API (works on hosts blocking SMTP).

    Providers via settings.EMAIL_PROVIDER: "resend" (RESEND_API_KEY) or
    "brevo" (BREVO_API_KEY). Returns True on success.
    """
    provider = (getattr(settings, "EMAIL_PROVIDER", "") or "").lower()
    try:
        if provider == "resend" and getattr(settings, "RESEND_API_KEY", ""):
            payload = {
                "from": from_email,
                "to": recipients,
                "subject": subject,
                "text": message,
            }
            request = urllib.request.Request(
                "https://api.resend.com/emails",
                data=json.dumps(payload).encode(),
                headers={
                    "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
        elif provider == "brevo" and getattr(settings, "BREVO_API_KEY", ""):
            payload = {
                "sender": {"email": from_email},
                "to": [{"email": address} for address in recipients],
                "subject": subject,
                "textContent": message,
            }
            request = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=json.dumps(payload).encode(),
                headers={
                    "api-key": settings.BREVO_API_KEY,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
        else:
            return None  # no HTTPS provider configured
        with urllib.request.urlopen(request, timeout=20) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError) as error:
        logger.warning("Failed to send OTP email via %s API: %s", provider, error)
        return False


def send_otp_email(receiver_email, otp_code):
    subject = "OTP Verification"
    message = (
        f"Your OTP code is: {otp_code}\n\n"
        "This code will expire in 5 minutes."
    )

    # DEFAULT_FROM_EMAIL may not be set on some hosts; fall back to the
    # configured SMTP user, then to a provider onboarding sender.
    from_email = (
        getattr(settings, "DEFAULT_FROM_EMAIL", "")
        or getattr(settings, "EMAIL_HOST_USER", "")
        or "onboarding@resend.dev"
    )

    via_api = _send_via_https_api(subject, message, from_email, [receiver_email])
    if via_api is not None:
        return via_api

    if not settings.DEFAULT_FROM_EMAIL and not getattr(settings, "EMAIL_HOST_USER", ""):
        logger.error("Cannot send OTP email: no sender configured.")
        return False

    try:
        return bool(send_mail(
            subject,
            message,
            from_email,
            [receiver_email],
            fail_silently=False,
        ))
    except (smtplib.SMTPException, OSError, TimeoutError) as error:
        logger.warning("Failed to send OTP email: %s", error)
        return False
