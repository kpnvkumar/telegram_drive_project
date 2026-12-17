import base64
import hashlib
import io
import json
import logging
import secrets
import tempfile
import time
import zipfile

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponse, HttpResponseForbidden, FileResponse, Http404, JsonResponse
from django.shortcuts import render, redirect
from django.urls import reverse

from accounts.db import users_collection
from accounts.decorators import login_required
from accounts.otp_service import clear_otp_session, send_login_otp, validate_otp
from accounts.storage import ensure_user_channel
from accounts.telegram_service import (
    MAX_UPLOAD_SIZE, BadFilePassword, TelegramFileTooLarge, TelegramSetupRequired,
    copy_file, delete_file, download_file, file_exists, find_entry, get_file_preview,
    list_files, lock_file, unlock_file, update_file_meta, upload_file,
)

logger = logging.getLogger(__name__)


def _storage_for_user(user, create=False):
    if not user:
        return None
    storage = user.get("phone_channel")
    if create and (not isinstance(storage, dict) or storage.get("type") != "phone_channel"):
        storage = ensure_user_channel(user)
    return storage


def _storage_key(user):
    """Internal per-user key for transparent at-rest encryption (not a user password)."""
    import hashlib, hmac
    secret = (getattr(settings, "DJANGO_SECRET_KEY", "") or "telegram-drive").encode()
    msg = f"{(user or {}).get('id','')}:{(user or {}).get('email','')}:storage-key".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _entries(storage):
    try:
        return list_files(storage)
    except TelegramSetupRequired:
        return []


def _storage_used(entries):
    return sum(e.get("size") or 0 for e in entries if not e.get("trashed"))


def _quota_exceeded(storage, incoming):
    quota = getattr(settings, "TELEGRAM_DRIVE_QUOTA_BYTES", 0)
    if not quota:
        return False
    return _storage_used(_entries(storage)) + (incoming or 0) > quota


def _serve_preview_data(data):
    """Return an HttpResponse for directly servable preview types, else None."""
    if data["type"] in ("image", "media"):
        response = HttpResponse(data["data"], content_type=data["mime_type"])
        response["Content-Disposition"] = f'inline; filename="{data["name"]}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
    if data["type"] == "pdf":
        response = HttpResponse(data["data"], content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{data["name"]}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
    if data["type"] == "html":
        response = HttpResponse(data["content"], content_type="text/html; charset=utf-8")
        response["Content-Security-Policy"] = "sandbox"
        response["X-Content-Type-Options"] = "nosniff"
        return response
    if data["type"] == "text" and "content" in data:
        response = HttpResponse(data["content"], content_type="text/plain; charset=utf-8")
        response["X-Content-Type-Options"] = "nosniff"
        return response
    return None


@login_required
def dashboard_view(request):
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email})
    if not user:
        return redirect("accounts:login")
    try:
        entries = list_files(_storage_for_user(user))
    except TelegramSetupRequired:
        entries = []
        messages.warning(request, "Telegram storage is not connected.")

    trash_mode = request.GET.get("trash") == "1"
    starred_mode = request.GET.get("starred") == "1"
    folder = request.GET.get("folder")  # None = all folders
    active = [e for e in entries if not e.get("trashed")]
    folders = sorted({e.get("folder") or "" for e in active if e.get("folder")})
    if trash_mode:
        files = [e for e in entries if e.get("trashed")]
    else:
        files = active
        if folder is not None:
            files = [e for e in files if (e.get("folder") or "") == folder]
        if starred_mode:
            files = [e for e in files if e.get("starred")]

    return render(request, "dashboard.html", {
        "files": files,
        "user_email": email,
        "folders": folders,
        "current_folder": folder or "",
        "trash_mode": trash_mode,
        "starred_mode": starred_mode,
        "storage_used": _storage_used(entries),
        "storage_quota": getattr(settings, "TELEGRAM_DRIVE_QUOTA_BYTES", 0),
        "api_key_set": bool(user.get("api_key_hash")),
    })


@login_required
def upload_view(request):
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email})
    if not user:
        return JsonResponse({"error": "User not found."}, status=400)
    uploaded = request.FILES.get("file")
    if not uploaded:
        return JsonResponse({"error": "No file provided."}, status=400)
    if uploaded.size > MAX_UPLOAD_SIZE:
        messages.error(request, "Uploads are limited to 50 MB.")
        return redirect("files:list")
    folder = (request.POST.get("folder") or "").strip()
    encrypt_password = request.POST.get("encrypt_password") or None
    client_enc = None
    raw_meta = request.POST.get("client_enc_meta") or ""
    if raw_meta:
        try:
            meta = json.loads(raw_meta)
            osha = str(meta["osha"]).lower()
            assert len(osha) == 64 and all(c in "0123456789abcdef" for c in osha)
            if meta.get("e2e") == 2:
                # Auto E2E v2: per-file key wrapped by the user's master key.
                wrap_nonce = base64.b64decode(meta["wrap_nonce"], validate=True)
                wrapped_key = base64.b64decode(meta["wrapped_key"], validate=True)
                nonce = base64.b64decode(meta["nonce"], validate=True)
                assert len(wrap_nonce) == 12 and len(wrapped_key) == 48 and len(nonce) == 12
                client_enc = {"e2e": 2, "wrap_nonce": meta["wrap_nonce"],
                              "wrapped_key": meta["wrapped_key"], "nonce": meta["nonce"],
                              "osha": osha}
            else:
                salt = base64.b64decode(meta["salt"], validate=True)
                nonce = base64.b64decode(meta["nonce"], validate=True)
                iterations = int(meta.get("iters") or 200000)
                assert meta.get("e2e") is True and len(salt) == 16 and len(nonce) == 12
                assert 100000 <= iterations <= 1000000
                client_enc = {"e2e": True, "salt": meta["salt"], "nonce": meta["nonce"],
                              "iters": iterations, "osha": osha}
        except Exception:
            messages.error(request, "Invalid encryption metadata. Please re-upload from the dashboard.")
            return redirect("files:list")
    try:
        storage = _storage_for_user(user, create=True)
        if _quota_exceeded(storage, uploaded.size):
            messages.error(request, "Storage quota exceeded. Delete some files or contact the administrator.")
            return redirect("files:list")
        if client_enc:
            # Optional end-to-end encryption chosen by the user in the browser.
            upload_file(storage, uploaded, uploaded.name, folder=folder, client_enc=client_enc)
        elif encrypt_password:
            # Explicit user-chosen password lock.
            upload_file(storage, uploaded, uploaded.name, folder=folder, encrypt_password=encrypt_password)
        else:
            # Default: transparent at-rest encryption (no password prompt for owner).
            upload_file(storage, uploaded, uploaded.name, folder=folder,
                        encrypt_password=_storage_key(user), system_encryption=True)
        messages.success(request, "File uploaded.")
        return redirect("files:list")
    except TelegramSetupRequired:
        logger.warning("Telegram phone storage is not connected.")
        messages.error(request, "Telegram storage is not connected. Ask the administrator to set up phone login.")
        return redirect("files:list")
    except TelegramFileTooLarge:
        messages.error(request, "Uploads are limited to 50 MB.")
        return redirect("files:list")
    except Exception:
        logger.exception("Telegram upload failed")
        messages.error(request, "Unable to upload the file. Please try again.")
        return redirect("files:list")


@login_required
def download_view(request, message_id):
    email = request.session.get("user_email")
    if not email:
        return redirect("accounts:login")
    user = users_collection.find_one({"email": email})
    if not user:
        raise Http404("User not found")
    storage = _storage_for_user(user)
    # Cache the (slow) Telegram existence check in the session for 5 minutes
    # so the send-code / redirect / verify steps don't each repeat it.
    checked = request.session.get("download_checked") or {}
    checked_at = checked.get(str(message_id))
    if not checked_at or time.time() - checked_at > 300:
        if not file_exists(storage, message_id):
            raise Http404("File not found")
        checked[str(message_id)] = time.time()
        request.session["download_checked"] = checked

    try:
        entry = find_entry(storage, message_id)
    except Exception:
        entry = None
    enc = (entry or {}).get("enc") or {}
    encrypted = bool(entry and entry.get("encrypted"))
    e2e_meta = enc
    is_e2e = bool(enc.get("e2e"))
    is_system = bool(enc.get("system"))
    user_locked = bool(encrypted and not is_e2e and not is_system)

    error = None
    if request.method == "POST":
        if request.POST.get("action") == "send":
            if send_login_otp(request, email, purpose="download"):
                request.session["otp_message_id"] = message_id
                return redirect("files:download", message_id=message_id)
            error = "Unable to send a verification code. Please try again later."
        elif (request.session.get("otp_purpose") == "download"
              and request.session.get("otp_email") == email
              and request.session.get("otp_message_id") == message_id):
            if validate_otp(request, request.POST.get("otp", "")):
                clear_otp_session(request)
                # Server-side encrypted files: decrypt in this request.
                # System-encrypted files use the internal key transparently;
                # only user-locked files require a password.
                if encrypted and not is_e2e:
                    pw = request.POST.get("password") or None
                    if is_system:
                        pw = _storage_key(user)
                    return _verified_download(request, storage, message_id, pw, user_locked=user_locked)
                # One-time flag lets the download endpoint serve the file;
                # the interstitial page then returns the user to the dashboard.
                # E2E passphrases never reach the server (browser sessionStorage).
                request.session[f"download_ok_{message_id}"] = time.time()
                return render(request, "download_start.html", {
                    "message_id": message_id,
                    "file_name": (entry or {}).get("name") or "file",
                    "download_url": reverse("files:download_file", args=[message_id]),
                    "e2e": is_e2e,
                    "e2e_meta_json": json.dumps(e2e_meta) if is_e2e else "{}",
                })
            error = "Invalid or expired code."
        else:
            error = "Request a verification code for this file first."
    return render(request, "download_otp.html", {
        "message_id": message_id, "error": error, "encrypted": user_locked, "e2e": is_e2e,
        "code_sent": request.session.get("otp_purpose") == "download"
        and request.session.get("otp_email") == email
        and request.session.get("otp_message_id") == message_id,
    })


def _verified_download(request, storage, message_id, password, user_locked=True):
    """Serve a server-side-encrypted file in the verify request itself.

    The password is used once and never stored (not in the session either).
    """
    temp = tempfile.TemporaryFile()
    transfer = False
    try:
        try:
            name = download_file(storage, int(message_id), temp, password=password)
        except BadFilePassword:
            temp.close()
            return render(request, "download_otp.html", {
                "message_id": message_id, "error": "Invalid file password.",
                "encrypted": bool(user_locked), "e2e": False, "code_sent": False,
            })
        if not name:
            raise Http404("Download failed")
        temp.seek(0)
        response = FileResponse(temp, as_attachment=True, filename=name)
        transfer = True
        return response
    finally:
        if not transfer:
            temp.close()


@login_required
def download_file_view(request, message_id):
    """Serve the file once after OTP verification (see download_view)."""
    flag_key = f"download_ok_{message_id}"
    granted_at = request.session.get(flag_key)
    if not granted_at or time.time() - granted_at > 120:
        return redirect("files:download", message_id=message_id)
    request.session.pop(flag_key, None)  # single use

    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    temp = tempfile.TemporaryFile()
    transfer = False
    try:
        try:
            try:
                entry = find_entry(storage, message_id)
            except Exception:
                entry = None
            enc = (entry or {}).get("enc") or {}
            is_e2e = bool(enc.get("e2e"))
            is_system = bool(enc.get("system"))
            # E2E files are served as ciphertext; the browser decrypts them.
            # System-encrypted files are decrypted transparently for the owner.
            pw = _storage_key(user) if is_system else None
            name = download_file(storage, int(message_id), temp, password=pw, raw=is_e2e)
        except BadFilePassword:
            temp.close()
            messages.error(request, "Invalid file password.")
            return redirect("files:download", message_id=message_id)
        if not name:
            raise Http404("Download failed")
        temp.seek(0)
        response = FileResponse(temp, as_attachment=True, filename=name)
        transfer = True
        return response
    finally:
        if not transfer:
            temp.close()


@login_required
def raw_file_view(request, message_id):
    """Serve stored ciphertext for browser-side E2E preview decryption."""
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    try:
        entry = find_entry(storage, message_id)
    except Exception:
        entry = None
    if not entry or not (entry.get("enc") or {}).get("e2e"):
        raise Http404("File not found.")
    temp = tempfile.TemporaryFile()
    try:
        name = download_file(storage, int(message_id), temp, raw=True)
        if not name:
            raise Http404("File not found.")
        temp.seek(0)
        response = FileResponse(temp, as_attachment=True, filename=name + ".enc")
        response["Content-Type"] = "application/octet-stream"
        return response
    except Http404:
        temp.close()
        raise


@login_required
def preview_view(request, message_id):
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email})
    if not user:
        return redirect("accounts:login")
    # End-to-end encrypted files are decrypted in the browser, never here.
    try:
        entry = find_entry(_storage_for_user(user), message_id)
    except Exception:
        entry = None
    enc = (entry or {}).get("enc") or {}
    if entry and enc.get("e2e"):
        return render(request, "e2e_preview.html", {
            "file_name": entry.get("name") or "file",
            "mime_type": entry.get("mime_type") or "application/octet-stream",
            "enc_meta_json": json.dumps(enc),
            "raw_url": reverse("files:raw", args=[message_id]),
            "message_id": message_id,
        })
    # The password is used for this request only and never stored.
    post_password = (request.POST.get("password") or None) if request.method == "POST" else None
    # System-encrypted files are decrypted transparently for the owner.
    if enc.get("system") and not post_password:
        post_password = _storage_key(user)
    # get_file_preview already verifies the message exists in this user's channel.
    try:
        data = get_file_preview(_storage_for_user(user), message_id, password=post_password)
    except BadFilePassword:
        return render(request, "password_prompt.html", {
            "heading": "Encrypted file", "error": "Invalid file password.",
            "message_id": message_id,
        })
    except (TimeoutError, OSError) as exc:
        logger.warning("Preview timed out for message %s: %s", message_id, exc)
        return render(request, "preview_file.html", {
            "preview": {
                "type": "error",
                "name": (entry or {}).get("name") or "file",
                "message": "Preview is taking too long on the server. Please use Download instead.",
            },
            "message_id": message_id,
        })
    if not data:
        raise Http404("File not found or preview not available.")
    if data["type"] == "password_required":
        return render(request, "password_prompt.html", {"heading": "Encrypted file", "message_id": message_id})
    response = _serve_preview_data(data)
    if response is not None:
        return response
    return render(request, "preview_file.html", {"preview": data, "message_id": message_id})


@login_required
def delete_view(request, message_id):
    """Permanently delete a file (and all its parts) from Telegram."""
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    # Permanent delete must work for trashed files too, so look the entry up
    # in the listing (which includes trashed files) instead of file_exists.
    try:
        entry = find_entry(storage, message_id)
    except Exception:
        entry = None
    if not entry:
        raise Http404("File not found.")
    try:
        deleted = delete_file(storage, message_id)
    except TelegramSetupRequired:
        messages.error(request, "Telegram storage is not connected.")
        return redirect("files:list")
    except Exception:
        logger.exception("Telegram delete failed")
        messages.error(request, "Unable to delete the file. Please try again.")
        return redirect("files:list")
    if deleted:
        checked = request.session.get("download_checked") or {}
        checked.pop(str(message_id), None)
        request.session["download_checked"] = checked
        messages.success(request, "File deleted.")
    else:
        messages.error(request, "Unable to delete the file. Please try again.")
    return redirect("files:list")


def _hash_secret(secret, salt, iterations=600_000):
    return hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, iterations).hex()


@login_required
def file_meta_view(request, message_id):
    """Rename / star / folder / trash / restore / share / copy via manifest edits."""
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    action = request.POST.get("action", "")
    try:
        if action == "rename":
            new_name = (request.POST.get("new_name") or "").strip()
            if not new_name or len(new_name) > 200 or "/" in new_name or "\\" in new_name:
                messages.error(request, "Enter a valid file name.")
            elif update_file_meta(storage, message_id, name=new_name):
                messages.success(request, "File renamed.")
        elif action == "star":
            entry = find_entry(storage, message_id)
            if entry and update_file_meta(storage, message_id, starred=not entry.get("starred")):
                messages.success(request, "Updated.")
        elif action == "folder":
            folder = (request.POST.get("folder") or "").strip()
            if update_file_meta(storage, message_id, folder=folder):
                messages.success(request, "Moved.")
        elif action == "trash":
            if update_file_meta(storage, message_id, trashed=True):
                messages.success(request, "Moved to trash.")
        elif action == "restore":
            if update_file_meta(storage, message_id, trashed=False):
                messages.success(request, "Restored.")
                return redirect("files:list")
        elif action == "share_create":
            try:
                target_entry = find_entry(storage, message_id)
            except Exception:
                target_entry = None
            if target_entry and (target_entry.get("enc") or {}).get("e2e"):
                messages.error(request, "End-to-end encrypted files can't be shared by link. Download and share a copy if needed.")
            else:
                # Share links always expire within 24 hours.
                try:
                    hours = int(request.POST.get("hours") or 24)
                except ValueError:
                    hours = 24
                hours = max(1, min(hours, 24))
                now = time.time()
                share = {
                    "token": secrets.token_urlsafe(24),
                    "created_at": now,
                    "expires_at": now + hours * 3600,
                    "pw_hash": None, "pw_salt": None, "pw_iters": 600_000,
                }
                password = request.POST.get("password") or ""
                if password:
                    salt = secrets.token_bytes(16)
                    share["pw_salt"] = salt.hex()
                    share["pw_hash"] = _hash_secret(password, salt, share["pw_iters"])
                if update_file_meta(storage, message_id, share=share):
                    messages.success(request, "Share link created.")
        elif action == "share_revoke":
            if update_file_meta(storage, message_id, share=None):
                messages.success(request, "Share link revoked.")
        elif action == "lock":
            password = request.POST.get("password") or ""
            if not password:
                messages.error(request, "Enter a password to lock the file.")
            elif lock_file(storage, message_id, password, internal_key=_storage_key(user)):
                messages.success(request, "File locked.")
            else:
                messages.error(request, "This file cannot be locked.")
        elif action == "unlock":
            password = request.POST.get("password") or ""
            try:
                if unlock_file(storage, message_id, password, internal_key=_storage_key(user)):
                    messages.success(request, "File unlocked.")
                else:
                    messages.error(request, "This file cannot be unlocked here.")
            except BadFilePassword:
                messages.error(request, "Invalid file password.")
        elif action == "copy":
            target_email = (request.POST.get("target_email") or "").strip().lower()
            target = users_collection.find_one({"email": target_email, "is_verified": True})
            if not target or target_email == email or target.get("disabled"):
                messages.error(request, "Choose a valid user to copy to.")
            else:
                new_id = copy_file(storage, _storage_for_user(target, create=True), message_id)
                messages.success(request, "Copied." if new_id else "Unable to copy the file.")
        else:
            messages.error(request, "Unknown action.")
    except TelegramSetupRequired:
        messages.error(request, "Telegram storage is not connected.")
    except BadFilePassword:
        messages.error(request, "Encrypted files cannot be copied without the password.")
    except Exception:
        logger.exception("File metadata update failed")
        messages.error(request, "Unable to update the file. Please try again.")
    if action == "restore":
        return redirect("files:list")
    return redirect("files:list")


@login_required
def bulk_meta_view(request):
    """Apply a metadata action (star/unstar/folder/trash/restore) to many files."""
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    action = request.POST.get("action", "")
    changes = {
        "star": {"starred": True},
        "unstar": {"starred": False},
        "folder": {"folder": (request.POST.get("folder") or "").strip()},
        "trash": {"trashed": True},
        "restore": {"trashed": False},
    }.get(action)
    if changes is None:
        messages.error(request, "Unknown action.")
        return redirect("files:list")
    count = 0
    for raw_id in request.POST.getlist("file_ids"):
        try:
            message_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        try:
            if update_file_meta(storage, message_id, **changes):
                count += 1
        except Exception:
            logger.exception("Bulk meta update failed for file %s", message_id)
    messages.success(request, f"Updated {count} file(s).")
    return redirect("files:list")


@login_required
def bulk_delete_view(request):
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    count = 0
    for raw_id in request.POST.getlist("file_ids"):
        try:
            message_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        try:
            if file_exists(storage, message_id) and delete_file(storage, message_id):
                count += 1
        except Exception:
            logger.exception("Bulk delete failed for file %s", message_id)
    messages.success(request, f"Deleted {count} file(s).")
    return redirect("files:list")


@login_required
def bulk_download_view(request):
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    temp = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
            added = 0
            for raw_id in request.POST.getlist("file_ids"):
                try:
                    message_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                buffer = io.BytesIO()
                try:
                    try:
                        entry = find_entry(storage, message_id)
                    except Exception:
                        entry = None
                    enc = (entry or {}).get("enc") or {}
                    pw = _storage_key(user) if enc.get("system") else None
                    name = download_file(storage, message_id, buffer, password=pw)
                    if name:
                        archive.writestr(name, buffer.getvalue())
                        added += 1
                except BadFilePassword:
                    messages.warning(request, "Password-locked files were skipped in the ZIP download.")
                finally:
                    buffer.seek(0)
                    buffer.truncate(0)
                    buffer.close()
        if not added:
            temp.close()
            messages.error(request, "No files could be added to the ZIP.")
            return redirect("files:list")
        temp.seek(0)
        return FileResponse(temp, as_attachment=True, filename="telegram-drive-files.zip")
    except Exception:
        logger.exception("Bulk download failed")
        temp.close()
        messages.error(request, "Unable to create the ZIP download.")
        return redirect("files:list")


@login_required
def own_encryption_key_view(request):
    """GET: own wrapping salt/wrapped master key (for browser unwrap).

    POST: enroll a wrapped master key (only while none is enrolled yet).
    The master key itself is generated/unwrapped in the browser using the
    account password; the server only ever stores the wrapped form.
    """
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return JsonResponse({"error": "Unauthorized."}, status=401)
    if request.method == "POST":
        if user.get("wrapped_master_key"):
            return JsonResponse({"error": "Encryption key already enrolled."}, status=409)
        salt_b64 = request.POST.get("salt") or ""
        wrapped_b64 = request.POST.get("wrapped") or ""
        try:
            if len(base64.b64decode(salt_b64, validate=True)) != 16 or \
                    len(base64.b64decode(wrapped_b64, validate=True)) != 60:
                raise ValueError("bad lengths")
        except Exception:
            return JsonResponse({"error": "Invalid encryption key material."}, status=400)
        users_collection.update_one(
            {"email": email}, {"$set": {"enc_salt": salt_b64, "wrapped_master_key": wrapped_b64}})
        logger.info("E2E master key enrolled for user %s", email)
        return JsonResponse({"enrolled": True})
    if user.get("wrapped_master_key"):
        return JsonResponse({
            "enrolled": True,
            "salt": user.get("enc_salt") or "",
            "wrapped": user.get("wrapped_master_key") or "",
        })
    return JsonResponse({"enrolled": False})


@login_required
def locker_view(request):
    """Section listing locked (encrypted) files and their key material.

    Keys are only ever unwrapped/derived in the browser; the server renders
    wrapped keys and public salts/nonces, never plaintext keys.
    """
    email = request.session.get("user_email")
    user = users_collection.find_one({"email": email}) if email else None
    if not user:
        return redirect("accounts:login")
    storage = _storage_for_user(user)
    try:
        entries = list_files(storage)
    except TelegramSetupRequired:
        entries = []
        messages.warning(request, "Telegram storage is not connected.")
    locked = []
    for entry in entries:
        if not entry.get("encrypted") or entry.get("trashed"):
            continue
        enc = entry.get("enc") or {}
        if enc.get("e2e") == 2:
            kind = "Auto E2E"
        elif enc.get("e2e"):
            kind = "Passphrase E2E"
        else:
            kind = "Password locked"
        locked.append({
            "id": entry["id"], "name": entry.get("name"), "size": entry.get("size"),
            "date": entry.get("date"), "kind": kind, "enc": enc,
        })
    return render(request, "locker.html", {
        "locked_files": locked,
        "locker_json": json.dumps([{**f, "date": f["date"].isoformat() if f["date"] else None} for f in locked]),
    })


# --- Public share links ------------------------------------------------------
def _find_shared(token):
    for owner in users_collection.find({"is_verified": True, "disabled": {"$ne": True}}):
        storage = _storage_for_user(owner)
        for entry in _entries(storage):
            share = entry.get("share") or {}
            if share.get("token") == token:
                now = time.time()
                expires = share.get("expires_at")
                if expires and now > float(expires):
                    return None
                # Safety net for links minted without a 24h expiry.
                created = share.get("created_at")
                if created and now > float(created) + 24 * 3600:
                    return None
                return owner, storage, entry
    return None


def _share_password_ok(request, token, share):
    """Return True if no password is needed or the session password matches."""
    if not share.get("pw_hash"):
        return True
    password = request.session.get(f"share_pw_{token}") or ""
    candidate = _hash_secret(password, bytes.fromhex(share["pw_salt"]),
                             int(share.get("pw_iters") or 200_000)) if password else ""
    return bool(candidate) and candidate == share["pw_hash"]


def _share_gate(request, found, token):
    owner, storage, entry = found
    share = entry.get("share") or {}
    if request.method == "POST" and "password" in request.POST:
        request.session[f"share_pw_{token}"] = request.POST.get("password") or ""
        return redirect("shared_file", token=token)
    if not _share_password_ok(request, token, share):
        return render(request, "password_prompt.html", {
            "heading": "Password required", "share_token": token,
            "error": "Enter the share password." if request.method == "POST" else None,
        })
    return None


def shared_file_view(request, token):
    found = _find_shared(token)
    if not found:
        raise Http404("Share link not found or expired.")
    gate = _share_gate(request, found, token)
    if gate is not None:
        return gate
    owner, storage, entry = found
    enc = (entry.get("enc") or {})
    if enc.get("e2e"):
        return render(request, "preview_file.html", {
            "preview": {
                "type": "error",
                "name": entry.get("name") or "file",
                "message": "This file is end-to-end encrypted and can't be opened from a share link.",
            },
            "message_id": entry["id"],
            "shared_token": token,
        })
    password = request.session.get(f"share_pw_{token}") or None
    if enc.get("system") and not password:
        password = _storage_key(owner)
    try:
        data = get_file_preview(storage, entry["id"], password=password)
    except BadFilePassword:
        request.session.pop(f"share_pw_{token}", None)
        return render(request, "password_prompt.html", {
            "heading": "Password required", "share_token": token, "error": "Invalid file password.",
        })
    if not data:
        raise Http404("File not found.")
    if data["type"] == "password_required":
        return render(request, "password_prompt.html", {"heading": "Password required", "share_token": token})
    response = _serve_preview_data(data)
    if response is not None:
        return response
    return render(request, "preview_file.html", {"preview": data, "message_id": entry["id"], "shared_token": token})


def shared_download_view(request, token):
    found = _find_shared(token)
    if not found:
        raise Http404("Share link not found or expired.")
    gate = _share_gate(request, found, token)
    if gate is not None:
        return gate
    owner, storage, entry = found
    enc = (entry.get("enc") or {})
    if enc.get("e2e"):
        raise Http404("End-to-end encrypted files can't be downloaded from a share link.")
    temp = tempfile.TemporaryFile()
    try:
        try:
            pw = request.session.get(f"share_pw_{token}") or None
            if enc.get("system") and not pw:
                pw = _storage_key(owner)
            name = download_file(storage, entry["id"], temp, password=pw)
        except BadFilePassword:
            temp.close()
            return render(request, "password_prompt.html", {
                "heading": "Password required", "share_token": token, "error": "Invalid file password.",
            })
        if not name:
            raise Http404("Download failed")
        temp.seek(0)
        return FileResponse(temp, as_attachment=True, filename=name)
    except Http404:
        temp.close()
        raise


# --- API key management (session) --------------------------------------------
@login_required
def generate_api_key_view(request):
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    token = secrets.token_urlsafe(32)
    # Only the SHA-256 hash is stored; the plaintext key is shown once in
    # this response and never written to the session or database.
    users_collection.update_one({"email": email}, {"$set": {"api_key_hash": hashlib.sha256(token.encode()).hexdigest()}})
    logger.info("API key generated for user %s", email)
    return render(request, "api_key_created.html", {"api_key": token})


@login_required
def revoke_api_key_view(request):
    if request.method != "POST":
        return redirect("files:list")
    email = request.session.get("user_email")
    users_collection.update_one({"email": email}, {"$unset": {"api_key_hash": ""}})
    logger.info("API key revoked for user %s", email)
    messages.success(request, "API key revoked.")
    return redirect("files:list")


# --- Admin ---------------------------------------------------------------------
def _is_admin(request):
    admin_email = (getattr(settings, "TELEGRAM_ADMIN_EMAIL", "") or "").strip().lower()
    return bool(admin_email) and (request.session.get("user_email") or "").lower() == admin_email


@login_required
def admin_view(request):
    if not _is_admin(request):
        return HttpResponseForbidden("Forbidden")
    if request.method == "POST":
        target_email = (request.POST.get("email") or "").strip().lower()
        action = request.POST.get("action", "")
        if target_email and target_email != request.session.get("user_email"):
            if action == "disable":
                users_collection.update_one({"email": target_email}, {"$set": {"disabled": True}})
                logger.info("Admin %s disabled user %s", request.session.get("user_email"), target_email)
                messages.success(request, "User disabled.")
            elif action == "enable":
                users_collection.update_one({"email": target_email}, {"$set": {"disabled": False}})
                logger.info("Admin %s enabled user %s", request.session.get("user_email"), target_email)
                messages.success(request, "User enabled.")
        return redirect("admin_drive")

    rows = []
    for user in users_collection.find({}):
        storage = _storage_for_user(user)
        entries = _entries(storage)
        rows.append({
            "email": user.get("email"),
            "username": user.get("username", ""),
            "is_verified": bool(user.get("is_verified")),
            "disabled": bool(user.get("disabled")),
            "file_count": len([e for e in entries if not e.get("trashed")]),
            "storage_used": _storage_used(entries),
            "has_channel": bool(storage),
        })
    return render(request, "admin.html", {"rows": rows, "total_users": len(rows)})
