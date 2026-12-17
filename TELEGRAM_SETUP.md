# Phone-based Telegram storage setup

The app uses one Telegram user account owned by the server operator.
Each app account gets a separate private channel named after the username derived
from its email address, created after email verification. If Telegram is
unavailable, creation is retried on the user's first upload. These are private channels,
not separate Telegram "Saved Messages" chats. The Telegram account owner and
anyone with access to its session can see file metadata and read unencrypted
files; browser-encrypted files require their decryption key.

1. Install `requirements.txt` in the project virtual environment.
2. Obtain an API ID and API hash at https://my.telegram.org. Set the following
   environment variables (or put them in a local `.env` file):

   ```dotenv
   DJANGO_SECRET_KEY=replace-with-a-long-random-secret
   DJANGO_DEBUG=True
   DATABASE_URL=postgresql://tdrive:replace-me@localhost:5432/telegram_drive
   TELEGRAM_API_ID=your_api_id
   TELEGRAM_API_HASH=your_api_hash
   TELEGRAM_PHONE=+15551234567
   EMAIL_HOST=smtp.gmail.com
   EMAIL_PORT=587
   EMAIL_USE_TLS=True
   EMAIL_HOST_USER=your_email
   EMAIL_HOST_PASSWORD=your_smtp_app_password
   DEFAULT_FROM_EMAIL=your_email
   ```

3. Start PostgreSQL and set `DATABASE_URL`. User accounts and password hashes
   are stored there; email OTPs are required for signup, login and download.
   Configure SMTP credentials for local email delivery.
4. Run `python manage.py migrate`, then `python manage.py telegram_login`.
   Enter Telegram's login code and, if enabled, its two-step verification
   password in the terminal. Telegram may deliver the code to an existing
   Telegram session instead of SMS.
5. Run `python manage.py runserver` and open the local site.

The command creates `telegram_phone.session.string` by default. Treat it like a
password: anyone with it can access the Telegram account. Keep it on persistent
storage, restrict file permissions (including Windows ACLs), back it up securely,
and never commit or share it. Set `TELEGRAM_SESSION` to change its base path.
To reconnect, securely back up and remove the old string file before rerunning
the login command. Use HTTPS and secure Django settings in production.

The app currently limits uploads to 50 MB and previews to 10 MB. Image, text,
PDF and DOCX previews are supported; previewing exposes the file content without
a separate download OTP. Downloads require a new email OTP for that specific file.

Each account is assigned its own channel by PostgreSQL account ID. Assignments are
never reused between accounts, because different email addresses can share the
same prefix. Telegram may limit channel creation, and accounts are subject to
Telegram's policies.
