"""Private Telegram channels owned by the configured phone account.

Files live only in Telegram. Uploads are split into buffered parts uploaded
in parallel, plus a small manifest message recording the part IDs and file
metadata (name, folder, star, trash flag, shareable token, encryption info,
checksums). Manifest fields are edited in place for rename/star/folder/
trash/share operations, so no per-file metadata is stored in MongoDB.
"""
import asyncio
import base64
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import threading
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

logger = logging.getLogger(__name__)
MAX_UPLOAD_SIZE = 50 * 1024 * 1024
MAX_PREVIEW_SIZE = 10 * 1024 * 1024
UPLOAD_PARTS = 5
LIST_CACHE_TTL_SECONDS = 30
SAFE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MEDIA_TYPES = {"video/mp4", "video/webm", "audio/mpeg", "audio/ogg", "audio/x-wav", "audio/wav"}
TEXT_EXTENSIONS = (
    ".txt", ".md", ".py", ".json", ".xml", ".html", ".css", ".js",
    ".log", ".csv", ".yaml", ".yml",
)
PBKDF2_ITERATIONS = 600_000


class TelegramFileTooLarge(Exception):
    pass


class TelegramSetupRequired(Exception):
    """The server's Telegram phone account needs to be configured."""


class TelegramPartMissing(Exception):
    """A buffered part of a split file could not be found in Telegram."""


class BadFilePassword(Exception):
    pass


# --- Persistent client on a dedicated event-loop thread -------------------
_client = None
_loop = None
_loop_lock = threading.Lock()
_list_cache = {}
_list_cache_lock = threading.Lock()


def _ensure_loop():
    global _loop
    if _loop is not None:
        return _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            thread = threading.Thread(target=_loop.run_forever, daemon=True, name="telegram-loop")
            thread.start()
    return _loop


def _reset_client():
    """Drop the cached Telegram client so a stuck connection can recover."""
    global _client
    client = _client
    _client = None
    if client is not None:
        try:
            asyncio.run_coroutine_threadsafe(client.disconnect(), _ensure_loop())
        except Exception:
            pass


def _run(coro, timeout=60):
    future = asyncio.run_coroutine_threadsafe(coro, _ensure_loop())
    try:
        return future.result(timeout=timeout)
    except Exception:
        future.cancel()
        _reset_client()
        raise


def _make_client():
    if not settings.TELEGRAM_API_ID or not settings.TELEGRAM_API_HASH:
        raise TelegramSetupRequired("Configure TELEGRAM_API_ID and TELEGRAM_API_HASH.")
    env_session = getattr(settings, "TELEGRAM_SESSION_ENCRYPTED", "") or ""
    if env_session:
        stored = env_session.strip()
    else:
        path = Path(settings.TELEGRAM_SESSION + ".string")
        try:
            stored = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise TelegramSetupRequired("Run manage.py telegram_login to connect the Telegram phone account.") from exc
    session = stored
    session_key = getattr(settings, "TELEGRAM_SESSION_KEY", "") or ""
    if session_key:
        # Session file is encrypted at rest (Fernet); the key lives only in
        # the environment, so a leaked session file alone is useless.
        try:
            from cryptography.fernet import Fernet
            session = Fernet(session_key.encode()).decrypt(stored.encode()).decode()
        except Exception as exc:
            raise TelegramSetupRequired(
                "Telegram session file could not be decrypted with TELEGRAM_SESSION_KEY. "
                "Re-run telegram_login after fixing the key.") from exc
    return TelegramClient(StringSession(session), int(settings.TELEGRAM_API_ID), settings.TELEGRAM_API_HASH)


async def _get_client():
    global _client
    if _client is not None and _client.is_connected():
        return _client
    _client = _make_client()
    await _client.connect()
    if not await _client.is_user_authorized():
        await _client.disconnect()
        _client = None
        raise TelegramSetupRequired("Telegram session expired. Run manage.py telegram_login again.")
    return _client


def _peer(locator):
    if not isinstance(locator, dict) or locator.get("type") != "phone_channel":
        raise RuntimeError("This account has no phone-owned Telegram channel.")
    return types.InputPeerChannel(int(locator["id"]), int(locator["access_hash"]))


def _valid_locator(locator):
    return isinstance(locator, dict) and locator.get("type") == "phone_channel"


def _cache_key(locator):
    return (locator.get("id"), locator.get("access_hash"))


def _invalidate_listing(locator):
    with _list_cache_lock:
        _list_cache.pop(_cache_key(locator), None)


async def _create_channel(username):
    name = re.sub(r"[\r\n<>]", "", str(username)).strip()[:100] or "user"
    client = await _get_client()
    result = await client(functions.channels.CreateChannelRequest(
        title=f"{name} - Drive", about="Private Telegram Drive storage", megagroup=False
    ))
    channel = result.chats[0]
    return {"type": "phone_channel", "id": channel.id,
            "access_hash": channel.access_hash, "name": channel.title}


def get_channel_id(username):
    return _run(_create_channel(username))


# --- Buffers / encryption ---------------------------------------------------
def _release_buffer(buffer):
    try:
        buffer.seek(0)
        buffer.truncate(0)
    finally:
        buffer.close()


def _buffer_upload(uploaded_file):
    """Stream an upload into part buffers, hashing in the same single pass."""
    total = uploaded_file.size or 0
    if total == 0:
        return [io.BytesIO(b"")], hashlib.sha256(b"").hexdigest()
    count = min(UPLOAD_PARTS, total)
    chunk_size = -(-total // count)
    uploaded_file.seek(0)
    hasher = hashlib.sha256()
    buffers = []
    remaining = total
    while remaining > 0:
        chunk = uploaded_file.read(min(chunk_size, remaining))
        if not chunk:
            break
        hasher.update(chunk)
        buffers.append(io.BytesIO(chunk))
        remaining -= len(chunk)
        del chunk
    return buffers, hasher.hexdigest()


def _derive_key(password, salt, iterations=PBKDF2_ITERATIONS):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, dklen=32)


def _encrypt_data(data, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _derive_key(password, salt)
    cipher = AESGCM(key).encrypt(nonce, data, None)
    meta = {
        "salt": base64.b64encode(salt).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "iters": PBKDF2_ITERATIONS,
    }
    return cipher, meta


def _decrypt_data(cipher, enc_meta, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag
    if not password or not enc_meta:
        raise BadFilePassword()
    salt = base64.b64decode(enc_meta["salt"])
    nonce = base64.b64decode(enc_meta["nonce"])
    key = _derive_key(password, salt, int(enc_meta.get("iters", PBKDF2_ITERATIONS)))
    try:
        return AESGCM(key).decrypt(nonce, cipher, None)
    except InvalidTag as exc:
        raise BadFilePassword() from exc


def _split_into_buffers(data, parts=UPLOAD_PARTS):
    if not data:
        return [io.BytesIO(b"")]
    count = min(parts, len(data))
    size = -(-len(data) // count)
    return [io.BytesIO(data[i:i + size]) for i in range(0, len(data), size)]


def _part_caption(group_id, index, total_parts, file_name, total_size, chunk_sha, original_sha):
    return json.dumps({
        "tgd": 1, "g": group_id, "p": index, "n": total_parts,
        "name": file_name, "total": total_size,
        "sha": chunk_sha, "osha": original_sha,
    }, separators=(",", ":"))


def _parse_caption(message):
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    try:
        meta = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("tgd") != 1 or "g" not in meta or "p" not in meta:
        return None
    return meta


def _parse_manifest(message):
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    try:
        meta = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("tgdm") != 1 or "parts" not in meta:
        return None
    return meta


async def _send_manifest(client, peer, parts, name, total, osha, folder="", enc=None):
    manifest = {
        "tgdm": 1, "g": uuid.uuid4().hex, "name": name, "total": total,
        "osha": osha, "n": len(parts), "parts": list(parts),
        "folder": folder or "", "starred": False, "trashed": False,
        "share": None, "enc": enc,
    }
    message = await client.send_message(peer, json.dumps(manifest, separators=(",", ":")))
    return message.id, manifest


async def _upload_parts(locator, buffers, file_name, total_size, original_sha, folder="", enc=None):
    client = await _get_client()
    peer = _peer(locator)
    group_id = uuid.uuid4().hex
    total_parts = len(buffers)

    async def send_one(index, buffer):
        view = buffer.getbuffer()
        try:
            chunk_sha = hashlib.sha256(view).hexdigest()
            chunk_size = len(view)
        finally:
            view.release()
        caption = _part_caption(group_id, index, total_parts, file_name, total_size, chunk_sha, original_sha)
        try:
            return await client.send_file(
                peer, buffer, force_document=True,
                file_size=chunk_size, part_size_kb=512,
                attributes=[types.DocumentAttributeFilename(file_name=f"{file_name}.part{index}")],
                caption=caption,
            )
        finally:
            _release_buffer(buffer)

    messages = await asyncio.gather(*(send_one(i + 1, buf) for i, buf in enumerate(buffers)))
    manifest_id, _ = await _send_manifest(
        client, peer, [m.id for m in messages], file_name, total_size, original_sha, folder, enc)
    return manifest_id


def _entry_mode(entry):
    enc = entry.get("enc") or {}
    if enc.get("e2e"):
        return "e2e"
    if enc.get("system"):
        return "system"
    if enc:
        return "password"
    return "plain"


def upload_file(locator, uploaded_file, file_name, folder="", encrypt_password=None, client_enc=None, system_encryption=False):
    """Upload buffered parts to Telegram.

    Modes: plain, server-side encrypted (encrypt_password), or client-side
    end-to-end encrypted (client_enc metadata; uploaded_file already holds
    ciphertext produced in the browser, so plaintext never reaches here).
    """
    if uploaded_file.size > MAX_UPLOAD_SIZE:
        raise TelegramFileTooLarge("Uploads are limited to 50 MB.")
    total_size = uploaded_file.size or 0
    buffers, uploaded_sha = _buffer_upload(uploaded_file)
    # For client-encrypted uploads the manifest records the plaintext hash
    # supplied by the browser; stored chunk hashes still cover the ciphertext.
    original_sha = (client_enc or {}).get("osha") or uploaded_sha
    mode = "e2e" if client_enc else ("server" if encrypt_password else "plain")
    try:
        # Deduplicate identical content already stored for this user (same mode).
        if _valid_locator(locator):
            try:
                existing = list_files(locator)
            except Exception:
                existing = []
            for entry in existing:
                if (entry.get("sha") == original_sha and not entry.get("trashed")
                        and _entry_mode(entry) == mode):
                    return _run(_send_manifest_for(
                        locator, entry["parts"], file_name, entry["size"],
                        original_sha, folder, entry.get("enc")))
        enc_meta = client_enc
        stored_size = total_size
        if encrypt_password:
            plain = b"".join(b.getvalue() for b in buffers)
            for b in buffers:
                _release_buffer(b)
            buffers.clear()
            cipher, enc_meta = _encrypt_data(plain, encrypt_password)
            if system_encryption:
                enc_meta["system"] = True
            else:
                enc_meta.pop("system", None)
            del plain
            stored_size = len(cipher)
            buffers = _split_into_buffers(cipher)
            del cipher
        return _run(_upload_parts(
            locator, buffers, file_name, stored_size, original_sha, folder, enc_meta), timeout=600)
    finally:
        for buffer in buffers:
            if not buffer.closed:
                _release_buffer(buffer)
        buffers.clear()
        _invalidate_listing(locator)


async def _send_manifest_for(locator, part_ids, name, total, osha, folder="", enc=None):
    client = await _get_client()
    manifest_id, _ = await _send_manifest(client, _peer(locator), part_ids, name, total, osha, folder, enc)
    return manifest_id


# --- Listing -----------------------------------------------------------------
def _file_entry(message_id, file_name, size, date, mime, sha=None, folder="", starred=False,
                trashed=False, encrypted=False, enc=None, parts=None, share=None):
    lower_name = file_name.lower()
    is_text = lower_name.endswith(TEXT_EXTENSIONS) or mime.startswith("text/")
    is_media = mime in MEDIA_TYPES
    limit = MAX_UPLOAD_SIZE if is_media else MAX_PREVIEW_SIZE
    return {
        "id": message_id,
        "name": file_name,
        "size": size,
        "date": date,
        "mime_type": mime,
        "sha": sha,
        "folder": folder or "",
        "starred": bool(starred),
        "trashed": bool(trashed),
        "encrypted": bool(encrypted),
        "enc": enc,
        "parts": list(parts or [message_id]),
        "share": share,
        "share_token": (share or {}).get("token") if isinstance(share, dict) else None,
        "is_text": is_text,
        "is_document": lower_name.endswith((".pdf", ".docx")),
        "is_previewable": size <= limit and (
            mime in SAFE_IMAGE_TYPES or mime in MEDIA_TYPES or is_text or lower_name.endswith((".pdf", ".docx"))
        ),
    }


async def _list_files(locator):
    client = await _get_client()
    peer = _peer(locator)
    plain_files = []
    groups = {}
    manifests = {}
    async for message in client.iter_messages(peer):
        manifest = _parse_manifest(message)
        if manifest:
            manifests[manifest.get("g")] = (message, manifest)
            continue
        if not message.file:
            continue
        meta = _parse_caption(message)
        if meta:
            group = groups.setdefault(meta["g"], {"meta": meta, "parts": {}})
            group["parts"][meta["p"]] = message
            continue
        file_name = message.file.name or f"file_{message.id}"
        mime = message.file.mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        plain_files.append(_file_entry(message.id, file_name, message.file.size or 0, message.date, mime))

    files = list(plain_files)
    handled_groups = set()
    for manifest_message, manifest in manifests.values():
        part_ids = manifest.get("parts") or []
        file_name = manifest.get("name") or "file"
        mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        enc = manifest.get("enc")
        files.append(_file_entry(
            manifest_message.id, file_name, manifest.get("total") or 0, manifest_message.date, mime,
            sha=manifest.get("osha"), folder=manifest.get("folder", ""),
            starred=manifest.get("starred"), trashed=manifest.get("trashed"),
            encrypted=bool(enc), enc=enc, parts=part_ids, share=manifest.get("share")))
        handled_groups.add(manifest.get("g"))
        # Caption group id differs for deduplicated manifests; also mark by parts below.
    for group_id, group in groups.items():
        meta, parts = group["meta"], group["parts"]
        if group_id in handled_groups:
            continue
        part_ids = [parts[i].id for i in sorted(parts)]
        if any(f["parts"] == part_ids for f in files):
            continue  # already represented by a (deduplicated) manifest
        if len(parts) == meta.get("n"):
            anchor = parts.get(1) or next(iter(parts.values()))
            file_name = meta.get("name") or "file"
            mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
            files.append(_file_entry(
                anchor.id, file_name, meta.get("total") or 0, anchor.date, mime,
                sha=meta.get("osha"), parts=part_ids))
    files.sort(key=lambda f: f["date"] or 0, reverse=True)
    return files


def list_files(locator):
    if not _valid_locator(locator):
        return []
    key = _cache_key(locator)
    now = time.time()
    with _list_cache_lock:
        cached = _list_cache.get(key)
    if cached and now - cached[0] < LIST_CACHE_TTL_SECONDS:
        return [dict(f) for f in cached[1]]
    files = _run(_list_files(locator))
    with _list_cache_lock:
        _list_cache[key] = (now, [dict(f) for f in files])
    return files


def find_entry(locator, anchor_id):
    for entry in list_files(locator):
        if entry["id"] == int(anchor_id):
            return entry
    return None


# --- Resolve a file (plain message, manifest, or legacy part group) -------
async def _resolve_group(client, locator, anchor_id, anchor=None):
    """Return (messages, metas, manifest) or (None, None, None)."""
    peer = _peer(locator)
    if anchor is None:
        anchor = await client.get_messages(peer, ids=int(anchor_id))
    if not anchor:
        return None, None, None
    manifest = _parse_manifest(anchor)
    if manifest:
        if manifest.get("trashed"):
            return None, None, manifest
        fetched = await client.get_messages(peer, ids=list(manifest["parts"]))
        by_id = {m.id: m for m in fetched if m and m.file}
        if any(pid not in by_id for pid in manifest["parts"]):
            raise TelegramPartMissing("A part of this file is missing in Telegram.")
        messages = [by_id[pid] for pid in manifest["parts"]]
        return messages, [_parse_caption(m) for m in messages], manifest
    if not anchor.file:
        return None, None, None
    anchor_meta = _parse_caption(anchor)
    if not anchor_meta:
        return [anchor], [None], None
    metas = {anchor_meta["p"]: anchor_meta}
    messages = {anchor_meta["p"]: anchor}
    async for message in client.iter_messages(peer):
        if message.id == anchor.id or not message.file:
            continue
        meta = _parse_caption(message)
        if meta and meta.get("g") == anchor_meta.get("g"):
            metas[meta["p"]] = meta
            messages[meta["p"]] = message
    if len(messages) != anchor_meta.get("n"):
        raise TelegramPartMissing("A part of this file is missing in Telegram.")
    order = sorted(messages)
    return [messages[i] for i in order], [metas[i] for i in order], None


async def _message_exists(locator, message_id):
    client = await _get_client()
    message = await client.get_messages(_peer(locator), ids=int(message_id))
    if not message:
        return False
    manifest = _parse_manifest(message)
    if manifest:
        return not manifest.get("trashed")
    return bool(message.file)


def file_exists(locator, message_id):
    if not _valid_locator(locator):
        return False
    return _run(_message_exists(locator, message_id))


async def _download_stored(client, locator, message_id):
    """Download stored bytes (decrypting if needed is left to caller).

    Returns (stored_bytes, manifest, original_name)."""
    messages, metas, manifest = await _resolve_group(client, locator, message_id)
    if not messages:
        return None, manifest, None
    if metas[0] is None:
        data = await client.download_media(messages[0], bytes)
        return data, manifest, messages[0].file.name
    chunks = await asyncio.gather(*(client.download_media(m, bytes) for m in messages))
    try:
        hasher = hashlib.sha256()
        for meta, chunk in zip(metas, chunks):
            if chunk is None or hashlib.sha256(chunk).hexdigest() != meta.get("sha"):
                return None, manifest, None
            hasher.update(chunk)
        stored = b"".join(chunks)
    finally:
        chunks.clear()
        del chunks
    name = (manifest or {}).get("name") or metas[0].get("name")
    return stored, manifest, name


async def _download_to(locator, message_id, target, password=None, raw=False):
    client = await _get_client()
    messages, metas, manifest = await _resolve_group(client, locator, message_id)
    if not messages:
        return None
    if metas[0] is None:  # plain single file
        if await client.download_media(messages[0], file=target) is None:
            return None
        return messages[0].file.name or f"download_{message_id}"
    chunks = []
    try:
        chunks = await asyncio.gather(*(client.download_media(m, bytes) for m in messages))
        hasher = hashlib.sha256()
        for meta, chunk in zip(metas, chunks):
            if chunk is None or hashlib.sha256(chunk).hexdigest() != meta.get("sha"):
                return None
            hasher.update(chunk)
        stored = b"".join(chunks)
    finally:
        chunks.clear()
        del chunks
    enc = (manifest or {}).get("enc")
    if enc and enc.get("e2e") == 2 and not raw:
        # Auto-E2E (master-key wrapped) files can only be decrypted in the
        # owner's browser; the server must never see the master key.
        raise BadFilePassword()
    if enc and raw:
        # Return stored ciphertext unchanged (browser-side decryption).
        target.write(stored)
        del stored
        return (manifest or {}).get("name") or metas[0].get("name") or f"download_{message_id}"
    if enc:
        stored = _decrypt_data(stored, enc, password)  # raises BadFilePassword
        if hashlib.sha256(stored).hexdigest() != (manifest or {}).get("osha"):
            raise BadFilePassword()
    elif hasher.hexdigest() != (manifest or metas[0]).get("osha"):
        return None
    target.write(stored)
    del stored
    return (manifest or {}).get("name") or metas[0].get("name") or f"download_{message_id}"


def download_file(locator, message_id, path, password=None, raw=False):
    return _run(_download_to(locator, message_id, path, password, raw), timeout=600)


async def _delete(locator, anchor_id):
    client = await _get_client()
    peer = _peer(locator)
    anchor = await client.get_messages(peer, ids=int(anchor_id))
    if not anchor:
        return False
    manifest = _parse_manifest(anchor)
    if manifest:
        # Deduplicated copies share parts: never delete a part still
        # referenced by another manifest in this channel.
        referenced_elsewhere = set()
        async for other in client.iter_messages(peer):
            if other.id == anchor.id:
                continue
            other_manifest = _parse_manifest(other)
            if other_manifest:
                referenced_elsewhere.update(other_manifest.get("parts") or [])
        ids = [pid for pid in (manifest.get("parts") or []) if pid not in referenced_elsewhere]
        ids.append(anchor.id)
    else:
        try:
            messages, _, _ = await _resolve_group(client, locator, anchor_id, anchor=anchor)
        except TelegramPartMissing:
            messages = [anchor]
        if not messages:
            return False
        ids = [m.id for m in messages]
    await client.delete_messages(peer, ids, revoke=True)
    return True


def delete_file(locator, message_id):
    """Delete a file (all its buffered parts + manifest) from Telegram."""
    if not _valid_locator(locator):
        return False
    deleted = _run(_delete(locator, message_id))
    if deleted:
        _invalidate_listing(locator)
    return deleted


# --- Manifest metadata edits (rename/star/folder/trash/share) -------------
async def _edit_manifest(locator, anchor_id, changes):
    client = await _get_client()
    peer = _peer(locator)
    anchor = await client.get_messages(peer, ids=int(anchor_id))
    manifest = _parse_manifest(anchor) if anchor else None
    if not manifest:
        return None
    manifest.update(changes)
    await client.edit_message(peer, anchor.id, json.dumps(manifest, separators=(",", ":")))
    return anchor.id


async def _ensure_manifest(locator, anchor_id):
    """Return (kind, manifest_id, info). Creates a manifest for legacy parts."""
    client = await _get_client()
    peer = _peer(locator)
    anchor = await client.get_messages(peer, ids=int(anchor_id))
    if not anchor:
        return ("missing", None, None)
    manifest = _parse_manifest(anchor)
    if manifest:
        return ("manifest", anchor.id, manifest)
    if not anchor.file:
        return ("missing", None, None)
    meta = _parse_caption(anchor)
    if meta:
        messages, metas, _ = await _resolve_group(client, locator, anchor_id, anchor=anchor)
        manifest_id, new_manifest = await _send_manifest(
            client, peer, [m.id for m in messages], meta.get("name") or "file",
            meta.get("total") or 0, meta.get("osha"))
        return ("manifest", manifest_id, new_manifest)
    name = anchor.file.name or f"file_{anchor_id}"
    return ("plain", None, {"name": name})


def update_file_meta(locator, anchor_id, **changes):
    """Update manifest fields; converts plain/legacy files when needed.

    Returns the (possibly new) file id, or None if the file is missing.
    """
    if not _valid_locator(locator):
        return None
    kind, manifest_id, info = _run(_ensure_manifest(locator, anchor_id))
    if kind == "missing":
        return None
    if kind == "plain":
        buffer = io.BytesIO()
        try:
            name = download_file(locator, anchor_id, buffer)
            data = buffer.getvalue()
        finally:
            _release_buffer(buffer)
        new_id = upload_file(
            locator, SimpleUploadedFile(name, data), changes.get("name", name),
            folder=changes.get("folder", ""))
        delete_file(locator, anchor_id)
        rest = {k: v for k, v in changes.items() if k not in ("name", "folder")}
        if rest:
            _run(_edit_manifest(locator, new_id, rest))
        _invalidate_listing(locator)
        return new_id
    _run(_edit_manifest(locator, manifest_id, changes))
    _invalidate_listing(locator)
    return manifest_id


def lock_file(locator, anchor_id, password, internal_key=None):
    """Convert a file to a user-password-encrypted one (server-side)."""
    entry = find_entry(locator, anchor_id)
    enc = (entry or {}).get("enc") or {}
    if not entry:
        return None
    # Already user-password locked or E2E.
    if entry.get("encrypted") and not enc.get("system"):
        return None
    buffer = io.BytesIO()
    try:
        current_pw = internal_key if enc.get("system") else None
        name = download_file(locator, anchor_id, buffer, password=current_pw)
        if not name:
            return None
        data = buffer.getvalue()
    finally:
        _release_buffer(buffer)
    # User-chosen password lock must never be marked as system encryption.
    new_id = upload_file(locator, SimpleUploadedFile(name, data), name,
                         folder=entry.get("folder") or "", encrypt_password=password,
                         system_encryption=False)
    if entry.get("starred"):
        update_file_meta(locator, new_id, starred=True)
    delete_file(locator, anchor_id)
    return new_id


def unlock_file(locator, anchor_id, password, internal_key=None):
    """Convert a user-password-locked file back to transparent system encryption."""
    entry = find_entry(locator, anchor_id)
    enc = (entry or {}).get("enc") or {}
    if not entry or not entry.get("encrypted") or enc.get("e2e") or enc.get("system"):
        return None
    buffer = io.BytesIO()
    try:
        name = download_file(locator, anchor_id, buffer, password=password)  # may raise BadFilePassword
        if not name:
            return None
        data = buffer.getvalue()
    finally:
        _release_buffer(buffer)
    upload_kwargs = {"folder": entry.get("folder") or ""}
    if internal_key:
        upload_kwargs["encrypt_password"] = internal_key
        upload_kwargs["system_encryption"] = True
    new_id = upload_file(locator, SimpleUploadedFile(name, data), name, **upload_kwargs)
    if entry.get("starred"):
        update_file_meta(locator, new_id, starred=True)
    delete_file(locator, anchor_id)
    return new_id


def copy_file(source_locator, target_locator, anchor_id):
    """Copy a file to another user's channel by reassembling and re-uploading."""
    buffer = io.BytesIO()
    try:
        name = download_file(source_locator, anchor_id, buffer)
        if not name:
            return None
        data = buffer.getvalue()
    finally:
        _release_buffer(buffer)
    return upload_file(target_locator, SimpleUploadedFile(name, data), name)


# --- Preview -----------------------------------------------------------------
def _docx_to_html(data):
    from docx import Document
    parts = []
    for para in Document(io.BytesIO(data)).paragraphs:
        if not para.text.strip():
            continue
        rendered = []
        for run in para.runs:
            text = run.text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            if run.bold:
                text = f"<strong>{text}</strong>"
            if run.italic:
                text = f"<em>{text}</em>"
            if run.underline:
                text = f"<u>{text}</u>"
            rendered.append(text)
        body = "".join(rendered) or para.text.replace("&", "&amp;").replace("<", "&lt;")
        style_name = (para.style.name or "") if para.style else ""
        if style_name.startswith("Heading 1"):
            parts.append(f"<h2>{body}</h2>")
        elif style_name.startswith("Heading"):
            parts.append(f"<h3>{body}</h3>")
        else:
            parts.append(f"<p>{body}</p>")
    return "\n".join(parts)


async def _get_preview(locator, message_id, password=None):
    client = await _get_client()
    peer = _peer(locator)
    anchor = await client.get_messages(peer, ids=int(message_id))
    if not anchor:
        return None
    manifest = _parse_manifest(anchor)
    anchor_meta = _parse_caption(anchor) if anchor.file else None
    if manifest:
        if manifest.get("trashed"):
            return None
        name = manifest.get("name") or "file"
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        size = manifest.get("total") or 0
        enc = manifest.get("enc")
    elif anchor_meta:
        name = anchor_meta.get("name") or "file"
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        size = anchor_meta.get("total") or 0
        enc = None
    elif anchor.file:
        name = anchor.file.name or f"file_{message_id}"
        mime = anchor.file.mime_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        size = anchor.file.size or 0
        enc = None
    else:
        return None
    fallback = {"type": "file", "name": name, "size": size, "mime_type": mime}
    limit = MAX_UPLOAD_SIZE if mime in MEDIA_TYPES else MAX_PREVIEW_SIZE
    if size > limit:
        fallback["error"] = "This file is too large to preview. Download it to view it."
        return fallback
    if enc and not password:
        return {"type": "password_required", "name": name, "mime_type": mime, "size": size}
    if enc and enc.get("e2e") == 2:
        return {"type": "password_required", "name": name, "mime_type": mime, "size": size}

    if manifest or anchor_meta:
        messages, metas, resolved_manifest = await _resolve_group(client, locator, message_id, anchor=anchor)
        if not messages:
            return None
        assembly = io.BytesIO()
        chunks = []
        try:
            chunks = await asyncio.gather(*(client.download_media(m, bytes) for m in messages))
            hasher = hashlib.sha256()
            for meta, chunk in zip(metas, chunks):
                if chunk is None or hashlib.sha256(chunk).hexdigest() != meta.get("sha"):
                    return None
                hasher.update(chunk)
                assembly.write(chunk)
            stored = assembly.getvalue()
        finally:
            chunks.clear()
            del chunks
            _release_buffer(assembly)
        if enc:
            data = _decrypt_data(stored, enc, password)
            del stored
            if hashlib.sha256(data).hexdigest() != (manifest or {}).get("osha"):
                raise BadFilePassword()
        else:
            data = stored
            if hasher.hexdigest() != (manifest or anchor_meta or {}).get("osha"):
                return None
    else:
        data = await client.download_media(anchor, bytes)
        if data is None:
            return None

    lower = name.lower()
    if mime in SAFE_IMAGE_TYPES:
        return {"type": "image", "data": data, "mime_type": mime, "name": name}
    if mime in MEDIA_TYPES:
        return {"type": "media", "data": data, "mime_type": mime, "name": name}
    if lower.endswith(TEXT_EXTENSIONS) or mime.startswith("text/"):
        try:
            return {"type": "text", "content": data.decode("utf-8"), "name": name, "mime_type": mime}
        except UnicodeDecodeError:
            pass
    if lower.endswith(".docx"):
        try:
            return {"type": "html", "content": _docx_to_html(data), "name": name, "mime_type": mime}
        except Exception:
            logger.exception("Could not extract DOCX preview")
    if lower.endswith(".pdf"):
        return {"type": "pdf", "data": data, "mime_type": "application/pdf", "name": name}
    return fallback


def get_file_preview(locator, message_id, password=None):
    if not _valid_locator(locator):
        return None
    return _run(_get_preview(locator, message_id, password))
