import math
import threading
from datetime import timedelta
import logging

from django.utils import timezone

from .db import AFTER as ReturnDocumentAFTER
from .db import users_collection
from .otp import generate_otp, hash_otp, verify_otp
from .email import send_otp_email


logger = logging.getLogger(__name__)
OTP_SESSION_KEYS = (
    "otp_hash",
    "otp_email",
    "otp_expires_at",
    "otp_purpose",
    "otp_attempts",
    "otp_message_id",
)
OTP_CODE_SESSION_KEYS = ("otp_hash", "otp_expires_at", "otp_attempts")
MAX_OTP_ATTEMPTS = 5
MAX_OTP_SENDS = 3
OTP_SEND_WINDOW_SECONDS = 15 * 60


def clear_otp_session(request):
    for key in OTP_SESSION_KEYS:
        request.session.pop(key, None)


def clear_otp_code(request):
    for key in OTP_CODE_SESSION_KEYS:
        request.session.pop(key, None)


def _record_otp_send(email):
    now = timezone.now().timestamp()
    user = users_collection.find_one_and_update(
        {"email": email},
        {
            "$push": {
                "otp_send_timestamps": {
                    "$each": [now],
                    "$slice": -(MAX_OTP_SENDS + 1),
                }
            }
        },
        projection={"otp_send_timestamps": 1},
        return_document=ReturnDocumentAFTER,
    )
    if not user:
        return False

    cutoff = now - OTP_SEND_WINDOW_SECONDS
    recent_sends = [
        sent_at for sent_at in user.get("otp_send_timestamps", [])
        if sent_at > cutoff
    ]
    return len(recent_sends) <= MAX_OTP_SENDS


def _deliver_otp(email, otp):
    try:
        if not send_otp_email(email, otp):
            logger.warning("OTP email delivery failed.")
    except Exception:
        logger.exception("OTP email delivery failed.")


def _spawn_delivery(email, otp):
    threading.Thread(target=_deliver_otp, args=(email, otp), daemon=True).start()


def send_login_otp(request, email, purpose="login"):
    if not _record_otp_send(email):
        logger.warning("OTP send limit reached or account unavailable.")
        return False

    otp = generate_otp()

    # Store the OTP in the session first, then deliver the email in a
    # background thread so SMTP latency never blocks the request. The code
    # remains valid for 5 minutes; users can resend if delivery fails.
    clear_otp_session(request)
    request.session["otp_hash"] = hash_otp(otp)
    request.session["otp_email"] = email
    request.session["otp_expires_at"] = (
        timezone.now() + timedelta(minutes=5)
    ).timestamp()
    request.session["otp_purpose"] = purpose
    request.session["otp_attempts"] = 0
    _spawn_delivery(email, otp)
    return True


def validate_otp(request, user_otp):
    otp_hash = request.session.get("otp_hash")
    email = request.session.get("otp_email")
    expires_at = request.session.get("otp_expires_at")
    if not otp_hash or not email or not expires_at:
        clear_otp_code(request)
        return False

    try:
        is_expired = timezone.now().timestamp() >= float(expires_at)
    except (TypeError, ValueError):
        clear_otp_code(request)
        return False

    if is_expired:
        clear_otp_code(request)
        return False

    if verify_otp(otp_hash, user_otp):
        return True

    try:
        attempts = int(request.session.get("otp_attempts", 0)) + 1
    except (TypeError, ValueError):
        attempts = 1
    if attempts >= MAX_OTP_ATTEMPTS:
        clear_otp_code(request)
    else:
        request.session["otp_attempts"] = attempts
    return False


def get_otp_remaining_seconds(request):
    expires_at = request.session.get("otp_expires_at")
    if not expires_at:
        return 0

    try:
        return max(0, math.ceil(float(expires_at) - timezone.now().timestamp()))
    except (TypeError, ValueError):
        return 0
