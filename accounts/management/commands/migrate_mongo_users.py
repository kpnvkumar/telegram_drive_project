from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from accounts.db import users_collection


class Command(BaseCommand):
    help = "Copy all users from MongoDB (MONGO_URI) into PostgreSQL (app_user table)."

    def handle(self, *args, **options):
        try:
            from pymongo import MongoClient
        except ImportError as exc:
            raise CommandError("pymongo is required for the migration source.") from exc

        source = MongoClient(settings.MONGO_URI).telegram_drive.users
        existing = {u["email"].lower(): u for u in users_collection.find({})}
        migrated = skipped = 0
        for doc in source.find({}):
            email = (doc.get("email") or "").lower()
            if not email or email in existing:
                skipped += 1
                continue
            record = {
                "email": email,
                "username": doc.get("username") or email.split("@", 1)[0],
                "password": doc.get("password") or "",
                "is_verified": bool(doc.get("is_verified")),
                "auth_version": int(doc.get("auth_version") or 0),
                "disabled": bool(doc.get("disabled")),
                "saved_chat_name": doc.get("saved_chat_name"),
                "phone_channel": doc.get("phone_channel"),
                "otp_send_timestamps": doc.get("otp_send_timestamps") or [],
                "api_key_hash": doc.get("api_key_hash"),
                "enc_salt": doc.get("enc_salt"),
                "wrapped_master_key": doc.get("wrapped_master_key"),
            }
            users_collection.insert_one(record)
            migrated += 1
        total = users_collection.count_documents({})
        self.stdout.write(self.style.SUCCESS(
            f"Migrated {migrated} user(s), skipped {skipped} existing/invalid. "
            f"PostgreSQL now has {total} user(s)."
        ))
