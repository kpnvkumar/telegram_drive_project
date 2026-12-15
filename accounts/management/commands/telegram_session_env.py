from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Print the Fernet-encrypted Telegram session token for TELEGRAM_SESSION_ENCRYPTED env var."

    def handle(self, *args, **options):
        key = getattr(settings, "TELEGRAM_SESSION_KEY", "") or ""
        if not key:
            raise CommandError(
                "Set TELEGRAM_SESSION_KEY first: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )
        encrypted = getattr(settings, "TELEGRAM_SESSION_ENCRYPTED", "") or ""
        if not encrypted:
            path = Path(settings.TELEGRAM_SESSION + ".string")
            if not path.exists():
                raise CommandError("No Telegram session file found. Run telegram_login first.")
            encrypted = path.read_text(encoding="utf-8").strip()
        from cryptography.fernet import Fernet
        fernet = Fernet(key.encode())
        # Validate/decrypt, then re-encrypt so the printed value is canonical.
        plain = fernet.decrypt(encrypted.encode()).decode()
        token = fernet.encrypt(plain.encode()).decode()
        self.stdout.write("Set this environment variable on the host (never commit it):")
        self.stdout.write(f"TELEGRAM_SESSION_ENCRYPTED={token}")
