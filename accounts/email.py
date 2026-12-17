"""Send account verification codes using Django's configured email backend."""
import logging
import smtplib

from django.conf import settings
from django.core.mail import send_mail

logger = logging.getLogger(__name__)


def send_otp_email(receiver_email, otp_code):
    if not settings.DEFAULT_FROM_EMAIL:
        logger.error("Cannot send OTP email: DEFAULT_FROM_EMAIL is not configured.")
        return False

    try:
        return bool(send_mail(
            "OTP Verification",
            f"Your OTP code is: {otp_code}\n\nThis code will expire in 5 minutes.",
            settings.DEFAULT_FROM_EMAIL,
            [receiver_email],
            fail_silently=False,
        ))
    except (smtplib.SMTPException, OSError, TimeoutError):
        logger.warning("OTP email delivery failed.")
        return False
