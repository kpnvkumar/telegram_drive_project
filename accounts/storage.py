"""Provision a separate phone-owned Telegram channel for each verified user."""
import time
import uuid

from .db import users_collection
from .telegram_service import get_channel_id


def ensure_user_channel(user):
    existing = user.get("phone_channel")
    if isinstance(existing, dict) and existing.get("type") == "phone_channel":
        return existing

    # Claim provisioning atomically so simultaneous requests do not ordinarily
    # create multiple channels for the same account. Stale claims can be retried.
    token = uuid.uuid4().hex
    now = time.time()
    claimed = users_collection.find_one_and_update(
        {
            "_id": user["_id"],
            "phone_channel": None,
            "$or": [
                {"phone_channel_lock_expires": {"$exists": False}},
                {"phone_channel_lock_expires": {"$lt": now}},
            ],
        },
        {"$set": {"phone_channel_lock": token, "phone_channel_lock_expires": now + 600}},
    )
    if not claimed:
        current = users_collection.find_one({"_id": user["_id"]})
        existing = current.get("phone_channel") if current else None
        if isinstance(existing, dict) and existing.get("type") == "phone_channel":
            return existing
        raise RuntimeError("Telegram storage is being prepared. Please try again shortly.")

    try:
        channel = get_channel_id(user.get("username") or user["email"])
        result = users_collection.update_one(
            {"_id": user["_id"], "phone_channel_lock": token},
            {
                "$set": {"phone_channel": channel, "saved_chat_name": channel["name"]},
                "$unset": {"phone_channel_lock": "", "phone_channel_lock_expires": ""},
            },
        )
        if result.matched_count != 1:
            raise RuntimeError("Could not save the Telegram channel assignment.")
        return channel
    except Exception:
        users_collection.update_one(
            {"_id": user["_id"], "phone_channel_lock": token},
            {"$unset": {"phone_channel_lock": "", "phone_channel_lock_expires": ""}},
        )
        raise
