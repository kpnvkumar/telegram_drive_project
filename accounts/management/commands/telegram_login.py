from pathlib import Path
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from telethon.sync import TelegramClient
from telethon.sessions import StringSession


class Command(BaseCommand):
    help = "Connect the storage Telegram account using its phone number."

    def handle(self, *args, **options):
        if not all((settings.TELEGRAM_API_ID, settings.TELEGRAM_API_HASH, settings.TELEGRAM_PHONE)):
            raise CommandError("Set TELEGRAM_API_ID, TELEGRAM_API_HASH and TELEGRAM_PHONE first.")
        path = Path(settings.TELEGRAM_SESSION + ".string")
        if path.exists():
            raise CommandError(
                f"Session already exists at {path}. Back it up and remove it explicitly before reconnecting."
            )
        client = TelegramClient(StringSession(), int(settings.TELEGRAM_API_ID), settings.TELEGRAM_API_HASH)
        try:
            client.start(phone=settings.TELEGRAM_PHONE)
            session = client.session.save()
            session_key = getattr(settings, "TELEGRAM_SESSION_KEY", "") or ""
            if session_key:
                from cryptography.fernet import Fernet
                session = Fernet(session_key.encode()).encrypt(session.encode()).decode()
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(session)
        finally:
            client.disconnect()
        self.stdout.write(self.style.SUCCESS(
            f"Telegram connected. Protect and back up {path}; it grants account access."
        ))
