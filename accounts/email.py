# accounts/email.py
import logging
import smtplib

from django.conf import settings
from django.core.mail import send_mail


logger = logging.getLogger(__name__)

def send_otp_email(receiver_email, otp_code):
    """
    Send an OTP email using Django's configured email backend.

    Args:
        receiver_email (str): Recipient's email address
        otp_code (str): The OTP code to send
    """
    subject = "OTP Verification"
    message = (
        f"Your OTP code is: {otp_code}\n\n"
        "This code will expire in 5 minutes."
    )

    if not settings.DEFAULT_FROM_EMAIL:
        logger.error("Cannot send OTP email: DEFAULT_FROM_EMAIL is not configured.")
        return False

    try:
        return bool(send_mail(
            subject,
            message,
            settings.DEFAULT_FROM_EMAIL,
            [receiver_email],
            fail_silently=False,
        ))
    except (smtplib.SMTPException, OSError, TimeoutError) as error:
        logger.warning("Failed to send OTP email: %s", error)
        return False
