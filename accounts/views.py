from datetime import timedelta
import logging

import base64

from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from .decorators import login_required
from .db import users_collection
from .utils import hash_password, verify_password
from .storage import ensure_user_channel
from .otp_service import (
    clear_otp_session,
    get_otp_remaining_seconds,
    send_login_otp,
    validate_otp,
)


logger = logging.getLogger(__name__)


def signup_view(request):
    if request.method == "POST":
        email = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")
        password2 = request.POST.get("password2", "")

        try:
            validate_email(email)
            validate_password(password)
        except ValidationError as error:
            return render(request, "signup.html", {"error": " ".join(error.messages)})

        # Check if user exists
        if users_collection.find_one({"email": email}):
            return render(request, "signup.html", {"error": "Email already registered"})
        if password != password2:
            return render(request, "signup.html", {"error": "Passwords do not match"})

        document = {
            "email": email,
            "username": email.split("@", 1)[0],
            "password": hash_password(password),
            "is_verified": False,
            "auth_version": 0,
        }
        # Optional browser-generated E2E master key, wrapped by the account
        # password (salt + wrapped key only; the server cannot unwrap it).
        enc_salt = request.POST.get("enc_salt") or ""
        wrapped_key = request.POST.get("wrapped_master_key") or ""
        try:
            if len(base64.b64decode(enc_salt, validate=True)) == 16 and \
                    len(base64.b64decode(wrapped_key, validate=True)) == 60:
                document["enc_salt"] = enc_salt
                document["wrapped_master_key"] = wrapped_key
        except Exception:
            pass
        users_collection.insert_one(document)

        if not send_login_otp(request, email):
            return render(request, "signup.html", {
                "error": "Unable to send a verification code. Please try signing in again."
            })

        return redirect("accounts:otp")

    return render(request, "signup.html")


def encryption_key_view(request):
    """Return the public wrapping salt + wrapped master key for an email.

    Neither value is secret on its own: unwrapping requires the account
    password, which is derived in the browser and never sent for this.
    """
    email = (request.GET.get("email") or "").strip().lower()
    user = users_collection.find_one({"email": email}) if email else None
    if not user or not user.get("wrapped_master_key"):
        return JsonResponse({"enrolled": False})
    return JsonResponse({
        "enrolled": True,
        "salt": user.get("enc_salt") or "",
        "wrapped": user.get("wrapped_master_key") or "",
    })


def login_view(request):
    """Login with email & password, send OTP."""
    if request.method == "POST":
        email = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")

        user = users_collection.find_one({"email": email})

        if not user or not verify_password(password, user["password"]):
            return render(request, "login.html", {"error": "Invalid email or password"})

        if user.get("disabled"):
            return render(request, "login.html", {"error": "This account has been disabled."})

        if not send_login_otp(request, email):
            message = (
                "Unable to send an email verification code. Please try again."
                if not user.get("is_verified", False)
                else "Unable to send a login verification code. Please try again."
            )
            return render(request, "login.html", {
                "error": message
            })
        return redirect("accounts:otp")

    return render(request, "login.html")


def otp_view(request):
    if request.session.get("otp_purpose") == "download":
        return redirect("files:list")
    if request.method == "POST":
        otp = request.POST.get("otp", "")

        if validate_otp(request, otp):
            email = request.session["otp_email"]
            otp_purpose = request.session.get("otp_purpose", "login")
            user = users_collection.find_one({"email": email})
            if not user:
                clear_otp_session(request)
                return redirect("accounts:login")

            request.session.cycle_key()
            if otp_purpose == "password_reset":
                request.session["password_reset_email"] = email
                request.session["password_reset_expires_at"] = (
                    timezone.now() + timedelta(minutes=5)
                ).timestamp()
                clear_otp_session(request)
                return redirect("accounts:password_reset")

            users_collection.update_one(
                {"email": email},
                {"$set": {"is_verified": True}}
            )

            request.session["authenticated"] = True
            request.session["user_email"] = email
            request.session["auth_version"] = user.get("auth_version", 0)
            clear_otp_session(request)
            request.session.set_expiry(3600)  # 1 hour

            try:
                ensure_user_channel(user)
            except Exception:
                logger.exception("Telegram storage provisioning failed")
                messages.warning(
                    request,
                    "Your Telegram storage could not be prepared yet. "
                    "It will be retried when you upload a file.",
                )

            return redirect("files:list")

        return render(request, "otp.html", {
            "error": "Invalid OTP",
            "otp_remaining_seconds": get_otp_remaining_seconds(request),
        })

    return render(request, "otp.html", {
        "otp_remaining_seconds": get_otp_remaining_seconds(request),
    })


def resend_otp_view(request):
    """Resends the OTP code to the user's email."""
    if request.method != "POST":
        return redirect("accounts:otp")

    email = request.session.get("otp_email")
    if not email:
        # If for some reason the email is not in the session,
        # redirect to the login page.
        return redirect("accounts:login")

    purpose = request.session.get("otp_purpose", "login")
    if not send_login_otp(request, email, purpose=purpose):
        return render(request, "login.html", {
            "error": "Unable to resend the verification code. Please try again."
        })
    return redirect("accounts:otp")


def forgot_password_view(request):
    if request.method == "POST":
        email = request.POST.get("email", "").strip().lower()
        request.session.pop("password_reset_email", None)
        request.session.pop("password_reset_expires_at", None)

        try:
            validate_email(email)
        except ValidationError:
            email = ""

        if email and users_collection.find_one({"email": email}):
            if not send_login_otp(request, email, purpose="password_reset"):
                logger.warning("Password reset OTP could not be sent.")

        return render(request, "forgot_password.html", {"submitted": True})

    return render(request, "forgot_password.html")


def password_reset_view(request):
    email = request.session.get("password_reset_email")
    expires_at = request.session.get("password_reset_expires_at")
    if not email or not expires_at:
        request.session.pop("password_reset_email", None)
        request.session.pop("password_reset_expires_at", None)
        return redirect("accounts:forgot_password")

    try:
        is_expired = timezone.now().timestamp() >= float(expires_at)
    except (TypeError, ValueError):
        is_expired = True
    if is_expired:
        request.session.pop("password_reset_email", None)
        request.session.pop("password_reset_expires_at", None)
        return redirect("accounts:forgot_password")

    user = users_collection.find_one({"email": email})
    if not user:
        request.session.flush()
        return redirect("accounts:forgot_password")

    if request.method == "POST":
        password = request.POST.get("password", "")
        password2 = request.POST.get("password2", "")
        if password != password2:
            return render(request, "reset_password.html", {
                "error": "Passwords do not match."
            })

        try:
            validate_password(password)
        except ValidationError as error:
            return render(request, "reset_password.html", {
                "error": " ".join(error.messages)
            })

        result = users_collection.update_one(
            {"email": email},
            {
                "$set": {"password": hash_password(password), "is_verified": True},
                "$inc": {"auth_version": 1},
            }
        )
        if result.matched_count != 1:
            request.session.flush()
            return redirect("accounts:forgot_password")

        request.session.flush()
        return redirect("accounts:login")

    return render(request, "reset_password.html")


@login_required
def logout_view(request):
    """Logs the user out by flushing the session."""
    request.session.flush()
    return redirect("accounts:login")
