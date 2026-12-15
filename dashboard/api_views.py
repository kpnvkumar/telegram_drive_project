"""Small REST API authenticated with a per-user API key.

Auth: header `X-API-Key: <key>` or `Authorization: Bearer <key>`.
Endpoints: GET/POST /api/files/, GET /api/files/<id>/download|preview/,
DELETE /api/files/<id>/, POST /api/files/<id>/copy/
"""
import hashlib
import tempfile

from django.conf import settings
from django.http import FileResponse, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from accounts.db import users_collection
from accounts.storage import ensure_user_channel
from accounts.telegram_service import (
    MAX_UPLOAD_SIZE, BadFilePassword, TelegramSetupRequired, copy_file,
    delete_file, download_file, find_entry, get_file_preview, list_files, upload_file,
)
from dashboard.views import _serve_preview_data, _storage_for_user


def _api_user(request):
    key = request.headers.get("X-API-Key") or ""
    auth = request.headers.get("Authorization") or ""
    if not key and auth.lower().startswith("bearer "):
        key = auth[7:].strip()
    if not key:
        return None
    user = users_collection.find_one({"api_key_hash": hashlib.sha256(key.encode()).hexdigest()})
    if not user or user.get("disabled"):
        return None
    return user


def _entry_json(entry):
    return {
        "id": entry["id"],
        "name": entry.get("name"),
        "size": entry.get("size"),
        "date": entry["date"].isoformat() if entry.get("date") else None,
        "mime_type": entry.get("mime_type"),
        "sha256": entry.get("sha"),
        "folder": entry.get("folder") or "",
        "starred": bool(entry.get("starred")),
        "encrypted": bool(entry.get("encrypted")),
        "is_previewable": bool(entry.get("is_previewable")),
    }


def _unauthorized():
    return JsonResponse({"error": "Invalid or missing API key."}, status=401)


@csrf_exempt
def api_files_view(request):
    user = _api_user(request)
    if not user:
        return _unauthorized()
    storage = _storage_for_user(user)
    if request.method == "GET":
        entries = list_files(storage)
        folder = request.GET.get("folder")
        trash = request.GET.get("trash") == "1"
        files = [e for e in entries if bool(e.get("trashed")) == trash]
        if folder is not None:
            files = [e for e in files if (e.get("folder") or "") == folder]
        return JsonResponse({"files": [_entry_json(e) for e in files]})
    if request.method == "POST":
        uploaded = request.FILES.get("file")
        if not uploaded:
            return JsonResponse({"error": "No file provided."}, status=400)
        if uploaded.size > MAX_UPLOAD_SIZE:
            return JsonResponse({"error": "Uploads are limited to 50 MB."}, status=400)
        quota = getattr(settings, "TELEGRAM_DRIVE_QUOTA_BYTES", 0)
        entries = list_files(storage)
        used = sum(e.get("size") or 0 for e in entries if not e.get("trashed"))
        if quota and used + uploaded.size > quota:
            return JsonResponse({"error": "Storage quota exceeded."}, status=403)
        try:
            storage = _storage_for_user(user, create=True)
            new_id = upload_file(
                storage, uploaded, uploaded.name,
                folder=(request.POST.get("folder") or "").strip(),
                encrypt_password=request.POST.get("encrypt_password") or None,
            )
        except TelegramSetupRequired:
            return JsonResponse({"error": "Telegram storage is not connected."}, status=503)
        except Exception:
            return JsonResponse({"error": "Upload failed."}, status=500)
        entry = find_entry(storage, new_id)
        return JsonResponse({"id": new_id, "name": uploaded.name,
                             "entry": _entry_json(entry) if entry else None}, status=201)
    return JsonResponse({"error": "Method not allowed."}, status=405)


@csrf_exempt
def api_file_download_view(request, message_id):
    user = _api_user(request)
    if not user:
        return _unauthorized()
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    storage = _storage_for_user(user)
    temp = tempfile.TemporaryFile()
    try:
        try:
            name = download_file(storage, int(message_id), temp,
                                 password=request.headers.get("X-File-Password") or None)
        except BadFilePassword:
            temp.close()
            return JsonResponse({"error": "Invalid file password."}, status=401)
        if not name:
            temp.close()
            return JsonResponse({"error": "File not found."}, status=404)
        temp.seek(0)
        return FileResponse(temp, as_attachment=True, filename=name)
    except Exception:
        temp.close()
        return JsonResponse({"error": "Download failed."}, status=500)


@csrf_exempt
def api_file_preview_view(request, message_id):
    user = _api_user(request)
    if not user:
        return _unauthorized()
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    storage = _storage_for_user(user)
    try:
        data = get_file_preview(storage, int(message_id),
                                password=request.headers.get("X-File-Password") or None)
    except BadFilePassword:
        return JsonResponse({"error": "Invalid file password."}, status=401)
    if not data:
        return JsonResponse({"error": "File not found."}, status=404)
    if data["type"] == "password_required":
        return JsonResponse({"error": "File is encrypted; send X-File-Password header.", "password_required": True}, status=401)
    response = _serve_preview_data(data)
    if response is not None:
        return response
    return JsonResponse({
        "type": data["type"], "name": data.get("name"), "size": data.get("size"),
        "mime_type": data.get("mime_type"), "error": data.get("error") or "Preview not available.",
        "content": data.get("content"),
    })


@csrf_exempt
def api_file_delete_view(request, message_id):
    user = _api_user(request)
    if not user:
        return _unauthorized()
    if request.method != "DELETE":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    storage = _storage_for_user(user)
    try:
        deleted = delete_file(storage, int(message_id))
    except TelegramSetupRequired:
        return JsonResponse({"error": "Telegram storage is not connected."}, status=503)
    if not deleted:
        return JsonResponse({"error": "File not found."}, status=404)
    return JsonResponse({"deleted": True})


@csrf_exempt
def api_file_copy_view(request, message_id):
    user = _api_user(request)
    if not user:
        return _unauthorized()
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    target_email = (request.POST.get("to_email") or "").strip().lower()
    target = users_collection.find_one({"email": target_email, "is_verified": True})
    if not target or target.get("disabled"):
        return JsonResponse({"error": "Target user not found."}, status=400)
    storage = _storage_for_user(user)
    try:
        new_id = copy_file(storage, _storage_for_user(target, create=True), int(message_id))
    except BadFilePassword:
        return JsonResponse({"error": "Encrypted files cannot be copied without the password."}, status=400)
    except Exception:
        return JsonResponse({"error": "Copy failed."}, status=500)
    if not new_id:
        return JsonResponse({"error": "File not found."}, status=404)
    return JsonResponse({"id": new_id}, status=201)
